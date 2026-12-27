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
import logging
from gi.repository import GLib

from diag_log import install_exception_hooks, log_startup, setup_logger, start_stderr_pump

LOG = logging.getLogger("clipboard-tts")
DIAG_LOG_DIR = os.path.expanduser("~/.local/share/clipboard-tts/logs")
DIAG_LOG_NAME = "tts.log"


def _idle(fn, *args):
    """Schedule fn(*args) once on the GLib main loop (always returns False)."""
    def _runner():
        fn(*args)
        return False
    GLib.idle_add(_runner)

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
                    LOG.warning("[Kokoro Worker stderr] %s", line)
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
    for cmd in (["wl-paste", "--no-newline"], ["wl-paste", "-t", "text/plain"]):
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=1.5,
                text=True
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
            if res.returncode != 0:
                err = (res.stderr or "").strip()
                if err and "nothing is copied" not in err.lower() and "no selection" not in err.lower():
                    LOG.warning("Clipboard read failed (%s rc=%s): %s", " ".join(cmd), res.returncode, err)
        except FileNotFoundError:
            break
        except Exception as exc:
            LOG.warning("Clipboard read error (%s): %s", " ".join(cmd), exc)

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
        if res.returncode != 0:
            err = (res.stderr or "").strip()
            if err and "not available" not in err.lower() and "nothing" not in err.lower():
                LOG.warning("Clipboard read failed (xclip rc=%s): %s", res.returncode, err)
    except FileNotFoundError:
        pass
    except Exception as exc:
        LOG.warning("Clipboard read error (xclip): %s", exc)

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
                stderr=subprocess.PIPE,
                text=True,
            )
            with self.lock:
                if self._run_id != run_id or cancel_event.is_set() or skip_event.is_set():
                    self._terminate_proc(proc, ipc_path=ipc_path)
                    self._playing_path = None
                    self._active_mpv_ipc = None
                    return False
                self.current_process = proc

            _, stderr_out = proc.communicate()
            aborted = cancel_event.is_set() or skip_event.is_set()
            if proc.returncode not in (0, None) and not aborted:
                LOG.warning("mpv exited abnormally (rc=%s): %s", proc.returncode, (stderr_out or "").strip() or "no stderr")
            return not aborted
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
        _idle(self.app.on_tray_click)

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii", out_signature="")
    def SecondaryActivate(self, x, y):
        _idle(self.app.show_window)

    @dbus.service.method("org.kde.StatusNotifierItem", in_signature="ii", out_signature="")
    def ContextMenu(self, x, y):
        _idle(self.app.show_window)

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
        icon = "clipboard-tts-active" if is_active else "clipboard-tts"
        status = "NeedsAttention" if is_active else "Active"
        tip_title = "Text-to-Speech (Super + S)"
        tip_text = "🔊 Speaking text... (Click to stop)" if is_active else "🔊 Click to speak copied text (Super+S)\nRight-click to open reader"
        icon_theme_path = os.path.join(APP_DIR, "icons")

        return {
            "Category": "ApplicationStatus",
            "Id": "clipboard-tts",
            "Title": "Text to Speech Reader",
            "Status": status,
            "IconName": icon,
            "OverlayIconName": "",
            "AttentionIconName": "clipboard-tts-active",
            "AttentionMovieName": "",
            "IconThemePath": icon_theme_path if os.path.isdir(icon_theme_path) else "",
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
        on_stop=None,
        on_click=None,
        on_prev=None,
        on_next=None,
        on_toggle_pause=None,
        on_speed_delta=None,
    ):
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
        self._last_fail_time = 0.0
        self._respawn_backoff = 3.0
        self._ensure_proc()
        atexit.register(self.shutdown)

    def _ensure_proc(self):
        if self._closed or not os.path.isfile(self._script):
            return None
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc
            if self._last_fail_time and (time.monotonic() - self._last_fail_time) < self._respawn_backoff:
                return None
            try:
                proc = subprocess.Popen(
                    [sys.executable, self._script],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                self._proc = proc
                LOG.info("[TTS HUD] Launched hud_overlay.py (pid=%d)", proc.pid)
                start_stderr_pump(LOG, proc, "TTS HUD")
                threading.Thread(target=self._read_events, args=(proc,), name="tts-hud-events", daemon=True).start()
                return proc
            except Exception as exc:
                self._last_fail_time = time.monotonic()
                LOG.exception("[TTS HUD] Failed to launch GTK4 overlay: %s", exc)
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
                if ev == "ready":
                    self._last_fail_time = 0.0
                    LOG.info("[TTS HUD] Overlay ready (pid=%d)", proc.pid)
                elif ev == "stop" and self.on_stop:
                    _idle(self.on_stop)
                elif ev == "click" and self.on_click:
                    _idle(self.on_click)
                elif ev == "prev" and self.on_prev:
                    _idle(self.on_prev)
                elif ev == "next" and self.on_next:
                    _idle(self.on_next)
                elif ev == "toggle_pause" and self.on_toggle_pause:
                    _idle(self.on_toggle_pause)
                elif ev == "speed_delta" and self.on_speed_delta:
                    delta = int(msg.get("delta", 0))
                    if delta:
                        _idle(self.on_speed_delta, delta)
        except Exception as exc:
            LOG.warning("[TTS HUD] Event reader error: %s", exc)
        rc = proc.wait()
        with self._lock:
            if self._proc is proc:
                self._proc = None
            if not self._closed:
                if rc != 0:
                    self._last_fail_time = time.monotonic()
                LOG.warning("[TTS HUD] Overlay exited unexpectedly (pid=%d, rc=%s)", proc.pid, rc)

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


class DashboardBridge:
    """Manages the GTK 4 + Libadwaita dashboard helper subprocess (lazy start, instant reopen)."""

    def __init__(self, on_event=None):
        self.on_event = on_event
        self._proc = None
        self._lock = threading.Lock()
        self._script = os.path.join(APP_DIR, "dashboard_ui.py")
        self._closed = False
        self._ready = False
        self._pending_show = False
        self._last_fail_time = 0.0
        self._respawn_backoff = 3.0
        atexit.register(self.shutdown)

    def _is_running(self):
        return self._proc is not None and self._proc.poll() is None

    def _ensure_proc(self, for_show=False):
        if self._closed or not os.path.isfile(self._script):
            return None
        with self._lock:
            if self._is_running():
                return self._proc
            if not for_show:
                return None
            if self._last_fail_time and (time.monotonic() - self._last_fail_time) < self._respawn_backoff:
                return None
            self._ready = False
            self._pending_show = True
            try:
                proc = subprocess.Popen(
                    [sys.executable, self._script],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                self._proc = proc
                LOG.info("[TTS UI] Launched dashboard_ui.py (pid=%d)", proc.pid)
                start_stderr_pump(LOG, proc, "TTS UI")
                threading.Thread(target=self._read_events, args=(proc,), name="tts-ui-events", daemon=True).start()
                return proc
            except Exception as exc:
                self._last_fail_time = time.monotonic()
                LOG.exception("[TTS UI] Failed to launch GTK4 dashboard: %s", exc)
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
                if ev == "ready":
                    with self._lock:
                        self._ready = True
                        self._last_fail_time = 0.0
                    LOG.info("[TTS UI] Dashboard ready (pid=%d)", proc.pid)
                if self.on_event:
                    _idle(self.on_event, msg)
        except Exception as exc:
            LOG.warning("[TTS UI] Event reader error: %s", exc)
        rc = proc.wait()
        with self._lock:
            if self._proc is proc:
                self._proc = None
                self._ready = False
            if not self._closed:
                if rc != 0:
                    self._last_fail_time = time.monotonic()
                LOG.warning("[TTS UI] Dashboard exited unexpectedly (pid=%d, rc=%s)", proc.pid, rc)

    def send(self, payload, ensure_running=False):
        proc = self._ensure_proc(for_show=ensure_running)
        if not proc or not proc.stdin:
            return False
        data = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._lock:
            if self._proc is not proc or proc.poll() is not None:
                return False
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
                return True
            except Exception:
                self._proc = None
                self._ready = False
                return False

    def show(self):
        with self._lock:
            running = self._is_running()
            ready = self._ready
            if not running:
                self._pending_show = True
        if not running:
            self._ensure_proc(for_show=True)
            return
        if ready:
            self.send({"cmd": "show"})
        else:
            with self._lock:
                self._pending_show = True

    def consume_pending_show(self):
        with self._lock:
            val = self._pending_show
            self._pending_show = False
            return val

    def shutdown(self):
        self._closed = True
        with self._lock:
            proc = self._proc
            self._proc = None
            self._ready = False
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


class TTSAppDaemon:
    """Headless GLib daemon coordinating Kokoro playback, HUD, GTK4 dashboard, tray, and IPC."""

    def __init__(self, loop, start_minimized=False):
        self.loop = loop
        self._config_lock = threading.Lock()
        self.config = load_config()
        self.config["voice"] = normalize_voice(self.config.get("voice"))
        self.config["rate"] = clamp_rate(self.config.get("rate", 0))
        self._config_mtime = os.path.getmtime(CONFIG_FILE) if os.path.exists(CONFIG_FILE) else 0.0
        self.history = load_history()
        self._last_editor_text = ""
        self._shutting_down = False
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
            on_stop=self.player.stop,
            on_click=self.show_window,
            on_prev=self.player.prev_sentence,
            on_next=self.player.next_sentence,
            on_toggle_pause=self.player.toggle_pause,
            on_speed_delta=self.adjust_speed,
        )
        self.dashboard = DashboardBridge(on_event=self._on_dashboard_event)

        self.tray_sni = None
        self.tray_bus = None
        self.tray_bus_name = None

        self._start_socket_server()
        self._start_evdev_listener()
        self._start_tray_icon()
        self.player.warmup()

        if not start_minimized:
            self.show_window()

        print(f"[TTS Daemon] Initialized successfully with Kokoro voice '{self.config.get('voice')}'", flush=True)

    def shutdown(self):
        if self._shutting_down:
            return
        self._shutting_down = True
        self.dashboard.shutdown()
        self.hud.shutdown()
        self.player.shutdown()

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
            self.sanitize_logger.set_max_mb(fresh.get("log_max_mb", DEFAULT_LOG_MAX_MB))
            print(
                f"[TTS] Reloaded config.json: voice='{fresh['voice']}', "
                f"rate={fresh['rate']:+d}%, pitch={fresh['pitch']:+d}Hz",
                flush=True,
            )
            self.dashboard.send({"cmd": "config", "config": fresh})
            self.dashboard.send({"cmd": "log_stats", "log_stats": self.sanitize_logger.get_stats()})
        return fresh

    def adjust_speed(self, delta_percent):
        with self._config_lock:
            cur_rate = self.config.get("rate", 0)
            new_rate = clamp_rate(cur_rate + int(delta_percent))
            self.config["rate"] = new_rate
            cfg_copy = self.config.copy()
        self._save_current_config()
        self.dashboard.send({"cmd": "config", "config": cfg_copy})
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
            cfg_copy = self.config.copy()
        self._save_current_config()
        self.dashboard.send({"cmd": "config", "config": cfg_copy})
        self.player.update_settings(rate=new_rate, notify=True)
        return new_rate

    def _on_dashboard_event(self, msg):
        ev = msg.get("event")
        if ev == "ready":
            with self._config_lock:
                cfg = self.config.copy()
            self.dashboard.send({
                "cmd": "init",
                "voices": [{"id": vid, "label": label} for vid, label in VOICES.items()],
                "config": cfg,
                "history": self.history,
                "log_stats": self.sanitize_logger.get_stats(),
                "status": self.player.get_status(),
            })
            if self._last_editor_text:
                self.dashboard.send({"cmd": "editor_text", "text": self._last_editor_text})
            if self.dashboard.consume_pending_show():
                self.dashboard.send({"cmd": "show"})
        elif ev == "read_clipboard":
            self.read_clipboard()
        elif ev == "speak_text":
            text = (msg.get("text") or "").strip()
            if text:
                self.speak_custom_text(text, source="editor")
            else:
                self.hud.show_toast("Please type or paste some text first.", icon="ℹ️")
        elif ev == "speak_history":
            idx = msg.get("index", -1)
            if isinstance(idx, int) and 0 <= idx < len(self.history):
                self.speak_custom_text(self.history[idx]["text"], source="history")
        elif ev == "clear_history":
            self.clear_history()
        elif ev == "prev":
            self.player.prev_sentence()
        elif ev == "next":
            self.player.next_sentence()
        elif ev == "toggle_pause":
            self.player.toggle_pause()
        elif ev == "stop":
            self.player.stop()
        elif ev == "speed_delta":
            delta = int(msg.get("delta", 0))
            if delta:
                self.adjust_speed(delta)
        elif ev == "set_config":
            update_kwargs = {}
            with self._config_lock:
                if "voice" in msg:
                    v = normalize_voice(msg["voice"])
                    self.config["voice"] = v
                    update_kwargs["voice"] = v
                if "rate" in msg:
                    r = clamp_rate(msg["rate"])
                    self.config["rate"] = r
                    update_kwargs["rate"] = r
                if "pitch" in msg:
                    p = max(-40, min(40, int(msg["pitch"])))
                    self.config["pitch"] = p
                    update_kwargs["pitch"] = p
                if "show_hud" in msg:
                    self.config["show_hud"] = bool(msg["show_hud"])
                if "clean_text" in msg:
                    self.config["clean_text"] = bool(msg["clean_text"])
            self._save_current_config()
            if update_kwargs:
                self.player.update_settings(notify=True, **update_kwargs)
        elif ev == "request_last_log":
            self.dashboard.send({
                "cmd": "last_log_data",
                "entry": self.sanitize_logger.get_last(),
                "stats": self.sanitize_logger.get_stats(),
            })
        elif ev == "clear_logs":
            self.sanitize_logger.clear()
            self.dashboard.send({"cmd": "log_stats", "log_stats": self.sanitize_logger.get_stats()})
        return False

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

            self.dashboard.send({"cmd": "status", "status": status})

            if cur_state in (TTSPlayer.STATE_PLAYING, TTSPlayer.STATE_SYNTHESIZING, TTSPlayer.STATE_PAUSED):
                if show_hud:
                    self.hud.show(sentence, cur_state, index=idx, total=total, speed=speed, rate=rate)
            else:
                self.hud.hide()
            return False

        GLib.idle_add(update)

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
        """Register Freedesktop StatusNotifierItem on the shared GLib main loop with bounded retry."""
        try:
            dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
            bus = dbus.SessionBus()
            service_name = f"org.kde.StatusNotifierItem-{os.getpid()}-2"
            bus_name = dbus.service.BusName(service_name, bus)
            sni = TTSSystemTraySNI(bus, self)

            self.tray_bus = bus
            self.tray_bus_name = bus_name
            self.tray_sni = sni
        except Exception as e:
            LOG.error("[TTS Tray] D-Bus setup error: %s", e)
            return

        state = {"attempt": 0}
        max_attempts = 6

        def _try_register():
            if self._shutting_down:
                return False
            state["attempt"] += 1
            attempt = state["attempt"]
            try:
                watcher = bus.get_object("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher")
                watcher_iface = dbus.Interface(watcher, "org.kde.StatusNotifierWatcher")
                watcher_iface.RegisterStatusNotifierItem(service_name)
                LOG.info("[TTS Tray] Registered %s with KDE StatusNotifierWatcher", service_name)
                return False
            except Exception as e:
                if attempt < max_attempts:
                    delay = min(2 * attempt, 10)
                    LOG.warning(
                        "[TTS Tray] Registration attempt %d/%d failed (%s); retrying in %ds",
                        attempt,
                        max_attempts,
                        e,
                        delay,
                    )
                    GLib.timeout_add_seconds(delay, _try_register)
                else:
                    LOG.error("[TTS Tray] Registration failed after %d attempts: %s", max_attempts, e)
                return False

        _try_register()

    def on_tray_click(self):
        """Action when user clicks the bottom panel widget."""
        if self.player.is_active():
            print("[TTS] Tray clicked -> stopping playback", flush=True)
            self.player.stop()
        else:
            print("[TTS] Tray clicked -> reading clipboard", flush=True)
            self.read_clipboard()

    def speak_custom_text(self, text, source="clipboard"):
        """Clean text for speech, log raw/clean pair, save history, update UI, and speak."""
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
            self.dashboard.send({"cmd": "log_stats", "log_stats": self.sanitize_logger.get_stats()})

        if cleaner_enabled:
            applied = ", ".join(f"{k}={v}" for k, v in rules.items() if v) or "no changes"
            print(f"[TTS Clean] {applied} | flagged={len(flagged)}", flush=True)

        self._last_editor_text = raw_text
        self.dashboard.send({"cmd": "editor_text", "text": raw_text})
        self._add_to_history(spoken_text)

        self.player.speak(
            spoken_text,
            voice=normalize_voice(cfg.get("voice")),
            rate_percent=cfg.get("rate", 0),
            pitch_hz=cfg.get("pitch", 0),
        )

    def read_clipboard(self):
        """Read current text from clipboard and speak."""
        text = get_clipboard_text()
        if not text:
            print("[TTS] Clipboard is empty!", flush=True)
            self.hud.show_toast("Clipboard is empty! Copy text with Ctrl+C first.", icon="⚠️")
            return

        print(f"[TTS] Reading clipboard: {text[:60]}...", flush=True)
        self.speak_custom_text(text, source="clipboard")

    def _add_to_history(self, text):
        entry = {
            "time": time.strftime("%H:%M:%S"),
            "text": text[:300]
        }
        self.history.insert(0, entry)
        self.history = self.history[:50]
        save_history(self.history)
        self.dashboard.send({"cmd": "history", "history": self.history})

    def clear_history(self):
        self.history = []
        save_history([])
        self.dashboard.send({"cmd": "history", "history": self.history})

    def show_window(self):
        self.dashboard.show()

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
                        _idle(self.read_clipboard)
                        conn.sendall(b"OK\n")
                    elif cmd == "SPEAK_B64":
                        parts = data.split(" ", 1)
                        if len(parts) > 1:
                            try:
                                raw_text = base64.b64decode(parts[1]).decode("utf-8", errors="ignore")
                                _idle(self.speak_custom_text, raw_text, "clipboard")
                            except Exception as ex:
                                print(f"[TTS] Decode error: {ex}", flush=True)
                        conn.sendall(b"OK\n")
                    elif cmd == "STOP":
                        _idle(self.player.stop)
                        conn.sendall(b"OK\n")
                    elif cmd == "PAUSE":
                        _idle(self.player.toggle_pause)
                        conn.sendall(b"OK\n")
                    elif cmd == "NEXT":
                        _idle(self.player.next_sentence)
                        conn.sendall(b"OK\n")
                    elif cmd == "PREV":
                        _idle(self.player.prev_sentence)
                        conn.sendall(b"OK\n")
                    elif cmd == "SPEED":
                        parts = data.split(" ", 1)
                        if len(parts) > 1:
                            spec = parts[1].strip()
                            _idle(self.set_speed_spec, spec)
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
                        _idle(_do_reload)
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
                        self.dashboard.send({"cmd": "log_stats", "log_stats": self.sanitize_logger.get_stats()})
                        conn.sendall((json.dumps({"cleared": removed}) + "\n").encode("utf-8"))
                    elif cmd == "TOGGLE":
                        _idle(self.on_tray_click)
                        conn.sendall(b"OK\n")
                    elif cmd == "SHOW":
                        _idle(self.show_window)
                        conn.sendall(b"OK\n")
                    elif cmd == "PING":
                        conn.sendall(b"PONG\n")
                    elif cmd.startswith("SPEAK_TEXT"):
                        parts = data.split(" ", 1)
                        if len(parts) > 1:
                            t = parts[1]
                            _idle(self.speak_custom_text, t, "ipc")
                        conn.sendall(b"OK\n")
                    conn.close()
            except Exception as e:
                LOG.error("[TTS Socket] Server error: %s", e)

        threading.Thread(target=server_loop, name="tts-ipc", daemon=True).start()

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
            last_no_fd_log = 0.0

            while True:
                devices = glob.glob('/dev/input/event*')
                fds = {}
                open_errors = []
                for d in devices:
                    try:
                        fd = os.open(d, os.O_RDONLY | os.O_NONBLOCK)
                        fds[fd] = d
                    except Exception as exc:
                        open_errors.append(f"{d}: {exc}")

                if not fds:
                    now = time.monotonic()
                    if now - last_no_fd_log > 60.0:
                        LOG.warning("[evdev] Unable to open any /dev/input/event* device (found %d): %s", len(devices), "; ".join(open_errors[:5]))
                        last_no_fd_log = now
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
                                            _idle(self.read_clipboard)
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

    logger, log_path = setup_logger("clipboard-tts", DIAG_LOG_DIR, DIAG_LOG_NAME)
    install_exception_hooks(logger)
    log_startup(logger, "Clipboard TTS Daemon", log_path=log_path)
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        logger.warning("DISPLAY and WAYLAND_DISPLAY are both unset at daemon startup; GUI overlays, tray icon, and clipboard reading will be unavailable until started inside a graphical session.")

    loop = GLib.MainLoop()
    app = TTSAppDaemon(loop, start_minimized=start_minimized)

    def _shutdown_now(*_args):
        app.shutdown()
        if loop.is_running():
            loop.quit()
        return False

    atexit.register(app.player.shutdown)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _shutdown_now)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _shutdown_now)
    try:
        loop.run()
    finally:
        app.shutdown()


if __name__ == "__main__":
    main()
