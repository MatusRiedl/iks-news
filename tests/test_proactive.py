"""Tests for the proactive AI chat scheduling logic."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from market_digest_bot import bot
from market_digest_bot.bot import _in_proactive_blackout, _schedule_next_proactive, _skip_reply_emoji
from market_digest_bot.models import GuildSettings
from market_digest_bot.proactive_log import append, count_since, load_recent
from market_digest_bot.storage import SettingsStore

TZ = ZoneInfo("Europe/Budapest")


class TestBlackout(unittest.TestCase):
    def _check(self, hour: int, expected: bool) -> None:
        now = datetime(2026, 4, 14, hour, 30, tzinfo=TZ)
        self.assertIs(_in_proactive_blackout(now), expected)

    def test_midnight(self) -> None: self._check(0, True)
    def test_3am(self) -> None: self._check(3, True)
    def test_6am(self) -> None: self._check(6, True)
    def test_7am(self) -> None: self._check(7, False)
    def test_noon(self) -> None: self._check(12, False)
    def test_11pm(self) -> None: self._check(23, False)


class TestScheduleNextProactive(unittest.TestCase):
    def test_weekday_interval_in_range(self) -> None:
        now = datetime(2026, 4, 14, 10, 0, tzinfo=TZ)  # Tuesday 10:00
        for _ in range(50):
            result = _schedule_next_proactive(now, is_weekend=False)
            delta = result - now
            self.assertGreaterEqual(delta, timedelta(minutes=bot.PROACTIVE_WEEKDAY_MIN_MINUTES))
            self.assertLessEqual(delta, timedelta(minutes=bot.PROACTIVE_WEEKDAY_MAX_MINUTES))

    def test_weekend_interval_in_range(self) -> None:
        now = datetime(2026, 4, 12, 10, 0, tzinfo=TZ)  # Saturday 10:00
        for _ in range(50):
            result = _schedule_next_proactive(now, is_weekend=True)
            delta = result - now
            self.assertGreaterEqual(delta, timedelta(minutes=bot.PROACTIVE_WEEKEND_MIN_MINUTES))
            self.assertLessEqual(delta, timedelta(minutes=bot.PROACTIVE_WEEKEND_MAX_MINUTES))

    def test_weekday_cadence_is_slow_enough_to_allow_silence(self) -> None:
        """A short interval plus a no-repeat prompt is what forced invented takes.

        Pin the floor so the cadence cannot quietly regress to the old 0-45min
        window, which produced 20-40 posting attempts per day.
        """
        self.assertGreaterEqual(bot.PROACTIVE_WEEKDAY_MIN_MINUTES, 60)
        self.assertGreater(bot.PROACTIVE_MAX_POSTS_PER_DAY, 0)
        self.assertLessEqual(bot.PROACTIVE_MAX_POSTS_PER_DAY, 12)

    def test_never_lands_in_blackout(self) -> None:
        now = datetime(2026, 4, 14, 23, 30, tzinfo=TZ)
        with patch("market_digest_bot.bot.random.uniform", return_value=30.0):
            result = _schedule_next_proactive(now, is_weekend=False)
        self.assertGreaterEqual(result.hour, 7, f"Result landed in blackout: {result}")

    def test_blackout_push_adds_random_offset(self) -> None:
        now = datetime(2026, 4, 14, 23, 0, tzinfo=TZ)
        minutes = {_schedule_next_proactive(now, is_weekend=False).minute for _ in range(30)}
        self.assertGreater(len(minutes), 1, "Expected varied minute offsets after blackout push")


class _FakeEmoji:
    def __init__(self, name: str, rendered: str) -> None:
        self.name = name
        self._rendered = rendered

    def __str__(self) -> str:
        return self._rendered


class TestSkipReplyEmoji(unittest.TestCase):
    def test_prefers_guild_shiner_emoji(self) -> None:
        guild = SimpleNamespace(emojis=[_FakeEmoji("shiner", "<:shiner:123>")])
        result = _skip_reply_emoji(guild, [_FakeEmoji("shiner", "<:shiner:999>")])
        self.assertEqual(result, "<:shiner:123>")

    def test_uses_client_shiner_when_guild_has_none(self) -> None:
        guild = SimpleNamespace(emojis=[_FakeEmoji("other", "<:other:1>")])
        result = _skip_reply_emoji(guild, [_FakeEmoji("shiner", "<:shiner:999>")])
        self.assertEqual(result, "<:shiner:999>")

    def test_falls_back_to_shortcode(self) -> None:
        guild = SimpleNamespace(emojis=[_FakeEmoji("other", "<:other:1>")])
        result = _skip_reply_emoji(guild, [])
        self.assertEqual(result, ":shiner:")


class TestStorageProactiveFields(unittest.TestCase):
    def test_load_legacy_record_defaults_proactive_fields(self) -> None:
        legacy = [
            {
                "guild_id": 123,
                "channel_id": 456,
                "post_times": ["15:00"],
                "last_posted_slots": {},
                "language": "sk",
                "muted_channel_ids": [],
                "paused": False,
            }
        ]
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(legacy, f)
            tmp = Path(f.name)

        store = SettingsStore(
            path=tmp,
            default_timezone="Europe/Budapest",
            default_post_time="15:00",
            default_language="sk",
        )
        asyncio.run(store.load())
        setting = asyncio.run(store.get(123))

        self.assertFalse(setting.proactive_enabled)
        self.assertIsNone(setting.proactive_channel_id)
        self.assertIsNone(setting.next_proactive_fire)

        tmp.unlink()

    def test_upsert_preserves_proactive_fields(self) -> None:

        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump([], f)
            tmp = Path(f.name)

        store = SettingsStore(
            path=tmp,
            default_timezone="Europe/Budapest",
            default_post_time="15:00",
            default_language="sk",
        )
        asyncio.run(store.load())
        asyncio.run(store.set_proactive(999, enabled=True, channel_id=777))
        asyncio.run(store.set_proactive_next_fire(999, "2026-04-15T08:00:00+02:00"))

        setting = GuildSettings(
            guild_id=999,
            channel_id=111,
            timezone="Europe/Budapest",
            post_times=["08:30"],
            last_posted_slots={},
            language="en",
        )
        result = asyncio.run(store.upsert(setting))

        self.assertTrue(result.proactive_enabled)
        self.assertEqual(result.proactive_channel_id, 777)
        self.assertEqual(result.next_proactive_fire, "2026-04-15T08:00:00+02:00")

        tmp.unlink()


class TestProactiveLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.log_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_append_and_load(self) -> None:
        append(self.log_dir, 111, "btc ide hore")
        append(self.log_dir, 111, "nvidia solid")
        result = load_recent(self.log_dir, 111)
        self.assertEqual(result, ["btc ide hore", "nvidia solid"])

    def test_load_returns_empty_for_missing_channel(self) -> None:
        self.assertEqual(load_recent(self.log_dir, 999), [])

    def test_stale_entries_are_pruned(self) -> None:
        old_ts = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        log_path = self.log_dir / "111.json"
        log_path.write_text(
            json.dumps([
                {"ts": old_ts, "content": "old topic"},
                {"ts": datetime.now(timezone.utc).isoformat(), "content": "fresh topic"},
            ]),
            encoding="utf-8",
        )
        result = load_recent(self.log_dir, 111)
        self.assertEqual(result, ["fresh topic"])

    def test_prune_writes_back_to_file(self) -> None:
        old_ts = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        log_path = self.log_dir / "111.json"
        log_path.write_text(
            json.dumps([{"ts": old_ts, "content": "stale"}]),
            encoding="utf-8",
        )
        load_recent(self.log_dir, 111)
        entries = json.loads(log_path.read_text(encoding="utf-8"))
        self.assertEqual(entries, [])

    def test_separate_channels_are_independent(self) -> None:
        append(self.log_dir, 111, "channel A message")
        append(self.log_dir, 222, "channel B message")
        self.assertEqual(load_recent(self.log_dir, 111), ["channel A message"])
        self.assertEqual(load_recent(self.log_dir, 222), ["channel B message"])

    def test_count_since_only_counts_entries_after_the_cutoff(self) -> None:
        """Backs the daily post cap: the cadence bounds gaps, not the daily total."""
        now = datetime.now(timezone.utc)
        log_path = self.log_dir / "333.json"
        log_path.write_text(
            json.dumps([
                {"ts": (now - timedelta(hours=30)).isoformat(), "content": "yesterday"},
                {"ts": (now - timedelta(hours=3)).isoformat(), "content": "today 1"},
                {"ts": (now - timedelta(hours=1)).isoformat(), "content": "today 2"},
            ]),
            encoding="utf-8",
        )
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(count_since(self.log_dir, 333, day_start), 2)

    def test_count_since_is_zero_for_unknown_channel(self) -> None:
        self.assertEqual(count_since(self.log_dir, 999, datetime.now(timezone.utc)), 0)

    def test_count_since_ignores_malformed_entries(self) -> None:
        log_path = self.log_dir / "444.json"
        log_path.write_text(
            json.dumps([{"content": "no timestamp"}, {"ts": "not-a-date", "content": "bad"}]),
            encoding="utf-8",
        )
        self.assertEqual(
            count_since(self.log_dir, 444, datetime.now(timezone.utc) - timedelta(days=1)), 0
        )
