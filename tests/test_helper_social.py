from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import discord
import httpx

from helper_fakes import CHANNEL_ID, GUILD_ID, NOW, Clock, FakeChannel, FakePartial, http_error
from helper_fakes import view_text as _text
from market_digest_bot.config import ConfigError
from market_digest_bot.helper.config import DEFAULT_SOCIAL_INTERVAL_SECONDS, SocialSettings, parse_social_settings
from market_digest_bot.helper.panel import build_view
from market_digest_bot.helper.social.cog import SocialPanelCog
from market_digest_bot.helper.social.render import (
    Row,
    build_announcement,
    format_count,
    group_clips,
    render_panel,
    render_row,
    words,
)
from market_digest_bot.helper.social.sources import (
    DiscordSource,
    Item,
    Snapshot,
    SourceError,
    YouTubeSource,
    parse_youtube_feed,
)

OWNER_ID = 333
ANNOUNCE_ID = 444
ROLE_ID = 555
YT_ID = "UC" + "a" * 22
HOUR = 3600
DAY = 86400


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _item(platform: str, item_id: str, title: str, published: float, *, views: int | None = None,
          caption: str | None = None, thumbnail: str | None = None) -> Item:
    return Item(platform=platform, id=item_id, title=title, url=f"https://example.com/{platform}/{item_id}",
                published=published, views=views, caption=caption if caption is not None else title,
                thumbnail=thumbnail)


FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/"
      xmlns="http://www.w3.org/2005/Atom">
 <title>Some channel</title>
 <entry>
  <yt:videoId>long1</yt:videoId>
  <title>Older long video &amp; more</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=long1"/>
  <published>{_iso(NOW - 5 * DAY)}</published>
  <media:group>
   <media:thumbnail url="https://i1.ytimg.com/vi/long1/hqdefault.jpg" width="480" height="360"/>
   <media:community><media:statistics views="288"/></media:community>
  </media:group>
 </entry>
 <entry>
  <yt:videoId>short1</yt:videoId>
  <title>92 goals: the record nobody gets near</title>
  <link rel="alternate" href="https://www.youtube.com/shorts/short1"/>
  <published>{_iso(NOW - HOUR)}</published>
  <media:group>
   <media:thumbnail url="https://i3.ytimg.com/vi/short1/hqdefault.jpg" width="480" height="360"/>
   <media:community><media:statistics views="2"/></media:community>
  </media:group>
 </entry>
</feed>""".encode()


def _youtube_handler(requests: list[httpx.Request], *, hidden: bool = False, api_status: int = 200):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path.startswith("/youtube/v3/") and api_status != 200:
            return httpx.Response(api_status, json={"error": {"errors": [{"reason": "quotaExceeded"}]}})
        if path.endswith("/channels"):
            stats = {"viewCount": "472", "videoCount": "4", "hiddenSubscriberCount": hidden}
            if not hidden:
                stats["subscriberCount"] = "6"
            return httpx.Response(200, json={"items": [{
                "id": YT_ID, "snippet": {"customUrl": "@somechannel"}, "statistics": stats,
                "contentDetails": {"relatedPlaylists": {"uploads": "UU" + YT_ID[2:]}},
            }]})
        if path.endswith("/playlistItems"):
            return httpx.Response(200, json={"items": [{"contentDetails": {"videoId": "v1"}},
                                                       {"contentDetails": {"videoId": "v2"}}]})
        if path.endswith("/videos"):
            return httpx.Response(200, json={"items": [
                {"id": "v1", "snippet": {"title": "Older", "publishedAt": _iso(NOW - DAY),
                                         "thumbnails": {"high": {"url": "https://i.ytimg.com/vi/v1/hq.jpg"}}},
                 "statistics": {"viewCount": "288"}},
                {"id": "v2", "snippet": {"title": "Newer", "publishedAt": _iso(NOW - HOUR),
                                         "thumbnails": {"default": {"url": "https://i.ytimg.com/vi/v2/d.jpg"}}},
                 "statistics": {"viewCount": "2"}},
            ]})
        if path == "/feeds/videos.xml":
            return httpx.Response(200, content=FEED)
        return httpx.Response(404)

    return handler


class ConfigTests(unittest.TestCase):
    def _parse(self, **env: str) -> SocialSettings | None:
        with patch.dict(os.environ, env, clear=True):
            return parse_social_settings()

    def test_off_without_the_channel(self) -> None:
        self.assertIsNone(self._parse(HELPER_YOUTUBE_CHANNEL_ID=YT_ID))

    def test_a_bad_channel_id_stops_the_bot(self) -> None:
        with self.assertRaises(ConfigError):
            self._parse(HELPER_SOCIAL_CHANNEL_ID="socials")

    def test_full_settings(self) -> None:
        settings = self._parse(
            HELPER_SOCIAL_CHANNEL_ID="10", HELPER_SOCIAL_TITLE="Our socials", HELPER_SOCIAL_INTERVAL_SECONDS="600",
            HELPER_SOCIAL_ANNOUNCE_CHANNEL_ID="11", HELPER_SOCIAL_ANNOUNCE_ROLE_ID="12",
            HELPER_YOUTUBE_CHANNEL_ID=YT_ID, HELPER_YOUTUBE_API_KEY="key",
        )
        self.assertEqual(settings, SocialSettings(10, "Our socials", 600, 11, 12, YT_ID, "key", warnings=()))

    def test_signed_in_platforms(self) -> None:
        settings = self._parse(
            HELPER_SOCIAL_CHANNEL_ID="10", HELPER_TIKTOK_CLIENT_KEY="ck", HELPER_TIKTOK_CLIENT_SECRET="tt-secret",
            HELPER_TIKTOK_REFRESH_TOKEN="tt-refresh", HELPER_INSTAGRAM_TOKEN="ig-token", HELPER_X_CLIENT_ID="xid",
            HELPER_X_CLIENT_SECRET="x-secret", HELPER_X_REFRESH_TOKEN="x-refresh",
        )
        assert settings is not None
        self.assertEqual(
            (settings.tiktok_client_key, settings.tiktok_client_secret, settings.tiktok_refresh_token,
             settings.instagram_token, settings.x_client_id, settings.x_client_secret, settings.x_refresh_token),
            ("ck", "tt-secret", "tt-refresh", "ig-token", "xid", "x-secret", "x-refresh"),
        )
        self.assertEqual(settings.warnings, ())
        for secret in ("tt-secret", "tt-refresh", "ig-token", "x-secret", "x-refresh"):
            self.assertNotIn(secret, repr(settings))

    def test_half_set_platforms_warn_and_stay_off(self) -> None:
        settings = self._parse(HELPER_SOCIAL_CHANNEL_ID="10", HELPER_TIKTOK_CLIENT_KEY="ck",
                               HELPER_X_CLIENT_SECRET="x-secret")
        assert settings is not None
        self.assertIsNone(settings.tiktok_client_key)
        self.assertIsNone(settings.x_client_secret)
        self.assertEqual(settings.warnings, (
            "TikTok needs HELPER_TIKTOK_CLIENT_SECRET, HELPER_TIKTOK_REFRESH_TOKEN too; TikTok is off",
            "X needs HELPER_X_CLIENT_ID, HELPER_X_REFRESH_TOKEN too; X is off",
        ))

    def test_other_mistakes_warn_and_stay_off(self) -> None:
        settings = self._parse(
            HELPER_SOCIAL_CHANNEL_ID="10", HELPER_SOCIAL_INTERVAL_SECONDS="60",
            HELPER_SOCIAL_ANNOUNCE_CHANNEL_ID="#news", HELPER_YOUTUBE_CHANNEL_ID="@somechannel",
            HELPER_YOUTUBE_API_KEY="key",
        )
        self.assertEqual(settings.interval_seconds, DEFAULT_SOCIAL_INTERVAL_SECONDS)
        self.assertIsNone(settings.announce_channel_id)
        self.assertIsNone(settings.youtube_channel_id)
        self.assertIsNone(settings.youtube_api_key)
        self.assertEqual(settings.title, "On social")
        self.assertEqual(len(settings.warnings), 4)
        self.assertTrue(any("HELPER_YOUTUBE_CHANNEL_ID" in w for w in settings.warnings))


class YouTubeSourceTests(unittest.IsolatedAsyncioTestCase):
    async def _fetch(self, handler: Any, key: str | None = "secret-key") -> tuple[YouTubeSource, Snapshot]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            source = YouTubeSource(http, YT_ID, key)
            return source, await source.fetch()

    async def test_api_counts_and_newest_videos_with_the_key_in_a_header(self) -> None:
        requests: list[httpx.Request] = []
        _, snapshot = await self._fetch(_youtube_handler(requests))
        self.assertEqual(snapshot.counts, (("subscribers", 6), ("views", 472), ("videos", 4)))
        self.assertEqual([i.id for i in snapshot.items], ["v2", "v1"])
        self.assertEqual(snapshot.items[0].views, 2)
        self.assertEqual(snapshot.items[1].thumbnail, "https://i.ytimg.com/vi/v1/hq.jpg")
        self.assertEqual(snapshot.profile_url, "https://www.youtube.com/@somechannel")
        self.assertEqual(len(requests), 3)
        for request in requests:
            self.assertEqual(request.headers["X-Goog-Api-Key"], "secret-key")
            self.assertNotIn("secret-key", str(request.url))

    async def test_hidden_subscriber_count_is_left_out(self) -> None:
        _, snapshot = await self._fetch(_youtube_handler([], hidden=True))
        self.assertEqual(snapshot.counts, (("views", 472), ("videos", 4)))

    async def test_api_failure_falls_back_to_the_feed(self) -> None:
        source, snapshot = await self._fetch(_youtube_handler([], api_status=403))
        self.assertIsNone(snapshot.counts)
        self.assertEqual([i.id for i in snapshot.items], ["short1", "long1"])
        self.assertEqual(source.api_error, "HTTP 403 quotaExceeded")

    async def test_without_a_key_only_the_feed_is_read(self) -> None:
        requests: list[httpx.Request] = []
        source, snapshot = await self._fetch(_youtube_handler(requests), key=None)
        self.assertEqual([r.url.path for r in requests], ["/feeds/videos.xml"])
        self.assertIsNone(snapshot.counts)
        self.assertIsNone(source.api_error)

    def test_feed_items(self) -> None:
        short, long = parse_youtube_feed(FEED)
        self.assertEqual((short.id, short.url, short.views), ("short1", "https://www.youtube.com/shorts/short1", 2))
        self.assertEqual(short.thumbnail, "https://i3.ytimg.com/vi/short1/hqdefault.jpg")
        self.assertEqual(long.title, "Older long video & more")
        with self.assertRaises(SourceError):
            parse_youtube_feed(b"<html>")


class DiscordSourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_counts_from_the_guild(self) -> None:
        guild = SimpleNamespace(approximate_member_count=489, approximate_presence_count=124)
        bot = SimpleNamespace(fetch_guild=AsyncMock(return_value=guild))
        snapshot = await DiscordSource(bot, GUILD_ID).fetch()
        self.assertEqual(snapshot.counts, (("members", 489), ("online", 124)))
        bot.fetch_guild.assert_awaited_once_with(GUILD_ID, with_counts=True)

    async def test_http_error_is_a_source_error(self) -> None:
        error = discord.HTTPException(SimpleNamespace(status=503, reason="x"), "down")
        bot = SimpleNamespace(fetch_guild=AsyncMock(side_effect=error))
        with self.assertRaises(SourceError):
            await DiscordSource(bot, GUILD_ID).fetch()


class GroupingTests(unittest.TestCase):
    def test_words_ignore_links_hashtag_marks_and_filler(self) -> None:
        self.assertEqual(words("The NHL 19 OT winner! #Hockey https://t.co/abc"), {"nhl19", "ot", "winner", "hockey"})

    def test_same_title_on_two_platforms_is_one_clip(self) -> None:
        yt = _item("youtube", "y", "92 goals: the record nobody gets near", NOW)
        x = _item("x", "p", "x", NOW + 600, caption="92 goals: the record nobody gets near 🏒 https://t.co/abc")
        self.assertEqual(group_clips([yt, x]), [[yt, x]])

    def test_a_loose_caption_with_the_key_words_still_matches(self) -> None:
        yt = _item("youtube", "y", "Game 7 overtime winner breakdown", NOW)
        tt = _item("tiktok", "t", "That game 7 OT winner though", NOW + HOUR,
                   caption="That game 7 OT winner though 🤯 #hockey #overtime #winner")
        self.assertEqual(group_clips([yt, tt]), [[yt, tt]])

    def test_different_clips_stay_apart(self) -> None:
        yt = _item("youtube", "y", "Top 5 saves of the season", NOW)
        tt = _item("tiktok", "t", "New jersey reveal day #hockey", NOW + 600)
        self.assertEqual(len(group_clips([yt, tt])), 2)

    def test_same_caption_far_apart_in_time_stays_apart(self) -> None:
        yt = _item("youtube", "y", "Game 7 overtime winner", NOW)
        tt = _item("tiktok", "t", "Game 7 overtime winner", NOW + 8 * HOUR)
        self.assertEqual(len(group_clips([yt, tt])), 2)

    def test_x_posts_never_start_a_clip_and_one_item_per_platform(self) -> None:
        a = _item("youtube", "a", "Game 7 overtime winner", NOW)
        b = _item("youtube", "b", "Game 7 overtime winner", NOW + 60)
        lone_x = _item("x", "p", "Tickets on sale now", NOW)
        groups = group_clips([a, b, lone_x])
        self.assertEqual(groups, [[b], [a]])


class RenderTests(unittest.TestCase):
    def test_counts_format(self) -> None:
        self.assertEqual([format_count(v) for v in (6, 9_999, 12_345, 123_456, 1_234_567)],
                         ["6", "9,999", "12.3K", "123K", "1.2M"])

    def test_rows(self) -> None:
        self.assertEqual(render_row(Row("youtube", (("subscribers", 1), ("views", 12_345)))),
                         "▶️ **YouTube** · 1 subscriber · 12.3K views")
        self.assertEqual(render_row(Row("discord", None)), "💬 **Discord** · checking…")
        self.assertEqual(render_row(Row("youtube", ())), "▶️ **YouTube** · numbers not available")
        self.assertEqual(render_row(Row("tiktok", (("followers", 5),), stale_since=NOW)),
                         f"🎵 **TikTok** · 5 followers\n-# last updated <t:{int(NOW)}:R>")

    def test_card_has_only_given_rows_entries_buttons_and_no_totals(self) -> None:
        rows = [Row("youtube", (("subscribers", 6), ("views", 472))), Row("discord", (("members", 489),))]
        items = [_item("youtube", "y", "Game 7 *overtime* winner", NOW - HOUR, views=2),
                 _item("x", "p", "x", NOW - HOUR, caption="Game 7 overtime winner, watch it")]
        panel = render_panel("Our socials", rows, items, {"youtube": "https://y", "x": "https://x",
                                                          "discord": "https://d"}, NOW)
        text = _text(build_view(panel))
        self.assertIn("## 📣 Our socials\n▶️ **YouTube** · 6 subscribers · 472 views\n💬 **Discord** · 489 members", text)
        self.assertNotIn("TikTok", text)
        self.assertIn("**Game 7 \\*overtime\\* winner**", text)
        self.assertIn(f"-# [YouTube](https://example.com/youtube/y) 2 views · [X](https://example.com/x/p) · "
                      f"<t:{int(NOW - HOUR)}:R>", text)
        self.assertNotIn("total", text.lower())
        self.assertEqual(panel.buttons, (("YouTube", "https://y"), ("X", "https://x")))
        self.assertTrue(text.endswith(f"-# Updated <t:{int(NOW)}:R>"))

    def test_full_card_stays_far_under_the_limit(self) -> None:
        rows = [Row(p, (("followers", 1_234_567), ("views", 9_876_543), ("videos", 999)), stale_since=NOW)
                for p in ("youtube", "tiktok", "instagram", "x", "discord")]
        items = []
        for n in range(8):
            for p in ("youtube", "tiktok", "instagram", "x"):
                items.append(_item(p, f"{p}{n}", f"clip {n} " + "very long words " * 20, NOW - n * DAY,
                                   views=123_456))
        panel = render_panel("T" * 100, rows, items, {}, NOW)
        self.assertLess(panel.text_length(), 3000)
        self.assertEqual(_text(build_view(panel)).count("[Instagram]"), 5)

    def test_announcement(self) -> None:
        yt = _item("youtube", "y", "Game 7 overtime winner", NOW)
        tt = _item("tiktok", "t", "game 7 ot winner", NOW)
        view = build_announcement([yt, tt], role_id=ROLE_ID, has_thumbnail=True)
        self.assertEqual(_text(view), f"### 🎬 New video\n**Game 7 overtime winner**\n<@&{ROLE_ID}>")
        kinds = {type(item).__name__ for item in view.walk_children()}
        self.assertIn("MediaGallery", kinds)
        labels = [b.label for b in view.walk_children() if isinstance(b, discord.ui.Button)]
        self.assertEqual(labels, ["Watch on YouTube", "TikTok"])
        self.assertNotIn("MediaGallery", {type(i).__name__ for i in
                                          build_announcement([yt], role_id=None, has_thumbnail=False).walk_children()})


class FakeSource:
    def __init__(self, platform: str, counts: tuple[tuple[str, int], ...] | None = (("followers", 10),),
                 items: list[Item] | None = None) -> None:
        self.platform = platform
        self.counts = counts
        self.items = items or []
        self.error: Exception | None = None
        self.skip_items = False
        self.notice: str | None = None
        self.refused: str | None = None

    async def fetch(self) -> Snapshot:
        if self.error is not None:
            raise self.error
        items = None if self.skip_items else tuple(sorted(self.items, key=lambda i: i.published, reverse=True))
        return Snapshot(self.platform, self.counts, items, f"https://example.com/{self.platform}")


def _image(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"\xff\xd8 not really a jpeg", headers={"content-type": "image/jpeg"})


class CogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.panel = FakeChannel()
        self.news = FakeChannel(channel_id=ANNOUNCE_ID)
        self.clock = Clock()
        self.youtube = FakeSource("youtube", (("subscribers", 6), ("views", 472), ("videos", 4)),
                                  [_item("youtube", "old", "An old video", NOW - 3 * DAY)])
        self.tiktok = FakeSource("tiktok", (("followers", 128),), [_item("tiktok", "old", "old clip", NOW - 3 * DAY)])
        self.discord = FakeSource("discord", (("members", 489), ("online", 124)))
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(_image))

    async def asyncTearDown(self) -> None:
        await self.http.aclose()
        self._tmp.cleanup()

    def _cog(self, *, sources: list[FakeSource] | None = None, **settings: Any) -> SocialPanelCog:
        values = {"channel_id": CHANNEL_ID, "title": "Our socials", "interval_seconds": 900,
                  "announce_channel_id": ANNOUNCE_ID, "announce_role_id": ROLE_ID, **settings}
        config = SimpleNamespace(social=SocialSettings(**values), data_dir=self.data_dir,
                                 guild_ids=frozenset({GUILD_ID}), owner_id=OWNER_ID)
        channels = {CHANNEL_ID: self.panel, ANNOUNCE_ID: self.news}

        async def wait_until_ready() -> None:
            return None

        bot = SimpleNamespace(config=config, owner_name="Owner", get_channel=channels.get,
                              wait_until_ready=wait_until_ready)
        return SocialPanelCog(bot, sources=sources or [self.youtube, self.tiktok, self.discord], http=self.http,
                              clock=self.clock)

    async def _ticks(self, cog: SocialPanelCog, count: int = 1) -> None:
        for _ in range(count):
            self.clock.now += 900
            await cog.tick()

    async def test_first_poll_posts_the_card_and_announces_nothing(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.assertEqual(len(self.panel.sent), 1)
        text = _text(self.panel.sent[0])
        self.assertIn("▶️ **YouTube** · 6 subscribers · 472 views · 4 videos", text)
        self.assertIn("💬 **Discord** · 489 members · 124 online", text)
        self.assertIn("**An old video**", text)
        self.assertEqual(self.news.sent, [])
        self.assertTrue((self.data_dir / "helper" / "social_panel.json").exists())

    async def test_a_new_video_is_announced_once_after_one_poll(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.youtube.items.append(_item("youtube", "new", "Game 7 overtime winner", NOW + 60,
                                        thumbnail="https://i.ytimg.com/vi/new/hq.jpg"))
        await self._ticks(cog)
        self.assertEqual(self.news.sent, [])  # waits one poll for cross-posts
        self.assertEqual(len(self.panel.edits), 1)
        await self._ticks(cog)
        self.assertEqual(len(self.news.sent), 1)
        self.assertIn("**Game 7 overtime winner**", _text(self.news.sent[0]))
        extras = self.news.sent_extras[0]
        self.assertIsInstance(extras["file"], discord.File)
        self.assertEqual([r.id for r in extras["allowed_mentions"].roles], [ROLE_ID])
        self.assertFalse(extras["allowed_mentions"].everyone)
        await self._ticks(cog, 2)
        self.assertEqual(len(self.news.sent), 1)

    async def test_same_clip_in_one_poll_is_one_message(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.youtube.items.append(_item("youtube", "new", "Game 7 overtime winner breakdown", NOW + 60))
        self.tiktok.items.append(_item("tiktok", "new", "x", NOW + 120,
                                       caption="That game 7 OT winner though #hockey #overtime #winner"))
        await self._ticks(cog, 2)
        self.assertEqual(len(self.news.sent), 1)
        labels = [b.label for b in self.news.sent[0].walk_children() if isinstance(b, discord.ui.Button)]
        self.assertEqual(labels, ["Watch on YouTube", "TikTok"])
        self.assertNotIn("file", self.news.sent_extras[0])  # no thumbnail URL on these items

    async def test_a_late_cross_post_edits_the_message(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.youtube.items.append(_item("youtube", "new", "Game 7 overtime winner breakdown", NOW + 60))
        await self._ticks(cog, 2)
        self.tiktok.items.append(_item("tiktok", "late", "x", NOW + 2000, caption="game 7 overtime winner #hockey"))
        await self._ticks(cog)
        self.assertEqual(len(self.news.sent), 1)
        message_id, view = self.news.edits[-1]
        self.assertEqual(message_id, 1001)
        self.assertIn("TikTok", [b.label for b in view.walk_children() if isinstance(b, discord.ui.Button)])

    async def test_a_refused_picture_in_an_edit_still_adds_the_link(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.youtube.items.append(_item("youtube", "new", "Game 7 overtime winner breakdown", NOW + 60,
                                        thumbnail="https://i.example.com/new.jpg"))
        await self._ticks(cog, 2)
        self.assertIn("file", self.news.sent_extras[0])
        original = FakePartial.edit

        async def edit(partial: FakePartial, **kwargs: Any) -> None:
            if any(isinstance(c, discord.ui.MediaGallery) for c in kwargs["view"].walk_children()):
                raise http_error(discord.HTTPException, 400)
            await original(partial, **kwargs)

        self.tiktok.items.append(_item("tiktok", "late", "x", NOW + 2000, caption="game 7 overtime winner #hockey"))
        with patch.object(FakePartial, "edit", edit):
            await self._ticks(cog)
        _, view = self.news.edits[-1]
        self.assertIn("TikTok", [b.label for b in view.walk_children() if isinstance(b, discord.ui.Button)])
        self.assertFalse(any(isinstance(c, discord.ui.MediaGallery) for c in view.walk_children()))

    async def test_old_or_many_new_videos(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.youtube.items.append(_item("youtube", "stale", "Found late", NOW - 2 * DAY))
        self.youtube.items += [_item("youtube", f"n{i}", f"Clip number {i}", NOW + i) for i in range(5)]
        await self._ticks(cog, 2)
        self.assertEqual(len(self.news.sent), 3)
        await self._ticks(cog)
        self.assertEqual(len(self.news.sent), 5)
        titles = "\n".join(_text(v) for v in self.news.sent)
        self.assertNotIn("Found late", titles)
        self.assertLess(titles.index("Clip number 0"), titles.index("Clip number 2"))

    async def test_a_platform_added_later_does_not_announce_its_old_videos(self) -> None:
        await self._cog(sources=[self.youtube, self.discord]).tick()
        cog = self._cog()  # the owner adds TikTok and restarts
        await self._ticks(cog, 2)
        self.assertEqual(self.news.sent, [])
        self.assertEqual(len(self.panel.sent), 1)  # the saved message is edited, not posted again
        self.tiktok.items.append(_item("tiktok", "new", "Fresh clip", self.clock.now + 10))
        await self._ticks(cog, 2)
        self.assertEqual(len(self.news.sent), 1)

    async def test_a_failing_source_keeps_its_numbers_and_the_others_update(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.discord.error = SourceError("Discord HTTP 503")
        self.youtube.counts = (("subscribers", 7), ("views", 500), ("videos", 5))
        await self._ticks(cog, 4)
        text = _text(self.panel.edits[-1][1])
        self.assertIn("7 subscribers", text)
        self.assertIn(f"💬 **Discord** · 489 members · 124 online\n-# last updated <t:{int(NOW)}:R>", text)
        self.assertIn("Discord failing: Discord HTTP 503", cog.status_line())

    async def test_feed_without_counts_shows_no_numbers_and_no_stale_line(self) -> None:
        self.youtube.counts = None  # no API key: the feed answers every poll but has no channel numbers
        cog = self._cog()
        await cog.tick()
        await self._ticks(cog, 4)
        text = _text(self.panel.edits[-1][1])
        self.assertIn("▶️ **YouTube** · numbers not available\n🎵", text)
        self.assertNotIn("checking", text)
        self.assertIn("An old video", text)

    async def test_api_failing_with_feed_working_keeps_old_counts_marked_stale(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.youtube.counts = None  # the API fails, the feed still answers
        self.youtube.items.append(_item("youtube", "new", "Fresh upload", NOW + 60))
        await self._ticks(cog, 4)
        text = _text(self.panel.edits[-1][1])
        self.assertIn(f"6 subscribers · 472 views · 4 videos\n-# last updated <t:{int(NOW)}:R>", text)
        self.assertIn("Fresh upload", text)

    async def test_sources_follow_the_settings(self) -> None:
        cog = self._cog()
        cog._sources = None
        cog.settings = replace(cog.settings, youtube_channel_id=YT_ID, tiktok_client_key="ck",
                               tiktok_client_secret="cs", tiktok_refresh_token="rt", instagram_token="ig",
                               x_client_id="xid", x_refresh_token="xrt")
        self.assertEqual([s.platform for s in cog.sources(GUILD_ID)],
                         ["youtube", "tiktok", "instagram", "x", "discord"])
        self.assertEqual(cog._tokens.path, self.data_dir / "helper" / "social_tokens.json")
        cog._sources = None
        cog.settings = replace(cog.settings, tiktok_client_key=None, instagram_token=None, x_client_id=None)
        self.assertEqual([s.platform for s in cog.sources(GUILD_ID)], ["youtube", "discord"])

    async def test_a_skipped_post_list_keeps_the_entries_and_announces_nothing(self) -> None:
        cog = self._cog()
        await cog.tick()
        self.youtube.items.append(_item("youtube", "new", "Fresh upload", NOW + 60))
        self.youtube.skip_items = True
        await self._ticks(cog, 2)
        text = _text(self.panel.edits[-1][1])
        self.assertIn("An old video", text)
        self.assertNotIn("Fresh upload", text)
        self.assertEqual(self.news.sent, [])

    async def test_sign_in_notices_show_on_the_card_and_in_the_status(self) -> None:
        self.tiktok.notice = f"sign-in runs out <t:{int(NOW + 9 * DAY)}:R>"
        cog = self._cog()
        await cog.tick()
        self.assertIn("🎵 **TikTok** · 128 followers\n-# ⚠️ sign-in runs out", _text(self.panel.sent[0]))
        self.assertIn(f"TikTok sign-in runs out <t:{int(NOW + 9 * DAY)}:R>", cog.status_line())
        self.tiktok.refused = "TikTok refused the sign-in (invalid_grant); sign in again"
        self.tiktok.error = SourceError(self.tiktok.refused)
        await self._ticks(cog)
        self.assertIn("🎵 **TikTok** · 128 followers\n-# ⚠️ needs a new sign-in", _text(self.panel.edits[-1][1]))
        self.assertIn("TikTok failing: TikTok refused the sign-in (invalid_grant)", cog.status_line())

    async def test_without_an_announce_channel_nothing_is_announced(self) -> None:
        cog = self._cog(announce_channel_id=None)
        await cog.tick()
        self.youtube.items.append(_item("youtube", "new", "Fresh", NOW + 60))
        await self._ticks(cog, 2)
        self.assertEqual(self.news.sent, [])
        self.assertEqual(cog.state.pending, [])
        self.assertIn("new-video messages off", cog.status_line())

    async def test_stats_older_than_30_days_are_dropped(self) -> None:
        cog = self._cog()
        await cog.tick()
        panel = cog.render(NOW + 31 * DAY, ["youtube", "discord"])
        text = "\n".join(part for block in panel.blocks for part in block)
        self.assertNotIn("472 views", text)
        self.assertIn("▶️ **YouTube** · numbers not available", text)


class BootTests(unittest.IsolatedAsyncioTestCase):
    async def test_social_cog_registers_on_the_real_bot(self) -> None:
        from market_digest_bot.helper.bot import HelperBot, HelperCog
        from market_digest_bot.helper.config import HelperConfig

        with tempfile.TemporaryDirectory() as tmp:
            env = {"DISCORD_TOKEN": "t", "ANTHROPIC_API_KEY": "k", "HELPER_OWNER_ID": str(OWNER_ID),
                   "HELPER_GUILD_IDS": str(GUILD_ID), "DATA_DIR": tmp, "HELPER_SOCIAL_CHANNEL_ID": str(CHANNEL_ID),
                   "HELPER_YOUTUBE_CHANNEL_ID": "bad"}
            with patch("market_digest_bot.helper.config.load_helper_env"), patch.dict(os.environ, env, clear=True):
                config = HelperConfig.from_env()
            self.assertEqual(config.social.channel_id, CHANNEL_ID)
            bot = HelperBot(config)
            async with bot:
                cog = SocialPanelCog(bot)
                await bot.add_cog(cog, guilds=bot._guild_objects)
                self.assertIsNotNone(bot.tree.get_command("social_panel_repost", guild=discord.Object(id=GUILD_ID)))
                interaction = SimpleNamespace(user=SimpleNamespace(id=1),
                                              response=SimpleNamespace(send_message=AsyncMock()))
                await HelperCog.helper_status.callback(HelperCog(bot), interaction)
                status = interaction.response.send_message.await_args.args[0]
                self.assertIn(f"**Social panel:** <#{CHANNEL_ID}>", status)
                self.assertIn("ignored: HELPER_YOUTUBE_CHANNEL_ID", status)
                await bot.remove_cog("SocialPanelCog", guilds=bot._guild_objects)


if __name__ == "__main__":
    unittest.main()
