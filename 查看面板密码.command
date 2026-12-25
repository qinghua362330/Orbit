#!/bin/zsh
set -eu
cd "$(dirname "$0")"
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
export PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
exec python3 -B terminal/run.py --password
