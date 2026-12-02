"""Tests for scripts/social_auth.py. No network: every call goes to an httpx.MockTransport.

The PKCE and Basic-auth vectors come from RFC 7636 (Appendix B) and X's OAuth 2.0 docs. Every other value
here is made up.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "social_auth.py"
_spec = importlib.util.spec_from_file_location("social_auth", _SCRIPT)
assert _spec is not None and _spec.loader is not None
sa = importlib.util.module_from_spec(_spec)
# Dataclasses look their module up in sys.modules while the class is built.
sys.modules["social_auth"] = sa
_spec.loader.exec_module(sa)


REDIRECT = "https://example.test/tiktok/callback"
STATE = "fixed-state-for-tests"
CLIENT_KEY = "fake-client-key-0001"
CLIENT_SECRET = "fake-client-secret-0002"
ACCESS = "act.FAKEACCESS000111222333444"
REFRESH = "rft.FAKEREFRESH999888777666555"

Route = Callable[[httpx.Request], httpx.Response]


class Recorder:
    """A MockTransport handler that routes by method and path and keeps every request."""

    def __init__(self, routes: dict[tuple[str, str], Route]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get((request.method, request.url.path))
        if route is None:
            return httpx.Response(404, json={"error": {"message": "no such route in the test"}})
        return route(request)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def reply(status: int, body: object) -> Route:
    return lambda request: httpx.Response(status, json=body)


def no_prompt(prompt: str) -> str:
    raise AssertionError(f"unexpected prompt: {prompt}")


def make_env(values: dict[str, str]) -> object:
    return sa.Env(values, ask=no_prompt)


# ---------------------------------------------------------------------------
# X sign-in (OAuth 2.0 Authorization Code with PKCE) and probe

X_REDIRECT = "https://example.test/x/callback"
X_CLIENT_ID = "fake-x-client-id-0001"
X_CLIENT_SECRET = "fake-x-client-secret-0002"
X_VERIFIER = "fake-x-code-verifier-0003-vvvvvvvvvvvvvvvvvvvvvvvvvvvvvv"
X_CODE = "fake-x-code-0006"
X_ACCESS = "fake-x-access-token-0004"
X_REFRESH = "fake-x-refresh-token-0005"
X_USER_ID = "1234567890123"
X_TOKENS = {
    "token_type": "bearer",
    "expires_in": 7200,
    "access_token": X_ACCESS,
    "refresh_token": X_REFRESH,
    "scope": "tweet.read users.read offline.access",
}
X_PUBLIC_ENV = {"HELPER_X_CLIENT_ID": X_CLIENT_ID, "HELPER_X_CLIENT_SECRET": "", "HELPER_X_REDIRECT_URI": X_REDIRECT}
X_CONFIDENTIAL_ENV = {**X_PUBLIC_ENV, "HELPER_X_CLIENT_SECRET": X_CLIENT_SECRET}
X_ME = {
    "data": {
        "id": X_USER_ID,
        "name": "Sentinel Name",
        "username": "sentinelhandle",
        "public_metrics": {"followers_count": 987654321, "post_count": 4242},
    }
}
X_POSTS = {
    "data": [
        {
            "id": "1999000000000000001",
            "text": "Sentinel post text",
            "created_at": "2026-11-30T10:00:00.000Z",
            "public_metrics": {"impression_count": 987654321, "like_count": 4242},
            "edit_history_tweet_ids": ["1999000000000000001"],
        }
    ],
    "meta": {"result_count": 1, "newest_id": "1999000000000000001"},
}


class TrackingEnv(sa.Env):
    """An Env that records every name the script asks for."""

    def __init__(self, values: dict[str, str]) -> None:
        super().__init__(values, ask=no_prompt)
        self.names: list[str] = []

    def need(self, name: str) -> str:
        self.names.append(name)
        return super().need(name)

    def optional(self, name: str, hint: str) -> str:
        self.names.append(name)
        return super().optional(name, hint)


def x_routes(**overrides: Route) -> dict[tuple[str, str], Route]:
    return {
        ("POST", "/2/oauth2/token"): overrides.get("token", reply(200, X_TOKENS)),
        ("GET", "/2/users/me"): overrides.get("me", reply(200, X_ME)),
        ("GET", f"/2/users/{X_USER_ID}/tweets"): overrides.get("posts", reply(200, X_POSTS)),
    }


def form_of(request: httpx.Request) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(request.content.decode(), strict_parsing=True).items()}


def run_x_flow(recorder: Recorder, env: object, *, answer: str = "y") -> int:
    pasted = f"{X_REDIRECT}?state={STATE}&code={X_CODE}"
    with recorder.client() as client:
        return sa.run_x(
            env,
            client,
            read_line=lambda prompt: pasted,
            confirm=lambda prompt: answer,
            state=STATE,
            code_verifier=X_VERIFIER,
        )


def test_pkce_challenge_matches_rfc7636_example() -> None:
    # RFC 7636, Appendix B.
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert sa.pkce_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_x_basic_auth_matches_documented_example() -> None:
    # The example on X's "Working with confidential clients" section (from RFC 2617).
    assert sa.x_basic_auth("Aladdin", "open sesame") == "Basic QWxhZGRpbjpvcGVuIHNlc2FtZQ=="


def test_x_authorize_url() -> None:
    url = sa.x_authorize_url(X_CLIENT_ID, X_REDIRECT, STATE, "fake-challenge")
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://x.com/i/oauth2/authorize"
    assert parse_qs(parts.query, strict_parsing=True) == {
        "response_type": ["code"],
        "client_id": [X_CLIENT_ID],
        "redirect_uri": [X_REDIRECT],
        "scope": ["tweet.read users.read offline.access"],
        "state": [STATE],
        "code_challenge": ["fake-challenge"],
        "code_challenge_method": ["S256"],
    }
    # parse_qs reads "+" as a space too; X's examples use %20.
    assert "scope=tweet.read%20users.read%20offline.access" in parts.query
    assert "+" not in parts.query


def test_x_public_client_sends_client_id_and_no_probe_when_declined(capsys: pytest.CaptureFixture[str]) -> None:
    recorder = Recorder(x_routes())
    assert run_x_flow(recorder, make_env(X_PUBLIC_ENV), answer="n") == 0

    (token_request,) = recorder.requests  # declined: no paid call
    assert str(token_request.url) == "https://api.x.com/2/oauth2/token"
    assert "authorization" not in token_request.headers
    assert token_request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert form_of(token_request) == {
        "code": X_CODE,
        "grant_type": "authorization_code",
        "redirect_uri": X_REDIRECT,
        "code_verifier": X_VERIFIER,
        "client_id": X_CLIENT_ID,
    }
    out = capsys.readouterr().out
    assert "public client" in out
    assert out.count(X_REFRESH) == 1  # the sign-in still finishes
    assert "No probe was run" in out and sa.PASTE_MARKER not in out


def test_x_confidential_client_uses_basic_auth_without_client_id_in_body() -> None:
    recorder = Recorder(x_routes())
    assert run_x_flow(recorder, make_env(X_CONFIDENTIAL_ENV), answer="n") == 0

    (token_request,) = recorder.requests
    assert token_request.headers["authorization"] == sa.x_basic_auth(X_CLIENT_ID, X_CLIENT_SECRET)
    body = form_of(token_request)
    assert "client_id" not in body and "client_secret" not in body
    assert body["code_verifier"] == X_VERIFIER and body["grant_type"] == "authorization_code"


def test_x_sign_in_prints_refresh_token_once_then_probes(capsys: pytest.CaptureFixture[str]) -> None:
    recorder = Recorder(x_routes())
    env = TrackingEnv(X_CONFIDENTIAL_ENV)
    assert run_x_flow(recorder, env) == 0

    out = capsys.readouterr().out
    address = next(line for line in out.splitlines() if line.startswith(sa.X_AUTHORIZE_URL))
    query = parse_qs(urlsplit(address).query)
    assert query["code_challenge"] == [sa.pkce_challenge(X_VERIFIER)]
    assert query["code_challenge_method"] == ["S256"]
    assert "30 seconds" in out
    assert out.count(X_REFRESH) == 1
    assert out.index(X_REFRESH) < out.index(sa.PASTE_MARKER) < out.index("X GET /2/users/me")
    assert "HELPER_X_REFRESH_TOKEN=<token>" in out
    assert "data.public_metrics.followers_count: int" in out
    assert "data[].public_metrics.like_count: int" in out
    assert "post.fields: HTTP 200, created_at and public_metrics came back" in out
    assert "tweet.fields: HTTP 200, created_at and public_metrics came back" in out
    for leaked in (X_ACCESS, X_CLIENT_SECRET, X_VERIFIER, X_CODE):
        assert leaked not in out
    pasted_back = out[out.index(sa.PASTE_MARKER) :]
    for leaked in (X_REFRESH, X_CLIENT_ID, X_USER_ID, "1999000000000000001", "987654321", "4242", "Sentinel"):
        assert leaked not in pasted_back
    assert "sentinelhandle" not in pasted_back and "example.test" not in pasted_back

    token_request, me, posts_new, posts_old = recorder.requests
    for request in (me, posts_new, posts_old):
        assert request.headers["authorization"] == f"Bearer {X_ACCESS}"
    assert me.url.params["user.fields"] == "public_metrics"
    assert posts_new.url.params["max_results"] == "5"
    assert posts_new.url.params["post.fields"] == "created_at,public_metrics"
    assert "tweet.fields" not in posts_new.url.params
    assert posts_old.url.params["tweet.fields"] == "created_at,public_metrics"
    assert "post.fields" not in posts_old.url.params

    # The bot's refresh token is never read or refreshed: X refresh tokens are single-use.
    assert "HELPER_X_REFRESH_TOKEN" not in env.names
    for request in recorder.requests:
        assert b"refresh_token" not in request.content and "refresh_token" not in str(request.url)


def test_x_questions_come_before_the_address() -> None:
    # The code lasts about 30 seconds, so nothing may wait for input between the paste and the exchange.
    events: list[str] = []
    asked: list[str] = []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        events.append("ask")
        return ""

    def confirm(prompt: str) -> str:
        events.append("confirm")
        return "n"

    def read_line(prompt: str) -> str:
        events.append("paste")
        return f"{X_REDIRECT}?state={STATE}&code={X_CODE}"

    env = sa.Env({"HELPER_X_CLIENT_ID": X_CLIENT_ID, "HELPER_X_REDIRECT_URI": X_REDIRECT}, ask=ask)
    recorder = Recorder(x_routes())
    with recorder.client() as client:
        result = sa.run_x(env, client, read_line=read_line, confirm=confirm, state=STATE, code_verifier=X_VERIFIER)
    assert result == 0
    assert events == ["ask", "confirm", "paste"]
    assert "HELPER_X_CLIENT_SECRET" in asked[0] and "public client" in asked[0]
    assert "client_id" in form_of(recorder.requests[0])  # an empty answer means a public client


def test_x_old_fields_name_refused_is_reported(capsys: pytest.CaptureFixture[str]) -> None:
    def posts(request: httpx.Request) -> httpx.Response:
        if "tweet.fields" in request.url.params:
            return httpx.Response(
                400,
                json={
                    "errors": [{"message": "The query parameters [tweet.fields] is not one of [id,max_results]"}],
                    "title": "Invalid Request",
                    "detail": "One or more parameters to your request was invalid.",
                    "type": "https://api.x.com/2/problems/invalid-request",
                },
            )
        return httpx.Response(200, json=X_POSTS)

    recorder = Recorder(x_routes(posts=posts))
    with recorder.client() as client:
        assert sa.probe_x(make_env({}), client, X_ACCESS) == 0

    out = capsys.readouterr().out
    assert "post.fields: HTTP 200, created_at and public_metrics came back" in out
    assert "tweet.fields: HTTP 400, refused" in out
    assert "title: Invalid Request" in out and "type: invalid-request" in out


def test_x_refusal_prints_title_and_detail(capsys: pytest.CaptureFixture[str]) -> None:
    forbidden = reply(
        403,
        {
            "client_id": "31415926",
            "title": "Client Forbidden",
            "detail": "This app is not allowed to use this endpoint.",
            "reason": "client-not-enrolled",
            "registration_url": "https://example.test/portal",
            "type": "https://api.x.com/2/problems/client-forbidden",
        },
    )
    recorder = Recorder(x_routes(me=forbidden))
    with recorder.client() as client:
        assert sa.probe_x(make_env({}), client, X_ACCESS) == 1

    assert len(recorder.requests) == 1  # no posts calls after a refusal
    out = capsys.readouterr().out
    assert "HTTP 403" in out
    assert "title: Client Forbidden" in out
    assert "detail: This app is not allowed to use this endpoint." in out
    assert "client-not-enrolled" in out and "type: client-forbidden" in out
    assert "403: X refused this app the endpoint" in out
    for leaked in ("31415926", "https://", X_ACCESS):
        assert leaked not in out


def test_x_exchange_failure_points_at_the_short_code_lifetime() -> None:
    recorder = Recorder(
        {
            ("POST", "/2/oauth2/token"): reply(
                400,
                {
                    "error": "invalid_request",
                    "error_description": f"Value passed for the authorization code was invalid. {X_CODE}",
                },
            )
        }
    )
    with recorder.client() as client, pytest.raises(sa.SignInError) as info:
        sa.x_exchange_code(
            client,
            client_id=X_CLIENT_ID,
            client_secret=X_CLIENT_SECRET,
            code=X_CODE,
            redirect_uri=X_REDIRECT,
            code_verifier=X_VERIFIER,
        )
    message = str(info.value)
    assert "HTTP 400" in message and "invalid_request" in message and "30 seconds" in message
    assert X_CODE not in message and X_CLIENT_SECRET not in message


def test_x_public_client_exchange_failure_keeps_the_error_readable() -> None:
    # A public client has an empty secret; scrubbing must not treat "" as a secret.
    recorder = Recorder(
        {("POST", "/2/oauth2/token"): reply(400, {"error": "invalid_grant", "error_description": "Code expired."})}
    )
    with recorder.client() as client, pytest.raises(sa.SignInError) as info:
        sa.x_exchange_code(
            client,
            client_id=X_CLIENT_ID,
            client_secret="",
            code=X_CODE,
            redirect_uri=X_REDIRECT,
            code_verifier=X_VERIFIER,
        )
    message = str(info.value)
    assert "error: invalid_grant" in message and "Code expired." in message and "30 seconds" in message
    assert "<secret>" not in message


def test_x_exchange_without_refresh_token_stops() -> None:
    no_refresh = {key: value for key, value in X_TOKENS.items() if key != "refresh_token"}
    recorder = Recorder({("POST", "/2/oauth2/token"): reply(200, no_refresh)})
    with recorder.client() as client, pytest.raises(sa.SignInError, match="offline.access"):
        sa.x_exchange_code(
            client,
            client_id=X_CLIENT_ID,
            client_secret="",
            code=X_CODE,
            redirect_uri=X_REDIRECT,
            code_verifier=X_VERIFIER,
        )


# ---------------------------------------------------------------------------
# TikTok sign-in


def test_authorize_url() -> None:
    url = sa.tiktok_authorize_url(CLIENT_KEY, REDIRECT, STATE)
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://www.tiktok.com/v2/auth/authorize/"
    assert parse_qs(parts.query, strict_parsing=True) == {
        "client_key": [CLIENT_KEY],
        "scope": ["user.info.basic,user.info.stats,video.list"],
        "response_type": ["code"],
        "redirect_uri": [REDIRECT],
        "state": [STATE],
    }
    assert "code_challenge" not in parts.query


def test_redirect_parsing_returns_decoded_code() -> None:
    pasted = f"  {REDIRECT}?code=abc%2A%214560&scopes=user.info.basic%2Cvideo.list&state={STATE}\n"
    assert sa.parse_redirect(pasted, STATE) == "abc*!4560"


def test_state_mismatch_is_rejected() -> None:
    with pytest.raises(sa.SignInError, match="state"):
        sa.parse_redirect(f"{REDIRECT}?code=abc&state=another-state", STATE)
    with pytest.raises(sa.SignInError, match="state"):
        sa.parse_redirect(f"{REDIRECT}?code=abc", STATE)


def test_redirect_error_and_missing_code() -> None:
    with pytest.raises(sa.SignInError, match="access_denied"):
        sa.parse_redirect(f"{REDIRECT}?error=access_denied&error_description=The+user+said+no&state={STATE}", STATE)
    with pytest.raises(sa.SignInError, match="No code"):
        sa.parse_redirect(f"{REDIRECT}?state={STATE}", STATE)


TOKENS = {
    "access_token": ACCESS,
    "expires_in": 86400,
    "open_id": "fake-open-id-0777",
    "refresh_expires_in": 15552000,
    "refresh_token": REFRESH,
    "scope": "user.info.basic,user.info.stats,video.list",
    "token_type": "Bearer",
}


def test_token_exchange_request_body() -> None:
    recorder = Recorder({("POST", "/v2/oauth/token/"): reply(200, TOKENS)})
    code = sa.parse_redirect(f"{REDIRECT}?code=abc%2A%214560&state={STATE}", STATE)
    with recorder.client() as client:
        tokens = sa.tiktok_exchange_code(
            client, client_key=CLIENT_KEY, client_secret=CLIENT_SECRET, code=code, redirect_uri=REDIRECT
        )
    assert tokens["refresh_token"] == REFRESH

    (request,) = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == "https://open.tiktokapis.com/v2/oauth/token/"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert parse_qs(request.content.decode(), strict_parsing=True) == {
        "client_key": [CLIENT_KEY],
        "client_secret": [CLIENT_SECRET],
        "code": ["abc*!4560"],  # decoded once from the redirect, encoded once for the form
        "grant_type": ["authorization_code"],
        "redirect_uri": [REDIRECT],
    }


def test_token_exchange_failure_is_reported_without_secrets() -> None:
    recorder = Recorder(
        {
            ("POST", "/v2/oauth/token/"): reply(
                400,
                {"error": "invalid_grant", "error_description": "Authorization code is expired.", "log_id": "LOGSENTINEL"},
            )
        }
    )
    with recorder.client() as client, pytest.raises(sa.SignInError) as info:
        sa.tiktok_exchange_code(
            client, client_key=CLIENT_KEY, client_secret=CLIENT_SECRET, code="abc", redirect_uri=REDIRECT
        )
    message = str(info.value)
    assert "HTTP 400" in message and "invalid_grant" in message and "expired" in message
    assert CLIENT_SECRET not in message and "LOGSENTINEL" not in message


def tiktok_routes(user_info: Route) -> dict[tuple[str, str], Route]:
    return {
        ("POST", "/v2/oauth/token/"): reply(200, TOKENS),
        ("GET", "/v2/user/info/"): user_info,
        ("POST", "/v2/video/list/"): reply(
            200,
            {
                "data": {
                    "videos": [
                        {
                            "id": "7400000000000000001",
                            "title": "Sentinel clip",
                            "video_description": "Sentinel description",
                            "create_time": 1764500000,
                            "share_url": "https://example.test/v/1",
                            "view_count": 987654321,
                            "cover_image_url": "https://example.test/c/1.jpg",
                        }
                    ],
                    "cursor": 1764500000000,
                    "has_more": False,
                },
                "error": {"code": "ok", "message": "", "log_id": "LOGSENTINEL"},
            },
        ),
    }


TIKTOK_ENV = {
    "HELPER_TIKTOK_CLIENT_KEY": CLIENT_KEY,
    "HELPER_TIKTOK_CLIENT_SECRET": CLIENT_SECRET,
    "HELPER_TIKTOK_REDIRECT_URI": REDIRECT,
}
FIXED_NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


def test_tiktok_sign_in_prints_refresh_token_once_then_shapes(capsys: pytest.CaptureFixture[str]) -> None:
    user_info = reply(
        200,
        {
            "data": {
                "user": {
                    "follower_count": 987654321,
                    "likes_count": 13579246,
                    "video_count": 4242,
                    "display_name": "Sentinel Display",
                }
            },
            "error": {"code": "ok", "message": "", "log_id": "LOGSENTINEL"},
        },
    )
    recorder = Recorder(tiktok_routes(user_info))
    pasted = f"{REDIRECT}?code=abc%2A%214560&scopes=user.info.basic&state={STATE}"
    with recorder.client() as client:
        result = sa.run_tiktok(
            make_env(TIKTOK_ENV), client, read_line=lambda prompt: pasted, state=STATE, now=lambda: FIXED_NOW
        )
    assert result == 0

    out = capsys.readouterr().out
    assert out.count(REFRESH) == 1
    assert out.index(REFRESH) < out.index(sa.PASTE_MARKER) < out.index("/v2/user/info/")
    assert "2027-05-31 12:00 UTC" in out  # 180 days after FIXED_NOW
    assert "180 days from this first sign-in" in out  # refreshing does not extend it
    assert "HELPER_TIKTOK_REFRESH_TOKEN" in out
    assert "data.user.follower_count: int" in out
    assert "data.videos: list[1]" in out
    for leaked in (ACCESS, "987654321", "13579246", "4242", "Sentinel", "LOGSENTINEL", "7400000000000000001", "1764500000"):
        assert leaked not in out

    _, info_request, list_request = recorder.requests
    assert info_request.headers["Authorization"] == f"Bearer {ACCESS}"
    assert info_request.url.params["fields"] == "follower_count,likes_count,video_count,display_name"
    assert list_request.headers["Authorization"] == f"Bearer {ACCESS}"
    assert list_request.url.params["fields"] == (
        "id,title,video_description,create_time,share_url,view_count,cover_image_url"
    )
    assert json.loads(list_request.content) == {"max_count": 10}


def test_tiktok_probe_failure_keeps_the_refresh_token(capsys: pytest.CaptureFixture[str]) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    recorder = Recorder(tiktok_routes(broken))
    pasted = f"{REDIRECT}?code=abc&state={STATE}"
    with recorder.client() as client:
        result = sa.run_tiktok(
            make_env(TIKTOK_ENV), client, read_line=lambda prompt: pasted, state=STATE, now=lambda: FIXED_NOW
        )
    assert result == 1
    out = capsys.readouterr().out
    assert out.count(REFRESH) == 1
    assert "ConnectError" in out and ACCESS not in out


# ---------------------------------------------------------------------------
# Shape printer and scrubbing


def test_shape_printer_leaks_no_strings_or_numbers() -> None:
    payload = {
        "data": {
            "videos": [
                {
                    "id": "SENTINELID0001",
                    "title": "Sentinel title text",
                    "view_count": 987654321,
                    "cover_image_url": "https://sentinel.example.test/c.jpg",
                    "is_new": True,
                    "score": 4242.75,
                },
                {
                    "id": "SENTINELID0002",
                    "title": "@sentinelhandle",
                    "view_count": 123456789,
                    "cover_image_url": "https://sentinel.example.test/d.jpg",
                    "is_new": False,
                    "score": None,
                },
                {"id": "SENTINELID0003", "title": "x", "view_count": 55555, "is_new": False, "score": 3.25},
            ],
            "has_more": False,
            "cursor": 1733140000000,
        },
        "17841400000000001": {"odd": "sentinel"},
        "nested": [[7, 8], [9]],
    }
    lines = sa.shape_lines(payload)
    text = "\n".join(lines)
    for expected in (
        "(body): object",
        "data.videos: list[3]",
        "data.videos[]: object",
        "data.videos[].view_count: int",
        "data.videos[].cover_image_url: str (in 2 of 3)",
        "data.videos[].is_new: bool",
        "data.videos[].score: float | null",
        "data.has_more: bool",
        "data.cursor: int",
        "<key>: object",
        "nested: list[2]",
        "nested[]: list[1..2]",
        "nested[][]: int",
    ):
        assert expected in lines, expected
    for leaked in (
        "SENTINEL",
        "sentinel",
        "987654321",
        "123456789",
        "4242",
        "55555",
        "3.25",
        "1733140000000",
        "17841400000000001",
        "https",
        "@",
        "7",
        "8",
        "9",
    ):
        assert leaked not in text, leaked


def test_scrub_removes_secrets_ids_urls_and_handles() -> None:
    text = (
        "Object with ID '17841400000000000' does not exist; see https://example.test/a?access_token=zzz "
        "from @someone; token fakeTOKEN1234567890abcdefXYZ; key VALUEFROMENV; "
        "needs instagram_business_manage_insights (#10)"
    )
    out = sa.scrub(text, ["VALUEFROMENV"])
    for leaked in ("17841400000000000", "https", "access_token=zzz", "@someone", "fakeTOKEN1234567890abcdefXYZ", "VALUEFROMENV"):
        assert leaked not in out
    assert "instagram_business_manage_insights" in out and "(#10)" in out


# ---------------------------------------------------------------------------
# YouTube and Instagram probes

YT_ENV = {"HELPER_YOUTUBE_API_KEY": "fake-youtube-key-0001", "HELPER_YOUTUBE_CHANNEL_ID": "UCfakechannel0000000001"}


def test_youtube_probe_chains_the_three_calls(capsys: pytest.CaptureFixture[str]) -> None:
    recorder = Recorder(
        {
            ("GET", "/youtube/v3/channels"): reply(
                200,
                {
                    "items": [
                        {
                            "id": "UCfakechannel0000000001",
                            "snippet": {"title": "Sentinel Channel"},
                            "statistics": {"viewCount": "987654321", "subscriberCount": "4242", "hiddenSubscriberCount": False},
                            "contentDetails": {"relatedPlaylists": {"uploads": "UUfakeuploads0000000001"}},
                        }
                    ]
                },
            ),
            ("GET", "/youtube/v3/playlistItems"): reply(
                200,
                {
                    "items": [
                        {"snippet": {"title": "Sentinel one"}, "contentDetails": {"videoId": "vidSentinel1"}},
                        {"snippet": {"title": "Sentinel two"}, "contentDetails": {"videoId": "vidSentinel2"}},
                    ]
                },
            ),
            ("GET", "/youtube/v3/videos"): reply(
                200,
                {"items": [{"id": "vidSentinel1", "statistics": {"viewCount": "987654321"}, "contentDetails": {"duration": "PT42S"}}]},
            ),
        }
    )
    with recorder.client() as client:
        assert sa.probe_youtube(make_env(YT_ENV), client) == 0

    channels, playlist, videos = (request.url.params for request in recorder.requests)
    assert channels["part"] == "snippet,statistics,contentDetails"
    assert channels["id"] == YT_ENV["HELPER_YOUTUBE_CHANNEL_ID"]
    assert channels["key"] == YT_ENV["HELPER_YOUTUBE_API_KEY"]
    assert playlist["playlistId"] == "UUfakeuploads0000000001" and playlist["maxResults"] == "5"
    assert videos["id"] == "vidSentinel1,vidSentinel2"
    assert videos["part"] == "snippet,statistics,contentDetails"

    out = capsys.readouterr().out
    assert "items[].statistics.subscriberCount: str" in out
    assert "items[].statistics.hiddenSubscriberCount: bool" in out
    for leaked in (*YT_ENV.values(), "UUfakeuploads", "vidSentinel", "Sentinel", "987654321", "4242", "PT42S"):
        assert leaked not in out


IG_ENV = {"HELPER_INSTAGRAM_TOKEN": "fake-instagram-token-0001"}
IG_PROFILE = {
    "user_id": "17841400000000001",
    "username": "sentinelhandle",
    "account_type": "MEDIA_CREATOR",
    "followers_count": 987654321,
    "media_count": 4242,
    "id": "26000000000000001",
}


def test_instagram_insights_refusal_prints_status_and_message(capsys: pytest.CaptureFixture[str]) -> None:
    recorder = Recorder(
        {
            ("GET", "/v27.0/me"): reply(200, IG_PROFILE),
            ("GET", "/v27.0/me/media"): reply(
                200,
                {
                    "data": [
                        {
                            "id": "18000000000000001",
                            "caption": "Sentinel caption",
                            "media_product_type": "FEED",
                            "media_type": "IMAGE",
                            "timestamp": "2026-11-30T10:00:00+0000",
                        },
                        {
                            "id": "18000000000000002",
                            "caption": "Sentinel reel",
                            "media_product_type": "REELS",
                            "media_type": "VIDEO",
                            "permalink": "https://example.test/reel/1",
                            "thumbnail_url": "https://example.test/t/1.jpg",
                            "timestamp": "2026-11-29T10:00:00+0000",
                            "like_count": 4242,
                        },
                    ],
                    "paging": {"cursors": {"before": "CURSORSENTINEL1", "after": "CURSORSENTINEL2"}},
                },
            ),
            ("GET", "/v27.0/18000000000000002/insights"): reply(
                400,
                {
                    "error": {
                        "message": "(#10) Application does not have permission for this action",
                        "type": "OAuthException",
                        "code": 10,
                        "fbtrace_id": "TRACESENTINEL",
                    }
                },
            ),
        }
    )
    with recorder.client() as client:
        assert sa.probe_instagram(make_env(IG_ENV), client) == 1

    paths = [request.url.path for request in recorder.requests]
    assert paths == ["/v27.0/me", "/v27.0/me/media", "/v27.0/18000000000000002/insights"]
    assert not any("refresh" in path for path in paths)
    assert recorder.requests[2].url.params["metric"] == "views"
    assert recorder.requests[1].url.params["limit"] == "5"
    for request in recorder.requests:  # the header worked, so the token never goes in a URL
        assert request.headers["authorization"] == f"Bearer {IG_ENV['HELPER_INSTAGRAM_TOKEN']}"
        assert "access_token" not in request.url.params

    out = capsys.readouterr().out
    assert "Token transport: the Authorization: Bearer header works for GET." in out
    assert "HTTP 400" in out
    assert "(#10) Application does not have permission for this action" in out
    assert "type: OAuthException" in out
    assert "media_product_type REELS" in out
    assert "data[].thumbnail_url: str (in 1 of 2)" in out
    for leaked in (
        IG_ENV["HELPER_INSTAGRAM_TOKEN"],
        "18000000000000002",
        "17841400000000001",
        "sentinelhandle",
        "Sentinel",
        "987654321",
        "4242",
        "TRACESENTINEL",
        "CURSORSENTINEL",
        "MEDIA_CREATOR",
    ):
        assert leaked not in out


def test_instagram_media_fallback_without_facebook_login_fields(capsys: pytest.CaptureFixture[str]) -> None:
    def media(request: httpx.Request) -> httpx.Response:
        if "caption" in request.url.params["fields"]:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Tried accessing nonexisting field (caption) on node type (Media)",
                        "type": "OAuthException",
                        "code": 100,
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "18000000000000003", "media_type": "VIDEO", "timestamp": "2026-11-28T10:00:00+0000"},
                    {"id": "18000000000000004", "media_type": "IMAGE", "timestamp": "2026-11-30T10:00:00+0000"},
                ]
            },
        )

    recorder = Recorder(
        {
            ("GET", "/v27.0/me"): reply(200, IG_PROFILE),
            ("GET", "/v27.0/me/media"): media,
            ("GET", "/v27.0/18000000000000003/insights"): reply(
                200,
                {"data": [{"name": "views", "period": "lifetime", "values": [{"value": 987654321}], "id": "18000000000000003/x"}]},
            ),
        }
    )
    with recorder.client() as client:
        assert sa.probe_instagram(make_env(IG_ENV), client) == 0

    first_media, second_media = recorder.requests[1], recorder.requests[2]
    assert "caption" in first_media.url.params["fields"]
    assert second_media.url.params["fields"] == "id,media_type,permalink,thumbnail_url,timestamp,like_count"
    out = capsys.readouterr().out
    assert "fallback fields" in out
    assert "media_type VIDEO (media_product_type was not returned)" in out
    assert "data[].values[].value: int" in out
    for leaked in ("18000000000000003", "987654321", IG_ENV["HELPER_INSTAGRAM_TOKEN"]):
        assert leaked not in out


def test_instagram_falls_back_to_the_query_token_when_the_header_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    token = IG_ENV["HELPER_INSTAGRAM_TOKEN"]

    def me(request: httpx.Request) -> httpx.Response:
        if "authorization" in request.headers:
            return httpx.Response(
                400,
                json={"error": {"message": "Invalid OAuth access token.", "type": "OAuthException", "code": 190}},
            )
        return httpx.Response(200, json=IG_PROFILE)

    recorder = Recorder({("GET", "/v27.0/me"): me, ("GET", "/v27.0/me/media"): reply(200, {"data": []})})
    with recorder.client() as client:
        assert sa.probe_instagram(make_env(IG_ENV), client) == 0

    header_me, query_me, media = recorder.requests
    assert header_me.headers["authorization"] == f"Bearer {token}" and "access_token" not in header_me.url.params
    for request in (query_me, media):  # the transport that worked is reused
        assert request.url.params["access_token"] == token and "authorization" not in request.headers
    out = capsys.readouterr().out
    assert "only the access_token query parameter works" in out
    assert token not in out


# ---------------------------------------------------------------------------
# Env file and CLI


def test_env_reads_file_and_asks_for_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HELPER_YOUTUBE_API_KEY", raising=False)
    path = tmp_path / ".env.helper"
    path.write_text("HELPER_YOUTUBE_API_KEY=fake-file-key-0001\n", encoding="utf-8")
    asked: list[str] = []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return "typed-channel-0002"

    env = sa.Env.from_file(path, ask=ask)
    assert env.need("HELPER_YOUTUBE_API_KEY") == "fake-file-key-0001"
    assert env.need("HELPER_YOUTUBE_CHANNEL_ID") == "typed-channel-0002"
    assert len(asked) == 1 and "HELPER_YOUTUBE_CHANNEL_ID" in asked[0]
    assert "HELPER_YOUTUBE_API_KEY" not in os.environ


def test_env_empty_answer_stops() -> None:
    env = sa.Env({}, ask=lambda prompt: "  ")
    with pytest.raises(sa.SignInError, match="HELPER_INSTAGRAM_TOKEN"):
        env.need("HELPER_INSTAGRAM_TOKEN")


def test_env_optional_value(tmp_path: Path) -> None:
    path = tmp_path / ".env.helper"
    path.write_text("HELPER_X_CLIENT_SECRET=\n", encoding="utf-8")
    # Named but empty in the file: a public client, and nothing is asked.
    assert sa.Env.from_file(path, ask=no_prompt).optional("HELPER_X_CLIENT_SECRET", "hint") == ""
    # Not in the file: asked once; the answer is kept for scrubbing.
    env = sa.Env({}, ask=lambda prompt: " typed-secret-0001 ")
    assert env.optional("HELPER_X_CLIENT_SECRET", "hint") == "typed-secret-0001"
    assert "typed-secret-0001" in env.secrets


def test_main_hides_network_errors_that_carry_the_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    real_client = httpx.Client
    monkeypatch.setattr(sa.httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(refuse)))
    env_file = tmp_path / ".env.helper"
    env_file.write_text("".join(f"{name}={value}\n" for name, value in YT_ENV.items()), encoding="utf-8")

    assert sa.main(["--env", str(env_file), "probe", "youtube"]) == 1
    out = capsys.readouterr().out
    assert "ConnectError" in out
    for leaked in (*YT_ENV.values(), "googleapis", "cannot reach"):
        assert leaked not in out


def test_cli_arguments() -> None:
    parser = sa.build_parser()
    args = parser.parse_args(["--env", "other.env", "x", "--yes"])
    assert (args.env, args.command, args.yes) == (Path("other.env"), "x", True)
    assert parser.parse_args(["x"]).yes is False
    args = parser.parse_args(["tiktok"])
    assert (args.env, args.command) == (Path(".env.helper"), "tiktok")
    args = parser.parse_args(["probe", "instagram"])
    assert (args.command, args.platform) == ("probe", "instagram")
    for retired in (["probe", "x"], ["probe", "facebook"]):
        with pytest.raises(SystemExit):
            parser.parse_args(retired)
