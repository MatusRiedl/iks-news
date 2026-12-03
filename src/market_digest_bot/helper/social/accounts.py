"""The sources that need the owner's sign-in: TikTok, Instagram and X. Each gives profile numbers and a
profile link only; the card's videos come from YouTube, and these platforms carry the same clips.

Built from the platforms' own API docs (`docs/notes/social-auth.md` in the private notes). Each parses
defensively: a missing field drops that number instead of failing the whole row.

- TikTok (Display API): a 2-hour access token from a refresh token that is replaced on every refresh.
- Instagram (API with Instagram Login): one 60-day token that the bot renews every week.
- X (API v2, OAuth 2.0): like TikTok. A profile read costs money, so it runs once a day and its result is
  kept on disk, so a restart does not read again.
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
from .sources import Snapshot, SourceError, _count, describe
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
X_LOOKUP_EVERY_SECONDS = 86400
_CADENCE_SLACK_SECONDS = 60
# OAuth errors that mean the stored sign-in (or the app's credentials) will not work again. Anything else,
# such as server_error or temporarily_unavailable, is tried again next poll.
REFUSAL_CODES = frozenset({"invalid_grant", "invalid_client", "unauthorized_client"})

_CODE = re.compile(r"[A-Za-z0-9_.]{1,60}")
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
    # username and profile_deep_link need the user.info.profile scope, the counts user.info.stats.
    USER_FIELDS = "username,profile_deep_link,follower_count,likes_count,video_count"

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
        data = await self._call("GET", "/user/info/", token, params={"fields": self.USER_FIELDS})
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        counts = tuple(
            (name, value) for name, value in (
                ("followers", _count(user.get("follower_count"))),
                ("likes", _count(user.get("likes_count"))),
                ("videos", _count(user.get("video_count"))),
            ) if value is not None
        )
        return Snapshot(self.platform, counts, profile_url=tiktok_profile(user))


def tiktok_profile(user: dict[str, Any]) -> str | None:
    username = user.get("username")
    if isinstance(username, str) and _HANDLE.fullmatch(username):
        return f"https://www.tiktok.com/@{username}"
    return _https(user.get("profile_deep_link"))


# --- Instagram ------------------------------------------------------------------------


def _graph_code(body: dict[str, Any]) -> int | None:
    error = body.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


class InstagramSource:
    """Profile counts. Instagram documents the token only as the `access_token` query parameter; the httpx
    log masks it and errors are reduced to codes."""

    platform = "instagram"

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
        counts = tuple(
            (name, value) for name, value in (
                ("followers", _count(me.get("followers_count"))), ("posts", _count(me.get("media_count"))),
            ) if value is not None
        )
        username = me.get("username")
        profile = f"https://www.instagram.com/{username}/" \
            if isinstance(username, str) and _HANDLE.fullmatch(username) else None
        return Snapshot(self.platform, counts, profile_url=profile)

# --- X ----------------------------------------------------------------------------------


class XSource:
    """Followers and posts from one profile read a day (about $0.01 each). Between reads the last numbers
    are kept in `memo_path`, so a restart does not read (or pay) again."""

    platform = "x"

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
        if self._since("lookup_at", now) >= X_LOOKUP_EVERY_SECONDS - _CADENCE_SLACK_SECONDS:
            token = await self.auth.access_token()
            self.notice = expiry_notice(self.auth.expires_at, now)
            await self._lookup(token, now)
        return Snapshot(self.platform, self._counts(), profile_url=self._profile())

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
            "username": user.get("username") if isinstance(user.get("username"), str) else None,
            "counts": [[name, value] for name, value in (("followers", followers), ("posts", posts))
                       if value is not None],
            "lookup_at": now,
        })
        self._save_memo()
