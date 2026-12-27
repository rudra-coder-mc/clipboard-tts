# Clipboard Text-to-Speech (TTS) & Voice Reader for Linux

High-quality local text-to-speech reader for Linux (**Fedora / Ubuntu / Arch**; KDE Plasma 6 Wayland & X11). Speech is synthesized offline with **Kokoro-82M FP32** (`kokoro-v1.0.onnx`, default voice `af_heart`) inside an isolated Python 3.12 environment, chunked sentence-by-sentence so playback starts in ~1 second. Edge neural voices (optional) and `espeak-ng` provide automatic fallbacks.

Copy any text (`Ctrl + C`) and press **`Super + S`** (or click the system tray speaker icon) to hear it read aloud with a floating Dynamic Island HUD and live speed/skip controls.

---

## Key Features

- **Offline Neural Voice**: Kokoro-82M FP32 with 27 US & UK English presets, running in an isolated Python 3.12 virtualenv.
- **Instant Global Trigger (`Super + S`)**: Filtered kernel `/dev/input` listener (`select.poll()`) + fast newline-framed UNIX socket IPC in `$XDG_RUNTIME_DIR/clipboard-tts/daemon.sock` (`0o600`).
- **Floating Dynamic Island HUD**: Fixed-width GTK 4 + `gtk4-layer-shell` + Cairo pill with animated state indicator, sentence counter, **Prev / Pause / Next / Stop**, and live **- / speed / +** stepper (plus scroll wheel).
- **Native Wayland Dashboard (GTK 4 + Libadwaita)**: Clean dark editor with sentence highlighting, voice/speed/pitch controls, recent readings, and a bounded 75 MB sanitize log inspector.
- **Smart Speech Sanitizer**: Strips Markdown, HTML, code blocks, URLs, and full file paths before speaking while keeping plain text blocks readable.
- **System Tray Widget**: Native Freedesktop `StatusNotifierItem` with click-to-read/stop and right-click dashboard access.
- **Single-Owner Autostart**: Managed by `clipboard-tts.service` (`systemd --user`, `graphical-session.target`).

---

## Installation

```bash
git clone https://github.com/rudra-coder-mc/clipboard-tts.git
cd clipboard-tts
./install.sh
```

> **Note:** `install.sh` requires [`uv`](https://docs.astral.sh/uv/getting-started/installation/) to create the isolated Python 3.12 environment for `kokoro-onnx`, plus system GTK 4 / Libadwaita / `gtk4-layer-shell` / PyGObject / PyCairo / `dbus-python` packages (installed automatically on Fedora, Ubuntu/Debian, and Arch).

---

## Usage & CLI

| Action | Shortcut / Command |
| :--- | :--- |
| **Read copied text aloud** | Copy text (`Ctrl + C`) → press **`Super + S`** |
| **Pause / resume playback** | `PYTHONPATH=src python3 -m clipboard_tts --pause` |
| **Previous / next sentence** | `PYTHONPATH=src python3 -m clipboard_tts --prev` / `--next` |
| **Change speed live** | `PYTHONPATH=src python3 -m clipboard_tts --speed +10` (or `1.5x`) |
| **Stop playback** | `PYTHONPATH=src python3 -m clipboard_tts --stop` |
| **Reload `config.json`** | `PYTHONPATH=src python3 -m clipboard_tts --reload` |
| **Inspect last cleaned text** | `PYTHONPATH=src python3 -m clipboard_tts --last-log` |
| **Log storage / clear logs** | `PYTHONPATH=src python3 -m clipboard_tts --log-stats` / `--clear-logs` |
| **Check daemon status** | `PYTHONPATH=src python3 -m clipboard_tts --status` |
| **Open dashboard** | **`Alt + Space`** → `tts` → Enter, or `--show` |
| **CLI trigger script** | `./speak_clipboard.sh` |

## Service Management

```bash
systemctl --user status clipboard-tts.service
journalctl --user -u clipboard-tts.service -f
systemctl --user restart clipboard-tts.service
```

## Development & Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
python3 -m compileall -q src tests
```

## Project Structure

```text
clipboard-tts/
├── pyproject.toml
├── LICENSE
├── install.sh
├── setup_shortcut.sh
├── speak_clipboard.sh
├── packaging/
│   ├── desktop/            # .desktop entry templates
│   └── systemd/            # systemd user service template
├── src/clipboard_tts/
│   ├── cli.py              # argparse CLI client & launcher
│   ├── daemon.py           # GLib daemon orchestrator
│   ├── player.py           # TTSPlayer, lookahead cache, mpv IPC & fallbacks
│   ├── kokoro_client.py    # timeout-safe persistent worker client
│   ├── kokoro_worker.py    # isolated Python 3.12 Kokoro-82M ONNX worker
│   ├── sanitizer.py        # Markdown/HTML/path cleaner & bounded audit log
│   ├── chunking.py         # sentence-aware chunk splitting
│   ├── voices.py           # single source of truth for voices & rate math
│   ├── config.py           # XDG paths, 0o600 atomic JSON config & history
│   ├── clipboard.py        # wl-paste / xclip reader
│   ├── ipc.py              # framed UNIX socket server/client (0o600)
│   ├── subprocess_bridge.py# unified JSON-lines helper process manager
│   ├── evdev_listener.py   # filtered *kbd* Super+S listener (select.poll)
│   ├── tray.py             # StatusNotifierItem D-Bus integration
│   ├── logging_setup.py    # rotating diagnostic logger & exception hooks
│   ├── assets/icons/       # custom tray/app SVG icons
│   └── ui/
│       ├── hud_common.py   # shared easing, Cairo, font & stdin JSON helpers
│       ├── hud.py          # GTK4 LayerShell Dynamic Island overlay
│       ├── dashboard.py    # GTK4 + Libadwaita dashboard & log inspector
│       └── style.css       # extracted GTK stylesheet
└── tests/                  # stdlib unittest suite (also pytest-compatible)
```

## License

MIT License — see [LICENSE](LICENSE).
