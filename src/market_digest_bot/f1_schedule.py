"""Jolpica-F1 schedule client.

Fetches the season calendar once per week and caches it to disk. Returns
RaceWeekend objects with tz-aware UTC session start times. Session end times
are estimated from published nominal durations — F1 doesn't expose end times.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from .models import RaceWeekend
from .storage import atomic_write_json

LOGGER = logging.getLogger("market_digest_bot")

JOLPICA_BASE = "https://api.jolpi.ca/ergast/f1"
CACHE_TTL = timedelta(days=7)
HTTP_TIMEOUT = 15.0

# nominal session durations (FIA regs) — used to compute end times for +30min triggers
SESSION_DURATIONS: dict[str, timedelta] = {
    "fp1": timedelta(minutes=60),
    "fp2": timedelta(minutes=60),
    "fp3": timedelta(minutes=60),
    "sq": timedelta(minutes=45),
    "sprint": timedelta(hours=1, minutes=10),   # race duration + margin
    "quali": timedelta(minutes=60),
    "race": timedelta(hours=2, minutes=30),     # typical race + safety-car buffer
}


class F1ScheduleClient:
    def __init__(self, cache_path: Path) -> None:
        self.cache_path = cache_path
        self._lock = asyncio.Lock()
        self._memory: dict[int, list[RaceWeekend]] = {}

    async def get_season(self, season: int, *, force_refresh: bool = False) -> list[RaceWeekend]:
        async with self._lock:
            if not force_refresh and season in self._memory:
                return self._memory[season]

            cached = self._read_cache(season)
            if not force_refresh and cached is not None:
                self._memory[season] = cached
                return cached

            try:
                weekends = await _fetch_season(season)
            except Exception as exc:
                LOGGER.warning("Jolpica schedule fetch failed for %s: %s", season, exc)
                stale = cached if cached is not None else self._read_cache(season, allow_stale=True)
                if stale is not None:
                    self._memory[season] = stale
                    return stale
                if season in self._memory:
                    return self._memory[season]
                raise

            if weekends:
                self._memory[season] = weekends
                self._write_cache(season, weekends)
            return weekends

    def _read_cache(self, season: int, *, allow_stale: bool = False) -> list[RaceWeekend] | None:
        if not self.cache_path.exists():
            return None
        try:
            raw = self.cache_path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        entry = data.get(str(season))
        if not entry:
            return None
        fetched_at_iso = entry.get("fetched_at")
        try:
            fetched_at = datetime.fromisoformat(fetched_at_iso) if fetched_at_iso else None
        except ValueError:
            fetched_at = None
        if not allow_stale and (fetched_at is None or datetime.now(UTC) - fetched_at > CACHE_TTL):
            return None
        try:
            return [_weekend_from_dict(item) for item in entry.get("weekends", [])]
        except (KeyError, ValueError):
            return None

    def _write_cache(self, season: int, weekends: list[RaceWeekend]) -> None:
        payload: dict[str, object] = {}
        if self.cache_path.exists():
            try:
                payload = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    payload = {}
            except (OSError, json.JSONDecodeError):
                payload = {}
        payload[str(season)] = {
            "fetched_at": datetime.now(UTC).isoformat(),
            "weekends": [_weekend_to_dict(w) for w in weekends],
        }
        atomic_write_json(self.cache_path, payload)


async def _fetch_season(season: int) -> list[RaceWeekend]:
    url = f"{JOLPICA_BASE}/{season}.json"
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        response = await client.get(url)
        response.raise_for_status()
        return parse_season_payload(response.json(), season)


def parse_season_payload(payload: dict, season: int) -> list[RaceWeekend]:
    """Public for testing. Accepts the raw Jolpica JSON response body."""
    races = (
        payload.get("MRData", {})
        .get("RaceTable", {})
        .get("Races", [])
    )
    weekends: list[RaceWeekend] = []
    for race in races:
        sessions = {}
        fp1 = _combine_dt(race.get("FirstPractice"))
        if fp1:
            sessions["fp1"] = fp1
        fp2 = _combine_dt(race.get("SecondPractice"))
        if fp2:
            sessions["fp2"] = fp2
        fp3 = _combine_dt(race.get("ThirdPractice"))
        if fp3:
            sessions["fp3"] = fp3
        sq = _combine_dt(race.get("SprintQualifying"))
        if sq:
            sessions["sq"] = sq
        sprint = _combine_dt(race.get("Sprint"))
        if sprint:
            sessions["sprint"] = sprint
        quali = _combine_dt(race.get("Qualifying"))
        if quali:
            sessions["quali"] = quali
        race_start = _combine_dt({"date": race.get("date"), "time": race.get("time")})
        if race_start:
            sessions["race"] = race_start

        circuit = race.get("Circuit", {})
        location = circuit.get("Location", {})
        try:
            round_num = int(race.get("round"))
        except (TypeError, ValueError):
            continue
        weekend = RaceWeekend(
            season=season,
            round=round_num,
            race_name=race.get("raceName", ""),
            circuit_name=circuit.get("circuitName", ""),
            locality=location.get("locality", ""),
            country=location.get("country", ""),
            is_sprint="sprint" in sessions or "sq" in sessions,
            sessions=sessions,
        )
        weekends.append(weekend)
    weekends.sort(key=lambda w: w.round)
    return weekends


def session_end(weekend: RaceWeekend, session_key: str) -> datetime | None:
    start = weekend.sessions.get(session_key)
    if start is None:
        return None
    return start + SESSION_DURATIONS.get(session_key, timedelta(hours=2))


def find_active_weekend(weekends: list[RaceWeekend], now: datetime) -> RaceWeekend | None:
    """Return the weekend whose window [FP1 - 26h, race_end + 4h] contains `now`."""
    for wkd in weekends:
        fp1 = wkd.sessions.get("fp1")
        race = wkd.sessions.get("race")
        if fp1 is None or race is None:
            continue
        window_start = fp1 - timedelta(hours=26)
        window_end = race + SESSION_DURATIONS["race"] + timedelta(hours=4)
        if window_start <= now <= window_end:
            return wkd
    return None


def find_next_weekend(weekends: list[RaceWeekend], now: datetime) -> RaceWeekend | None:
    upcoming = [w for w in weekends if w.sessions.get("fp1") and w.sessions["fp1"] >= now]
    if not upcoming:
        return None
    return min(upcoming, key=lambda w: w.sessions["fp1"])


def find_most_recent_weekend(weekends: list[RaceWeekend], now: datetime) -> RaceWeekend | None:
    past = [w for w in weekends if w.sessions.get("race") and w.sessions["race"] <= now]
    if not past:
        return None
    return max(past, key=lambda w: w.sessions["race"])


def _combine_dt(entry: dict | None) -> datetime | None:
    if not entry:
        return None
    d = entry.get("date")
    t = entry.get("time")
    if not d:
        return None
    if not t:
        # Jolpica occasionally lacks the `time` field for some sessions
        t = "00:00:00Z"
    # Jolpica uses "HH:MM:SSZ" — strip trailing Z and parse as UTC
    t_clean = t.rstrip("Z")
    try:
        dt = datetime.fromisoformat(f"{d}T{t_clean}")
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _weekend_to_dict(w: RaceWeekend) -> dict:
    return {
        "season": w.season,
        "round": w.round,
        "race_name": w.race_name,
        "circuit_name": w.circuit_name,
        "locality": w.locality,
        "country": w.country,
        "is_sprint": w.is_sprint,
        "sessions": {k: v.isoformat() for k, v in w.sessions.items()},
    }


def _weekend_from_dict(d: dict) -> RaceWeekend:
    sessions = {}
    for k, iso in d.get("sessions", {}).items():
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        sessions[k] = dt
    return RaceWeekend(
        season=int(d["season"]),
        round=int(d["round"]),
        race_name=d.get("race_name", ""),
        circuit_name=d.get("circuit_name", ""),
        locality=d.get("locality", ""),
        country=d.get("country", ""),
        is_sprint=bool(d.get("is_sprint", False)),
        sessions=sessions,
    )
