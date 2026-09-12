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

# 2. Install Python requirements
echo "• Installing Python TTS package..."
python3 -m pip install --user -r "$APP_DIR/requirements.txt"

# 3. Configure Shortcuts, System Tray Widget, and Autostart
echo "• Configuring shortcuts and system autostart..."
bash "$APP_DIR/setup_shortcut.sh"

echo "=== Installation & Setup Complete! ==="
echo "Try copying any text with Ctrl+C, then press Super + S or click the speaker icon in your bottom taskbar!"
