from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from market_digest_bot.helper.memory import MemoryStore, format_entries, is_capturable


class MemoryStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "helper" / "memory.json"
        self.store = MemoryStore(self.path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_short_chatter_is_not_capturable(self):
        self.assertFalse(is_capturable("thanks!"))
        self.assertFalse(is_capturable("   lol   "))
        self.assertTrue(is_capturable("Run the installer as admin."))

    def test_add_saves_and_reloads(self):
        entry = self.store.add("How do I install?", "Run setup.exe as admin.", source="reply", message_id=11)
        self.assertEqual(entry.id, 1)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["entries"][0]["answer"], "Run setup.exe as admin.")
        reloaded = MemoryStore(self.path)
        self.assertEqual(len(reloaded), 1)
        self.assertEqual(reloaded.recent(1)[0].question, "How do I install?")

    def test_same_message_is_stored_once(self):
        self.assertIsNotNone(self.store.add("q", "first answer text", source="reply", message_id=5))
        self.assertIsNone(self.store.add("q", "first answer text", source="reply", message_id=5))
        self.assertEqual(len(self.store), 1)

    def test_empty_answer_is_skipped(self):
        self.assertIsNone(self.store.add("q", "   ", source="manual"))

    def test_forget(self):
        entry = self.store.add("q", "an answer worth keeping", source="manual")
        self.assertTrue(self.store.forget(entry.id))
        self.assertFalse(self.store.forget(entry.id))
        self.assertEqual(len(MemoryStore(self.path)), 0)

    def test_correction_outranks_the_answer_it_corrects(self):
        self.store.add("Does the updater support NHL 19?", "No, only NHL Legacy.", source="reply")
        self.store.add("Does the updater support NHL 19?", "Yes, NHL 19 support shipped.", source="correction")
        hits = self.store.search("updater NHL 19 support")
        self.assertEqual(hits[0].source, "correction")

    def test_newer_entry_wins_a_tie(self):
        self.store.add("Where is the config file?", "In the app folder.", source="reply")
        newer = self.store.add("Where is the config file?", "In the app folder.", source="reply")
        self.assertEqual(self.store.search("config file")[0].id, newer.id)

    def test_unrelated_query_finds_nothing(self):
        self.store.add("How do I install?", "Run setup.exe as admin.", source="reply")
        self.assertEqual(self.store.search("pricing subscription"), [])

    def test_unreadable_file_starts_empty(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(len(MemoryStore(self.path)), 0)

    def test_format_entries(self):
        entry = self.store.add("", "Use the web app at example.com.", source="manual")
        text = format_entries([entry])
        self.assertIn("#1 (manual,", text)
        self.assertIn("Q: (no question recorded)", text)
        self.assertIn("A: Use the web app at example.com.", text)


if __name__ == "__main__":
    unittest.main()
