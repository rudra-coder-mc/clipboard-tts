"""Sentence-by-sentence TTS playback engine with lookahead cache and live mpv IPC."""

import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import threading
import time
from typing import Any, Callable

from clipboard_tts.chunking import split_text_chunks
from clipboard_tts.config import CACHE_DIR, get_runtime_dir
from clipboard_tts.kokoro_client import KokoroClient
from clipboard_tts.voices import (
    DEFAULT_VOICE,
    clamp_pitch,
    clamp_rate,
    normalize_voice,
    rate_to_speed,
    voice_to_edge_voice,
)

LOG = logging.getLogger("clipboard-tts")


def _send_mpv_command(ipc_path: str | None, command_list: list[Any], timeout: float = 0.35) -> bool:
    """Send a JSON IPC command to a running mpv instance."""
    if not ipc_path or not os.path.exists(ipc_path):
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(ipc_path)
            sock.sendall((json.dumps({"command": command_list}) + "\n").encode("utf-8"))
        return True
    except OSError:
        return False


class TTSPlayer:
    """Coordinates Kokoro synthesis, lookahead caching, skipping, and mpv playback."""

    STATE_IDLE = "IDLE"
    STATE_SYNTHESIZING = "SYNTHESIZING"
    STATE_PLAYING = "PLAYING"
    STATE_PAUSED = "PAUSED"
    CACHE_BEHIND = 3
    CACHE_AHEAD = 2

    def __init__(
        self,
        on_state_change: Callable[[str, str], None] | None = None,
        config_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.state = self.STATE_IDLE
        self.on_state_change = on_state_change
        self.config_provider = config_provider
        self.current_process: subprocess.Popen[str] | None = None
        self.current_text = ""
        self.lock = threading.Lock()
        self._cond = threading.Condition(self.lock)
        self._cancel_event = threading.Event()
        self._skip_event = threading.Event()
        self._run_id = 0
        self._chunks: list[str] = []
        self._current_index = 0
        self._audio_cache: dict[int, dict[str, Any]] = {}
        self._playing_path: str | None = None
        self._active_mpv_ipc: str | None = None
        self._active_synth_speed = 1.0
        self._sigstopped = False
        self._settings: dict[str, Any] = {
            "voice": DEFAULT_VOICE,
            "rate": 0,
            "pitch": 0,
        }
        self._settings_version = 0
        self.kokoro = KokoroClient()

    def warmup(self) -> None:
        """Preload Kokoro model in background so the first shortcut press is fast."""

        def _warm() -> None:
            try:
                self.kokoro.warmup()
            except Exception as exc:
                LOG.warning("[TTS] Kokoro warmup error: %s", exc)

        threading.Thread(target=_warm, name="kokoro-warmup", daemon=True).start()

    def shutdown(self) -> None:
        self.stop()
        self.kokoro.shutdown()

    def get_status(self) -> dict[str, Any]:
        with self.lock:
            total = len(self._chunks)
            idx = self._current_index
            current_sentence = self._chunks[idx] if 0 <= idx < total else self.current_text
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

    def set_state(self, new_state: str, extra_info: str = "") -> None:
        with self.lock:
            self.state = new_state
        if self.on_state_change:
            self.on_state_change(new_state, extra_info)

    def _emit_state(self) -> None:
        with self.lock:
            state = self.state
            idx = self._current_index
            text = self._chunks[idx] if 0 <= idx < len(self._chunks) else self.current_text
        if self.on_state_change:
            self.on_state_change(state, text)

    def is_active(self) -> bool:
        with self.lock:
            return self.state in (self.STATE_SYNTHESIZING, self.STATE_PLAYING, self.STATE_PAUSED)

    def _apply_settings_locked(
        self,
        voice: str | None = None,
        rate: int | None = None,
        pitch: int | None = None,
    ) -> tuple[bool, bool, list[str], str | None, float | None]:
        new_voice = normalize_voice(voice) if voice is not None else self._settings["voice"]
        new_rate = clamp_rate(rate) if rate is not None else self._settings["rate"]
        new_pitch = clamp_pitch(pitch) if pitch is not None else self._settings["pitch"]

        voice_changed = new_voice != self._settings["voice"]
        rate_changed = new_rate != self._settings["rate"]
        pitch_changed = new_pitch != self._settings["pitch"]
        changed = voice_changed or rate_changed or pitch_changed

        paths_to_remove: list[str] = []
        ipc_path: str | None = None
        ratio: float | None = None

        if changed:
            self._settings = {"voice": new_voice, "rate": new_rate, "pitch": new_pitch}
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

    def update_settings(
        self,
        voice: str | None = None,
        rate: int | None = None,
        pitch: int | None = None,
        notify: bool = True,
    ) -> bool:
        with self.lock:
            changed, _rate_changed, stale_paths, ipc_path, ratio = self._apply_settings_locked(
                voice=voice, rate=rate, pitch=pitch
            )
            active = self.state in (self.STATE_SYNTHESIZING, self.STATE_PLAYING, self.STATE_PAUSED)
            new_settings = self._settings.copy()

        for path in stale_paths:
            self._safe_remove(path)

        if ipc_path and ratio is not None:
            _send_mpv_command(ipc_path, ["set_property", "speed", round(ratio, 4)])

        if changed:
            LOG.info(
                "[TTS] Settings updated: voice='%s', rate=%+d%% (%.2fx), pitch=%+dHz",
                new_settings["voice"],
                new_settings["rate"],
                rate_to_speed(new_settings["rate"]),
                new_settings["pitch"],
            )
            if notify and active:
                self._emit_state()
        return changed

    def _refresh_settings_from_provider(self, notify: bool = False) -> None:
        if not self.config_provider:
            return
        try:
            cfg = self.config_provider()
        except Exception as exc:
            LOG.warning("[TTS] Config reload error: %s", exc)
            return
        if cfg:
            self.update_settings(
                voice=cfg.get("voice"),
                rate=cfg.get("rate"),
                pitch=cfg.get("pitch"),
                notify=notify,
            )

    def _terminate_proc(
        self,
        proc: subprocess.Popen[str] | None,
        ipc_path: str | None = None,
        was_sigstopped: bool = False,
    ) -> None:
        if not proc:
            return
        try:
            if was_sigstopped:
                os.kill(proc.pid, signal.SIGCONT)
            elif ipc_path:
                _send_mpv_command(ipc_path, ["quit"], timeout=0.15)
            proc.terminate()
            proc.wait(timeout=0.4)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass

    def _prune_cache_locked(self, cur_idx: int, version: int) -> list[str]:
        stale: list[str] = []
        for k in list(self._audio_cache):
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

    def stop(self) -> None:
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
        for path in stale_paths:
            self._safe_remove(path)
        LOG.info("[TTS] Playback stopped.")
        self.set_state(self.STATE_IDLE)

    def _jump_to_offset(self, delta: int) -> bool:
        with self.lock:
            if not self._chunks or self.state not in (
                self.STATE_SYNTHESIZING,
                self.STATE_PLAYING,
                self.STATE_PAUSED,
            ):
                return False
            total = len(self._chunks)
            if delta < 0:
                target = max(0, self._current_index + delta)
                should_stop = False
            else:
                target = self._current_index + delta
                should_stop = target >= total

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

        LOG.info("[TTS] Skipping to sentence %d/%d: %s", target + 1, total, target_text[:60])
        self._terminate_proc(proc, ipc_path=ipc_path, was_sigstopped=sigstopped)
        if self.on_state_change:
            self.on_state_change(self.state, target_text)
        return True

    def next_sentence(self) -> bool:
        return self._jump_to_offset(1)

    def prev_sentence(self) -> bool:
        return self._jump_to_offset(-1)

    def toggle_pause(self) -> None:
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
                except OSError as exc:
                    LOG.warning("[TTS] Pause error: %s", exc)
                    return
            with self.lock:
                if self.current_process is proc:
                    self.state = self.STATE_PAUSED
                    self._sigstopped = used_sigstop
                    LOG.info("[TTS] Playback paused.")
        else:
            resumed = False
            if not sigstopped and ipc_path:
                resumed = _send_mpv_command(ipc_path, ["set_property", "pause", False])
            if not resumed:
                try:
                    os.kill(proc.pid, signal.SIGCONT)
                except OSError as exc:
                    LOG.warning("[TTS] Resume error: %s", exc)
                    return
            with self.lock:
                if self.current_process is proc:
                    self.state = self.STATE_PLAYING
                    self._sigstopped = False
                    LOG.info("[TTS] Playback resumed.")

        self._emit_state()

    @staticmethod
    def _safe_remove(path: str | None) -> None:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def _play_file(
        self,
        audio_path: str,
        synth_speed: float,
        cancel_event: threading.Event,
        skip_event: threading.Event,
        run_id: int,
    ) -> bool:
        if cancel_event.is_set() or skip_event.is_set():
            return False

        ipc_path = str(get_runtime_dir() / f"mpv_{os.getpid()}_{run_id}_{int(time.monotonic() * 1000) % 1000000}.sock")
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
                LOG.warning(
                    "[TTS] mpv exited abnormally (rc=%s): %s",
                    proc.returncode,
                    (stderr_out or "").strip() or "no stderr",
                )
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

    def _fallback_synthesize(self, text: str, voice: str, rate_percent: int, pitch_hz: int) -> str | None:
        """Fallback to edge-tts (if installed) and finally espeak-ng."""
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        out_file = str(CACHE_DIR / f"speech_fb_{int(time.time() * 1000)}.mp3")
        rate_str = f"{rate_percent:+d}%"
        pitch_str = f"{pitch_hz:+d}Hz"
        edge_voice = voice_to_edge_voice(voice)

        try:
            import edge_tts

            async def _synth() -> None:
                comm = edge_tts.Communicate(text, edge_voice, rate=rate_str, pitch=pitch_str)
                await comm.save(out_file)

            asyncio.run(_synth())
            if os.path.exists(out_file) and os.path.getsize(out_file) > 100:
                LOG.info("[TTS] Fallback Edge TTS complete (%s, %.1f KB)", edge_voice, os.path.getsize(out_file) / 1024)
                return out_file
        except Exception as exc:
            LOG.warning("[TTS] Edge neural fallback unavailable: %s", exc)
            self._safe_remove(out_file)

        LOG.info("[TTS] Falling back to offline engine (espeak-ng)")
        wav_file = str(CACHE_DIR / f"speech_espeak_{int(time.time() * 1000)}.wav")
        espeak_wpm = max(80, min(400, int(round(175 * rate_to_speed(rate_percent)))))
        espeak_pitch = max(0, min(99, 50 + pitch_hz))
        try:
            subprocess.run(
                ["espeak-ng", "-s", str(espeak_wpm), "-p", str(espeak_pitch), "-w", wav_file, text],
                timeout=15,
                check=True,
            )
            if os.path.exists(wav_file) and os.path.getsize(wav_file) > 100:
                return wav_file
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.error("[TTS] espeak-ng fallback failed: %s", exc)
            self._safe_remove(wav_file)
        return None

    def speak(
        self,
        text: str,
        voice: str = DEFAULT_VOICE,
        rate_percent: int = 0,
        pitch_hz: int = 0,
    ) -> None:
        text = text.strip()
        if not text:
            return

        if self.config_provider:
            try:
                fresh = self.config_provider()
                if fresh:
                    voice = fresh.get("voice", voice)
                    rate_percent = fresh.get("rate", rate_percent)
                    pitch_hz = fresh.get("pitch", pitch_hz)
            except Exception as exc:
                LOG.warning("[TTS] Config reload error before speak: %s", exc)

        voice = normalize_voice(voice)
        rate_percent = clamp_rate(rate_percent)
        pitch_hz = clamp_pitch(pitch_hz)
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
            self._settings = {"voice": voice, "rate": rate_percent, "pitch": pitch_hz}
            self._settings_version += 1

        def worker() -> None:
            words_count = len(text.split())
            stamp = int(time.time() * 1000)
            failed_indices: dict[int, int] = {}
            LOG.info(
                "[TTS] Synthesizing %d words (%d sentence(s)) with Kokoro '%s' (%.2fx)",
                words_count,
                len(chunks),
                voice,
                rate_to_speed(rate_percent),
            )
            self.set_state(self.STATE_SYNTHESIZING, chunks[0])

            def prefetcher() -> None:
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
                            do_synth = False
                        else:
                            do_synth = True

                    for path in stale_paths:
                        self._safe_remove(path)

                    if not do_synth or target_idx is None:
                        continue

                    synth_voice = settings["voice"]
                    synth_rate = settings["rate"]
                    synth_pitch = settings["pitch"]
                    synth_speed = rate_to_speed(synth_rate)
                    CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    out_file = str(CACHE_DIR / f"kokoro_{stamp}_{target_idx}_{version}.wav")
                    try:
                        info = self.kokoro.synthesize(
                            chunks[target_idx], out_file, voice=synth_voice, speed=synth_speed
                        )
                        if not os.path.exists(out_file) or os.path.getsize(out_file) <= 100:
                            raise RuntimeError("Empty audio output")
                        LOG.info(
                            "[TTS] Kokoro sentence %d/%d ready in %.2fs (%.2fs audio, %.1f KB, %.2fx)",
                            target_idx + 1,
                            len(chunks),
                            info["synth_s"],
                            info["duration_s"],
                            os.path.getsize(out_file) / 1024,
                            synth_speed,
                        )
                        keep = False
                        old_path = None
                        with self.lock:
                            if (
                                self._run_id == run_id
                                and not cancel_event.is_set()
                                and self._settings_version == version
                                and (self._current_index - self.CACHE_BEHIND)
                                <= target_idx
                                <= (self._current_index + self.CACHE_AHEAD)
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
                        if old_path:
                            self._safe_remove(old_path)
                        if not keep:
                            self._safe_remove(out_file)
                    except Exception as exc:
                        self._safe_remove(out_file)
                        LOG.warning("[TTS] Kokoro error on sentence %d: %s", target_idx + 1, exc)
                        with self.lock:
                            failed_indices[target_idx] = version
                            self._cond.notify_all()

            threading.Thread(target=prefetcher, name=f"tts-prefetch-{run_id}", daemon=True).start()

            played_any = False
            try:
                while not cancel_event.is_set():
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
                        assert entry is not None
                        audio_path = entry["path"]
                        synth_speed = entry["speed"]

                    self.set_state(self.STATE_PLAYING, chunks[cur_idx])
                    if not played_any:
                        LOG.info("[TTS] Starting audio playback.")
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
                    LOG.info("[TTS] Playback finished.")
            except Exception as exc:
                LOG.exception("[TTS] Playback error: %s", exc)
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
                for path in cleanup_paths:
                    self._safe_remove(path)
                if is_current:
                    self.set_state(self.STATE_IDLE)

        threading.Thread(target=worker, name=f"tts-worker-{run_id}", daemon=True).start()
