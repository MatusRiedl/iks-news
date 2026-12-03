"""TikTok, Instagram and X sources and the token store, on payloads shaped like the platforms' docs."""
from __future__ import annotations

import base64
import os
import stat
import tempfile
import unittest
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from helper_fakes import NOW, Clock
from market_digest_bot.helper.social.accounts import (
    INSTAGRAM_FIRST_REFRESH_SECONDS,
    InstagramSource,
    SignInRefused,
    TikTokSource,
    XSource,
    tiktok_profile,
)
from market_digest_bot.helper.social.render import Row, render_panel, render_row
from market_digest_bot.helper.social.sources import Item, SourceError, new_http_client
from market_digest_bot.helper.social.tokens import TokenStore, expiry_notice

HOUR = 3600
DAY = 86400


def _iso(ts: float, *, instagram: bool = False) -> str:
    text = datetime.fromtimestamp(ts, UTC).isoformat()
    return text.replace("+00:00", "+0000") if instagram else text.replace("+00:00", ".000Z")


Handler = Callable[[httpx.Request], httpx.Response]


class Api:
    """A MockTransport that routes by (method, path) and records every request."""

    def __init__(self, routes: dict[tuple[str, str], Handler]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handler = self.routes.get((request.method, request.url.path))
        if handler is None:
            return httpx.Response(404, json={"error": "no route"})
        return handler(request)

    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


def _form(request: httpx.Request) -> dict[str, str]:
    return dict(httpx.QueryParams(request.content.decode()))


class TokenStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "helper" / "social_tokens.json"
        self.clock = Clock()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_env_seeds_then_the_rotated_token_survives_a_restart(self) -> None:
        store = TokenStore(self.path, clock=self.clock)
        self.assertEqual(store.get("tiktok", "first").token, "first")
        self.clock.now += 60
        store.update("tiktok", "second", NOW + 180 * DAY)
        again = TokenStore(self.path, clock=self.clock).get("tiktok", "first")  # env still holds the used one
        self.assertEqual((again.token, again.expires_at, again.refreshed_at), ("second", NOW + 180 * DAY, NOW + 60))
        self.assertNotIn("first", self.path.read_text(encoding="utf-8"))  # only a hash of the env value

    def test_a_new_env_value_replaces_the_stored_token(self) -> None:
        store = TokenStore(self.path, clock=self.clock)
        store.get("tiktok", "first")
        store.update("tiktok", "second", None)
        self.assertEqual(TokenStore(self.path, clock=self.clock).get("tiktok", "signed-in-again").token,
                         "signed-in-again")

    def test_no_new_token_in_the_answer_keeps_the_old_one(self) -> None:
        store = TokenStore(self.path, clock=self.clock)
        store.get("x", "first")
        self.assertEqual(store.update("x", None, None).token, "first")

    def test_a_failed_save_keeps_the_token_in_memory_and_retries(self) -> None:
        store = TokenStore(self.path, clock=self.clock)
        store.get("tiktok", "first")
        with patch("market_digest_bot.helper.social.tokens.write_private_json", side_effect=PermissionError):
            store.update("tiktok", "second", None)
        self.assertEqual(store.save_error, "token file not saved (PermissionError)")
        self.assertEqual(store.get("tiktok", "first").token, "second")  # this get saves it
        self.assertIsNone(store.save_error)
        self.assertEqual(TokenStore(self.path).get("tiktok", "first").token, "second")

    @unittest.skipUnless(os.name == "posix", "file modes are POSIX only")
    def test_the_file_is_owner_only(self) -> None:
        TokenStore(self.path, clock=self.clock).get("tiktok", "first")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_repr_hides_the_token(self) -> None:
        record = TokenStore(self.path, clock=self.clock).get("tiktok", "very-secret")
        self.assertNotIn("very-secret", repr(record))

    def test_expiry_notice(self) -> None:
        self.assertIsNone(expiry_notice(None, NOW))
        self.assertIsNone(expiry_notice(NOW + 15 * DAY, NOW))
        self.assertEqual(expiry_notice(NOW + 9 * DAY, NOW), f"sign-in runs out <t:{int(NOW + 9 * DAY)}:R>")
        self.assertEqual(expiry_notice(NOW - 1, NOW), "needs a new sign-in")


class HttpxLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_access_tokens_are_masked_in_the_request_log(self) -> None:
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
        async with new_http_client(transport) as http:
            with self.assertLogs("httpx", level="INFO") as logs:
                await http.get("https://graph.example.com/me", params={"fields": "id", "access_token": "IGtoken123"})
        line = "\n".join(logs.output)
        self.assertIn("access_token=***", line)
        self.assertNotIn("IGtoken123", line)


class _SourceCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name)
        self.clock = Clock()
        self.store = TokenStore(self.data / "social_tokens.json", clock=self.clock)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    def http(self, api: Api) -> httpx.AsyncClient:
        client = new_http_client(httpx.MockTransport(api))
        self.addAsyncCleanup(client.aclose)
        return client


# --- TikTok -------------------------------------------------------------------------


def _tiktok_routes(state: dict[str, Any]) -> dict[tuple[str, str], Handler]:
    def token(request: httpx.Request) -> httpx.Response:
        form = _form(request)
        state.setdefault("refreshes", []).append(form["refresh_token"])
        if state.get("token_status"):
            return httpx.Response(state["token_status"], json=state.get("token_body", {}))
        number = len(state["refreshes"])
        return httpx.Response(200, json={
            "access_token": f"act.{number}", "expires_in": 7200, "refresh_token": f"rft.{number}",
            "refresh_expires_in": state.get("refresh_life", 180 * DAY), "open_id": "x", "scope": "user.info.basic",
            "token_type": "Bearer",
        })

    def user(request: httpx.Request) -> httpx.Response:
        state.setdefault("bearers", []).append(request.headers["Authorization"])
        state.setdefault("user_fields", []).append(request.url.params.get("fields"))
        if state.get("user_error"):
            return httpx.Response(401, json={"data": {}, "error": {"code": state.pop("user_error"), "message": ""}})
        return httpx.Response(200, json={
            "data": {"user": {"username": "ourchannel", "profile_deep_link": "https://vm.tiktok.com/ZM0000000/",
                              "follower_count": 128, "likes_count": 2400, "video_count": 9}},
            "error": {"code": "ok", "message": "", "log_id": "1"},
        })

    return {("POST", "/v2/oauth/token/"): token, ("GET", "/v2/user/info/"): user}


class TikTokTests(_SourceCase):
    def source(self, state: dict[str, Any]) -> tuple[TikTokSource, Api]:
        api = Api(_tiktok_routes(state))
        return TikTokSource(self.http(api), self.store, "ck", "cs", "rft.env", clock=self.clock), api

    async def test_fetch_refreshes_saves_the_new_token_and_reads_the_profile(self) -> None:
        state: dict[str, Any] = {}
        source, api = self.source(state)
        snap = await source.fetch()
        self.assertEqual(state["refreshes"], ["rft.env"])
        self.assertEqual(state["bearers"], ["Bearer act.1"])
        self.assertEqual(state["user_fields"], ["username,profile_deep_link,follower_count,likes_count,video_count"])
        self.assertEqual(snap.counts, (("followers", 128), ("likes", 2400), ("videos", 9)))
        self.assertEqual(snap.profile_url, "https://www.tiktok.com/@ourchannel")
        self.assertEqual(snap.items, ())
        self.assertEqual([r.url.path for r in api.requests], ["/v2/oauth/token/", "/v2/user/info/"])
        self.assertEqual(TokenStore(self.data / "social_tokens.json").get("tiktok", "rft.env").token, "rft.1")
        self.assertIsNone(source.notice)

    def test_profile_link_falls_back_to_the_deep_link(self) -> None:
        self.assertEqual(tiktok_profile({"username": "bad name!", "profile_deep_link": "https://vm.tiktok.com/Z/"}),
                         "https://vm.tiktok.com/Z/")
        self.assertIsNone(tiktok_profile({"profile_deep_link": "http://vm.tiktok.com/Z/"}))

    async def test_the_access_token_is_reused_until_it_nearly_runs_out(self) -> None:
        state: dict[str, Any] = {}
        source, _ = self.source(state)
        await source.fetch()
        self.clock.now += HOUR
        await source.fetch()
        self.assertEqual(state["refreshes"], ["rft.env"])
        self.clock.now += 3400  # past 2 h minus the 5-minute margin
        await source.fetch()
        self.assertEqual(state["refreshes"], ["rft.env", "rft.1"])

    async def test_a_refused_refresh_stops_the_source_and_keeps_the_token(self) -> None:
        state: dict[str, Any] = {"token_status": 400, "token_body": {
            "error": "invalid_grant", "error_description": "Refresh token is invalid or expired.", "log_id": "3"}}
        source, api = self.source(state)
        with self.assertRaises(SignInRefused) as caught:
            await source.fetch()
        self.assertIn("invalid_grant", str(caught.exception))
        self.assertNotIn("Refresh token is invalid", str(caught.exception))  # codes only, never free text
        self.assertEqual(source.refused, "TikTok refused the sign-in (invalid_grant); sign in again")
        with self.assertRaises(SignInRefused):
            await source.fetch()
        self.assertEqual(len(api.requests), 1)  # not tried again until a restart
        self.assertEqual(self.store.get("tiktok", "rft.env").token, "rft.env")

    async def test_a_server_error_is_tried_again_next_poll(self) -> None:
        state: dict[str, Any] = {"token_status": 503}
        source, _ = self.source(state)
        with self.assertRaises(SourceError) as caught:
            await source.fetch()
        self.assertNotIsInstance(caught.exception, SignInRefused)
        self.assertIsNone(source.refused)
        state.pop("token_status")
        await source.fetch()
        self.assertEqual(state["refreshes"], ["rft.env", "rft.env"])

    async def test_a_transient_oauth_code_is_tried_again_next_poll(self) -> None:
        state: dict[str, Any] = {"token_status": 400, "token_body": {"error": "temporarily_unavailable"}}
        source, _ = self.source(state)
        with self.assertRaises(SourceError) as caught:
            await source.fetch()
        self.assertEqual(str(caught.exception), "TikTok sign-in refresh failed (temporarily_unavailable)")
        self.assertIsNone(source.refused)
        state.pop("token_status")
        await source.fetch()
        self.assertEqual(len(state["refreshes"]), 2)

    async def test_an_invalid_access_token_is_replaced_on_the_next_poll(self) -> None:
        state: dict[str, Any] = {}
        source, _ = self.source(state)
        await source.fetch()
        state["user_error"] = "access_token_invalid"
        with self.assertRaises(SourceError) as caught:
            await source.fetch()
        self.assertEqual(str(caught.exception), "TikTok access_token_invalid")
        await source.fetch()
        self.assertEqual(state["refreshes"], ["rft.env", "rft.1"])

    async def test_a_refresh_token_close_to_running_out_shows_a_notice(self) -> None:
        source, _ = self.source({"refresh_life": 9 * DAY})
        await source.fetch()
        self.assertEqual(source.notice, f"sign-in runs out <t:{int(NOW + 9 * DAY)}:R>")


# --- Instagram ------------------------------------------------------------------------


def _instagram_routes(state: dict[str, Any]) -> dict[tuple[str, str], Handler]:
    def check_token(request: httpx.Request) -> None:
        state.setdefault("tokens", []).append(request.url.params.get("access_token"))

    def me(request: httpx.Request) -> httpx.Response:
        check_token(request)
        if state.get("me_error"):
            return httpx.Response(400, json={"error": {"message": "Error validating access token", "type": "OAuthException",
                                                       "code": state["me_error"], "fbtrace_id": "A"}})
        return httpx.Response(200, json={"user_id": "1784", "username": "our_channel", "followers_count": 96,
                                         "media_count": 11, "id": "1784"})

    def refresh(request: httpx.Request) -> httpx.Response:
        state.setdefault("refreshed_with", []).append(request.url.params["access_token"])
        if state.get("refresh_error"):
            return httpx.Response(400, json={"error": {"message": "Session has expired", "code": state["refresh_error"]}})
        return httpx.Response(200, json={"access_token": "IG.renewed", "token_type": "bearer",
                                         "expires_in": 60 * DAY})

    return {("GET", "/v27.0/me"): me, ("GET", "/refresh_access_token"): refresh}


class InstagramTests(_SourceCase):
    def source(self, state: dict[str, Any]) -> tuple[InstagramSource, Api]:
        api = Api(_instagram_routes(state))
        return InstagramSource(self.http(api), self.store, "IG.env", clock=self.clock), api

    async def test_fetch_reads_the_profile_only(self) -> None:
        state: dict[str, Any] = {}
        source, api = self.source(state)
        snap = await source.fetch()
        self.assertEqual(snap.counts, (("followers", 96), ("posts", 11)))
        self.assertEqual(snap.profile_url, "https://www.instagram.com/our_channel/")
        self.assertEqual(snap.items, ())
        self.assertEqual([r.url.path for r in api.requests], ["/v27.0/me"])
        self.assertEqual(state["tokens"], ["IG.env"])
        self.assertNotIn("refreshed_with", state)  # a new token is renewed after a day, not at once

    async def test_the_token_is_renewed_after_a_day_then_weekly(self) -> None:
        state: dict[str, Any] = {}
        source, _ = self.source(state)
        await source.fetch()
        self.clock.now += INSTAGRAM_FIRST_REFRESH_SECONDS
        await source.fetch()
        self.assertEqual(state["refreshed_with"], ["IG.env"])
        self.assertEqual(state["tokens"][-1], "IG.renewed")
        record = self.store.get("instagram", "IG.env")
        self.assertEqual(record.expires_at, self.clock.now + 60 * DAY)
        self.clock.now += 2 * DAY
        await source.fetch()
        self.assertEqual(len(state["refreshed_with"]), 1)
        self.clock.now += 6 * DAY
        await source.fetch()
        self.assertEqual(state["refreshed_with"], ["IG.env", "IG.renewed"])

    async def test_a_failed_renewal_warns_before_the_assumed_60_days_run_out(self) -> None:
        state: dict[str, Any] = {"refresh_error": 2}  # a transient Graph error
        source, _ = self.source(state)
        await source.fetch()  # the env token is first seen now and assumed to last 60 days
        self.clock.now += 47 * DAY
        await source.fetch()
        self.assertEqual(len(state["refreshed_with"]), 1)  # renewals are tried at most every 6 hours
        self.assertEqual(source.notice, f"sign-in runs out <t:{int(NOW + 60 * DAY)}:R>")
        self.assertIsNone(source.refused)

    async def test_an_expired_token_is_refused(self) -> None:
        state: dict[str, Any] = {"me_error": 190}
        source, api = self.source(state)
        with self.assertRaises(SignInRefused):
            await source.fetch()
        self.assertEqual(source.refused, "Instagram refused the token (error 190); make a new one")
        with self.assertRaises(SignInRefused):
            await source.fetch()
        self.assertEqual(len(api.requests), 1)


# --- X ----------------------------------------------------------------------------------


def _x_routes(state: dict[str, Any]) -> dict[tuple[str, str], Handler]:
    def token(request: httpx.Request) -> httpx.Response:
        form = _form(request)
        state.setdefault("refreshes", []).append(form)
        state.setdefault("token_auth", []).append(request.headers.get("Authorization"))
        number = len(state["refreshes"])
        return httpx.Response(200, json={"token_type": "bearer", "expires_in": 7200, "access_token": f"xat.{number}",
                                         "scope": "tweet.read users.read offline.access",
                                         "refresh_token": f"xrt.{number}"})

    def me(request: httpx.Request) -> httpx.Response:
        state["lookups"] = state.get("lookups", 0) + 1
        state.setdefault("me_params", []).append(dict(request.url.params))
        if state.get("me_status"):
            return httpx.Response(state["me_status"], json={"title": "Too Many Requests", "type": "about:blank"})
        return httpx.Response(200, json={"data": {"id": "42", "name": "Our Channel", "username": "OurChannel",
                                                  "public_metrics": {"followers_count": 14, "following_count": 3,
                                                                     "post_count": 3, "listed_count": 0}}})

    return {("POST", "/2/oauth2/token"): token, ("GET", "/2/users/me"): me}


class XTests(_SourceCase):
    def source(self, state: dict[str, Any], secret: str | None = None) -> tuple[XSource, Api]:
        api = Api(_x_routes(state))
        return XSource(self.http(api), self.store, "client-id", secret, "xrt.env", self.data / "social_x.json",
                       clock=self.clock), api

    async def test_first_fetch_reads_the_profile(self) -> None:
        state: dict[str, Any] = {}
        source, api = self.source(state)
        snap = await source.fetch()
        self.assertEqual(snap.counts, (("followers", 14), ("posts", 3)))
        self.assertEqual(snap.profile_url, "https://x.com/OurChannel")
        self.assertEqual(snap.items, ())
        self.assertEqual(state["me_params"], [{"user.fields": "public_metrics"}])
        self.assertEqual([r.url.path for r in api.requests], ["/2/oauth2/token", "/2/users/me"])
        self.assertEqual(state["refreshes"][0], {"grant_type": "refresh_token", "refresh_token": "xrt.env",
                                                 "client_id": "client-id"})
        self.assertEqual(state["token_auth"], [None])  # a public client sends no secret
        self.assertEqual(self.store.get("x", "xrt.env").token, "xrt.1")

    async def test_the_profile_is_read_once_a_day_even_across_a_restart(self) -> None:
        state: dict[str, Any] = {}
        source, api = self.source(state)
        await source.fetch()
        self.clock.now += 15 * 60
        snap = await source.fetch()
        self.assertEqual(snap.counts, (("followers", 14), ("posts", 3)))  # from the memo, nothing read
        self.assertEqual(len(api.requests), 2)
        restarted, api2 = self.source(state)
        self.clock.now += 6 * HOUR
        snap = await restarted.fetch()
        self.assertEqual((snap.counts, snap.profile_url), ((("followers", 14), ("posts", 3)), "https://x.com/OurChannel"))
        self.assertEqual(api2.requests, [])
        self.clock.now += DAY
        await restarted.fetch()
        self.assertEqual(state["lookups"], 2)

    async def test_a_confidential_app_sends_its_secret_with_basic_auth(self) -> None:
        state: dict[str, Any] = {}
        source, _ = self.source(state, secret="client-secret")
        await source.fetch()
        expected = "Basic " + base64.b64encode(b"client-id:client-secret").decode()
        self.assertEqual(state["token_auth"], [expected])
        self.assertEqual(state["refreshes"][0], {"grant_type": "refresh_token", "refresh_token": "xrt.env"})

    async def test_a_rate_limit_is_a_short_reason(self) -> None:
        state: dict[str, Any] = {"me_status": 429}
        source, _ = self.source(state)
        with self.assertRaises(SourceError) as caught:
            await source.fetch()
        self.assertEqual(str(caught.exception), "X HTTP 429 Too Many Requests (rate limit or spending cap)")


# --- The card with every platform -------------------------------------------------------------


class CardTests(unittest.TestCase):
    def test_a_notice_shows_under_its_row(self) -> None:
        self.assertEqual(render_row(Row("tiktok", (("followers", 5),), notice="needs a new sign-in")),
                         "🎵 **TikTok** · 5 followers\n-# ⚠️ needs a new sign-in")

    def test_long_links_stay_under_discords_limit(self) -> None:
        long = "https://www.example.com/" + "a" * 400
        items = [Item(platform="youtube", id=f"y{n}", title=f"Clip number {n} overtime winner",
                      url=f"{long}/{n}", published=NOW - n * DAY, views=1234) for n in range(8)]
        rows = [Row(p, (("followers", 1_234_567), ("views", 9_876_543))) for p in
                ("youtube", "tiktok", "instagram", "x", "discord")]
        panel = render_panel("Our socials", rows, items, {}, NOW)
        self.assertLessEqual(panel.text_length(), 3800)
        self.assertIn("Clip number 0", panel.blocks[1][0])  # the newest five stay, older ones drop
        self.assertNotIn("Clip number 5", panel.blocks[1][0])


if __name__ == "__main__":
    unittest.main()
