#!/bin/sh
# Build the same UI and local binary shipped in the Apple Silicon package.
set -eu
cd "$(dirname "$0")/.."
if [ "$(uname -sm)" != "Darwin arm64" ]; then
    echo '本机终端版目前支持 Apple Silicon macOS。' >&2
    exit 1
fi
for tool in cargo node pnpm; do
    if ! command -v "$tool" > /dev/null; then
        echo "请先安装 $tool" >&2
        exit 1
    fi
done
case "$(pnpm --version)" in
    10.*) ;;
    *) echo '请使用 pnpm 10，例如 10.34.10。' >&2; exit 1 ;;
esac
sh terminal/build-terminals.sh
pnpm --dir web install --frozen-lockfile --ignore-scripts
pnpm --dir web run build
export CARGO_PROFILE_RELEASE_OPT_LEVEL=2
export CARGO_PROFILE_RELEASE_LTO=false
export CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
export CARGO_PROFILE_RELEASE_STRIP=symbols
export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-3}"
cargo build --release --locked -p gateway-bin --bin kin-gateway
mkdir -p bin
install -m 755 "${CARGO_TARGET_DIR:-target}/release/kin-gateway" bin/.kin-gateway.next
mv -f bin/.kin-gateway.next bin/kin-gateway
echo '构建完成。请双击「启动 Orbit.command」。'
