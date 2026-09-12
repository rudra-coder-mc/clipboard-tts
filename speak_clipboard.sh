#!/bin/bash
# Trigger script for Clipboard Text-to-Speech (Super + S)
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOCKET_PATH="/tmp/clipboard_tts.sock"

# 1. If socket exists and daemon is alive, send fast IPC trigger
if [ -S "$SOCKET_PATH" ]; then
    if python3 -c "
import socket, sys
try:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1.5)
    s.connect('$SOCKET_PATH')
    s.sendall(b'SPEAK\n')
    res = s.recv(1024)
    s.close()
    sys.exit(0)
except Exception:
    sys.exit(1)
" 2>/dev/null; then
        exit 0
    fi
fi

# 2. If daemon not running, start it in background and trigger
python3 "$APP_DIR/tts_app.py" --daemon &
sleep 0.5
python3 "$APP_DIR/tts_app.py" --speak
