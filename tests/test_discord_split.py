from __future__ import annotations

import unittest

from market_digest_bot.helper.discord_text import split_for_discord


class SplitForDiscordTests(unittest.TestCase):
    def test_short_text_is_one_chunk(self):
        self.assertEqual(split_for_discord("hello\nworld"), ["hello\nworld"])

    def test_long_text_splits_at_line_boundaries(self):
        lines = [f"line {i} " + "x" * 50 for i in range(200)]
        chunks = split_for_discord("\n".join(lines))
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 1900)
        self.assertEqual("\n".join(chunks).splitlines(), lines)

    def test_code_block_is_closed_and_reopened(self):
        body = [f"print({i})  # " + "y" * 40 for i in range(150)]
        text = "Run this:\n```python\n" + "\n".join(body) + "\n```\nDone."
        chunks = split_for_discord(text)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 1900)
            fences = [line for line in chunk.splitlines() if line.lstrip().startswith("```")]
            self.assertEqual(len(fences) % 2, 0, chunk[:80])
        self.assertTrue(chunks[1].startswith("```python\n"))
        self.assertTrue(chunks[-1].endswith("Done."))

    def test_overlong_line_is_hard_split(self):
        chunks = split_for_discord("z" * 5000)
        self.assertEqual("".join(chunks), "z" * 5000)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 1900)

    def test_blank_text_gives_no_chunks(self):
        self.assertEqual(split_for_discord("  \n\n "), [])


if __name__ == "__main__":
    unittest.main()
