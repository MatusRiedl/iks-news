"""TikTok, Instagram and X sources and the token store, on payloads shaped like the platforms' docs."""
from __future__ import annotations

import base64
import json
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
        if state.get("user_error"):
            return httpx.Response(401, json={"data": {}, "error": {"code": state.pop("user_error"), "message": ""}})
        return httpx.Response(200, json={
            "data": {"user": {"display_name": "Our Channel", "follower_count": 128, "likes_count": 2400,
                              "video_count": 9}},
            "error": {"code": "ok", "message": "", "log_id": "1"},
        })

    def videos(request: httpx.Request) -> httpx.Response:
        state["video_body"] = json.loads(request.content)
        return httpx.Response(200, json={"data": {"videos": [
            {"id": "7300000000000000001", "title": "", "video_description": "Game 7 overtime winner breakdown #nhl19",
             "create_time": int(NOW - HOUR), "share_url": "https://www.tiktok.com/@ourchannel/video/7300000000000000001",
             "view_count": 310, "cover_image_url": "https://p16.example.com/cover.jpeg"},
            {"id": "7300000000000000000", "title": "Older clip", "video_description": "",
             "create_time": int(NOW - 3 * DAY), "share_url": "https://www.tiktok.com/@ourchannel/video/7300000000000000000",
             "view_count": 12},
            {"id": "", "create_time": 1},  # skipped
        ], "cursor": 1, "has_more": False}, "error": {"code": "ok", "message": "", "log_id": "2"}})

    return {("POST", "/v2/oauth/token/"): token, ("GET", "/v2/user/info/"): user,
            ("POST", "/v2/video/list/"): videos}


class TikTokTests(_SourceCase):
    def source(self, state: dict[str, Any]) -> tuple[TikTokSource, Api]:
        api = Api(_tiktok_routes(state))
        return TikTokSource(self.http(api), self.store, "ck", "cs", "rft.env", clock=self.clock), api

    async def test_fetch_refreshes_saves_the_new_token_and_reads_counts_and_videos(self) -> None:
        state: dict[str, Any] = {}
        source, _ = self.source(state)
        snap = await source.fetch()
        self.assertEqual(state["refreshes"], ["rft.env"])
        self.assertEqual(state["bearers"], ["Bearer act.1"])
        self.assertEqual(state["video_body"], {"max_count": 5})
        self.assertEqual(snap.counts, (("followers", 128), ("likes", 2400), ("videos", 9)))
        self.assertEqual(snap.profile_url, "https://www.tiktok.com/@ourchannel")
        self.assertEqual([i.title for i in snap.items], ["Game 7 overtime winner breakdown #nhl19", "Older clip"])
        self.assertEqual(snap.items[0].views, 310)
        self.assertEqual(snap.items[0].thumbnail, "https://p16.example.com/cover.jpeg")
        self.assertEqual(TokenStore(self.data / "social_tokens.json").get("tiktok", "rft.env").token, "rft.1")
        self.assertIsNone(source.notice)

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

    def media(request: httpx.Request) -> httpx.Response:
        check_token(request)
        fields = request.url.params["fields"]
        state.setdefault("media_fields", []).append(fields)
        if state.get("no_caption") and "caption" in fields:
            return httpx.Response(400, json={"error": {"message": "Tried accessing nonexisting field (caption)",
                                                       "type": "OAuthException", "code": 100}})
        rows = [
            {"id": "m3", "media_type": "IMAGE", "media_product_type": "FEED", "permalink": "https://www.instagram.com/p/m3/",
             "timestamp": _iso(NOW - 600, instagram=True), "like_count": 4, "caption": "A photo"},
            {"id": "m2", "media_type": "VIDEO", "media_product_type": "REELS",
             "permalink": "https://www.instagram.com/reel/m2/", "timestamp": _iso(NOW - HOUR, instagram=True),
             "thumbnail_url": "https://scontent.example.com/m2.jpg", "like_count": 45,
             "caption": "Game 7 overtime winner, frame by frame\n#nhl19 #hockey"},
            {"id": "m1", "media_type": "VIDEO", "media_product_type": "REELS",
             "permalink": "https://www.instagram.com/reel/m1/", "timestamp": _iso(NOW - 2 * DAY, instagram=True),
             "like_count": 9, "caption": "Older reel"},
        ]
        if "caption" not in fields:
            rows = [{k: v for k, v in row.items() if k not in ("caption", "media_product_type")} for row in rows]
        return httpx.Response(200, json={"data": rows, "paging": {}})

    def insights(request: httpx.Request) -> httpx.Response:
        check_token(request)
        state.setdefault("insights", []).append(request.url.path)
        if state.get("no_views"):
            return httpx.Response(400, json={"error": {"message": "metric not supported", "code": 100}})
        views = {"m2": 1200, "m1": 300}[request.url.path.split("/")[2]]
        return httpx.Response(200, json={"data": [{"name": "views", "period": "lifetime", "values": [{"value": views}],
                                                   "title": "Views", "id": "x"}]})

    def refresh(request: httpx.Request) -> httpx.Response:
        state.setdefault("refreshed_with", []).append(request.url.params["access_token"])
        if state.get("refresh_error"):
            return httpx.Response(400, json={"error": {"message": "Session has expired", "code": state["refresh_error"]}})
        return httpx.Response(200, json={"access_token": "IG.renewed", "token_type": "bearer",
                                         "expires_in": 60 * DAY})

    return {("GET", "/v27.0/me"): me, ("GET", "/v27.0/me/media"): media, ("GET", "/v27.0/m2/insights"): insights,
            ("GET", "/v27.0/m1/insights"): insights, ("GET", "/refresh_access_token"): refresh}


class InstagramTests(_SourceCase):
    def source(self, state: dict[str, Any]) -> tuple[InstagramSource, Api]:
        api = Api(_instagram_routes(state))
        return InstagramSource(self.http(api), self.store, "IG.env", clock=self.clock), api

    async def test_fetch_reads_the_profile_reels_and_their_views(self) -> None:
        state: dict[str, Any] = {}
        source, _ = self.source(state)
        snap = await source.fetch()
        self.assertEqual(snap.counts, (("followers", 96), ("posts", 11)))
        self.assertEqual(snap.profile_url, "https://www.instagram.com/our_channel/")
        self.assertEqual([(i.id, i.title, i.views, i.likes) for i in snap.items], [
            ("m2", "Game 7 overtime winner, frame by frame", 1200, 45), ("m1", "Older reel", 300, 9)])
        self.assertEqual(snap.items[0].published, NOW - HOUR)
        self.assertIn("#nhl19", snap.items[0].caption)
        self.assertEqual(set(state["tokens"]), {"IG.env"})
        self.assertNotIn("refreshed_with", state)  # a new token is renewed after a day, not at once

    async def test_without_caption_fields_reels_are_found_by_media_type(self) -> None:
        state: dict[str, Any] = {"no_caption": True}
        source, _ = self.source(state)
        snap = await source.fetch()
        self.assertEqual([(i.id, i.title) for i in snap.items], [("m2", "Instagram Reel"), ("m1", "Instagram Reel")])
        await source.fetch()
        self.assertEqual(len(state["media_fields"]), 3)  # the refused fields are asked for only once
        self.assertNotIn("caption", state["media_fields"][-1])

    async def test_refused_views_show_likes_and_are_not_asked_again_for_a_day(self) -> None:
        state: dict[str, Any] = {"no_views": True}
        source, _ = self.source(state)
        snap = await source.fetch()
        self.assertEqual([(i.views, i.likes) for i in snap.items], [(None, 45), (None, 9)])
        self.assertEqual(len(state["insights"]), 1)
        self.clock.now += HOUR
        await source.fetch()
        self.assertEqual(len(state["insights"]), 1)
        state["no_views"] = False
        self.clock.now += DAY
        snap = await source.fetch()
        self.assertEqual(snap.items[0].views, 1200)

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
        return httpx.Response(200, json={"data": {"id": "42", "name": "Our Channel", "username": "OurChannel",
                                                  "public_metrics": {"followers_count": 14, "following_count": 3,
                                                                     "post_count": 3, "listed_count": 0}}})

    def posts(request: httpx.Request) -> httpx.Response:
        state.setdefault("post_params", []).append(dict(request.url.params))
        if state.get("refuse_name") in request.url.params:
            return httpx.Response(400, json={"title": "Invalid Request", "detail": "not valid", "type": "about:blank"})
        if state.get("ignore_name") in request.url.params:
            return httpx.Response(200, json={"data": [{"id": "1860000000000000001", "text": "no fields"}]})
        if state.get("posts_status"):
            return httpx.Response(state["posts_status"], json={"title": "Too Many Requests", "type": "about:blank"})
        return httpx.Response(200, json={"data": [
            {"id": "1860000000000000001", "text": "Game 7 overtime winner breakdown https://t.co/abc",
             "created_at": _iso(NOW - HOUR), "public_metrics": {"impression_count": 77, "like_count": 2}},
            {"id": "1860000000000000000", "text": "Older post", "created_at": _iso(NOW - 2 * DAY)},
        ], "meta": {"result_count": 2}})

    return {("POST", "/2/oauth2/token"): token, ("GET", "/2/users/me"): me, ("GET", "/2/users/42/tweets"): posts}


class XTests(_SourceCase):
    def source(self, state: dict[str, Any], secret: str | None = None) -> tuple[XSource, Api]:
        api = Api(_x_routes(state))
        return XSource(self.http(api), self.store, "client-id", secret, "xrt.env", self.data / "social_x.json",
                       clock=self.clock), api

    async def test_first_fetch_reads_followers_and_posts(self) -> None:
        state: dict[str, Any] = {}
        source, _ = self.source(state)
        snap = await source.fetch()
        self.assertEqual(snap.counts, (("followers", 14), ("posts", 3)))
        self.assertEqual(snap.profile_url, "https://x.com/OurChannel")
        self.assertEqual([(i.title, i.views) for i in snap.items or ()],
                         [("Game 7 overtime winner breakdown", 77), ("Older post", None)])
        self.assertEqual(snap.items[0].url, "https://x.com/OurChannel/status/1860000000000000001")
        self.assertEqual(state["post_params"][0], {"max_results": "5", "tweet.fields": "created_at,public_metrics"})
        self.assertEqual(state["refreshes"][0], {"grant_type": "refresh_token", "refresh_token": "xrt.env",
                                                 "client_id": "client-id"})
        self.assertEqual(state["token_auth"], [None])  # a public client sends no secret
        self.assertEqual(self.store.get("x", "xrt.env").token, "xrt.1")

    async def test_posts_are_read_hourly_and_followers_daily_even_across_a_restart(self) -> None:
        state: dict[str, Any] = {}
        source, api = self.source(state)
        await source.fetch()
        self.clock.now += 15 * 60
        snap = await source.fetch()
        self.assertIsNone(snap.items)  # nothing read: the card keeps its posts
        self.assertEqual(snap.counts, (("followers", 14), ("posts", 3)))
        self.assertEqual(len(api.requests), 3)
        restarted, api2 = self.source(state)
        self.clock.now += 15 * 60
        self.assertIsNone((await restarted.fetch()).items)
        self.assertEqual(api2.requests, [])
        self.clock.now += 30 * 60  # an hour after the first read
        self.assertIsNotNone((await restarted.fetch()).items)
        self.assertEqual((state["lookups"], len(state["post_params"])), (1, 2))
        self.clock.now += DAY
        await restarted.fetch()
        self.assertEqual(state["lookups"], 2)

    async def test_the_other_fields_name_is_tried_after_a_400_and_remembered(self) -> None:
        state: dict[str, Any] = {"refuse_name": "tweet.fields"}
        source, _ = self.source(state)
        snap = await source.fetch()
        self.assertEqual(len(snap.items or ()), 2)
        self.assertEqual([("post.fields" in p) for p in state["post_params"]], [False, True])
        self.clock.now += HOUR
        await source.fetch()
        self.assertTrue("post.fields" in state["post_params"][-1])
        self.assertEqual(len(state["post_params"]), 3)

    async def test_an_ignored_fields_name_is_noticed_by_the_missing_times(self) -> None:
        state: dict[str, Any] = {"ignore_name": "tweet.fields"}
        source, _ = self.source(state)
        snap = await source.fetch()
        self.assertEqual(len(snap.items or ()), 2)
        self.assertEqual(source.memo["fields_param"], "post.fields")

    async def test_a_confidential_app_sends_its_secret_with_basic_auth(self) -> None:
        state: dict[str, Any] = {}
        source, _ = self.source(state, secret="client-secret")
        await source.fetch()
        expected = "Basic " + base64.b64encode(b"client-id:client-secret").decode()
        self.assertEqual(state["token_auth"], [expected])
        self.assertEqual(state["refreshes"][0], {"grant_type": "refresh_token", "refresh_token": "xrt.env"})

    async def test_a_rate_limit_is_a_short_reason(self) -> None:
        state: dict[str, Any] = {"posts_status": 429}
        source, _ = self.source(state)
        with self.assertRaises(SourceError) as caught:
            await source.fetch()
        self.assertEqual(str(caught.exception), "X HTTP 429 Too Many Requests (rate limit or spending cap)")


# --- The card with every platform -------------------------------------------------------------


class CardTests(unittest.TestCase):
    def test_a_notice_shows_under_its_row(self) -> None:
        self.assertEqual(render_row(Row("tiktok", (("followers", 5),), notice="needs a new sign-in")),
                         "🎵 **TikTok** · 5 followers\n-# ⚠️ needs a new sign-in")

    def test_long_links_on_every_platform_stay_under_discords_limit(self) -> None:
        long = "https://www.example.com/" + "a" * 400
        items = []
        for n in range(5):
            published = NOW - n * DAY
            for platform in ("youtube", "tiktok", "instagram", "x"):
                items.append(Item(platform=platform, id=f"{platform}{n}", title=f"Clip number {n} overtime winner",
                                  url=f"{long}/{platform}/{n}", published=published, views=1234,
                                  caption=f"Clip number {n} overtime winner"))
        rows = [Row(p, (("followers", 1_234_567), ("views", 9_876_543))) for p in
                ("youtube", "tiktok", "instagram", "x", "discord")]
        panel = render_panel("Our socials", rows, items, {}, NOW)
        self.assertLessEqual(panel.text_length(), 3800)
        self.assertIn("Clip number 0", panel.blocks[1][0])  # the newest stays, older ones drop
        self.assertNotIn("Clip number 4", panel.blocks[1][0])

    def test_instagram_likes_show_when_views_are_missing(self) -> None:
        item = Item(platform="instagram", id="m", title="A reel", url="https://www.instagram.com/reel/m/",
                    published=NOW, likes=45)
        panel = render_panel("Our socials", [], [item], {}, NOW)
        self.assertIn("[Instagram](https://www.instagram.com/reel/m/) 45 likes", panel.blocks[1][0])


if __name__ == "__main__":
    unittest.main()
