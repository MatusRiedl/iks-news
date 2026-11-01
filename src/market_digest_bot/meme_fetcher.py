"""
Fetch posts from Reddit subreddits via the public Atom/RSS feed.

Reddit blocks the `*.json` endpoints from most datacenter IP ranges (403 Blocked)
but still serves `/<sub>/hot/.rss` from the same edge, so we parse the Atom feed
instead. The feed does not expose `score` or `flair`; downstream evaluators
handle `score=0` / `flair=None` gracefully.
"""
from __future__ import annotations

import html
import logging
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime

import httpx

LOGGER = logging.getLogger("market_digest_bot.meme_fetcher")

_REDDIT_RSS_URL = "https://www.reddit.com/r/{subreddit}/{sort}/.rss"
# Reddit blocks generic User-Agents. Per the Reddit API wiki, UA must be unique
# and descriptive: "<platform>:<app-id>:<version> (by /u/<username>)".
_USER_AGENT = os.getenv("REDDIT_USER_AGENT", "").strip() or "python:market-digest-bot:1.0 (by /u/your-reddit-username)"
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif")
_ATOM_NS = {
    "a": "http://www.w3.org/2005/Atom",
    "media": "http://search.yahoo.com/mrss/",
}
_IMG_SRC_RE = re.compile(r'<img[^>]+src="([^"]+)"', re.IGNORECASE)
_IMAGE_HOSTS = (
    "i.redd.it",
    "preview.redd.it",
    "external-preview.redd.it",
    "b.thumbs.redditmedia.com",
    "i.imgur.com",
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


@dataclass(slots=True)
class RedditPost:
    post_id: str
    title: str
    subreddit: str
    permalink: str        # e.g. /r/formula1/comments/abc/...
    image_url: str | None
    flair: str | None     # always None under RSS — kept for API stability
    score: int            # always 0 under RSS — kept for API stability
    created_utc: float
    selftext: str
    is_self: bool
    link_url: str | None  # external URL for link posts


async def fetch_subreddit_posts(
    client: httpx.AsyncClient,
    subreddit: str,
    *,
    sort: str = "hot",
    limit: int = 50,
    require_image: bool = False,
    max_age_hours: float | None = None,
) -> list[RedditPost]:
    """Return posts from a subreddit's Atom feed, filtered by age and image requirement.

    The Atom feed does not expose scores, so popularity filtering relies on
    `sort="hot"` on Reddit's side.
    """
    url = _REDDIT_RSS_URL.format(subreddit=subreddit, sort=sort)
    try:
        response = await client.get(
            url,
            params={"limit": limit},
            headers={"User-Agent": _USER_AGENT},
            timeout=15,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        LOGGER.warning("RSS network error for r/%s %s: %s", subreddit, sort, exc)
        return []

    if response.status_code != 200:
        note = ""
        if response.status_code in (403, 429):
            note = " — Reddit may be rate-limiting the datacenter IP"
        LOGGER.warning(
            "Reddit RSS returned HTTP %s for r/%s %s%s (body prefix: %r)",
            response.status_code, subreddit, sort, note, response.text[:200],
        )
        return []

    posts = _parse_atom_feed(response.content, subreddit)

    if max_age_hours is not None:
        now_ts = datetime.now().timestamp()
        cutoff = max_age_hours * 3600
        posts = [p for p in posts if (now_ts - p.created_utc) <= cutoff]

    if require_image:
        posts = [p for p in posts if p.image_url]

    return posts


def _parse_atom_feed(xml_bytes: bytes, subreddit: str) -> list[RedditPost]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        LOGGER.warning("Failed to parse Reddit Atom feed for r/%s: %s", subreddit, exc)
        return []

    posts: list[RedditPost] = []
    for entry in root.findall("a:entry", _ATOM_NS):
        try:
            posts.append(_parse_entry(entry, subreddit))
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Skipping malformed Atom entry in r/%s: %s", subreddit, exc)
            continue
    return posts


def _parse_entry(entry: ET.Element, subreddit: str) -> RedditPost:
    id_el = entry.find("a:id", _ATOM_NS)
    title_el = entry.find("a:title", _ATOM_NS)
    link_el = entry.find("a:link", _ATOM_NS)
    updated_el = entry.find("a:updated", _ATOM_NS)
    content_el = entry.find("a:content", _ATOM_NS)
    thumb_el = entry.find("media:thumbnail", _ATOM_NS)

    raw_id = (id_el.text if id_el is not None else "") or ""
    post_id = raw_id.removeprefix("t3_")

    title = (title_el.text if title_el is not None else "") or ""

    href = link_el.get("href") if link_el is not None else ""
    permalink = href or ""
    if permalink.startswith("https://www.reddit.com"):
        permalink = permalink[len("https://www.reddit.com"):]

    created_utc = 0.0
    if updated_el is not None and updated_el.text:
        try:
            created_utc = datetime.fromisoformat(updated_el.text).timestamp()
        except ValueError:
            pass

    content_html = (content_el.text if content_el is not None else "") or ""

    image_url: str | None = None
    if thumb_el is not None:
        thumb_url = thumb_el.get("url")
        if thumb_url:
            image_url = html.unescape(thumb_url)
    if image_url is None:
        image_url = _extract_image_from_content_html(content_html)

    selftext = _strip_html(content_html)

    return RedditPost(
        post_id=post_id,
        title=title,
        subreddit=subreddit,
        permalink=permalink,
        image_url=image_url,
        flair=None,
        score=0,
        created_utc=created_utc,
        selftext=selftext,
        is_self=False,
        link_url=None,
    )


def _extract_image_from_content_html(content_html: str | None) -> str | None:
    if not content_html:
        return None
    urls = [html.unescape(m) for m in _IMG_SRC_RE.findall(content_html)]
    # Prefer known Reddit/imgur image hosts; fall back to any URL with an image extension.
    for url in urls:
        if any(host in url.lower() for host in _IMAGE_HOSTS):
            return url
    for url in urls:
        path = url.split("?", 1)[0].lower()
        if path.endswith(_IMAGE_EXTENSIONS):
            return url
    return None


def _strip_html(content_html: str) -> str:
    if not content_html:
        return ""
    no_tags = _TAG_RE.sub(" ", content_html)
    unescaped = html.unescape(no_tags)
    return _WS_RE.sub(" ", unescaped).strip()
