from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import AsyncMock, Mock, patch

from market_digest_bot import ai_processor, portfolio
from market_digest_bot.models import NewsItem
from market_digest_bot.news_fetcher import NewsBundle

VALID_DIGEST = '{"overview":"Claude summary.","macro":[{"index":0}],"stock":[],"crypto":[]}'


def _news(title: str) -> NewsItem:
    return NewsItem(
        title=title,
        summary="Short summary.",
        source="Test Source",
        url="https://example.com",
        published_at=None,
    )


def _bundle() -> NewsBundle:
    return NewsBundle(
        macro_news=[_news("Oil jumps after OPEC meeting")],
        stock_news=[_news("Tesla misses delivery expectations")],
        crypto_news=[_news("Bitcoin rises after ETF inflows")],
        indexes=[],
        gainers=[],
        losers=[],
    )


class AiProviderRoutingTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        ai_processor.configure(
            ollama_base_url=None,
            ollama_model=None,
            gemini_api_key=None,
            groq_api_key=None,
        )

    async def _capture_request(self, **kwargs) -> dict:
        """Run _openai_request against a stubbed transport and return the body sent."""
        captured: dict = {}

        class _Response:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return {"choices": [{"message": {"content": "{}"}}]}

        async def _post(url, headers=None, json=None):  # noqa: A002 - httpx kwarg name
            captured.update(json)
            return _Response()

        client = AsyncMock()
        client.__aenter__.return_value = Mock(post=_post)
        client.__aexit__.return_value = None
        with patch("market_digest_bot.ai_processor.httpx.AsyncClient", return_value=client):
            await ai_processor._openai_request(
                api_key="k", system_prompt="s", user_content="u json", label="t", **kwargs
            )
        return captured

    async def test_openai_request_omits_temperature_and_disables_reasoning(self) -> None:
        """GPT-5.x/6 reject a non-default temperature outright, so it must not be sent."""
        body = await self._capture_request(model=ai_processor.OPENAI_MODEL)

        self.assertNotIn("temperature", body)
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["max_completion_tokens"], 4096)
        self.assertEqual(body["response_format"], {"type": "json_object"})

    async def test_openai_request_raises_token_budget_when_reasoning(self) -> None:
        """Reasoning tokens count against max_completion_tokens.

        At the plain 4096 budget a high-effort call can spend everything
        thinking and return an empty body, which silently falls through to a
        weaker provider.
        """
        body = await self._capture_request(model=ai_processor.OPENAI_MODEL, reasoning_effort="high")

        self.assertNotIn("temperature", body)
        self.assertEqual(body["reasoning_effort"], "high")
        self.assertEqual(body["max_completion_tokens"], 25_000)

    async def test_economic_views_use_high_reasoning(self) -> None:
        """Digest curation thinks on the OpenAI fallback; translation does not."""
        ai_processor.configure(
            ollama_base_url=None,
            ollama_model=None,
            gemini_api_key=None,
            groq_api_key=None,
            openai_nano_api_key="nano",
        )
        request = AsyncMock(return_value="{}")
        with patch.object(ai_processor, "_openai_request", request):
            await ai_processor._generate_openai_nano_digest_response("p", {})
            await ai_processor._generate_openai_nano_translation_response("p", {})

        digest, translation = request.await_args_list
        self.assertEqual(digest.kwargs["reasoning_effort"], "high")
        self.assertNotIn("reasoning_effort", translation.kwargs)

    async def test_openai_request_keeps_temperature_for_openrouter(self) -> None:
        """The same helper serves Gemma, which is not a reasoning model and needs temperature."""
        body = await self._capture_request(
            model=ai_processor.OPENROUTER_GEMMA_MODEL,
            base_url=ai_processor.OPENROUTER_API_URL,
        )

        self.assertEqual(body["temperature"], 0)
        self.assertNotIn("reasoning_effort", body)

    async def test_openai_request_drops_json_mode_for_prose_callers(self) -> None:
        """OpenAI 400s on json_object mode unless 'json' appears in the messages."""
        body = await self._capture_request(model=ai_processor.OPENAI_MODEL, json_mode=False)

        self.assertNotIn("response_format", body)

    async def test_openai_request_uses_strict_schema_when_provided(self) -> None:
        """Loose json_object mode only guarantees valid JSON, not the right shape.

        The model was free to invent its own field names for array items
        (e.g. {"headline": ...} instead of {"index": N}), which validation then
        rejected, silently falling through to a weaker provider. A strict
        json_schema constrains the shape directly.
        """
        schema = {
            "type": "object",
            "properties": {"macro": {"type": "array", "items": {"type": "object"}}},
            "required": ["macro"],
            "additionalProperties": False,
        }
        body = await self._capture_request(model=ai_processor.OPENAI_MODEL, response_schema=schema)

        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertTrue(body["response_format"]["json_schema"]["strict"])
        self.assertEqual(body["response_format"]["json_schema"]["schema"], schema)
        self.assertEqual(body["response_format"]["json_schema"]["name"], "t")

    def test_build_prompt_restored_for_digest_bundle(self) -> None:
        prompt = ai_processor._build_prompt(_bundle(), language="en")

        self.assertIn("Macro candidates:", prompt)
        self.assertIn("Stock candidates:", prompt)
        self.assertIn("Crypto candidates:", prompt)
        self.assertIn("Oil jumps after OPEC meeting", prompt)

    def test_build_prompt_includes_time_context_when_target_date_is_provided(self) -> None:
        with patch(
            "market_digest_bot.ai_processor._build_time_context_lines",
            return_value=[
                "Digest target date: 2026-04-03.",
                "US market session context: premarket.",
            ],
        ):
            prompt = ai_processor._build_prompt(_bundle(), language="en", target_date=date(2026, 4, 3))

        self.assertIn("Digest target date: 2026-04-03.", prompt)
        self.assertIn("US market session context: premarket.", prompt)

    def test_describe_provider_chain_shows_derived_order(self) -> None:
        ai_processor.configure(
            ollama_base_url="http://localhost:11434",
            ollama_model="gemma4:26b",
            groq_api_key="groq-key",
        )

        with patch.object(ai_processor, "_gemini_client", object()):
            self.assertEqual(
                ai_processor.describe_provider_chain(),
                "Ollama (gemma4:26b) -> Gemini (gemini-2.5-flash) -> Groq (openai/gpt-oss-120b) -> local non-AI fallback",
            )

    def test_describe_provider_chain_puts_claude_first(self) -> None:
        ai_processor.configure(openai_nano_api_key="nano", anthropic_api_key="claude-key")

        chain = ai_processor.describe_provider_chain()

        self.assertTrue(chain.startswith("Claude (claude-opus-5-5, effort xhigh) -> OpenAI-Nano"), chain)
        self.assertNotIn("Mini", chain)

    async def test_process_bundle_uses_claude_first(self) -> None:
        ai_processor.configure(openai_nano_api_key="nano", anthropic_api_key="claude-key")
        claude = AsyncMock(return_value=VALID_DIGEST)
        openai = AsyncMock()

        with (
            patch.object(ai_processor, "_generate_claude_digest_response", claude),
            patch.object(ai_processor, "_generate_openai_nano_digest_response", openai),
        ):
            result = await ai_processor.process_bundle(_bundle(), language="en")

        assert result is not None
        self.assertEqual(result.overview, "Claude summary.")
        claude.assert_awaited_once()
        openai.assert_not_awaited()

    async def test_process_bundle_falls_back_to_openai_when_claude_fails(self) -> None:
        ai_processor.configure(openai_nano_api_key="nano", anthropic_api_key="claude-key")

        with (
            patch.object(
                ai_processor,
                "_generate_claude_digest_response",
                AsyncMock(side_effect=RuntimeError("overloaded")),
            ),
            patch.object(
                ai_processor,
                "_generate_openai_nano_digest_response",
                AsyncMock(return_value=VALID_DIGEST.replace("Claude", "OpenAI")),
            ),
        ):
            result = await ai_processor.process_bundle(_bundle(), language="en")

        assert result is not None
        self.assertEqual(result.overview, "OpenAI summary.")

    async def test_process_bundle_reuses_curation_within_the_hour(self) -> None:
        """Both guilds run the same slot; the second must not pay for a second xhigh call."""
        ai_processor.configure(anthropic_api_key="claude-key")
        claude = AsyncMock(return_value=VALID_DIGEST)

        with patch.object(ai_processor, "_generate_claude_digest_response", claude):
            first = await ai_processor.process_bundle(_bundle(), language="sk", target_date=date(2026, 10, 20))
            second = await ai_processor.process_bundle(_bundle(), language="sk", target_date=date(2026, 10, 20))
            other_language = await ai_processor.process_bundle(_bundle(), language="en", target_date=date(2026, 10, 20))

        assert first is not None and second is not None and other_language is not None
        self.assertEqual(claude.await_count, 2)
        self.assertEqual(second.overview, first.overview)
        self.assertIsNot(second.macro_news[0], first.macro_news[0])

    async def test_curation_cache_expires(self) -> None:
        ai_processor.configure(anthropic_api_key="claude-key")
        claude = AsyncMock(return_value=VALID_DIGEST)

        with (
            patch.object(ai_processor, "_generate_claude_digest_response", claude),
            patch.object(ai_processor._time, "monotonic", side_effect=[0.0, 0.0, 4000.0, 4000.0]),
        ):
            await ai_processor.process_bundle(_bundle(), language="sk")
            await ai_processor.process_bundle(_bundle(), language="sk")

        self.assertEqual(claude.await_count, 2)

    async def test_process_bundle_uses_ollama_first_and_strips_fences(self) -> None:
        ai_processor.configure(
            ollama_base_url="http://localhost:11434",
            ollama_model="gemma4:26b",
        )

        ollama_response = """```json
{"overview":"Local summary.","macro":[{"index":0}],"stock":[{"index":0}],"crypto":[]}
```"""

        with patch(
            "market_digest_bot.ai_processor._generate_ollama_digest_response",
            AsyncMock(return_value=ollama_response),
        ):
            result = await ai_processor.process_bundle(_bundle(), language="en")

        assert result is not None
        self.assertEqual(result.overview, "Local summary.")
        self.assertEqual(result.macro_news[0].title, "Oil jumps after OPEC meeting")
        self.assertEqual(result.stock_news[0].title, "Tesla misses delivery expectations")
        self.assertEqual(result.crypto_news, [])

    async def test_process_bundle_falls_back_to_gemini_after_ollama_failure(self) -> None:
        ai_processor.configure(
            ollama_base_url="http://localhost:11434",
            ollama_model="gemma4:26b",
        )

        with (
            patch.object(ai_processor, "_gemini_client", object()),
            patch(
                "market_digest_bot.ai_processor._generate_ollama_digest_response",
                AsyncMock(side_effect=RuntimeError("ollama offline")),
            ),
            patch(
                "market_digest_bot.ai_processor._generate_gemini_response",
                Mock(return_value='{"overview":"Gemini summary.","macro":[{"index":0}],"stock":[],"crypto":[]}'),
            ),
        ):
            result = await ai_processor.process_bundle(_bundle(), language="en")

        assert result is not None
        self.assertEqual(result.overview, "Gemini summary.")
        self.assertEqual(result.macro_news[0].title, "Oil jumps after OPEC meeting")
        self.assertEqual(result.stock_news, [])

    async def test_process_bundle_falls_back_to_groq_after_ollama_failure(self) -> None:
        ai_processor.configure(
            ollama_base_url="http://localhost:11434",
            ollama_model="gemma4:26b",
            groq_api_key="groq-key",
        )

        with (
            patch(
                "market_digest_bot.ai_processor._generate_ollama_digest_response",
                AsyncMock(side_effect=RuntimeError("ollama offline")),
            ),
            patch(
                "market_digest_bot.ai_processor._generate_groq_response",
                AsyncMock(return_value='{"overview":"Groq summary.","macro":[],"stock":[{"index":0}],"crypto":[]}'),
            ),
        ):
            result = await ai_processor.process_bundle(_bundle(), language="en")

        assert result is not None
        self.assertEqual(result.overview, "Groq summary.")
        self.assertEqual(result.stock_news[0].title, "Tesla misses delivery expectations")
        self.assertEqual(result.macro_news, [])

    async def test_translate_headlines_uses_ollama(self) -> None:
        ai_processor.configure(
            ollama_base_url="http://localhost:11434",
            ollama_model="gemma4:26b",
        )

        with patch(
            "market_digest_bot.ai_processor._generate_ollama_translation_response",
            AsyncMock(
                return_value='{"translations":[{"index":0,"title_translated":"Ropa rastie po stretnuti OPEC."}]}'
            ),
        ):
            translated = await ai_processor.translate_headlines([_news("Oil jumps after OPEC meeting")], language="sk")

        self.assertEqual(translated[0].title, "Ropa rastie po stretnuti OPEC.")

    async def test_process_bundle_in_slovak_still_returns_original_titles(self) -> None:
        ai_processor.configure(
            ollama_base_url="http://localhost:11434",
            ollama_model="gemma4:26b",
        )

        with patch(
            "market_digest_bot.ai_processor._generate_ollama_digest_response",
            AsyncMock(return_value='{"overview":"Slovensky prehlad.","macro":[{"index":0}],"stock":[],"crypto":[]}'),
        ):
            result = await ai_processor.process_bundle(_bundle(), language="sk")

        assert result is not None
        self.assertEqual(result.overview, "Slovensky prehlad.")
        self.assertEqual(result.macro_news[0].title, "Oil jumps after OPEC meeting")


def _assert_openai_strict_compatible(schema, *, path="root") -> None:
    """Recursively assert a schema satisfies OpenAI's strict json_schema rules.

    Every object needs additionalProperties: false with every property listed
    in required. This was already true for every schema below (they were built
    for Gemini's native structured output), which is what makes reusing them
    for OpenAI/Groq strict mode a plumbing fix rather than a schema rewrite —
    but a future edit could break that silently, so pin it here.
    """
    if not isinstance(schema, dict):
        return
    if schema.get("type") == "object" and "properties" in schema:
        assert schema.get("additionalProperties") is False, f"{path}: missing additionalProperties: False"
        required = set(schema.get("required", []))
        properties = set(schema["properties"])
        assert properties <= required, f"{path}: properties not all required: {properties - required}"
        for key, sub in schema["properties"].items():
            _assert_openai_strict_compatible(sub, path=f"{path}.{key}")
    if schema.get("type") == "array" and "items" in schema:
        _assert_openai_strict_compatible(schema["items"], path=f"{path}[]")


class SchemaStrictModeCompatibilityTests(unittest.TestCase):
    """Guards the fix in ai_processor._openai_request / _groq_request.

    Digest curation used to fail validation on OpenAI (and Groq) because the
    model was never told the required {"index": N} shape and invented its own,
    which silently pushed every digest onto a weaker fallback provider.
    """

    def test_digest_schema_is_strict_compatible(self) -> None:
        schema = ai_processor._build_response_schema(_bundle())
        _assert_openai_strict_compatible(schema)

    def test_translation_schema_is_strict_compatible(self) -> None:
        schema = ai_processor._build_translation_response_schema(candidate_count=3)
        _assert_openai_strict_compatible(schema)

    def test_portfolio_review_schema_is_strict_compatible(self) -> None:
        schema = portfolio.build_review_schema()
        _assert_openai_strict_compatible(schema)


if __name__ == "__main__":
    unittest.main()
