from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .models import GuildSettings, SubredditFeed


def atomic_write_json(path: Path, payload: Any, *, indent: int | None = 2) -> None:
    """Write JSON via a temp file and `os.replace`, so a crash never leaves a torn file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=indent), encoding="utf-8")
    os.replace(tmp, path)


class SettingsStore:
    def __init__(
        self,
        path: Path,
        default_timezone: str,
        default_post_time: str,
        default_language: str,
    ) -> None:
        self.path = path
        self.default_timezone = default_timezone
        self.default_post_time = default_post_time
        self.default_language = default_language
        self._lock = asyncio.Lock()
        self._settings: dict[int, GuildSettings] = {}

    async def load(self) -> None:
        async with self._lock:
            if not self.path.exists():
                self._settings = {}
                return

            raw = await asyncio.to_thread(self.path.read_text, encoding="utf-8")
            if not raw.strip():
                self._settings = {}
                return

            data = json.loads(raw)
            loaded: dict[int, GuildSettings] = {}
            for item in data:
                post_times = _normalize_post_times(item.get("post_times"), fallback_time=item.get("post_time", self.default_post_time))
                raw_feeds = item.get("subreddit_feeds", [])
                feeds: list[SubredditFeed] = [
                    SubredditFeed(
                        channel_id=int(f["channel_id"]),
                        source=f["source"],
                        enabled=bool(f.get("enabled", True)),
                        next_fire=f.get("next_fire"),
                    )
                    for f in raw_feeds
                    if isinstance(f, dict)
                ]
                # migrate legacy meme_channel_id → wsb feed if no feed exists for that channel
                legacy_ch = item.get("meme_channel_id")
                legacy_enabled = bool(item.get("meme_enabled", False))
                if legacy_ch is not None and legacy_enabled:
                    legacy_ch = int(legacy_ch)
                    if not any(f.channel_id == legacy_ch for f in feeds):
                        feeds.append(SubredditFeed(
                            channel_id=legacy_ch,
                            source="wsb",
                            enabled=True,
                            next_fire=item.get("next_meme_fire"),
                        ))
                raw_posted_f1 = item.get("f1_posted_sessions", {})
                f1_posted = {
                    str(k): str(v)
                    for k, v in raw_posted_f1.items()
                    if isinstance(raw_posted_f1, dict) and k and v
                } if isinstance(raw_posted_f1, dict) else {}
                setting = GuildSettings(
                    guild_id=int(item["guild_id"]),
                    channel_id=item.get("channel_id"),
                    timezone=self.default_timezone,
                    post_times=post_times,
                    last_posted_slots=_normalize_last_posted_slots(
                        raw_slots=item.get("last_posted_slots"),
                        post_times=post_times,
                        legacy_posted_on=item.get("last_posted_on"),
                    ),
                    language=item.get("language", "en"),
                    muted_channel_ids=[int(c) for c in item.get("muted_channel_ids", [])],
                    paused=bool(item.get("paused", False)),
                    proactive_enabled=bool(item.get("proactive_enabled", False)),
                    proactive_channel_id=item.get("proactive_channel_id"),
                    next_proactive_fire=item.get("next_proactive_fire"),
                    meme_enabled=bool(item.get("meme_enabled", False)),
                    meme_channel_id=item.get("meme_channel_id"),
                    next_meme_fire=item.get("next_meme_fire"),
                    subreddit_feeds=feeds,
                    f1_channel_id=item.get("f1_channel_id"),
                    f1_enabled=bool(item.get("f1_enabled", False)),
                    f1_posted_sessions=f1_posted,
                )
                loaded[setting.guild_id] = setting
            self._settings = loaded

    async def _save_locked(self) -> None:
        payload = [asdict(setting) for setting in sorted(self._settings.values(), key=lambda item: item.guild_id)]
        await asyncio.to_thread(atomic_write_json, self.path, payload)

    async def get(self, guild_id: int) -> GuildSettings:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is not None:
                return _clone_settings(existing)

            return GuildSettings(
                guild_id=guild_id,
                channel_id=None,
                timezone=self.default_timezone,
                post_times=[self.default_post_time],
                last_posted_slots={},
                language=self.default_language,
            )

    async def list_all(self) -> list[GuildSettings]:
        async with self._lock:
            return [_clone_settings(setting) for setting in self._settings.values()]

    async def upsert(self, setting: GuildSettings) -> GuildSettings:
        async with self._lock:
            existing = self._settings.get(setting.guild_id)
            post_times = _normalize_post_times(setting.post_times, fallback_time=self.default_post_time)
            setting = GuildSettings(
                guild_id=setting.guild_id,
                channel_id=setting.channel_id,
                timezone=self.default_timezone,
                post_times=post_times,
                last_posted_slots=_normalize_last_posted_slots(
                    raw_slots=setting.last_posted_slots,
                    post_times=post_times,
                    legacy_posted_on=None,
                ),
                language=setting.language,
                muted_channel_ids=existing.muted_channel_ids if existing else [],
                paused=existing.paused if existing else False,
                proactive_enabled=existing.proactive_enabled if existing else False,
                proactive_channel_id=existing.proactive_channel_id if existing else None,
                next_proactive_fire=existing.next_proactive_fire if existing else None,
                meme_enabled=existing.meme_enabled if existing else False,
                meme_channel_id=existing.meme_channel_id if existing else None,
                next_meme_fire=existing.next_meme_fire if existing else None,
                subreddit_feeds=list(existing.subreddit_feeds) if existing else [],
                f1_channel_id=existing.f1_channel_id if existing else None,
                f1_enabled=existing.f1_enabled if existing else False,
                f1_posted_sessions=dict(existing.f1_posted_sessions) if existing else {},
            )
            self._settings[setting.guild_id] = setting
            await self._save_locked()
            return _clone_settings(setting)

    async def disable(self, guild_id: int) -> GuildSettings:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is None:
                existing = GuildSettings(
                    guild_id=guild_id,
                    channel_id=None,
                    timezone=self.default_timezone,
                    post_times=[self.default_post_time],
                    last_posted_slots={},
                    language=self.default_language,
                )
            else:
                existing = _clone_settings(existing)

            existing.channel_id = None
            self._settings[guild_id] = existing
            await self._save_locked()
            return _clone_settings(existing)

    async def set_paused(self, guild_id: int, *, paused: bool) -> None:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is None:
                return
            current = _clone_settings(existing)
            current.paused = paused
            self._settings[guild_id] = current
            await self._save_locked()

    async def mute_channel(self, guild_id: int, channel_id: int) -> None:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is None:
                return
            current = _clone_settings(existing)
            if channel_id not in current.muted_channel_ids:
                current.muted_channel_ids = [*current.muted_channel_ids, channel_id]
            self._settings[guild_id] = current
            await self._save_locked()

    async def unmute_channel(self, guild_id: int, channel_id: int) -> None:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is None:
                return
            current = _clone_settings(existing)
            current.muted_channel_ids = [c for c in current.muted_channel_ids if c != channel_id]
            self._settings[guild_id] = current
            await self._save_locked()

    async def set_proactive(self, guild_id: int, *, enabled: bool, channel_id: int | None) -> None:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is not None:
                current = _clone_settings(existing)
            else:
                current = GuildSettings(
                    guild_id=guild_id,
                    channel_id=None,
                    timezone=self.default_timezone,
                    post_times=[self.default_post_time],
                    last_posted_slots={},
                    language=self.default_language,
                )
            current.proactive_enabled = enabled
            current.proactive_channel_id = channel_id
            current.next_proactive_fire = None  # fresh timer on next scheduler tick
            self._settings[guild_id] = current
            await self._save_locked()

    async def set_proactive_next_fire(self, guild_id: int, next_fire_iso: str) -> None:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is None:
                return
            current = _clone_settings(existing)
            current.next_proactive_fire = next_fire_iso
            self._settings[guild_id] = current
            await self._save_locked()

    async def set_meme(self, guild_id: int, *, enabled: bool, channel_id: int | None) -> None:
        """Shim for legacy /meme_setup — delegates into subreddit_feeds."""
        if enabled and channel_id is not None:
            await self.upsert_feed(guild_id, channel_id, "wsb")
        elif not enabled and channel_id is not None:
            await self.remove_feed(guild_id, channel_id)
        else:
            # enabled=False, channel_id=None: disable any existing wsb feed in the guild
            async with self._lock:
                existing = self._settings.get(guild_id)
                if existing is None:
                    return
                current = _clone_settings(existing)
                current.subreddit_feeds = [
                    f for f in current.subreddit_feeds if f.source != "wsb"
                ]
                self._settings[guild_id] = current
                await self._save_locked()

    async def upsert_feed(self, guild_id: int, channel_id: int, source: str) -> None:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is not None:
                current = _clone_settings(existing)
            else:
                current = GuildSettings(
                    guild_id=guild_id,
                    channel_id=None,
                    timezone=self.default_timezone,
                    post_times=[self.default_post_time],
                    last_posted_slots={},
                    language=self.default_language,
                )
            feeds = [f for f in current.subreddit_feeds if f.channel_id != channel_id]
            feeds.append(SubredditFeed(channel_id=channel_id, source=source, enabled=True, next_fire=None))
            current.subreddit_feeds = feeds
            self._settings[guild_id] = current
            await self._save_locked()

    async def remove_feed(self, guild_id: int, channel_id: int) -> None:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is None:
                return
            current = _clone_settings(existing)
            current.subreddit_feeds = [f for f in current.subreddit_feeds if f.channel_id != channel_id]
            self._settings[guild_id] = current
            await self._save_locked()

    async def set_feed_next_fire(self, guild_id: int, channel_id: int, next_fire_iso: str) -> None:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is None:
                return
            current = _clone_settings(existing)
            current.subreddit_feeds = [
                SubredditFeed(
                    channel_id=f.channel_id,
                    source=f.source,
                    enabled=f.enabled,
                    next_fire=next_fire_iso if f.channel_id == channel_id else f.next_fire,
                )
                for f in current.subreddit_feeds
            ]
            self._settings[guild_id] = current
            await self._save_locked()

    async def list_feeds(self, guild_id: int) -> list[SubredditFeed]:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is None:
                return []
            return [
                SubredditFeed(channel_id=f.channel_id, source=f.source, enabled=f.enabled, next_fire=f.next_fire)
                for f in existing.subreddit_feeds
            ]

    async def set_f1_channel(self, guild_id: int, channel_id: int | None) -> GuildSettings:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is not None:
                current = _clone_settings(existing)
            else:
                current = GuildSettings(
                    guild_id=guild_id,
                    channel_id=None,
                    timezone=self.default_timezone,
                    post_times=[self.default_post_time],
                    last_posted_slots={},
                    language=self.default_language,
                )
            current.f1_channel_id = channel_id
            current.f1_enabled = channel_id is not None
            self._settings[guild_id] = current
            await self._save_locked()
            return _clone_settings(current)

    async def disable_f1(self, guild_id: int) -> None:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is None:
                return
            current = _clone_settings(existing)
            current.f1_enabled = False
            self._settings[guild_id] = current
            await self._save_locked()

    async def mark_f1_posted(self, guild_id: int, event_key: str, posted_on_iso: str) -> None:
        async with self._lock:
            existing = self._settings.get(guild_id)
            if existing is None:
                return
            current = _clone_settings(existing)
            current.f1_posted_sessions = dict(current.f1_posted_sessions)
            current.f1_posted_sessions[event_key] = posted_on_iso
            # keep at most last 60 entries (~2 seasons) to avoid unbounded growth
            if len(current.f1_posted_sessions) > 60:
                items = sorted(current.f1_posted_sessions.items(), key=lambda kv: kv[1])
                current.f1_posted_sessions = dict(items[-60:])
            self._settings[guild_id] = current
            await self._save_locked()

    async def mark_posted(self, guild_id: int, scheduled_time: str, posted_on: str) -> None:
        async with self._lock:
            current = self._settings.get(guild_id)
            if current is None:
                return

            current = _clone_settings(current)
            current.last_posted_slots = dict(current.last_posted_slots)
            current.last_posted_slots[scheduled_time] = posted_on
            current.last_posted_slots = _normalize_last_posted_slots(
                raw_slots=current.last_posted_slots,
                post_times=current.post_times,
                legacy_posted_on=None,
            )
            self._settings[guild_id] = current
            await self._save_locked()


def _clone_settings(existing: GuildSettings) -> GuildSettings:
    """Deep-copy a GuildSettings, reconstructing SubredditFeed objects from asdict dicts."""
    d = asdict(existing)
    raw_feeds = d.pop("subreddit_feeds", [])
    clone = GuildSettings(**d)
    clone.subreddit_feeds = [
        SubredditFeed(
            channel_id=f["channel_id"],
            source=f["source"],
            enabled=f["enabled"],
            next_fire=f["next_fire"],
        )
        for f in raw_feeds
    ]
    return clone


def _normalize_post_times(raw_times: object, *, fallback_time: object) -> list[str]:
    values: list[str] = []

    if isinstance(raw_times, list):
        values.extend(str(item).strip() for item in raw_times if str(item).strip())
    elif isinstance(raw_times, tuple):
        values.extend(str(item).strip() for item in raw_times if str(item).strip())

    if not values:
        fallback = str(fallback_time).strip()
        if fallback:
            values.append(fallback)

    normalized_values: set[str] = set()
    for value in values:
        try:
            normalized_values.add(_normalize_time_value(value))
        except ValueError:
            continue

    if not normalized_values:
        normalized_values.add(_normalize_time_value("08:30"))

    normalized = sorted(normalized_values, key=_time_sort_key)
    return normalized[:2] if normalized else [_normalize_time_value("08:30")]


def _normalize_last_posted_slots(
    *,
    raw_slots: object,
    post_times: list[str],
    legacy_posted_on: object,
) -> dict[str, str]:
    normalized: dict[str, str] = {}

    if isinstance(raw_slots, dict):
        for key, value in raw_slots.items():
            key_text = str(key).strip()
            value_text = str(value).strip()
            if key_text and value_text:
                try:
                    normalized[_normalize_time_value(key_text)] = value_text
                except ValueError:
                    continue

    if not normalized and legacy_posted_on:
        normalized[post_times[0]] = str(legacy_posted_on).strip()

    return {
        scheduled_time: normalized[scheduled_time]
        for scheduled_time in post_times
        if scheduled_time in normalized and normalized[scheduled_time]
    }


def _normalize_time_value(value: str) -> str:
    parts = value.split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid time value: {value!r}")
    hour = int(parts[0])
    minute = int(parts[1])
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError(f"Invalid time value: {value!r}")
    return f"{hour:02d}:{minute:02d}"


def _time_sort_key(value: str) -> tuple[int, int]:
    hour_text, minute_text = value.split(":")
    return int(hour_text), int(minute_text)
