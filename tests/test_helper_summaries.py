from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import discord

from market_digest_bot.helper.bot import HelperBot
from market_digest_bot.helper.channel_summaries import (
    BACKFILL_DAYS,
    ChannelSummary,
    SummaryStore,
    advance_day,
    first_day_to_process,
    format_server_summaries,
)

TUESDAY = date(2026, 10, 20)
SUNDAY = date(2026, 10, 25)
MONTH_END = date(2026, 10, 31)  # a Saturday


def _messages(*texts: str) -> list[dict]:
    return [
        {"author": "Jana", "author_id": 1, "timestamp": "2026-10-20T10:00:00+00:00", "content": text}
        for text in texts
    ]


class FakeSummarize:
    """Answers each prompt kind with a fixed bullet and records what it was asked."""

    def __init__(self, *, fail_on: str | None = None, empty: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail_on = fail_on
        self.empty = empty

    def kinds(self) -> list[str]:
        return [self._kind(user) for _, user in self.calls]

    @staticmethod
    def _kind(user: str) -> str:
        if "Summarize the day" in user:
            return "day"
        if "Rewrite the 30-day summary" in user:
            return "month"
        if "Rewrite the 12-month summary" in user:
            return "year"
        return "week"

    async def __call__(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        kind = self._kind(user)
        if kind == self.fail_on:
            raise RuntimeError("model down")
        return "  " if self.empty else f"- {kind} bullet"


class AdvanceDayTests(unittest.IsolatedAsyncioTestCase):
    async def test_active_day_rewrites_the_day_and_the_week(self):
        summarize = FakeSummarize()
        result = await advance_day(
            ChannelSummary(), channel_name="help", day=TUESDAY, messages=_messages("How do I install?"), summarize=summarize
        )

        self.assertEqual(summarize.kinds(), ["day", "week"])
        self.assertIn("English", summarize.calls[0][0])
        self.assertIn("Jana: How do I install?", summarize.calls[0][1])
        self.assertIn("covers 14 Oct 2026 to 20 Oct 2026", summarize.calls[1][1])
        self.assertIn("drop points dated before 14 Oct 2026", summarize.calls[1][1])
        self.assertEqual((result.day, result.day_date), ("- day bullet", TUESDAY))
        self.assertEqual((result.week, result.week_updated), ("- week bullet", TUESDAY))
        self.assertEqual(result.processed_through, TUESDAY)
        self.assertEqual(result.channel_name, "help")

    async def test_quiet_weekday_costs_nothing(self):
        summarize = FakeSummarize()
        start = ChannelSummary(week="- old", week_updated=date(2026, 10, 19))
        result = await advance_day(start, channel_name="help", day=TUESDAY, messages=[], summarize=summarize)

        self.assertEqual(summarize.calls, [])
        self.assertEqual(result.week, "- old")
        self.assertEqual(result.processed_through, TUESDAY)

    async def test_sunday_folds_the_week_into_the_month_once(self):
        summarize = FakeSummarize()
        start = ChannelSummary(week="- week so far", week_updated=date(2026, 10, 23))
        result = await advance_day(start, channel_name="help", day=SUNDAY, messages=[], summarize=summarize)

        self.assertEqual(summarize.kinds(), ["month"])
        self.assertIn("- week so far", summarize.calls[0][1])
        self.assertIn("last 7 days, up to 23 Oct 2026", summarize.calls[0][1])
        self.assertIn("covers 26 Sep 2026 to 25 Oct 2026", summarize.calls[0][1])
        self.assertEqual((result.month, result.month_updated), ("- month bullet", SUNDAY))

        # Nothing new happened in the week since, so the next fold is skipped.
        again = FakeSummarize()
        await advance_day(result, channel_name="help", day=date(2026, 11, 1), messages=[], summarize=again)
        self.assertEqual(again.calls, [])

    async def test_month_end_folds_the_week_and_then_the_month_into_the_year(self):
        summarize = FakeSummarize()
        start = ChannelSummary(
            week="- week", week_updated=date(2026, 10, 30), month="- month", month_updated=SUNDAY
        )
        result = await advance_day(
            start, channel_name="help", day=MONTH_END, messages=_messages("Release is out"), summarize=summarize
        )

        self.assertEqual(summarize.kinds(), ["day", "week", "month", "year"])
        self.assertIn("covers Nov 2025 to Oct 2026", summarize.calls[3][1])
        self.assertEqual((result.year, result.year_updated), ("- year bullet", MONTH_END))

    async def test_untouched_windows_expire(self):
        start = ChannelSummary(
            day="- old day",
            day_date=date(2026, 10, 13),
            week="- old week",
            week_updated=date(2026, 10, 13),
            month="- month",
            month_updated=date(2026, 10, 11),
            year="- year",
            year_updated=date(2025, 10, 31),
        )
        result = await advance_day(start, channel_name="help", day=TUESDAY, messages=[], summarize=FakeSummarize())

        self.assertEqual((result.day, result.day_date, result.week, result.week_updated), ("", None, "", None))
        self.assertEqual(result.month, "- month")  # 9 days old, still inside its 30-day window
        self.assertEqual(result.year, "- year")  # 354 days old

    async def test_failed_call_raises_and_leaves_the_input_untouched(self):
        start = ChannelSummary(week="- old", week_updated=date(2026, 10, 19), processed_through=date(2026, 10, 19))
        with self.assertRaises(RuntimeError):
            await advance_day(
                start, channel_name="help", day=TUESDAY, messages=_messages("hi"), summarize=FakeSummarize(fail_on="week")
            )
        self.assertEqual(start.processed_through, date(2026, 10, 19))
        self.assertEqual(start.day, "")

    async def test_empty_reply_keeps_the_previous_text(self):
        start = ChannelSummary(day="- before", day_date=date(2026, 10, 19), week="- week", week_updated=date(2026, 10, 19))
        result = await advance_day(
            start, channel_name="help", day=TUESDAY, messages=_messages("hi"), summarize=FakeSummarize(empty=True)
        )
        self.assertEqual((result.day, result.week), ("- before", "- week"))
        self.assertEqual(result.processed_through, TUESDAY)


class ScheduleTests(unittest.TestCase):
    def test_first_day_to_process(self):
        yesterday = date(2026, 10, 19)
        self.assertEqual(first_day_to_process(ChannelSummary(), yesterday), date(2026, 9, 20))
        self.assertEqual(BACKFILL_DAYS, 30)
        self.assertEqual(
            first_day_to_process(ChannelSummary(processed_through=date(2026, 10, 17)), yesterday), date(2026, 10, 18)
        )
        self.assertEqual(first_day_to_process(ChannelSummary(processed_through=yesterday), yesterday), date(2026, 10, 20))
        # A bot that was down for months backfills only the last 30 days.
        self.assertEqual(
            first_day_to_process(ChannelSummary(processed_through=date(2026, 5, 1)), yesterday), date(2026, 9, 20)
        )


class SummaryStoreTests(unittest.TestCase):
    def test_round_trip_and_bad_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "summaries"
            store = SummaryStore(directory)
            self.assertTrue(store.get(5).is_empty())
            summary = ChannelSummary(channel_name="help", week="- w", week_updated=TUESDAY, processed_through=TUESDAY)
            store.save(5, summary)
            (directory / "6.json").write_text("{not json", encoding="utf-8")
            (directory / "7.json").write_text('{"week_updated": "garbage", "week": 3}', encoding="utf-8")

            with self.assertLogs("market_digest_bot.helper", level="WARNING"):
                reloaded = SummaryStore(directory)
                self.assertEqual(reloaded.get(5), summary)
            self.assertTrue(reloaded.get(7).is_empty())
            self.assertIsNone(reloaded.get(7).week_updated)
            self.assertEqual(reloaded.count(), 1)


BOT_ID = 200


def _discord_message(created: datetime, content: str, *, author_id: int = 1, bot: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        content=content,
        created_at=created,
        author=SimpleNamespace(id=author_id, bot=bot, display_name=f"user{author_id}"),
        guild=SimpleNamespace(self_role=None),
        mentions=[],
        attachments=[],
    )


class FakeChannel:
    def __init__(self, channel_id: int, messages: list[SimpleNamespace], last_message_id: int | None) -> None:
        self.id = channel_id
        self.name = f"chan{channel_id}"
        self.last_message_id = last_message_id
        self._messages = messages
        self.history_calls = 0

    async def history(self, *, limit, after, before, oldest_first):
        self.history_calls += 1
        for message in self._messages:
            if after <= message.created_at < before:
                yield message


class HelperBotSummaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.bot = HelperBot.__new__(HelperBot)
        self.bot.summaries = SummaryStore(Path(self._tmp.name))
        patcher = patch.object(HelperBot, "user", new=SimpleNamespace(id=BOT_ID))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_backfill_groups_by_day_and_keeps_the_helpers_own_answers(self):
        messages = [
            _discord_message(datetime(2026, 10, 18, 9, tzinfo=UTC), "How do I install?"),
            _discord_message(datetime(2026, 10, 18, 9, 1, tzinfo=UTC), "Run setup.exe.", author_id=BOT_ID, bot=True),
            _discord_message(datetime(2026, 10, 18, 9, 2, tzinfo=UTC), "spam", author_id=999, bot=True),
            _discord_message(datetime(2026, 10, 19, 12, tzinfo=UTC), "Thanks, works"),
        ]
        last_id = discord.utils.time_snowflake(datetime(2026, 10, 19, 12, tzinfo=UTC))
        channel = FakeChannel(1, messages, last_id)
        summarize = FakeSummarize()

        await self.bot._summarize_channel(channel, date(2026, 10, 19), summarize)

        day_prompts = [user for _, user in summarize.calls if "Summarize the day" in user]
        self.assertEqual(len(day_prompts), 2)
        self.assertIn("user200: Run setup.exe.", day_prompts[0])
        self.assertNotIn("spam", day_prompts[0])
        stored = self.bot.summaries.get(1)
        self.assertEqual(stored.processed_through, date(2026, 10, 19))
        self.assertEqual(stored.day_date, date(2026, 10, 19))

        # Already up to date: no history read and no model call.
        again = FakeSummarize()
        await self.bot._summarize_channel(channel, date(2026, 10, 19), again)
        self.assertEqual((channel.history_calls, again.calls), (1, []))

    async def test_quiet_channel_skips_the_history_read(self):
        old_id = discord.utils.time_snowflake(datetime(2026, 1, 1, tzinfo=UTC))
        channel = FakeChannel(2, [], old_id)
        await self.bot._summarize_channel(channel, date(2026, 10, 19), FakeSummarize())
        self.assertEqual(channel.history_calls, 0)
        self.assertEqual(self.bot.summaries.get(2).processed_through, date(2026, 10, 19))

    async def test_failure_keeps_the_days_before_it(self):
        messages = [
            _discord_message(datetime(2026, 10, 17, 9, tzinfo=UTC), "first"),
            _discord_message(datetime(2026, 10, 18, 9, tzinfo=UTC), "second"),
        ]
        channel = FakeChannel(3, messages, discord.utils.time_snowflake(datetime(2026, 10, 18, 9, tzinfo=UTC)))
        self.bot.summaries.save(3, ChannelSummary(processed_through=date(2026, 10, 16)))
        calls = 0

        async def flaky(system: str, user: str) -> str:
            nonlocal calls
            calls += 1
            if calls > 2:  # day and week for the 17th succeed, the 18th fails
                raise RuntimeError("model down")
            return "- ok"

        with self.assertLogs("market_digest_bot", level="ERROR"):
            await self.bot._summarize_channel(channel, date(2026, 10, 19), flaky)
        self.assertEqual(self.bot.summaries.get(3).processed_through, date(2026, 10, 17))


class FormatTests(unittest.TestCase):
    def test_current_channel_gets_every_window_and_others_the_recent_ones(self):
        summaries = {
            1: ChannelSummary(
                channel_name="help",
                day="- d",
                day_date=TUESDAY,
                week="- w",
                week_updated=TUESDAY,
                month="- m",
                month_updated=date(2026, 10, 18),
                year="- y",
                year_updated=date(2026, 9, 30),
            ),
            2: ChannelSummary(channel_name="old", week="- old w", week_updated=date(2026, 10, 15), year="- old y", year_updated=date(2026, 9, 30)),
            3: ChannelSummary(channel_name="new", month="- new m", month_updated=date(2026, 10, 18)),
            4: ChannelSummary(channel_name="silent"),
        }
        block = format_server_summaries(1, summaries)

        self.assertTrue(block.startswith("## This channel, #help\nLast active day (as of 20 Oct 2026):\n- d"))
        for text in ("Last 7 days (as of 20 Oct 2026):\n- w", "Last 30 days (as of 18 Oct 2026)", "Last 12 months (as of 30 Sep 2026)"):
            self.assertIn(text, block)
        self.assertLess(block.index("## #new"), block.index("## #old"))  # most recently active first
        self.assertNotIn("- old y", block)  # other channels show only 7 and 30 days
        self.assertNotIn("#silent", block)

    def test_empty_server_and_size_cap(self):
        self.assertIsNone(format_server_summaries(1, {1: ChannelSummary()}))
        big = {
            channel_id: ChannelSummary(channel_name=f"c{channel_id}", week="x" * 3000, week_updated=TUESDAY)
            for channel_id in range(20)
        }
        block = format_server_summaries(None, big)
        self.assertLessEqual(len(block), 16_100)
        self.assertGreater(block.count("## #"), 3)


if __name__ == "__main__":
    unittest.main()
