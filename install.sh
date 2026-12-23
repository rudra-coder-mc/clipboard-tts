#!/bin/bash
set -e

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== Installing Clipboard Text-to-Speech (Neural AI Voice) ==="

# 1. Check / Install dependencies
if command -v dnf &>/dev/null; then
    echo "• Checking system packages (Fedora)..."
    sudo dnf install -y mpv ffmpeg wl-clipboard python3-tkinter python3-requests espeak-ng || true
elif command -v apt-get &>/dev/null; then
    echo "• Checking system packages (Ubuntu/Debian)..."
    sudo apt-get update -y && sudo apt-get install -y mpv ffmpeg wl-clipboard python3-tk python3-requests python3-dbus espeak-ng || true
elif command -v pacman &>/dev/null; then
    echo "• Checking system packages (Arch)..."
    sudo pacman -S --needed --noconfirm mpv ffmpeg wl-clipboard tk python-requests python-dbus espeak-ng || true
fi

# 2. Install Kokoro-82M FP32 in an isolated Python 3.12 environment
echo "• Installing isolated Kokoro-82M TTS environment..."
if ! command -v uv &>/dev/null; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="$HOME/.local/bin:$PATH"
KOKORO_VENV="$HOME/.local/share/clipboard-tts/kokoro-venv"
KOKORO_DIR="$HOME/.local/share/clipboard-tts/kokoro"
mkdir -p "$KOKORO_DIR"
uv venv --python 3.12 "$KOKORO_VENV"
uv pip install --python "$KOKORO_VENV/bin/python" kokoro-onnx
if [ ! -f "$KOKORO_DIR/kokoro-v1.0.onnx" ]; then
    curl -fL --retry 3 -o "$KOKORO_DIR/kokoro-v1.0.onnx" \
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.0.onnx"
fi
if [ ! -f "$KOKORO_DIR/voices-v1.0.bin" ]; then
    curl -fL --retry 3 -o "$KOKORO_DIR/voices-v1.0.bin" \
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/voices-v1.0.bin"
fi

# 3. Configure Shortcuts, System Tray Widget, and Autostart
echo "• Configuring shortcuts and system autostart..."
bash "$APP_DIR/setup_shortcut.sh"

echo "=== Installation & Setup Complete! ==="
echo "Try copying any text with Ctrl+C, then press Super + S or click the speaker icon in your bottom taskbar!"
