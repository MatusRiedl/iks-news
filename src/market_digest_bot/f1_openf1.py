"""OpenF1 client — used for FP1/FP2/FP3 top-10 and best lap times.

Jolpica does not expose practice-session results, so for those sessions we
pull raw lap data from OpenF1 and compute each driver's fastest lap.
"""
from __future__ import annotations

import asyncio
import logging
import time as _time
from datetime import UTC, datetime

import httpx

from .models import PracticeResult

LOGGER = logging.getLogger("market_digest_bot")

OPENF1_BASE = "https://api.openf1.org/v1"
HTTP_TIMEOUT = 20.0
TTL_SECONDS = 600

# OpenF1 uses verbose session names
PRACTICE_SESSION_NAMES = {
    1: "Practice 1",
    2: "Practice 2",
    3: "Practice 3",
}
SPRINT_QUALIFYING_NAME = "Sprint Qualifying"

_cache: dict[str, tuple[float, object]] = {}


async def fetch_practice_top10(year: int, round_name_hint: str, practice_number: int) -> list[PracticeResult]:
    """Fetch the top 10 fastest-lap classification for FP{practice_number}.

    `round_name_hint` should be a substring of the circuit/location/country name
    (e.g. "Melbourne" or "Australia" or "Albert Park") — we use it to locate
    the session since OpenF1 keys by session_key, not Ergast round number.
    """
    session_name = PRACTICE_SESSION_NAMES.get(practice_number)
    if session_name is None:
        raise ValueError(f"Unsupported practice number: {practice_number}")

    return await _fetch_session_top10(year, round_name_hint, session_name, cache_prefix=f"fp{practice_number}")


async def fetch_sprint_qualifying_top10(year: int, round_name_hint: str) -> list[PracticeResult]:
    """Fetch the top 10 fastest-lap classification for Sprint Qualifying via OpenF1."""
    return await _fetch_session_top10(year, round_name_hint, SPRINT_QUALIFYING_NAME, cache_prefix="sq")


async def _fetch_session_top10(
    year: int,
    round_name_hint: str,
    session_name: str,
    *,
    cache_prefix: str,
) -> list[PracticeResult]:
    cache_key = f"{cache_prefix}:{year}:{round_name_hint}"
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        session = await _locate_session(client, year, round_name_hint, session_name)
        if session is None:
            return []
        session_key = session["session_key"]

        laps_task = client.get(f"{OPENF1_BASE}/laps", params={"session_key": session_key})
        drivers_task = client.get(f"{OPENF1_BASE}/drivers", params={"session_key": session_key})
        laps_resp, drivers_resp = await asyncio.gather(laps_task, drivers_task)
        laps_resp.raise_for_status()
        drivers_resp.raise_for_status()

    results = compute_top10(laps_resp.json(), drivers_resp.json())
    _set_cached(cache_key, results)
    return results


def compute_top10(laps: list[dict], drivers: list[dict]) -> list[PracticeResult]:
    """Public for testing. Reduce raw OpenF1 payloads to the top-10 fastest laps per driver."""
    driver_lookup: dict[int, dict] = {}
    for d in drivers:
        num = d.get("driver_number")
        if num is None:
            continue
        driver_lookup[int(num)] = d

    best_per_driver: dict[int, float] = {}
    for lap in laps:
        try:
            dur = float(lap.get("lap_duration"))
        except (TypeError, ValueError):
            continue
        if dur <= 0:
            continue
        num_raw = lap.get("driver_number")
        if num_raw is None:
            continue
        try:
            num = int(num_raw)
        except (TypeError, ValueError):
            continue
        # skip in/out laps & invalid laps if the flag is present
        if lap.get("is_pit_out_lap"):
            continue
        current = best_per_driver.get(num)
        if current is None or dur < current:
            best_per_driver[num] = dur

    ordered = sorted(best_per_driver.items(), key=lambda kv: kv[1])[:10]
    if not ordered:
        return []
    leader = ordered[0][1]
    out: list[PracticeResult] = []
    for idx, (num, best) in enumerate(ordered, start=1):
        info = driver_lookup.get(num, {})
        code = info.get("name_acronym") or _fallback_code(info)
        full_name = info.get("full_name") or f"{info.get('first_name', '')} {info.get('last_name', '')}".strip() or f"#{num}"
        team = info.get("team_name") or ""
        gap = best - leader
        out.append(
            PracticeResult(
                position=idx,
                code=code,
                driver_name=full_name,
                constructor_name=team,
                best_lap_text=_format_lap_time(best),
                gap_text=None if idx == 1 else f"+{gap:.3f}",
            )
        )
    return out


def _format_lap_time(seconds: float) -> str:
    minutes = int(seconds // 60)
    rest = seconds - minutes * 60
    return f"{minutes}:{rest:06.3f}"


async def _locate_session(client: httpx.AsyncClient, year: int, hint: str, session_name: str) -> dict | None:
    response = await client.get(f"{OPENF1_BASE}/sessions", params={"year": year})
    response.raise_for_status()
    sessions = response.json()
    hint_lower = hint.lower()
    # narrow to the requested session name first
    candidates = [s for s in sessions if s.get("session_name") == session_name]
    if not candidates:
        return None
    # prefer matches by circuit_short_name or country_name or location
    for session in candidates:
        for field in ("circuit_short_name", "country_name", "location"):
            val = (session.get(field) or "").lower()
            if hint_lower and hint_lower in val:
                return session
    # fall back to most recent session within 10 days of now (active weekend)
    now = datetime.now(UTC)
    for session in sorted(candidates, key=lambda s: s.get("date_start") or "", reverse=True):
        date_start = session.get("date_start")
        if not date_start:
            continue
        try:
            start_dt = datetime.fromisoformat(date_start.replace("Z", "+00:00"))
        except ValueError:
            continue
        if abs((now - start_dt).total_seconds()) <= 10 * 86400:
            return session
    return None


def _fallback_code(info: dict) -> str:
    last = (info.get("last_name") or "").upper()
    return last[:3] if last else "---"


def _get_cached(key: str):
    entry = _cache.get(key)
    if entry is None:
        return None
    ts, value = entry
    if _time.monotonic() - ts > TTL_SECONDS:
        _cache.pop(key, None)
        return None
    return value


def _set_cached(key: str, value: object) -> None:
    _cache[key] = (_time.monotonic(), value)
