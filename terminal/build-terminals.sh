#!/bin/sh
# Both PTY helpers are self-contained. Guests never need a Rust toolchain.
set -eu
cd "$(dirname "$0")/.."
if [ "$(uname -sm)" != "Darwin arm64" ]; then
    echo '本机终端版目前支持 Apple Silicon macOS。' >&2
    exit 1
fi
triple=aarch64-unknown-linux-musl
if [ ! -d "$(rustc --print target-libdir --target "$triple")" ]; then
    echo "请为当前 Rust 工具链安装 Linux ARM64 标准库。可执行 rustup target add $triple。" >&2
    exit 1
fi
target="${CARGO_TARGET_DIR:-$PWD/target}"
export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER=rust-lld
cargo build --release --locked --target-dir "$target" --manifest-path terminal/rust-host/Cargo.toml
cargo build --release --locked --target-dir "$target" --manifest-path terminal/rust-guest/Cargo.toml --target "$triple"
mkdir -p bin
install -m 755 "$target/release/kin-terminal-host" bin/.kin-terminal-host.next
install -m 755 "$target/$triple/release/kin-terminal-guest" bin/.kin-terminal-guest.next
mv -f bin/.kin-terminal-host.next bin/kin-terminal-host
mv -f bin/.kin-terminal-guest.next bin/kin-terminal-guest
echo '已构建 Mac 和虚拟机中的 Rust 终端。'
