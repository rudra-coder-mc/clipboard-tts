"""Unit tests for Kokoro voice helpers and speed spec parsing."""

import unittest

from clipboard_tts.voices import (
    DEFAULT_VOICE,
    clamp_pitch,
    clamp_rate,
    normalize_voice,
    parse_speed_spec,
    rate_to_speed,
    voice_to_edge_voice,
    voice_to_lang,
)


class TestVoices(unittest.TestCase):
    def test_normalize_voice(self):
        self.assertEqual(normalize_voice("bf_emma"), "bf_emma")
        self.assertEqual(normalize_voice("unknown_voice"), DEFAULT_VOICE)
        self.assertEqual(normalize_voice(None), DEFAULT_VOICE)

    def test_voice_to_lang(self):
        self.assertEqual(voice_to_lang("bf_emma"), "en-gb")
        self.assertEqual(voice_to_lang("bm_george"), "en-gb")
        self.assertEqual(voice_to_lang("af_heart"), "en-us")
        self.assertEqual(voice_to_lang("am_michael"), "en-us")

    def test_voice_to_edge_voice(self):
        self.assertEqual(voice_to_edge_voice("bf_emma"), "en-GB-SoniaNeural")
        self.assertEqual(voice_to_edge_voice("bm_george"), "en-GB-RyanNeural")
        self.assertEqual(voice_to_edge_voice("am_michael"), "en-US-AndrewNeural")
        self.assertEqual(voice_to_edge_voice("af_heart"), "en-US-JennyNeural")
        self.assertEqual(voice_to_edge_voice("en-AU-NatashaNeural"), "en-AU-NatashaNeural")

    def test_clamp_and_rate_to_speed(self):
        self.assertEqual(clamp_rate(-100), -40)
        self.assertEqual(clamp_rate(150), 80)
        self.assertEqual(clamp_pitch(-99), -40)
        self.assertEqual(clamp_pitch(99), 40)
        self.assertAlmostEqual(rate_to_speed(0), 1.0)
        self.assertAlmostEqual(rate_to_speed(50), 1.5)
        self.assertAlmostEqual(rate_to_speed(-40), 0.6)

    def test_parse_speed_spec(self):
        self.assertEqual(parse_speed_spec("+10", 0), 10)
        self.assertEqual(parse_speed_spec("-15", 5), -10)
        self.assertEqual(parse_speed_spec("1.5x", 0), 50)
        self.assertEqual(parse_speed_spec("+0.2x", 10), 30)
        self.assertEqual(parse_speed_spec("25", 0), 25)
        self.assertEqual(parse_speed_spec("3.0x", 0), 80)
        self.assertIsNone(parse_speed_spec("", 0))
        self.assertIsNone(parse_speed_spec("fast", 0))


if __name__ == "__main__":
    unittest.main()
