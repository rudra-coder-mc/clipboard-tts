"""Unit tests for config validation and atomic file persistence."""

import os
import stat
import tempfile
import unittest
from pathlib import Path

from clipboard_tts.config import load_config, save_config, validate_config


class TestConfig(unittest.TestCase):
    def test_validate_config_strips_unknown_and_clamps(self):
        cfg = validate_config({
            "voice": "nonexistent",
            "rate": 999,
            "pitch": -999,
            "log_max_mb": 1,
            "history_limit": 999,
            "evil_key": "ignored",
        })
        self.assertEqual(cfg["voice"], "af_heart")
        self.assertEqual(cfg["rate"], 80)
        self.assertEqual(cfg["pitch"], -40)
        self.assertEqual(cfg["log_max_mb"], 5.0)
        self.assertEqual(cfg["history_limit"], 200)
        self.assertNotIn("evil_key", cfg)

    def test_atomic_save_sets_0600_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            mtime = save_config({"voice": "bf_emma", "rate": 20}, config_file=cfg_path)
            self.assertIsNotNone(mtime)
            mode = stat.S_IMODE(os.stat(cfg_path).st_mode)
            self.assertEqual(mode, 0o600)
            loaded = load_config(config_file=cfg_path)
            self.assertEqual(loaded["voice"], "bf_emma")
            self.assertEqual(loaded["rate"], 20)


if __name__ == "__main__":
    unittest.main()
