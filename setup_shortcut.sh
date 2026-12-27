#!/bin/bash
set -e

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APPS_DIR="$HOME/.local/share/applications"
ICONS_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
AUTOSTART_DIR="$HOME/.config/autostart"
SYSTEMD_USER_DIR="$HOME/.config/systemd/user"

mkdir -p "$APPS_DIR"
mkdir -p "$ICONS_DIR"
mkdir -p "$AUTOSTART_DIR"
mkdir -p "$SYSTEMD_USER_DIR"

# Install custom app/tray icons
if [ -d "$APP_DIR/icons" ]; then
    cp -f "$APP_DIR/icons/"*.svg "$ICONS_DIR/"
    command -v gtk-update-icon-cache &>/dev/null && gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" &>/dev/null || true
fi

# 1. Desktop Entry for Application Launcher & KRunner (Alt+Space search)
DESKTOP_ENTRY="$APPS_DIR/clipboard-tts.desktop"

cat <<EOF > "$DESKTOP_ENTRY"
[Desktop Entry]
Type=Application
Name=Text-to-Speech & Voice Reader (AI TTS)
GenericName=Text to Voice Reader
Comment=High-quality neural text-to-speech reader for copied clipboard text and notes
Exec=/usr/bin/python3 $APP_DIR/tts_app.py
Icon=clipboard-tts
StartupWMClass=io.github.clipboardtts
Terminal=false
Categories=Utility;Audio;Office;Accessibility;
Keywords=tts;text to speech;voice;speech;read aloud;speak;clipboard;audio;reader;notes;
StartupNotify=false
Actions=SpeakClipboard;OpenReader;StopPlayback;

[Desktop Action SpeakClipboard]
Name=Read Copied Text Aloud (Super + S)
Exec=$APP_DIR/speak_clipboard.sh
Icon=media-playback-start

[Desktop Action OpenReader]
Name=Open Voice Reader & Text Box
Exec=/usr/bin/python3 $APP_DIR/tts_app.py --show
Icon=accessories-text-editor

[Desktop Action StopPlayback]
Name=Stop Reading
Exec=/usr/bin/python3 $APP_DIR/tts_app.py --stop
Icon=media-playback-stop
EOF

chmod +x "$DESKTOP_ENTRY"

# Alias desktop file matching the Wayland app_id so KDE Plasma's taskbar resolves the custom icon
APPID_ENTRY="$APPS_DIR/io.github.clipboardtts.desktop"
cat <<EOF > "$APPID_ENTRY"
[Desktop Entry]
Type=Application
Name=Text-to-Speech & Voice Reader (AI TTS)
Exec=/usr/bin/python3 $APP_DIR/tts_app.py --show
Icon=clipboard-tts
StartupWMClass=io.github.clipboardtts
Terminal=false
NoDisplay=true
EOF

# 2. Register Global Shortcut in KDE Plasma 6 (Super + S = Meta+S)
if command -v kwriteconfig6 &>/dev/null; then
    kwriteconfig6 --file kglobalshortcutsrc --group "services" --group "clipboard-tts.desktop" --key "_launch" "Meta+S,Meta+S,Speak Copied Text Aloud"
fi

if command -v kbuildsycoca6 &>/dev/null; then
    kbuildsycoca6 --noincremental || true
fi

# 3. Configure Autostart on Boot / Login (XDG Autostart & Systemd User Service)
# systemd is the sole daemon owner. Keeping a second XDG autostart entry here
# launches another tray item and races for the same IPC socket.
rm -f "$AUTOSTART_DIR/clipboard-tts.desktop"

SYSTEMD_SERVICE="$SYSTEMD_USER_DIR/clipboard-tts.service"
cat <<EOF > "$SYSTEMD_SERVICE"
[Unit]
Description=Clipboard Text-to-Speech Daemon (Neural AI)
After=graphical-session.target pipewire.service
PartOf=graphical-session.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 $APP_DIR/tts_app.py --daemon
Restart=on-failure
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=graphical-session.target
EOF

if command -v systemctl &>/dev/null; then
    systemctl --user daemon-reload || true
    systemctl --user reenable clipboard-tts.service || true
    systemctl --user restart clipboard-tts.service || true
fi

# 4. Create desktop launcher on ~/Desktop
DESKTOP_ICON="$HOME/Desktop/Text to Voice.desktop"
cp -f "$DESKTOP_ENTRY" "$DESKTOP_ICON"
chmod +x "$DESKTOP_ICON"
gio set "$DESKTOP_ICON" metadata::trusted true 2>/dev/null || true

echo "✅ Clipboard Text-to-Speech successfully configured and started:"
echo "   • Autostart on login enabled via systemd (graphical-session.target)"
echo "   • KDE Global Shortcut configured for Super + S (Meta+S)"
echo "   • Searchable in KRunner (Alt+Space) with keywords 'tts', 'voice', 'read aloud', etc."
echo "   • Bottom toolbar / system tray widget active"
echo "   • Desktop icon created at ~/Desktop/Text to Voice.desktop"
