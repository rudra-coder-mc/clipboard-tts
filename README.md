# 🔊 Clipboard Text-to-Speech (TTS) & Voice Reader for Linux

Ultra-natural, high-speed neural AI Text-to-Speech reader and notepad for Linux (**Fedora / Ubuntu / Arch**; KDE Plasma 6 Wayland & X11), powered by **Microsoft Edge Neural Voice Synthesis** (`edge-tts`).

Select or copy any text anywhere (`Ctrl + C`) and simply press **`Super + S`** (or click the bottom taskbar speaker icon). The text is converted to natural human studio speech in ~1 second and played aloud with real-time HUD and pause/resume/stop controls!

---

## ✨ Key Features

- 🎙️ **Studio Neural AI Voices**: Powered by Microsoft Edge Neural TTS with crystal clear, lifelike human voices (Default: `en-US-JennyNeural`, with Guy, Sonia, Neerja, Ryan, and more). No API keys or paid accounts needed.
- ⌨️ **Instant Shortcut (`Super + S`)**: Press `Super + S` anywhere in any app (browser, code editor, PDF reader, Slack, Discord) to immediately read the copied text aloud.
- 📌 **KDE Panel / System Tray Widget**: Native Freedesktop StatusNotifierItem in your bottom toolbar:
  - **Click**: Instantly read current clipboard text (or stop playback if already speaking).
  - **Right-Click**: Open the full Voice Reader window & settings.
  - Dynamic status indicator (`audio-volume-high` when idle, `media-playback-start` when speaking).
- 💊 **Floating Modern HUD**: Non-intrusive, unfocusable status pill at the top of your screen showing speech preview and an instant **⏹ Stop** button. Automatically hides when finished.
- 🎛️ **Full-Featured GUI & Text Editor**:
  - Dark mode interface (Catppuccin Mocha theme).
  - Large text box to paste or edit text manually.
  - **Speed & Pitch sliders**: Fine-tune speech rate (-40% to +80%) and pitch (-40Hz to +40Hz).
  - **Voice selector**: Switch easily between female/male American, British, Indian, and Australian accents.
  - **Playback controls**: Play, Pause, Resume, Stop, and Clear.
  - **History Log**: Keeps recent readings for 1-click re-listening.
- ⚡ **Sub-Millisecond IPC & Direct Kernel Listener**: Dual-trigger system via direct Linux `/dev/input` evdev listener and fast UNIX domain socket IPC (`/tmp/clipboard_tts.sock`).
- 🚀 **Autostart on Boot / Login**: Managed via persistent systemd user service (`clipboard-tts.service`) and XDG Autostart.
- 🔍 **KRunner (`Alt + Space`) Search Integration**: Searchable by typing `tts`, `voice`, `speak`, `read aloud`, or `clipboard`.
- 🛡️ **Offline Fallback**: Automatically falls back to `espeak-ng` if internet is temporarily unavailable.

---

## 🚀 One-Line Installation

```bash
cd ~/Desktop/clipboard-tts
./install.sh
```

---

## 🛠️ How to Use

| Action | Shortcut / Trigger |
| :--- | :--- |
| **Read Copied Text Aloud** | Copy text (`Ctrl + C`) → Press **`Super + S`** |
| **System Tray Widget** | Click the speaker icon in your bottom taskbar |
| **Pause / Resume Playback** | Click **Pause / Resume** in GUI or send IPC signal |
| **Stop Playback** | Press **⏹ Stop** on floating HUD, tray widget, or GUI |
| **Open App & Text Box** | **`Alt + Space`** → Type `tts` → Press Enter |
| **Desktop Launcher** | Double-click **`Text to Voice`** on your Desktop |
| **Command Line Trigger** | `~/Desktop/clipboard-tts/speak_clipboard.sh` |

---

## ⚙️ Service Management

The app runs as a lightweight, background daemon managed by systemd:

```bash
# Check service status
systemctl --user status clipboard-tts.service

# View live service logs
journalctl --user -u clipboard-tts.service -f

# Restart the background daemon
systemctl --user restart clipboard-tts.service

# Stop or disable
systemctl --user stop clipboard-tts.service
```

---

## 📁 Repository Structure

```
clipboard-tts/
├── tts_app.py            # Core daemon, GUI, neural synthesis engine, HUD, and tray widget
├── speak_clipboard.sh    # Fast UNIX socket IPC trigger (<2ms)
├── setup_shortcut.sh     # Registers systemd autostart, KDE shortcut, and desktop icons
├── install.sh            # Automated installer for system dependencies & setup
├── requirements.txt      # Python dependencies (edge-tts)
└── README.md             # Documentation and guide
```

---

## 📄 License

MIT License. Designed for seamless productivity and voice workflows on Linux.
