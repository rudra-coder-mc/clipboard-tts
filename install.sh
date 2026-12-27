#!/bin/bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== Installing Clipboard Text-to-Speech (Neural AI Voice) ==="

# 1. Install system dependencies (no longer requires tkinter; uses GTK4 + Libadwaita + LayerShell)
if command -v dnf &>/dev/null; then
    echo "• Installing system packages (Fedora)..."
    sudo dnf install -y \
        mpv ffmpeg wl-clipboard espeak-ng \
        python3-gobject python3-cairo python3-dbus \
        gtk4 libadwaita gtk4-layer-shell
elif command -v apt-get &>/dev/null; then
    echo "• Installing system packages (Ubuntu/Debian)..."
    sudo apt-get update -y
    sudo apt-get install -y \
        mpv ffmpeg wl-clipboard espeak-ng \
        python3-gi python3-cairo python3-dbus \
        gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gtk4layershell-1.0
elif command -v pacman &>/dev/null; then
    echo "• Installing system packages (Arch)..."
    sudo pacman -S --needed --noconfirm \
        mpv ffmpeg wl-clipboard espeak-ng \
        python-gobject python-cairo python-dbus \
        gtk4 libadwaita gtk4-layer-shell
else
    echo "⚠️ Unsupported package manager; install mpv, ffmpeg, wl-clipboard, espeak-ng, GTK4, Libadwaita, gtk4-layer-shell, PyGObject, PyCairo, and dbus-python manually."
fi

# 2. Verify Python GI/DBus runtime imports
python3 - <<'PY'
import cairo, dbus, gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
print("• Verified system Python GTK4/Libadwaita/Cairo/DBus bindings.")
PY

# 3. Install Kokoro-82M FP32 in an isolated Python 3.12 environment
echo "• Setting up isolated Kokoro-82M TTS environment..."
if ! command -v uv &>/dev/null; then
    echo "❌ 'uv' is required to manage the isolated Python 3.12 Kokoro venv."
    echo "   Install it from https://docs.astral.sh/uv/getting-started/installation/ and re-run ./install.sh."
    exit 1
fi

KOKORO_VENV="${XDG_DATA_HOME:-$HOME/.local/share}/clipboard-tts/kokoro-venv"
KOKORO_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/clipboard-tts/kokoro"
mkdir -p "$KOKORO_DIR"
if [ ! -x "$KOKORO_VENV/bin/python" ]; then
    uv venv --python 3.12 "$KOKORO_VENV"
fi
uv pip install --python "$KOKORO_VENV/bin/python" "kokoro-onnx>=0.6.1"

if [ ! -f "$KOKORO_DIR/kokoro-v1.0.onnx" ]; then
    curl -fL --retry 3 -o "$KOKORO_DIR/kokoro-v1.0.onnx" \
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.0.onnx"
fi
if [ ! -f "$KOKORO_DIR/voices-v1.0.bin" ]; then
    curl -fL --retry 3 -o "$KOKORO_DIR/voices-v1.0.bin" \
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/voices-v1.0.bin"
fi

# 4. Configure shortcuts, system tray widget, and systemd autostart
echo "• Configuring shortcuts and system autostart..."
bash "$APP_DIR/setup_shortcut.sh"

echo "=== Installation & Setup Complete! ==="
echo "Copy any text with Ctrl+C, then press Super + S or click the speaker icon in your system tray."
