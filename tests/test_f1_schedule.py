from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from market_digest_bot.f1_schedule import (
    find_active_weekend,
    find_most_recent_weekend,
    find_next_weekend,
    parse_season_payload,
    session_end,
)

# Minimal Jolpica-shaped fixture (standard + sprint weekend)
FIXTURE = {
    "MRData": {
        "RaceTable": {
            "Races": [
                {
                    "round": "1",
                    "raceName": "Australian Grand Prix",
                    "Circuit": {
                        "circuitName": "Albert Park",
                        "Location": {"locality": "Melbourne", "country": "Australia"},
                    },
                    "date": "2026-03-08", "time": "05:00:00Z",
                    "FirstPractice":  {"date": "2026-03-06", "time": "02:30:00Z"},
                    "SecondPractice": {"date": "2026-03-06", "time": "06:00:00Z"},
                    "ThirdPractice":  {"date": "2026-03-07", "time": "02:30:00Z"},
                    "Qualifying":     {"date": "2026-03-07", "time": "06:00:00Z"},
                },
                {
                    "round": "6",
                    "raceName": "Miami Grand Prix",
                    "Circuit": {
                        "circuitName": "Miami International Autodrome",
                        "Location": {"locality": "Miami", "country": "USA"},
                    },
                    "date": "2026-05-03", "time": "19:30:00Z",
                    "FirstPractice":      {"date": "2026-05-01", "time": "16:30:00Z"},
                    "SprintQualifying":   {"date": "2026-05-01", "time": "20:30:00Z"},
                    "Sprint":             {"date": "2026-05-02", "time": "16:00:00Z"},
                    "Qualifying":         {"date": "2026-05-02", "time": "20:00:00Z"},
                },
            ]
        }
    }
}


class ScheduleParsingTests(unittest.TestCase):
    def test_parse_season_payload_returns_sorted_weekends(self) -> None:
        weekends = parse_season_payload(FIXTURE, 2026)
        self.assertEqual([w.round for w in weekends], [1, 6])
        self.assertEqual(weekends[0].race_name, "Australian Grand Prix")
        self.assertEqual(weekends[0].locality, "Melbourne")
        self.assertFalse(weekends[0].is_sprint)
        self.assertTrue(weekends[1].is_sprint)
        self.assertIn("fp1", weekends[0].sessions)
        self.assertIn("quali", weekends[0].sessions)
        self.assertIn("sq", weekends[1].sessions)
        self.assertIn("sprint", weekends[1].sessions)

    def test_session_end_uses_nominal_duration(self) -> None:
        weekends = parse_season_payload(FIXTURE, 2026)
        fp1 = weekends[0].sessions["fp1"]
        end = session_end(weekends[0], "fp1")
        self.assertEqual(end - fp1, timedelta(minutes=60))

    def test_find_active_weekend_inside_window(self) -> None:
        weekends = parse_season_payload(FIXTURE, 2026)
        during_melbourne = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)
        self.assertEqual(find_active_weekend(weekends, during_melbourne).round, 1)

    def test_find_active_weekend_returns_none_outside_window(self) -> None:
        weekends = parse_season_payload(FIXTURE, 2026)
        early = datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
        self.assertIsNone(find_active_weekend(weekends, early))

    def test_find_next_weekend(self) -> None:
        weekends = parse_season_payload(FIXTURE, 2026)
        between = datetime(2026, 4, 15, 0, 0, tzinfo=UTC)
        self.assertEqual(find_next_weekend(weekends, between).round, 6)

    def test_find_most_recent_weekend(self) -> None:
        weekends = parse_season_payload(FIXTURE, 2026)
        after_both = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
        self.assertEqual(find_most_recent_weekend(weekends, after_both).round, 6)


if __name__ == "__main__":
    unittest.main()
