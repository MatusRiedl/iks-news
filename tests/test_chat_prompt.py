from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
IKSAI_DIR = ROOT / "iksAI"
if str(IKSAI_DIR) not in sys.path:
    sys.path.insert(0, str(IKSAI_DIR))

import chat_handler  # noqa: E402


def _mock_openai_response(output_text: str) -> SimpleNamespace:
    return SimpleNamespace(output_text=output_text)


class TestChatPrompt(unittest.TestCase):
    def test_persona_mentions_distilled_rules(self) -> None:
        persona = (IKSAI_DIR / "chat_persona.md").read_text(encoding="utf-8")
        self.assertIn("Reply only when you are adding value", persona)
        self.assertIn("Match reply length to question complexity", persona)
        self.assertIn("Do not ask follow-up questions", persona)
        self.assertIn("Speak Slovak by default", persona)
        self.assertIn("use the exact Discord mention", persona)
        self.assertIn("skip when low-value", persona)
        self.assertNotIn("Aim for up to 4 short sentences", persona)

    def test_persona_contains_direct_mention_rules(self) -> None:
        persona = (IKSAI_DIR / "chat_persona.md").read_text(encoding="utf-8")
        self.assertIn("Direct Mention Rules", persona)
        self.assertIn("SKIP only when", persona)
        self.assertIn("Do not repeat points you have already made", persona)

    def test_persona_contains_proactive_rules(self) -> None:
        persona = (IKSAI_DIR / "chat_persona.md").read_text(encoding="utf-8")
        self.assertIn("Proactive Rules", persona)
        self.assertIn("90 minutes", persona)
        self.assertIn("Do not chime in if you have already commented", persona)

    def test_sanitize_reply_removes_only_the_trailing_question_mark(self) -> None:
        """The persona bans ending on a question, not hedging mid-reply.

        Stripping every `?` also flattened tentative phrasing into flat
        assertions, which works against the accuracy rules.
        """
        self.assertEqual(
            chat_handler._sanitize_reply("Nasdaq je core bet? BTC je chaos?"),
            "Nasdaq je core bet? BTC je chaos.",
        )

    def test_sanitize_reply_keeps_mid_reply_question_marks(self) -> None:
        self.assertEqual(
            chat_handler._sanitize_reply("Ci to vydrzi? Neviem, nemam na to data."),
            "Ci to vydrzi? Neviem, nemam na to data.",
        )

    def test_sanitize_reply_replaces_em_dashes(self) -> None:
        self.assertEqual(
            chat_handler._sanitize_reply("Nasdaq je core bet — BTC je side bet – viac chaosu"),
            "Nasdaq je core bet , BTC je side bet , viac chaosu",
        )

    def test_classify_agreement_reaction_detects_strong_agreement(self) -> None:
        self.assertEqual(chat_handler.classify_agreement_reaction("presne tak, toto je spot on"), "👌")

    def test_classify_agreement_reaction_detects_light_agreement(self) -> None:
        self.assertEqual(chat_handler.classify_agreement_reaction("yeah, makes sense"), "👍")

    def test_classify_agreement_reaction_returns_none_for_neutral_text(self) -> None:
        self.assertIsNone(chat_handler.classify_agreement_reaction("to je len jedna z moznosti"))

    def test_classify_agreement_reaction_uses_shiner_for_strong_agreement(self) -> None:
        self.assertEqual(chat_handler.classify_agreement_reaction("concur, fully agree"), "shiner")

    def test_resolve_mentions_rewrites_display_name_mentions(self) -> None:
        text = "hmm @Smajl87 toto je good"
        resolved = chat_handler._resolve_mentions(
            text,
            [
                {
                    "id": "123456789",
                    "display_name": "Smajl87",
                    "username": "smaj87",
                }
            ],
        )
        self.assertEqual(resolved, "hmm <@123456789> toto je good")

    def test_finalize_reply_rejects_duplicate_assistant_message(self) -> None:
        result = chat_handler._finalize_reply(
            "podla mna toto je fakt good bet 😄",
            recent_messages=[
                {
                    "role": "assistant",
                    "content": "podla mna toto je fakt good bet",
                }
            ],
        )
        self.assertIsNone(result)

    def test_get_ai_response_returns_none_for_skip(self) -> None:
        mock_client = SimpleNamespace(
            responses=SimpleNamespace(
                create=AsyncMock(return_value=_mock_openai_response("SKIP"))
            )
        )
        with patch.object(chat_handler, "AsyncOpenAI", return_value=mock_client):
            result = asyncio.run(
                chat_handler.get_ai_response(
                    "hej",
                    channel_history=[],
                    digest_text=None,
                    mentioned_users=None,
                    api_key="test-key",
                )
            )
        self.assertIsNone(result)

    def test_get_proactive_response_returns_none_for_skip(self) -> None:
        mock_client = SimpleNamespace(
            responses=SimpleNamespace(
                create=AsyncMock(return_value=_mock_openai_response("SKIP"))
            )
        )
        with patch.object(chat_handler, "AsyncOpenAI", return_value=mock_client):
            result = asyncio.run(
                chat_handler.get_proactive_response(
                    [{"role": "user", "author": "join3r", "author_id": "42", "content": "btc ide hore"}],
                    digest_text=None,
                    api_key="test-key",
                )
            )
        self.assertIsNone(result)

    def test_channel_context_injected_in_system_prompt(self) -> None:
        captured: list[dict] = []

        async def _fake_create(**kwargs):
            captured.append(kwargs)
            return _mock_openai_response("SKIP")

        mock_client = SimpleNamespace(
            responses=SimpleNamespace(create=AsyncMock(side_effect=_fake_create))
        )
        ctx_block = "--- CHANNEL CONTEXT ---\ntest context\n--- END CHANNEL CONTEXT ---"
        with patch.object(chat_handler, "_get_openai_client", return_value=mock_client):
            asyncio.run(
                chat_handler.get_proactive_response(
                    [{"role": "user", "author": "x", "author_id": "1", "content": "hi"}],
                    channel_context=ctx_block,
                    api_key="test-key",
                )
            )
        system_content = captured[0]["input"][0]["content"]
        self.assertIn("CHANNEL CONTEXT", system_content)
        self.assertIn("test context", system_content)

    def test_channel_context_none_does_not_inject(self) -> None:
        captured: list[dict] = []

        async def _fake_create(**kwargs):
            captured.append(kwargs)
            return _mock_openai_response("SKIP")

        mock_client = SimpleNamespace(
            responses=SimpleNamespace(create=AsyncMock(side_effect=_fake_create))
        )
        with patch.object(chat_handler, "_get_openai_client", return_value=mock_client):
            asyncio.run(
                chat_handler.get_proactive_response(
                    [{"role": "user", "author": "x", "author_id": "1", "content": "hi"}],
                    channel_context=None,
                    api_key="test-key",
                )
            )
        system_content = captured[0]["input"][0]["content"]
        self.assertNotIn("CHANNEL CONTEXT", system_content)

    def test_channel_context_defaults_to_none(self) -> None:
        mock_client = SimpleNamespace(
            responses=SimpleNamespace(
                create=AsyncMock(return_value=_mock_openai_response("SKIP"))
            )
        )
        with patch.object(chat_handler, "_get_openai_client", return_value=mock_client):
            result = asyncio.run(
                chat_handler.get_proactive_response(
                    [{"role": "user", "author": "x", "author_id": "1", "content": "hi"}],
                    api_key="test-key",
                )
            )
        self.assertIsNone(result)
