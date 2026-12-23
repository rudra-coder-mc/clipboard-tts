#!/usr/bin/env python3
"""
Persistent Kokoro-82M ONNX synthesis worker.

Runs inside the isolated Python 3.12 virtualenv (~/.local/share/clipboard-tts/kokoro-venv)
so system Python upgrades never break TTS synthesis. Communicates with tts_app.py
using line-delimited JSON on stdin/stdout.
"""

import json
import os
import sys
import time
import wave
import numpy as np

MODEL_DIR = os.environ.get(
    "KOKORO_MODEL_DIR",
    os.path.expanduser("~/.local/share/clipboard-tts/kokoro"),
)
MODEL_PATH = os.path.join(MODEL_DIR, "kokoro-v1.0.onnx")
VOICES_PATH = os.path.join(MODEL_DIR, "voices-v1.0.bin")


def emit(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def write_wav_pcm16(path, samples, sample_rate):
    arr = np.asarray(samples, dtype=np.float32)
    arr = np.clip(arr, -1.0, 1.0)
    pcm16 = (arr * 32767.0).astype(np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm16.tobytes())


def voice_to_lang(voice):
    if voice.startswith(("bf_", "bm_")):
        return "en-gb"
    return "en-us"


def main():
    if not os.path.isfile(MODEL_PATH):
        emit({"event": "error", "error": f"Missing model file: {MODEL_PATH}"})
        sys.exit(1)
    if not os.path.isfile(VOICES_PATH):
        emit({"event": "error", "error": f"Missing voices file: {VOICES_PATH}"})
        sys.exit(1)

    # Redirect any stray prints from libraries to stderr so stdout stays pure JSON
    import builtins
    real_stdout = sys.stdout
    sys.stdout = sys.stderr

    try:
        from kokoro_onnx import Kokoro

        t0 = time.time()
        kokoro = Kokoro(MODEL_PATH, VOICES_PATH)
        load_s = time.time() - t0
        voices = sorted(kokoro.get_voices())
    except Exception as exc:
        sys.stdout = real_stdout
        emit({"event": "error", "error": f"Failed to load Kokoro: {exc}"})
        sys.exit(1)

    sys.stdout = real_stdout
    emit({"event": "ready", "voices": voices, "load_s": round(load_s, 3)})

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue

        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            cmd = req.get("cmd", "synth")

            if cmd == "quit":
                emit({"id": req_id, "ok": True})
                break

            if cmd == "ping":
                emit({"id": req_id, "ok": True, "voices": len(voices)})
                continue

            text = (req.get("text") or "").strip()
            voice = req.get("voice") or "af_heart"
            if voice not in voices:
                voice = "af_heart" if "af_heart" in voices else voices[0]
            speed = float(req.get("speed", 1.0))
            speed = max(0.5, min(2.0, speed))
            lang = req.get("lang") or voice_to_lang(voice)
            out_path = req["out"]

            if not text:
                raise ValueError("Empty text")

            t1 = time.time()
            sys.stdout = sys.stderr
            try:
                samples, sample_rate = kokoro.create(
                    text, voice=voice, speed=speed, lang=lang
                )
            finally:
                sys.stdout = real_stdout

            write_wav_pcm16(out_path, samples, sample_rate)
            synth_s = time.time() - t1
            duration_s = float(len(samples)) / float(sample_rate) if sample_rate else 0.0

            emit({
                "id": req_id,
                "ok": True,
                "voice": voice,
                "lang": lang,
                "sample_rate": int(sample_rate),
                "duration_s": round(duration_s, 3),
                "synth_s": round(synth_s, 3),
            })
        except Exception as exc:
            sys.stdout = real_stdout
            emit({"id": req_id, "ok": False, "error": str(exc)})


if __name__ == "__main__":
    main()
