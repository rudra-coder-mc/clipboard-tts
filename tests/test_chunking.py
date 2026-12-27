"""Unit tests for sentence-aware text chunking."""

import unittest

from clipboard_tts.chunking import split_text_chunks


class TestChunking(unittest.TestCase):
    def test_empty_and_whitespace(self):
        self.assertEqual(split_text_chunks(""), [])
        self.assertEqual(split_text_chunks("   \n\t  "), [])

    def test_preserves_abbreviations_and_list_markers(self):
        chunks = split_text_chunks("Dr. Smith met Mr. Jones. It was great!")
        self.assertEqual(chunks, ["Dr. Smith met Mr. Jones.", "It was great!"])

        list_chunks = split_text_chunks("1. First item. 2. Second item.")
        self.assertEqual(list_chunks, ["1. First item.", "2. Second item."])

    def test_splits_overly_long_sentence(self):
        long_text = ", ".join(["this is a moderately long clause"] * 20)
        chunks = split_text_chunks(long_text, max_chars=120)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 120)

    def test_handles_paragraphs(self):
        chunks = split_text_chunks("First line\r\n\r\nSecond line.")
        self.assertEqual(chunks, ["First line", "Second line."])


if __name__ == "__main__":
    unittest.main()
