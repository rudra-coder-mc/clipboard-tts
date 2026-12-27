#!/bin/bash
# Fast IPC trigger for Clipboard Text-to-Speech (Super + S)
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONPATH="$APP_DIR/src${PYTHONPATH:+:$PYTHONPATH}"
if [ -n "${XDG_RUNTIME_DIR:-}" ]; then
    SOCKET_PATH="$XDG_RUNTIME_DIR/clipboard-tts/daemon.sock"
else
    SOCKET_PATH="/tmp/clipboard-tts-$(id -u)/daemon.sock"
fi

# Ensure daemon is running (poll socket readiness briefly instead of blind sleep)
if ! [ -S "$SOCKET_PATH" ]; then
    python3 -m clipboard_tts --daemon >/dev/null 2>&1 &
    for _ in $(seq 1 20); do
        [ -S "$SOCKET_PATH" ] && break
        sleep 0.1
    done
fi

exec python3 -m clipboard_tts --speak
