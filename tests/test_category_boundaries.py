from __future__ import annotations

import unittest
from datetime import date, datetime

from market_digest_bot.digest import build_digest_messages
from market_digest_bot.models import DigestData, NewsItem
from market_digest_bot.news_fetcher import (
    CATEGORY_MIN_SCORE,
    CandidateNewsItem,
    _is_low_signal_news,
    _score_candidate,
)


def _is_hard_news(item: NewsItem, category: str) -> bool:
    """Mirror of the ranking pipeline's accept rule: not low-signal and above the category floor."""
    if _is_low_signal_news(item, category):
        return False
    candidate = CandidateNewsItem(item=item, origin_categories=frozenset({category}))
    return _score_candidate(candidate, category) >= CATEGORY_MIN_SCORE[category]


def _news(title: str, *, summary: str = "") -> NewsItem:
    return NewsItem(
        title=title,
        summary=summary,
        source="Test Source",
        url="https://example.com",
        published_at=None,
    )


class CategoryBoundaryTests(unittest.TestCase):
    def test_digest_sections_render_crypto_items(self) -> None:
        digest = DigestData(
            generated_at=datetime(2026, 3, 31, 12, 0, 0),
            target_date=date(2026, 3, 31),
            overview="Short overview.",
            macro_news=[_news("Macro item")],
            news=[_news("Stock item")],
            crypto_news=[_news("Crypto item")],
        )

        messages = build_digest_messages(digest, language="en")
        rendered = "\n".join(messages)

        self.assertIn("**Crypto News**", rendered)
        self.assertIn("Macro item", rendered)
        self.assertIn("Stock item", rendered)
        self.assertIn("Crypto item", rendered)
        self.assertNotIn("https://example.com", rendered)
        self.assertNotIn("Test Source", rendered)

    def test_stock_filter_rejects_broad_market_roundup(self) -> None:
        broad_market_item = _news(
            "Tuesday's big stock stories: What's likely to move the market in the next trading session",
            summary="The S&P 500 logged another losing session as higher oil prices weighed on the index.",
        )

        self.assertFalse(_is_hard_news(broad_market_item, "stock"))

    def test_macro_filter_rejects_explainer_style_headline(self) -> None:
        explainer_item = _news(
            "Why $4 a gallon gas prices won't trigger Fed interest rate hikes - and could lead to cuts",
            summary="Wall Street commentary shifted back to expectations for cuts as oil rose.",
        )

        self.assertFalse(_is_hard_news(explainer_item, "macro"))

    def test_stock_filter_accepts_named_company_earnings(self) -> None:
        company_item = _news(
            "Nike is set to report earnings after the bell",
            summary="Wall Street expects the company to post quarterly results after the close.",
        )

        self.assertTrue(_is_hard_news(company_item, "stock"))

    def test_stock_filter_accepts_breaking_company_deal(self) -> None:
        company_item = _news(
            "Lilly to buy Centessa Pharma for up to $7.8 billion",
            summary="The acquisition would expand Lilly's pipeline with a late-stage sleep-disorder candidate.",
        )

        self.assertTrue(_is_hard_news(company_item, "stock"))

    def test_macro_filter_accepts_ecb_and_pmi_story(self) -> None:
        macro_item = _news(
            "ECB signals eurozone rate cuts as PMI data weakens",
            summary="The central bank faces softer growth and cooling inflation momentum.",
        )

        self.assertTrue(_is_hard_news(macro_item, "macro"))

    def test_macro_keyword_score_caps_after_two_hits(self) -> None:
        concise = _news("Fed warns on inflation")
        verbose = _news("Fed warns on inflation as ECB, eurozone PMI and HICP add pressure")

        concise_score = _score_candidate(CandidateNewsItem(concise, frozenset({"macro"})), "macro", include_freshness=False)
        verbose_score = _score_candidate(CandidateNewsItem(verbose, frozenset({"macro"})), "macro", include_freshness=False)

        self.assertEqual(concise_score, verbose_score)

    def test_stock_keyword_score_caps_after_two_hits(self) -> None:
        concise = _news("Tesla merger lawsuit")
        verbose = _news("Tesla merger lawsuit antitrust recall plant")

        concise_score = _score_candidate(CandidateNewsItem(concise, frozenset({"stock"})), "stock", include_freshness=False)
        verbose_score = _score_candidate(CandidateNewsItem(verbose, frozenset({"stock"})), "stock", include_freshness=False)

        self.assertEqual(concise_score, verbose_score)


if __name__ == "__main__":
    unittest.main()
