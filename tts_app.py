#!/usr/bin/env python3
"""
🔊 Clipboard Text-to-Speech (TTS) & Voice Reader for Linux
KDE Plasma 6 (Wayland & X11) - Powered by Microsoft Edge Neural Voices

Features:
- Ultra-natural studio neural voices (Jenny, Guy, Sonia, Neerja, etc.)
- 1-click & global shortcut (Super + S) to read copied text
- KDE Plasma System Tray / Bottom Panel StatusNotifierItem widget
- Floating borderless mini-HUD overlay showing playback status & instant stop
- Full GUI with text editor, speed/pitch controls, voice selector, and history
- UNIX socket IPC and direct evdev kernel shortcut listener
- Systemd user service & XDG autostart
"""

import os
import sys
import time
import json
import socket
import signal
import asyncio
import threading
import subprocess
import glob
import select
import struct
import base64
import tkinter as tk
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

# Path configurations
APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.expanduser("~/.config/clipboard-tts")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
HISTORY_FILE = os.path.join(CONFIG_DIR, "history.json")
CACHE_DIR = os.path.expanduser("~/.cache/clipboard-tts")
SOCKET_PATH = "/tmp/clipboard_tts.sock"

os.makedirs(CONFIG_DIR, exist_ok=True)
os.makedirs(CACHE_DIR, exist_ok=True)

# Pre-defined natural neural voices
VOICES = {
    "en-US-JennyNeural": "Jenny (US Female - Natural Studio)",
    "en-US-GuyNeural": "Guy (US Male - Natural Studio)",
    "en-US-AriaNeural": "Aria (US Female - Expressive)",
    "en-US-ChristopherNeural": "Christopher (US Male - Professional)",
    "en-GB-SoniaNeural": "Sonia (UK Female - British)",
    "en-GB-RyanNeural": "Ryan (UK Male - British)",
    "en-IN-NeerjaNeural": "Neerja (India Female - Indian English)",
    "en-IN-PrabhatNeural": "Prabhat (India Male - Indian English)",
    "en-AU-NatashaNeural": "Natasha (Australia Female)",
    "en-CA-ClaraNeural": "Clara (Canada Female)",
}

DEFAULT_CONFIG = {
    "voice": "en-US-JennyNeural",
    "rate": 0,       # -50% to +100%
    "pitch": 0,      # -50Hz to +50Hz
    "show_hud": True,
    "shortcut": "Super+S",
    "history_limit": 50,
}


def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                merged = DEFAULT_CONFIG.copy()
                merged.update(cfg)
                return merged
        except Exception:
            pass
    return DEFAULT_CONFIG.copy()


def save_config(cfg):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception as e:
        print(f"Error saving config: {e}", flush=True)


def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []


def save_history(history, limit=50):
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history[:limit], f, indent=2)
    except Exception as e:
        print(f"Error saving history: {e}", flush=True)


def get_clipboard_text():
    """Retrieve copied text using wl-paste (Wayland) or xclip (X11)."""
    # 1. Wayland wl-paste
    try:
        res = subprocess.run(
            ["wl-paste", "--no-newline"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=1.5,
            text=True
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass

    try:
        res = subprocess.run(
            ["wl-paste", "-t", "text/plain"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=1.5,
            text=True
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass

    # 2. X11 xclip
    try:
        res = subprocess.run(
            ["xclip", "-selection", "clipboard", "-o"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=1.5,
            text=True
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass

    return ""


class TTSPlayer:
    """
    Handles audio synthesis via edge-tts (or espeak-ng fallback)
    and playback control via mpv subprocess (play, pause, resume, stop).
    """
    STATE_IDLE = "IDLE"
    STATE_SYNTHESIZING = "SYNTHESIZING"
    STATE_PLAYING = "PLAYING"
    STATE_PAUSED = "PAUSED"

    def __init__(self, on_state_change=None):
        self.state = self.STATE_IDLE
        self.on_state_change = on_state_change
        self.current_process = None
        self.current_text = ""
        self.lock = threading.Lock()
        self._cancel_flag = False

    def set_state(self, new_state, extra_info=""):
        with self.lock:
            self.state = new_state
        if self.on_state_change:
            self.on_state_change(new_state, extra_info)

    def is_active(self):
        return self.state in (self.STATE_SYNTHESIZING, self.STATE_PLAYING, self.STATE_PAUSED)

    def stop(self):
        """Immediately stop any active synthesis and audio playback."""
        self._cancel_flag = True
        with self.lock:
            if self.current_process:
                try:
                    if self.state == self.STATE_PAUSED:
                        os.kill(self.current_process.pid, signal.SIGCONT)
                    self.current_process.terminate()
                    self.current_process.wait(timeout=0.4)
                except Exception:
                    try:
                        self.current_process.kill()
                    except Exception:
                        pass
                self.current_process = None
        print("[TTS] Playback stopped.", flush=True)
        self.set_state(self.STATE_IDLE)

    def toggle_pause(self):
        """Toggle pause/resume of active audio playback."""
        with self.lock:
            if not self.current_process or self.state not in (self.STATE_PLAYING, self.STATE_PAUSED):
                return
            if self.state == self.STATE_PLAYING:
                try:
                    os.kill(self.current_process.pid, signal.SIGSTOP)
                    self.state = self.STATE_PAUSED
                    print("[TTS] Playback paused.", flush=True)
                except Exception as e:
                    print(f"Pause error: {e}", flush=True)
            elif self.state == self.STATE_PAUSED:
                try:
                    os.kill(self.current_process.pid, signal.SIGCONT)
                    self.state = self.STATE_PLAYING
                    print("[TTS] Playback resumed.", flush=True)
                except Exception as e:
                    print(f"Resume error: {e}", flush=True)

        if self.on_state_change:
            self.on_state_change(self.state, self.current_text)

    def speak(self, text, voice="en-US-JennyNeural", rate_percent=0, pitch_hz=0):
        """Speak given text in a background thread."""
        text = text.strip()
        if not text:
            return

        self.stop()
        self._cancel_flag = False
        self.current_text = text

        def worker():
            words_count = len(text.split())
            print(f"[TTS] Synthesizing {words_count} words using {voice} (rate: {rate_percent:+d}%, pitch: {pitch_hz:+d}Hz)...", flush=True)
            self.set_state(self.STATE_SYNTHESIZING, text)
            out_file = os.path.join(CACHE_DIR, f"speech_{int(time.time()*1000)}.mp3")

            rate_str = f"{rate_percent:+d}%" if rate_percent != 0 else "+0%"
            pitch_str = f"{pitch_hz:+d}Hz" if pitch_hz != 0 else "+0Hz"

            t0 = time.time()
            success = False
            # 1. Primary Engine: edge-tts (Neural studio quality)
            try:
                import edge_tts

                async def _synth():
                    comm = edge_tts.Communicate(text, voice, rate=rate_str, pitch=pitch_str)
                    await comm.save(out_file)

                asyncio.run(_synth())
                if os.path.exists(out_file) and os.path.getsize(out_file) > 100:
                    success = True
                    synth_time = time.time() - t0
                    print(f"[TTS] Neural synthesis complete in {synth_time:.2f}s ({os.path.getsize(out_file)/1024:.1f} KB)", flush=True)
            except Exception as e:
                print(f"[TTS] edge-tts error: {e}", flush=True)

            if self._cancel_flag:
                try:
                    if os.path.exists(out_file):
                        os.remove(out_file)
                except Exception:
                    pass
                self.set_state(self.STATE_IDLE)
                return

            # 2. Offline fallback: espeak-ng if edge-tts failed
            if not success:
                print("[TTS] Falling back to offline engine (espeak-ng)...", flush=True)
                wav_file = os.path.join(CACHE_DIR, f"speech_{int(time.time()*1000)}.wav")
                try:
                    subprocess.run(["espeak-ng", "-w", wav_file, text], timeout=15, check=True)
                    out_file = wav_file
                    success = True
                except Exception as e2:
                    print(f"[TTS] espeak-ng fallback failed: {e2}", flush=True)

            if not success or self._cancel_flag:
                self.set_state(self.STATE_IDLE)
                return

            # 3. Play audio via mpv
            self.set_state(self.STATE_PLAYING, text)
            print(f"[TTS] Starting audio playback...", flush=True)
            try:
                proc = subprocess.Popen(
                    ["mpv", "--no-video", "--really-quiet", out_file],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
                with self.lock:
                    self.current_process = proc

                proc.wait()
                print("[TTS] Playback finished.", flush=True)
            except Exception as e:
                print(f"[TTS] Playback error: {e}", flush=True)
            finally:
                with self.lock:
                    self.current_process = None
                try:
                    if os.path.exists(out_file):
                        os.remove(out_file)
                except Exception:
                    pass
                self.set_state(self.STATE_IDLE)

        threading.Thread(target=worker, daemon=True).start()


# Top-level DBus class for StatusNotifierItem (KDE Plasma 6 system tray)
import dbus
import dbus.service
import dbus.mainloop.glib


class TTSSystemTraySNI(dbus.service.Object):
    def __init__(self, bus, app):
        self.app = app
        self.bus = bus
        super().__init__(bus, "/StatusNotifierItem")

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii", out_signature="")
    def Activate(self, x, y):
        self.app.root.after(0, self.app.on_tray_click)

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii", out_signature="")
    def SecondaryActivate(self, x, y):
        self.app.root.after(0, self.app.show_window)

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii", out_signature="")
    def ContextMenu(self, x, y):
        self.app.root.after(0, self.app.show_window)

    @dbus.service.signal("org.kde.StatusNotifierItem")
    def NewIcon(self):
        pass

    @dbus.service.signal("org.kde.StatusNotifierItem")
    def NewToolTip(self):
        pass

    @dbus.service.signal("org.kde.StatusNotifierItem", signature="s")
    def NewStatus(self, status):
        pass

    @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="ss", out_signature="v")
    def Get(self, iface, prop):
        return self.GetAll(iface).get(prop, "")

    @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="s", out_signature="a{sv}")
    def GetAll(self, iface):
        is_active = self.app.player.is_active()
        icon = "media-playback-start" if is_active else "audio-volume-high"
        status = "NeedsAttention" if is_active else "Active"
        tip_title = "Text-to-Speech (Super + S)"
        tip_text = "🔊 Speaking text... (Click to stop)" if is_active else "🔊 Click to speak copied text (Super+S)\nRight-click to open reader"

        return {
            "Category": "ApplicationStatus",
            "Id": "clipboard-tts",
            "Title": "Text to Speech Reader",
            "Status": status,
            "IconName": icon,
            "OverlayIconName": "",
            "AttentionIconName": "media-playback-start",
            "AttentionMovieName": "",
            "IconThemePath": "",
            "ItemIsMenu": False,
            "ToolTip": dbus.Struct(
                (icon, dbus.Array([], signature="(iiay)"), tip_title, tip_text),
                signature="sa(iiay)ss"
            ),
        }


class FloatingHud:
    """
    Sleek, borderless pill overlay positioned at top-center of screen.
    Unfocusable so it never steals focus from the user's active editor/browser.
    """
    def __init__(self, root, on_stop=None, on_click=None):
        self.root = root
        self.on_stop = on_stop
        self.on_click = on_click
        self.window = tk.Toplevel(root)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)

        try:
            self.window.wm_attributes("-type", "notification")
        except Exception:
            pass

        self.frame = tk.Frame(self.window, bg="#181825", highlightthickness=2, highlightbackground="#89b4fa", cursor="hand2")
        self.frame.pack(fill="both", expand=True)

        self.icon_lbl = tk.Label(self.frame, text="🔊", font=("Sans", 13), bg="#181825", fg="#89b4fa")
        self.icon_lbl.pack(side="left", padx=(12, 6), pady=6)

        self.text_lbl = tk.Label(self.frame, text="", font=("Sans", 10, "bold"), bg="#181825", fg="#cdd6f4")
        self.text_lbl.pack(side="left", padx=(0, 10), pady=6)

        self.stop_btn = tk.Label(
            self.frame,
            text="⏹ Stop",
            font=("Sans", 9, "bold"),
            bg="#313244",
            fg="#f38ba8",
            padx=8,
            pady=3,
            cursor="hand2"
        )
        self.stop_btn.pack(side="right", padx=(0, 10), pady=6)
        self.stop_btn.bind("<Button-1>", lambda e: self.on_stop() if self.on_stop else None)
        self.stop_btn.bind("<Enter>", lambda e: self.stop_btn.config(bg="#f38ba8", fg="#181825"))
        self.stop_btn.bind("<Leave>", lambda e: self.stop_btn.config(bg="#313244", fg="#f38ba8"))

        if self.on_click:
            self.frame.bind("<Button-1>", lambda e: self.on_click())
            self.icon_lbl.bind("<Button-1>", lambda e: self.on_click())
            self.text_lbl.bind("<Button-1>", lambda e: self.on_click())

        self.hide_timer = None

    def _center(self, width, height):
        screen_w = self.window.winfo_screenwidth()
        x = (screen_w - width) // 2
        y = 35
        self.window.geometry(f"{width}x{height}+{x}+{y}")

    def show(self, text, state=TTSPlayer.STATE_PLAYING):
        if self.hide_timer:
            self.window.after_cancel(self.hide_timer)
            self.hide_timer = None

        snippet = text.replace("\n", " ").strip()
        if len(snippet) > 42:
            snippet = snippet[:40] + "..."

        if state == TTSPlayer.STATE_SYNTHESIZING:
            self.icon_lbl.config(text="⚡", fg="#f9e2af")
            self.text_lbl.config(text="Generating Natural Voice...", fg="#f9e2af")
            self.frame.config(highlightbackground="#f9e2af")
        elif state == TTSPlayer.STATE_PAUSED:
            self.icon_lbl.config(text="⏸️", fg="#fab387")
            self.text_lbl.config(text=f"Paused: \"{snippet}\"", fg="#fab387")
            self.frame.config(highlightbackground="#fab387")
        else:
            self.icon_lbl.config(text="🔊", fg="#a6e3a1")
            self.text_lbl.config(text=f"Speaking: \"{snippet}\"", fg="#cdd6f4")
            self.frame.config(highlightbackground="#a6e3a1")

        self._center(460, 44)
        self.window.deiconify()
        self.window.lift()
        self.window.attributes("-topmost", True)

    def show_toast(self, message, icon="ℹ️", duration_ms=2500):
        if self.hide_timer:
            self.window.after_cancel(self.hide_timer)
        self.icon_lbl.config(text=icon, fg="#89b4fa")
        self.text_lbl.config(text=message, fg="#cdd6f4")
        self.frame.config(highlightbackground="#89b4fa")
        self._center(440, 44)
        self.window.deiconify()
        self.window.lift()
        self.window.attributes("-topmost", True)
        self.hide_timer = self.window.after(duration_ms, self.hide)

    def hide(self):
        self.window.withdraw()


class TTSAppWindow:
    """Main Application GUI, daemon server, and system integrations."""
    def __init__(self, root, start_minimized=False):
        self.root = root
        self.root.title("Text-to-Speech & Voice Reader (Neural AI)")
        self.root.geometry("820x620")
        self.root.minsize(680, 500)

        # Style colors (Catppuccin Mocha modern theme)
        self.bg_color = "#1e1e2e"
        self.surface_color = "#313244"
        self.fg_color = "#cdd6f4"
        self.accent_color = "#89b4fa"
        self.green_color = "#a6e3a1"
        self.red_color = "#f38ba8"
        self.yellow_color = "#f9e2af"
        self.root.configure(bg=self.bg_color)

        self.config = load_config()
        self.history = load_history()

        self.player = TTSPlayer(on_state_change=self.on_player_state_change)
        self.hud = FloatingHud(self.root, on_stop=self.player.stop, on_click=self.show_window)
        self.tray_sni = None
        self.tray_bus = None
        self.tray_bus_name = None
        self.tray_glib_loop = None

        self._build_ui()
        self._start_socket_server()
        self._start_evdev_listener()
        self._start_tray_icon()

        if start_minimized:
            self.root.withdraw()
        else:
            self.root.deiconify()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        print(f"[TTS Daemon] Initialized successfully with voice '{self.config.get('voice')}'", flush=True)

    def _build_ui(self):
        main = tk.Frame(self.root, bg=self.bg_color)
        main.pack(fill="both", expand=True, padx=16, pady=14)

        # 1. Header Bar
        header = tk.Frame(main, bg=self.bg_color)
        header.pack(fill="x", pady=(0, 10))

        title_lbl = tk.Label(
            header,
            text="🔊 Text-to-Speech & Voice Reader",
            font=("Sans", 16, "bold"),
            bg=self.bg_color,
            fg=self.accent_color
        )
        title_lbl.pack(side="left")

        self.status_badge = tk.Label(
            header,
            text="● Idle",
            font=("Sans", 10, "bold"),
            bg="#24273a",
            fg="#a6adc8",
            padx=10,
            pady=4,
            relief="flat"
        )
        self.status_badge.pack(side="left", padx=12)

        shortcut_hint = tk.Label(
            header,
            text="Shortcut: Super + S",
            font=("Sans", 9, "bold"),
            bg=self.surface_color,
            fg="#bac2de",
            padx=10,
            pady=4,
            cursor="hand2"
        )
        shortcut_hint.pack(side="right")
        shortcut_hint.bind("<Button-1>", lambda e: self.read_clipboard())

        # 2. Primary Action Bar
        toolbar = tk.Frame(main, bg=self.surface_color, padx=8, pady=8)
        toolbar.pack(fill="x", pady=(0, 10))

        self.btn_paste_speak = tk.Button(
            toolbar,
            text="📋 Read Copied Text (Paste & Speak)",
            font=("Sans", 10, "bold"),
            bg=self.accent_color,
            fg="#11111b",
            activebackground="#b4befe",
            activeforeground="#11111b",
            relief="flat",
            padx=14,
            pady=6,
            cursor="hand2",
            command=self.read_clipboard
        )
        self.btn_paste_speak.pack(side="left", padx=(0, 8))

        self.btn_speak_text = tk.Button(
            toolbar,
            text="▶️ Speak Editor",
            font=("Sans", 10, "bold"),
            bg="#45475a",
            fg="#cdd6f4",
            activebackground="#585b70",
            relief="flat",
            padx=12,
            pady=6,
            cursor="hand2",
            command=self.speak_editor_text
        )
        self.btn_speak_text.pack(side="left", padx=(0, 8))

        self.btn_pause = tk.Button(
            toolbar,
            text="⏸️ Pause",
            font=("Sans", 10, "bold"),
            bg="#45475a",
            fg="#cdd6f4",
            activebackground="#585b70",
            relief="flat",
            padx=10,
            pady=6,
            cursor="hand2",
            command=self.player.toggle_pause
        )
        self.btn_pause.pack(side="left", padx=(0, 8))

        self.btn_stop = tk.Button(
            toolbar,
            text="⏹️ Stop",
            font=("Sans", 10, "bold"),
            bg="#45475a",
            fg=self.red_color,
            activebackground="#585b70",
            relief="flat",
            padx=10,
            pady=6,
            cursor="hand2",
            command=self.player.stop
        )
        self.btn_stop.pack(side="left", padx=(0, 8))

        btn_clear = tk.Button(
            toolbar,
            text="🧹 Clear",
            font=("Sans", 10),
            bg="#45475a",
            fg="#a6adc8",
            relief="flat",
            padx=10,
            pady=6,
            cursor="hand2",
            command=self.clear_editor
        )
        btn_clear.pack(side="right")

        # 3. Main Split View: Text Editor & Settings/History
        content_frame = tk.Frame(main, bg=self.bg_color)
        content_frame.pack(fill="both", expand=True)

        # Left Column: Scrolled Text Box
        left_box = tk.Frame(content_frame, bg=self.bg_color)
        left_box.pack(side="left", fill="both", expand=True, padx=(0, 10))

        editor_lbl = tk.Label(left_box, text="Text Box (Type or paste text to speak):", font=("Sans", 9, "bold"), bg=self.bg_color, fg="#a6adc8")
        editor_lbl.pack(anchor="w", pady=(0, 4))

        self.text_editor = ScrolledText(
            left_box,
            font=("Sans", 11),
            bg="#181825",
            fg="#cdd6f4",
            insertbackground="#89b4fa",
            selectbackground="#45475a",
            selectforeground="#cdd6f4",
            wrap="word",
            relief="flat",
            bd=8
        )
        self.text_editor.pack(fill="both", expand=True)
        self.text_editor.bind("<KeyRelease>", self.update_word_count)

        self.info_lbl = tk.Label(left_box, text="0 words | 0 characters", font=("Sans", 9), bg=self.bg_color, fg="#6c7086")
        self.info_lbl.pack(anchor="w", pady=(4, 0))

        # Right Column: Voice Controls & History
        right_box = tk.Frame(content_frame, bg=self.surface_color, width=280)
        right_box.pack(side="right", fill="y")
        right_box.pack_propagate(False)

        # Settings Card
        settings_card = tk.Frame(right_box, bg=self.surface_color, padx=12, pady=10)
        settings_card.pack(fill="x")

        tk.Label(settings_card, text="🎙️ Voice Engine Preset", font=("Sans", 10, "bold"), bg=self.surface_color, fg=self.accent_color).pack(anchor="w", pady=(0, 6))

        self.voice_var = tk.StringVar(value=self.config.get("voice", "en-US-JennyNeural"))
        voice_dropdown_values = list(VOICES.keys())
        self.voice_cb = ttk.Combobox(settings_card, textvariable=self.voice_var, values=voice_dropdown_values, state="readonly", font=("Sans", 9))
        self.voice_cb.pack(fill="x", pady=(0, 12))
        self.voice_cb.bind("<<ComboboxSelected>>", self.on_config_change)

        # Speed / Rate Slider
        tk.Label(settings_card, text="⚡ Speech Speed / Rate", font=("Sans", 9, "bold"), bg=self.surface_color, fg="#cdd6f4").pack(anchor="w")
        self.rate_val_lbl = tk.Label(settings_card, text=f"{self.config.get('rate', 0):+d}% (Normal)", font=("Sans", 8), bg=self.surface_color, fg="#a6adc8")
        self.rate_val_lbl.pack(anchor="w", pady=(0, 2))

        self.rate_scale = tk.Scale(
            settings_card,
            from_=-40,
            to=80,
            orient="horizontal",
            resolution=5,
            bg=self.surface_color,
            fg="#cdd6f4",
            troughcolor="#1e1e2e",
            highlightthickness=0,
            showvalue=0,
            command=self.on_rate_change
        )
        self.rate_scale.set(self.config.get("rate", 0))
        self.rate_scale.pack(fill="x", pady=(0, 12))

        # Pitch Slider
        tk.Label(settings_card, text="🎵 Voice Pitch", font=("Sans", 9, "bold"), bg=self.surface_color, fg="#cdd6f4").pack(anchor="w")
        self.pitch_val_lbl = tk.Label(settings_card, text=f"{self.config.get('pitch', 0):+d}Hz", font=("Sans", 8), bg=self.surface_color, fg="#a6adc8")
        self.pitch_val_lbl.pack(anchor="w", pady=(0, 2))

        self.pitch_scale = tk.Scale(
            settings_card,
            from_=-40,
            to=40,
            orient="horizontal",
            resolution=5,
            bg=self.surface_color,
            fg="#cdd6f4",
            troughcolor="#1e1e2e",
            highlightthickness=0,
            showvalue=0,
            command=self.on_pitch_change
        )
        self.pitch_scale.set(self.config.get("pitch", 0))
        self.pitch_scale.pack(fill="x", pady=(0, 12))

        # Floating HUD Checkbox
        self.hud_var = tk.BooleanVar(value=self.config.get("show_hud", True))
        hud_cb = tk.Checkbutton(
            settings_card,
            text="Show floating HUD when speaking",
            variable=self.hud_var,
            bg=self.surface_color,
            fg="#cdd6f4",
            selectcolor="#1e1e2e",
            activebackground=self.surface_color,
            command=self.on_config_change
        )
        hud_cb.pack(anchor="w", pady=(0, 10))

        # History Card
        hist_card = tk.Frame(right_box, bg=self.surface_color, padx=12, pady=8)
        hist_card.pack(fill="both", expand=True)

        hist_header = tk.Frame(hist_card, bg=self.surface_color)
        hist_header.pack(fill="x", pady=(0, 4))
        tk.Label(hist_header, text="🕒 Recent Readings", font=("Sans", 9, "bold"), bg=self.surface_color, fg="#a6adc8").pack(side="left")

        btn_clear_hist = tk.Label(hist_header, text="Clear", font=("Sans", 8), bg=self.surface_color, fg="#6c7086", cursor="hand2")
        btn_clear_hist.pack(side="right")
        btn_clear_hist.bind("<Button-1>", lambda e: self.clear_history())

        self.hist_listbox = tk.Listbox(
            hist_card,
            font=("Sans", 8),
            bg="#181825",
            fg="#cdd6f4",
            selectbackground="#45475a",
            selectforeground="#89b4fa",
            relief="flat",
            bd=4
        )
        self.hist_listbox.pack(fill="both", expand=True)
        self.hist_listbox.bind("<Double-Button-1>", self.load_history_item)
        self._refresh_history_ui()

    def update_word_count(self, event=None):
        content = self.text_editor.get("1.0", "end-1c").strip()
        words = len(content.split()) if content else 0
        chars = len(content)
        self.info_lbl.config(text=f"{words} words | {chars} characters")

    def on_rate_change(self, val):
        v = int(float(val))
        label = f"{v:+d}%" if v != 0 else "0% (Normal)"
        self.rate_val_lbl.config(text=label)
        self.config["rate"] = v
        save_config(self.config)

    def on_pitch_change(self, val):
        v = int(float(val))
        label = f"{v:+d}Hz" if v != 0 else "0Hz (Normal)"
        self.pitch_val_lbl.config(text=label)
        self.config["pitch"] = v
        save_config(self.config)

    def on_config_change(self, event=None):
        self.config["voice"] = self.voice_var.get()
        self.config["show_hud"] = self.hud_var.get()
        save_config(self.config)

    def on_player_state_change(self, state, extra_info=""):
        def update():
            self._update_tray()
            if state == TTSPlayer.STATE_PLAYING:
                self.status_badge.config(text="● Speaking...", fg=self.green_color, bg="#1c3024")
                self.btn_pause.config(text="⏸️ Pause")
                if self.config.get("show_hud", True):
                    self.hud.show(extra_info, state)
            elif state == TTSPlayer.STATE_SYNTHESIZING:
                self.status_badge.config(text="⚡ Synthesizing...", fg=self.yellow_color, bg="#332a18")
                if self.config.get("show_hud", True):
                    self.hud.show(extra_info, state)
            elif state == TTSPlayer.STATE_PAUSED:
                self.status_badge.config(text="⏸️ Paused", fg="#fab387", bg="#33251a")
                self.btn_pause.config(text="▶️ Resume")
                if self.config.get("show_hud", True):
                    self.hud.show(extra_info, state)
            else:
                self.status_badge.config(text="● Idle", fg="#a6adc8", bg="#24273a")
                self.btn_pause.config(text="⏸️ Pause")
                self.hud.hide()

        self.root.after(0, update)

    def _update_tray(self):
        if self.tray_sni:
            try:
                self.tray_sni.NewIcon()
                self.tray_sni.NewToolTip()
                is_active = self.player.is_active()
                self.tray_sni.NewStatus("NeedsAttention" if is_active else "Active")
            except Exception:
                pass

    def _start_tray_icon(self):
        """Register Freedesktop StatusNotifierItem for KDE Plasma bottom taskbar."""
        def tray_worker():
            try:
                from gi.repository import GLib

                dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
                bus = dbus.SessionBus()
                service_name = f"org.kde.StatusNotifierItem-{os.getpid()}-2"
                bus_name = dbus.service.BusName(service_name, bus)
                sni = TTSSystemTraySNI(bus, self)

                self.tray_bus = bus
                self.tray_bus_name = bus_name
                self.tray_sni = sni

                watcher = bus.get_object("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher")
                watcher_iface = dbus.Interface(watcher, "org.kde.StatusNotifierWatcher")
                watcher_iface.RegisterStatusNotifierItem(service_name)
                print(f"[TTS Tray] Registered {service_name} with KDE StatusNotifierWatcher", flush=True)

                loop = GLib.MainLoop()
                self.tray_glib_loop = loop
                loop.run()
            except Exception as e:
                print(f"[TTS Tray] Registration error: {e}", flush=True)

        threading.Thread(target=tray_worker, daemon=True).start()

    def on_tray_click(self):
        """Action when user clicks the bottom panel widget."""
        if self.player.is_active():
            print("[TTS] Tray clicked -> stopping playback", flush=True)
            self.player.stop()
        else:
            print("[TTS] Tray clicked -> reading clipboard", flush=True)
            self.read_clipboard()

    def speak_custom_text(self, text):
        """Load text into editor, save to history, and speak it."""
        text = text.strip()
        if not text:
            return

        self.text_editor.delete("1.0", "end")
        self.text_editor.insert("1.0", text)
        self.update_word_count()
        self._add_to_history(text)

        self.player.speak(
            text,
            voice=self.config.get("voice", "en-US-JennyNeural"),
            rate_percent=self.config.get("rate", 0),
            pitch_hz=self.config.get("pitch", 0)
        )

    def read_clipboard(self):
        """Read current text from clipboard, update text box, and speak."""
        text = get_clipboard_text()
        if not text:
            print("[TTS] Clipboard is empty!", flush=True)
            self.hud.show_toast("Clipboard is empty! Copy text with Ctrl+C first.", icon="⚠️")
            return

        print(f"[TTS] Reading clipboard: {text[:60]}...", flush=True)
        self.speak_custom_text(text)

    def speak_editor_text(self):
        text = self.text_editor.get("1.0", "end-1c").strip()
        if not text:
            self.hud.show_toast("Please type or paste some text first.", icon="ℹ️")
            return

        self.speak_custom_text(text)

    def clear_editor(self):
        self.text_editor.delete("1.0", "end")
        self.update_word_count()

    def _add_to_history(self, text):
        entry = {
            "time": time.strftime("%H:%M:%S"),
            "text": text[:300]
        }
        self.history.insert(0, entry)
        self.history = self.history[:50]
        save_history(self.history)
        self._refresh_history_ui()

    def _refresh_history_ui(self):
        self.hist_listbox.delete(0, "end")
        for item in self.history:
            preview = item["text"].replace("\n", " ").strip()
            if len(preview) > 30:
                preview = preview[:28] + ".."
            self.hist_listbox.insert("end", f"[{item.get('time', '')}] {preview}")

    def load_history_item(self, event=None):
        sel = self.hist_listbox.curselection()
        if sel:
            idx = sel[0]
            if 0 <= idx < len(self.history):
                text = self.history[idx]["text"]
                self.speak_custom_text(text)

    def clear_history(self):
        self.history = []
        save_history([])
        self._refresh_history_ui()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after_idle(lambda: self.root.attributes("-topmost", False))
        self.root.focus_force()

    def on_close(self):
        self.root.withdraw()

    def _start_socket_server(self):
        """UNIX domain socket for sub-millisecond IPC commands."""
        try:
            if os.path.exists(SOCKET_PATH):
                os.remove(SOCKET_PATH)
        except Exception:
            pass

        def server_loop():
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.bind(SOCKET_PATH)
                sock.listen(5)
                print(f"[TTS Socket] Listening on {SOCKET_PATH}", flush=True)
                while True:
                    conn, _ = sock.accept()
                    data = conn.recv(65536).decode("utf-8", errors="ignore").strip()
                    cmd = data.split(" ", 1)[0]
                    if cmd == "SPEAK":
                        self.root.after(0, self.read_clipboard)
                        conn.sendall(b"OK\n")
                    elif cmd == "SPEAK_B64":
                        parts = data.split(" ", 1)
                        if len(parts) > 1:
                            try:
                                raw_text = base64.b64decode(parts[1]).decode("utf-8", errors="ignore")
                                self.root.after(0, lambda t=raw_text: self.speak_custom_text(t))
                            except Exception as ex:
                                print(f"[TTS] Decode error: {ex}", flush=True)
                        conn.sendall(b"OK\n")
                    elif cmd == "STOP":
                        self.root.after(0, self.player.stop)
                        conn.sendall(b"OK\n")
                    elif cmd == "PAUSE":
                        self.root.after(0, self.player.toggle_pause)
                        conn.sendall(b"OK\n")
                    elif cmd == "TOGGLE":
                        self.root.after(0, self.on_tray_click)
                        conn.sendall(b"OK\n")
                    elif cmd == "SHOW":
                        self.root.after(0, self.show_window)
                        conn.sendall(b"OK\n")
                    elif cmd == "PING":
                        conn.sendall(b"PONG\n")
                    elif cmd.startswith("SPEAK_TEXT"):
                        parts = data.split(" ", 1)
                        if len(parts) > 1:
                            t = parts[1]
                            self.root.after(0, lambda text=t: self.speak_custom_text(text))
                        conn.sendall(b"OK\n")
                    conn.close()
            except Exception as e:
                print(f"Socket server error: {e}", flush=True)

        threading.Thread(target=server_loop, daemon=True).start()

    def _start_evdev_listener(self):
        """Direct kernel evdev listener for Super + S shortcut."""
        EVENT_FORMAT = 'llHHi'
        EVENT_SIZE = struct.calcsize(EVENT_FORMAT)
        EV_KEY = 1
        KEY_LEFTMETA = 125
        KEY_RIGHTMETA = 126
        KEY_S = 31

        def listener_loop():
            last_trigger = 0.0
            meta_down = False

            while True:
                devices = glob.glob('/dev/input/event*')
                fds = {}
                for d in devices:
                    try:
                        fd = os.open(d, os.O_RDONLY | os.O_NONBLOCK)
                        fds[fd] = d
                    except Exception:
                        pass

                if not fds:
                    time.sleep(2.0)
                    continue

                try:
                    while True:
                        r, _, _ = select.select(list(fds.keys()), [], [], 2.0)
                        now = time.time()
                        for fd in r:
                            try:
                                data = os.read(fd, EVENT_SIZE * 16)
                            except Exception:
                                continue
                            for i in range(0, len(data), EVENT_SIZE):
                                chunk = data[i:i + EVENT_SIZE]
                                if len(chunk) < EVENT_SIZE:
                                    continue
                                _, _, ev_type, code, val = struct.unpack(EVENT_FORMAT, chunk)
                                if ev_type == EV_KEY:
                                    if code in (KEY_LEFTMETA, KEY_RIGHTMETA):
                                        meta_down = (val == 1 or val == 2)
                                    elif code == KEY_S and val == 1 and meta_down:
                                        if now - last_trigger > 0.6:
                                            last_trigger = now
                                            print("[TTS] Super + S shortcut detected via evdev!", flush=True)
                                            self.root.after(0, self.read_clipboard)
                except Exception:
                    pass
                finally:
                    for fd in fds:
                        try:
                            os.close(fd)
                        except Exception:
                            pass
                    time.sleep(1.0)

        threading.Thread(target=listener_loop, daemon=True).start()


def send_socket_command(cmd):
    if not os.path.exists(SOCKET_PATH):
        return False
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2.0)
        s.connect(SOCKET_PATH)
        s.sendall(f"{cmd}\n".encode("utf-8"))
        res = s.recv(1024)
        s.close()
        return True
    except Exception:
        return False


def main():
    args = sys.argv[1:]

    # CLI triggers
    if "--speak" in args:
        text = get_clipboard_text()
        if text:
            b64 = base64.b64encode(text.encode("utf-8")).decode("utf-8")
            if send_socket_command(f"SPEAK_B64 {b64}"):
                sys.exit(0)
        elif send_socket_command("SPEAK"):
            sys.exit(0)
    elif "--stop" in args:
        if send_socket_command("STOP"):
            sys.exit(0)
    elif "--toggle" in args:
        if send_socket_command("TOGGLE"):
            sys.exit(0)
    elif "--show" in args:
        if send_socket_command("SHOW"):
            sys.exit(0)

    # Check if daemon is already running
    if send_socket_command("PING"):
        if "--daemon" in args:
            print("Clipboard TTS daemon is already running.", flush=True)
            sys.exit(0)
        else:
            send_socket_command("SHOW")
            sys.exit(0)

    start_minimized = "--daemon" in args

    root = tk.Tk()
    app = TTSAppWindow(root, start_minimized=start_minimized)
    root.mainloop()


if __name__ == "__main__":
    main()
