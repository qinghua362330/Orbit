"""One owner-initiated Claude Code sign-in in a native slot.

The original CLI creates the authorization request, checks the callback and
stores its own credentials. An optional guest browser assists only with the
email step. Orbit never accesses a mailbox. A separate, guest-local plan
lookup can supplement the CLI status with allowlisted subscription metadata.
"""

import contextlib
import json
import os
import re
import secrets
import select
import shutil
import subprocess
import threading
import time
from pathlib import Path

import privacy
import quota
from official import CLI_PATH, IntegrityError
from proxyenv import env as proxy_env
from proxyenv import read as read_proxy
from runtime import Failure
from signin_browser import (
    BrowserSession,
    LoginError,
    RegionUnavailable,
    auth_state,
    browser_capability,
    capture_login_auth_url,
    classify_paste,
    login_auth_code,
    login_auth_url,
    stop_process,
    valid_email,
)

LOGIN_TTL = 1800
LOGIN_URL_WAIT = 25
BROWSER_CODE_WAIT = 60
LOGIN_CODE_WAIT = 60
LOGIN_STATUS_TIMEOUT = 15
STATUS_TTL = 5
SUBSCRIPTION_TTL = 60
SUBSCRIPTION_TIMEOUT = 5
RESPONSE_WAIT = 1.0
UNMANAGED = object()

IDLE = "idle"
STARTING = "starting"
AWAITING = "awaiting_code"
MAIL = "awaiting_mail"
NEEDS_USER = "needs_user"
VERIFYING = "verifying"
DONE = "done"
ERROR = "error"
REGION_ERROR = "Claude 官方提示当前槽所在地区暂不可用，本次登录已停止。"

HINTS = {
    STARTING: "正在槽内启动官方 Claude Code…",
    AWAITING: "请在官方页面完成登录，再提交回调链接或完整的 code#state。",
    MAIL: "请粘贴刚收到的 Claude 登录邮件、登录链接或六位验证码。",
    VERIFYING: "正在槽内验证本次授权，请稍候。",
    NEEDS_USER: "槽内浏览器无法自动继续。请在官方页面亲自完成授权，再提交回调链接或 code#state。",
    DONE: "官方 Claude Code 已确认本次登录。",
}

LOGIN_ENV = {
    "KIN_AUTH_LOGIN": "1",
    "BROWSER": "true",
    "CLAUDE_CODE_FULL_SIGN_IN_LINK": "1",
    "CLAUDE_CODE_USE_BEDROCK": "0",
    "CLAUDE_CODE_USE_VERTEX": "0",
    "CLAUDE_CODE_USE_FOUNDRY": "0",
}
LOGIN_CLEARED = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
)


class Attempt:
    """Attempt identity is also checked by asynchronous jobs holding this object."""

    def __init__(self, browser, email, proxy):
        self.id = secrets.token_hex(16)
        self.browser = browser
        self.email = email
        self.proxy = proxy
        self.process = None
        self.session = None
        self.timer = None
        self.written = False
        self.url = ""
        self.expires = time.monotonic() + LOGIN_TTL

    def release_browser(self):
        session, self.session = self.session, None
        if session is not None:
            with contextlib.suppress(Exception):
                session.close()

    def close(self):
        if self.timer:
            self.timer.cancel()
        self.release_browser()
        if self.process is not None:
            stop_process(self.process)
            for stream in (self.process.stdin, self.process.stdout):
                with contextlib.suppress(Exception):
                    stream.close()
        self.url = self.email = ""
        self.proxy = None


class Login:
    def __init__(
        self,
        official=None,
        home=None,
        command=None,
        sessions=None,
        expected_proxy=UNMANAGED,
        on_confirmed=None,
        on_account_change=None,
    ):
        self.official = official
        self.home = Path(home) if home is not None else Path.home()
        self.command = list(command) if command else None
        self.sessions = sessions
        self.expected_proxy = expected_proxy
        self.on_confirmed = on_confirmed
        self.on_account_change = on_account_change
        self.lock = threading.RLock()
        self.phase = IDLE
        self.message = ""
        self.current = None
        self._verdict = None
        self._generation = 0
        self._plan_lock = threading.Lock()
        self._plan_epoch = 0
        self._plan = None
        self.capacity_cache = None
        self._last_id = None
        # Contains no account data. A failed final check must not enable API
        # traffic for an unconfirmed account, even across a gateway restart.
        self._guard = self.home / ".orbit-signin-pending"
        self._review = self._guard.exists() or self._guard.is_symlink()

    def capability(self):
        if self.sessions is not None:
            return True, False
        if self.command is not None:
            return False, False
        return browser_capability()

    def check_ready(self):
        with self.lock:
            if self._review:
                raise Failure(409, "请在槽内核对登录账号后再发起请求。")

    def _mark_pending(self):
        with self._guard.open("xb"):
            pass
        self._review = True

    def _clear_pending(self):
        if self._review:
            self._guard.unlink(missing_ok=True)
            self._review = False

    def start(self, email="", *, browser=False):
        if not isinstance(email, str) or (email or browser) and not valid_email(email):
            raise Failure(400, "请填写正确的邮箱地址。")
        if browser and not self.capability()[0]:
            raise Failure(503, "当前槽未通过浏览器检查，请使用手动授权。")
        proxy = self._proxy()
        with self.lock:
            self._expire()
            if self.current:
                raise Failure(409, "已有进行中的登录，请先完成或取消。")
            item = Attempt(browser, email, proxy)
            self.current = item
            self._last_id = item.id
            self.phase, self.message = STARTING, ""
            self._generation += 1
            self._verdict = None
            self._plan = None
            item.timer = threading.Timer(LOGIN_TTL, self._timeout, args=(item,))
            item.timer.daemon = True
            item.timer.start()
        ready = threading.Event()
        threading.Thread(
            target=self._begin,
            args=(item, ready),
            name="slot-signin",
            daemon=True,
        ).start()
        if not browser:
            ready.wait(RESPONSE_WAIT)
        return self._reply(item)

    def _begin(self, item, ready):
        try:
            # Check the actual slot, not a cached verdict from an earlier login.
            before = self._cli_status(item.proxy)
            with self.lock:
                if self.current is not item:
                    return
                if before is None:
                    return self._finish(
                        item, ERROR, "无法核对槽内登录状态，未开始新授权。"
                    )
                if before["loggedIn"]:
                    return self._finish(
                        item, ERROR, "此槽已有登录，请先在槽内终端确认账号。", before
                    )
                self._clear_pending()
                env = self._base_env(item.proxy)
                env.update(LOGIN_ENV)
                for name in LOGIN_CLEARED:
                    env[name] = ""
                # In email mode only the official page needs the address.
                # Keep it out of process arguments and the authorization URL.
                item.process = self._spawn(env, "" if item.browser else item.email)
            url = self._read_url(item.process)
            with self.lock:
                if self.current is not item:
                    return
                item.url = url
                if not item.browser:
                    self.phase = AWAITING
                    return
                session = (
                    self.sessions()
                    if self.sessions
                    else BrowserSession(proxy_url=item.proxy)
                )
                item.session = session
            ready.set()
            try:
                session.start(url, item.email)
            except RegionUnavailable:
                self._finish(item, ERROR, REGION_ERROR)
                return
            except Exception:
                self._fallback(item)
                return
            with self.lock:
                if self.current is item:
                    self.phase = MAIL
        except Exception:
            self._finish(
                item, ERROR, "无法启动槽内 Claude Code 登录，请检查客户端和出口。"
            )
        finally:
            ready.set()

    def _reply(self, item):
        with self.lock:
            if self._last_id != item.id:
                raise Failure(409, "本次登录已结束。")
            return self.state()

    def state(self):
        available, probing = self.capability()
        with self.lock:
            self._expire()
            item = self.current
            reply = {
                "state": self.phase,
                "active": item is not None,
                "browserAvailable": available,
                "url": None,
                "loggedIn": False,
            }
            if probing:
                reply["probing"] = True
            if self.message:
                reply["message"] = self.message
            if self.phase in HINTS:
                reply["hint"] = HINTS[self.phase]
            if item is not None:
                reply.update(attempt=item.id, browser=item.browser)
                if self.phase == VERIFYING:
                    reply["canCancel"] = not item.written
                if self.phase in (AWAITING, NEEDS_USER):
                    reply["url"] = item.url
                return reply
            generation = self._generation
        verdict = self.status()
        with self.lock:
            if generation != self._generation:
                return self.state()
            reply.update(verdict)
            if self._review:
                if verdict["loggedIn"] or verdict.get("statusUnknown"):
                    reply.pop("email", None)
                    reply.update(
                        state=ERROR,
                        needsReview=True,
                        message="本次登录未能核实，请在槽内终端检查账号并退出错误账号。",
                    )
                    return reply
                self._clear_pending()
            if self.phase == DONE and not verdict["loggedIn"]:
                self.phase = IDLE
                reply.update(state=IDLE)
                reply.pop("hint", None)
        return reply

    def _check(self, attempt):
        self._expire()
        if (
            not self.current
            or not isinstance(attempt, str)
            or not re.fullmatch(r"[0-9a-f]{32}", attempt)
            or not secrets.compare_digest(attempt, self.current.id)
        ):
            raise Failure(409, "授权已失效或不属于当前槽，请刷新后重试。")
        return self.current

    def cancel(self, attempt):
        with self.lock:
            item = self._check(attempt)
            if item.written:
                raise Failure(409, "正在核对本次授权，请稍等。")
            self._finish(item, IDLE)
            return self._reply(item)

    def submit(self, raw, attempt=None):
        if (
            not isinstance(raw, str)
            or not 0 < len(raw) <= 4096
            or not raw.isascii()
            or not raw.isprintable()
        ):
            raise Failure(400, "无效的授权内容。")
        kind, value = classify_paste(raw)
        with self.lock:
            item = self._check(attempt)
            if self.phase == MAIL:
                if kind not in ("link", "page") or not item.session:
                    raise Failure(
                        400, "请提交本次 Claude 邮件里的登录链接或六位验证码。"
                    )
            elif self.phase in (AWAITING, NEEDS_USER):
                if kind != "code":
                    raise Failure(400, "请粘贴官方回调链接或完整的 code#state。")
                if not self._matches(item, value):
                    raise Failure(400, "回调链接与当前登录的 state 不一致。")
            else:
                raise Failure(409, "当前登录未就绪或已经提交。")
            self.phase = VERIFYING
            self.message = ""
        ready = threading.Event()
        threading.Thread(
            target=self._complete,
            args=(item, kind, value, ready),
            name="slot-signin-verify",
            daemon=True,
        ).start()
        if kind == "code":
            ready.wait(RESPONSE_WAIT)
        return self._reply(item)

    @staticmethod
    def _matches(item, code):
        # A short official authorize link is opaque. The CLI still validates
        # its own state and PKCE. Never manufacture state for a bare code.
        expected = auth_state(item.url)
        return bool(login_auth_code(code)) and (
            not expected or secrets.compare_digest(expected, code.split("#", 1)[1])
        )

    def _complete(self, item, kind, value, ready):
        try:
            if kind == "code":
                code = value
            else:
                try:
                    session = item.session
                    session.apply(kind, value)
                    code = session.wait_for_code(
                        min(item.expires, time.monotonic() + BROWSER_CODE_WAIT)
                    )
                except RegionUnavailable:
                    self._finish(item, ERROR, REGION_ERROR)
                    return
                except Exception:
                    self._fallback(item)
                    return
            with self.lock:
                if self.current is not item:
                    return
                self._expire()
                if self.current is not item:
                    return
                if not self._matches(item, code) or self._proxy() != item.proxy:
                    raise LoginError()
                item.release_browser()
                process = item.process
                if process.poll() is not None:
                    raise LoginError()
                self._mark_pending()
                item.written = True
                process.stdin.write((code + "\n").encode("ascii"))
                process.stdin.flush()
            if process.wait(timeout=LOGIN_CODE_WAIT) != 0:
                raise LoginError()
            verdict = self._cli_status(item.proxy)
            if not verdict or not verdict["loggedIn"]:
                raise LoginError()
            if (
                item.browser
                and verdict.get("email", "").casefold() != item.email.casefold()
            ):
                self._finish(
                    item, ERROR, "账号与本次邮箱不一致或无法核实，请在槽内终端检查。"
                )
                return
            with self.lock:
                if self.current is not item:
                    return
                if self.on_confirmed is not None:
                    self.on_confirmed()
                self._clear_pending()
                self._finish(item, DONE, verdict=verdict)
        except Exception:
            self._finish(
                item, ERROR, "本次授权未通过 Claude Code 确认，请在槽内终端检查。"
            )
        finally:
            ready.set()

    def _fallback(self, item):
        with self.lock:
            if self.current is not item:
                return
            item.release_browser()
            self.phase = NEEDS_USER
            self._expire()

    def _finish(self, item, phase, message="", verdict=None):
        with self.lock:
            if self.current is not item:
                return
            self.current = None
            self.phase, self.message = phase, message
            self._generation += 1
            self._verdict = (time.monotonic(), verdict) if verdict is not None else None
            self._plan = None
            item.close()

    def _timeout(self, item):
        self._finish(item, ERROR, "本次授权超时，请重新开始。")

    def _expire(self):
        item = self.current
        if item is None:
            return
        if time.monotonic() >= item.expires:
            self._timeout(item)
        elif (
            self.phase != VERIFYING and item.process and item.process.poll() is not None
        ):
            self._finish(item, ERROR, "官方登录进程已退出，请重新开始。")

    def close(self):
        with self.lock:
            if self.current:
                self._finish(self.current, IDLE)
            self._plan_epoch += 1
            self._plan = None
            self.phase, self.message = IDLE, ""

    def _spawn(self, env, email=""):
        """Run the official login on pipes and read the authorize URL it prints."""
        args = ["auth", "login"] + (["--email", email] if email else [])
        with self._cli(args, env) as (argv, executable, fds):
            process = subprocess.Popen(
                argv,
                executable=executable,
                pass_fds=fds,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=str(self.home),
                env=env,
                close_fds=True,
                start_new_session=True,
            )
        return process

    def _read_url(self, process):
        url = ""
        held = ""
        deadline = time.monotonic() + LOGIN_URL_WAIT
        while time.monotonic() < deadline and not url:
            left = max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([process.stdout], [], [], min(0.4, left))
            if not ready:
                if process.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(process.stdout.fileno(), 8192)
            except OSError:
                break
            if not chunk:
                break
            text = chunk.decode("utf8", "replace")
            url, held = capture_login_auth_url("", held + text)
        if not url:
            url = login_auth_url(held, True)
        if not url:
            raise Failure(502, "官方客户端没有返回授权链接，请重新填写邮箱开始登录。")
        # Nothing the CLI prints afterwards is kept or logged.
        threading.Thread(
            target=self._drain, args=(process,), name="slot-login-drain", daemon=True
        ).start()
        return url

    @staticmethod
    def _drain(process):
        with contextlib.suppress(Exception):
            while True:
                chunk = os.read(process.stdout.fileno(), 4096)
                if not chunk:
                    break

    @contextlib.contextmanager
    def _cli(self, args, env):
        """argv, executable override and inherited fds for one CLI command."""
        if self.command is not None:
            yield [*self.command, *args], None, ()
            return
        if self.official is None:
            path = shutil.which("claude", path=env["PATH"])
            if not path:
                raise Failure(503, "未找到官方 claude 命令。")
            yield [path, *args], None, ()
            return
        try:
            handle = self.official.open()
        except IntegrityError:
            raise Failure(503, "Claude Code 原版校验失败，已阻止启动。") from None
        with handle:
            # The verified inode is executed through /proc/self/fd, as attach.py does.
            yield (
                [str(CLI_PATH), *args],
                f"/proc/self/fd/{handle.fileno()}",
                (handle.fileno(),),
            )

    def _base_env(self, proxy):
        env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "TERM": "xterm-256color",
            "COLORTERM": "truecolor",
            "LANG": "C.UTF-8",
            "DISABLE_AUTOUPDATER": "1",
        }
        return proxy_env(proxy, privacy.apply(env, self.home))

    def _proxy(self):
        try:
            proxy = read_proxy(self.home)
            if self.expected_proxy is not UNMANAGED and proxy != self.expected_proxy:
                raise ValueError("Unexpected guest exit")
            return proxy
        except ValueError:
            raise Failure(503, "出口配置无效，已拒绝登录。") from None

    def status(self, *, fresh=False):
        with self.lock:
            cached = self._verdict
            generation = self._generation
            if (
                not fresh
                and cached is not None
                and time.monotonic() - cached[0] < STATUS_TTL
            ):
                return dict(cached[1])
            started = time.monotonic()
        try:
            verdict = self._cli_status(self._proxy())
        except Failure:
            verdict = None
        verdict = verdict or {"loggedIn": False, "statusUnknown": True}
        with self.lock:
            if generation == self._generation:
                # An earlier check cannot undo a newer observation. A manual
                # CLI login can switch accounts without an intervening logout
                # being visible to the panel. Compare only inside Login.
                previous = self._verdict
                if previous and previous[0] > started:
                    return dict(previous[1])
                self._verdict = (started, verdict)
                if previous is None and not verdict["loggedIn"]:
                    # The first explicit sign-out may follow a plan-only GET.
                    self._plan_epoch += 1
                    self._plan = None
                if previous is not None:
                    old = previous[1]
                    if (
                        old.get("loggedIn") != verdict.get("loggedIn")
                        or old.get("email", "").casefold()
                        != verdict.get("email", "").casefold()
                    ):
                        self._plan_epoch += 1
                        self._plan = None
                        if self.on_account_change:
                            self.on_account_change()
        return dict(verdict)

    @property
    def plan_epoch(self):
        # Read under self.lock. Every login or observed account transition
        # invalidates the short-lived scheduling projection as well.
        return self._generation, self._plan_epoch

    def subscription(self):
        """Coalesce only plan readers. Never hold the login lock across a CLI."""
        if self.official is None or self.command is not None:
            return {"status": "unsupported"}
        if not self._plan_lock.acquire(timeout=SUBSCRIPTION_TIMEOUT):
            return {"status": "busy"}
        try:
            with self.lock:
                if self.current is not None:
                    return {"status": "busy"}
                self.check_ready()
                epoch = self.plan_epoch
                home = self.home
            version = quota.subscription_version(home)
            with self.lock:
                if epoch != (self._generation, self._plan_epoch) or self.home != home:
                    return {"status": "busy"}
                cached = self._plan
                if (
                    cached is not None
                    and cached[:2] == (epoch, version)
                    and time.monotonic() < cached[2]
                ):
                    return cached[3].copy()
                self._plan = None
            try:
                report = self._status_report(self._proxy(), subscription=True)
                result = quota.subscription(report, home, version)
            except (OSError, Failure, ValueError, RecursionError):
                result = {"status": "unavailable"}
            if quota.subscription_version(home) != version:
                with self.lock:
                    if epoch == self.plan_epoch:
                        self._plan_epoch += 1
                return {"status": "busy"}
            with self.lock:
                if (
                    self.current is not None
                    or self._review
                    or self.home != home
                    or epoch != (self._generation, self._plan_epoch)
                ):
                    return {"status": "busy"}
                ttl = SUBSCRIPTION_TTL if result["status"] == "ok" else 10
                self._plan = (epoch, version, time.monotonic() + ttl, result.copy())
                if self.capacity_cache is not None:
                    self.capacity_cache.project(epoch, version, result)
                return result
        except (OSError, Failure, ValueError, RecursionError):
            with self.lock:
                self._plan = None
                self._plan_epoch += 1
            return {"status": "unavailable"}
        finally:
            self._plan_lock.release()

    def _status_report(self, proxy, *, subscription=False):
        env = self._base_env(proxy)
        if subscription:
            # This is a local status inspection, independent of get_usage.
            env = privacy.apply_policy(env, privacy.default_policy())
            env["CLAUDE_CODE_MAX_RETRIES"] = "0"
            env["CLAUDE_CODE_DISABLE_FEATURE_FLAGS"] = "1"
        try:
            with self._cli(["auth", "status", "--json"], env) as (argv, exe, fds):
                done = subprocess.run(
                    argv,
                    executable=exe,
                    pass_fds=fds,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    cwd=str(self.home),
                    env=env,
                    timeout=SUBSCRIPTION_TIMEOUT
                    if subscription
                    else LOGIN_STATUS_TIMEOUT,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError, Failure, ValueError):
            return None
        if done.returncode not in (0, 1):
            return None
        try:
            if subscription:
                if len(done.stdout) > 65536:
                    return None
                report = quota.status_json(done.stdout)
            else:
                report = json.loads(done.stdout.decode("utf8", "replace").strip())
        except (ValueError, RecursionError):
            return None
        if not isinstance(report, dict) or not isinstance(report.get("loggedIn"), bool):
            return None
        if report["loggedIn"] and done.returncode != 0:
            return None
        return report

    def _cli_status(self, proxy):
        report = self._status_report(proxy)
        if report is None:
            return None
        verdict = {"loggedIn": report["loggedIn"]}
        email = report.get("email")
        if verdict["loggedIn"] and valid_email(email):
            verdict["email"] = email
        return verdict
