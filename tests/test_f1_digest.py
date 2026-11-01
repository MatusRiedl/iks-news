from __future__ import annotations

import unittest
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from market_digest_bot.f1_digest import (
    build_post_race_standings,
    build_pre_quali_news,
    build_session_summary_classification,
    build_session_summary_practice,
    build_weekly_preview,
)
from market_digest_bot.models import (
    ConstructorStanding,
    DriverStanding,
    NewsItem,
    PracticeResult,
    RaceWeekend,
    SessionResult,
)

TZ = ZoneInfo("Europe/Budapest")


def _weekend() -> RaceWeekend:
    return RaceWeekend(
        season=2026, round=1,
        race_name="Australian Grand Prix",
        circuit_name="Albert Park", locality="Melbourne", country="Australia",
        is_sprint=False,
        sessions={
            "fp1":   datetime(2026, 3, 6, 2, 30, tzinfo=UTC),
            "fp2":   datetime(2026, 3, 6, 6, 0, tzinfo=UTC),
            "fp3":   datetime(2026, 3, 7, 2, 30, tzinfo=UTC),
            "quali": datetime(2026, 3, 7, 6, 0, tzinfo=UTC),
            "race":  datetime(2026, 3, 8, 5, 0, tzinfo=UTC),
        },
    )


def _drivers() -> list[DriverStanding]:
    return [
        DriverStanding(i, f"D{i:02d}", f"Driver {i}", "Red Bull" if i == 1 else "McLaren", float(100 - i * 5), 4 if i == 1 else 0)
        for i in range(1, 11)
    ]


def _constructors() -> list[ConstructorStanding]:
    return [
        ConstructorStanding(1, "Red Bull", 215.0, 4),
        ConstructorStanding(2, "McLaren", 180.0, 2),
        ConstructorStanding(3, "Ferrari", 120.0, 0),
    ]


class F1DigestFormattingTests(unittest.TestCase):
    def test_weekly_preview_contains_sections_and_schedule(self) -> None:
        news = [NewsItem(title="Verstappen pole", summary="", source="Autosport", url="http://x", published_at=None)]
        msg = build_weekly_preview(
            weekend=_weekend(),
            news_items=news,
            drivers=_drivers(),
            constructors=_constructors(),
            display_tz=TZ,
        )
        self.assertIn("Australian Grand Prix", msg)
        self.assertIn("Prelomové správy", msg)
        self.assertIn("Poradie jazdcov", msg)
        self.assertIn("Poradie tímov", msg)
        self.assertIn("Program víkendu", msg)
        # schedule should mention Slovak weekday abbreviations
        self.assertTrue(any(lbl in msg for lbl in ("Pia", "Sob", "Ned")))
        self.assertLess(len(msg), 1900)

    def test_session_summary_practice_formats_top10(self) -> None:
        results = [
            PracticeResult(1, "VER", "Max Verstappen", "Red Bull", "1:18.234", None),
            PracticeResult(2, "NOR", "Lando Norris", "McLaren", "1:18.400", "+0.166"),
        ]
        msg = build_session_summary_practice(weekend=_weekend(), session_key="fp1", results=results)
        self.assertIn("FP1", msg)
        self.assertIn("VER", msg)
        self.assertIn("1:18.234", msg)
        self.assertIn("+0.166", msg)

    def test_session_summary_classification_for_quali_uses_q3(self) -> None:
        results = [
            SessionResult(1, "VER", "Max Verstappen", "Red Bull", None, "1:17.234",
                          q1="1:18.5", q2="1:17.9", q3="1:17.234"),
        ]
        msg = build_session_summary_classification(weekend=_weekend(), session_key="quali", results=results)
        self.assertIn("Kvalifikácia", msg)
        self.assertIn("1:17.234", msg)

    def test_pre_quali_news_with_no_items_signals_calm(self) -> None:
        msg = build_pre_quali_news(weekend=_weekend(), session_key="quali", news_items=[])
        self.assertIn("pokojné", msg)

    def test_post_race_standings_includes_both_tables(self) -> None:
        msg = build_post_race_standings(weekend=_weekend(), drivers=_drivers(), constructors=_constructors())
        self.assertIn("Poradie jazdcov", msg)
        self.assertIn("Poradie tímov", msg)
        self.assertLess(len(msg), 1900)


if __name__ == "__main__":
    unittest.main()
