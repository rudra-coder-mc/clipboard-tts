#!/usr/bin/env python3
"""
🔊 Clipboard Text-to-Speech (TTS) & Voice Reader for Linux
KDE Plasma 6 (Wayland & X11) - Powered by Kokoro-82M (Full FP32 ONNX)

Features:
- High-quality offline Kokoro-82M neural English voices (US & UK, 27 presets)
- Isolated Python 3.12 Kokoro worker so OS Python upgrades never break TTS
- Chunked streaming playback: long clipboard text starts speaking in <1s
- 1-click & global shortcut (Super + S) to read copied text
- KDE Plasma System Tray / Bottom Panel StatusNotifierItem widget
- Floating borderless mini-HUD overlay showing playback status & instant stop
- Full GUI with text editor, speed controls, voice selector, and history
- UNIX socket IPC and direct evdev kernel shortcut listener
- Systemd user service
"""

import os
import re
import sys
import time
import json
import queue
import socket
import signal
import atexit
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

from tts_sanitizer import (
    DEFAULT_LOG_MAX_MB,
    SanitizeLogger,
    clean_for_speech,
    detect_leftover_artifacts,
)

# Path configurations
APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.expanduser("~/.config/clipboard-tts")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
HISTORY_FILE = os.path.join(CONFIG_DIR, "history.json")
CACHE_DIR = os.path.expanduser("~/.cache/clipboard-tts")
KOKORO_VENV_PYTHON = os.path.expanduser("~/.local/share/clipboard-tts/kokoro-venv/bin/python")
KOKORO_MODEL_DIR = os.path.expanduser("~/.local/share/clipboard-tts/kokoro")
KOKORO_WORKER_SCRIPT = os.path.join(APP_DIR, "kokoro_worker.py")
SOCKET_PATH = "/tmp/clipboard_tts.sock"
DEFAULT_VOICE = "af_heart"


_ABBREV_RE = re.compile(
    r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|e\.g|i\.e|Fig|No|Vol|Dept|Inc|Ltd|Co)|(?:\b[A-Z]))\.$",
    re.IGNORECASE,
)


def _split_long_segment(seg, max_chars):
    """Break a single overly long sentence on clause boundaries, then words."""
    if len(seg) <= max_chars:
        return [seg]
    pieces = []
    clauses = re.split(r"(?<=[,;:])\s+", seg)
    buf = ""
    for clause in clauses:
        clause = clause.strip()
        if not clause:
            continue
        if len(clause) > max_chars:
            if buf:
                pieces.append(buf)
                buf = ""
            word_buf = ""
            for w in clause.split():
                candidate = f"{word_buf} {w}".strip() if word_buf else w
                if len(candidate) > max_chars and word_buf:
                    pieces.append(word_buf)
                    word_buf = w
                else:
                    word_buf = candidate
            if word_buf:
                buf = word_buf
        elif not buf:
            buf = clause
        elif len(buf) + 1 + len(clause) <= max_chars:
            buf = f"{buf} {clause}"
        else:
            pieces.append(buf)
            buf = clause
    if buf:
        pieces.append(buf)
    return pieces


def split_text_chunks(text, max_chars=320):
    """Split text into individual sentences for responsive playback and sentence skipping."""
    text = re.sub(r"\r\n?", "\n", text).strip()
    if not text:
        return []

    sentences = []
    for para in re.split(r"\n+", text):
        para = para.strip()
        if not para:
            continue
        raw_parts = re.split(r"(?<=[.!?])(?:[\"')\]]*)\s+", para)
        pending = ""
        for part in raw_parts:
            part = part.strip()
            if not part:
                continue
            combined = f"{pending} {part}".strip() if pending else part
            # Keep abbreviations and bare list markers attached to the following sentence.
            if _ABBREV_RE.search(part) or re.fullmatch(r"\d+[.)]", part):
                pending = combined
                continue
            pending = ""
            sentences.extend(_split_long_segment(combined, max_chars))
        if pending:
            sentences.extend(_split_long_segment(pending, max_chars))

    return sentences


def rate_to_speed(rate_percent):
    return max(0.5, min(2.0, 1.0 + (float(rate_percent) / 100.0)))


def clamp_rate(rate_percent):
    return max(-40, min(80, int(round(float(rate_percent)))))


def _send_mpv_command(ipc_path, command_list, timeout=0.35):
    """Send a JSON IPC command to a running mpv instance."""
    if not ipc_path or not os.path.exists(ipc_path):
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(ipc_path)
            s.sendall((json.dumps({"command": command_list}) + "\n").encode("utf-8"))
        return True
    except Exception:
        return False


class KokoroClient:
    """Manages a persistent Kokoro-82M ONNX worker subprocess (Python 3.12 venv)."""

    def __init__(self, python_bin=KOKORO_VENV_PYTHON, worker_script=KOKORO_WORKER_SCRIPT, model_dir=KOKORO_MODEL_DIR):
        self.python_bin = python_bin
        self.worker_script = worker_script
        self.model_dir = model_dir
        self._proc = None
        self._lock = threading.Lock()
        self._stderr_thread = None
        self._next_id = 1
        self.available_voices = []

    def _log_stderr(self, proc):
        try:
            for line in proc.stderr:
                line = line.strip()
                if line:
                    print(f"[Kokoro Worker] {line}", flush=True)
        except Exception:
            pass

    def _is_running(self):
        return self._proc is not None and self._proc.poll() is None

    def _ensure_started_locked(self):
        if self._is_running():
            return
        if not os.path.isfile(self.python_bin):
            raise FileNotFoundError(f"Kokoro venv Python not found: {self.python_bin}")
        if not os.path.isfile(self.worker_script):
            raise FileNotFoundError(f"Kokoro worker script not found: {self.worker_script}")

        env = os.environ.copy()
        env["KOKORO_MODEL_DIR"] = self.model_dir
        env["PYTHONUNBUFFERED"] = "1"

        t0 = time.time()
        proc = subprocess.Popen(
            [self.python_bin, self.worker_script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self._proc = proc
        self._stderr_thread = threading.Thread(target=self._log_stderr, args=(proc,), daemon=True)
        self._stderr_thread.start()

        ready_line = proc.stdout.readline().strip()
        if not ready_line:
            self._terminate_locked()
            raise RuntimeError("Kokoro worker exited before signaling ready")

        msg = json.loads(ready_line)
        if msg.get("event") != "ready":
            err = msg.get("error", ready_line)
            self._terminate_locked()
            raise RuntimeError(f"Kokoro worker startup failed: {err}")

        self.available_voices = msg.get("voices", [])
        print(
            f"[TTS] Kokoro-82M FP32 ready ({len(self.available_voices)} voices, loaded in {msg.get('load_s', time.time() - t0):.2f}s)",
            flush=True,
        )

    def _terminate_locked(self):
        proc = self._proc
        self._proc = None
        if not proc:
            return
        try:
            if proc.poll() is None:
                if proc.stdin:
                    try:
                        proc.stdin.write(json.dumps({"id": 0, "cmd": "quit"}) + "\n")
                        proc.stdin.flush()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def warmup(self):
        with self._lock:
            self._ensure_started_locked()

    def synthesize(self, text, output_path, voice=DEFAULT_VOICE, speed=1.0):
        lang = "en-gb" if voice.startswith(("bf_", "bm_")) else "en-us"
        with self._lock:
            self._ensure_started_locked()
            req_id = self._next_id
            self._next_id += 1
            payload = {
                "id": req_id,
                "cmd": "synth",
                "text": text,
                "voice": voice,
                "speed": speed,
                "lang": lang,
                "out": output_path,
            }
            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
                resp_line = self._proc.stdout.readline().strip()
            except Exception as exc:
                self._terminate_locked()
                raise RuntimeError(f"Kokoro worker IPC error: {exc}") from exc

            if not resp_line:
                self._terminate_locked()
                raise RuntimeError("Kokoro worker closed stdout unexpectedly")

            resp = json.loads(resp_line)
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error", "Unknown Kokoro synthesis error"))
            return resp

    def shutdown(self):
        with self._lock:
            self._terminate_locked()


os.makedirs(CONFIG_DIR, exist_ok=True)
os.makedirs(CACHE_DIR, exist_ok=True)

# Kokoro-82M English voices (full FP32 model: kokoro-v1.0.onnx + voices-v1.0.bin)
VOICES = {
    "af_heart": "Heart (US Female - Best Default)",
    "af_bella": "Bella (US Female - Warm & Natural)",
    "af_sarah": "Sarah (US Female - Clear Studio)",
    "af_nicole": "Nicole (US Female - Soft & Smooth)",
    "af_nova": "Nova (US Female - Bright)",
    "af_sky": "Sky (US Female - Crisp)",
    "af_aoede": "Aoede (US Female - Expressive)",
    "af_jessica": "Jessica (US Female - Natural)",
    "af_kore": "Kore (US Female - Balanced)",
    "af_river": "River (US Female - Calm)",
    "af_alloy": "Alloy (US Female - Neutral)",
    "am_michael": "Michael (US Male - Natural Studio)",
    "am_adam": "Adam (US Male - Classic)",
    "am_fenrir": "Fenrir (US Male - Deep & Clear)",
    "am_puck": "Puck (US Male - Energetic)",
    "am_echo": "Echo (US Male - Smooth)",
    "am_eric": "Eric (US Male - Conversational)",
    "am_liam": "Liam (US Male - Friendly)",
    "am_onyx": "Onyx (US Male - Deep)",
    "bf_emma": "Emma (UK Female - British Natural)",
    "bf_isabella": "Isabella (UK Female - British Clear)",
    "bf_alice": "Alice (UK Female - British)",
    "bf_lily": "Lily (UK Female - British)",
    "bm_george": "George (UK Male - British Classic)",
    "bm_fable": "Fable (UK Male - British Storyteller)",
    "bm_daniel": "Daniel (UK Male - British Clear)",
    "bm_lewis": "Lewis (UK Male - British)",
}

VOICE_LABEL_TO_ID = {label: vid for vid, label in VOICES.items()}


def normalize_voice(voice):
    if voice in VOICES:
        return voice
    return DEFAULT_VOICE


DEFAULT_CONFIG = {
    "voice": DEFAULT_VOICE,
    "rate": 0,       # -40% to +80% (mapped to Kokoro speed 0.6x–1.8x)
    "pitch": 0,      # -40Hz to +40Hz (used only by Edge TTS fallback)
    "show_hud": True,
    "clean_text": True,          # Clean Markdown, HTML, code blocks, paths & URLs before speaking
    "enable_debug_log": True,    # Log raw/cleaned text pairs for easy troubleshooting
    "log_max_mb": DEFAULT_LOG_MAX_MB,  # Max disk ceiling (MB) before auto-pruning oldest logs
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
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp_path = CONFIG_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp_path, CONFIG_FILE)
        return os.path.getmtime(CONFIG_FILE)
    except Exception as e:
        print(f"Error saving config: {e}", flush=True)
        return None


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
    Handles sentence-by-sentence synthesis via local Kokoro-82M FP32
    (isolated Python 3.12 worker) with lookahead caching, instant skip
    forward/backward, live mpv speed control, and automatic settings reload.
    """
    STATE_IDLE = "IDLE"
    STATE_SYNTHESIZING = "SYNTHESIZING"
    STATE_PLAYING = "PLAYING"
    STATE_PAUSED = "PAUSED"
    CACHE_BEHIND = 3
    CACHE_AHEAD = 2

    def __init__(self, on_state_change=None, config_provider=None):
        self.state = self.STATE_IDLE
        self.on_state_change = on_state_change
        self.config_provider = config_provider
        self.current_process = None
        self.current_text = ""
        self.lock = threading.Lock()
        self._cond = threading.Condition(self.lock)
        self._cancel_event = threading.Event()
        self._skip_event = threading.Event()
        self._run_id = 0
        self._chunks = []
        self._current_index = 0
        self._audio_cache = {}
        self._playing_path = None
        self._active_mpv_ipc = None
        self._active_synth_speed = 1.0
        self._sigstopped = False
        self._settings = {
            "voice": DEFAULT_VOICE,
            "rate": 0,
            "pitch": 0,
        }
        self._settings_version = 0
        self.kokoro = KokoroClient()

    def warmup(self):
        """Preload Kokoro model in background so the first shortcut press is instant."""
        def _warm():
            try:
                self.kokoro.warmup()
            except Exception as e:
                print(f"[TTS] Kokoro warmup error: {e}", flush=True)

        threading.Thread(target=_warm, daemon=True).start()

    def shutdown(self):
        self.stop()
        self.kokoro.shutdown()

    def get_status(self):
        with self.lock:
            total = len(self._chunks)
            idx = self._current_index
            if 0 <= idx < total:
                current_sentence = self._chunks[idx]
            else:
                current_sentence = self.current_text
            settings = self._settings.copy()
            state = self.state
        speed = rate_to_speed(settings["rate"])
        return {
            "state": state,
            "text": current_sentence,
            "index": idx,
            "total": total,
            "rate": settings["rate"],
            "speed": round(speed, 2),
            "voice": settings["voice"],
            "pitch": settings["pitch"],
        }

    def set_state(self, new_state, extra_info=""):
        with self.lock:
            self.state = new_state
        if self.on_state_change:
            self.on_state_change(new_state, extra_info)

    def _emit_state(self):
        with self.lock:
            state = self.state
            idx = self._current_index
            text = self._chunks[idx] if 0 <= idx < len(self._chunks) else self.current_text
        if self.on_state_change:
            self.on_state_change(state, text)

    def is_active(self):
        return self.state in (self.STATE_SYNTHESIZING, self.STATE_PLAYING, self.STATE_PAUSED)

    def _apply_settings_locked(self, voice=None, rate=None, pitch=None):
        """Update internal settings under lock; returns (changed, rate_changed, paths_to_remove, ipc_path, ratio)."""
        new_voice = normalize_voice(voice) if voice is not None else self._settings["voice"]
        new_rate = clamp_rate(rate) if rate is not None else self._settings["rate"]
        new_pitch = int(pitch) if pitch is not None else self._settings["pitch"]

        voice_changed = new_voice != self._settings["voice"]
        rate_changed = new_rate != self._settings["rate"]
        pitch_changed = new_pitch != self._settings["pitch"]
        changed = voice_changed or rate_changed or pitch_changed

        paths_to_remove = []
        ipc_path = None
        ratio = None

        if changed:
            self._settings = {
                "voice": new_voice,
                "rate": new_rate,
                "pitch": new_pitch,
            }
            self._settings_version += 1
            stale_keys = [
                k for k, entry in self._audio_cache.items()
                if entry["settings_version"] != self._settings_version
            ]
            for k in stale_keys:
                entry = self._audio_cache.pop(k)
                if entry["path"] != self._playing_path:
                    paths_to_remove.append(entry["path"])
            if rate_changed and self._active_mpv_ipc and self.state in (self.STATE_PLAYING, self.STATE_PAUSED):
                ipc_path = self._active_mpv_ipc
                synth_speed = self._active_synth_speed if self._active_synth_speed > 0 else 1.0
                ratio = max(0.25, min(4.0, rate_to_speed(new_rate) / synth_speed))
            self._cond.notify_all()

        return changed, rate_changed, paths_to_remove, ipc_path, ratio

    def update_settings(self, voice=None, rate=None, pitch=None, notify=True):
        """Apply new voice/rate/pitch immediately, including live mpv speed update."""
        with self.lock:
            changed, rate_changed, stale_paths, ipc_path, ratio = self._apply_settings_locked(
                voice=voice, rate=rate, pitch=pitch
            )
            active = self.state in (self.STATE_SYNTHESIZING, self.STATE_PLAYING, self.STATE_PAUSED)
            new_settings = self._settings.copy()

        for p in stale_paths:
            self._safe_remove(p)

        if ipc_path and ratio is not None:
            _send_mpv_command(ipc_path, ["set_property", "speed", round(ratio, 4)])

        if changed:
            print(
                f"[TTS] Settings updated: voice='{new_settings['voice']}', "
                f"rate={new_settings['rate']:+d}% ({rate_to_speed(new_settings['rate']):.2f}x), "
                f"pitch={new_settings['pitch']:+d}Hz",
                flush=True,
            )
            if notify and active:
                self._emit_state()
        return changed

    def _refresh_settings_from_provider(self, notify=False):
        if not self.config_provider:
            return
        try:
            cfg = self.config_provider()
        except Exception as exc:
            print(f"[TTS] Config reload error: {exc}", flush=True)
            return
        if not cfg:
            return
        self.update_settings(
            voice=cfg.get("voice"),
            rate=cfg.get("rate"),
            pitch=cfg.get("pitch"),
            notify=notify,
        )

    def _terminate_proc(self, proc, ipc_path=None, was_sigstopped=False):
        if not proc:
            return
        try:
            if was_sigstopped:
                os.kill(proc.pid, signal.SIGCONT)
            elif ipc_path:
                _send_mpv_command(ipc_path, ["quit"], timeout=0.15)
            proc.terminate()
            proc.wait(timeout=0.4)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _prune_cache_locked(self, cur_idx, version):
        stale = []
        keep_keys = list(self._audio_cache.keys())
        for k in keep_keys:
            entry = self._audio_cache[k]
            if (
                entry["settings_version"] != version
                or k < cur_idx - self.CACHE_BEHIND
                or k > cur_idx + self.CACHE_AHEAD
            ):
                self._audio_cache.pop(k, None)
                if entry["path"] != self._playing_path:
                    stale.append(entry["path"])
        return stale

    def stop(self):
        """Immediately stop any active synthesis and audio playback."""
        with self.lock:
            self._run_id += 1
            self._cancel_event.set()
            self._skip_event.set()
            proc = self.current_process
            ipc_path = self._active_mpv_ipc
            sigstopped = self._sigstopped
            self.current_process = None
            self._active_mpv_ipc = None
            self._sigstopped = False
            self._chunks = []
            self._current_index = 0
            stale_paths = [
                e["path"] for e in self._audio_cache.values()
                if e["path"] != self._playing_path
            ]
            self._audio_cache.clear()
            self._cond.notify_all()

        self._terminate_proc(proc, ipc_path=ipc_path, was_sigstopped=sigstopped)
        for p in stale_paths:
            self._safe_remove(p)
        print("[TTS] Playback stopped.", flush=True)
        self.set_state(self.STATE_IDLE)

    def _jump_to_offset(self, delta):
        with self.lock:
            if not self._chunks or self.state not in (
                self.STATE_SYNTHESIZING, self.STATE_PLAYING, self.STATE_PAUSED
            ):
                return False
            total = len(self._chunks)
            if delta < 0:
                target = max(0, self._current_index + delta)
            else:
                target = self._current_index + delta
                if target >= total:
                    # Skipping past the final sentence finishes playback cleanly.
                    should_stop = True
                else:
                    should_stop = False
            if delta < 0:
                should_stop = False

            if not should_stop:
                self._current_index = target
                self._skip_event.set()
                proc = self.current_process
                ipc_path = self._active_mpv_ipc
                sigstopped = self._sigstopped
                if self.state == self.STATE_PAUSED:
                    self.state = self.STATE_PLAYING
                self._cond.notify_all()
                target_text = self._chunks[target]
            else:
                proc = None
                ipc_path = None
                sigstopped = False
                target_text = ""

        if should_stop:
            self.stop()
            return True

        print(f"[TTS] Skipping to sentence {target + 1}/{total}: {target_text[:60]}", flush=True)
        self._terminate_proc(proc, ipc_path=ipc_path, was_sigstopped=sigstopped)
        if self.on_state_change:
            self.on_state_change(self.state, target_text)
        return True

    def next_sentence(self):
        """Skip forward to the next sentence."""
        return self._jump_to_offset(1)

    def prev_sentence(self):
        """Skip backward to the previous sentence (or restart the first sentence)."""
        return self._jump_to_offset(-1)

    def toggle_pause(self):
        """Toggle pause/resume of active audio playback."""
        with self.lock:
            if not self.current_process or self.state not in (self.STATE_PLAYING, self.STATE_PAUSED):
                return
            proc = self.current_process
            ipc_path = self._active_mpv_ipc
            was_playing = self.state == self.STATE_PLAYING
            sigstopped = self._sigstopped

        if was_playing:
            ok = _send_mpv_command(ipc_path, ["set_property", "pause", True]) if ipc_path else False
            used_sigstop = False
            if not ok:
                try:
                    os.kill(proc.pid, signal.SIGSTOP)
                    used_sigstop = True
                except Exception as e:
                    print(f"Pause error: {e}", flush=True)
                    return
            with self.lock:
                if self.current_process is proc:
                    self.state = self.STATE_PAUSED
                    self._sigstopped = used_sigstop
                    print("[TTS] Playback paused.", flush=True)
        else:
            if sigstopped:
                try:
                    os.kill(proc.pid, signal.SIGCONT)
                except Exception as e:
                    print(f"Resume error: {e}", flush=True)
                    return
            else:
                ok = _send_mpv_command(ipc_path, ["set_property", "pause", False]) if ipc_path else False
                if not ok:
                    try:
                        os.kill(proc.pid, signal.SIGCONT)
                    except Exception as e:
                        print(f"Resume error: {e}", flush=True)
                        return
            with self.lock:
                if self.current_process is proc:
                    self.state = self.STATE_PLAYING
                    self._sigstopped = False
                    print("[TTS] Playback resumed.", flush=True)

        self._emit_state()

    def _safe_remove(self, path):
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass

    def _play_file(self, audio_path, synth_speed, cancel_event, skip_event, run_id):
        if cancel_event.is_set() or skip_event.is_set():
            return False

        ipc_path = f"/tmp/clipboard_tts_mpv_{os.getpid()}_{run_id}_{int(time.time() * 1000) % 1000000}.sock"
        self._safe_remove(ipc_path)

        with self.lock:
            if self._run_id != run_id or cancel_event.is_set() or skip_event.is_set():
                return False
            desired_speed = rate_to_speed(self._settings["rate"])
            base_synth = synth_speed if synth_speed > 0 else 1.0
            init_ratio = max(0.25, min(4.0, desired_speed / base_synth))
            self._playing_path = audio_path
            self._active_synth_speed = base_synth
            self._active_mpv_ipc = ipc_path
            self._sigstopped = False

        cmd = [
            "mpv",
            "--no-video",
            "--really-quiet",
            "--audio-pitch-correction=yes",
            f"--speed={init_ratio:.4f}",
            f"--input-ipc-server={ipc_path}",
            audio_path,
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with self.lock:
                if self._run_id != run_id or cancel_event.is_set() or skip_event.is_set():
                    self._terminate_proc(proc, ipc_path=ipc_path)
                    self._playing_path = None
                    self._active_mpv_ipc = None
                    return False
                self.current_process = proc

            proc.wait()
            return not cancel_event.is_set() and not skip_event.is_set()
        finally:
            with self.lock:
                if self._active_mpv_ipc == ipc_path:
                    self._active_mpv_ipc = None
                if self.current_process is not None and self.current_process.poll() is not None:
                    self.current_process = None
                self._sigstopped = False
                if self._playing_path == audio_path:
                    self._playing_path = None
                still_cached = any(e["path"] == audio_path for e in self._audio_cache.values())
            self._safe_remove(ipc_path)
            if not still_cached:
                self._safe_remove(audio_path)

    def _fallback_synthesize(self, text, voice, rate_percent, pitch_hz):
        """Fallback to edge-tts (if installed) and finally espeak-ng."""
        out_file = os.path.join(CACHE_DIR, f"speech_fb_{int(time.time()*1000)}.mp3")
        rate_str = f"{rate_percent:+d}%" if rate_percent != 0 else "+0%"
        pitch_str = f"{pitch_hz:+d}Hz" if pitch_hz != 0 else "+0Hz"
        edge_voice = voice if voice.startswith("en-") else "en-US-JennyNeural"

        try:
            import edge_tts

            async def _synth():
                comm = edge_tts.Communicate(text, edge_voice, rate=rate_str, pitch=pitch_str)
                await comm.save(out_file)

            asyncio.run(_synth())
            if os.path.exists(out_file) and os.path.getsize(out_file) > 100:
                print(f"[TTS] Fallback Edge TTS complete ({os.path.getsize(out_file)/1024:.1f} KB)", flush=True)
                return out_file
        except Exception as e:
            print(f"[TTS] Edge neural engine unavailable: {e}", flush=True)
            self._safe_remove(out_file)

        print("[TTS] Falling back to offline engine (espeak-ng)...", flush=True)
        wav_file = os.path.join(CACHE_DIR, f"speech_espeak_{int(time.time()*1000)}.wav")
        try:
            subprocess.run(["espeak-ng", "-w", wav_file, text], timeout=15, check=True)
            if os.path.exists(wav_file) and os.path.getsize(wav_file) > 100:
                return wav_file
        except Exception as e2:
            print(f"[TTS] espeak-ng fallback failed: {e2}", flush=True)
            self._safe_remove(wav_file)
        return None

    def speak(self, text, voice=DEFAULT_VOICE, rate_percent=0, pitch_hz=0):
        """Speak given text sentence-by-sentence in a background thread."""
        text = text.strip()
        if not text:
            return

        # Reload latest settings from disk before starting a new reading if available.
        if self.config_provider:
            try:
                fresh = self.config_provider()
                if fresh:
                    voice = fresh.get("voice", voice)
                    rate_percent = fresh.get("rate", rate_percent)
                    pitch_hz = fresh.get("pitch", pitch_hz)
            except Exception:
                pass

        voice = normalize_voice(voice)
        rate_percent = clamp_rate(rate_percent)
        pitch_hz = int(pitch_hz)
        chunks = split_text_chunks(text, max_chars=320)
        if not chunks:
            return

        self.stop()
        cancel_event = threading.Event()
        skip_event = threading.Event()
        with self.lock:
            self._run_id += 1
            run_id = self._run_id
            self._cancel_event = cancel_event
            self._skip_event = skip_event
            self.current_text = text
            self._chunks = chunks
            self._current_index = 0
            self._audio_cache = {}
            self._settings = {
                "voice": voice,
                "rate": rate_percent,
                "pitch": pitch_hz,
            }
            self._settings_version += 1

        def worker():
            words_count = len(text.split())
            stamp = int(time.time() * 1000)
            failed_indices = {}
            print(
                f"[TTS] Synthesizing {words_count} words ({len(chunks)} sentence(s)) "
                f"with Kokoro '{voice}' (speed: {rate_to_speed(rate_percent):.2f}x)...",
                flush=True,
            )
            self.set_state(self.STATE_SYNTHESIZING, chunks[0])

            def prefetcher():
                while True:
                    with self.lock:
                        if self._run_id != run_id or cancel_event.is_set():
                            return
                        cur_idx = self._current_index
                        version = self._settings_version
                        settings = self._settings.copy()
                        stale_paths = self._prune_cache_locked(cur_idx, version)

                        target_idx = None
                        for offset in range(self.CACHE_AHEAD + 1):
                            cand = cur_idx + offset
                            if cand >= len(chunks):
                                break
                            cached = self._audio_cache.get(cand)
                            if cached and cached["settings_version"] == version:
                                continue
                            if failed_indices.get(cand) == version:
                                continue
                            target_idx = cand
                            break

                        if target_idx is None:
                            self._cond.wait(timeout=0.25)
                            target_to_delete = stale_paths
                            do_synth = False
                        else:
                            target_to_delete = stale_paths
                            do_synth = True

                    for p in target_to_delete:
                        self._safe_remove(p)

                    if not do_synth:
                        continue

                    synth_voice = settings["voice"]
                    synth_rate = settings["rate"]
                    synth_pitch = settings["pitch"]
                    synth_speed = rate_to_speed(synth_rate)
                    out_file = os.path.join(CACHE_DIR, f"kokoro_{stamp}_{target_idx}_{version}.wav")
                    try:
                        info = self.kokoro.synthesize(
                            chunks[target_idx], out_file, voice=synth_voice, speed=synth_speed
                        )
                        if not os.path.exists(out_file) or os.path.getsize(out_file) <= 100:
                            raise RuntimeError("Empty audio output")
                        print(
                            f"[TTS] Kokoro sentence {target_idx + 1}/{len(chunks)} ready in "
                            f"{info['synth_s']:.2f}s ({info['duration_s']:.2f}s audio, "
                            f"{os.path.getsize(out_file)/1024:.1f} KB, {synth_speed:.2f}x)",
                            flush=True,
                        )
                        keep = False
                        with self.lock:
                            if (
                                self._run_id == run_id
                                and not cancel_event.is_set()
                                and self._settings_version == version
                                and (self._current_index - self.CACHE_BEHIND) <= target_idx <= (self._current_index + self.CACHE_AHEAD)
                            ):
                                old = self._audio_cache.get(target_idx)
                                self._audio_cache[target_idx] = {
                                    "path": out_file,
                                    "settings_version": version,
                                    "voice": synth_voice,
                                    "speed": synth_speed,
                                    "pitch": synth_pitch,
                                }
                                keep = True
                                old_path = old["path"] if old and old["path"] != self._playing_path else None
                                self._cond.notify_all()
                            else:
                                old_path = None
                        if old_path:
                            self._safe_remove(old_path)
                        if not keep:
                            self._safe_remove(out_file)
                    except Exception as exc:
                        self._safe_remove(out_file)
                        print(f"[TTS] Kokoro error on sentence {target_idx + 1}: {exc}", flush=True)
                        with self.lock:
                            failed_indices[target_idx] = version
                            self._cond.notify_all()

            threading.Thread(target=prefetcher, daemon=True).start()

            played_any = False
            try:
                while not cancel_event.is_set():
                    # Automatically pick up external config edits between sentences.
                    self._refresh_settings_from_provider(notify=False)

                    with self.lock:
                        if self._run_id != run_id or cancel_event.is_set():
                            break
                        cur_idx = self._current_index
                        if cur_idx < 0 or cur_idx >= len(chunks):
                            break
                        skip_event.clear()
                        version = self._settings_version
                        settings = self._settings.copy()
                        entry = self._audio_cache.get(cur_idx)
                        ready = entry is not None and entry["settings_version"] == version
                        failed_here = failed_indices.get(cur_idx) == version

                    if not ready and not failed_here:
                        self.set_state(self.STATE_SYNTHESIZING, chunks[cur_idx])
                        with self.lock:
                            self._cond.notify_all()
                            while (
                                self._run_id == run_id
                                and not cancel_event.is_set()
                                and not skip_event.is_set()
                                and self._current_index == cur_idx
                                and self._settings_version == version
                            ):
                                entry = self._audio_cache.get(cur_idx)
                                if entry and entry["settings_version"] == version:
                                    ready = True
                                    break
                                if failed_indices.get(cur_idx) == version:
                                    failed_here = True
                                    break
                                self._cond.wait(timeout=0.2)
                        if cancel_event.is_set():
                            break
                        if skip_event.is_set():
                            continue
                        if not ready and not failed_here:
                            continue

                    if failed_here:
                        fb_file = self._fallback_synthesize(
                            chunks[cur_idx], settings["voice"], settings["rate"], settings["pitch"]
                        )
                        if not fb_file or cancel_event.is_set():
                            with self.lock:
                                if not skip_event.is_set() and self._current_index == cur_idx:
                                    self._current_index += 1
                            continue
                        audio_path = fb_file
                        synth_speed = rate_to_speed(settings["rate"])
                    else:
                        audio_path = entry["path"]
                        synth_speed = entry["speed"]

                    self.set_state(self.STATE_PLAYING, chunks[cur_idx])
                    if not played_any:
                        print("[TTS] Starting audio playback...", flush=True)
                        played_any = True

                    finished_naturally = self._play_file(
                        audio_path, synth_speed, cancel_event, skip_event, run_id
                    )
                    if cancel_event.is_set():
                        break
                    if finished_naturally:
                        with self.lock:
                            if self._current_index == cur_idx and not skip_event.is_set():
                                self._current_index += 1

                if played_any and not cancel_event.is_set():
                    print("[TTS] Playback finished.", flush=True)
            except Exception as e:
                print(f"[TTS] Playback error: {e}", flush=True)
            finally:
                with self.lock:
                    is_current = self._run_id == run_id
                    if is_current:
                        cleanup_paths = [
                            e["path"] for e in self._audio_cache.values()
                            if e["path"] != self._playing_path
                        ]
                        self._audio_cache.clear()
                        self._chunks = []
                        self._current_index = 0
                        self._cond.notify_all()
                    else:
                        cleanup_paths = []
                for p in cleanup_paths:
                    self._safe_remove(p)
                if is_current:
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
    Smooth Dynamic Island–style floating pill overlay powered by GTK 4 +
    gtk4-layer-shell (Wayland Overlay Layer) with Cairo animations.
    Runs as a tiny warm helper process so it never steals focus or conflicts
    with Tkinter's main loop, and auto-restarts if closed.
    """
    def __init__(
        self,
        root,
        on_stop=None,
        on_click=None,
        on_prev=None,
        on_next=None,
        on_toggle_pause=None,
        on_speed_delta=None,
    ):
        self.root = root
        self.on_stop = on_stop
        self.on_click = on_click
        self.on_prev = on_prev
        self.on_next = on_next
        self.on_toggle_pause = on_toggle_pause
        self.on_speed_delta = on_speed_delta
        self._proc = None
        self._lock = threading.Lock()
        self._script = os.path.join(APP_DIR, "hud_overlay.py")
        self._closed = False
        self._fallback = None
        self._ensure_proc()
        atexit.register(self.shutdown)

    def _ensure_proc(self):
        if self._closed or not os.path.isfile(self._script):
            return None
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc
            try:
                proc = subprocess.Popen(
                    [sys.executable, self._script],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                )
                self._proc = proc
                threading.Thread(target=self._read_events, args=(proc,), daemon=True).start()
                return proc
            except Exception as exc:
                print(f"[TTS HUD] Failed to launch GTK4 overlay: {exc}", flush=True)
                self._proc = None
                return None

    def _read_events(self, proc):
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                ev = msg.get("event")
                if ev == "stop" and self.on_stop:
                    self.root.after(0, self.on_stop)
                elif ev == "click" and self.on_click:
                    self.root.after(0, self.on_click)
                elif ev == "prev" and self.on_prev:
                    self.root.after(0, self.on_prev)
                elif ev == "next" and self.on_next:
                    self.root.after(0, self.on_next)
                elif ev == "toggle_pause" and self.on_toggle_pause:
                    self.root.after(0, self.on_toggle_pause)
                elif ev == "speed_delta" and self.on_speed_delta:
                    delta = int(msg.get("delta", 0))
                    if delta:
                        self.root.after(0, lambda d=delta: self.on_speed_delta(d))
        except Exception:
            pass

    def _send(self, payload):
        proc = self._ensure_proc()
        if not proc or not proc.stdin:
            return False
        data = json.dumps(payload) + "\n"
        with self._lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
                return True
            except Exception:
                self._proc = None
                return False

    def show(self, text, state=TTSPlayer.STATE_PLAYING, index=0, total=0, speed=1.0, rate=0):
        if state == TTSPlayer.STATE_SYNTHESIZING:
            hud_state = "synthesizing"
        elif state == TTSPlayer.STATE_PAUSED:
            hud_state = "paused"
        else:
            hud_state = "speaking"
        self._send({
            "cmd": "show",
            "state": hud_state,
            "text": text or "",
            "index": int(index),
            "total": int(total),
            "speed": float(speed),
            "rate": int(rate),
        })

    def show_toast(self, message, icon="ℹ️", duration_ms=2500):
        self._send({
            "cmd": "toast",
            "text": message or "",
            "icon": icon or "",
            "duration_ms": int(duration_ms),
        })

    def hide(self):
        self._send({"cmd": "hide"})

    def shutdown(self):
        self._closed = True
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write('{"cmd":"quit"}\n')
                    proc.stdin.flush()
                proc.wait(timeout=0.8)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass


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

        self._config_lock = threading.Lock()
        self.config = load_config()
        self.config["voice"] = normalize_voice(self.config.get("voice"))
        self.config["rate"] = clamp_rate(self.config.get("rate", 0))
        self._config_mtime = os.path.getmtime(CONFIG_FILE) if os.path.exists(CONFIG_FILE) else 0.0
        self._ui_ready = False
        self._syncing_ui = False
        self.history = load_history()
        self.sanitize_logger = SanitizeLogger(max_mb=self.config.get("log_max_mb", DEFAULT_LOG_MAX_MB))

        self.player = TTSPlayer(
            on_state_change=self.on_player_state_change,
            config_provider=self.reload_config_if_changed,
        )
        self.player.update_settings(
            voice=self.config.get("voice"),
            rate=self.config.get("rate", 0),
            pitch=self.config.get("pitch", 0),
            notify=False,
        )
        self.hud = FloatingHud(
            self.root,
            on_stop=self.player.stop,
            on_click=self.show_window,
            on_prev=self.player.prev_sentence,
            on_next=self.player.next_sentence,
            on_toggle_pause=self.player.toggle_pause,
            on_speed_delta=self.adjust_speed,
        )
        self.tray_sni = None
        self.tray_bus = None
        self.tray_bus_name = None
        self.tray_glib_loop = None

        self._build_ui()
        self._ui_ready = True
        self._start_socket_server()
        self._start_evdev_listener()
        self._start_tray_icon()
        self.player.warmup()

        if start_minimized:
            self.root.withdraw()
        else:
            self.root.deiconify()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        print(f"[TTS Daemon] Initialized successfully with Kokoro voice '{self.config.get('voice')}'", flush=True)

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

        self.btn_prev = tk.Button(
            toolbar,
            text="⏮️ Prev",
            font=("Sans", 10, "bold"),
            bg="#45475a",
            fg="#cdd6f4",
            activebackground="#585b70",
            relief="flat",
            padx=9,
            pady=6,
            cursor="hand2",
            command=self.player.prev_sentence
        )
        self.btn_prev.pack(side="left", padx=(0, 6))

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
        self.btn_pause.pack(side="left", padx=(0, 6))

        self.btn_next = tk.Button(
            toolbar,
            text="⏭️ Next",
            font=("Sans", 10, "bold"),
            bg="#45475a",
            fg="#cdd6f4",
            activebackground="#585b70",
            relief="flat",
            padx=9,
            pady=6,
            cursor="hand2",
            command=self.player.next_sentence
        )
        self.btn_next.pack(side="left", padx=(0, 6))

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
        self.text_editor.tag_configure("active_sentence", background="#2f334d", foreground="#f5e0dc")
        self.text_editor.pack(fill="both", expand=True)
        self.text_editor.bind("<KeyRelease>", self.update_word_count)

        info_row = tk.Frame(left_box, bg=self.bg_color)
        info_row.pack(fill="x", pady=(4, 0))
        self.info_lbl = tk.Label(info_row, text="0 words | 0 characters", font=("Sans", 9), bg=self.bg_color, fg="#6c7086")
        self.info_lbl.pack(side="left")
        self.sentence_lbl = tk.Label(info_row, text="", font=("Sans", 9, "bold"), bg=self.bg_color, fg=self.accent_color)
        self.sentence_lbl.pack(side="right")

        # Right Column: Voice Controls & History
        right_box = tk.Frame(content_frame, bg=self.surface_color, width=280)
        right_box.pack(side="right", fill="y")
        right_box.pack_propagate(False)

        # Settings Card
        settings_card = tk.Frame(right_box, bg=self.surface_color, padx=12, pady=10)
        settings_card.pack(fill="x")

        tk.Label(settings_card, text="🎙️ Kokoro Voice (FP32 Offline)", font=("Sans", 10, "bold"), bg=self.surface_color, fg=self.accent_color).pack(anchor="w", pady=(0, 6))

        initial_voice = normalize_voice(self.config.get("voice"))
        self.voice_var = tk.StringVar(value=VOICES[initial_voice])
        voice_dropdown_values = list(VOICES.values())
        self.voice_cb = ttk.Combobox(settings_card, textvariable=self.voice_var, values=voice_dropdown_values, state="readonly", font=("Sans", 9))
        self.voice_cb.pack(fill="x", pady=(0, 12))
        self.voice_cb.bind("<<ComboboxSelected>>", self.on_config_change)

        # Speed / Rate Slider + quick step buttons
        tk.Label(settings_card, text="⚡ Speech Speed / Rate", font=("Sans", 9, "bold"), bg=self.surface_color, fg="#cdd6f4").pack(anchor="w")
        rate_header = tk.Frame(settings_card, bg=self.surface_color)
        rate_header.pack(fill="x", pady=(0, 2))
        init_rate = self.config.get("rate", 0)
        init_speed = rate_to_speed(init_rate)
        self.rate_val_lbl = tk.Label(rate_header, text=f"{init_rate:+d}% ({init_speed:.2f}x)", font=("Sans", 8), bg=self.surface_color, fg="#a6adc8")
        self.rate_val_lbl.pack(side="left")

        for step_lbl, step_delta in (("+0.1x", 10), ("-0.1x", -10)):
            tk.Button(
                rate_header,
                text=step_lbl,
                font=("Sans", 7, "bold"),
                bg="#45475a",
                fg="#cdd6f4",
                activebackground="#585b70",
                relief="flat",
                padx=5,
                pady=0,
                cursor="hand2",
                command=lambda d=step_delta: self.adjust_speed(d),
            ).pack(side="right", padx=(3, 0))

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
        self.rate_scale.set(init_rate)
        self.rate_scale.pack(fill="x", pady=(0, 12))

        # Pitch Slider
        tk.Label(settings_card, text="🎵 Voice Pitch (fallback only)", font=("Sans", 9, "bold"), bg=self.surface_color, fg="#cdd6f4").pack(anchor="w")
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
        hud_cb.pack(anchor="w", pady=(0, 4))

        # Smart Text Cleaner Checkbox
        self.clean_var = tk.BooleanVar(value=self.config.get("clean_text", True))
        clean_cb = tk.Checkbutton(
            settings_card,
            text="Clean Markdown, HTML & paths",
            variable=self.clean_var,
            bg=self.surface_color,
            fg="#cdd6f4",
            selectcolor="#1e1e2e",
            activebackground=self.surface_color,
            command=self.on_config_change
        )
        clean_cb.pack(anchor="w", pady=(0, 6))

        # Inspect last sanitized reading button
        debug_row = tk.Frame(settings_card, bg=self.surface_color)
        debug_row.pack(fill="x", pady=(0, 8))
        tk.Button(
            debug_row,
            text="🔍 Inspect Last Clean",
            font=("Sans", 8, "bold"),
            bg="#45475a",
            fg="#cdd6f4",
            activebackground="#585b70",
            relief="flat",
            padx=8,
            pady=3,
            cursor="hand2",
            command=self.show_last_log_dialog,
        ).pack(side="left")
        self.log_stats_lbl = tk.Label(debug_row, text="", font=("Sans", 7), bg=self.surface_color, fg="#6c7086")
        self.log_stats_lbl.pack(side="right")
        self._update_log_stats_label()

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

    def _save_current_config(self):
        with self._config_lock:
            snapshot = self.config.copy()
        mtime = save_config(snapshot)
        if mtime is not None:
            with self._config_lock:
                self._config_mtime = mtime

    def reload_config_if_changed(self, force=False):
        """Reload config.json when modified externally (or when forced)."""
        if not os.path.exists(CONFIG_FILE):
            with self._config_lock:
                return self.config.copy()
        try:
            mtime = os.path.getmtime(CONFIG_FILE)
        except OSError:
            with self._config_lock:
                return self.config.copy()

        with self._config_lock:
            if not force and mtime == self._config_mtime:
                return self.config.copy()

        fresh = load_config()
        fresh["voice"] = normalize_voice(fresh.get("voice"))
        fresh["rate"] = clamp_rate(fresh.get("rate", 0))
        fresh["pitch"] = max(-40, min(40, int(fresh.get("pitch", 0))))
        with self._config_lock:
            old_snapshot = self.config.copy()
            self.config = fresh.copy()
            self._config_mtime = mtime

        if fresh != old_snapshot:
            print(
                f"[TTS] Reloaded config.json: voice='{fresh['voice']}', "
                f"rate={fresh['rate']:+d}%, pitch={fresh['pitch']:+d}Hz",
                flush=True,
            )
            if self._ui_ready:
                self.root.after(0, self._sync_ui_from_config)
        return fresh

    def _sync_ui_from_config(self):
        if not self._ui_ready:
            return
        with self._config_lock:
            cfg = self.config.copy()
        self._syncing_ui = True
        try:
            voice_id = normalize_voice(cfg.get("voice"))
            if voice_id in VOICES:
                self.voice_var.set(VOICES[voice_id])
            rate = clamp_rate(cfg.get("rate", 0))
            speed = rate_to_speed(rate)
            self.rate_scale.set(rate)
            self.rate_val_lbl.config(text=f"{rate:+d}% ({speed:.2f}x)" if rate != 0 else "0% (1.00x)")
            pitch = max(-40, min(40, int(cfg.get("pitch", 0))))
            self.pitch_scale.set(pitch)
            self.pitch_val_lbl.config(text=f"{pitch:+d}Hz" if pitch != 0 else "0Hz (Normal)")
            self.hud_var.set(bool(cfg.get("show_hud", True)))
            self.clean_var.set(bool(cfg.get("clean_text", True)))
            self.sanitize_logger.set_max_mb(cfg.get("log_max_mb", DEFAULT_LOG_MAX_MB))
            self._update_log_stats_label()
        finally:
            self._syncing_ui = False

    def adjust_speed(self, delta_percent):
        with self._config_lock:
            cur_rate = self.config.get("rate", 0)
            new_rate = clamp_rate(cur_rate + int(delta_percent))
            self.config["rate"] = new_rate
        self._save_current_config()
        self._sync_ui_from_config()
        self.player.update_settings(rate=new_rate, notify=True)
        return new_rate

    def set_speed_spec(self, spec):
        """Parse speed spec like '+10', '-10', '+0.1x', '1.5x', or '25' and apply immediately."""
        s = (spec or "").strip().lower()
        if not s:
            return None
        with self._config_lock:
            cur_rate = self.config.get("rate", 0)
        try:
            if s.endswith("x"):
                val = float(s[:-1])
                if s.startswith(("+", "-")):
                    new_rate = clamp_rate(cur_rate + val * 100.0)
                else:
                    new_rate = clamp_rate((val - 1.0) * 100.0)
            elif s.startswith(("+", "-")):
                new_rate = clamp_rate(cur_rate + float(s))
            else:
                new_rate = clamp_rate(float(s))
        except ValueError:
            return None
        with self._config_lock:
            self.config["rate"] = new_rate
        self._save_current_config()
        self._sync_ui_from_config()
        self.player.update_settings(rate=new_rate, notify=True)
        return new_rate

    def _highlight_active_sentence(self, sentence, active):
        self.text_editor.tag_remove("active_sentence", "1.0", "end")
        if not active or not sentence:
            return
        snippet = sentence.strip()
        if not snippet:
            return
        pos = self.text_editor.search(snippet, "1.0", stopindex="end")
        if pos:
            end_pos = f"{pos}+{len(snippet)}c"
            self.text_editor.tag_add("active_sentence", pos, end_pos)
            self.text_editor.see(pos)

    def update_word_count(self, event=None):
        content = self.text_editor.get("1.0", "end-1c").strip()
        words = len(content.split()) if content else 0
        chars = len(content)
        self.info_lbl.config(text=f"{words} words | {chars} characters")

    def on_rate_change(self, val):
        v = clamp_rate(val)
        speed = rate_to_speed(v)
        label = f"{v:+d}% ({speed:.2f}x)" if v != 0 else "0% (1.00x)"
        self.rate_val_lbl.config(text=label)
        if not self._ui_ready or self._syncing_ui:
            return
        with self._config_lock:
            self.config["rate"] = v
        self._save_current_config()
        self.player.update_settings(rate=v, notify=True)

    def on_pitch_change(self, val):
        v = max(-40, min(40, int(float(val))))
        label = f"{v:+d}Hz" if v != 0 else "0Hz (Normal)"
        self.pitch_val_lbl.config(text=label)
        if not self._ui_ready or self._syncing_ui:
            return
        with self._config_lock:
            self.config["pitch"] = v
        self._save_current_config()
        self.player.update_settings(pitch=v, notify=True)

    def on_config_change(self, event=None):
        if not self._ui_ready or self._syncing_ui:
            return
        selected = self.voice_var.get()
        voice_id = VOICE_LABEL_TO_ID.get(selected, normalize_voice(selected))
        show_hud = bool(self.hud_var.get())
        clean_text = bool(self.clean_var.get())
        with self._config_lock:
            self.config["voice"] = voice_id
            self.config["show_hud"] = show_hud
            self.config["clean_text"] = clean_text
        self._save_current_config()
        self.player.update_settings(voice=voice_id, notify=True)

    def on_player_state_change(self, state, extra_info=""):
        def update():
            self._update_tray()
            status = self.player.get_status()
            cur_state = status["state"]
            sentence = status["text"] or extra_info
            idx = status["index"]
            total = status["total"]
            speed = status["speed"]
            rate = status["rate"]
            show_hud = self.config.get("show_hud", True)

            if total > 0 and cur_state in (
                TTSPlayer.STATE_PLAYING, TTSPlayer.STATE_SYNTHESIZING, TTSPlayer.STATE_PAUSED
            ):
                self.sentence_lbl.config(text=f"Sentence {idx + 1} / {total}")
                self._highlight_active_sentence(sentence, True)
            else:
                self.sentence_lbl.config(text="")
                self._highlight_active_sentence("", False)

            if cur_state == TTSPlayer.STATE_PLAYING:
                self.status_badge.config(text="● Speaking...", fg=self.green_color, bg="#1c3024")
                self.btn_pause.config(text="⏸️ Pause")
                if show_hud:
                    self.hud.show(sentence, cur_state, index=idx, total=total, speed=speed, rate=rate)
            elif cur_state == TTSPlayer.STATE_SYNTHESIZING:
                self.status_badge.config(text="⚡ Synthesizing...", fg=self.yellow_color, bg="#332a18")
                if show_hud:
                    self.hud.show(sentence, cur_state, index=idx, total=total, speed=speed, rate=rate)
            elif cur_state == TTSPlayer.STATE_PAUSED:
                self.status_badge.config(text="⏸️ Paused", fg="#fab387", bg="#33251a")
                self.btn_pause.config(text="▶️ Resume")
                if show_hud:
                    self.hud.show(sentence, cur_state, index=idx, total=total, speed=speed, rate=rate)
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

    def _update_log_stats_label(self):
        if not hasattr(self, "log_stats_lbl"):
            return
        try:
            st = self.sanitize_logger.get_stats()
            self.log_stats_lbl.config(text=f"{st['total_mb']:.1f}/{st['max_mb']:.0f} MB")
        except Exception:
            pass

    def show_last_log_dialog(self):
        """Open a simple inspector window comparing raw input vs cleaned spoken text."""
        entry = self.sanitize_logger.get_last()
        stats = self.sanitize_logger.get_stats()

        win = tk.Toplevel(self.root)
        win.title("Last Cleaned Speech Log")
        win.geometry("820x560")
        win.configure(bg=self.bg_color)

        top = tk.Frame(win, bg=self.surface_color, padx=12, pady=8)
        top.pack(fill="x")

        if entry:
            rules = entry.get("rules_applied") or {}
            rules_str = ", ".join(f"{k}: {v}" for k, v in rules.items()) or "none"
            flagged = entry.get("flagged_artifacts") or []
            status_text = (
                f"[{entry.get('timestamp', '')}] source={entry.get('source', '')} | "
                f"cleaner={'ON' if entry.get('cleaner_enabled') else 'OFF'} | "
                f"sentences={entry.get('sentences_count', 0)} | "
                f"logs={stats['total_mb']:.2f}/{stats['max_mb']:.0f} MB"
            )
            tk.Label(top, text=status_text, font=("Sans", 9, "bold"), bg=self.surface_color, fg=self.accent_color).pack(anchor="w")
            tk.Label(top, text=f"Rules: {rules_str}", font=("Sans", 8), bg=self.surface_color, fg="#bac2de", wraplength=760, justify="left").pack(anchor="w", pady=(2, 0))
            if flagged:
                flag_preview = "; ".join(f"{a['kind']}: {a['sample']}" for a in flagged[:6])
                tk.Label(top, text=f"Flagged leftovers ({len(flagged)}): {flag_preview}", font=("Sans", 8, "bold"), bg=self.surface_color, fg=self.yellow_color, wraplength=760, justify="left").pack(anchor="w", pady=(2, 0))
            else:
                tk.Label(top, text="Flagged leftovers: none detected", font=("Sans", 8), bg=self.surface_color, fg=self.green_color).pack(anchor="w", pady=(2, 0))
        else:
            tk.Label(top, text=f"No reading logs yet. Storage: {stats['total_mb']:.2f}/{stats['max_mb']:.0f} MB", font=("Sans", 9), bg=self.surface_color, fg="#a6adc8").pack(anchor="w")

        btn_row = tk.Frame(top, bg=self.surface_color)
        btn_row.pack(fill="x", pady=(6, 0))

        def _clear():
            self.sanitize_logger.clear()
            self._update_log_stats_label()
            win.destroy()

        tk.Button(btn_row, text="Clear Logs", font=("Sans", 8), bg="#45475a", fg=self.red_color, relief="flat", padx=8, pady=2, cursor="hand2", command=_clear).pack(side="right")

        panes = tk.Frame(win, bg=self.bg_color, padx=10, pady=10)
        panes.pack(fill="both", expand=True)

        left = tk.Frame(panes, bg=self.bg_color)
        left.pack(side="left", fill="both", expand=True, padx=(0, 6))
        tk.Label(left, text="Cleaned (Spoken)", font=("Sans", 9, "bold"), bg=self.bg_color, fg=self.green_color).pack(anchor="w")
        clean_box = ScrolledText(left, font=("Sans", 9), bg="#181825", fg="#cdd6f4", wrap="word", relief="flat", bd=6)
        clean_box.pack(fill="both", expand=True)
        clean_box.insert("1.0", entry.get("clean_text", "") if entry else "")
        clean_box.config(state="disabled")

        right = tk.Frame(panes, bg=self.bg_color)
        right.pack(side="right", fill="both", expand=True, padx=(6, 0))
        tk.Label(right, text="Original (Raw Input)", font=("Sans", 9, "bold"), bg=self.bg_color, fg="#bac2de").pack(anchor="w")
        raw_box = ScrolledText(right, font=("Sans", 9), bg="#181825", fg="#a6adc8", wrap="word", relief="flat", bd=6)
        raw_box.pack(fill="both", expand=True)
        raw_box.insert("1.0", entry.get("raw_text", "") if entry else "")
        raw_box.config(state="disabled")

    def speak_custom_text(self, text, source="clipboard"):
        """Load text into editor, clean for speech, log raw/clean pair, save history, and speak."""
        raw_text = text.strip()
        if not raw_text:
            return

        cfg = self.reload_config_if_changed()
        cleaner_enabled = bool(cfg.get("clean_text", True))
        if cleaner_enabled:
            spoken_text, rules, flagged = clean_for_speech(raw_text)
            if not spoken_text.strip():
                spoken_text = raw_text
        else:
            spoken_text = raw_text
            rules = {}
            flagged = detect_leftover_artifacts(spoken_text)

        self.sanitize_logger.set_max_mb(cfg.get("log_max_mb", DEFAULT_LOG_MAX_MB))
        sentences_count = len(split_text_chunks(spoken_text, max_chars=320))
        if cfg.get("enable_debug_log", True):
            self.sanitize_logger.record(
                raw_text=raw_text,
                clean_text=spoken_text,
                rules=rules,
                flagged=flagged,
                source=source,
                sentences_count=sentences_count,
                enabled=cleaner_enabled,
            )
            self._update_log_stats_label()

        if cleaner_enabled:
            applied = ", ".join(f"{k}={v}" for k, v in rules.items() if v) or "no changes"
            print(f"[TTS Clean] {applied} | flagged={len(flagged)}", flush=True)

        self.text_editor.delete("1.0", "end")
        self.text_editor.insert("1.0", raw_text)
        self.update_word_count()
        self._add_to_history(spoken_text)

        self.player.speak(
            spoken_text,
            voice=normalize_voice(cfg.get("voice")),
            rate_percent=cfg.get("rate", 0),
            pitch_hz=cfg.get("pitch", 0),
        )

    def read_clipboard(self):
        """Read current text from clipboard, update text box, and speak."""
        text = get_clipboard_text()
        if not text:
            print("[TTS] Clipboard is empty!", flush=True)
            self.hud.show_toast("Clipboard is empty! Copy text with Ctrl+C first.", icon="⚠️")
            return

        print(f"[TTS] Reading clipboard: {text[:60]}...", flush=True)
        self.speak_custom_text(text, source="clipboard")

    def speak_editor_text(self):
        text = self.text_editor.get("1.0", "end-1c").strip()
        if not text:
            self.hud.show_toast("Please type or paste some text first.", icon="ℹ️")
            return

        self.speak_custom_text(text, source="editor")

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
                self.speak_custom_text(text, source="history")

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
                    elif cmd == "NEXT":
                        self.root.after(0, self.player.next_sentence)
                        conn.sendall(b"OK\n")
                    elif cmd == "PREV":
                        self.root.after(0, self.player.prev_sentence)
                        conn.sendall(b"OK\n")
                    elif cmd == "SPEED":
                        parts = data.split(" ", 1)
                        if len(parts) > 1:
                            spec = parts[1].strip()
                            self.root.after(0, lambda sp=spec: self.set_speed_spec(sp))
                        conn.sendall(b"OK\n")
                    elif cmd == "RELOAD":
                        def _do_reload():
                            cfg = self.reload_config_if_changed(force=True)
                            self.player.update_settings(
                                voice=cfg.get("voice"),
                                rate=cfg.get("rate"),
                                pitch=cfg.get("pitch"),
                                notify=True,
                            )
                        self.root.after(0, _do_reload)
                        conn.sendall(b"OK\n")
                    elif cmd == "STATUS":
                        status = self.player.get_status()
                        status["clean_text"] = bool(self.config.get("clean_text", True))
                        status["log_stats"] = self.sanitize_logger.get_stats()
                        conn.sendall((json.dumps(status) + "\n").encode("utf-8"))
                    elif cmd == "LAST_LOG":
                        entry = self.sanitize_logger.get_last() or {}
                        conn.sendall((json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
                    elif cmd == "LOG_STATS":
                        conn.sendall((json.dumps(self.sanitize_logger.get_stats()) + "\n").encode("utf-8"))
                    elif cmd == "CLEAR_LOGS":
                        removed = self.sanitize_logger.clear()
                        self.root.after(0, self._update_log_stats_label)
                        conn.sendall((json.dumps({"cleared": removed}) + "\n").encode("utf-8"))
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
                            self.root.after(0, lambda text=t: self.speak_custom_text(text, source="ipc"))
                        conn.sendall(b"OK\n")
                    conn.close()
            except Exception as e:
                print(f"Socket server error: {e}", flush=True)

        threading.Thread(target=server_loop, daemon=True).start()

    def _start_evdev_listener(self):
        """Direct kernel evdev listener for exact Super + S shortcut (ignores Shift/Ctrl/Alt chords like Super+Shift+S)."""
        EVENT_FORMAT = 'llHHi'
        EVENT_SIZE = struct.calcsize(EVENT_FORMAT)
        EV_KEY = 1
        KEY_LEFTMETA = 125
        KEY_RIGHTMETA = 126
        KEY_LEFTSHIFT = 42
        KEY_RIGHTSHIFT = 54
        KEY_LEFTCTRL = 29
        KEY_RIGHTCTRL = 97
        KEY_LEFTALT = 56
        KEY_RIGHTALT = 100
        KEY_S = 31

        META_KEYS = {KEY_LEFTMETA, KEY_RIGHTMETA}
        OTHER_MOD_KEYS = {
            KEY_LEFTSHIFT, KEY_RIGHTSHIFT,
            KEY_LEFTCTRL, KEY_RIGHTCTRL,
            KEY_LEFTALT, KEY_RIGHTALT,
        }

        def listener_loop():
            last_trigger = 0.0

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

                meta_down = set()
                other_mod_down = set()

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
                                    if code in META_KEYS:
                                        if val in (1, 2):
                                            meta_down.add((fd, code))
                                        elif val == 0:
                                            meta_down.discard((fd, code))
                                    elif code in OTHER_MOD_KEYS:
                                        if val in (1, 2):
                                            other_mod_down.add((fd, code))
                                        elif val == 0:
                                            other_mod_down.discard((fd, code))
                                    elif code == KEY_S and val == 1 and meta_down and not other_mod_down:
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


def send_socket_command(cmd, return_response=False):
    if not os.path.exists(SOCKET_PATH):
        return None if return_response else False
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2.0)
        s.connect(SOCKET_PATH)
        s.sendall(f"{cmd}\n".encode("utf-8"))
        res = s.recv(65536).decode("utf-8", errors="ignore").strip()
        s.close()
        return res if return_response else True
    except Exception:
        return None if return_response else False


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
    elif "--pause" in args:
        if send_socket_command("PAUSE"):
            sys.exit(0)
    elif "--next" in args:
        if send_socket_command("NEXT"):
            sys.exit(0)
    elif "--prev" in args:
        if send_socket_command("PREV"):
            sys.exit(0)
    elif "--reload" in args:
        if send_socket_command("RELOAD"):
            sys.exit(0)
    elif "--speed" in args:
        idx = args.index("--speed")
        if idx + 1 < len(args):
            if send_socket_command(f"SPEED {args[idx + 1]}"):
                sys.exit(0)
    elif "--status" in args:
        resp = send_socket_command("STATUS", return_response=True)
        if resp is not None:
            print(resp, flush=True)
            sys.exit(0)
        sys.exit(1)
    elif "--last-log" in args or "--inspect-last" in args:
        logger = SanitizeLogger(max_mb=load_config().get("log_max_mb", DEFAULT_LOG_MAX_MB))
        entry = logger.get_last()
        if not entry:
            print("No sanitize logs recorded yet.", flush=True)
            sys.exit(0)
        if "--json" in args:
            print(json.dumps(entry, indent=2, ensure_ascii=False), flush=True)
        else:
            stats = logger.get_stats()
            print(f"Timestamp : {entry.get('timestamp', '')}")
            print(f"Source    : {entry.get('source', '')} (cleaner={'ON' if entry.get('cleaner_enabled') else 'OFF'})")
            print(f"Sentences : {entry.get('sentences_count', 0)} | chars: {entry.get('raw_chars', 0)} -> {entry.get('clean_chars', 0)}")
            print(f"Log Usage : {stats['total_mb']:.3f} MB / {stats['max_mb']:.1f} MB ({stats['usage_pct']:.2f}%) [{stats['file_count']} file(s)]")
            print(f"Rules     : {json.dumps(entry.get('rules_applied', {}))}")
            flagged = entry.get("flagged_artifacts") or []
            print(f"Flagged   : {len(flagged)}" + (f" -> {flagged}" if flagged else " (clean)"))
            print("\n--- CLEANED (SPOKEN) ---\n" + entry.get("clean_text", ""))
            print("\n--- ORIGINAL (RAW) ---\n" + entry.get("raw_text", ""))
        sys.exit(0)
    elif "--log-stats" in args:
        logger = SanitizeLogger(max_mb=load_config().get("log_max_mb", DEFAULT_LOG_MAX_MB))
        print(json.dumps(logger.get_stats(), indent=2), flush=True)
        sys.exit(0)
    elif "--clear-logs" in args:
        logger = SanitizeLogger(max_mb=load_config().get("log_max_mb", DEFAULT_LOG_MAX_MB))
        removed = logger.clear()
        send_socket_command("CLEAR_LOGS")
        print(f"Cleared {removed} log file(s).", flush=True)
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

    shutdown_event = threading.Event()

    def _cleanup_and_exit(*_args):
        shutdown_event.set()

    def _poll_shutdown():
        if shutdown_event.is_set():
            app.hud.shutdown()
            app.player.shutdown()
            try:
                root.quit()
                root.destroy()
            except Exception:
                pass
            return
        root.after(200, _poll_shutdown)

    atexit.register(app.player.shutdown)
    signal.signal(signal.SIGTERM, _cleanup_and_exit)
    signal.signal(signal.SIGINT, _cleanup_and_exit)
    root.after(200, _poll_shutdown)
    root.mainloop()


if __name__ == "__main__":
    main()
