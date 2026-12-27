#!/bin/bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APPS_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
ICONS_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/scalable/apps"
AUTOSTART_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

mkdir -p "$APPS_DIR" "$ICONS_DIR" "$AUTOSTART_DIR" "$SYSTEMD_USER_DIR"

# Install custom app/tray icons
ICON_SRC="$APP_DIR/src/clipboard_tts/assets/icons"
if [ -d "$ICON_SRC" ]; then
    cp -f "$ICON_SRC/"*.svg "$ICONS_DIR/"
    command -v gtk-update-icon-cache &>/dev/null && gtk-update-icon-cache -f -t "${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor" &>/dev/null || true
fi

render_template() {
    local src="$1"
    local dst="$2"
    sed "s|@APP_DIR@|$APP_DIR|g" "$src" > "$dst"
}

# 1. Desktop entries for launcher, KRunner, and Wayland app_id mapping
DESKTOP_ENTRY="$APPS_DIR/clipboard-tts.desktop"
render_template "$APP_DIR/packaging/desktop/clipboard-tts.desktop.in" "$DESKTOP_ENTRY"
chmod +x "$DESKTOP_ENTRY"

APPID_ENTRY="$APPS_DIR/io.github.clipboardtts.desktop"
render_template "$APP_DIR/packaging/desktop/io.github.clipboardtts.desktop.in" "$APPID_ENTRY"

# 2. Register Global Shortcut in KDE Plasma 6 (Super + S = Meta+S)
if command -v kwriteconfig6 &>/dev/null; then
    kwriteconfig6 --file kglobalshortcutsrc --group "services" --group "clipboard-tts.desktop" --key "_launch" "Meta+S,Meta+S,Speak Copied Text Aloud"
fi

if command -v kbuildsycoca6 &>/dev/null; then
    kbuildsycoca6 --noincremental || true
fi

# 3. systemd is the sole daemon owner (remove any legacy XDG autostart entry)
rm -f "$AUTOSTART_DIR/clipboard-tts.desktop"

SYSTEMD_SERVICE="$SYSTEMD_USER_DIR/clipboard-tts.service"
render_template "$APP_DIR/packaging/systemd/clipboard-tts.service.in" "$SYSTEMD_SERVICE"

if command -v systemctl &>/dev/null; then
    systemctl --user daemon-reload
    systemctl --user reenable clipboard-tts.service
    systemctl --user restart clipboard-tts.service
fi

# 4. Desktop launcher on ~/Desktop
if [ -d "$HOME/Desktop" ]; then
    DESKTOP_ICON="$HOME/Desktop/Text to Voice.desktop"
    cp -f "$DESKTOP_ENTRY" "$DESKTOP_ICON"
    chmod +x "$DESKTOP_ICON"
    gio set "$DESKTOP_ICON" metadata::trusted true 2>/dev/null || true
fi

echo "✅ Clipboard Text-to-Speech configured and restarted:"
echo "   • Systemd user service: clipboard-tts.service (graphical-session.target)"
echo "   • KDE global shortcut: Super + S (Meta+S)"
echo "   • KRunner keywords: tts, voice, read aloud, speak, clipboard"
