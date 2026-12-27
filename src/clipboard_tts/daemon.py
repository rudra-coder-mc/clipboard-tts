"""Headless GLib daemon coordinating Kokoro playback, HUD, dashboard, tray, and IPC."""

import base64
import json
import logging
import os
import signal
import threading
import time
from typing import Any

from gi.repository import GLib

from clipboard_tts.chunking import split_text_chunks
from clipboard_tts.clipboard import get_clipboard_text
from clipboard_tts.config import (
    CONFIG_FILE,
    DIAG_LOG_DIR,
    DIAG_LOG_NAME,
    ICONS_DIR,
    ensure_dirs,
    get_socket_path,
    load_config,
    load_history,
    save_config,
    save_history,
    validate_config,
)
from clipboard_tts.evdev_listener import SuperSListener
from clipboard_tts.ipc import UnixSocketServer
from clipboard_tts.logging_setup import install_exception_hooks, log_startup, setup_logger
from clipboard_tts.player import TTSPlayer
from clipboard_tts.sanitizer import (
    DEFAULT_LOG_MAX_MB,
    SanitizeLogger,
    clean_for_speech,
    detect_leftover_artifacts,
)
from clipboard_tts.subprocess_bridge import SubprocessBridge
from clipboard_tts.tray import TrayIcon
from clipboard_tts.voices import (
    VOICES,
    clamp_pitch,
    clamp_rate,
    normalize_voice,
    parse_speed_spec,
)

LOG = logging.getLogger("clipboard-tts")


def _idle(fn, *args) -> None:
    def _runner() -> bool:
        fn(*args)
        return False

    GLib.idle_add(_runner)


class TTSAppDaemon:
    """Headless orchestrator connecting playback, overlays, tray icon, and IPC."""

    def __init__(self, loop: GLib.MainLoop, start_minimized: bool = False) -> None:
        ensure_dirs()
        self.loop = loop
        self._config_lock = threading.Lock()
        self.config = load_config()
        self._config_mtime = CONFIG_FILE.stat().st_mtime if CONFIG_FILE.exists() else 0.0
        self.history = load_history()
        self._last_editor_text = ""
        self._shutting_down = False
        self._pending_dashboard_show = False
        self.sanitize_logger = SanitizeLogger(max_mb=self.config.get("log_max_mb", DEFAULT_LOG_MAX_MB))

        self.player = TTSPlayer(
            on_state_change=self.on_player_state_change,
            config_provider=self.reload_config_if_changed,
        )
        self.player.update_settings(
            voice=self.config["voice"],
            rate=self.config["rate"],
            pitch=self.config["pitch"],
            notify=False,
        )

        self.hud = SubprocessBridge(
            tag="TTS HUD",
            module_name="clipboard_tts.ui.hud",
            on_event=lambda msg: _idle(self._on_hud_event, msg),
            lazy=False,
        )
        self.dashboard = SubprocessBridge(
            tag="TTS UI",
            module_name="clipboard_tts.ui.dashboard",
            on_event=lambda msg: _idle(self._on_dashboard_event, msg),
            lazy=True,
        )
        self.tray = TrayIcon(
            icons_dir=ICONS_DIR,
            is_active=self.player.is_active,
            on_activate=self.on_tray_click,
            on_secondary=self.show_window,
        )
        self.evdev = SuperSListener(on_trigger=lambda: _idle(self.read_clipboard))
        self.ipc = UnixSocketServer(get_socket_path(), self._handle_ipc_command)

        self.ipc.start()
        self.evdev.start()
        self.tray.start()
        self.player.warmup()

        if not start_minimized:
            self.show_window()

        LOG.info("[Daemon] Initialized with Kokoro voice '%s'", self.config["voice"])

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self.evdev.stop()
        self.ipc.stop()
        self.tray.stop()
        self.dashboard.shutdown()
        self.hud.shutdown()
        self.player.shutdown()

    def _get_config_copy(self) -> dict[str, Any]:
        with self._config_lock:
            return self.config.copy()

    def _save_current_config(self) -> None:
        snapshot = self._get_config_copy()
        mtime = save_config(snapshot)
        if mtime is not None:
            with self._config_lock:
                self._config_mtime = mtime

    def reload_config_if_changed(self, force: bool = False) -> dict[str, Any]:
        if not CONFIG_FILE.exists():
            return self._get_config_copy()
        try:
            mtime = CONFIG_FILE.stat().st_mtime
        except OSError:
            return self._get_config_copy()

        with self._config_lock:
            if not force and mtime == self._config_mtime:
                return self.config.copy()

        fresh = load_config()
        with self._config_lock:
            old_snapshot = self.config.copy()
            self.config = fresh.copy()
            self._config_mtime = mtime

        if fresh != old_snapshot:
            self.sanitize_logger.set_max_mb(fresh.get("log_max_mb", DEFAULT_LOG_MAX_MB))
            LOG.info(
                "[Daemon] Reloaded config: voice='%s', rate=%+d%%, pitch=%+dHz",
                fresh["voice"],
                fresh["rate"],
                fresh["pitch"],
            )
            self.dashboard.send({"cmd": "config", "config": fresh})
            self.dashboard.send({"cmd": "log_stats", "log_stats": self.sanitize_logger.get_stats()})
        return fresh

    def adjust_speed(self, delta_percent: int) -> int:
        with self._config_lock:
            new_rate = clamp_rate(self.config.get("rate", 0) + int(delta_percent))
            self.config["rate"] = new_rate
            cfg_copy = self.config.copy()
        self._save_current_config()
        self.dashboard.send({"cmd": "config", "config": cfg_copy})
        self.player.update_settings(rate=new_rate, notify=True)
        return new_rate

    def set_speed_spec(self, spec: str) -> int | None:
        with self._config_lock:
            cur_rate = self.config.get("rate", 0)
        new_rate = parse_speed_spec(spec, current_rate=cur_rate)
        if new_rate is None:
            return None
        with self._config_lock:
            self.config["rate"] = new_rate
            cfg_copy = self.config.copy()
        self._save_current_config()
        self.dashboard.send({"cmd": "config", "config": cfg_copy})
        self.player.update_settings(rate=new_rate, notify=True)
        return new_rate

    def _show_hud(self, text: str, state: str, status: dict[str, Any]) -> None:
        if state == TTSPlayer.STATE_SYNTHESIZING:
            hud_state = "synthesizing"
        elif state == TTSPlayer.STATE_PAUSED:
            hud_state = "paused"
        else:
            hud_state = "speaking"
        self.hud.send({
            "cmd": "show",
            "state": hud_state,
            "text": text or "",
            "index": int(status["index"]),
            "total": int(status["total"]),
            "speed": float(status["speed"]),
            "rate": int(status["rate"]),
        })

    def _show_toast(self, message: str, icon: str = "info", duration_ms: int = 2500) -> None:
        self.hud.send({
            "cmd": "toast",
            "text": message or "",
            "icon": icon,
            "duration_ms": int(duration_ms),
        })

    def _on_hud_event(self, msg: dict[str, Any]) -> None:
        ev = msg.get("event")
        if ev == "stop":
            self.player.stop()
        elif ev == "click":
            self.show_window()
        elif ev == "prev":
            self.player.prev_sentence()
        elif ev == "next":
            self.player.next_sentence()
        elif ev == "toggle_pause":
            self.player.toggle_pause()
        elif ev == "speed_delta":
            delta = int(msg.get("delta", 0))
            if delta:
                self.adjust_speed(delta)

    def _on_dashboard_event(self, msg: dict[str, Any]) -> None:
        ev = msg.get("event")
        if ev == "ready":
            cfg = self._get_config_copy()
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
            if self._pending_dashboard_show:
                self._pending_dashboard_show = False
                self.dashboard.send({"cmd": "show"})
        elif ev == "read_clipboard":
            self.read_clipboard()
        elif ev == "speak_text":
            text = (msg.get("text") or "").strip()
            if text:
                self.speak_custom_text(text, source="editor")
            else:
                self._show_toast("Please type or paste some text first.", icon="info")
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
            update_kwargs: dict[str, Any] = {}
            with self._config_lock:
                candidate = self.config.copy()
                if "voice" in msg:
                    candidate["voice"] = normalize_voice(msg["voice"])
                    update_kwargs["voice"] = candidate["voice"]
                if "rate" in msg:
                    candidate["rate"] = clamp_rate(msg["rate"])
                    update_kwargs["rate"] = candidate["rate"]
                if "pitch" in msg:
                    candidate["pitch"] = clamp_pitch(msg["pitch"])
                    update_kwargs["pitch"] = candidate["pitch"]
                if "show_hud" in msg:
                    candidate["show_hud"] = bool(msg["show_hud"])
                if "clean_text" in msg:
                    candidate["clean_text"] = bool(msg["clean_text"])
                self.config = validate_config(candidate)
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

    def on_player_state_change(self, _state: str, extra_info: str = "") -> None:
        def update() -> bool:
            self.tray.refresh()
            status = self.player.get_status()
            cur_state = status["state"]
            sentence = status["text"] or extra_info
            show_hud = self._get_config_copy().get("show_hud", True)

            self.dashboard.send({"cmd": "status", "status": status})
            if cur_state in (TTSPlayer.STATE_PLAYING, TTSPlayer.STATE_SYNTHESIZING, TTSPlayer.STATE_PAUSED):
                if show_hud:
                    self._show_hud(sentence, cur_state, status)
            else:
                self.hud.send({"cmd": "hide"})
            return False

        GLib.idle_add(update)

    def on_tray_click(self) -> None:
        if self.player.is_active():
            LOG.info("[Daemon] Tray click -> stopping playback")
            self.player.stop()
        else:
            LOG.info("[Daemon] Tray click -> reading clipboard")
            self.read_clipboard()

    def speak_custom_text(self, text: str, source: str = "clipboard") -> None:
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
            LOG.info("[Clean] %s | flagged=%d", applied, len(flagged))

        self._last_editor_text = raw_text
        self.dashboard.send({"cmd": "editor_text", "text": raw_text})
        self._add_to_history(spoken_text, limit=int(cfg.get("history_limit", 50)))

        self.player.speak(
            spoken_text,
            voice=normalize_voice(cfg.get("voice")),
            rate_percent=cfg.get("rate", 0),
            pitch_hz=cfg.get("pitch", 0),
        )

    def read_clipboard(self) -> None:
        text = get_clipboard_text()
        if not text:
            LOG.info("[Daemon] Clipboard is empty")
            self._show_toast("Clipboard is empty! Copy text with Ctrl+C first.", icon="warning")
            return
        LOG.info("[Daemon] Reading clipboard (%d chars)", len(text))
        self.speak_custom_text(text, source="clipboard")

    def _add_to_history(self, text: str, limit: int = 50) -> None:
        entry = {"time": time.strftime("%H:%M:%S"), "text": text[:300]}
        self.history.insert(0, entry)
        self.history = self.history[:limit]
        save_history(self.history, limit=limit)
        self.dashboard.send({"cmd": "history", "history": self.history})

    def clear_history(self) -> None:
        self.history = []
        save_history([])
        self.dashboard.send({"cmd": "history", "history": self.history})

    def show_window(self) -> None:
        if not self.dashboard.is_running():
            self._pending_dashboard_show = True
            self.dashboard.ensure_started()
        elif self.dashboard.is_ready():
            self.dashboard.send({"cmd": "show"})
        else:
            self._pending_dashboard_show = True

    def _handle_ipc_command(self, data: str) -> str:
        parts = data.split(" ", 1)
        cmd = parts[0]
        arg = parts[1] if len(parts) > 1 else ""

        if cmd == "PING":
            return "PONG"
        if cmd == "SPEAK":
            _idle(self.read_clipboard)
            return "OK"
        if cmd == "SPEAK_B64" and arg:
            try:
                raw_text = base64.b64decode(arg).decode("utf-8", errors="ignore")
                _idle(self.speak_custom_text, raw_text, "clipboard")
            except (ValueError, UnicodeError) as exc:
                LOG.warning("[IPC] SPEAK_B64 decode error: %s", exc)
                return "ERR invalid base64"
            return "OK"
        if cmd == "SPEAK_TEXT" and arg:
            _idle(self.speak_custom_text, arg, "ipc")
            return "OK"
        if cmd == "STOP":
            _idle(self.player.stop)
            return "OK"
        if cmd == "PAUSE":
            _idle(self.player.toggle_pause)
            return "OK"
        if cmd == "NEXT":
            _idle(self.player.next_sentence)
            return "OK"
        if cmd == "PREV":
            _idle(self.player.prev_sentence)
            return "OK"
        if cmd == "SPEED" and arg:
            _idle(self.set_speed_spec, arg.strip())
            return "OK"
        if cmd == "RELOAD":
            def _do_reload() -> None:
                cfg = self.reload_config_if_changed(force=True)
                self.player.update_settings(
                    voice=cfg.get("voice"),
                    rate=cfg.get("rate"),
                    pitch=cfg.get("pitch"),
                    notify=True,
                )

            _idle(_do_reload)
            return "OK"
        if cmd == "STATUS":
            cfg = self._get_config_copy()
            status = self.player.get_status()
            status["clean_text"] = bool(cfg.get("clean_text", True))
            status["log_stats"] = self.sanitize_logger.get_stats()
            return json.dumps(status)
        if cmd == "LAST_LOG":
            return json.dumps(self.sanitize_logger.get_last() or {}, ensure_ascii=False)
        if cmd == "LOG_STATS":
            return json.dumps(self.sanitize_logger.get_stats())
        if cmd == "CLEAR_LOGS":
            removed = self.sanitize_logger.clear()
            _idle(self.dashboard.send, {"cmd": "log_stats", "log_stats": self.sanitize_logger.get_stats()})
            return json.dumps({"cleared": removed})
        if cmd == "TOGGLE":
            _idle(self.on_tray_click)
            return "OK"
        if cmd == "SHOW":
            _idle(self.show_window)
            return "OK"
        return "ERR unknown command"


def run_daemon(start_minimized: bool = False) -> None:
    logger, log_path = setup_logger("clipboard-tts", str(DIAG_LOG_DIR), DIAG_LOG_NAME)
    install_exception_hooks(logger)
    log_startup(logger, "Clipboard TTS Daemon", log_path=log_path)
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        logger.warning(
            "DISPLAY and WAYLAND_DISPLAY are both unset at daemon startup; "
            "GUI overlays, tray icon, and clipboard reading will be unavailable."
        )

    loop = GLib.MainLoop()
    app = TTSAppDaemon(loop, start_minimized=start_minimized)

    def _shutdown_now(*_args) -> bool:
        app.shutdown()
        if loop.is_running():
            loop.quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _shutdown_now)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _shutdown_now)
    try:
        loop.run()
    finally:
        app.shutdown()
