"""Where the social panel's numbers come from: one small class per platform, each with `fetch() -> Snapshot`.

Only official APIs and feeds. Keys travel in request headers where the platform allows it, because httpx
logs every request URL at INFO level; Instagram documents only the `access_token` query parameter, so the
httpx logger masks that parameter (`mask_tokens_in_httpx_log`). Errors are raised as `SourceError` with a
short reason that is safe to log; never log `str()` of an httpx error, it holds the full URL.
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

import discord
import httpx

REQUEST_TIMEOUT_SECONDS = 10.0
USER_AGENT = "iks-news-helper-bot"
RECENT_ITEMS = 5

YOUTUBE_API = "https://www.googleapis.com/youtube/v3"
YOUTUBE_FEED = "https://www.youtube.com/feeds/videos.xml"
_FEED_NS = {
    "a": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}


class SourceError(Exception):
    """A fetch failed; the message is short and holds no keys or URLs."""


@dataclass(frozen=True, slots=True)
class Item:
    """One video or post. `caption` is the full text used to match the same clip across platforms."""

    platform: str
    id: str
    title: str
    url: str
    published: float
    views: int | None = None
    caption: str = ""
    thumbnail: str | None = None
    likes: int | None = None  # shown when a platform gives no views


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What one fetch saw. `counts` is None when this fetch could not get them (the panel keeps the last ones);
    `items` is None when the source skipped its post list this time (X reads them hourly, they cost money)."""

    platform: str
    counts: tuple[tuple[str, int], ...] | None
    items: tuple[Item, ...] | None
    profile_url: str | None = None


class Source(Protocol):
    platform: str

    async def fetch(self) -> Snapshot: ...


_TOKEN_IN_URL = re.compile(r"(access_token=)[^&\s\"']+")


class _MaskTokens(logging.Filter):
    """Replaces `access_token=…` in httpx's request log line."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "access_token=" in message:
            record.msg, record.args = _TOKEN_IN_URL.sub(lambda m: m.group(1) + "***", message), ()
        return True


def mask_tokens_in_httpx_log() -> None:
    logger = logging.getLogger("httpx")
    if not any(isinstance(f, _MaskTokens) for f in logger.filters):
        logger.addFilter(_MaskTokens())


def new_http_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    mask_tokens_in_httpx_log()
    return httpx.AsyncClient(
        timeout=REQUEST_TIMEOUT_SECONDS, headers={"User-Agent": USER_AGENT}, transport=transport,
        follow_redirects=True,
    )


def describe(exc: BaseException) -> str:
    """A short, key-free reason for a failed request."""
    if isinstance(exc, SourceError):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def _iso_time(value: Any) -> float:
    if not isinstance(value, str) or not value:
        raise SourceError("missing time")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _count(value: Any) -> int | None:
    """API counts arrive as strings or ints; anything else is unknown."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


# --- YouTube ---------------------------------------------------------------------


class YouTubeSource:
    """Data API v3 with an API key (3 quota units per fetch of the 10,000 a day); the public feed without
    a key or while the API fails. The feed has views per video but no channel counts."""

    platform = "youtube"

    def __init__(self, http: httpx.AsyncClient, channel_id: str, api_key: str | None) -> None:
        self.http = http
        self.channel_id = channel_id
        self.api_key = api_key
        # Why the API was skipped on the last fetch, for /helper_status; None while it works.
        self.api_error: str | None = None

    async def fetch(self) -> Snapshot:
        if self.api_key:
            try:
                snapshot = await self._from_api()
            except (httpx.HTTPError, SourceError, ValueError, KeyError, TypeError) as exc:
                self.api_error = _youtube_reason(exc)
            else:
                self.api_error = None
                return snapshot
        return await self._from_feed()

    async def _api(self, resource: str, params: dict[str, str]) -> dict[str, Any]:
        response = await self.http.get(
            f"{YOUTUBE_API}/{resource}", params=params, headers={"X-Goog-Api-Key": self.api_key or ""}
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise SourceError("unexpected YouTube answer")
        return data

    async def _from_api(self) -> Snapshot:
        channels = await self._api("channels", {"part": "snippet,statistics,contentDetails", "id": self.channel_id})
        found = channels.get("items") or []
        if not found:
            raise SourceError("YouTube channel not found")
        channel = found[0]
        stats = channel.get("statistics") or {}
        counts = []
        if not stats.get("hiddenSubscriberCount"):
            counts.append(("subscribers", _count(stats.get("subscriberCount"))))
        counts += [("views", _count(stats.get("viewCount"))), ("videos", _count(stats.get("videoCount")))]
        handle = (channel.get("snippet") or {}).get("customUrl")
        profile = f"https://www.youtube.com/{handle}" if isinstance(handle, str) and handle.startswith("@") \
            else f"https://www.youtube.com/channel/{self.channel_id}"

        uploads = channel["contentDetails"]["relatedPlaylists"]["uploads"]
        playlist = await self._api(
            "playlistItems", {"part": "contentDetails", "playlistId": uploads, "maxResults": str(RECENT_ITEMS)}
        )
        ids = [row["contentDetails"]["videoId"] for row in playlist.get("items") or []]
        items: list[Item] = []
        if ids:
            # Every fetch, so the views on the card stay current.
            videos = await self._api("videos", {"part": "snippet,statistics", "id": ",".join(ids)})
            for video in videos.get("items") or []:
                snippet = video.get("snippet") or {}
                title = str(snippet.get("title") or "")
                thumbs = snippet.get("thumbnails") or {}
                thumb = next((thumbs[k]["url"] for k in ("high", "medium", "default") if k in thumbs), None)
                items.append(Item(
                    platform=self.platform, id=str(video["id"]), title=title,
                    url=f"https://www.youtube.com/watch?v={video['id']}",
                    published=_iso_time(snippet.get("publishedAt")),
                    views=_count((video.get("statistics") or {}).get("viewCount")),
                    caption=title, thumbnail=thumb,
                ))
        items.sort(key=lambda item: item.published, reverse=True)
        known = tuple((name, value) for name, value in counts if value is not None)
        return Snapshot(self.platform, known, tuple(items), profile)

    async def _from_feed(self) -> Snapshot:
        response = await self.http.get(YOUTUBE_FEED, params={"channel_id": self.channel_id})
        response.raise_for_status()
        return Snapshot(
            self.platform, None, parse_youtube_feed(response.content),
            f"https://www.youtube.com/channel/{self.channel_id}",
        )


def _youtube_reason(exc: BaseException) -> str:
    """'HTTP 403 quotaExceeded' from Google's error body when there is one."""
    reason = describe(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            errors = exc.response.json()["error"]["errors"]
            detail = errors[0].get("reason") if errors else None
        except (ValueError, KeyError, TypeError, AttributeError):
            detail = None
        if isinstance(detail, str) and detail.isalnum():
            reason = f"{reason} {detail}"
    return reason


def parse_youtube_feed(xml_bytes: bytes) -> tuple[Item, ...]:
    """The newest videos from a channel's Atom feed (Shorts included)."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise SourceError("unreadable YouTube feed") from exc
    items = []
    for entry in root.findall("a:entry", _FEED_NS):
        video_id = entry.findtext("yt:videoId", default="", namespaces=_FEED_NS)
        link = entry.find("a:link", _FEED_NS)
        if not video_id or link is None:
            continue
        title = entry.findtext("a:title", default="", namespaces=_FEED_NS)
        thumb = entry.find("media:group/media:thumbnail", _FEED_NS)
        stats = entry.find("media:group/media:community/media:statistics", _FEED_NS)
        try:
            published = _iso_time(entry.findtext("a:published", default="", namespaces=_FEED_NS))
        except (SourceError, ValueError):
            continue
        items.append(Item(
            platform="youtube", id=video_id, title=title,
            url=link.get("href") or f"https://www.youtube.com/watch?v={video_id}",
            published=published, views=_count(stats.get("views")) if stats is not None else None,
            caption=title, thumbnail=thumb.get("url") if thumb is not None else None,
        ))
    items.sort(key=lambda item: item.published, reverse=True)
    return tuple(items[:RECENT_ITEMS])


# --- Discord -----------------------------------------------------------------------


class DiscordSource:
    """Member and online counts of the panel channel's own server (approximate, no privileged intent)."""

    platform = "discord"

    def __init__(self, bot: Any, guild_id: int) -> None:
        self.bot = bot
        self.guild_id = guild_id

    async def fetch(self) -> Snapshot:
        try:
            guild = await self.bot.fetch_guild(self.guild_id, with_counts=True)
        except discord.HTTPException as exc:
            raise SourceError(f"Discord HTTP {exc.status}") from exc
        counts = tuple(
            (name, value)
            for name, value in (("members", guild.approximate_member_count),
                                ("online", guild.approximate_presence_count))
            if isinstance(value, int)
        )
        return Snapshot(self.platform, counts, ())
