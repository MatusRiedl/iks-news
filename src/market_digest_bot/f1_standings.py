"""Jolpica-F1 client for standings, qualifying/sprint/race classifications."""
from __future__ import annotations

import logging
import time
from typing import Literal

import httpx

from .models import ConstructorStanding, DriverStanding, SessionResult

LOGGER = logging.getLogger("market_digest_bot")

JOLPICA_BASE = "https://api.jolpi.ca/ergast/f1"
HTTP_TIMEOUT = 15.0
TTL_SECONDS = 600  # 10 minutes

_cache: dict[str, tuple[float, object]] = {}


async def fetch_driver_standings(season: int) -> list[DriverStanding]:
    key = f"driver:{season}"
    cached = _get_cached(key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    payload = await _get_json(f"{JOLPICA_BASE}/{season}/driverstandings.json?limit=30")
    items = parse_driver_standings(payload)
    _set_cached(key, items)
    return items


async def fetch_constructor_standings(season: int) -> list[ConstructorStanding]:
    key = f"constructor:{season}"
    cached = _get_cached(key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    payload = await _get_json(f"{JOLPICA_BASE}/{season}/constructorstandings.json?limit=30")
    items = parse_constructor_standings(payload)
    _set_cached(key, items)
    return items


async def fetch_session_results(
    season: int,
    round_num: int,
    session: Literal["results", "qualifying", "sprint"],
) -> list[SessionResult]:
    """session='results' for race results."""
    key = f"session:{season}:{round_num}:{session}"
    cached = _get_cached(key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    payload = await _get_json(f"{JOLPICA_BASE}/{season}/{round_num}/{session}.json?limit=50")
    if session == "qualifying":
        items = parse_qualifying_results(payload)
    elif session == "sprint":
        items = parse_sprint_results(payload)
    else:
        items = parse_race_results(payload)
    _set_cached(key, items)
    return items


async def has_round_results(season: int, round_num: int) -> bool:
    """Return True once Jolpica has race results for the given round.

    Used to gate the post-race standings retry."""
    try:
        results = await fetch_session_results(season, round_num, "results")
    except httpx.HTTPError:
        return False
    return bool(results)


def invalidate_round_cache(season: int, round_num: int) -> None:
    """Drop cached results for a round so the retry loop can see fresh data."""
    keys_to_drop = [k for k in _cache if k.startswith(f"session:{season}:{round_num}:") or k.startswith("driver:") or k.startswith("constructor:")]
    for k in keys_to_drop:
        _cache.pop(k, None)


# ---- parsers (public for tests) ----

def parse_driver_standings(payload: dict) -> list[DriverStanding]:
    lists = (
        payload.get("MRData", {})
        .get("StandingsTable", {})
        .get("StandingsLists", [])
    )
    if not lists:
        return []
    entries = lists[0].get("DriverStandings", [])
    out: list[DriverStanding] = []
    for entry in entries:
        driver = entry.get("Driver", {})
        constructors = entry.get("Constructors", [])
        constructor_name = constructors[0].get("name", "") if constructors else ""
        try:
            position = int(entry.get("position", 0))
        except (TypeError, ValueError):
            position = 0
        try:
            points = float(entry.get("points", 0))
        except (TypeError, ValueError):
            points = 0.0
        try:
            wins = int(entry.get("wins", 0))
        except (TypeError, ValueError):
            wins = 0
        code = driver.get("code") or _code_from_name(driver.get("familyName", ""))
        name = f"{driver.get('givenName', '')} {driver.get('familyName', '')}".strip()
        out.append(
            DriverStanding(
                position=position,
                code=code,
                driver_name=name,
                constructor_name=constructor_name,
                points=points,
                wins=wins,
            )
        )
    return out


def parse_constructor_standings(payload: dict) -> list[ConstructorStanding]:
    lists = (
        payload.get("MRData", {})
        .get("StandingsTable", {})
        .get("StandingsLists", [])
    )
    if not lists:
        return []
    entries = lists[0].get("ConstructorStandings", [])
    out: list[ConstructorStanding] = []
    for entry in entries:
        constructor = entry.get("Constructor", {})
        try:
            position = int(entry.get("position", 0))
        except (TypeError, ValueError):
            position = 0
        try:
            points = float(entry.get("points", 0))
        except (TypeError, ValueError):
            points = 0.0
        try:
            wins = int(entry.get("wins", 0))
        except (TypeError, ValueError):
            wins = 0
        out.append(
            ConstructorStanding(
                position=position,
                constructor_name=constructor.get("name", ""),
                points=points,
                wins=wins,
            )
        )
    return out


def parse_race_results(payload: dict) -> list[SessionResult]:
    races = payload.get("MRData", {}).get("RaceTable", {}).get("Races", [])
    if not races:
        return []
    results = races[0].get("Results", [])
    out: list[SessionResult] = []
    for entry in results:
        driver = entry.get("Driver", {})
        constructor = entry.get("Constructor", {})
        pos = _safe_int(entry.get("position"))
        status = entry.get("status", "")
        time_obj = entry.get("Time")
        fastest_lap = entry.get("FastestLap")
        if time_obj and time_obj.get("time"):
            time_text = time_obj["time"]
        elif status and status != "Finished":
            time_text = status
        else:
            time_text = None
        best_lap_text = None
        if fastest_lap and fastest_lap.get("Time", {}).get("time"):
            best_lap_text = fastest_lap["Time"]["time"]
        out.append(
            SessionResult(
                position=pos or 0,
                code=driver.get("code") or _code_from_name(driver.get("familyName", "")),
                driver_name=f"{driver.get('givenName', '')} {driver.get('familyName', '')}".strip(),
                constructor_name=constructor.get("name", ""),
                time_text=time_text,
                best_lap_text=best_lap_text,
            )
        )
    return out


def parse_sprint_results(payload: dict) -> list[SessionResult]:
    races = payload.get("MRData", {}).get("RaceTable", {}).get("Races", [])
    if not races:
        return []
    # Jolpica uses "SprintResults" for sprint race classification
    results = races[0].get("SprintResults") or races[0].get("Results", [])
    out: list[SessionResult] = []
    for entry in results:
        driver = entry.get("Driver", {})
        constructor = entry.get("Constructor", {})
        pos = _safe_int(entry.get("position"))
        status = entry.get("status", "")
        time_obj = entry.get("Time")
        if time_obj and time_obj.get("time"):
            time_text = time_obj["time"]
        elif status and status != "Finished":
            time_text = status
        else:
            time_text = None
        out.append(
            SessionResult(
                position=pos or 0,
                code=driver.get("code") or _code_from_name(driver.get("familyName", "")),
                driver_name=f"{driver.get('givenName', '')} {driver.get('familyName', '')}".strip(),
                constructor_name=constructor.get("name", ""),
                time_text=time_text,
                best_lap_text=None,
            )
        )
    return out


def parse_qualifying_results(payload: dict) -> list[SessionResult]:
    races = payload.get("MRData", {}).get("RaceTable", {}).get("Races", [])
    if not races:
        return []
    results = races[0].get("QualifyingResults", [])
    out: list[SessionResult] = []
    for entry in results:
        driver = entry.get("Driver", {})
        constructor = entry.get("Constructor", {})
        pos = _safe_int(entry.get("position"))
        q1 = entry.get("Q1") or None
        q2 = entry.get("Q2") or None
        q3 = entry.get("Q3") or None
        # best lap = last available Q time
        best = q3 or q2 or q1
        out.append(
            SessionResult(
                position=pos or 0,
                code=driver.get("code") or _code_from_name(driver.get("familyName", "")),
                driver_name=f"{driver.get('givenName', '')} {driver.get('familyName', '')}".strip(),
                constructor_name=constructor.get("name", ""),
                time_text=None,
                best_lap_text=best,
                q1=q1,
                q2=q2,
                q3=q3,
            )
        )
    return out


# ---- internals ----

async def _get_json(url: str) -> dict:
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        response = await client.get(url, headers={"User-Agent": "market-digest-bot"})
        response.raise_for_status()
        return response.json()


def _get_cached(key: str):
    entry = _cache.get(key)
    if entry is None:
        return None
    ts, value = entry
    if time.monotonic() - ts > TTL_SECONDS:
        _cache.pop(key, None)
        return None
    return value


def _set_cached(key: str, value: object) -> None:
    _cache[key] = (time.monotonic(), value)


def _safe_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _code_from_name(family_name: str) -> str:
    return family_name[:3].upper() if family_name else "---"
