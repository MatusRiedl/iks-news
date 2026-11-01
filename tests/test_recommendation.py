from __future__ import annotations

import unittest
from datetime import date, datetime

from market_digest_bot.digest import build_digest_messages, format_model_context
from market_digest_bot.models import (
    ClosedPosition,
    CryptoTrendSnapshot,
    DigestData,
    Mover,
    NewsItem,
    Portfolio,
    PortfolioChange,
    PortfolioPosition,
    PortfolioReview,
    RecommendationContext,
    ReturnEstimate,
)
from market_digest_bot.news_fetcher import (
    _calculate_trailing_change_percent,
    _finalize_recommendation_context,
    _rank_single_category_news,
)

TODAY = date(2026, 3, 31)


def _news(title: str, *, summary: str = "") -> NewsItem:
    return NewsItem(
        title=title,
        summary=summary,
        source="Test Source",
        url="https://example.com",
        published_at=None,
    )


def _digest(*, recommendation: Portfolio | None = None) -> DigestData:
    return DigestData(
        generated_at=datetime(2026, 3, 31, 12, 0, 0),
        target_date=TODAY,
        overview="Short overview.",
        macro_news=[_news("Macro item")],
        news=[_news("Stock item")],
        gainers=[
            Mover(symbol="AAPL", name="Apple Inc.", change_percent=3.5, price=180.0),
        ],
        losers=[
            Mover(symbol="TSLA", name="Tesla Inc.", change_percent=-4.2, price=170.0),
        ],
        recommendation=recommendation,
    )


def _returns(base: float, low: float, high: float) -> dict[str, ReturnEstimate]:
    return {
        "y1": ReturnEstimate(base=base, low=low, high=high),
        "y5": ReturnEstimate(base=base * 5, low=low * 2, high=high * 5),
        "y10": ReturnEstimate(base=base * 10, low=low * 2, high=high * 10),
    }


def _sample_portfolio(*, reviewed_on: date = TODAY, confidence: str = "high") -> Portfolio:
    return Portfolio(
        reviewed_on=reviewed_on,
        summary="Own global quality and real assets for the next five years.",
        manager_styles=["Warren Buffett", "Howard Marks"],
        confidence=confidence,
        positions=[
            PortfolioPosition(
                action="Buy",
                ticker="VT",
                name="Vanguard Total World",
                thesis="Broad global equity compounds with the world economy.",
                first_recommended=date(2026, 3, 1),
                entry_price=100.0,
                returns=_returns(7, -15, 22),
                last_changed=date(2026, 3, 1),
                current_price=104.2,
            ),
            PortfolioPosition(
                action="Avoid",
                ticker="TSLA",
                name="Tesla",
                thesis="Valuation already prices in flawless execution.",
                first_recommended=date(2026, 3, 31),
                entry_price=170.0,
                returns=_returns(-2, -40, 30),
                last_changed=date(2026, 3, 31),
                change_reason="Margins keep shrinking.",
                current_price=None,
            ),
        ],
        closed=[
            ClosedPosition(
                action="Buy",
                ticker="QQQ",
                name="Invesco QQQ",
                first_recommended=date(2026, 1, 5),
                entry_price=400.0,
                closed_on=date(2026, 3, 31),
                exit_price=420.0,
                reason="Concentration risk.",
            )
        ],
        reviews=[
            PortfolioReview(
                reviewed_on=date(2026, 1, 5),
                summary="First build.",
                changes=[PortfolioChange("added", "QQQ", "Buy", "First build.")],
            ),
            PortfolioReview(
                reviewed_on=reviewed_on,
                summary="Swapped QQQ for an Avoid call on TSLA.",
                changes=[
                    PortfolioChange("added", "TSLA", "Avoid", "Margins keep shrinking."),
                    PortfolioChange("removed", "QQQ", "Buy", "Concentration risk."),
                ],
            )
        ],
    )


class RecommendationFormatterTests(unittest.TestCase):
    def test_recommendation_appears_after_losers_en(self) -> None:
        rendered = "\n".join(build_digest_messages(_digest(recommendation=_sample_portfolio()), language="en"))

        losers_pos = rendered.find("Top Losers")
        rec_pos = rendered.find("Recommendation (5-year horizon)")
        self.assertGreater(losers_pos, -1)
        self.assertGreater(rec_pos, losers_pos)

    def test_recommendation_absent_when_none(self) -> None:
        rendered = "\n".join(build_digest_messages(_digest(recommendation=None), language="en"))

        self.assertNotIn("Recommendation", rendered)
        self.assertNotIn("Inspired by", rendered)
        self.assertNotIn("Not investment advice", rendered)

    def test_recommendation_renders_en(self) -> None:
        rendered = "\n".join(build_digest_messages(_digest(recommendation=_sample_portfolio()), language="en"))

        self.assertIn("**Recommendation (5-year horizon)** · reviewed 31.03.2026\n- **Buy**", rendered)
        self.assertIn(
            "- **Buy** `VT` *Vanguard Total World* · 1Y +7%, 5Y +35%, 10Y +70% · since 01.03.2026: **+4.2%**",
            rendered,
        )
        # A pick added today has no track record yet, so the line stops at the estimates.
        self.assertIn("- **Avoid** `TSLA` *Tesla* · 1Y -2%, 5Y -10%, 10Y -20%\n", rendered)
        self.assertTrue(rendered.rstrip().endswith("Closed: `QQQ` Buy 05.01.2026–31.03.2026: +5.0%"))
        for ballast in ("Own global quality", "Confidence", "Inspired by", "Broad global equity", "(-15", "advice"):
            self.assertNotIn(ballast, rendered)

    def test_name_parentheses_are_dropped(self) -> None:
        portfolio = _sample_portfolio()
        portfolio.positions[0].name = "Svetové akcie (Vanguard Total World Stock ETF)"
        rendered = "\n".join(build_digest_messages(_digest(recommendation=portfolio), language="sk"))

        self.assertIn("`VT` *Svetové akcie* · 1R", rendered)

    def test_flat_pick_never_shows_negative_zero(self) -> None:
        portfolio = _sample_portfolio()
        portfolio.positions[0].current_price = 99.99
        rendered = "\n".join(build_digest_messages(_digest(recommendation=portfolio), language="en"))

        self.assertIn("since 01.03.2026: **+0.0%**", rendered)

    def test_recommendation_renders_sk(self) -> None:
        rendered = "\n".join(build_digest_messages(_digest(recommendation=_sample_portfolio()), language="sk"))

        self.assertIn("**Odporúčanie (5-ročný horizont)** · revízia 31.03.2026", rendered)
        self.assertIn("- **Kúpiť** `VT` *Vanguard Total World* · 1R +7%, 5R +35%, 10R +70% · od 01.03.2026: **+4.2%**", rendered)
        self.assertIn("- **Vyhnúť sa** `TSLA` *Tesla* · 1R -2%, 5R -10%, 10R -20%", rendered)
        self.assertTrue(rendered.rstrip().endswith("Uzavreté: `QQQ` Kúpiť 05.01.2026–31.03.2026: +5.0%"))
        for ballast in ("Miera istoty", "Inšpirované", "poradenstvo"):
            self.assertNotIn(ballast, rendered)

    def test_changes_line_shown_only_on_review_day(self) -> None:
        today = "\n".join(build_digest_messages(_digest(recommendation=_sample_portfolio()), language="en"))
        stale = "\n".join(
            build_digest_messages(_digest(recommendation=_sample_portfolio(reviewed_on=date(2026, 3, 30))), language="en")
        )

        self.assertIn(
            "Changes: + **Avoid** `TSLA` - Margins keep shrinking.; − `QQQ` - Concentration risk.",
            today,
        )
        self.assertNotIn("Changes:", stale)
        self.assertIn("reviewed 30.03.2026", stale)

    def test_changes_line_hidden_on_first_review(self) -> None:
        """The first review adds every pick; listing them again only doubles the block."""
        portfolio = _sample_portfolio()
        portfolio.reviews = portfolio.reviews[-1:]
        rendered = "\n".join(build_digest_messages(_digest(recommendation=portfolio), language="en"))

        self.assertNotIn("Changes:", rendered)
        self.assertIn("- **Buy** `VT`", rendered)

    def test_action_change_renders_arrow(self) -> None:
        portfolio = _sample_portfolio()
        portfolio.reviews[-1].changes = [
            PortfolioChange("action_changed", "VT", "Reduce", "Valuations stretched.", previous_action="Buy")
        ]
        rendered = "\n".join(build_digest_messages(_digest(recommendation=portfolio), language="en"))

        self.assertIn("Changes: `VT` Buy → **Reduce** - Valuations stretched.", rendered)

    def test_empty_portfolio_renders_nothing(self) -> None:
        portfolio = _sample_portfolio()
        portfolio.positions = []
        rendered = "\n".join(build_digest_messages(_digest(recommendation=portfolio), language="en"))

        self.assertNotIn("Recommendation", rendered)

    def test_recommendation_within_chunk_limit(self) -> None:
        portfolio = _sample_portfolio()
        long_thesis = "Long thesis sentence. " * 30
        portfolio.positions = [
            PortfolioPosition(
                action="Buy",
                ticker=f"T{index}",
                name="Name",
                thesis=long_thesis,
                first_recommended=TODAY,
                entry_price=10.0,
                returns=_returns(7, -15, 22),
                last_changed=TODAY,
            )
            for index in range(6)
        ]
        for message in build_digest_messages(_digest(recommendation=portfolio), language="sk"):
            self.assertLessEqual(len(message), 1900)

    def test_existing_sections_unaffected_by_recommendation(self) -> None:
        msgs_with = "\n".join(build_digest_messages(_digest(recommendation=_sample_portfolio()), language="en"))
        msgs_without = "\n".join(build_digest_messages(_digest(recommendation=None), language="en"))

        for section in ("Overview", "Macro / Economics", "Stock News", "Top Gainers", "Top Losers"):
            self.assertIn(section, msgs_with)
            self.assertIn(section, msgs_without)

    def test_model_context_lists_positions(self) -> None:
        block = format_model_context(_digest(recommendation=_sample_portfolio()), timezone_key="Europe/Budapest")

        self.assertIn("[Bot's standing portfolio, 5-year horizon, reviewed 2026-03-31]", block)
        self.assertIn("- Buy VT (Vanguard Total World) since 2026-03-01, +4.2%", block)
        self.assertIn("y5 +35% (-30…+110)", block)
        self.assertIn("- Avoid TSLA (Tesla)", block)


class RecommendationContextTests(unittest.TestCase):
    def test_finalize_recommendation_context_excludes_selected_titles(self) -> None:
        duplicate = _news("Macro item")
        context = RecommendationContext(
            macro_lookback=[
                duplicate,
                _news("Fed minutes flag stronger inflation pressure"),
            ],
            crypto_trends=[
                CryptoTrendSnapshot(
                    label="Bitcoin",
                    symbol="BTC-USD",
                    current_price=70000.0,
                    change_7d_percent=4.5,
                    change_30d_percent=12.0,
                )
            ],
        )

        finalized = _finalize_recommendation_context(context, selected_news=[duplicate])

        self.assertEqual(len(finalized.macro_lookback), 1)
        self.assertEqual(finalized.macro_lookback[0].title, "Fed minutes flag stronger inflation pressure")
        self.assertEqual(finalized.crypto_trends[0].symbol, "BTC-USD")

    def test_lookback_ranking_ignores_freshness_bias(self) -> None:
        older_high_signal = NewsItem(
            title="Bitcoin ETF inflows jump as exchange hack rattles altcoins",
            summary="ETF demand and exchange risk are dominating crypto positioning.",
            source="CoinDesk",
            url="https://example.com/older",
            published_at=datetime(2026, 3, 25, 12, 0, 0),
        )
        newer_weaker_signal = NewsItem(
            title="Bitcoin traders stay cautious ahead of weekend",
            summary="Crypto investors await the next catalyst.",
            source="CoinDesk",
            url="https://example.com/newer",
            published_at=datetime(2026, 3, 31, 12, 0, 0),
        )

        ranked = _rank_single_category_news(
            [newer_weaker_signal, older_high_signal],
            category="crypto",
            include_freshness=False,
        )

        self.assertEqual(ranked[0].title, older_high_signal.title)

    def test_crypto_trailing_change_uses_available_30_day_baseline(self) -> None:
        closes = [float(value) for value in range(100, 130)]

        change_7d = _calculate_trailing_change_percent(130.0, closes, days=7)
        change_30d = _calculate_trailing_change_percent(130.0, closes, days=30)

        self.assertAlmostEqual(change_7d, ((130.0 - 122.0) / 122.0) * 100)
        self.assertAlmostEqual(change_30d, ((130.0 - 100.0) / 100.0) * 100)


if __name__ == "__main__":
    unittest.main()
