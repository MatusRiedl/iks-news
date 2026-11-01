"""Tests for channel_context persistence and formatting."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from market_digest_bot.channel_context import (
    ContextSummary,
    format_context_block,
    load_context,
    save_context,
)

_NOW = datetime.now(timezone.utc)


class TestContextSummaryPersistence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.channel_id = 123456789

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_and_load_roundtrip(self):
        summary = ContextSummary(
            historical_summary="old history",
            daily_summaries={"2026-04-17": "yesterday stuff"},
            weekly_summaries={"2026-03-31": "week stuff"},
            monthly_summaries={"2026-03": "march summary"},
            yearly_summaries={"2025": "2025 recap"},
        )
        save_context(self.data_dir, self.channel_id, summary)
        loaded = load_context(self.data_dir, self.channel_id)
        self.assertEqual(loaded.historical_summary, "old history")
        self.assertEqual(loaded.daily_summaries["2026-04-17"], "yesterday stuff")
        self.assertEqual(loaded.monthly_summaries["2026-03"], "march summary")
        self.assertEqual(loaded.yearly_summaries["2025"], "2025 recap")

    def test_load_missing_file_returns_defaults(self):
        result = load_context(self.data_dir, 999)
        self.assertIsInstance(result, ContextSummary)
        self.assertIsNone(result.historical_summary)
        self.assertEqual(result.daily_summaries, {})
        self.assertEqual(result.monthly_summaries, {})
        self.assertEqual(result.yearly_summaries, {})

    def test_load_corrupt_file_returns_defaults(self):
        path = self.data_dir / "channel_context" / f"{self.channel_id}.json"
        path.parent.mkdir(parents=True)
        path.write_text("not valid json", encoding="utf-8")
        result = load_context(self.data_dir, self.channel_id)
        self.assertIsInstance(result, ContextSummary)
        self.assertEqual(result.daily_summaries, {})

    def test_save_creates_parent_directory(self):
        summary = ContextSummary(daily_summaries={"2026-04-18": "x"})
        save_context(self.data_dir, self.channel_id, summary)
        expected = self.data_dir / "channel_context" / f"{self.channel_id}.json"
        self.assertTrue(expected.exists())

    def test_save_writes_valid_json(self):
        save_context(self.data_dir, self.channel_id, ContextSummary(historical_summary="hi"))
        path = self.data_dir / "channel_context" / f"{self.channel_id}.json"
        raw = json.loads(path.read_text())
        self.assertEqual(raw["historical_summary"], "hi")


class TestMigrationFromLegacyJSON(unittest.TestCase):
    def test_old_json_with_today_and_halfyear_fields_loads_cleanly(self):
        """Existing JSON files with today_* and halfyear_* keys must not cause TypeError."""
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            path = data_dir / "channel_context" / "111.json"
            path.parent.mkdir(parents=True)
            legacy = {
                "historical_summary": "some history",
                "today_summary": "today stuff",
                "today_date": "2025-01-15",
                "today_generated_at": "2025-01-15T10:00:00+00:00",
                "halfyear_summaries": {"2025-H1": "half year"},
                "halfyear_generated_at": "2025-07-01T00:00:00+00:00",
                "daily_summaries": {"2025-01-14": "yesterday"},
                "weekly_summaries": {},
            }
            path.write_text(json.dumps(legacy), encoding="utf-8")
            result = load_context(data_dir, 111)
            self.assertEqual(result.historical_summary, "some history")
            self.assertEqual(result.daily_summaries["2025-01-14"], "yesterday")
            self.assertEqual(result.monthly_summaries, {})
            self.assertEqual(result.yearly_summaries, {})
            self.assertFalse(hasattr(result, "today_summary"))
            self.assertFalse(hasattr(result, "halfyear_summaries"))


class TestPruning(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_daily_summaries_pruned_to_14(self):
        days = {f"2026-04-{i:02d}": f"day {i}" for i in range(1, 20)}  # 19 entries
        summary = ContextSummary(daily_summaries=days)
        save_context(self.data_dir, 1, summary)
        loaded = load_context(self.data_dir, 1)
        self.assertEqual(len(loaded.daily_summaries), 14)
        self.assertIn("2026-04-19", loaded.daily_summaries)
        self.assertNotIn("2026-04-01", loaded.daily_summaries)

    def test_weekly_summaries_pruned_to_12(self):
        mondays = {
            (date(2025, 1, 6) + timedelta(weeks=i)).isoformat(): f"week {i}"
            for i in range(15)
        }
        summary = ContextSummary(weekly_summaries=mondays)
        save_context(self.data_dir, 2, summary)
        loaded = load_context(self.data_dir, 2)
        self.assertEqual(len(loaded.weekly_summaries), 12)

    def test_monthly_summaries_pruned_to_24(self):
        months = {
            f"{2022 + i // 12}-{(i % 12) + 1:02d}": f"month {i}"
            for i in range(27)
        }
        summary = ContextSummary(monthly_summaries=months)
        save_context(self.data_dir, 3, summary)
        loaded = load_context(self.data_dir, 3)
        self.assertEqual(len(loaded.monthly_summaries), 24)

    def test_yearly_summaries_not_pruned(self):
        years = {str(2015 + i): f"year {i}" for i in range(10)}
        summary = ContextSummary(yearly_summaries=years)
        save_context(self.data_dir, 4, summary)
        loaded = load_context(self.data_dir, 4)
        self.assertEqual(len(loaded.yearly_summaries), 10)


class TestFormatContextBlock(unittest.TestCase):
    def test_returns_none_when_all_empty(self):
        self.assertIsNone(format_context_block(ContextSummary()))

    def test_includes_historical_when_present(self):
        s = ContextSummary(historical_summary="long history here")
        block = format_context_block(s)
        self.assertIsNotNone(block)
        self.assertIn("long history here", block)
        self.assertIn("[All-time summary]", block)

    def test_includes_daily_bullets(self):
        s = ContextSummary(daily_summaries={"2026-04-17": "yesterday topic"})
        block = format_context_block(s)
        self.assertIn("[Last 14 days]", block)
        self.assertIn("yesterday topic", block)

    def test_includes_weekly_bullets(self):
        s = ContextSummary(weekly_summaries={"2026-03-31": "week discussion"})
        block = format_context_block(s)
        self.assertIn("[Last 12 weeks]", block)
        self.assertIn("week discussion", block)

    def test_includes_monthly_summaries(self):
        s = ContextSummary(monthly_summaries={"2026-03": "march discussion"})
        block = format_context_block(s)
        self.assertIn("[Last 24 months]", block)
        self.assertIn("march discussion", block)

    def test_includes_yearly_summaries(self):
        s = ContextSummary(yearly_summaries={"2025": "2025 recap"})
        block = format_context_block(s)
        self.assertIn("[Yearly]", block)
        self.assertIn("2025 recap", block)

    def test_daily_newest_first(self):
        s = ContextSummary(daily_summaries={
            "2026-04-17": "older day",
            "2026-04-19": "newer day",
        })
        block = format_context_block(s)
        self.assertLess(block.index("newer day"), block.index("older day"))

    def test_block_has_correct_delimiters(self):
        s = ContextSummary(historical_summary="x")
        block = format_context_block(s)
        self.assertTrue(block.startswith("--- CHANNEL CONTEXT ---"))
        self.assertTrue(block.strip().endswith("--- END CHANNEL CONTEXT ---"))


if __name__ == "__main__":
    unittest.main()
