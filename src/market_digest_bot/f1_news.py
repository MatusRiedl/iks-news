"""F1 RSS aggregator.

Pulls the last N hours of F1 news from a whitelist of reputable feeds,
dedupes by URL and title, optionally filters each item through the nano
relevance classifier, and translates the kept headlines into Slovak.
"""
from __future__ import annotations

import asyncio
import logging
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx

from . import ai_processor
from .direct_feeds import ATOM_NS, _clean_summary, _extract_atom_link
from .models import NewsItem

LOGGER = logging.getLogger("market_digest_bot")

F1_FEEDS: tuple[tuple[str, str], ...] = (
    ("Autosport", "https://www.autosport.com/rss/feed/f1"),
    ("Motorsport.com", "https://www.motorsport.com/rss/f1/news/"),
    ("The Race", "https://www.the-race.com/formula-1/feed/"),
    ("Formula1.com", "https://www.formula1.com/en/latest/all.xml"),
    ("PlanetF1", "https://www.planetf1.com/feed"),
    ("RacingNews365", "https://racingnews365.com/feed/news.rss"),
)

HTTP_TIMEOUT = 10.0

# Low-signal F1 title patterns — dropped before AI filter to save nano calls
_LOW_SIGNAL_PATTERNS = (
    re.compile(r"^(why|how|is)\b", re.IGNORECASE),
    re.compile(r"\?$"),
    re.compile(r"\bpredictions?\b", re.IGNORECASE),
    re.compile(r"\bdream team\b", re.IGNORECASE),
    re.compile(r"\bgreatest\b.*\bever\b", re.IGNORECASE),
    re.compile(r"\bopinion\b", re.IGNORECASE),
    re.compile(r"\bexclusive interview\b", re.IGNORECASE),
)


async def fetch_f1_news_bundle(
    *,
    window_hours: int = 36,
    limit: int = 8,
    apply_ai_filter: bool = True,
    translate_sk: bool = True,
) -> list[NewsItem]:
    """Fetch recent F1 news, filter, and return up to `limit` items in Slovak."""
    now = datetime.now(UTC)
    cutoff = now - timedelta(hours=window_hours)

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        responses = await asyncio.gather(
            *[_fetch_feed(client, source, url, cutoff) for source, url in F1_FEEDS],
            return_exceptions=True,
        )

    items: list[NewsItem] = []
    for result in responses:
        if isinstance(result, Exception):
            LOGGER.warning("F1 RSS fetch failed: %s", result)
            continue
        items.extend(result)

    items = _dedupe(items)
    items = [it for it in items if not _is_low_signal(it.title)]
    items.sort(key=lambda it: it.published_at or datetime.min.replace(tzinfo=UTC), reverse=True)
    # Pre-cap to ~2× limit before paying for AI filter
    pre_filtered = items[: limit * 3]

    if apply_ai_filter and pre_filtered:
        keep_mask = await asyncio.gather(
            *[ai_processor.evaluate_f1_news_item(it.title, it.summary) for it in pre_filtered],
            return_exceptions=True,
        )
        filtered: list[NewsItem] = []
        for item, keep in zip(pre_filtered, keep_mask, strict=True):
            if isinstance(keep, Exception):
                filtered.append(item)  # keep on error
            elif keep:
                filtered.append(item)
        pre_filtered = filtered

    final = pre_filtered[:limit]
    if translate_sk and final:
        final = await ai_processor.summarize_f1_news_sk(final)
    return final


async def _fetch_feed(
    client: httpx.AsyncClient,
    source: str,
    url: str,
    cutoff: datetime,
) -> list[NewsItem]:
    response = await client.get(url, headers={"User-Agent": "market-digest-bot/f1"})
    response.raise_for_status()
    root = ET.fromstring(response.text)
    return _parse_feed(root, source, cutoff)


def _parse_feed(root: ET.Element, source: str, cutoff: datetime) -> list[NewsItem]:
    items: list[NewsItem] = []
    rss = root.findall("./channel/item")
    if rss:
        for raw in rss:
            title = (raw.findtext("title") or "").strip()
            link = (raw.findtext("link") or "").strip()
            description = raw.findtext("description")
            published = _parse_dt(raw.findtext("pubDate") or raw.findtext("published"))
            if not title or not link or published is None:
                continue
            if published < cutoff:
                continue
            items.append(NewsItem(
                title=title,
                summary=_clean_summary(description),
                source=source,
                url=link,
                published_at=published,
            ))
        return items

    atoms = root.findall("./atom:entry", ATOM_NS)
    for entry in atoms:
        title = (entry.findtext("atom:title", namespaces=ATOM_NS) or "").strip()
        summary = entry.findtext("atom:summary", namespaces=ATOM_NS) or entry.findtext("atom:content", namespaces=ATOM_NS)
        published = _parse_dt(
            entry.findtext("atom:published", namespaces=ATOM_NS)
            or entry.findtext("atom:updated", namespaces=ATOM_NS)
        )
        link = _extract_atom_link(entry)
        if not title or not link or published is None:
            continue
        if published < cutoff:
            continue
        items.append(NewsItem(
            title=title,
            summary=_clean_summary(summary),
            source=source,
            url=link,
            published_at=published,
        ))
    return items


def _dedupe(items: list[NewsItem]) -> list[NewsItem]:
    seen_url: set[str] = set()
    seen_title: set[str] = set()
    out: list[NewsItem] = []
    for item in items:
        url_key = item.url.split("?")[0].rstrip("/")
        title_key = re.sub(r"\W+", "", item.title.casefold())[:80]
        if url_key in seen_url or title_key in seen_title:
            continue
        seen_url.add(url_key)
        seen_title.add(title_key)
        out.append(item)
    return out


def _is_low_signal(title: str) -> bool:
    return any(pattern.search(title) for pattern in _LOW_SIGNAL_PATTERNS)


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed
