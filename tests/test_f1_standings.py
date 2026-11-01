from __future__ import annotations

import unittest

from market_digest_bot.f1_standings import (
    parse_constructor_standings,
    parse_driver_standings,
    parse_qualifying_results,
    parse_race_results,
    parse_sprint_results,
)

DRIVERS_FIXTURE = {
    "MRData": {
        "StandingsTable": {
            "StandingsLists": [{
                "DriverStandings": [
                    {
                        "position": "1", "points": "125", "wins": "4",
                        "Driver": {"givenName": "Max", "familyName": "Verstappen", "code": "VER"},
                        "Constructors": [{"name": "Red Bull"}],
                    },
                    {
                        "position": "2", "points": "98", "wins": "1",
                        "Driver": {"givenName": "Lando", "familyName": "Norris", "code": "NOR"},
                        "Constructors": [{"name": "McLaren"}],
                    },
                ]
            }]
        }
    }
}

CONSTRUCTORS_FIXTURE = {
    "MRData": {
        "StandingsTable": {
            "StandingsLists": [{
                "ConstructorStandings": [
                    {"position": "1", "points": "215", "wins": "4", "Constructor": {"name": "Red Bull"}},
                    {"position": "2", "points": "180", "wins": "2", "Constructor": {"name": "McLaren"}},
                ]
            }]
        }
    }
}

RACE_FIXTURE = {
    "MRData": {
        "RaceTable": {
            "Races": [{
                "Results": [
                    {
                        "position": "1", "status": "Finished",
                        "Driver": {"givenName": "Max", "familyName": "Verstappen", "code": "VER"},
                        "Constructor": {"name": "Red Bull"},
                        "Time": {"time": "1:32:45.678"},
                        "FastestLap": {"Time": {"time": "1:18.234"}},
                    },
                    {
                        "position": "2", "status": "Finished",
                        "Driver": {"givenName": "Lando", "familyName": "Norris", "code": "NOR"},
                        "Constructor": {"name": "McLaren"},
                        "Time": {"time": "+3.245"},
                    },
                    {
                        "position": "20", "status": "Retired",
                        "Driver": {"givenName": "Lance", "familyName": "Stroll", "code": "STR"},
                        "Constructor": {"name": "Aston Martin"},
                    },
                ]
            }]
        }
    }
}

QUALI_FIXTURE = {
    "MRData": {
        "RaceTable": {
            "Races": [{
                "QualifyingResults": [
                    {
                        "position": "1",
                        "Driver": {"givenName": "Max", "familyName": "Verstappen", "code": "VER"},
                        "Constructor": {"name": "Red Bull"},
                        "Q1": "1:18.500", "Q2": "1:17.900", "Q3": "1:17.234",
                    },
                    {
                        "position": "2",
                        "Driver": {"givenName": "Lando", "familyName": "Norris", "code": "NOR"},
                        "Constructor": {"name": "McLaren"},
                        "Q1": "1:18.900", "Q2": "1:18.100", "Q3": "1:17.345",
                    },
                ]
            }]
        }
    }
}

SPRINT_FIXTURE = {
    "MRData": {
        "RaceTable": {
            "Races": [{
                "SprintResults": [
                    {
                        "position": "1", "status": "Finished",
                        "Driver": {"givenName": "Max", "familyName": "Verstappen", "code": "VER"},
                        "Constructor": {"name": "Red Bull"},
                        "Time": {"time": "32:14.567"},
                    },
                ]
            }]
        }
    }
}


class StandingsParserTests(unittest.TestCase):
    def test_parse_driver_standings(self) -> None:
        items = parse_driver_standings(DRIVERS_FIXTURE)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].code, "VER")
        self.assertEqual(items[0].points, 125.0)
        self.assertEqual(items[0].constructor_name, "Red Bull")
        self.assertEqual(items[0].wins, 4)

    def test_parse_constructor_standings(self) -> None:
        items = parse_constructor_standings(CONSTRUCTORS_FIXTURE)
        self.assertEqual(items[0].constructor_name, "Red Bull")
        self.assertEqual(items[0].points, 215.0)

    def test_parse_race_results(self) -> None:
        items = parse_race_results(RACE_FIXTURE)
        self.assertEqual(items[0].time_text, "1:32:45.678")
        self.assertEqual(items[0].best_lap_text, "1:18.234")
        self.assertEqual(items[1].time_text, "+3.245")
        self.assertEqual(items[2].time_text, "Retired")  # DNF -> status text

    def test_parse_qualifying_results_picks_best_q(self) -> None:
        items = parse_qualifying_results(QUALI_FIXTURE)
        self.assertEqual(items[0].q3, "1:17.234")
        self.assertEqual(items[0].best_lap_text, "1:17.234")

    def test_parse_sprint_results(self) -> None:
        items = parse_sprint_results(SPRINT_FIXTURE)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].code, "VER")
        self.assertEqual(items[0].time_text, "32:14.567")


if __name__ == "__main__":
    unittest.main()
