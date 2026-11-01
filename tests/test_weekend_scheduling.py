from __future__ import annotations

import unittest

from market_digest_bot.bot import _filter_weekend_slots


class FilterWeekendSlotsTests(unittest.TestCase):
    def test_saturday_drops_all_slots(self) -> None:
        self.assertEqual(
            _filter_weekend_slots(5, ["08:30", "21:55"], ["08:30", "21:55"]),
            [],
        )

    def test_saturday_drops_morning_only(self) -> None:
        self.assertEqual(
            _filter_weekend_slots(5, ["08:30", "21:55"], ["08:30"]),
            [],
        )

    def test_sunday_keeps_only_evening_slot(self) -> None:
        self.assertEqual(
            _filter_weekend_slots(6, ["08:30", "21:55"], ["08:30", "21:55"]),
            ["21:55"],
        )

    def test_sunday_drops_morning_when_only_morning_due(self) -> None:
        self.assertEqual(
            _filter_weekend_slots(6, ["08:30", "21:55"], ["08:30"]),
            [],
        )

    def test_sunday_single_slot_fires(self) -> None:
        self.assertEqual(
            _filter_weekend_slots(6, ["08:30"], ["08:30"]),
            ["08:30"],
        )

    def test_sunday_unsorted_post_times_picks_latest(self) -> None:
        self.assertEqual(
            _filter_weekend_slots(6, ["21:55", "08:30"], ["08:30", "21:55"]),
            ["21:55"],
        )

    def test_sunday_empty_post_times_returns_empty(self) -> None:
        self.assertEqual(_filter_weekend_slots(6, [], []), [])

    def test_weekday_passes_through_unchanged(self) -> None:
        for weekday in range(5):
            with self.subTest(weekday=weekday):
                self.assertEqual(
                    _filter_weekend_slots(weekday, ["08:30", "21:55"], ["08:30", "21:55"]),
                    ["08:30", "21:55"],
                )


if __name__ == "__main__":
    unittest.main()
