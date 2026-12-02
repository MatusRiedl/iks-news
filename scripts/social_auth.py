#!/usr/bin/env python3
"""One-time sign-ins and API shape probes for the helper bot's social card.

Runs on the bot owner's own PC, never on the server. Stdlib plus httpx and python-dotenv.

Usage:
    python scripts/social_auth.py tiktok             sign in to TikTok once, print the refresh token, probe
    python scripts/social_auth.py x                  sign in to X once, print the refresh token, then probe
                                                     (the probe is paid; it asks first)
    python scripts/social_auth.py x --yes            the same without the cost question
    python scripts/social_auth.py probe youtube      shape of channels, playlistItems and videos
    python scripts/social_auth.py probe instagram    shape of /me, /me/media and Reels views insights
    python scripts/social_auth.py --env PATH ...     read the values from PATH (default ./.env.helper)

Values read, by name:
    tiktok      HELPER_TIKTOK_CLIENT_KEY, HELPER_TIKTOK_CLIENT_SECRET, HELPER_TIKTOK_REDIRECT_URI
    x           HELPER_X_CLIENT_ID, HELPER_X_CLIENT_SECRET (empty for a public client), HELPER_X_REDIRECT_URI
    youtube     HELPER_YOUTUBE_API_KEY, HELPER_YOUTUBE_CHANNEL_ID
    instagram   HELPER_INSTAGRAM_TOKEN
A value missing from the env file is asked for with hidden input (getpass).

A probe prints only the shape of each answer: the HTTP status, nested field names, value types and list
lengths. It never prints a token, key, id, URL, handle, caption or count. When a call is refused, the
platform's error text is printed with every loaded value, long number, URL and handle replaced.

The exceptions are the TikTok and X sign-ins: each prints the authorize address to open, and then the new
refresh token once, for the owner to copy into the server's .env.helper. Each probes right after the
sign-in with the fresh access token and never refreshes, because every refresh replaces the refresh token.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import re
import secrets
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx
from dotenv import dotenv_values

DEFAULT_ENV_FILE = ".env.helper"
TIMEOUT_SECONDS = 20.0

TIKTOK_AUTHORIZE_URL = "https://www.tiktok.com/v2/auth/authorize/"
TIKTOK_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
TIKTOK_USER_INFO_URL = "https://open.tiktokapis.com/v2/user/info/"
TIKTOK_VIDEO_LIST_URL = "https://open.tiktokapis.com/v2/video/list/"
TIKTOK_SCOPES = ("user.info.basic", "user.info.stats", "video.list")
TIKTOK_USER_FIELDS = "follower_count,likes_count,video_count,display_name"
TIKTOK_VIDEO_FIELDS = "id,title,video_description,create_time,share_url,view_count,cover_image_url"

YOUTUBE_API = "https://www.googleapis.com/youtube/v3"

# Instagram API with Instagram Login; the docs' examples use this version.
INSTAGRAM_API = "https://graph.instagram.com/v27.0"
INSTAGRAM_PROFILE_FIELDS = "user_id,username,account_type,followers_count,media_count"
INSTAGRAM_MEDIA_FIELDS = "id,caption,media_product_type,media_type,permalink,thumbnail_url,timestamp,like_count"
# caption and media_product_type are documented as "Facebook Login only"; this is the retry without them.
INSTAGRAM_MEDIA_FIELDS_FALLBACK = "id,media_type,permalink,thumbnail_url,timestamp,like_count"

PASTE_MARKER = "---------- Safe to paste back: copy only what is below this line ----------"

X_AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
X_TOKEN_URL = "https://api.x.com/2/oauth2/token"
X_API = "https://api.x.com/2"
X_SCOPES = ("tweet.read", "users.read", "offline.access")
X_POST_FIELDS = "created_at,public_metrics"
X_PROBE_CALLS = "three calls: /2/users/me, then the newest 5 posts once with post.fields and once with tweet.fields"
X_COST_NOTE = (
    "about $0.015 in X API credits (1 user read, 5 own posts, the repeat deduplicated); "
    "at most about $0.06 if own-post pricing and same-day deduplication both fail to apply"
)


class SignInError(Exception):
    """A step failed. The message is built here and is safe to print."""


# ---------------------------------------------------------------------------
# Env values


class Env:
    """Values from the local env file; a missing one is asked for with hidden input."""

    def __init__(self, values: Mapping[str, str | None], ask: Callable[[str], str] = getpass.getpass) -> None:
        self._values = dict(values)
        self._ask = ask
        # Everything read or received; scrubbed out of any error text before it is printed.
        self.secrets: set[str] = set()

    @classmethod
    def from_file(cls, path: Path, ask: Callable[[str], str] = getpass.getpass) -> Env:
        if path.is_file():
            return cls(dotenv_values(path), ask)
        print("No env file found at the --env path; each value will be asked for.")
        return cls({}, ask)

    def need(self, name: str) -> str:
        value = (self._values.get(name) or "").strip()
        if not value:
            value = self._ask(f"{name} (not in the env file; input is hidden): ").strip()
        if not value:
            raise SignInError(f"{name} is needed and was left empty.")
        self.remember(value)
        return value

    def optional(self, name: str, hint: str) -> str:
        """A value that may be empty. Asked for only when the env file does not name it at all."""
        if name in self._values:
            value = (self._values.get(name) or "").strip()
        else:
            value = self._ask(f"{name} (not in the env file; input is hidden; {hint}): ").strip()
        self.remember(value)
        return value

    def remember(self, *values: object) -> None:
        for value in values:
            if isinstance(value, str) and len(value) >= 4:
                self.secrets.add(value)


# ---------------------------------------------------------------------------
# Safe output

_URL = re.compile(r"https?://\S+")
_HANDLE = re.compile(r"@\w+")
_LONG_NUMBER = re.compile(r"\d{4,}")
# Long runs of token characters that contain a digit (keys, ids, tokens). Permission names have no digit.
_TOKEN_RUN = re.compile(r"(?<![\w.~+/=-])(?=[\w.~+/=-]{20,})(?=[A-Za-z_.~+/=-]*\d)[\w.~+/=-]+")
_SAFE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_SCOPE_NAME = re.compile(r"[a-z0-9_.]+")
_TYPE_ORDER = ("object", "list", "str", "int", "float", "bool", "null")


def scrub(text: object, secret_values: Iterable[str] = (), limit: int = 400) -> str:
    """Error text without secrets, URLs, handles, long numbers or token-like strings, on one line."""
    out = str(text)
    for value in sorted({v for v in secret_values if v and len(v) >= 4}, key=len, reverse=True):
        out = out.replace(value, "<secret>")
    out = _URL.sub("<url>", out)
    out = _HANDLE.sub("<handle>", out)
    out = _TOKEN_RUN.sub("<redacted>", out)
    out = _LONG_NUMBER.sub("<number>", out)
    out = " ".join(out.split())
    return out if len(out) <= limit else out[:limit] + "..."


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):  # before int: bool is an int subclass
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "object"
    return "other"


def _safe_key(key: object) -> str:
    text = str(key)
    return text if _SAFE_KEY.fullmatch(text) else "<key>"


@dataclass
class _Shape:
    types: set[str] = field(default_factory=set)
    lengths: list[int] = field(default_factory=list)
    seen: int = 0
    objects: int = 0  # how often this node was an object, for "(in k of n)" on its keys
    keys: dict[str, _Shape] = field(default_factory=dict)
    items: _Shape | None = None


def _merge(node: _Shape, value: Any) -> None:
    node.seen += 1
    node.types.add(_type_name(value))
    if isinstance(value, dict):
        node.objects += 1
        for key, child in value.items():
            _merge(node.keys.setdefault(_safe_key(key), _Shape()), child)
    elif isinstance(value, list):
        node.lengths.append(len(value))
        if node.items is None:
            node.items = _Shape()
        for item in value:
            _merge(node.items, item)


def _label(node: _Shape) -> str:
    parts = []
    for name in sorted(node.types, key=lambda t: _TYPE_ORDER.index(t) if t in _TYPE_ORDER else len(_TYPE_ORDER)):
        if name == "list":
            low, high = min(node.lengths), max(node.lengths)
            parts.append(f"list[{low}]" if low == high else f"list[{low}..{high}]")
        else:
            parts.append(name)
    return " | ".join(parts)


def shape_lines(payload: Any) -> list[str]:
    """One line per field path: names, types, list lengths and how often a key is present. No values."""
    root = _Shape()
    _merge(root, payload)
    lines: list[str] = []

    def emit(node: _Shape, path: str, parent_objects: int) -> None:
        label = _label(node)
        if parent_objects and node.seen < parent_objects:
            label += f" (in {node.seen} of {parent_objects})"
        lines.append(f"{path or '(body)'}: {label}")
        for key, child in node.keys.items():
            emit(child, f"{path}.{key}" if path else key, node.objects)
        if node.items is not None and node.items.seen:
            emit(node.items, f"{path}[]" if path else "[]", 0)

    emit(root, "", 0)
    return lines


def _problem_type(value: object) -> object:
    """X's problem `type` is a URL; its last part (e.g. client-forbidden) is the useful bit."""
    if isinstance(value, str) and value.startswith("http"):
        return value.rstrip("/").rsplit("/", 1)[-1]
    return value


def error_summary(body: Any) -> str | None:
    """The error fields of a Google, Graph, TikTok or X answer, or None when there are none."""
    if not isinstance(body, dict):
        return None
    found: list[tuple[str, object]] = []

    def take(source: Mapping[str, Any], keys: Iterable[str]) -> None:
        for key in keys:
            value = source.get(key)
            if value not in (None, "") and not isinstance(value, (dict, list)):
                found.append((key, _problem_type(value) if key == "type" else value))

    error = body.get("error")
    if isinstance(error, dict):
        if not (error.get("code") == "ok" and not error.get("message")):  # TikTok's success marker
            take(error, ("type", "status", "code", "error_subcode", "message", "error_user_msg"))
            for item in error.get("errors") or []:  # Google's per-error reasons
                if isinstance(item, dict):
                    take(item, ("reason",))
    elif isinstance(error, str):  # OAuth token endpoints
        found.append(("error", error))
        take(body, ("error_description",))
    if "title" in body or "detail" in body:  # X problem details
        take(body, ("title", "detail", "reason", "type"))
    errors = body.get("errors")
    if isinstance(errors, list):  # X partial errors, also on HTTP 200
        for item in errors[:3]:
            if isinstance(item, dict):
                take(item, ("title", "detail", "message"))
    if not found:
        return None
    return "; ".join(f"{key}: {value}" for key, value in found)


def _api_ok(status: int, body: Any) -> bool:
    if not 200 <= status < 300:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return not isinstance(error, dict) or error.get("code") == "ok"


def report(label: str, response: httpx.Response, secret_values: Iterable[str]) -> tuple[Any, bool]:
    """Print the status and the shape of one answer; return (parsed body, call succeeded)."""
    print(f"\n== {label}: HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError:
        content_type = response.headers.get("content-type", "unknown").split(";")[0]
        print(f"  body is not JSON ({scrub(content_type)})")
        return None, False
    for line in shape_lines(body):
        print(f"  {line}")
    summary = error_summary(body)
    if summary:
        print(f"  error: {scrub(summary, secret_values)}")
    return body, _api_ok(response.status_code, body)


def _dig(value: Any, *path: str | int) -> Any:
    for step in path:
        if isinstance(step, int) and isinstance(value, list) and -len(value) <= step < len(value):
            value = value[step]
        elif isinstance(step, str) and isinstance(value, dict):
            value = value.get(step)
        else:
            return None
    return value


# ---------------------------------------------------------------------------
# TikTok sign-in


def tiktok_authorize_url(client_key: str, redirect_uri: str, state: str) -> str:
    query = urlencode(
        {
            "client_key": client_key,
            "scope": ",".join(TIKTOK_SCOPES),
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "state": state,
        },
        safe=",",
    )
    return f"{TIKTOK_AUTHORIZE_URL}?{query}"


def parse_redirect(pasted: str, expected_state: str, platform: str = "TikTok") -> str:
    """The URL-decoded authorization code from the address the platform redirected to."""
    params = parse_qs(urlsplit(pasted.strip()).query)

    def first(name: str) -> str:
        return (params.get(name) or [""])[0]

    if first("error"):
        detail = first("error_description")
        suffix = f" ({scrub(detail)})" if detail else ""
        raise SignInError(f"{platform} refused the sign-in: {scrub(first('error'))}{suffix}")
    state = first("state")
    if not state or not hmac.compare_digest(state, expected_state):
        raise SignInError("The state in the pasted address does not match this run. Start again with a fresh link.")
    code = first("code")
    if not code:
        raise SignInError("No code in the pasted address. Copy the whole address bar after approving.")
    return code


def tiktok_exchange_code(
    client: httpx.Client, *, client_key: str, client_secret: str, code: str, redirect_uri: str
) -> dict[str, Any]:
    response = client.post(
        TIKTOK_TOKEN_URL,
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded", "Cache-Control": "no-cache"},
    )
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not body.get("access_token") or not body.get("refresh_token"):
        summary = error_summary(body) or "no tokens in the answer"
        secret_values = (client_key, client_secret, code, redirect_uri)
        raise SignInError(f"Token exchange failed: HTTP {response.status_code}; {scrub(summary, secret_values)}")
    return body


def _scope_lines(granted: list[str], wanted: Iterable[str]) -> list[str]:
    lines = [f"Granted scopes: {', '.join(granted) or 'none listed'}"]
    missing = [s for s in wanted if s not in granted]
    if missing:
        lines.append(f"WARNING: not granted: {', '.join(missing)}. The card needs all of them; sign in again.")
    return lines


def refresh_token_lines(tokens: Mapping[str, Any], now: datetime) -> list[str]:
    granted = [s for s in str(tokens.get("scope") or "").split(",") if _SCOPE_NAME.fullmatch(s)]
    seconds = tokens.get("refresh_expires_in")
    if isinstance(seconds, str) and seconds.isdigit():
        seconds = int(seconds)
    if isinstance(seconds, int) and not isinstance(seconds, bool):
        expires = (now + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M UTC")
    else:
        expires = "unknown (no refresh_expires_in in the answer)"
    return [
        "",
        "TikTok sign-in done.",
        *_scope_lines(granted, TIKTOK_SCOPES),
        f"Refresh token (shown only now; it expires {expires}):",
        "",
        str(tokens["refresh_token"]),
        "",
        "Put it in the server's .env.helper as HELPER_TIKTOK_REFRESH_TOKEN=<token>, then recreate the helper.",
        "TikTok replaces the refresh token on every refresh, so do not refresh it just to test.",
        "Refreshing does not move that date: TikTok's docs count the 180 days from this first sign-in,",
        "so run this sign-in again before then.",
    ]


def run_tiktok(
    env: Env,
    client: httpx.Client,
    *,
    read_line: Callable[[str], str] = input,
    state: str | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> int:
    client_key = env.need("HELPER_TIKTOK_CLIENT_KEY")
    client_secret = env.need("HELPER_TIKTOK_CLIENT_SECRET")
    redirect_uri = env.need("HELPER_TIKTOK_REDIRECT_URI")
    state = state or secrets.token_urlsafe(24)

    print("1. Open this address in a browser signed in to the TikTok account, and approve:")
    print()
    print(tiktok_authorize_url(client_key, redirect_uri, state))
    print()
    print("2. TikTok then sends the browser to the redirect page. The page may not exist; that is fine.")
    pasted = read_line("   Paste the full address from the address bar: ")
    code = parse_redirect(pasted, state)
    env.remember(code)

    tokens = tiktok_exchange_code(
        client, client_key=client_key, client_secret=client_secret, code=code, redirect_uri=redirect_uri
    )
    env.remember(tokens.get("access_token"), tokens.get("refresh_token"), tokens.get("open_id"))
    for line in refresh_token_lines(tokens, now()):
        print(line)

    print(f"\n{PASTE_MARKER}")
    print("Probing TikTok with the fresh access token (shapes only):")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    try:
        response = client.get(TIKTOK_USER_INFO_URL, params={"fields": TIKTOK_USER_FIELDS}, headers=headers)
        _, user_ok = report("TikTok GET /v2/user/info/", response, env.secrets)
        response = client.post(
            TIKTOK_VIDEO_LIST_URL, params={"fields": TIKTOK_VIDEO_FIELDS}, json={"max_count": 10}, headers=headers
        )
        _, videos_ok = report("TikTok POST /v2/video/list/", response, env.secrets)
    except httpx.HTTPError as exc:
        print(f"\nA probe call failed ({type(exc).__name__}). The refresh token above is still the one to keep.")
        return 1
    return 0 if user_ok and videos_ok else 1


# ---------------------------------------------------------------------------
# YouTube


def probe_youtube(env: Env, client: httpx.Client) -> int:
    key = env.need("HELPER_YOUTUBE_API_KEY")
    channel_id = env.need("HELPER_YOUTUBE_CHANNEL_ID")

    response = client.get(
        f"{YOUTUBE_API}/channels", params={"part": "snippet,statistics,contentDetails", "id": channel_id, "key": key}
    )
    channels, ok = report("YouTube channels.list", response, env.secrets)
    uploads = _dig(channels, "items", 0, "contentDetails", "relatedPlaylists", "uploads")
    if not isinstance(uploads, str) or not uploads:
        print("\nNo uploads playlist in the answer; stopping here.")
        return 1
    env.remember(uploads)

    response = client.get(
        f"{YOUTUBE_API}/playlistItems",
        params={"part": "snippet,contentDetails", "playlistId": uploads, "maxResults": 5, "key": key},
    )
    playlist, playlist_ok = report("YouTube playlistItems.list (uploads, maxResults 5)", response, env.secrets)
    video_ids = [
        video_id
        for item in _dig(playlist, "items") or []
        if isinstance(video_id := _dig(item, "contentDetails", "videoId"), str) and video_id
    ]
    if not video_ids:
        print("\nNo video ids in the uploads playlist; videos.list skipped.")
        return 0 if ok and playlist_ok else 1
    env.remember(*video_ids)

    response = client.get(
        f"{YOUTUBE_API}/videos",
        params={"part": "snippet,statistics,contentDetails", "id": ",".join(video_ids), "key": key},
    )
    _, videos_ok = report("YouTube videos.list", response, env.secrets)
    return 0 if ok and playlist_ok and videos_ok else 1


# ---------------------------------------------------------------------------
# Instagram (API with Instagram Login)


def newest_reel(items: list[dict[str, Any]]) -> tuple[str, str] | None:
    """(media id, how it was picked) for the newest Reel, or the newest video if the product type is missing."""
    ordered = sorted(items, key=lambda m: str(m.get("timestamp") or ""), reverse=True)
    if any("media_product_type" in m for m in ordered):
        candidates = [m for m in ordered if m.get("media_product_type") == "REELS"]
        how = "media_product_type REELS"
    else:
        candidates = [m for m in ordered if m.get("media_type") == "VIDEO"]
        how = "media_type VIDEO (media_product_type was not returned)"
    for item in candidates:
        media_id = item.get("id")
        if isinstance(media_id, str) and media_id:
            return media_id, how
    return None


def probe_instagram(env: Env, client: httpx.Client) -> int:
    token = env.need("HELPER_INSTAGRAM_TOKEN")
    # The header keeps the token out of request URLs. The docs show it on graph.instagram.com only for POST
    # calls, and access_token in the query for GET calls, so /me settles which one GET accepts.
    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    auth: dict[str, str] = {}

    response = client.get(f"{INSTAGRAM_API}/me", params={"fields": INSTAGRAM_PROFILE_FIELDS}, headers=headers)
    _, profile_ok = report("Instagram GET /me (token in the Authorization header)", response, env.secrets)
    if profile_ok:
        transport = "the Authorization: Bearer header works for GET"
    else:
        print("\nRetrying /me with the token in the access_token query parameter instead.")
        response = client.get(
            f"{INSTAGRAM_API}/me", params={"fields": INSTAGRAM_PROFILE_FIELDS, "access_token": token}
        )
        _, profile_ok = report("Instagram GET /me (token in the query)", response, env.secrets)
        if profile_ok:
            headers, auth = {}, {"access_token": token}
            transport = "the Bearer header was refused; only the access_token query parameter works"
        else:
            transport = "undetermined: /me failed both ways; the errors above say whether the token or something else"
    print(f"  Token transport: {transport}.")

    response = client.get(
        f"{INSTAGRAM_API}/me/media", params={"fields": INSTAGRAM_MEDIA_FIELDS, "limit": 5, **auth}, headers=headers
    )
    media, media_ok = report("Instagram GET /me/media (limit 5)", response, env.secrets)
    if not media_ok:
        print("\nRetrying /me/media without caption and media_product_type (documented as Facebook Login only).")
        response = client.get(
            f"{INSTAGRAM_API}/me/media",
            params={"fields": INSTAGRAM_MEDIA_FIELDS_FALLBACK, "limit": 5, **auth},
            headers=headers,
        )
        media, media_ok = report("Instagram GET /me/media (fallback fields, limit 5)", response, env.secrets)

    items = [m for m in _dig(media, "data") or [] if isinstance(m, dict)]
    env.remember(*(m.get("id") for m in items))
    picked = newest_reel(items)
    if picked is None:
        print("\nNo Reel among the newest items; the views insights call was not made.")
        return 0 if profile_ok and media_ok else 1
    media_id, how = picked
    print(f"\nInsights target: the newest item with {how}.")
    response = client.get(
        f"{INSTAGRAM_API}/{media_id}/insights", params={"metric": "views", **auth}, headers=headers
    )
    _, insights_ok = report("Instagram GET /<media>/insights?metric=views", response, env.secrets)
    if not insights_ok:
        print("  The insights call was refused; the status and message above show which permission it needs.")
    return 0 if profile_ok and media_ok and insights_ok else 1


# ---------------------------------------------------------------------------
# X sign-in (OAuth 2.0 Authorization Code with PKCE) and probe


def pkce_challenge(code_verifier: str) -> str:
    """The S256 code_challenge for a code_verifier (RFC 7636, section 4.2)."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def x_authorize_url(client_id: str, redirect_uri: str, state: str, code_challenge: str) -> str:
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(X_SCOPES),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        },
        quote_via=quote,  # spaces as %20, as in X's examples
    )
    return f"{X_AUTHORIZE_URL}?{query}"


def x_basic_auth(client_id: str, client_secret: str) -> str:
    credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode("ascii")
    return f"Basic {credentials}"


def x_exchange_code(
    client: httpx.Client,
    *,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
) -> dict[str, Any]:
    """A confidential client (secret set) uses HTTP Basic; a public client sends client_id in the body."""
    form = {
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if client_secret:
        headers["Authorization"] = x_basic_auth(client_id, client_secret)
    else:
        form["client_id"] = client_id
    response = client.post(X_TOKEN_URL, data=form, headers=headers)
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not body.get("access_token"):
        summary = scrub(error_summary(body) or "no tokens in the answer", (client_id, client_secret, code, code_verifier))
        message = f"Token exchange failed: HTTP {response.status_code}; {summary}"
        if isinstance(body, dict) and body.get("error") in ("invalid_request", "invalid_grant"):
            message += ". X's code works for only about 30 seconds: run the command again and paste straight away."
        raise SignInError(message)
    if not body.get("refresh_token"):
        raise SignInError("X sent no refresh token, so offline.access was not granted. Run the command again.")
    return body


def x_refresh_token_lines(tokens: Mapping[str, Any]) -> list[str]:
    granted = [s for s in str(tokens.get("scope") or "").split() if _SCOPE_NAME.fullmatch(s)]
    return [
        "",
        "X sign-in done.",
        *_scope_lines(granted, X_SCOPES),
        "Refresh token (shown only now; X's docs say a refresh token lasts about 6 months):",
        "",
        str(tokens["refresh_token"]),
        "",
        "Put it in the server's .env.helper as HELPER_X_REFRESH_TOKEN=<token>, then recreate the helper.",
        "X refresh tokens are single-use: each refresh returns a new one and the old one stops working,",
        "so do not refresh it just to test.",
    ]


def run_x(
    env: Env,
    client: httpx.Client,
    *,
    read_line: Callable[[str], str] = input,
    confirm: Callable[[str], str] = input,
    assume_yes: bool = False,
    state: str | None = None,
    code_verifier: str | None = None,
) -> int:
    # Every question comes before the address: X's code lasts only about 30 seconds after approval.
    client_id = env.need("HELPER_X_CLIENT_ID")
    client_secret = env.optional("HELPER_X_CLIENT_SECRET", "leave empty for a public client")
    redirect_uri = env.need("HELPER_X_REDIRECT_URI")
    if client_secret:
        print("X app type: confidential client (client secret set; HTTP Basic at the token step).")
    else:
        print("X app type: public client (no client secret; client_id goes in the token request).")
    print(f"After the sign-in, a probe can read shapes with the fresh access token: {X_PROBE_CALLS}.")
    print(f"It costs {X_COST_NOTE}.")
    answer = "y" if assume_yes else confirm("Run that paid probe after the sign-in? [y/N] ")
    want_probe = answer.strip().lower() in ("y", "yes")
    state = state or secrets.token_urlsafe(24)
    code_verifier = code_verifier or secrets.token_urlsafe(64)  # 86 characters; RFC 7636 allows 43 to 128
    env.remember(code_verifier)

    print("\n1. Open this address in a browser signed in to the X account, and approve:")
    print()
    print(x_authorize_url(client_id, redirect_uri, state, pkce_challenge(code_verifier)))
    print()
    print("2. X then sends the browser to the redirect page. The page may not exist; that is fine.")
    print("   The code in that address works for only about 30 seconds, so paste it straight away.")
    pasted = read_line("   Paste the full address from the address bar: ")
    code = parse_redirect(pasted, state, platform="X")
    env.remember(code)

    tokens = x_exchange_code(
        client,
        client_id=client_id,
        client_secret=client_secret,
        code=code,
        redirect_uri=redirect_uri,
        code_verifier=code_verifier,
    )
    env.remember(tokens.get("access_token"), tokens.get("refresh_token"))
    for line in x_refresh_token_lines(tokens):
        print(line)
    if not want_probe:
        print("\nNo probe was run, so nothing paid was called.")
        return 0

    print(f"\n{PASTE_MARKER}")
    print("Probing X with the fresh access token (shapes only):")
    try:
        return probe_x(env, client, str(tokens["access_token"]))
    except httpx.HTTPError as exc:
        print(f"\nA probe call failed ({type(exc).__name__}). The refresh token above is still the one to keep.")
        return 1


def _x_refusal_hint(status: int) -> None:
    hints = {
        401: "401: X did not accept the access token. Run the sign-in again.",
        403: "403: X refused this app the endpoint; the error type and reason above say why.",
        429: "429: X's rate limit or usage cap was hit; try again later.",
    }
    if status in hints:
        print(f"  {hints[status]}")


def _post_fields_verdict(body: Any) -> str:
    posts = [post for post in _dig(body, "data") or [] if isinstance(post, dict)]
    if not posts:
        return "no posts in the answer, so the fields could not be checked"
    wanted = X_POST_FIELDS.split(",")
    if all(name in post for post in posts for name in wanted):
        return "created_at and public_metrics came back"
    return "created_at and public_metrics did not come back"


def probe_x(env: Env, client: httpx.Client, access_token: str) -> int:
    """Shapes of /2/users/me and the newest posts. Never refreshes: X refresh tokens are single-use."""
    headers = {"Authorization": f"Bearer {access_token}"}
    response = client.get(f"{X_API}/users/me", params={"user.fields": "public_metrics"}, headers=headers)
    me, ok = report("X GET /2/users/me", response, env.secrets)
    if not ok:
        _x_refusal_hint(response.status_code)
        return 1
    user_id = _dig(me, "data", "id")
    if not isinstance(user_id, str) or not user_id.isdigit():
        print("\nNo user id in the answer; the posts calls were not made.")
        return 1
    env.remember(user_id)

    # The endpoint's OpenAPI spec names the parameter post.fields; X's guides and changelog still write
    # tweet.fields. Asking with each name, and checking the shape, shows which one the API honours.
    verdicts = []
    posts_ok = []
    for name in ("post.fields", "tweet.fields"):
        response = client.get(
            f"{X_API}/users/{user_id}/tweets", params={"max_results": "5", name: X_POST_FIELDS}, headers=headers
        )
        body, ok = report(f"X GET /2/users/<id>/tweets ({name}, max_results 5)", response, env.secrets)
        if not ok:
            _x_refusal_hint(response.status_code)
        posts_ok.append(ok)
        verdicts.append(f"  {name}: HTTP {response.status_code}, {_post_fields_verdict(body) if ok else 'refused'}")
    print("\nFields parameter name check:")
    for line in verdicts:
        print(line)
    return 0 if any(posts_ok) else 1


# ---------------------------------------------------------------------------
# CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="social_auth.py",
        description="One-time sign-ins and API shape probes for the helper bot's social card.",
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=Path(DEFAULT_ENV_FILE),
        help=f"local env file with the values (default: ./{DEFAULT_ENV_FILE})",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tiktok", help="sign in to TikTok once, print the refresh token, then probe")
    x_command = commands.add_parser("x", help="sign in to X once, print the refresh token, then probe (paid)")
    x_command.add_argument("--yes", action="store_true", help="run the paid probe without asking")
    probe = commands.add_parser("probe", help="print the shape of one platform's API answers")
    probe.add_argument("platform", choices=("youtube", "instagram"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(errors="replace")  # a non-ASCII server message must not crash a Windows console
    env = Env.from_file(args.env)
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS) as client:
            if args.command == "tiktok":
                return run_tiktok(env, client)
            if args.command == "x":
                return run_x(env, client, assume_yes=args.yes)
            if args.platform == "youtube":
                return probe_youtube(env, client)
            return probe_instagram(env, client)
    except SignInError as exc:
        print(f"\nStopped: {scrub(exc, env.secrets)}")
        return 1
    except httpx.HTTPError as exc:
        # The exception text can contain the request URL, which carries keys and ids.
        print(f"\nA network call failed ({type(exc).__name__}); details are hidden because they can hold the URL.")
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
        return 130
    except Exception as exc:  # any message could hold a value; show only the class
        print(f"\nUnexpected error ({type(exc).__name__}); details are hidden because they can hold values.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
