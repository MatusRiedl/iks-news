from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from market_digest_bot.helper.bot import (
    DailySpend,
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
