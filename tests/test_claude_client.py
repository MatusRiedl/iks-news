from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from market_digest_bot import claude_client


def _message(*, stop_reason: str = "end_turn", text: str = '{"ok": true}', **usage) -> SimpleNamespace:
    return SimpleNamespace(
        model="claude-opus-5-5",
        stop_reason=stop_reason,
        stop_details=None,
        usage=SimpleNamespace(
            input_tokens=usage.get("input_tokens", 1000),
            output_tokens=usage.get("output_tokens", 500),
            cache_read_input_tokens=usage.get("cache_read_input_tokens", 0),
            cache_creation_input_tokens=usage.get("cache_creation_input_tokens", 0),
        ),
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
    )


class _FakeStream:
    def __init__(self, message: SimpleNamespace) -> None:
        self._message = message

    async def __aenter__(self) -> "_FakeStream":
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def get_final_message(self) -> SimpleNamespace:
        return self._message


class _FakeClient:
    def __init__(self, message: SimpleNamespace) -> None:
        self.calls: list[dict] = []
        outer = self

        class _Messages:
            def stream(self, **kwargs):
                outer.calls.append(kwargs)
                return _FakeStream(message)

        self.beta = SimpleNamespace(messages=_Messages())


SCHEMA = {
    "type": "object",
    "properties": {
        "items": {"type": "array", "items": {"type": "string", "maxLength": 5}, "minItems": 1, "maxItems": 3},
        "score": {"type": "number", "minimum": 0, "maximum": 10},
    },
    "required": ["items", "score"],
    "additionalProperties": False,
}


class ClaudeJsonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        claude_client.configure(api_key="test-key")

    def tearDown(self) -> None:
        claude_client.configure(api_key=None)

    async def _run(self, message: SimpleNamespace, **kwargs) -> tuple[str, dict]:
        client = _FakeClient(message)
        with patch.object(claude_client, "_get_client", return_value=client):
            text = await claude_client.claude_json(system="sys", prompt="p", schema=SCHEMA, label="test", **kwargs)
        return text, client.calls[0]

    async def test_request_body(self) -> None:
        text, body = await self._run(_message())

        self.assertEqual(text, '{"ok": true}')
        self.assertEqual(body["model"], "claude-opus-5-5")
        self.assertEqual(body["max_tokens"], 64_000)
        self.assertEqual(body["system"], "sys")
        self.assertEqual(body["messages"], [{"role": "user", "content": "p"}])
        self.assertEqual(body["output_config"]["effort"], "xhigh")
        self.assertEqual(body["output_config"]["format"]["type"], "json_schema")
        self.assertEqual(body["fallbacks"], "default")
        self.assertEqual(body["betas"], ["server-side-fallback-2026-07-01"])
        # Opus 5.5 rejects both with a 400.
        self.assertNotIn("thinking", body)
        self.assertNotIn("temperature", body)

    async def test_effort_override(self) -> None:
        _, body = await self._run(_message(), effort="high")

        self.assertEqual(body["output_config"]["effort"], "high")

    async def test_schema_keywords_stripped(self) -> None:
        _, body = await self._run(_message())

        sent = body["output_config"]["format"]["schema"]
        self.assertEqual(
            sent["properties"]["items"],
            {"type": "array", "items": {"type": "string"}},
        )
        self.assertEqual(sent["properties"]["score"], {"type": "number"})
        self.assertFalse(sent["additionalProperties"])
        self.assertIn("maxItems", SCHEMA["properties"]["items"], "the caller's schema must not be mutated")

    async def test_refusal_raises(self) -> None:
        with self.assertRaises(claude_client.ClaudeResponseError):
            await self._run(_message(stop_reason="refusal", text=""))

    async def test_max_tokens_raises(self) -> None:
        with self.assertRaises(claude_client.ClaudeResponseError):
            await self._run(_message(stop_reason="max_tokens", text='{"ok": tr'))

    async def test_empty_text_raises(self) -> None:
        with self.assertRaises(claude_client.ClaudeResponseError):
            await self._run(_message(text="  "))

    async def test_usage_is_logged_with_cost(self) -> None:
        with self.assertLogs("market_digest_bot", level="INFO") as logs:
            await self._run(_message(input_tokens=20_000, output_tokens=10_000))

        line = next(entry for entry in logs.output if "Claude test" in entry)
        self.assertIn("in=20000 out=10000", line)
        self.assertIn("est=$0.2800", line)

    async def test_unconfigured_client_raises(self) -> None:
        claude_client.configure(api_key=None)

        with self.assertRaises(RuntimeError):
            await claude_client.claude_json(system="s", prompt="p", schema=SCHEMA, label="test")


class ClaudeHelpersTests(unittest.TestCase):
    def test_cost_estimate_includes_cache(self) -> None:
        usage = SimpleNamespace(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_input_tokens=1_000_000,
            cache_creation_input_tokens=0,
        )

        self.assertAlmostEqual(claude_client.estimate_cost_usd(usage, "claude-opus-5-5"), 24.20)
        self.assertAlmostEqual(claude_client.estimate_cost_usd(usage, "claude-sonnet-5-5"), 12.20)
        # Unknown models are priced as Opus, so the estimate never runs low.
        self.assertAlmostEqual(claude_client.estimate_cost_usd(usage, "claude-new-model"), 24.20)

    def test_invalid_effort_falls_back_to_default(self) -> None:
        with self.assertLogs("market_digest_bot", level="WARNING"):
            self.assertEqual(claude_client._resolve_effort("extreme"), "xhigh")
        self.assertEqual(claude_client._resolve_effort(" HIGH "), "high")

    def test_is_configured(self) -> None:
        claude_client.configure(api_key="  ")
        self.assertFalse(claude_client.is_configured())
        claude_client.configure(api_key="k")
        self.assertTrue(claude_client.is_configured())
        claude_client.configure(api_key=None)


if __name__ == "__main__":
    unittest.main()
