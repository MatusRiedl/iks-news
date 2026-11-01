from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

from market_digest_bot.ai_processor import AiResult
from market_digest_bot.models import NewsItem, RecommendationContext
from market_digest_bot.news_fetcher import NewsBundle, build_live_digest


def _news(title: str) -> NewsItem:
    return NewsItem(
        title=title,
        summary="",
        source="Test Source",
        url="https://example.com",
        published_at=None,
    )


class FallbackTranslationTests(unittest.IsolatedAsyncioTestCase):
    async def test_ai_curated_slovak_digest_translates_after_recommendation_uses_original_titles(self) -> None:
        bundle = NewsBundle(
            macro_news=[_news("Oil jumps after Iran threat")],
            stock_news=[_news("Tesla misses delivery expectations")],
            crypto_news=[_news("Bitcoin drops after exchange exploit")],
            indexes=[],
            gainers=[],
            losers=[],
        )
        ai_result = AiResult(
            overview="Slovensky prehlad.",
            macro_news=[_news("Oil jumps after Iran threat")],
            stock_news=[_news("Tesla misses delivery expectations")],
            crypto_news=[_news("Bitcoin drops after exchange exploit")],
        )
        translated_items = [
            _news("Ropa rastie po hrozbe Iranu"),
            _news("Tesla zaostala za ocakavaniami dodavok"),
            _news("Bitcoin klesa po exploite burzy"),
        ]
        portfolio_mock = AsyncMock(return_value=None)

        with (
            patch("market_digest_bot.news_fetcher.fetch_news_bundle", AsyncMock(return_value=bundle)),
            patch("market_digest_bot.news_fetcher._fetch_recommendation_context", AsyncMock(return_value=RecommendationContext())),
            patch("market_digest_bot.news_fetcher.ai_processor.process_bundle", AsyncMock(return_value=ai_result)),
            patch("market_digest_bot.news_fetcher.portfolio.review_due", return_value=True),
            patch("market_digest_bot.news_fetcher.portfolio.get_portfolio", portfolio_mock),
            patch("market_digest_bot.news_fetcher.ai_processor.translate_headlines", AsyncMock(return_value=translated_items)),
        ):
            digest = await build_live_digest(target_date=date(2026, 4, 2), language="sk", data_dir=Path("unused"))

        self.assertEqual(digest.macro_news[0].title, "Ropa rastie po hrozbe Iranu")
        self.assertEqual(digest.news[0].title, "Tesla zaostala za ocakavaniami dodavok")
        self.assertEqual(digest.crypto_news[0].title, "Bitcoin klesa po exploite burzy")
        inputs = portfolio_mock.await_args.kwargs["inputs"]
        self.assertEqual(inputs.headlines[0].title, "Oil jumps after Iran threat")
        self.assertEqual(inputs.overview, "Slovensky prehlad.")

    async def test_failed_curation_shows_stored_portfolio_without_review(self) -> None:
        bundle = NewsBundle(
            macro_news=[_news("Oil jumps after Iran threat")],
            stock_news=[],
            crypto_news=[],
            indexes=[],
            gainers=[],
            losers=[],
        )
        stored = object()
        portfolio_mock = AsyncMock(return_value=stored)
        context_mock = AsyncMock(return_value=RecommendationContext())

        with (
            patch("market_digest_bot.news_fetcher.fetch_news_bundle", AsyncMock(return_value=bundle)),
            patch("market_digest_bot.news_fetcher._fetch_recommendation_context", context_mock),
            patch("market_digest_bot.news_fetcher.ai_processor.process_bundle", AsyncMock(return_value=None)),
            patch("market_digest_bot.news_fetcher.portfolio.review_due", return_value=False),
            patch("market_digest_bot.news_fetcher.portfolio.get_portfolio", portfolio_mock),
            patch("market_digest_bot.news_fetcher._build_overview", return_value="English overview."),
        ):
            digest = await build_live_digest(target_date=date(2026, 4, 2), language="en", data_dir=Path("unused"))

        self.assertIs(digest.recommendation, stored)
        self.assertIsNone(portfolio_mock.await_args.kwargs["inputs"])
        context_mock.assert_not_awaited()

    async def test_no_data_dir_skips_portfolio(self) -> None:
        bundle = NewsBundle(macro_news=[_news("Oil")], stock_news=[], crypto_news=[], indexes=[], gainers=[], losers=[])
        ai_result = AiResult(overview="O.", macro_news=[_news("Oil")], stock_news=[], crypto_news=[])
        portfolio_mock = AsyncMock()

        with (
            patch("market_digest_bot.news_fetcher.fetch_news_bundle", AsyncMock(return_value=bundle)),
            patch("market_digest_bot.news_fetcher.ai_processor.process_bundle", AsyncMock(return_value=ai_result)),
            patch("market_digest_bot.news_fetcher.portfolio.get_portfolio", portfolio_mock),
        ):
            digest = await build_live_digest(target_date=date(2026, 4, 2), language="en")

        self.assertIsNone(digest.recommendation)
        portfolio_mock.assert_not_awaited()

    async def test_fallback_digest_translates_selected_titles_for_slovak(self) -> None:
        bundle = NewsBundle(
            macro_news=[_news("Oil jumps after Iran threat")],
            stock_news=[_news("Tesla misses delivery expectations")],
            crypto_news=[_news("Bitcoin drops after exchange exploit")],
            indexes=[],
            gainers=[],
            losers=[],
        )
        translated_items = [
            _news("Ropa rastie po hrozbe Iránu"),
            _news("Tesla zaostala za očakávaniami dodávok"),
            _news("Bitcoin klesá po exploite burzy"),
        ]

        with (
            patch("market_digest_bot.news_fetcher.fetch_news_bundle", AsyncMock(return_value=bundle)),
            patch("market_digest_bot.news_fetcher._fetch_recommendation_context", AsyncMock(return_value=RecommendationContext())),
            patch("market_digest_bot.news_fetcher.ai_processor.process_bundle", AsyncMock(return_value=None)),
            patch("market_digest_bot.news_fetcher.ai_processor.translate_headlines", AsyncMock(return_value=translated_items)),
            patch("market_digest_bot.news_fetcher._build_overview", return_value="Slovensky prehlad."),
        ):
            digest = await build_live_digest(target_date=date(2026, 4, 2), language="sk")

        self.assertEqual(digest.overview, "Slovensky prehlad.")
        self.assertEqual(digest.macro_news[0].title, "Ropa rastie po hrozbe Iránu")
        self.assertEqual(digest.news[0].title, "Tesla zaostala za očakávaniami dodávok")
        self.assertEqual(digest.crypto_news[0].title, "Bitcoin klesá po exploite burzy")

    async def test_fallback_digest_keeps_english_titles_for_english_language(self) -> None:
        bundle = NewsBundle(
            macro_news=[_news("Oil jumps after Iran threat")],
            stock_news=[_news("Tesla misses delivery expectations")],
            crypto_news=[],
            indexes=[],
            gainers=[],
            losers=[],
        )

        with (
            patch("market_digest_bot.news_fetcher.fetch_news_bundle", AsyncMock(return_value=bundle)),
            patch("market_digest_bot.news_fetcher._fetch_recommendation_context", AsyncMock(return_value=RecommendationContext())),
            patch("market_digest_bot.news_fetcher.ai_processor.process_bundle", AsyncMock(return_value=None)),
            patch("market_digest_bot.news_fetcher.ai_processor.translate_headlines", AsyncMock(side_effect=AssertionError("should not translate english fallback"))),
            patch("market_digest_bot.news_fetcher._build_overview", return_value="English overview."),
        ):
            digest = await build_live_digest(target_date=date(2026, 4, 2), language="en")

        self.assertEqual(digest.overview, "English overview.")
        self.assertEqual(digest.macro_news[0].title, "Oil jumps after Iran threat")
        self.assertEqual(digest.news[0].title, "Tesla misses delivery expectations")


class TranslationPayloadNormalizationTests(unittest.TestCase):
    def test_dict_format_is_normalized_to_list(self) -> None:
        from market_digest_bot.ai_processor import _validate_translation_payload

        items = [_news("Amazon on fire"), _news("Nike downgraded")]
        payload = {"translations": {"0": "Amazon v plameňoch", "1": "Nike znížená"}}
        result = _validate_translation_payload(payload, items=items)
        self.assertEqual(result[0].title, "Amazon v plameňoch")
        self.assertEqual(result[1].title, "Nike znížená")

    def test_list_format_still_works(self) -> None:
        from market_digest_bot.ai_processor import _validate_translation_payload

        items = [_news("Amazon on fire"), _news("Nike downgraded")]
        payload = {
            "translations": [
                {"index": 0, "title_translated": "Amazon v plameňoch"},
                {"index": 1, "title_translated": "Nike znížená"},
            ]
        }
        result = _validate_translation_payload(payload, items=items)
        self.assertEqual(result[0].title, "Amazon v plameňoch")
        self.assertEqual(result[1].title, "Nike znížená")


if __name__ == "__main__":
    unittest.main()
