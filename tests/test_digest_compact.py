from __future__ import annotations

import unittest
from datetime import date, datetime

from market_digest_bot.digest import build_digest_messages, format_model_context, resolve_digest_mode
from market_digest_bot.models import (
    DigestData,
    IndexSnapshot,
    Mover,
    NewsItem,
    Portfolio,
    PortfolioPosition,
    ReturnEstimate,
)


def _populated_digest() -> DigestData:
    return DigestData(
        generated_at=datetime(2026, 5, 4, 21, 55, 0),
        target_date=date(2026, 5, 4),
        overview="Markets drifted lower on rate fears.",
        macro_news=[
            NewsItem(
                title="CPI prints hotter than expected",
                summary="",
                source="Reuters",
                url="https://example.com/cpi",
                published_at=None,
            )
        ],
        news=[
            NewsItem(
                title="Apple guidance disappoints",
                summary="",
                source="Bloomberg",
                url="https://example.com/aapl",
                published_at=None,
                symbol="AAPL",
            )
        ],
        crypto_news=[
            NewsItem(
                title="Bitcoin tests support",
                summary="",
                source="CoinDesk",
                url="https://example.com/btc",
                published_at=None,
            )
        ],
        indexes=[
            IndexSnapshot(label="S&P 500", symbol="^GSPC", value=5200.12, change_percent=-0.45),
            IndexSnapshot(label="Nasdaq", symbol="^IXIC", value=16400.55, change_percent=-0.78),
        ],
        gainers=[
            Mover(symbol="NVDA", name="NVIDIA", change_percent=4.1, price=950.0),
        ],
        losers=[
            Mover(symbol="TSLA", name="Tesla", change_percent=-3.7, price=170.0),
        ],
        errors=["Macro feed degraded."],
        recommendation=Portfolio(
            reviewed_on=date(2026, 5, 4),
            summary="Defensive tilt warranted.",
            manager_styles=["Ray Dalio"],
            confidence="high",
            positions=[
                PortfolioPosition(
                    action="Buy",
                    ticker="GLD",
                    name="SPDR Gold Shares",
                    thesis="Inflation hedge.",
                    first_recommended=date(2026, 5, 1),
                    entry_price=200.0,
                    returns={h: ReturnEstimate(base=5, low=-10, high=20) for h in ("y1", "y5", "y10")},
                    last_changed=date(2026, 5, 1),
                    current_price=210.0,
                )
            ],
        ),
    )


class DigestCompactModeTests(unittest.TestCase):
    def test_compact_mode_includes_only_header_indexes_movers_sk(self) -> None:
        data = _populated_digest()
        messages = build_digest_messages(
            data,
            language="sk",
            digest_mode="compact",
        )
        joined = "\n".join(messages)

        self.assertIn("[04-05-2026]", joined)
        self.assertIn("Indexy", joined)
        self.assertIn("Najväčšie rasty", joined)
        self.assertIn("Najväčšie poklesy", joined)
        self.assertIn("NVDA", joined)
        self.assertIn("TSLA", joined)

        self.assertNotIn("Prehľad", joined)
        self.assertNotIn("Makro / Ekonomika", joined)
        self.assertNotIn("Akciové správy", joined)
        self.assertNotIn("Krypto správy", joined)
        self.assertNotIn("Odporúčanie", joined)
        self.assertNotIn("Poznámky k zdrojom", joined)
        self.assertNotIn("Defensive tilt warranted.", joined)
        self.assertNotIn("Markets drifted lower", joined)

    def test_full_mode_default_unchanged_sk(self) -> None:
        data = _populated_digest()
        messages = build_digest_messages(data, language="sk")
        joined = "\n".join(messages)

        self.assertIn("[04-05-2026]", joined)
        self.assertIn("Prehľad", joined)
        self.assertIn("Makro / Ekonomika", joined)
        self.assertIn("Akciové správy", joined)
        self.assertIn("Krypto správy", joined)
        self.assertIn("Indexy", joined)
        self.assertIn("Najväčšie rasty", joined)
        self.assertIn("Najväčšie poklesy", joined)
        self.assertIn("Odporúčanie", joined)
        self.assertIn("Poznámky k zdrojom", joined)


class ResolveDigestModeTests(unittest.TestCase):
    def test_first_of_two_slots_is_full(self) -> None:
        self.assertEqual(resolve_digest_mode("15:35", ["15:35", "21:55"]), "full")

    def test_second_of_two_slots_is_compact(self) -> None:
        self.assertEqual(resolve_digest_mode("21:55", ["15:35", "21:55"]), "compact")

    def test_unsorted_post_times_still_resolves_by_chronological_order(self) -> None:
        self.assertEqual(resolve_digest_mode("15:35", ["21:55", "15:35"]), "full")
        self.assertEqual(resolve_digest_mode("21:55", ["21:55", "15:35"]), "compact")

    def test_single_slot_is_full(self) -> None:
        self.assertEqual(resolve_digest_mode("15:35", ["15:35"]), "full")

    def test_missing_slot_is_full(self) -> None:
        self.assertEqual(resolve_digest_mode(None, ["15:35", "21:55"]), "full")

    def test_third_slot_is_compact(self) -> None:
        self.assertEqual(
            resolve_digest_mode("23:00", ["15:35", "21:55", "23:00"]),
            "compact",
        )

    def test_sunday_evening_forced_full(self) -> None:
        self.assertEqual(
            resolve_digest_mode("21:55", ["08:30", "21:55"], weekday=6),
            "full",
        )

    def test_weekday_evening_still_compact(self) -> None:
        self.assertEqual(
            resolve_digest_mode("21:55", ["08:30", "21:55"], weekday=2),
            "compact",
        )

    def test_single_slot_sunday_full(self) -> None:
        self.assertEqual(
            resolve_digest_mode("08:30", ["08:30"], weekday=6),
            "full",
        )


if __name__ == "__main__":
    unittest.main()


class TestModelContext(unittest.TestCase):
    """The grounding block fed to chat and proactive prompts.

    Both used to receive digest_text=None, so the model wrote market opinions
    with no market data at all.
    """

    def test_includes_index_and_mover_figures(self) -> None:
        block = format_model_context(_populated_digest(), timezone_key="Europe/Budapest")

        self.assertIn("[Indexes]", block)
        self.assertIn("[Top gainers]", block)
        self.assertIn("[Top losers]", block)

    def test_states_an_explicit_as_of_timestamp(self) -> None:
        """Without this the model presents an hours-old snapshot as live."""
        block = format_model_context(_populated_digest(), timezone_key="Europe/Budapest")

        self.assertIn("2026-05-04 21:55 UTC", block)
        self.assertIn("Europe/Budapest", block)

    def test_instructs_the_model_not_to_invent_figures(self) -> None:
        block = format_model_context(_populated_digest(), timezone_key="Europe/Budapest")

        self.assertIn("Do not invent others", block)

    def test_handles_an_empty_digest_without_crashing(self) -> None:
        empty = DigestData(generated_at=datetime(2026, 5, 4, 21, 55, 0), target_date=date(2026, 5, 4))
        block = format_model_context(empty, timezone_key="UTC")

        self.assertIn("(none available)", block)
        self.assertIn("--- END MARKET DATA ---", block)
