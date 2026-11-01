"""F1 scheduling dispatcher — called once per scheduler tick.

For every guild with `f1_enabled` + `f1_channel_id`, figures out whether any
weekend-relative event is due right now (within the grace period), posts it,
and records the event key so it never reposts.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .f1_digest import (
    build_post_race_standings,
    build_pre_quali_news,
    build_session_summary_classification,
    build_session_summary_practice,
    build_weekly_preview,
)
from .f1_news import fetch_f1_news_bundle
from .f1_openf1 import fetch_practice_top10, fetch_sprint_qualifying_top10
from .f1_schedule import F1ScheduleClient, find_active_weekend, find_most_recent_weekend, find_next_weekend, session_end
from .f1_standings import (
    fetch_constructor_standings,
    fetch_driver_standings,
    fetch_session_results,
    has_round_results,
    invalidate_round_cache,
)
from .models import GuildSettings, RaceWeekend

LOGGER = logging.getLogger("market_digest_bot")

GRACE = timedelta(minutes=5)
# Inside this span before window_end an empty practice result is posted as
# "unavailable" instead of waiting for another tick.
FINAL_ATTEMPT = timedelta(minutes=10)
STANDINGS_RETRY_WINDOW = timedelta(hours=3)


@dataclass(frozen=True, slots=True)
class F1Event:
    key: str                  # event key unique within a weekend, e.g. "preview", "post_fp1"
    fire_time: datetime       # tz-aware UTC
    window_end: datetime      # latest time to still fire this (tz-aware UTC)


def list_events(weekend: RaceWeekend) -> list[F1Event]:
    """Enumerate every F1 event for the given weekend, in chronological order."""
    events: list[F1Event] = []
    fp1 = weekend.sessions.get("fp1")
    if fp1:
        preview_at = fp1 - timedelta(hours=24)
        events.append(F1Event("preview", preview_at, fp1 - timedelta(hours=1)))

    for key in ("fp1", "fp2", "fp3"):
        start = weekend.sessions.get(key)
        end = session_end(weekend, key)
        if start and end:
            fire = end + timedelta(minutes=30)
            events.append(F1Event(f"post_{key}", fire, fire + timedelta(hours=4)))

    sq_start = weekend.sessions.get("sq")
    if sq_start:
        events.append(F1Event("pre_sq", sq_start - timedelta(hours=1), sq_start - timedelta(minutes=5)))
        end = session_end(weekend, "sq")
        if end:
            fire = end + timedelta(minutes=30)
            events.append(F1Event("post_sq", fire, fire + timedelta(hours=4)))

    sprint_start = weekend.sessions.get("sprint")
    if sprint_start:
        end = session_end(weekend, "sprint")
        if end:
            fire = end + timedelta(minutes=30)
            events.append(F1Event("post_sprint", fire, fire + timedelta(hours=4)))

    quali_start = weekend.sessions.get("quali")
    if quali_start:
        events.append(F1Event("pre_quali", quali_start - timedelta(hours=1), quali_start - timedelta(minutes=5)))
        end = session_end(weekend, "quali")
        if end:
            fire = end + timedelta(minutes=30)
            events.append(F1Event("post_quali", fire, fire + timedelta(hours=4)))

    race_start = weekend.sessions.get("race")
    if race_start:
        end = session_end(weekend, "race")
        if end:
            fire = end + timedelta(minutes=30)
            events.append(F1Event("post_race", fire, fire + timedelta(hours=4)))
            fire_st = end + timedelta(minutes=90)
            events.append(F1Event("post_race_standings", fire_st, fire_st + STANDINGS_RETRY_WINDOW))

    events.sort(key=lambda e: e.fire_time)
    return events


def _event_storage_key(weekend: RaceWeekend, event_key: str) -> str:
    return f"{weekend.season}:{weekend.round}:{event_key}"


async def run_due_f1_events(
    *,
    now: datetime,
    guild_settings: list[GuildSettings],
    schedule_client: F1ScheduleClient,
    poster,  # callable (channel_id, content) -> awaitable
    mark_posted,  # callable (guild_id, key, iso) -> awaitable
) -> None:
    """Iterate guilds and dispatch due F1 events. Errors are swallowed per-guild."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    season = now.astimezone(UTC).year

    try:
        weekends = await schedule_client.get_season(season)
    except Exception as exc:
        LOGGER.warning("F1 schedule unavailable for %s: %s", season, exc)
        return

    active = find_active_weekend(weekends, now)
    if active is None:
        return

    events = list_events(active)

    for guild in guild_settings:
        if not guild.f1_enabled or not guild.f1_channel_id:
            continue
        try:
            await _dispatch_for_guild(
                now=now,
                guild=guild,
                weekend=active,
                events=events,
                poster=poster,
                mark_posted=mark_posted,
            )
        except Exception:
            LOGGER.exception("F1 dispatch failed for guild %s", guild.guild_id)


async def _dispatch_for_guild(
    *,
    now: datetime,
    guild: GuildSettings,
    weekend: RaceWeekend,
    events: list[F1Event],
    poster,
    mark_posted,
) -> None:
    for event in events:
        storage_key = _event_storage_key(weekend, event.key)
        if storage_key in guild.f1_posted_sessions:
            continue
        if now < event.fire_time - GRACE or now > event.window_end:
            continue

        final_attempt = now >= event.window_end - FINAL_ATTEMPT
        content = await _build_event_content(event.key, weekend, final_attempt=final_attempt)
        if content is None:
            # data not ready; leave event for the next tick
            continue
        await poster(guild.f1_channel_id, content)
        await mark_posted(guild.guild_id, storage_key, now.isoformat())


async def _build_event_content(event_key: str, weekend: RaceWeekend, *, final_attempt: bool = True) -> str | None:
    if event_key == "preview":
        return await _build_preview(weekend)
    if event_key in {"post_fp1", "post_fp2", "post_fp3"}:
        practice_number = int(event_key[-1])
        hint = weekend.locality or weekend.country or weekend.circuit_name
        results = await fetch_practice_top10(weekend.season, hint, practice_number)
        if not results and not final_attempt:
            return None
        return build_session_summary_practice(
            weekend=weekend, session_key=event_key.removeprefix("post_"), results=results,
        )
    if event_key == "post_sq":
        hint = weekend.locality or weekend.country or weekend.circuit_name
        results = await fetch_sprint_qualifying_top10(weekend.season, hint)
        if not results and not final_attempt:
            return None
        return build_session_summary_practice(
            weekend=weekend, session_key="sq", results=results,
        )
    if event_key == "post_sprint":
        results = await fetch_session_results(weekend.season, weekend.round, "sprint")
        if not results:
            return None
        return build_session_summary_classification(
            weekend=weekend, session_key="sprint", results=results,
        )
    if event_key == "post_quali":
        results = await fetch_session_results(weekend.season, weekend.round, "qualifying")
        if not results:
            return None
        return build_session_summary_classification(
            weekend=weekend, session_key="quali", results=results,
        )
    if event_key == "post_race":
        invalidate_round_cache(weekend.season, weekend.round)
        results = await fetch_session_results(weekend.season, weekend.round, "results")
        if not results:
            return None
        return build_session_summary_classification(
            weekend=weekend, session_key="race", results=results,
        )
    if event_key == "pre_quali":
        news = await fetch_f1_news_bundle(window_hours=24, limit=6)
        return build_pre_quali_news(weekend=weekend, session_key="quali", news_items=news)
    if event_key == "pre_sq":
        news = await fetch_f1_news_bundle(window_hours=24, limit=6)
        return build_pre_quali_news(weekend=weekend, session_key="sq", news_items=news)
    if event_key == "post_race_standings":
        invalidate_round_cache(weekend.season, weekend.round)
        if not await has_round_results(weekend.season, weekend.round):
            return None
        drivers = await fetch_driver_standings(weekend.season)
        constructors = await fetch_constructor_standings(weekend.season)
        if not drivers and not constructors:
            return None
        return build_post_race_standings(
            weekend=weekend, drivers=drivers, constructors=constructors,
        )
    return None


async def _build_preview(weekend: RaceWeekend) -> str:
    from . import config as _config
    display_tz = ZoneInfo(_config.FIXED_NEWS_TIMEZONE)
    # previous season's final standings if this is the opening round (new season, no races yet)
    drivers: list = []
    constructors: list = []
    try:
        drivers = await fetch_driver_standings(weekend.season)
        constructors = await fetch_constructor_standings(weekend.season)
        if not drivers and weekend.round == 1:
            drivers = await fetch_driver_standings(weekend.season - 1)
            constructors = await fetch_constructor_standings(weekend.season - 1)
    except Exception as exc:
        LOGGER.warning("F1 standings fetch failed for preview: %s", exc)
    news = await fetch_f1_news_bundle(window_hours=72, limit=6)
    return build_weekly_preview(
        weekend=weekend,
        news_items=news,
        drivers=drivers,
        constructors=constructors,
        display_tz=display_tz,
    )


# --- helpers exposed for /f1_now manual dispatch ---

async def build_manual_event(
    event_hint: str,
    *,
    schedule_client: F1ScheduleClient,
    now: datetime,
) -> tuple[str | None, RaceWeekend | None]:
    """Resolve a user-facing hint ('preview', 'fp1', 'quali', 'race', 'standings', 'auto')
    into (content, weekend) for the current/recent weekend."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    season = now.astimezone(UTC).year
    weekends = await schedule_client.get_season(season)

    hint = event_hint.strip().lower()
    if hint in {"preview", "auto"}:
        target = find_active_weekend(weekends, now) or find_next_weekend(weekends, now)
    else:
        target = find_active_weekend(weekends, now) or find_most_recent_weekend(weekends, now)
    if target is None:
        return None, None

    key_map = {
        "preview": "preview",
        "fp1": "post_fp1",
        "fp2": "post_fp2",
        "fp3": "post_fp3",
        "sq": "post_sq",
        "sprint": "post_sprint",
        "quali": "post_quali",
        "race": "post_race",
        "standings": "post_race_standings",
        "pre_quali": "pre_quali",
        "pre_sq": "pre_sq",
    }
    event_key = key_map.get(hint)
    if event_key is None:
        return None, target

    content = await _build_event_content(event_key, target)
    return content, target
