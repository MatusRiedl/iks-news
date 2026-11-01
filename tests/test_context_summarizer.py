"""Tests for context_summarizer — all OpenAI Nano calls are mocked."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from market_digest_bot import context_summarizer
from market_digest_bot.channel_context import ContextSummary, load_context, save_context


def _make_msg(content: str, ts: str = "2026-04-17T10:00:00+00:00", author: str = "user1") -> dict:
    return {"author": author, "author_id": "1", "content": content, "timestamp": ts}


def _mock_nano_response(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
    )


class TestFormatMessagesForPrompt(unittest.TestCase):
    def test_truncates_long_content(self):
        msgs = [_make_msg("x" * 400)]
        result = context_summarizer._format_messages_for_prompt(msgs)
        self.assertIn("…", result)
        self.assertLessEqual(len(result.split(": ", 1)[1]), 305)  # 300 + ellipsis

    def test_respects_max_chars(self):
        msgs = [_make_msg("hello world") for _ in range(100)]
        result = context_summarizer._format_messages_for_prompt(msgs, max_chars=200)
        self.assertLessEqual(len(result), 200)

    def test_empty_messages_returns_empty_string(self):
        self.assertEqual(context_summarizer._format_messages_for_prompt([]), "")

    def test_skips_empty_content(self):
        msgs = [_make_msg(""), _make_msg("   "), _make_msg("valid")]
        result = context_summarizer._format_messages_for_prompt(msgs)
        self.assertIn("valid", result)
        self.assertEqual(result.count("\n"), 0)

    def test_formats_timestamp(self):
        msg = _make_msg("hello", ts="2026-04-17T14:30:00+00:00")
        result = context_summarizer._format_messages_for_prompt([msg])
        self.assertIn("14:30", result)


class TestSummarizeMonth(unittest.TestCase):
    def test_filters_by_month_prefix(self):
        captured: list[dict] = []

        async def _fake_create(**kwargs):
            captured.append(kwargs)
            return _mock_nano_response("- market trends")

        mock_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(side_effect=_fake_create))
            )
        )
        daily = {
            "2026-04-06": "april day 1",
            "2026-04-13": "april day 2",
            "2026-03-31": "march day",  # different month — must be excluded
        }
        with patch.object(context_summarizer, "_get_nano_client", return_value=mock_client):
            result = asyncio.run(
                context_summarizer.summarize_month("2026-04", daily, "fake")
            )
        self.assertIn("market trends", result)
        user_content = captured[0]["messages"][1]["content"]
        self.assertIn("2026-04-06", user_content)
        self.assertIn("2026-04-13", user_content)
        self.assertNotIn("2026-03-31", user_content)

    def test_returns_empty_for_no_relevant_days(self):
        result = asyncio.run(
            context_summarizer.summarize_month(
                "2026-04",
                {"2026-01-04": "old day"},
                "fake",
            )
        )
        self.assertEqual(result, "")


class TestSummarizeYear(unittest.TestCase):
    def test_filters_by_year_prefix(self):
        captured: list[dict] = []

        async def _fake_create(**kwargs):
            captured.append(kwargs)
            return _mock_nano_response("- strong year for tech")

        mock_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(side_effect=_fake_create))
            )
        )
        monthly = {
            "2026-01": "jan",
            "2026-06": "jun",
            "2025-12": "dec last year",  # different year — must be excluded
        }
        with patch.object(context_summarizer, "_get_nano_client", return_value=mock_client):
            result = asyncio.run(
                context_summarizer.summarize_year("2026", monthly, "fake")
            )
        self.assertIn("strong year for tech", result)
        user_content = captured[0]["messages"][1]["content"]
        self.assertIn("2026-01", user_content)
        self.assertNotIn("2025-12", user_content)

    def test_returns_empty_when_no_months_for_year(self):
        result = asyncio.run(
            context_summarizer.summarize_year(
                "2026",
                {"2025-01": "old month"},
                "fake",
            )
        )
        self.assertEqual(result, "")


class TestBuildChannelContextSummary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.channel_id = 999
        self.yesterday = date(2026, 4, 17)

    def tearDown(self):
        self.tmp.cleanup()

    def _mock_client(self, text: str = "- summary") -> SimpleNamespace:
        return SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(return_value=_mock_nano_response(text))
                )
            )
        )

    def test_adds_daily_summary_for_yesterday(self):
        mock_client = self._mock_client("- btc went up")
        with patch.object(context_summarizer, "_get_nano_client", return_value=mock_client):
            asyncio.run(
                context_summarizer.build_channel_context_summary(
                    self.channel_id,
                    self.data_dir,
                    [_make_msg("btc ide hore")],
                    "fake",
                    yesterday_date=self.yesterday,
                )
            )
        ctx = load_context(self.data_dir, self.channel_id)
        self.assertIn("2026-04-17", ctx.daily_summaries)
        self.assertIn("btc went up", ctx.daily_summaries["2026-04-17"])

    def test_skips_daily_if_key_already_exists(self):
        existing = ContextSummary(daily_summaries={"2026-04-17": "already summarised"})
        save_context(self.data_dir, self.channel_id, existing)

        call_count = 0

        async def _fake_create(**kwargs):
            nonlocal call_count
            call_count += 1
            return _mock_nano_response("new text")

        mock_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(side_effect=_fake_create))
            )
        )
        with patch.object(context_summarizer, "_get_nano_client", return_value=mock_client):
            asyncio.run(
                context_summarizer.build_channel_context_summary(
                    self.channel_id,
                    self.data_dir,
                    [_make_msg("something")],
                    "fake",
                    yesterday_date=self.yesterday,
                )
            )
        self.assertEqual(call_count, 0)
        ctx = load_context(self.data_dir, self.channel_id)
        self.assertEqual(ctx.daily_summaries["2026-04-17"], "already summarised")

    def test_weekly_rollup_creates_weekly_entry(self):
        # Seed daily entries for Mon–Sun of week 2026-04-13
        existing = ContextSummary(daily_summaries={
            "2026-04-13": "mon",
            "2026-04-14": "tue",
            "2026-04-15": "wed",
        })
        save_context(self.data_dir, self.channel_id, existing)

        mock_client = self._mock_client("- weekly summary")
        # yesterday = 2026-04-19 (Sunday), week_monday = 2026-04-13
        with patch.object(context_summarizer, "_get_nano_client", return_value=mock_client):
            asyncio.run(
                context_summarizer.build_channel_context_summary(
                    self.channel_id,
                    self.data_dir,
                    [],
                    "fake",
                    yesterday_date=date(2026, 4, 19),  # Sunday
                    do_weekly_rollup=True,
                )
            )
        ctx = load_context(self.data_dir, self.channel_id)
        self.assertIn("2026-04-13", ctx.weekly_summaries)

    def test_historical_summary_preserved(self):
        existing = ContextSummary(historical_summary="5 years of history")
        save_context(self.data_dir, self.channel_id, existing)

        mock_client = self._mock_client("- daily stuff")
        with patch.object(context_summarizer, "_get_nano_client", return_value=mock_client):
            asyncio.run(
                context_summarizer.build_channel_context_summary(
                    self.channel_id,
                    self.data_dir,
                    [_make_msg("today")],
                    "fake",
                    yesterday_date=self.yesterday,
                )
            )
        ctx = load_context(self.data_dir, self.channel_id)
        self.assertEqual(ctx.historical_summary, "5 years of history")

    def test_no_messages_skips_daily_groq_call(self):
        call_count = 0

        async def _fake_create(**kwargs):
            nonlocal call_count
            call_count += 1
            return _mock_nano_response("summary")

        mock_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(side_effect=_fake_create))
            )
        )
        with patch.object(context_summarizer, "_get_nano_client", return_value=mock_client):
            asyncio.run(
                context_summarizer.build_channel_context_summary(
                    self.channel_id,
                    self.data_dir,
                    [],
                    "fake",
                    yesterday_date=self.yesterday,
                )
            )
        self.assertEqual(call_count, 0)

    def test_uses_nano_model(self):
        self.assertEqual(context_summarizer.NANO_MODEL, "gpt-6-luna")

    def test_request_uses_gpt5_compatible_parameters(self):
        """Guard the two parameters GPT-5.x/6 reject outright.

        `max_tokens` is refused in favour of `max_completion_tokens`, and any
        temperature other than the default is refused with `unsupported_value`.
        Sending either one turns every summarization call into a hard 400.
        """
        captured: list[dict] = []

        async def _fake_create(**kwargs):
            captured.append(kwargs)
            return _mock_nano_response("- ok")

        mock_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(side_effect=_fake_create))
            )
        )
        with patch.object(context_summarizer, "_get_nano_client", return_value=mock_client):
            asyncio.run(
                context_summarizer.build_channel_context_summary(
                    self.channel_id,
                    self.data_dir,
                    [_make_msg("test")],
                    "fake",
                    yesterday_date=self.yesterday,
                )
            )
        kwargs = captured[0]
        self.assertNotIn("max_tokens", kwargs)
        self.assertNotIn("temperature", kwargs)
        self.assertEqual(kwargs["max_completion_tokens"], context_summarizer._MAX_OUTPUT_TOKENS)
        self.assertEqual(kwargs["reasoning_effort"], "none")

    def test_system_prompt_is_slovak(self):
        captured: list[dict] = []

        async def _fake_create(**kwargs):
            captured.append(kwargs)
            return _mock_nano_response("- ok")

        mock_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(side_effect=_fake_create))
            )
        )
        with patch.object(context_summarizer, "_get_nano_client", return_value=mock_client):
            asyncio.run(
                context_summarizer.build_channel_context_summary(
                    self.channel_id,
                    self.data_dir,
                    [_make_msg("test")],
                    "fake",
                    yesterday_date=self.yesterday,
                )
            )
        system_msg = next(m for m in captured[0]["messages"] if m["role"] == "system")
        self.assertIn("slovensky", system_msg["content"])


if __name__ == "__main__":
    unittest.main()
