"""Tests for the digest news-fetch date window.

Regression coverage for the fix to /news_now returning empty macro/stock/crypto
sections when run shortly after local midnight: at that moment the strict
same-calendar-day window had only minutes of possible content. See
DIGEST_FRESHNESS_BUFFER_DAYS in news_fetcher.py.
"""
from __future__ import annotations

import unittest
from datetime import UTC, date, timedelta
from unittest.mock import AsyncMock, patch

from market_digest_bot import direct_feeds
from market_digest_bot.news_fetcher import DIGEST_FRESHNESS_BUFFER_DAYS, _build_google_news_query


class GoogleNewsQueryWindowTests(unittest.TestCase):
    def test_default_window_is_unchanged_single_day(self) -> None:
        """Regression guard: callers that don't opt in keep the old behavior."""
        query = _build_google_news_query("bitcoin", date(2026, 9, 6))
        self.assertIn("after:2026-09-06", query)
        self.assertIn("before:2026-09-07", query)

    def test_window_days_two_widens_the_start_only(self) -> None:
        query = _build_google_news_query("bitcoin", date(2026, 9, 6), window_days=2)
        self.assertIn("after:2026-09-05", query)
        self.assertIn("before:2026-09-07", query, "the end bound must stay exclusive of the day after target_date")

    def test_rejects_a_non_positive_window(self) -> None:
        with self.assertRaises(ValueError):
            _build_google_news_query("bitcoin", date(2026, 9, 6), window_days=0)

    def test_digest_buffer_constant_is_at_least_two_days(self) -> None:
        """Pin the fix: a single day would still fail minutes after midnight."""
        self.assertGreaterEqual(DIGEST_FRESHNESS_BUFFER_DAYS, 2)


class FetchDirectFeedsWindowTests(unittest.IsolatedAsyncioTestCase):
    """Assert the actual RSS fetch window widens the same way the query does."""

    async def _captured_bounds(self, *, window_days: int) -> tuple:
        captured: dict = {}

        async def _fake_fetch_single_feed(client, feed, day_start, day_end, timezone):
            captured.setdefault("day_start", day_start)
            captured.setdefault("day_end", day_end)
            return []

        with patch.object(direct_feeds, "_fetch_single_feed", AsyncMock(side_effect=_fake_fetch_single_feed)):
            await direct_feeds.fetch_direct_feeds(
                client=None, category="crypto", target_date=date(2026, 9, 6),
                timezone=UTC, window_days=window_days,
            )
        return captured["day_start"], captured["day_end"]

    async def test_default_window_matches_target_date_exactly(self) -> None:
        """Regression guard for the recommendation-lookback call path, which
        still relies on window_days=1 meaning a single calendar day."""
        day_start, day_end = await self._captured_bounds(window_days=1)
        self.assertEqual(day_start.date(), date(2026, 9, 6))
        self.assertEqual(day_end.date(), date(2026, 9, 7))

    async def test_buffered_window_starts_one_day_earlier(self) -> None:
        day_start, day_end = await self._captured_bounds(window_days=DIGEST_FRESHNESS_BUFFER_DAYS)
        self.assertEqual(day_start.date(), date(2026, 9, 6) - timedelta(days=DIGEST_FRESHNESS_BUFFER_DAYS - 1))
        self.assertEqual(day_end.date(), date(2026, 9, 7), "the end bound is unaffected by the buffer")


if __name__ == "__main__":
    unittest.main()
