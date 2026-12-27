"""Unit tests for speech text sanitizer and bounded audit logger."""

import tempfile
import unittest

from clipboard_tts.sanitizer import SanitizeLogger, clean_for_speech


class TestSanitizer(unittest.TestCase):
    def test_strips_code_blocks_and_keeps_plain_text_blocks(self):
        raw = "Intro.\n```python\ndef f():\n    return 1\n```\n```text\nRead this aloud.\n```\n"
        clean, rules, _flagged = clean_for_speech(raw)
        self.assertIn("Code block skipped.", clean)
        self.assertIn("Read this aloud.", clean)
        self.assertNotIn("def f", clean)
        self.assertEqual(rules["code_blocks_skipped"], 1)
        self.assertEqual(rules["text_blocks_kept"], 1)

    def test_simplifies_urls_paths_and_markdown(self):
        raw = "See [**docs**](https://example.com/a/b/c) and `/home/user/proj/app.py:42`."
        clean, rules, _flagged = clean_for_speech(raw)
        self.assertIn("docs", clean)
        self.assertNotIn("https://", clean)
        self.assertIn("app.py", clean)
        self.assertNotIn("/home/user/", clean)
        self.assertGreaterEqual(rules["links_simplified"], 1)

    def test_logger_record_stats_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            logger = SanitizeLogger(log_dir=tmp, max_mb=5)
            logger.record("raw **bold**", "raw bold", {"markdown_stripped": 1}, [], source="test", sentences_count=1)
            last = logger.get_last()
            self.assertIsNotNone(last)
            self.assertEqual(last["clean_text"], "raw bold")
            stats = logger.get_stats()
            self.assertEqual(stats["file_count"], 1)
            self.assertGreater(stats["total_bytes"], 0)
            self.assertGreaterEqual(logger.clear(), 1)
            self.assertIsNone(logger.get_last())


if __name__ == "__main__":
    unittest.main()
