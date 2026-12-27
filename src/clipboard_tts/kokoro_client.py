"""Timeout-safe client for the persistent Kokoro-82M ONNX worker subprocess."""

import json
import logging
import os
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from clipboard_tts.config import KOKORO_MODEL_DIR, KOKORO_VENV_PYTHON, KOKORO_WORKER_SCRIPT
from clipboard_tts.logging_setup import start_stderr_pump
from clipboard_tts.voices import DEFAULT_VOICE, voice_to_lang

LOG = logging.getLogger("clipboard-tts")


class KokoroClient:
    """Manages a persistent Kokoro-82M ONNX worker with strict IPC timeouts."""

    def __init__(
        self,
        python_bin: Path | str = KOKORO_VENV_PYTHON,
        worker_script: Path | str = KOKORO_WORKER_SCRIPT,
        model_dir: Path | str = KOKORO_MODEL_DIR,
        startup_timeout: float = 30.0,
        synth_timeout: float = 45.0,
    ) -> None:
        self.python_bin = Path(python_bin)
        self.worker_script = Path(worker_script)
        self.model_dir = Path(model_dir)
        self.startup_timeout = startup_timeout
        self.synth_timeout = synth_timeout
        self._proc: subprocess.Popen[str] | None = None
        self._resp_queue: queue.Queue[str | None] = queue.Queue()
        self._lock = threading.Lock()
        self._next_id = 1
        self.available_voices: list[str] = []

    def _is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _drain_stdout(self, proc: subprocess.Popen[str], resp_queue: queue.Queue[str | None]) -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if line:
                    resp_queue.put(line)
        except OSError as exc:
            LOG.warning("[Kokoro] stdout reader stopped: %s", exc)
        finally:
            resp_queue.put(None)

    def _readline_timeout(self, timeout: float) -> str:
        try:
            line = self._resp_queue.get(timeout=timeout)
        except queue.Empty as exc:
            self._terminate_locked()
            raise TimeoutError(f"Kokoro worker timed out after {timeout:.0f}s") from exc
        if line is None:
            self._terminate_locked()
            raise RuntimeError("Kokoro worker closed stdout unexpectedly")
        return line

    def _ensure_started_locked(self) -> None:
        if self._is_running():
            return
        if not self.python_bin.is_file():
            raise FileNotFoundError(f"Kokoro venv Python not found: {self.python_bin}")
        if not self.worker_script.is_file():
            raise FileNotFoundError(f"Kokoro worker script not found: {self.worker_script}")

        env = os.environ.copy()
        env["KOKORO_MODEL_DIR"] = str(self.model_dir)
        env["PYTHONUNBUFFERED"] = "1"

        t0 = time.monotonic()
        resp_queue: queue.Queue[str | None] = queue.Queue()
        proc = subprocess.Popen(
            [str(self.python_bin), str(self.worker_script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self._proc = proc
        self._resp_queue = resp_queue
        start_stderr_pump(LOG, proc, "Kokoro Worker")
        threading.Thread(
            target=self._drain_stdout,
            args=(proc, resp_queue),
            name="kokoro-stdout",
            daemon=True,
        ).start()

        ready_line = self._readline_timeout(self.startup_timeout)
        try:
            msg = json.loads(ready_line)
        except json.JSONDecodeError as exc:
            self._terminate_locked()
            raise RuntimeError(f"Invalid Kokoro startup message: {ready_line[:200]}") from exc
        if msg.get("event") != "ready":
            err = msg.get("error", ready_line)
            self._terminate_locked()
            raise RuntimeError(f"Kokoro worker startup failed: {err}")

        self.available_voices = list(msg.get("voices", []))
        LOG.info(
            "[Kokoro] Ready (%d voices, loaded in %.2fs)",
            len(self.available_voices),
            msg.get("load_s", time.monotonic() - t0),
        )

    def _terminate_locked(self) -> None:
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
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(timeout=1.5)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass

    def warmup(self) -> None:
        with self._lock:
            self._ensure_started_locked()

    def synthesize(
        self,
        text: str,
        output_path: str | Path,
        voice: str = DEFAULT_VOICE,
        speed: float = 1.0,
    ) -> dict[str, Any]:
        lang = voice_to_lang(voice)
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
                "out": str(output_path),
            }
            assert self._proc is not None and self._proc.stdin is not None
            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
            except OSError as exc:
                self._terminate_locked()
                raise RuntimeError(f"Kokoro worker IPC write error: {exc}") from exc

            resp_line = self._readline_timeout(self.synth_timeout)
            try:
                resp = json.loads(resp_line)
            except json.JSONDecodeError as exc:
                self._terminate_locked()
                raise RuntimeError(f"Invalid Kokoro response: {resp_line[:200]}") from exc
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error", "Unknown Kokoro synthesis error"))
            return resp

    def shutdown(self) -> None:
        with self._lock:
            self._terminate_locked()
