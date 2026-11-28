from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anthropic
import httpx2

from market_digest_bot import claude_client
from market_digest_bot.helper import answer as answer_module
from market_digest_bot.helper.answer import MAX_TOOL_ROUNDS, Question, answer_question, run_tool
from market_digest_bot.helper.attachments import AttachmentPart
from market_digest_bot.helper.knowledge import KnowledgeBase, RepoSpec
from market_digest_bot.helper.memory import MemoryStore

_USAGE = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=0, cache_creation_input_tokens=0)


def _text_response(text: str, stop: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)], stop_reason=stop, usage=_USAGE, model="claude-sonnet-5-5"
    )


def _tool_response(tool_id: str = "tu_1", name: str = "search_repos", tool_input: dict | None = None) -> SimpleNamespace:
    block = SimpleNamespace(type="tool_use", id=tool_id, name=name, input=tool_input or {"query": "install", "repo": ""})
    return SimpleNamespace(content=[block], stop_reason="tool_use", usage=_USAGE, model="claude-sonnet-5-5")


def _bad_request() -> anthropic.BadRequestError:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(400, request=request)
    return anthropic.BadRequestError("Could not process image", response=response, body=None)


def _client(*responses) -> SimpleNamespace:
    return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=AsyncMock(side_effect=list(responses)))))


class AnswerQuestionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        data_dir = Path(self._tmp.name)
        repo = data_dir / "helper" / "repos" / "demo"
        repo.mkdir(parents=True)
        (repo / "README.md").write_text("# Demo\nInstall: run setup.exe as admin.\n", encoding="utf-8")
        self.kb = KnowledgeBase(
            data_dir, [RepoSpec(name="demo", github="o/demo", branch=None, description="Demo.", links=(), exclude=())]
        )
        self.kb.load()
        self.memory = MemoryStore(data_dir / "helper" / "memory.json")
        self.question = Question(
            text="How do I install the demo?",
            asker="Jana",
            channel_name="help",
            recent_messages=["[10:00] Jana: hi"],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def _ask(self, client) -> answer_module.Answer:
        self.round_costs: list[float] = []
        return await answer_question(
            self.question,
            kb=self.kb,
            memory=self.memory,
            owner_name="Owner",
            model="claude-sonnet-5-5",
            effort="medium",
            client=client,
            on_cost=self.round_costs.append,
        )

    async def test_tool_round_then_answer(self):
        client = _client(_tool_response(), _text_response("Run `setup.exe` as admin (demo/README.md)."))
        result = await self._ask(client)

        self.assertEqual(result.text, "Run `setup.exe` as admin (demo/README.md).")
        self.assertFalse(result.escalate)
        self.assertEqual(result.rounds, 2)
        # Sonnet prices (the test passes the model explicitly): 1000 in x $2 + 200 out x $10 per million, per round.
        self.assertEqual(self.round_costs, [0.004, 0.004])
        self.assertAlmostEqual(result.cost_usd, 0.008)

        create = client.beta.messages.create
        self.assertEqual(create.await_count, 2)
        kwargs = create.await_args.kwargs
        self.assertEqual(kwargs["model"], "claude-sonnet-5-5")
        self.assertEqual(kwargs["output_config"], {"effort": "medium"})
        self.assertEqual(kwargs["betas"], [claude_client.FALLBACK_BETA])
        self.assertNotIn("thinking", kwargs)
        self.assertNotIn("temperature", kwargs)
        self.assertNotIn("tool_choice", kwargs)
        self.assertEqual(kwargs["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertIn("Owner's AI assistant", kwargs["system"][0]["text"])
        self.assertIn("## demo (o/demo)", kwargs["system"][0]["text"])
        for tool in kwargs["tools"]:
            self.assertTrue(tool["strict"])
            self.assertFalse(tool["input_schema"]["additionalProperties"])

        messages = kwargs["messages"]
        self.assertIn('<question from="Jana">', messages[0]["content"])
        self.assertEqual(messages[1]["role"], "assistant")
        tool_result = messages[2]["content"][0]
        self.assertEqual(tool_result["tool_use_id"], "tu_1")
        self.assertFalse(tool_result["is_error"])
        self.assertIn("setup.exe", tool_result["content"])

    async def test_tool_budget_forces_a_final_answer(self):
        responses = [_tool_response(f"tu_{i}") for i in range(MAX_TOOL_ROUNDS)] + [_text_response("Best guess.")]
        client = _client(*responses)
        result = await self._ask(client)
        self.assertEqual(result.rounds, MAX_TOOL_ROUNDS + 1)
        messages = client.beta.messages.create.await_args.kwargs["messages"]
        self.assertEqual(messages[-1]["content"][-1]["type"], "text")
        self.assertIn("Tool budget used up", messages[-1]["content"][-1]["text"])

    async def test_endless_tool_calls_raise(self):
        client = _client(*[_tool_response(f"tu_{i}") for i in range(MAX_TOOL_ROUNDS + 1)])
        with self.assertRaises(claude_client.ClaudeResponseError):
            await self._ask(client)
        self.assertEqual(client.beta.messages.create.await_count, MAX_TOOL_ROUNDS + 1)
        # A failed answer still counts toward the daily budget.
        self.assertEqual(len(self.round_costs), MAX_TOOL_ROUNDS + 1)

    async def test_escalation_marker_is_reported(self):
        result = await self._ask(_client(_text_response("I don't know the release date.\n[[ESCALATE]]")))
        self.assertTrue(result.escalate)

    async def test_refusal_raises(self):
        with self.assertRaises(claude_client.ClaudeResponseError):
            await self._ask(_client(_text_response("", stop="refusal")))

    async def test_attachments_go_before_the_question(self):
        image = AttachmentPart(
            kind="image",
            name="shot.png",
            blocks=[
                {"type": "text", "text": '<attachment n="1" filename="shot.png" type="image"/>'},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
            ],
        )
        log = AttachmentPart(kind="text", name="game.log", blocks=[{"type": "text", "text": "<attachment n=\"2\">x</attachment>"}])
        self.question.attachments = [image, log]
        self.question.attachment_notes = ["clip.mp4: file type not supported"]
        client = _client(_text_response("Update the GPU driver."))
        await self._ask(client)

        content = client.beta.messages.create.await_args.kwargs["messages"][0]["content"]
        self.assertEqual([block["type"] for block in content], ["text", "image", "text", "text"])
        self.assertEqual(content[1]["source"]["media_type"], "image/png")
        prompt = content[-1]["text"]
        self.assertIn("<attachments_skipped>\n- clip.mp4: file type not supported\n</attachments_skipped>", prompt)
        self.assertTrue(prompt.endswith('<question from="Jana">\nHow do I install the demo?\n</question>'))

    async def test_rejected_images_are_retried_without_them(self):
        image = AttachmentPart(
            kind="image",
            name="shot.png",
            blocks=[
                {"type": "text", "text": "label"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
            ],
        )
        log = AttachmentPart(kind="text", name="game.log", blocks=[{"type": "text", "text": "log body"}])
        self.question.attachments = [image, log]
        client = _client(_bad_request(), _text_response("Reinstall."))
        result = await self._ask(client)

        self.assertEqual(result.text, "Reinstall.")
        create = client.beta.messages.create
        self.assertEqual(create.await_count, 2)
        content = create.await_args.kwargs["messages"][0]["content"]
        self.assertEqual([block["text"] for block in content[:-1]], ["log body"])
        self.assertIn("- shot.png: the image couldn't be read", content[-1]["text"])
        # Only the request that ran is billed.
        self.assertEqual(len(self.round_costs), 1)

    async def test_placeholder_text_stays_out_of_the_memory_search(self):
        self.memory.add("Which files do I need?", "Only the installer.", source="manual")
        self.question.text = answer_module.ATTACHMENT_QUESTION
        client = _client(_text_response("Update the driver."))
        await self._ask(client)
        prompt = client.beta.messages.create.await_args.kwargs["messages"][0]["content"]
        self.assertNotIn("<owner_answers>", prompt)

    async def test_bad_request_without_images_raises(self):
        with self.assertRaises(anthropic.BadRequestError):
            await self._ask(_client(_bad_request()))

    async def test_remembered_answers_go_into_the_prompt(self):
        self.memory.add("How do I install the demo?", "Use the new web installer instead.", source="manual")
        client = _client(_text_response("Use the web installer."))
        await self._ask(client)
        prompt = client.beta.messages.create.await_args.kwargs["messages"][0]["content"]
        self.assertIn("<owner_answers>", prompt)
        self.assertIn("Use the new web installer instead.", prompt)


class RunToolTests(unittest.TestCase):
    def test_unknown_tool_and_bad_input_are_errors(self):
        kb = KnowledgeBase(Path(tempfile.gettempdir()) / "unused-helper-kb", [])
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / "memory.json")
            self.assertEqual(run_tool("nope", {}, kb=kb, memory=memory)[1], True)
            content, is_error = run_tool(
                "read_file", {"repo": "x", "path": "a", "start_line": "abc", "end_line": 0}, kb=kb, memory=memory
            )
            self.assertTrue(is_error)
            self.assertIn("Bad input", content)
            self.assertEqual(
                run_tool("search_memory", {"query": "anything"}, kb=kb, memory=memory),
                ("No remembered answers match.", False),
            )


if __name__ == "__main__":
    unittest.main()
