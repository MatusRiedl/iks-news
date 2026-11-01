"""Regression tests for the bugs fixed in the 2026-10 audit (plan.md, Phase 2)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from market_digest_bot import ai_processor, context_summarizer, f1_runner, meme_log
from market_digest_bot.bot import MarketDigestBot
from market_digest_bot.channel_context import load_context
from market_digest_bot.digest import build_digest_messages
from market_digest_bot.f1_openf1 import compute_top10
from market_digest_bot.f1_runner import F1Event
from market_digest_bot.f1_schedule import F1ScheduleClient
from market_digest_bot.models import DigestData, GuildSettings, NewsItem, RaceWeekend
from market_digest_bot.news_fetcher import NewsBundle, _build_overview, _is_low_signal_news
from market_digest_bot.storage import atomic_write_json

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "iksAI") not in sys.path:
    sys.path.insert(0, str(ROOT / "iksAI"))

import chat_handler  # noqa: E402

NOW = datetime(2026, 3, 6, 6, 0, tzinfo=UTC)


def _weekend() -> RaceWeekend:
    return RaceWeekend(
        season=2026, round=1, race_name="Australian GP",
        circuit_name="Albert Park", locality="Melbourne", country="Australia",
        is_sprint=False,
        sessions={"fp1": NOW - timedelta(hours=2), "race": NOW + timedelta(days=2)},
    )


def _news(title: str, summary: str = "") -> NewsItem:
    return NewsItem(title=title, summary=summary, source="Reuters", url="https://example.com", published_at=None)


class AllowedMentionsTests(unittest.TestCase):
    def test_bot_never_pings_everyone_or_roles(self) -> None:
        config = SimpleNamespace(data_dir=Path("unused"), default_post_time="08:30", default_language="sk")
        bot = MarketDigestBot(config)  # type: ignore[arg-type]

        self.assertFalse(bot.allowed_mentions.everyone)
        self.assertFalse(bot.allowed_mentions.roles)
        self.assertTrue(bot.allowed_mentions.users)


class F1EmptyPracticeTests(unittest.IsolatedAsyncioTestCase):
    async def _dispatch(self, *, now: datetime) -> tuple[AsyncMock, AsyncMock]:
        event = F1Event("post_fp1", NOW - timedelta(minutes=30), NOW + timedelta(hours=4))
        guild = GuildSettings(guild_id=1, channel_id=None, timezone="UTC", f1_channel_id=5, f1_enabled=True)
        poster, mark_posted = AsyncMock(), AsyncMock()
        with patch.object(f1_runner, "fetch_practice_top10", AsyncMock(return_value=[])):
            await f1_runner._dispatch_for_guild(
                now=now, guild=guild, weekend=_weekend(), events=[event], poster=poster, mark_posted=mark_posted,
            )
        return poster, mark_posted

    async def test_empty_results_wait_for_the_next_tick(self) -> None:
        poster, mark_posted = await self._dispatch(now=NOW)

        poster.assert_not_awaited()
        mark_posted.assert_not_awaited()

    async def test_final_attempt_posts_unavailable(self) -> None:
        poster, mark_posted = await self._dispatch(now=NOW + timedelta(hours=4) - timedelta(minutes=5))

        poster.assert_awaited_once()
        self.assertIn("nedostupn", poster.await_args.args[1])
        mark_posted.assert_awaited_once()


class OpenF1DurationTests(unittest.TestCase):
    def test_string_and_zero_durations(self) -> None:
        laps = [
            {"driver_number": 1, "lap_duration": "90.5"},
            {"driver_number": 4, "lap_duration": 0},
            {"driver_number": 4, "lap_duration": "n/a"},
        ]
        drivers = [{"driver_number": 1, "name_acronym": "VER"}, {"driver_number": 4, "name_acronym": "NOR"}]

        results = compute_top10(laps, drivers)

        self.assertEqual(len(results), 1)


class F1ScheduleCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_cache_served_when_fetch_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = F1ScheduleClient(Path(tmp) / "f1.json")
            client._write_cache(2026, [_weekend()])
            payload = json.loads(client.cache_path.read_text(encoding="utf-8"))
            payload["2026"]["fetched_at"] = (datetime.now(UTC) - timedelta(days=30)).isoformat()
            client.cache_path.write_text(json.dumps(payload), encoding="utf-8")

            with patch("market_digest_bot.f1_schedule._fetch_season", AsyncMock(side_effect=OSError("down"))):
                weekends = await client.get_season(2026)

        self.assertEqual([w.race_name for w in weekends], ["Australian GP"])

    async def test_empty_season_is_not_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = F1ScheduleClient(Path(tmp) / "f1.json")
            fetch = AsyncMock(return_value=[])
            with patch("market_digest_bot.f1_schedule._fetch_season", fetch):
                await client.get_season(2027)
                await client.get_season(2027)

            self.assertFalse(client.cache_path.exists())
        self.assertEqual(fetch.await_count, 2)


class ChatEmptyReplyTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, *responses: SimpleNamespace) -> SimpleNamespace:
        return SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(side_effect=list(responses))))

    async def test_empty_reply_retries_at_lower_effort(self) -> None:
        client = self._client(
            SimpleNamespace(output_text="", status="incomplete", incomplete_details={"reason": "max_output_tokens"}),
            SimpleNamespace(output_text="Odpoved.", status="completed"),
        )

        response, effort = await chat_handler._create_reasoning_response(
            client, model="m", messages=[{"role": "user", "content": "x"}], max_output_tokens=100,
        )

        self.assertEqual(effort, "medium")
        self.assertEqual(response.output_text, "Odpoved.")

    async def test_empty_at_every_effort_falls_back_to_groq(self) -> None:
        empty = SimpleNamespace(output_text="", status="incomplete", incomplete_details=None)
        client = self._client(empty, empty, empty)
        chat_handler.configure_fallback(groq_api_key="groq")
        self.addCleanup(chat_handler.configure_fallback, groq_api_key=None)

        with (
            patch.object(chat_handler, "_get_openai_client", return_value=client),
            patch.object(chat_handler, "_groq_fallback_response", AsyncMock(return_value="Groq odpoved.")),
        ):
            text = await chat_handler._respond(
                api_key="k", model="m", messages=[{"role": "system", "content": "s"}], max_output_tokens=100,
            )

        self.assertEqual(text, "Groq odpoved.")


class NewsFilterTests(unittest.TestCase):
    def test_question_mark_in_summary_does_not_block(self) -> None:
        item = _news("Fed holds interest rates steady", "What does it mean for markets? Officials stayed put.")

        self.assertFalse(_is_low_signal_news(item, "macro"))

    def test_question_headline_is_blocked(self) -> None:
        self.assertTrue(_is_low_signal_news(_news("Will the Fed cut interest rates?"), "macro"))

    def test_overview_matches_whole_words(self) -> None:
        bundle = NewsBundle(
            macro_news=[_news("Officials said tariffs stay"), _news("Bank wins industry award")],
            stock_news=[], crypto_news=[], indexes=[], gainers=[], losers=[],
        )

        overview = _build_overview(bundle) or ""

        self.assertNotIn("Tech and AI", overview)
        self.assertNotIn("geopolitical", overview)


class AtomicWriteTests(unittest.TestCase):
    def test_overwrites_without_leaving_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "state.json"
            atomic_write_json(path, {"a": 1})
            atomic_write_json(path, {"a": "č"})

            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"a": "č"})
            self.assertEqual([p.name for p in path.parent.iterdir()], ["state.json"])

    def test_malformed_log_entry_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            now = datetime.now(UTC).isoformat()
            (log_dir / "7.json").write_text(
                json.dumps([{"post_id": "good", "ts": now}, {"post_id": "bad", "ts": "yesterday"}, {"post_id": "x"}]),
                encoding="utf-8",
            )

            self.assertEqual(meme_log.load_posted_ids(log_dir, 7), {"good"})


class ContextSummaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_daily_summary_is_not_stored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with patch.object(context_summarizer, "summarize_day", AsyncMock(return_value="  ")):
                await context_summarizer.build_channel_context_summary(
                    42, data_dir, [{"author": "a", "content": "ahoj", "timestamp": "2026-10-19T10:00:00+00:00"}], "k",
                    yesterday_date=date(2026, 10, 19),
                )

            self.assertNotIn("2026-10-19", load_context(data_dir, 42).daily_summaries)

    async def test_member_profiles_keep_newest_days(self) -> None:
        daily = {f"2026-{month:02d}-{day:02d}": "x" * 40 for month in range(1, 11) for day in range(1, 29)}
        call = AsyncMock(return_value="ok")

        with patch.object(context_summarizer, "_call_nano", call):
            await context_summarizer.generate_member_profiles({}, daily, "k")

        prompt = call.await_args.args[1]
        self.assertIn("2026-10-28", prompt)
        self.assertNotIn("2026-01-01", prompt)


class CompactDigestTests(unittest.TestCase):
    def _render(self, **fields) -> str:
        data = DigestData(generated_at=NOW, target_date=NOW.date(), **fields)
        return "\n".join(build_digest_messages(data, language="sk"))

    def test_macro_summary_replaces_headlines(self) -> None:
        rendered = self._render(macro_summary="Fed drží sadzby.", macro_news=[_news("Fed holds rates")])

        self.assertIn("**Makro / Ekonomika**\nFed drží sadzby.", rendered)
        self.assertNotIn("Fed holds rates", rendered)

    def test_without_summary_two_macro_headlines_show(self) -> None:
        rendered = self._render(macro_news=[_news(f"Macro {i}") for i in range(4)])

        self.assertIn("Macro 1", rendered)
        self.assertNotIn("Macro 2", rendered)

    def test_three_crypto_headlines_show(self) -> None:
        rendered = self._render(crypto_news=[_news(f"Crypto {i}") for i in range(4)])

        self.assertIn("Crypto 2", rendered)
        self.assertNotIn("Crypto 3", rendered)

    def test_translation_prompt_sends_bare_titles(self) -> None:
        prompt = ai_processor._build_translation_prompt([_news("Fed holds rates", "Long summary.")], language="sk")

        self.assertIn("0. Fed holds rates", prompt)
        self.assertNotIn("Reuters", prompt)
        self.assertNotIn("Long summary", prompt)

    def test_echoed_source_and_summary_are_stripped(self) -> None:
        clean = ai_processor._clean_translated_title(
            "[Reuters] Fed drží sadzby | Zhrnutie: Úradníci nič nemenili.", source="Reuters"
        )

        self.assertEqual(clean, "Fed drží sadzby")

    def test_macro_summary_is_optional_in_payload(self) -> None:
        bundle = NewsBundle(
            macro_news=[_news("Fed")], stock_news=[], crypto_news=[], indexes=[], gainers=[], losers=[],
        )
        payload = {"overview": " O. ", "macro": [{"index": 0}], "stock": [], "crypto": []}

        overview, macro_summary, _ = ai_processor._validate_payload(payload, bundle=bundle)
        _, with_summary, _ = ai_processor._validate_payload({**payload, "macro_summary": " M. "}, bundle=bundle)

        self.assertEqual((overview, macro_summary, with_summary), ("O.", "", "M."))


class MemeEvalTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_a_leading_yes_counts(self) -> None:
        ai_processor.configure(openai_nano_api_key="nano")
        self.addCleanup(ai_processor.configure)

        for raw, expected in (("YES", True), ("yes.", True), ("NO - not a YES meme", False), ("No", False)):
            with patch.object(ai_processor, "_openai_request", AsyncMock(return_value=raw)):
                self.assertIs(await ai_processor.evaluate_meme("title"), expected, raw)


if __name__ == "__main__":
    unittest.main()
