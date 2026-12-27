"""XDG paths, secure permissions, config schema validation, and atomic persistence."""

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from clipboard_tts.sanitizer import DEFAULT_LOG_MAX_MB
from clipboard_tts.voices import DEFAULT_VOICE, clamp_pitch, clamp_rate, normalize_voice

LOG = logging.getLogger("clipboard-tts")

PACKAGE_DIR = Path(__file__).resolve().parent
ICONS_DIR = PACKAGE_DIR / "assets" / "icons"
KOKORO_WORKER_SCRIPT = PACKAGE_DIR / "kokoro_worker.py"

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "clipboard-tts"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "clipboard-tts"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "clipboard-tts"

CONFIG_FILE = CONFIG_DIR / "config.json"
HISTORY_FILE = CONFIG_DIR / "history.json"
DIAG_LOG_DIR = DATA_DIR / "logs"
DIAG_LOG_NAME = "tts.log"
KOKORO_VENV_PYTHON = DATA_DIR / "kokoro-venv" / "bin" / "python"
KOKORO_MODEL_DIR = DATA_DIR / "kokoro"

ALLOWED_CONFIG_KEYS = {
    "voice",
    "rate",
    "pitch",
    "show_hud",
    "clean_text",
    "enable_debug_log",
    "log_max_mb",
    "shortcut",
    "history_limit",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "voice": DEFAULT_VOICE,
    "rate": 0,
    "pitch": 0,
    "show_hud": True,
    "clean_text": True,
    "enable_debug_log": True,
    "log_max_mb": DEFAULT_LOG_MAX_MB,
    "shortcut": "Super+S",
    "history_limit": 50,
}


def get_runtime_dir() -> Path:
    """Return a private (0o700) per-user runtime directory for sockets and temp files."""
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime:
        base = Path(xdg_runtime) / "clipboard-tts"
    else:
        base = Path(tempfile.gettempdir()) / f"clipboard-tts-{os.getuid()}"
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError as exc:
        LOG.warning("Could not enforce 0700 on runtime dir %s: %s", base, exc)
    return base


def get_socket_path() -> Path:
    return get_runtime_dir() / "daemon.sock"


def ensure_dirs() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    DIAG_LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except OSError:
        pass


def validate_config(raw: dict[str, Any]) -> dict[str, Any]:
    """Merge untrusted config dict over defaults and coerce/clamp known fields."""
    merged = DEFAULT_CONFIG.copy()
    for key in ALLOWED_CONFIG_KEYS:
        if key in raw:
            merged[key] = raw[key]

    merged["voice"] = normalize_voice(merged.get("voice"))
    try:
        merged["rate"] = clamp_rate(merged.get("rate", 0))
    except (TypeError, ValueError):
        merged["rate"] = 0
    try:
        merged["pitch"] = clamp_pitch(merged.get("pitch", 0))
    except (TypeError, ValueError):
        merged["pitch"] = 0
    merged["show_hud"] = bool(merged.get("show_hud", True))
    merged["clean_text"] = bool(merged.get("clean_text", True))
    merged["enable_debug_log"] = bool(merged.get("enable_debug_log", True))
    try:
        merged["log_max_mb"] = max(5.0, min(500.0, float(merged.get("log_max_mb", DEFAULT_LOG_MAX_MB))))
    except (TypeError, ValueError):
        merged["log_max_mb"] = float(DEFAULT_LOG_MAX_MB)
    try:
        merged["history_limit"] = max(5, min(200, int(merged.get("history_limit", 50))))
    except (TypeError, ValueError):
        merged["history_limit"] = 50
    merged["shortcut"] = str(merged.get("shortcut") or "Super+S")
    return merged


def atomic_write_json(path: Path, data: Any, mode: int = 0o600) -> float | None:
    """Atomically write JSON with restrictive permissions; return mtime or None on failure."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return os.path.getmtime(path)
    except OSError as exc:
        LOG.error("Error saving JSON file %s: %s", path, exc)
        return None


def load_config(config_file: Path = CONFIG_FILE) -> dict[str, Any]:
    if config_file.exists():
        try:
            with open(config_file, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                return validate_config(raw)
        except (OSError, json.JSONDecodeError) as exc:
            LOG.warning("Failed to load config %s; using defaults: %s", config_file, exc)
    return DEFAULT_CONFIG.copy()


def save_config(cfg: dict[str, Any], config_file: Path = CONFIG_FILE) -> float | None:
    return atomic_write_json(config_file, validate_config(cfg), mode=0o600)


def load_history(history_file: Path = HISTORY_FILE) -> list[dict[str, str]]:
    if history_file.exists():
        try:
            with open(history_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                return data
        except (OSError, json.JSONDecodeError) as exc:
            LOG.warning("Failed to load history %s: %s", history_file, exc)
    return []


def save_history(history: list[dict[str, str]], limit: int = 50, history_file: Path = HISTORY_FILE) -> None:
    atomic_write_json(history_file, history[:limit], mode=0o600)
