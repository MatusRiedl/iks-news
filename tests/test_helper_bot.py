from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from market_digest_bot.helper.bot import (
    DailySpend,
    HelperBot,
    RateLimiter,
    Trigger,
    classify_trigger,
    find_channel,
    readable_content,
    render_answer,
)

OWNER = 100
BOT = 200
USER = 300
OTHER = 400


def _classify(**overrides) -> Trigger:
    kwargs = {
        "author_id": USER,
        "author_is_bot": False,
        "owner_id": OWNER,
        "bot_id": BOT,
        "is_dm": False,
        "mentions_bot": False,
        "reply_to_author_id": None,
    }
    kwargs.update(overrides)
    return classify_trigger(**kwargs)


class ClassifyTriggerTests(unittest.TestCase):
    def test_bots_are_ignored(self):
        self.assertIs(_classify(author_id=OTHER, author_is_bot=True, mentions_bot=True), Trigger.IGNORE)

    def test_owner_dm_or_bot_mention_gets_an_answer(self):
        self.assertIs(_classify(author_id=OWNER, is_dm=True), Trigger.ANSWER_NOW)
        self.assertIs(_classify(author_id=OWNER, mentions_bot=True), Trigger.ANSWER_NOW)
        # An explicit mention wins over capturing the reply.
        self.assertIs(_classify(author_id=OWNER, mentions_bot=True, reply_to_author_id=USER), Trigger.ANSWER_NOW)

    def test_owner_replies_are_captured(self):
        self.assertIs(_classify(author_id=OWNER, reply_to_author_id=USER), Trigger.CAPTURE_MEMORY)
        self.assertIs(_classify(author_id=OWNER, reply_to_author_id=BOT), Trigger.CAPTURE_MEMORY)

    def test_owner_chatter_is_ignored(self):
        self.assertIs(_classify(author_id=OWNER), Trigger.IGNORE)
        self.assertIs(_classify(author_id=OWNER, reply_to_author_id=OWNER), Trigger.IGNORE)

    def test_user_dm_mention_or_reply_to_bot_gets_an_answer(self):
        self.assertIs(_classify(is_dm=True), Trigger.ANSWER_NOW)
        self.assertIs(_classify(mentions_bot=True), Trigger.ANSWER_NOW)
        self.assertIs(_classify(reply_to_author_id=BOT), Trigger.ANSWER_NOW)

    def test_other_user_messages_are_ignored(self):
        self.assertIs(_classify(), Trigger.IGNORE)
        self.assertIs(_classify(reply_to_author_id=OTHER), Trigger.IGNORE)
        self.assertIs(_classify(reply_to_author_id=OWNER), Trigger.IGNORE)


class ReadableContentTests(unittest.TestCase):
    def test_mentions_become_names_and_the_bot_mention_goes(self):
        text = readable_content(
            "<@200> <@&55> ask <@!300> and <@999> in <@&77>",
            bot_id=BOT,
            bot_role_id=55,
            names={USER: "Jana"},
        )
        self.assertEqual(text, "ask @Jana and @someone in @role")


class _History:
    """Stands in for channel.history(): yields the given messages, newest first."""

    def __init__(self, messages):
        self._messages = messages

    def __call__(self, **_kwargs):
        return self

    def __aiter__(self):
        self._iter = iter(self._messages)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration from None


class BuildQuestionTests(unittest.IsolatedAsyncioTestCase):
    NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    def _msg(self, content: str, files=(), *, author_id: int = USER, minutes_ago: float = 0, history=()):
        return SimpleNamespace(
            id=1,
            content=content,
            author=SimpleNamespace(id=author_id, display_name="Jana", bot=False),
            attachments=[
                SimpleNamespace(
                    filename=name, content_type=None, size=len(data), width=None, height=None,
                    read=AsyncMock(return_value=data),
                )
                for name, data in files
            ],
            created_at=self.NOW - timedelta(minutes=minutes_ago),
            mentions=[],
            guild=None,
            channel=SimpleNamespace(id=9, name="help", history=_History(list(history))),
        )

    async def _build(self, message, reference=None):
        bot = SimpleNamespace(user=SimpleNamespace(id=BOT), _server_history=lambda _m: None)
        bot._readable = lambda m: HelperBot._readable(bot, m)
        bot._line_text = lambda m, limit=None: HelperBot._line_text(bot, m, limit)
        return await HelperBot._build_question(bot, message, reference)

    async def test_image_only_mention_is_answered(self):
        question = await self._build(self._msg(f"<@{BOT}>", [("shot.png", b"\x89PNG\r\n\x1a\n0000")]))
        self.assertIn("attached files", question.text)
        self.assertEqual([p.kind for p in question.attachments], ["image"])

    async def test_bare_mention_uses_the_askers_recent_file(self):
        earlier = self._msg("", [("game.log", b"ERROR: no audio device")], minutes_ago=2)
        question = await self._build(self._msg(f"<@{BOT}>", history=[earlier]))
        self.assertIn("attached files", question.text)
        self.assertIn("ERROR: no audio device", question.attachments[0].blocks[0]["text"])
        self.assertEqual(question.recent_messages, ["[11:58] Jana: [attachment: game.log]"])

    async def test_question_reads_someone_elses_earlier_file(self):
        earlier = self._msg("", [("message.txt", b"Initialized: Profiler")], author_id=OTHER, minutes_ago=42)
        question = await self._build(self._msg(f"<@{BOT}> check the logs above", history=[earlier]))
        self.assertEqual(question.text, "check the logs above")
        (part,) = question.attachments
        self.assertIn('where="posted earlier in the channel"', part.blocks[0]["text"])
        self.assertIn("Initialized: Profiler", part.blocks[0]["text"])

    async def test_bare_mention_without_files_is_ignored(self):
        self.assertIsNone(await self._build(self._msg(f"<@{BOT}>")))

    async def test_reply_without_text_answers_the_replied_message(self):
        reference = self._msg("my game crashes", [("crash.txt", b"Access violation")], author_id=OTHER)
        question = await self._build(self._msg(f"<@{BOT}>"), reference)
        self.assertIn("replies to", question.text)
        self.assertEqual(question.replied_to, "Jana: my game crashes [attachment: crash.txt]")
        self.assertEqual(question.attachments[0].name, "crash.txt")


class FindChannelTests(unittest.TestCase):
    CHANNELS = [
        SimpleNamespace(name="📜・welcome"),
        SimpleNamespace(name="🏒・nhl-legacy"),
        SimpleNamespace(name="🏒・nhl-19"),
        SimpleNamespace(name="projects"),
    ]

    def _find(self, name: str) -> str | None:
        channel = find_channel(self.CHANNELS, name)
        return channel.name if channel else None

    def test_emoji_prefix_case_and_separators_are_ignored(self):
        self.assertEqual(self._find("nhl-legacy"), "🏒・nhl-legacy")
        self.assertEqual(self._find("#NHL Legacy"), "🏒・nhl-legacy")
        self.assertEqual(self._find("welcome"), "📜・welcome")
        self.assertEqual(self._find("🏒・nhl-19"), "🏒・nhl-19")
        self.assertEqual(self._find("projects"), "projects")

    def test_unique_partial_match_only(self):
        self.assertEqual(self._find("legacy"), "🏒・nhl-legacy")
        self.assertIsNone(self._find("nhl"))
        self.assertIsNone(self._find("general"))


class RenderAnswerTests(unittest.TestCase):
    def test_escalation_pings_the_owner(self):
        text, ping = render_answer("Not in the files.\n\n[[ESCALATE]]", owner_id=OWNER, asker_is_owner=False)
        self.assertEqual(text, "Not in the files.\n\n<@100>")
        self.assertTrue(ping)

    def test_owner_is_not_pinged_about_their_own_question(self):
        text, ping = render_answer("Not in the files.\n\n[[ESCALATE]]", owner_id=OWNER, asker_is_owner=True)
        self.assertEqual(text, "Not in the files.")
        self.assertFalse(ping)

    def test_plain_answer_is_unchanged(self):
        self.assertEqual(render_answer("Run setup.exe.", owner_id=OWNER, asker_is_owner=False), ("Run setup.exe.", False))


class RateLimiterTests(unittest.TestCase):
    def test_user_cooldown_and_guild_cap(self):
        now = [0.0]
        limiter = RateLimiter(user_cooldown_seconds=20, guild_limit=3, guild_window_seconds=100, clock=lambda: now[0])
        self.assertTrue(limiter.allow(USER, 1))
        self.assertFalse(limiter.allow(USER, 1))
        now[0] = 21
        self.assertTrue(limiter.allow(USER, 1))
        self.assertTrue(limiter.allow(OTHER, 1))
        self.assertFalse(limiter.allow(OWNER, 1))  # guild cap of 3 reached
        self.assertTrue(limiter.allow(OWNER, 2))  # other guilds have their own cap
        now[0] = 101
        self.assertTrue(limiter.allow(OWNER, 1))  # the first hit left the window


class DailySpendTests(unittest.TestCase):
    def test_cap_survives_a_restart_and_resets_the_next_day(self):
        day = ["2026-10-20"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "helper" / "spend.json"
            spend = DailySpend(path, 1.0, today=lambda: day[0])
            spend.add(0.6)
            self.assertFalse(spend.exhausted())
            spend.add(0.5)
            self.assertTrue(spend.exhausted())

            restarted = DailySpend(path, 1.0, today=lambda: day[0])
            self.assertAlmostEqual(restarted.spent(), 1.1)
            self.assertTrue(restarted.exhausted())

            day[0] = "2026-10-21"
            self.assertEqual(restarted.spent(), 0.0)
            self.assertFalse(restarted.exhausted())

    def test_zero_budget_means_no_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            spend = DailySpend(Path(tmp) / "spend.json", 0.0)
            spend.add(50.0)
            self.assertFalse(spend.exhausted())


if __name__ == "__main__":
    unittest.main()
