#!/data/data/com.termux/files/usr/bin/bash
# Discord Voice Relay 起動 (Android / Termux)。停止は Ctrl+C。
set -e
cd "$(dirname "$0")"
exec python run_relay.py "$@"
