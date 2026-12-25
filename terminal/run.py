"""Start the fork's Rust gateway, private PTY worker and isolated PostgreSQL 17."""

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT = (
    Path.home()
    / "Documents"
    / "Codex"
    / "work"
    / ("kin-" + hashlib.sha256(str(REPO).encode()).hexdigest()[:10])
)
STATE = Path(os.environ.get("SLOT_VM_HOME") or DEFAULT).expanduser().resolve()
# vm.py derives its paths at import time, as do the modules that import it.
os.environ["SLOT_VM_HOME"] = str(STATE)
os.environ.pop("SLOT_INSTANCE", None)

import fleet

import worker

PG_BIN = Path("/opt/homebrew/opt/postgresql@17/bin")
GATEWAY = REPO / "bin" / "kin-gateway"
HOST = "127.0.0.1"
FIELDS = ("admin_password", "db_secret", "pg_password")


class StartupError(Exception):
    pass


def local_config(*, create=False):
    path = STATE / "local.json"
    if not os.path.lexists(path):
        if not create:
            raise StartupError("尚未初始化，请先双击“启动 Orbit.command”。")
        if (STATE / "pg17" / "PG_VERSION").exists():
            raise StartupError("数据库已存在，请先找回同目录的 local.json。")
        fleet.write_private(
            path, json.dumps({k: secrets.token_urlsafe(32) for k in FIELDS})
        )
    data = json.loads(fleet.private_text(path))
    if not isinstance(data, dict) or any(
        not isinstance(data.get(k), str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", data[k])
        for k in FIELDS
    ):
        raise StartupError("local.json 格式无效，未改写原有配置。")
    return data


def show_password(config):
    if not sys.stdout.isatty():
        raise StartupError("密码仅能在本机终端中查看。")
    print("面板用户    admin")
    print("面板密码   ", config["admin_password"], flush=True)


def child_env():
    # Do not pass the invoking shell's API keys, PG settings or proxies to children.
    return {
        "HOME": str(STATE / "home"),
        "PATH": f"{PG_BIN}:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "TMPDIR": str(STATE / "tmp"),
    }


def run_pg(program, *args, check=True, timeout=85):
    return subprocess.run(
        [str(PG_BIN / program), *args],
        cwd=STATE,
        env=child_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
        timeout=timeout,
        check=check,
    )


@contextlib.contextmanager
def postgres(config):
    data = STATE / "pg17"
    fleet.private_directory(data)
    if not any(data.iterdir()):
        with tempfile.NamedTemporaryFile(mode="w", dir=STATE / "tmp") as password:
            password.write(config["pg_password"] + "\n")
            password.flush()
            run_pg(
                "initdb",
                "-D",
                str(data),
                "-U",
                "slot",
                "--encoding=UTF8",
                "--locale=C",
                "--auth-host=scram-sha-256",
                "--auth-local=scram-sha-256",
                "--pwfile=" + password.name,
            )
    version = data / "PG_VERSION"
    if not version.is_file() or version.read_text().strip() != "17":
        raise StartupError("本机数据库目录不是完整的 PostgreSQL 17 实例。")
    ctl = ("-D", str(data))
    if run_pg("pg_ctl", *ctl, "status", check=False).returncode != 3:
        raise StartupError("专用数据库可能已在运行，未操作已有实例。")
    port = fleet.free_port()
    run_pg(
        "pg_ctl",
        *ctl,
        "-l",
        str(STATE / "postgres.log"),
        "-w",
        "-t",
        "60",
        "-o",
        f"-h {HOST} -p {port} -c unix_socket_directories= -c password_encryption=scram-sha-256",
        "start",
    )
    # Never issue a stop against a replacement process or the system cluster.
    pid_file = data / "postmaster.pid"
    pid = pid_file.read_text().splitlines()[0]
    try:
        yield port
    finally:
        if pid_file.exists() and pid_file.read_text().splitlines()[0] == pid:
            run_pg("pg_ctl", *ctl, "-w", "-t", "60", "-m", "fast", "stop")


@contextlib.contextmanager
def local_worker():
    machines = fleet.Fleet(STATE / "console")
    with worker.Server(machines, 0) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        )
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(2)
            machines.close()


def gateway_env(port, pg_port, server, config):
    return {
        **child_env(),
        "KIN_PROJECT_ROOT": str(REPO),
        "KIN_DATA_DIR": str(STATE / "data"),
        "KIN_ROUTING_FILE": str(STATE / "data" / "routing.json"),
        "HOST": HOST,
        "PORT": str(port),
        "DATABASE_URL": f"postgresql://slot:{config['pg_password']}@{HOST}:{pg_port}/postgres",
        "VM2API_REDIS_DISABLED": "1",
        "KIN_EXECUTION_BOARD": "local",
        "VM2API_ADMIN_USER": "admin",
        "VM2API_ADMIN_PASSWORD": config["admin_password"],
        "VM2API_DB_SECRET": config["db_secret"],
        "VM2API_TERMINAL_PORT": str(server.server_port),
        "VM2API_TERMINAL_SECRET": server.token,
        "RUST_LOG": "warn",
    }


@contextlib.contextmanager
def gateway(env):
    with (STATE / "gateway.log").open("ab") as log:
        proc = subprocess.Popen(
            [str(GATEWAY)],
            cwd=REPO,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=45)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def check_process(proc):
    if proc.poll() is not None:
        raise StartupError(f"网关已退出，请查看 {STATE / 'gateway.log'}。")


def ready(proc, port, stop):
    deadline = time.monotonic() + 120
    while not stop.wait(0.2):
        check_process(proc)
        if time.monotonic() >= deadline:
            raise StartupError(f"网关启动超时，请查看 {STATE / 'gateway.log'}。")
        try:
            with contextlib.closing(
                http.client.HTTPConnection(HOST, port, timeout=1)
            ) as conn:
                conn.request("GET", "/healthz")
                with conn.getresponse() as response:
                    if (
                        response.status == 200
                        and json.loads(response.read(4096)).get("ok") is True
                    ):
                        check_process(proc)
                        return True
        except (OSError, http.client.HTTPException, ValueError, AttributeError):
            pass
    return False


def open_panel(url):
    try:
        subprocess.run(["/usr/bin/open", url], check=True, timeout=10, env=child_env())
    except (OSError, subprocess.SubprocessError):
        print(f"请手动打开 {url}", flush=True)


def serve(args, lock):
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop.set())

    if not os.access(GATEWAY, os.X_OK) or not (REPO / "web/dist/index.html").is_file():
        raise StartupError("缺少 bin/kin-gateway 或 web/dist，请先完成项目构建。")
    for helper in ("kin-terminal-host", "kin-terminal-guest"):
        path = GATEWAY.parent / helper
        if not path.is_file() or path.is_symlink() or not os.access(path, os.X_OK):
            raise StartupError(f"缺少 Rust 终端 bin/{helper}，请先构建终端组件。")
    if not all(
        os.access(PG_BIN / name, os.X_OK) for name in ("initdb", "pg_ctl", "postgres")
    ):
        raise StartupError("本机需要安装 Homebrew PostgreSQL 17。")
    for directory in ("data", "home", "tmp"):
        fleet.private_directory(STATE / directory)
    # Keep the original checkout clean when the gateway persists live defaults.
    routing = STATE / "data" / "routing.json"
    if not routing.exists():
        fleet.write_private(routing, (REPO / "config" / "routing.json").read_text())
    url = f"http://{HOST}:{args.port}/cc#/vm"
    info = STATE / "running.json"
    with socket.socket() as reserve, contextlib.ExitStack() as stack:
        reserve.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            reserve.bind((HOST, args.port))
            reserve.listen()
        except OSError as error:
            raise StartupError(
                f"端口 {args.port} 已占用，请使用 --port 指定其他端口。"
            ) from error
        config = local_config(create=True)
        print("正在启动本机 Orbit …", flush=True)
        pg_port = stack.enter_context(postgres(config))
        if stop.is_set():
            return
        server = stack.enter_context(local_worker())
        env = gateway_env(args.port, pg_port, server, config)
        reserve.close()
        proc = stack.enter_context(gateway(env))
        if not ready(proc, args.port, stop):
            return
        fleet.write_private(
            info,
            json.dumps(
                {
                    "pid": os.getpid(),
                    "port": args.port,
                    "pg_port": pg_port,
                    "worker_port": server.server_port,
                    "gateway_pid": proc.pid,
                }
            ),
        )
        stack.callback(fleet.write_private, info, "{}")
        print(f"面板地址    {url}", flush=True)
        if args.open and sys.stdout.isatty():
            show_password(config)
        print("请保留此窗口，按 Ctrl+C 或双击“停止 Orbit.command”可退出。", flush=True)
        if args.open:
            open_panel(url)
        while not stop.wait(0.25):
            check_process(proc)
            if os.fstat(lock.fileno()).st_size:
                action = os.pread(lock.fileno(), 1, 0)
                lock.truncate(0)
                if action == b"s":
                    stop.set()
                elif action == b"1":
                    open_panel(url)
        print("正在关闭本机 Orbit …", flush=True)


def main():
    parser = argparse.ArgumentParser(description="启动本机 Orbit 终端槽位面板")
    parser.add_argument("--port", type=int, default=8787)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--open", action="store_true", help="启动后打开 Orbit 面板")
    mode.add_argument("--password", action="store_true", help="在本机终端查看面板密码")
    mode.add_argument("--stop", action="store_true", help="退出本目录启动的本机服务")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间。")
    os.umask(0o077)
    fleet.private_directory(STATE)
    if args.password:
        show_password(local_config())
        return
    fd = os.open(
        STATE / "run.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    with os.fdopen(fd, "r+b", buffering=0) as lock:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_nlink != 1
            or st.st_mode & 0o077
        ):
            raise StartupError("启动锁必须为当前用户的私有文件。")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Only the owner of this private lock handles shutdown. Never
            # signal a PID read from a file that may have outlived a process.
            if args.stop:
                os.pwrite(fd, b"s", 0)
                print("正在等待本机服务退出…", flush=True)
                deadline = time.monotonic() + 240
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        print("本机服务已退出。", flush=True)
                        return
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise StartupError(
                                "服务仍在退出中，请检查启动窗口。"
                            ) from None
                        time.sleep(0.25)
            if args.open:
                if os.pread(fd, 1, 0) == b"s":
                    raise StartupError("服务正在退出，请稍后启动。") from None
                os.pwrite(fd, b"1", 0)
                if sys.stdout.isatty() and (STATE / "local.json").is_file():
                    show_password(local_config())
                print("已通知运行中的面板重新打开。", flush=True)
                return
            raise StartupError("本机 Orbit 已启动，请使用 --open 重新打开。")
        if args.stop:
            print("本机服务未运行。")
            return
        if st.st_size:
            lock.truncate(0)
        serve(args, lock)


if __name__ == "__main__":
    try:
        main()
    except (StartupError, fleet.Invalid) as exc:
        raise SystemExit(str(exc)) from None
    except (
        subprocess.SubprocessError,
        OSError,
        ValueError,
        KeyError,
        IndexError,
    ) as exc:
        # Avoid echoing secret-bearing environment variables or subprocess output.
        raise SystemExit(
            f"本机运行失败（{type(exc).__name__}）。请检查 {STATE} 下的日志和私有目录权限。"
        ) from None
