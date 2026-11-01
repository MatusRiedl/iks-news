from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from market_digest_bot.f1_runner import list_events
from market_digest_bot.models import RaceWeekend


def _standard_weekend() -> RaceWeekend:
    return RaceWeekend(
        season=2026, round=1, race_name="Australian GP",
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


def _sprint_weekend() -> RaceWeekend:
    return RaceWeekend(
        season=2026, round=6, race_name="Miami GP",
        circuit_name="Miami", locality="Miami", country="USA",
        is_sprint=True,
        sessions={
            "fp1":    datetime(2026, 5, 1, 16, 30, tzinfo=UTC),
            "sq":     datetime(2026, 5, 1, 20, 30, tzinfo=UTC),
            "sprint": datetime(2026, 5, 2, 16, 0, tzinfo=UTC),
            "quali":  datetime(2026, 5, 2, 20, 0, tzinfo=UTC),
            "race":   datetime(2026, 5, 3, 19, 30, tzinfo=UTC),
        },
    )


class F1EventListTests(unittest.TestCase):
    def test_standard_weekend_events_cover_preview_and_all_sessions(self) -> None:
        events = list_events(_standard_weekend())
        keys = [e.key for e in events]
        self.assertIn("preview", keys)
        self.assertIn("post_fp1", keys)
        self.assertIn("post_fp2", keys)
        self.assertIn("post_fp3", keys)
        self.assertIn("pre_quali", keys)
        self.assertIn("post_quali", keys)
        self.assertIn("post_race", keys)
        self.assertIn("post_race_standings", keys)
        self.assertNotIn("post_sq", keys)
        self.assertNotIn("post_sprint", keys)
        # sorted by fire time
        times = [e.fire_time for e in events]
        self.assertEqual(times, sorted(times))

    def test_preview_fires_24h_before_fp1(self) -> None:
        weekend = _standard_weekend()
        events = list_events(weekend)
        preview = next(e for e in events if e.key == "preview")
        self.assertEqual(weekend.sessions["fp1"] - preview.fire_time, timedelta(hours=24))

    def test_post_fp1_fires_30min_after_fp1_end(self) -> None:
        weekend = _standard_weekend()
        events = list_events(weekend)
        post_fp1 = next(e for e in events if e.key == "post_fp1")
        # FP1 nominal duration is 60min; post fires at end + 30min => start + 90min
        self.assertEqual(post_fp1.fire_time - weekend.sessions["fp1"], timedelta(minutes=90))

    def test_pre_quali_fires_1h_before_quali(self) -> None:
        weekend = _standard_weekend()
        events = list_events(weekend)
        pre_quali = next(e for e in events if e.key == "pre_quali")
        self.assertEqual(weekend.sessions["quali"] - pre_quali.fire_time, timedelta(hours=1))

    def test_race_standings_fires_90min_after_race_end(self) -> None:
        weekend = _standard_weekend()
        events = list_events(weekend)
        # race nominal duration = 2h30m; +90min post-end means +4h from race start
        race_standings = next(e for e in events if e.key == "post_race_standings")
        self.assertEqual(race_standings.fire_time - weekend.sessions["race"], timedelta(hours=4))

    def test_sprint_weekend_adds_sq_and_sprint_events(self) -> None:
        events = list_events(_sprint_weekend())
        keys = [e.key for e in events]
        self.assertIn("pre_sq", keys)
        self.assertIn("post_sq", keys)
        self.assertIn("post_sprint", keys)


if __name__ == "__main__":
    unittest.main()
