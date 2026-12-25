# 🔊 Clipboard Text-to-Speech (TTS) & Voice Reader for Linux

High-quality text-to-speech reader and notepad for Linux (**Fedora / Ubuntu / Arch**; KDE Plasma 6 Wayland & X11). Speech uses the local **Kokoro-82M FP32** ONNX engine (`kokoro-v1.0.onnx`, default voice `af_heart`) running inside an isolated Python 3.12 environment, so it stays fully offline and immune to OS Python upgrades. Long clipboard readings are chunked by sentence so playback starts in ~1 second. Edge neural voices (if installed) and `espeak-ng` remain fallbacks.

Select or copy any text anywhere (`Ctrl + C`) and simply press **`Super + S`** (or click the bottom taskbar speaker icon). The text is converted to natural human studio speech in ~1 second and played aloud with real-time HUD and pause/resume/stop controls!

---

## ✨ Key Features

- 🎙️ **High Quality Local Voice**: Kokoro-82M FP32 (`kokoro-v1.0.onnx`, 311 MB + `voices-v1.0.bin`, 27 MB) runs locally with 27 US & UK English voice presets. Long text is synthesized sentence-by-sentence so playback starts almost immediately.
- ⌨️ **Instant Shortcut (`Super + S`)**: Press `Super + S` anywhere in any app (browser, code editor, PDF reader, Slack, Discord) to immediately read the copied text aloud.
- 📌 **KDE Panel / System Tray Widget**: Native Freedesktop StatusNotifierItem in your bottom toolbar:
  - **Click**: Instantly read current clipboard text (or stop playback if already speaking).
  - **Right-Click**: Open the full Voice Reader window & settings.
  - Dynamic status indicator (`audio-volume-high` when idle, `media-playback-start` when speaking).
- 💊 **Floating Modern HUD**: Non-intrusive, unfocusable Dynamic Island pill at the top of your screen showing the active sentence and counter, plus **⏮ Prev**, **⏸/▶ Pause/Resume**, **⏭ Next**, live **- / speed / +** stepper (also supports mouse scroll), and **⏹ Stop** buttons. Automatically hides when finished.
- 🎛️ **Full-Featured GUI & Text Editor**:
  - Dark mode interface (Catppuccin Mocha theme).
  - Large text box to paste or edit text manually, with live highlighting of the active sentence.
  - **Speed & Pitch sliders**: Fine-tune speech rate (-40% to +80%) and pitch (-40Hz to +40Hz). Speed and voice changes apply live—current playback adjusts speed instantly via `mpv` IPC, and upcoming sentences regenerate automatically with the latest settings.
  - **Voice selector**: Switch easily between 27 US & UK English Kokoro voices (female & male).
  - **Speech Cleaner**: Strips Markdown, HTML, decorative symbols, emojis, and raw URL/file-path clutter before speaking (links keep the visible filename/label, code blocks are skipped while plain text blocks are read). Toggle anytime in settings.
  - **Bounded Debug Log**: Saves raw/cleaned pairs with rule counts and flagged leftovers under `~/.local/share/clipboard-tts/sanitize_logs/` with an automatic **75 MB** ceiling (oldest rotated logs pruned down to 85%).
  - **Playback controls**: Play, Prev, Pause, Resume, Next, Stop, and Clear.
  - **History Log**: Keeps recent readings for 1-click re-listening.
- ⚡ **Sub-Millisecond IPC & Direct Kernel Listener**: Dual-trigger system via direct Linux `/dev/input` evdev listener and fast UNIX domain socket IPC (`/tmp/clipboard_tts.sock`).
- 🚀 **Autostart on Boot / Login**: Managed by one persistent systemd user service (`clipboard-tts.service`) to keep a single tray item.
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
| **Pause / Resume Playback** | Click **Pause / Resume** on HUD/GUI or run `tts_app.py --pause` |
| **Previous / Next Sentence** | Click **Prev / Next** on HUD/GUI or run `tts_app.py --prev` / `--next` |
| **Change Speed Live** | Use HUD **- / +** buttons (or scroll), GUI slider/`-0.1x`/`+0.1x`, or `tts_app.py --speed +10` / `1.5x` |
| **Reload External Config** | Automatic on next reading/sentence, or run `tts_app.py --reload` |
| **Inspect Last Cleaned Speech** | Click **Inspect Last Clean** in GUI or run `tts_app.py --last-log` |
| **Log Storage / Clear Logs** | `tts_app.py --log-stats` / `tts_app.py --clear-logs` |
| **Check Playback Status** | `tts_app.py --status` |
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
├── tts_app.py            # Core daemon, GUI, Kokoro client, chunked playback, HUD, and tray widget
├── tts_sanitizer.py      # Speech cleaner (Markdown/HTML/paths/code blocks) & bounded debug logger
├── hud_overlay.py        # Animated GTK4 LayerShell Dynamic Island floating HUD
├── kokoro_worker.py      # Persistent Kokoro-82M FP32 worker (Python 3.12 venv)
├── speak_clipboard.sh    # Fast UNIX socket IPC trigger (<2ms)
├── setup_shortcut.sh     # Registers systemd autostart, KDE shortcut, and desktop icons
├── install.sh            # Automated installer for system dependencies, Kokoro venv, & models
├── requirements.txt      # Python dependency notes (kokoro-onnx, optional edge-tts)
└── README.md             # Documentation and guide
```

---

## 📄 License

MIT License. Designed for seamless productivity and voice workflows on Linux.
