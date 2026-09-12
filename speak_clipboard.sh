#!/bin/bash
# Fast IPC trigger for Clipboard Text-to-Speech (Super + S)
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOCKET_PATH="/tmp/clipboard_tts.sock"

# If socket is not running, ensure daemon starts
if ! [ -S "$SOCKET_PATH" ] || ! python3 -c "import socket; s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(0.5); s.connect('$SOCKET_PATH'); s.sendall(b'PING\n'); res = s.recv(1024); s.close()" 2>/dev/null; then
    python3 "$APP_DIR/tts_app.py" --daemon &
    sleep 0.4
fi

# Send speak trigger with current clipboard content
python3 "$APP_DIR/tts_app.py" --speak
