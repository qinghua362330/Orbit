#!/bin/zsh
set -eu
cd "$(dirname "$0")"
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
export PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
printf '将退出本机 Orbit 网关并关闭它启动的虚拟机。先保存终端工作并结束对话。继续退出？[y/N] '
read -r answer
case "$answer" in
  y|Y|yes|YES) exec python3 -B terminal/run.py --stop ;;
  *) printf '保持原状。\n' ;;
esac
