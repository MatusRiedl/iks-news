"""
OpenAI-based summarization pipeline for per-channel context summaries.

Uses DEFAULT_OPENAI_MODEL (or the OPENAI_MODEL override) via the standard OpenAI endpoint.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from openai import AsyncOpenAI

from .config import DEFAULT_OPENAI_MODEL, model_env
from .channel_context import (
    load_context,
    save_context,
)

LOGGER = logging.getLogger("market_digest_bot.context_summarizer")

NANO_MODEL = model_env("OPENAI_MODEL", DEFAULT_OPENAI_MODEL)
_MAX_MSG_CHARS = 4000
_MAX_CONTENT_CHARS = 300
_MAX_OUTPUT_TOKENS = 300
_CALL_DELAY = 1.0  # seconds between API calls

_nano_clients: dict[str, AsyncOpenAI] = {}


def _get_nano_client(api_key: str) -> AsyncOpenAI:
    if api_key not in _nano_clients:
        _nano_clients[api_key] = AsyncOpenAI(api_key=api_key, timeout=60.0)
    return _nano_clients[api_key]


def _format_messages_for_prompt(messages: list[dict], max_chars: int = _MAX_MSG_CHARS) -> str:
    lines: list[str] = []
    total = 0
    for m in messages:
        content = (m.get("content") or "").strip()
        if not content:
            continue
        if len(content) > _MAX_CONTENT_CHARS:
            content = content[:_MAX_CONTENT_CHARS] + "…"
        ts = ""
        raw_ts = m.get("timestamp")
        if raw_ts:
            try:
                dt = datetime.fromisoformat(raw_ts)
                ts = dt.strftime("%H:%M") + " "
            except ValueError:
                ts = str(raw_ts)[:5] + " "
        author = m.get("author", "?")
        line = f"{ts}{author}: {content}"
        if total + len(line) + 1 > max_chars:
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines)


_SYSTEM_SK = (
    "Si Discord bot asistent pre komunitu joinit.online. "
    "Píšeš výhradne po slovensky. "
    "Buď stručný a vecný. Bez úvodu, bez záverov."
)


async def _call_nano(system: str, user: str, api_key: str) -> str:
    client = _get_nano_client(api_key)
    # GPT-5.x/6 reject `max_tokens` (requires `max_completion_tokens`) and any
    # temperature other than the default. These are short fixed-format Slovak
    # summaries, so reasoning is turned off rather than billed as output.
    response = await client.chat.completions.create(
        model=NANO_MODEL,
        max_completion_tokens=_MAX_OUTPUT_TOKENS,
        reasoning_effort="none",
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    )
    await asyncio.sleep(_CALL_DELAY)
    return response.choices[0].message.content or ""


async def summarize_day(day_date: date, messages: list[dict], api_key: str) -> str:
    formatted = _format_messages_for_prompt(messages)
    if not formatted:
        return ""
    label = f"{day_date.day}. {day_date.month}. {day_date.year}"
    user = (
        f"Správy z {label} ({len(messages)}):\n{formatted}\n\n"
        "Zhrň do 2-3 odrážok (max 10 slov každá)."
    )
    return await _call_nano(_SYSTEM_SK, user, api_key)


async def summarize_week(
    week_start: date,
    day_summaries: dict[str, str],
    api_key: str,
) -> str:
    if not day_summaries:
        return ""
    label = f"{week_start.day}. {week_start.month}. {week_start.year}"
    parts = "\n".join(f"{k}: {v.strip()}" for k, v in sorted(day_summaries.items()))
    user = (
        f"Denné súhrny týždňa od {label}:\n{parts}\n\n"
        "Zhrň týždeň do 3 odrážok (max 10 slov každá)."
    )
    return await _call_nano(_SYSTEM_SK, user, api_key)


async def summarize_month(
    month_key: str,
    daily_summaries: dict[str, str],
    api_key: str,
) -> str:
    """Summarise a calendar month from its daily_summaries entries."""
    relevant = {k: v for k, v in daily_summaries.items() if k.startswith(month_key + "-")}
    if not relevant:
        return ""
    parts = "\n".join(f"{k}: {v.strip()}" for k, v in sorted(relevant.items()))
    user = (
        f"Denné súhrny za {month_key}:\n{parts}\n\n"
        "Zhrň mesiac do 3 odrážok (max 10 slov každá)."
    )
    return await _call_nano(_SYSTEM_SK, user, api_key)


async def summarize_year(
    year_key: str,
    monthly_summaries: dict[str, str],
    api_key: str,
) -> str:
    relevant = {k: v for k, v in monthly_summaries.items() if k.startswith(year_key + "-")}
    if not relevant:
        return ""
    parts = "\n".join(f"{k}: {v.strip()}" for k, v in sorted(relevant.items()))
    user = (
        f"Mesačné súhrny za {year_key}:\n{parts}\n\n"
        "Zhrň rok do 5 odrážok (max 10 slov každá)."
    )
    return await _call_nano(_SYSTEM_SK, user, api_key)


async def generate_member_profiles(
    weekly_summaries: dict[str, str],
    daily_summaries: dict[str, str],
    api_key: str,
    *,
    monthly_summaries: dict[str, str] | None = None,
) -> str:
    combined = "\n\n".join(
        [f"Mesiac {k}: {v}" for k, v in sorted((monthly_summaries or {}).items())]
        + [f"Týždeň {k}: {v}" for k, v in sorted(weekly_summaries.items())]
        + [f"Deň {k}: {v}" for k, v in sorted(daily_summaries.items())]
    )
    if not combined.strip():
        return ""
    # Entries run oldest to newest; keep the recent end.
    combined = combined[-4000:]
    user = f"{combined}\n\nKaždý člen: 1 veta (max 12 slov). Formát: **Meno**: popis."
    return await _call_nano(_SYSTEM_SK, user, api_key)


async def build_channel_context_summary(
    channel_id: int,
    data_dir: Path,
    yesterday_messages: list[dict],
    api_key: str,
    *,
    yesterday_date: date,
    do_weekly_rollup: bool = False,
    do_monthly_rollup: bool = False,
    do_yearly_rollup: bool = False,
) -> None:
    now_utc = datetime.now(timezone.utc)
    ctx = load_context(data_dir, channel_id)
    yesterday_str = yesterday_date.isoformat()

    # Daily summary for yesterday
    if yesterday_messages and yesterday_str not in ctx.daily_summaries:
        try:
            result = await summarize_day(yesterday_date, yesterday_messages, api_key)
            if result.strip():
                ctx.daily_summaries[yesterday_str] = result
                ctx.daily_generated_at = now_utc.isoformat()
        except Exception:
            LOGGER.exception("Failed to summarize day %s for channel %s", yesterday_str, channel_id)

    # Weekly rollup — yesterday was Sunday, week_monday is the Monday of that week
    if do_weekly_rollup:
        week_monday = yesterday_date - timedelta(days=6)
        week_key = week_monday.isoformat()
        if week_key not in ctx.weekly_summaries:
            # Collect daily entries for Mon–Sun of that week
            week_days = {
                (week_monday + timedelta(days=i)).isoformat()
                for i in range(7)
            }
            week_day_summaries = {k: v for k, v in ctx.daily_summaries.items() if k in week_days}
            if week_day_summaries:
                try:
                    result = await summarize_week(week_monday, week_day_summaries, api_key)
                    if result.strip():
                        ctx.weekly_summaries[week_key] = result
                        ctx.weekly_generated_at = now_utc.isoformat()
                except Exception:
                    LOGGER.exception("Failed weekly rollup %s for channel %s", week_key, channel_id)

    # Monthly rollup — yesterday was the last day of its month
    if do_monthly_rollup:
        month_key = yesterday_date.strftime("%Y-%m")
        if month_key not in ctx.monthly_summaries:
            try:
                result = await summarize_month(month_key, ctx.daily_summaries, api_key)
                if result:
                    ctx.monthly_summaries[month_key] = result
                    ctx.monthly_generated_at = now_utc.isoformat()
            except Exception:
                LOGGER.exception("Failed monthly rollup %s for channel %s", month_key, channel_id)

    # Yearly rollup — yesterday was Dec 31
    if do_yearly_rollup:
        year_key = str(yesterday_date.year)
        if year_key not in ctx.yearly_summaries:
            try:
                result = await summarize_year(year_key, ctx.monthly_summaries, api_key)
                if result:
                    ctx.yearly_summaries[year_key] = result
                    ctx.yearly_generated_at = now_utc.isoformat()
            except Exception:
                LOGGER.exception("Failed yearly rollup %s for channel %s", year_key, channel_id)

    save_context(data_dir, channel_id, ctx)
