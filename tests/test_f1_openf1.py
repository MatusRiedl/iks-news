from __future__ import annotations

import unittest

from market_digest_bot.f1_openf1 import compute_top10


class OpenF1Tests(unittest.TestCase):
    def test_compute_top10_ranks_by_fastest_lap_and_computes_gap(self) -> None:
        drivers = [
            {"driver_number": 1, "name_acronym": "VER", "full_name": "Max Verstappen", "team_name": "Red Bull"},
            {"driver_number": 4, "name_acronym": "NOR", "full_name": "Lando Norris", "team_name": "McLaren"},
            {"driver_number": 16, "name_acronym": "LEC", "full_name": "Charles Leclerc", "team_name": "Ferrari"},
        ]
        laps = [
            # Verstappen: two laps, fastest 78.000
            {"driver_number": 1, "lap_duration": 79.5},
            {"driver_number": 1, "lap_duration": 78.000},
            {"driver_number": 1, "lap_duration": 0},                          # invalid
            {"driver_number": 1, "lap_duration": 77.0, "is_pit_out_lap": True},  # skipped
            # Norris
            {"driver_number": 4, "lap_duration": 78.123},
            # Leclerc
            {"driver_number": 16, "lap_duration": 78.456},
        ]
        results = compute_top10(laps, drivers)
        codes = [r.code for r in results]
        self.assertEqual(codes, ["VER", "NOR", "LEC"])
        self.assertEqual(results[0].position, 1)
        self.assertEqual(results[0].best_lap_text, "1:18.000")
        self.assertIsNone(results[0].gap_text)
        self.assertEqual(results[1].gap_text, "+0.123")
        self.assertEqual(results[2].gap_text, "+0.456")

    def test_compute_top10_with_empty_laps_returns_empty(self) -> None:
        self.assertEqual(compute_top10([], []), [])

    def test_compute_top10_caps_at_10(self) -> None:
        drivers = [{"driver_number": i, "name_acronym": f"D{i:02d}", "team_name": "T"} for i in range(15)]
        laps = [{"driver_number": i, "lap_duration": 80.0 + i} for i in range(15)]
        results = compute_top10(laps, drivers)
        self.assertEqual(len(results), 10)


if __name__ == "__main__":
    unittest.main()
