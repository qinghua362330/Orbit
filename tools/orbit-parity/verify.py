"""Build pinned upstream fixtures, then exercise the current Orbit adapters offline."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from ws_fixture import COMMIT, source_files  # noqa: E402

ROOT = HERE.parents[1]
TAIL_HASH = "49f6b904fc54017865896755ed6576e294702403ae57f839da1e4ba20522c5fa"
INPUTS = ("Cargo.lock", "Cargo.toml", "crates", "config", "migrations")


def checkout(repo: Path, dest: Path) -> None:
    """Only export tracked build inputs. No checkout, credentials or remote."""
    git = ["git", "--no-replace-objects", "-C", str(repo)]
    revision = subprocess.check_output(
        [*git, "rev-parse", "--verify", f"{COMMIT}^{{commit}}"], text=True
    ).strip()
    if revision != COMMIT:
        raise SystemExit("Unexpected upstream commit")
    dest.mkdir(mode=0o700)
    with subprocess.Popen(
        [*git, "archive", "--format=tar", COMMIT, "--", *INPUTS],
        stdout=subprocess.PIPE,
    ) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
            for member in archive:
                target = dest / member.name
                if not target.resolve().is_relative_to(dest):
                    raise SystemExit("Unsafe archive path")
                if member.isdir():
                    target.mkdir(mode=0o700, parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with (
                        archive.extractfile(member) as source,
                        target.open("xb") as out,
                    ):
                        shutil.copyfileobj(source, out)
                else:
                    raise SystemExit("Unexpected archive member")
        if proc.wait():
            raise SystemExit("git archive failed")


def create(path: Path, body: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as out:
        out.write(body)


def fixtures(root: Path) -> None:
    crates = root / "crates/gateway"
    store = crates / "gateway-upstream/src/unified/session_stores.rs"
    source = store.read_text(encoding="utf-8")
    begin = source.index("pub(super) fn extract_trailing_tool_result_call_ids(")
    tail = source[begin : source.index("\n}\n", begin) + 3]
    if hashlib.sha256(tail.encode()).hexdigest() != TAIL_HASH:
        raise SystemExit("Unexpected upstream tool parser")
    examples = crates / "gateway-platform/examples"
    create(examples / "common/upstream_tail.rs", tail)
    create(
        examples / "orbit_matrix.rs", (HERE / "matrix.rs").read_text(encoding="utf-8")
    )
    create(crates / "gateway-upstream/tests/orbit_ws.rs", source_files(ROOT, root))


# The Python preclaim fixture is downstream of these checks. In particular,
# the guest cannot prove the public cache-breakpoint validation returned 400.
GATEWAY_CHECKS = (
    "terminal_slots::client_admission::tests::public_cache_rules_run_before_native_hint_removal_only_on_messages",
    "terminal_slots::payload::tests::aliases_preserve_the_canonical_receipt_path_and_never_authorize_other_routes",
    "terminal_slots::payload::tests::local_counts_use_upstream_cjk_estimator_and_wire_shapes",
    "terminal_slots::payload::history::tests::chain_matches_full_history_with_tools_and_turn_local_instructions",
    "terminal_slots::payload::history::tests::parallel_tools_require_the_same_set_of_unique_calls_in_any_order",
    "terminal_slots::payload::history::tests::tenant_model_key_user_session_and_vm_lifetime_are_independent",
    "terminal_slots::tests::terminal_inference_conflicts_are_not_automatically_retried",
    "proxy::auth_quota::terminal_tests::terminal_count_endpoints_use_the_scoped_read_only_gate_and_no_backend",
    "proxy::auth_quota::terminal_tests::terminal_self_service_preserves_scope_rate_and_exhausted_read_access",
    "proxy::auth_quota::terminal_tests::terminal_wait_rechecks_original_token_and_charges_rpm_only_on_success",
    "proxy::auth_quota::terminal_tests::websocket::guest::terminal_ws_loopback_guest_and_receipts",
    "proxy::auth_quota::terminal_tests::websocket::terminal_ws_loopback_uses_real_upgrade_no_worker_and_revocation_on_each_turn",
)


def verify_gateway(out: Path, env: dict[str, str]) -> None:
    target = os.environ.get("CARGO_TARGET_DIR") or out / "orbit-target"
    result = subprocess.run(
        [
            "cargo",
            "test",
            "--locked",
            "--offline",
            "--workspace",
            "--lib",
            "--",
            "--format",
            "pretty",
            "--color",
            "never",
            "--exact",
            "--test-threads=1",
            *GATEWAY_CHECKS,
        ],
        cwd=ROOT,
        env={**env, "CARGO_TARGET_DIR": str(Path(target).resolve())},
        text=True,
        stdout=subprocess.PIPE,
    )
    # libtest also returns success for a misspelled filter and zero tests.
    lines = result.stdout.splitlines()
    missing = [x for x in GATEWAY_CHECKS if lines.count(f"test {x} ... ok") != 1]
    if result.returncode or missing:
        print(result.stdout, file=sys.stderr)
        raise SystemExit(f"Gateway check failed or missing: {missing}")
    print(f"Orbit gateway: {len(GATEWAY_CHECKS)} checks passed", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--upstream",
        type=Path,
        default=ROOT,
        help="local repo containing the pinned commit",
    )
    parser.add_argument(
        "--out", type=Path, help="a new directory, outside the checkout"
    )
    parser.add_argument(
        "--upstream-target",
        type=Path,
        help="reuse a trusted Cargo build directory dedicated to the pinned upstream",
    )
    parser.add_argument(
        "--prepare-only", action="store_true", help="export without running code"
    )
    opts = parser.parse_args()
    os.umask(0o077)
    if opts.upstream_target is not None:
        cache = opts.upstream_target.resolve()
        if cache.is_relative_to(ROOT) or cache.is_relative_to(opts.upstream.resolve()):
            parser.error("upstream build cache must be outside both checkouts")
        if os.environ.get("CARGO_TARGET_DIR"):
            local = Path(os.environ["CARGO_TARGET_DIR"]).resolve()
            if cache.is_relative_to(local) or local.is_relative_to(cache):
                parser.error("use separate upstream and Orbit build directories")
    if opts.out is None:
        out = Path(tempfile.mkdtemp(prefix="orbit-parity-")).resolve()
    else:
        out = opts.out.resolve()
        if out.is_relative_to(ROOT):
            parser.error("choose an output directory outside the working tree")
        out.mkdir(mode=0o700, parents=True, exist_ok=False)
    print(f"output {out}\nvm2api {COMMIT}", flush=True)
    upstream = out / "vm2api"
    checkout(opts.upstream.resolve(strict=True), upstream)
    fixtures(upstream)
    if opts.prepare_only:
        return

    target = opts.upstream_target.resolve() if opts.upstream_target else out / "target"
    # Isolate artifacts from the normal gateway build. Cargo must already
    # have the locked dependencies on this machine.
    env = {
        name: os.environ[name]
        for name in (
            "PATH",
            "HOME",
            "LANG",
            "LC_ALL",
            "TMPDIR",
            "CARGO_HOME",
            "CARGO_BUILD_JOBS",
            "RUSTUP_HOME",
            "RUSTUP_TOOLCHAIN",
            "DYLD_FALLBACK_LIBRARY_PATH",
            "LD_LIBRARY_PATH",
            "SDKROOT",
            "MACOSX_DEPLOYMENT_TARGET",
            "CC",
            "CXX",
            "AR",
        )
        if name in os.environ
    }
    env.update(
        CARGO_NET_OFFLINE="true",
        CARGO_TARGET_DIR=str(target),
        CARGO_INCREMENTAL="0",
        CARGO_PROFILE_DEV_DEBUG="0",
        CARGO_PROFILE_TEST_DEBUG="0",
        GIT_NO_LAZY_FETCH="1",
    )
    env.setdefault("CARGO_BUILD_JOBS", "2")

    def cargo(task: str, *args: str) -> None:
        subprocess.run(
            ["cargo", task, "--locked", "--offline", *args],
            cwd=upstream,
            env=env,
            check=True,
        )

    cargo("build", "-p", "gateway-platform", "--example", "orbit_matrix")
    binary = target / "debug/examples/orbit_matrix"
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            HERE / "compare.py",
            "--binary",
            binary,
            "--slot",
            ROOT / "terminal/slot",
            "--output",
            out / "messages",
            "--check",
        ],
        cwd=out,
        env=env,
        check=True,
    )
    cargo(
        "test",
        "-p",
        "gateway-upstream",
        "--test",
        "orbit_ws",
        "--",
        "--nocapture",
        "--test-threads=1",
    )
    verify_gateway(out, env)
    # Write the success marker only after all stages and exact counts pass.
    tested = [
        HERE / name
        for name in ("verify.py", "ws_fixture.py", "compare.py", "matrix.rs")
    ]
    tested.extend(
        ROOT / "crates/gateway/gateway-bin/src/proxy" / name
        for name in ("terminal_ws.rs", "terminal_ws/tests.rs", "ws_codec.rs")
    )
    tested.append(
        ROOT / "crates/gateway/gateway-upstream/src/unified/session_stores.rs"
    )
    src = ROOT / "crates/gateway/gateway-bin/src"
    tested.extend(
        src / path
        for path in (
            "terminal_slots.rs",
            "terminal_slots/client_admission.rs",
            "terminal_slots/payload.rs",
            "terminal_slots/payload/tests.rs",
            "terminal_slots/payload/history.rs",
            "terminal_slots/payload/history/tests.rs",
            "proxy/terminal_ws/guest.rs",
        )
    )
    tested.extend(
        path
        for path in sorted((ROOT / "terminal/slot").glob("*.py"))
        if not path.name.startswith("test_")
    )
    report = {
        "upstream": COMMIT,
        "gateway_checks_passed": list(GATEWAY_CHECKS),
        "messages": "messages/orbit-summary.json",
        "websocket_checks_passed": True,
        "live_provider": False,
        "inputs": {
            str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in tested
        },
    }
    create(out / "verified.json", json.dumps(report, indent=2) + "\n")
    print(f"PASS {out / 'verified.json'}", flush=True)


if __name__ == "__main__":
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    main()
