from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from market_digest_bot.bot import _digest_post_block_reason, _find_due_post_times, _parse_post_times
from market_digest_bot.config import FIXED_NEWS_TIMEZONE
from market_digest_bot.storage import SettingsStore


class SchedulingTests(unittest.TestCase):
    def test_parse_post_times_sorts_two_slots(self) -> None:
        self.assertEqual(_parse_post_times("21:55", "15:35"), ["15:35", "21:55"])

    def test_parse_post_times_rejects_duplicates(self) -> None:
        with self.assertRaises(ValueError):
            _parse_post_times("15:35", "15:35")

    def test_find_due_post_times_handles_two_daily_slots(self) -> None:
        local_now = datetime(2026, 3, 31, 21, 56, tzinfo=ZoneInfo(FIXED_NEWS_TIMEZONE))
        due_times = _find_due_post_times(
            local_now=local_now,
            scheduled_times=["15:35", "21:55"],
            last_posted_slots={"15:35": "2026-03-31"},
        )

        self.assertEqual(due_times, ["21:55"])

    def test_find_due_post_times_does_not_backfill_old_slots_for_hours(self) -> None:
        local_now = datetime(2026, 3, 31, 21, 56, tzinfo=ZoneInfo(FIXED_NEWS_TIMEZONE))
        due_times = _find_due_post_times(
            local_now=local_now,
            scheduled_times=["15:35", "21:55"],
            last_posted_slots={},
        )

        self.assertEqual(due_times, ["21:55"])

    def test_digest_post_block_reason_rejects_inflight_run(self) -> None:
        reason = _digest_post_block_reason(
            guild_id=123,
            active_posts={123},
            recent_posts={},
            now=datetime(2026, 3, 31, 12, 0, tzinfo=UTC),
        )

        self.assertEqual(reason, "A news digest is already being generated for this server.")

    def test_digest_post_block_reason_rejects_recent_duplicate(self) -> None:
        reason = _digest_post_block_reason(
            guild_id=123,
            active_posts=set(),
            recent_posts={123: datetime(2026, 3, 31, 12, 0, tzinfo=UTC)},
            now=datetime(2026, 3, 31, 12, 1, tzinfo=UTC),
            recent_window=timedelta(seconds=90),
        )

        self.assertEqual(
            reason,
            "A news digest was just posted here. Wait a moment, then try `/news_now` again if you want a refresh.",
        )

    def test_settings_store_migrates_legacy_single_time_schema(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "guild_settings.json"
            path.write_text(
                json.dumps(
                    [
                        {
                            "guild_id": 123,
                            "channel_id": 456,
                            "timezone": "America/New_York",
                            "post_time": "08:30",
                            "last_posted_on": "2026-03-31",
                            "language": "en",
                        }
                    ]
                ),
                encoding="utf-8",
            )

            store = SettingsStore(
                path=path,
                default_timezone=FIXED_NEWS_TIMEZONE,
                default_post_time="08:30",
                default_language="en",
            )
            asyncio.run(store.load())
            setting = asyncio.run(store.get(123))

            self.assertEqual(setting.timezone, FIXED_NEWS_TIMEZONE)
            self.assertEqual(setting.post_times, ["08:30"])
            self.assertEqual(setting.last_posted_slots, {"08:30": "2026-03-31"})


if __name__ == "__main__":
    unittest.main()
