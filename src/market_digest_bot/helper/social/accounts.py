"""The sources that need the owner's sign-in: TikTok, Instagram and X.

Built from the platforms' own API docs (`docs/notes/social-auth.md` in the private notes). Each parses
defensively: a missing field drops that number or item instead of failing the whole row.

- TikTok (Display API): a 2-hour access token from a refresh token that is replaced on every refresh.
- Instagram (API with Instagram Login): one 60-day token that the bot renews every week.
- X (API v2, OAuth 2.0): like TikTok. Reads cost money, so posts are read hourly and the follower count daily,
  and the times are kept on disk so a restart does not read again.
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from ...storage import atomic_write_json
from .sources import RECENT_ITEMS, Item, Snapshot, SourceError, _count, _iso_time, describe
from .tokens import TokenStore, expiry_notice

LOGGER = logging.getLogger(__name__)

TIKTOK_API = "https://open.tiktokapis.com/v2"
INSTAGRAM_API = "https://graph.instagram.com/v27.0"
INSTAGRAM_REFRESH_URL = "https://graph.instagram.com/refresh_access_token"
X_API = "https://api.x.com/2"
X_TOKEN_URL = "https://api.x.com/2/oauth2/token"

ACCESS_MARGIN_SECONDS = 300  # refresh an access token this long before it runs out
INSTAGRAM_LIFE_SECONDS = 60 * 86400
INSTAGRAM_FIRST_REFRESH_SECONDS = 86400  # Instagram renews only tokens at least a day old
INSTAGRAM_REFRESH_EVERY_SECONDS = 7 * 86400
REFRESH_RETRY_SECONDS = 6 * 3600
INSIGHTS_PAUSE_SECONDS = 86400  # after a refused views request, don't ask again for a day
X_POSTS_EVERY_SECONDS = 3600
X_LOOKUP_EVERY_SECONDS = 86400
_CADENCE_SLACK_SECONDS = 60
# OAuth errors that mean the stored sign-in (or the app's credentials) will not work again. Anything else,
# such as server_error or temporarily_unavailable, is tried again next poll.
REFUSAL_CODES = frozenset({"invalid_grant", "invalid_client", "unauthorized_client"})

_URL = re.compile(r"https?://\S+")
_CODE = re.compile(r"[A-Za-z0-9_.]{1,60}")
_TIKTOK_PROFILE = re.compile(r"^https://(?:www\.)?tiktok\.com/@([A-Za-z0-9_.]+)/")
_HANDLE = re.compile(r"[A-Za-z0-9_.]{1,40}")


class SignInRefused(SourceError):
    """The platform rejected the stored sign-in; the owner has to sign in again (see /helper_status)."""


def _body(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _code(value: Any) -> str | None:
    """An error code from a response, only if it looks like one (never free text that could echo input)."""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


def _https(value: Any) -> str | None:
    return value if isinstance(value, str) and value.startswith("https://") else None


def first_line(text: str) -> str:
    """The first line of a caption that has words in it, without links."""
    for line in text.splitlines():
        cleaned = " ".join(_URL.sub(" ", line).split())
        if cleaned:
            return cleaned
    return ""


# --- Refresh tokens (TikTok, X) ---------------------------------------------------------


class RotatingSignIn:
    """Access tokens from a refresh token that the platform replaces on every refresh. The new refresh
    token is saved before the access token is used. Only a clear refusal (an OAuth code in REFUSAL_CODES,
    or HTTP 401) stops the source until the helper restarts; anything else is tried again next poll."""

    def __init__(
        self,
        *,
        platform: str,
        name: str,
        store: TokenStore,
        env_token: str,
        request: Callable[[str], Any],
        clock: Callable[[], float],
    ) -> None:
        self.platform = platform
        self.name = name
        self.store = store
        self.env_token = env_token
        self._request = request  # refresh token -> awaitable httpx.Response
        self._clock = clock
        self._access: str | None = None
        self._access_until = 0.0
        self.refused: str | None = None

    @property
    def expires_at(self) -> float | None:
        return self.store.get(self.platform, self.env_token).expires_at

    def drop_access(self) -> None:
        self._access = None

    async def access_token(self) -> str:
        if self.refused:
            raise SignInRefused(self.refused)
        now = self._clock()
        if self._access and now < self._access_until - ACCESS_MARGIN_SECONDS:
            return self._access
        record = self.store.get(self.platform, self.env_token)
        try:
            response = await self._request(record.token)
        except httpx.HTTPError as exc:
            raise SourceError(f"{self.name} sign-in refresh failed ({describe(exc)})") from None
        body = _body(response)
        status = response.status_code
        error = _code(body.get("error"))
        access = body.get("access_token")
        if status < 300 and not error and isinstance(access, str) and access:
            life = _count(body.get("refresh_expires_in"))  # TikTok says; X doesn't
            refresh = body.get("refresh_token")
            self.store.update(self.platform, refresh if isinstance(refresh, str) else None,
                              now + life if life else None)
            self._access = access
            self._access_until = now + (_count(body.get("expires_in")) or 3600)
            return access
        reason = error or f"HTTP {status}"
        if error in REFUSAL_CODES or (status == 401 and not error):
            self.refused = f"{self.name} refused the sign-in ({reason}); sign in again"
            LOGGER.error("Social panel: %s", self.refused)
            raise SignInRefused(self.refused)
        raise SourceError(f"{self.name} sign-in refresh failed ({reason})")


# --- TikTok -------------------------------------------------------------------------


class TikTokSource:
    platform = "tiktok"
    VIDEO_FIELDS = "id,title,video_description,create_time,share_url,view_count,cover_image_url"

    def __init__(
        self,
        http: httpx.AsyncClient,
        store: TokenStore,
        client_key: str,
        client_secret: str,
        refresh_token: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.http = http
        self._clock = clock
        self._client_key = client_key
        self._client_secret = client_secret
        self.auth = RotatingSignIn(platform=self.platform, name="TikTok", store=store, env_token=refresh_token,
                                   request=self._refresh, clock=clock)
        self.notice: str | None = None

    @property
    def refused(self) -> str | None:
        return self.auth.refused

    async def _refresh(self, refresh_token: str) -> httpx.Response:
        return await self.http.post(f"{TIKTOK_API}/oauth/token/", data={
            "client_key": self._client_key, "client_secret": self._client_secret,
            "grant_type": "refresh_token", "refresh_token": refresh_token,
        })

    async def _call(self, method: str, path: str, token: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = await self.http.request(method, f"{TIKTOK_API}{path}",
                                               headers={"Authorization": f"Bearer {token}"}, **kwargs)
        except httpx.HTTPError as exc:
            raise SourceError(f"TikTok {describe(exc)}") from None
        body = _body(response)
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        code = _code(error.get("code"))
        if response.status_code == 401 or code == "access_token_invalid":
            self.auth.drop_access()  # the next poll gets a new one
        if response.status_code >= 300 or (code and code != "ok"):
            raise SourceError(f"TikTok {code if code and code != 'ok' else f'HTTP {response.status_code}'}")
        data = body.get("data")
        if not isinstance(data, dict):
            raise SourceError("unexpected TikTok answer")
        return data

    async def fetch(self) -> Snapshot:
        token = await self.auth.access_token()
        self.notice = expiry_notice(self.auth.expires_at, self._clock())
        user_data = await self._call("GET", "/user/info/", token,
                                     params={"fields": "display_name,follower_count,likes_count,video_count"})
        video_data = await self._call("POST", "/video/list/", token, params={"fields": self.VIDEO_FIELDS},
                                      json={"max_count": RECENT_ITEMS})
        user = user_data.get("user") if isinstance(user_data.get("user"), dict) else {}
        counts = tuple(
            (name, value) for name, value in (
                ("followers", _count(user.get("follower_count"))),
                ("likes", _count(user.get("likes_count"))),
                ("videos", _count(user.get("video_count"))),
            ) if value is not None
        )
        items = parse_tiktok_videos(video_data.get("videos"))
        profile = next((f"https://www.tiktok.com/@{m.group(1)}" for item in items
                        if (m := _TIKTOK_PROFILE.match(item.url))), None)
        return Snapshot(self.platform, counts, items, profile)


def parse_tiktok_videos(videos: Any) -> tuple[Item, ...]:
    items = []
    for video in videos if isinstance(videos, list) else []:
        if not isinstance(video, dict):
            continue
        video_id, url, created = str(video.get("id") or ""), _https(video.get("share_url")), _count(video.get("create_time"))
        if not video_id or url is None or created is None:
            continue
        description = str(video.get("video_description") or "")
        title = " ".join(str(video.get("title") or "").split()) or first_line(description)
        items.append(Item(
            platform="tiktok", id=video_id, title=title, url=url, published=float(created),
            views=_count(video.get("view_count")), caption=f"{title}\n{description}".strip(),
            thumbnail=_https(video.get("cover_image_url")),
        ))
    items.sort(key=lambda item: item.published, reverse=True)
    return tuple(items[:RECENT_ITEMS])


# --- Instagram ------------------------------------------------------------------------


def _graph_code(body: dict[str, Any]) -> int | None:
    error = body.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


class InstagramSource:
    """Profile counts, the newest Reels and their views. Instagram documents the token only as the
    `access_token` query parameter; the httpx log masks it and errors are reduced to codes."""

    platform = "instagram"
    MEDIA_FIELDS = "id,caption,media_type,media_product_type,permalink,timestamp,thumbnail_url,like_count"
    # Instagram's reference marks caption and media_product_type for Facebook Login only; without them a
    # Reel is a VIDEO and has no title to match across platforms.
    BASIC_MEDIA_FIELDS = "id,media_type,permalink,timestamp,thumbnail_url,like_count"

    def __init__(
        self, http: httpx.AsyncClient, store: TokenStore, token: str, clock: Callable[[], float] = time.time
    ) -> None:
        self.http = http
        self.store = store
        self.env_token = token
        self._clock = clock
        self.refused: str | None = None
        self.notice: str | None = None
        self._refresh_tried = 0.0
        self._insights_off_until = 0.0
        self._basic_fields = False

    def _record(self) -> Any:
        return self.store.get(self.platform, self.env_token, life_seconds=INSTAGRAM_LIFE_SECONDS)

    def _refuse(self, body: dict[str, Any]) -> None:
        self.refused = f"Instagram refused the token (error {_graph_code(body)}); make a new one"
        LOGGER.error("Social panel: %s", self.refused)
        raise SignInRefused(self.refused)

    async def _renew(self, now: float) -> None:
        record = self._record()
        since = record.refreshed_at or record.seeded_at
        wait = INSTAGRAM_REFRESH_EVERY_SECONDS if record.refreshed_at else INSTAGRAM_FIRST_REFRESH_SECONDS
        if now - since < wait or now - self._refresh_tried < REFRESH_RETRY_SECONDS:
            return
        self._refresh_tried = now
        try:
            response = await self.http.get(INSTAGRAM_REFRESH_URL,
                                           params={"grant_type": "ig_refresh_token", "access_token": record.token})
        except httpx.HTTPError as exc:
            LOGGER.warning("Instagram token renewal failed (%s); trying again later", describe(exc))
            return
        body = _body(response)
        token, life = body.get("access_token"), _count(body.get("expires_in"))
        if response.status_code < 300 and isinstance(token, str) and token:
            self.store.update(self.platform, token, now + (life or INSTAGRAM_LIFE_SECONDS))
            LOGGER.info("Instagram token renewed")
            return
        if _graph_code(body) == 190:
            self._refuse(body)
        LOGGER.warning("Instagram token renewal failed (HTTP %s, error %s); trying again later",
                       response.status_code, _graph_code(body))

    async def _get(self, path: str, params: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            response = await self.http.get(f"{INSTAGRAM_API}{path}",
                                           params={**params, "access_token": self._record().token})
        except httpx.HTTPError as exc:
            raise SourceError(f"Instagram {describe(exc)}") from None
        body = _body(response)
        if _graph_code(body) == 190:
            self._refuse(body)
        return response.status_code, body

    @staticmethod
    def _reason(status: int, body: dict[str, Any]) -> str:
        code = _graph_code(body)
        return f"Instagram HTTP {status}" + (f" (error {code})" if code is not None else "")

    async def fetch(self) -> Snapshot:
        if self.refused:
            raise SignInRefused(self.refused)
        now = self._clock()
        await self._renew(now)
        self.notice = expiry_notice(self._record().expires_at, now)
        status, me = await self._get("/me", {"fields": "user_id,username,followers_count,media_count"})
        if status >= 300:
            raise SourceError(self._reason(status, me))
        media = await self._media()
        reels = [m for m in media if _is_reel(m)][:RECENT_ITEMS]
        views = await self._views([str(m.get("id")) for m in reels], now)
        items = parse_instagram_reels(reels, views)
        counts = tuple(
            (name, value) for name, value in (
                ("followers", _count(me.get("followers_count"))), ("posts", _count(me.get("media_count"))),
            ) if value is not None
        )
        username = me.get("username")
        profile = f"https://www.instagram.com/{username}/" \
            if isinstance(username, str) and _HANDLE.fullmatch(username) else None
        return Snapshot(self.platform, counts, items, profile)

    async def _media(self) -> list[dict[str, Any]]:
        fields = self.BASIC_MEDIA_FIELDS if self._basic_fields else self.MEDIA_FIELDS
        status, body = await self._get("/me/media", {"fields": fields, "limit": "20"})
        if status == 400 and not self._basic_fields:
            self._basic_fields = True
            LOGGER.warning("Instagram refused the caption fields (%s); Reels show without titles",
                           self._reason(status, body))
            status, body = await self._get("/me/media", {"fields": self.BASIC_MEDIA_FIELDS, "limit": "20"})
        if status >= 300:
            raise SourceError(self._reason(status, body))
        data = body.get("data")
        return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []

    async def _views(self, media_ids: list[str], now: float) -> dict[str, int]:
        """Views per Reel. Instagram marks the metric 'in development'; after a refusal the card shows likes."""
        views: dict[str, int] = {}
        if now < self._insights_off_until:
            return views
        for media_id in media_ids:
            status, body = await self._get(f"/{media_id}/insights", {"metric": "views"})
            value = _insight_value(body) if status < 300 else None
            if value is None:
                self._insights_off_until = now + INSIGHTS_PAUSE_SECONDS
                LOGGER.warning("Instagram views unavailable (%s); showing likes until tomorrow",
                               self._reason(status, body))
                break
            views[media_id] = value
        return views


def _is_reel(media: dict[str, Any]) -> bool:
    product = media.get("media_product_type")
    if product is not None:
        return product == "REELS"
    return media.get("media_type") == "VIDEO"


def _insight_value(body: dict[str, Any]) -> int | None:
    data = body.get("data")
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        return None
    metric = data[0]
    values = metric.get("values")
    if isinstance(values, list) and values and isinstance(values[0], dict):
        return _count(values[0].get("value"))
    total = metric.get("total_value")
    return _count(total.get("value")) if isinstance(total, dict) else None


def parse_instagram_reels(reels: list[dict[str, Any]], views: dict[str, int]) -> tuple[Item, ...]:
    items = []
    for media in reels:
        media_id, url = str(media.get("id") or ""), _https(media.get("permalink"))
        if not media_id or url is None:
            continue
        try:
            published = _iso_time(media.get("timestamp"))
        except (SourceError, ValueError):
            continue
        caption = str(media.get("caption") or "")
        items.append(Item(
            platform="instagram", id=media_id, title=first_line(caption) or "Instagram Reel", url=url,
            published=published, views=views.get(media_id), caption=caption,
            thumbnail=_https(media.get("thumbnail_url")), likes=_count(media.get("like_count")),
        ))
    items.sort(key=lambda item: item.published, reverse=True)
    return tuple(items)


# --- X ----------------------------------------------------------------------------------


class XSource:
    """Followers and the newest posts. A post never starts an entry on the card; it joins a clip it matches.
    Costs (owned reads): about $0.001 per post read and $0.010 per profile lookup, X dedupes per day."""

    platform = "x"
    # X's guides say tweet.fields, its OpenAPI spec says post.fields. A wrong name may be refused (400) or
    # ignored (posts without created_at), so the other name is tried in both cases and the one that works kept.
    POST_FIELDS = ("tweet.fields", "post.fields")

    def __init__(
        self,
        http: httpx.AsyncClient,
        store: TokenStore,
        client_id: str,
        client_secret: str | None,
        refresh_token: str,
        memo_path: Path,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.http = http
        self._clock = clock
        self._client_id = client_id
        self._client_secret = client_secret
        self.auth = RotatingSignIn(platform=self.platform, name="X", store=store, env_token=refresh_token,
                                   request=self._refresh, clock=clock)
        self.memo_path = memo_path
        self.memo = self._load_memo()
        self.notice: str | None = None

    @property
    def refused(self) -> str | None:
        return self.auth.refused

    async def _refresh(self, refresh_token: str) -> httpx.Response:
        data = {"grant_type": "refresh_token", "refresh_token": refresh_token}
        if self._client_secret:  # a confidential (Web App) client: Basic auth, no client_id in the body
            return await self.http.post(X_TOKEN_URL, data=data, auth=(self._client_id, self._client_secret))
        return await self.http.post(X_TOKEN_URL, data={**data, "client_id": self._client_id})

    def _load_memo(self) -> dict[str, Any]:
        try:
            memo = json.loads(self.memo_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            LOGGER.warning("Could not read %s; X reads start fresh", self.memo_path)
            return {}
        return memo if isinstance(memo, dict) else {}

    def _save_memo(self) -> None:
        try:
            atomic_write_json(self.memo_path, self.memo)
        except OSError:
            LOGGER.warning("Could not save %s", self.memo_path)

    def _counts(self) -> tuple[tuple[str, int], ...] | None:
        counts = self.memo.get("counts")
        if not isinstance(counts, list):
            return None
        return tuple((str(name), int(value)) for name, value in counts
                     if isinstance(value, int) and not isinstance(value, bool))

    def _profile(self) -> str | None:
        username = self.memo.get("username")
        return f"https://x.com/{username}" if isinstance(username, str) and _HANDLE.fullmatch(username) else None

    def _since(self, key: str, now: float) -> float:
        value = self.memo.get(key)
        return now - value if isinstance(value, (int, float)) else float("inf")

    async def fetch(self) -> Snapshot:
        now = self._clock()
        lookup_due = not self.memo.get("user_id") or self._since("lookup_at", now) >= \
            X_LOOKUP_EVERY_SECONDS - _CADENCE_SLACK_SECONDS
        posts_due = self._since("posts_at", now) >= X_POSTS_EVERY_SECONDS - _CADENCE_SLACK_SECONDS
        if not lookup_due and not posts_due:
            return Snapshot(self.platform, self._counts(), None, self._profile())
        token = await self.auth.access_token()
        self.notice = expiry_notice(self.auth.expires_at, now)
        if lookup_due:
            await self._lookup(token, now)
        items = await self._posts(token, now) if posts_due else None
        return Snapshot(self.platform, self._counts(), items, self._profile())

    async def _get(self, path: str, token: str, params: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            response = await self.http.get(f"{X_API}{path}", params=params,
                                           headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise SourceError(f"X {describe(exc)}") from None
        if response.status_code == 401:
            self.auth.drop_access()
        return response.status_code, _body(response)

    @staticmethod
    def _reason(status: int, body: dict[str, Any]) -> str:
        hint = {402: " (out of credits?)", 403: " (no access for this app)", 429: " (rate limit or spending cap)"}
        title = body.get("title")
        detail = f" {title}" if isinstance(title, str) and re.fullmatch(r"[A-Za-z ]{1,40}", title) else ""
        return f"X HTTP {status}{detail}{hint.get(status, '')}"

    async def _lookup(self, token: str, now: float) -> None:
        status, body = await self._get("/users/me", token, {"user.fields": "public_metrics"})
        user = body.get("data")
        if status >= 300 or not isinstance(user, dict) or not user.get("id"):
            raise SourceError(self._reason(status, body))
        metrics = user.get("public_metrics") if isinstance(user.get("public_metrics"), dict) else {}
        followers = _count(metrics.get("followers_count"))
        posts = _count(metrics.get("post_count"))
        if posts is None:
            posts = _count(metrics.get("tweet_count"))
        self.memo.update({
            "user_id": str(user["id"]),
            "username": user.get("username") if isinstance(user.get("username"), str) else None,
            "counts": [[name, value] for name, value in (("followers", followers), ("posts", posts))
                       if value is not None],
            "lookup_at": now,
        })
        self._save_memo()

    async def _posts(self, token: str, now: float) -> tuple[Item, ...]:
        names = list(self.POST_FIELDS)
        if self.memo.get("fields_param") in names:
            names.remove(self.memo["fields_param"])
            names.insert(0, self.memo["fields_param"])
        status, body = 0, {}
        for attempt, name in enumerate(names):
            params = {"max_results": str(RECENT_ITEMS), name: "created_at,public_metrics"}
            status, body = await self._get(f"/users/{self.memo['user_id']}/tweets", token, params)
            if attempt or not (status == 400 or (status < 300 and _fields_ignored(body))):
                break
        if status >= 300:
            raise SourceError(self._reason(status, body))
        self.memo.update({"fields_param": name, "posts_at": now})
        self._save_memo()
        return parse_x_posts(body.get("data"), self.memo.get("username"))


def _fields_ignored(body: dict[str, Any]) -> bool:
    posts = body.get("data")
    return isinstance(posts, list) and bool(posts) and         not any(isinstance(p, dict) and p.get("created_at") for p in posts)


def parse_x_posts(posts: Any, username: Any) -> tuple[Item, ...]:
    handle = username if isinstance(username, str) and _HANDLE.fullmatch(username) else "i"
    items = []
    for post in posts if isinstance(posts, list) else []:
        if not isinstance(post, dict):
            continue
        post_id, text = str(post.get("id") or ""), str(post.get("text") or "")
        if not post_id.isdigit():
            continue
        try:
            published = _iso_time(post.get("created_at"))
        except (SourceError, ValueError):
            continue
        metrics = post.get("public_metrics") if isinstance(post.get("public_metrics"), dict) else {}
        items.append(Item(
            platform="x", id=post_id, title=first_line(text), url=f"https://x.com/{handle}/status/{post_id}",
            published=published, views=_count(metrics.get("impression_count")), caption=text,
        ))
    items.sort(key=lambda item: item.published, reverse=True)
    return tuple(items[:RECENT_ITEMS])
