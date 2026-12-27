"""Single source of truth for Kokoro-82M voices and playback rate helpers."""

DEFAULT_VOICE = "af_heart"

VOICES: dict[str, str] = {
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

# Edge TTS fallback voice mapping when Kokoro worker is unavailable.
EDGE_FALLBACK_VOICES: dict[str, str] = {
    "bf_": "en-GB-SoniaNeural",
    "bm_": "en-GB-RyanNeural",
    "am_": "en-US-AndrewNeural",
    "af_": "en-US-JennyNeural",
}


def normalize_voice(voice: str | None) -> str:
    """Return a valid Kokoro voice ID, falling back to DEFAULT_VOICE."""
    if voice and voice in VOICES:
        return voice
    return DEFAULT_VOICE


def voice_to_lang(voice: str | None) -> str:
    """Map a Kokoro voice prefix to its phonemizer language code."""
    if voice and voice.startswith(("bf_", "bm_")):
        return "en-gb"
    return "en-us"


def voice_to_edge_voice(voice: str | None) -> str:
    """Pick a reasonable Edge TTS voice matching the selected Kokoro gender/accent."""
    if not voice:
        return "en-US-JennyNeural"
    if voice.startswith("en-"):
        return voice
    return EDGE_FALLBACK_VOICES.get(voice[:3], "en-US-JennyNeural")


def clamp_rate(rate_percent: float | int) -> int:
    """Clamp speech rate adjustment percentage to [-40, +80]."""
    return max(-40, min(80, int(round(float(rate_percent)))))


def clamp_pitch(pitch_hz: float | int) -> int:
    """Clamp pitch adjustment in Hz to [-40, +40]."""
    return max(-40, min(40, int(round(float(pitch_hz)))))


def rate_to_speed(rate_percent: float | int) -> float:
    """Convert percentage rate offset (-40..+80) to Kokoro/mpv speed multiplier."""
    return max(0.5, min(2.0, 1.0 + (float(rate_percent) / 100.0)))


def parse_speed_spec(spec: str, current_rate: int = 0) -> int | None:
    """Parse specs like '+10', '-10', '+0.1x', '1.5x', or '25' into a clamped rate %."""
    s = (spec or "").strip().lower()
    if not s:
        return None
    try:
        if s.endswith("x"):
            val = float(s[:-1])
            if s.startswith(("+", "-")):
                return clamp_rate(current_rate + val * 100.0)
            return clamp_rate((val - 1.0) * 100.0)
        if s.startswith(("+", "-")):
            return clamp_rate(current_rate + float(s))
        return clamp_rate(float(s))
    except ValueError:
        return None
