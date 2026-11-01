# AI providers

Iks News does not depend on one AI provider. Every AI task has a chain of providers. Each provider is tried in order, and the first valid answer wins. This guide explains how the chain is built, what we learned about the Claude and OpenAI APIs while building it, and how to keep costs and model changes under control.

Prices and limits here are as of 2026-10-20, from the provider pages listed at the end. Check them again before you rely on them.

## The chain

| Task | Order |
|---|---|
| Digest curation | Claude → OpenAI (nano key) → OpenRouter → Ollama → Gemini → Groq → local non-AI fallback |
| Headline translation | OpenAI (nano key) → OpenRouter → Ollama → Gemini → Groq → original headlines |
| Standing portfolio | Claude only |
| @mention chat | OpenAI (mini key) → Groq |
| Proactive chat | OpenAI (mini key) → Groq |
| Channel summaries | OpenAI (nano key) |
| Meme check and caption | OpenAI (nano key) → OpenRouter |

Rules that make the chain work:

- **A provider is skipped when its key or URL is blank.** You can run with one key, or with none at all. The code builds the list from what is configured. `describe_provider_chain()` in `ai_processor.py` prints the chain the bot will use.
- **A provider counts as failed when it raises, times out, or returns something that does not validate.** A reply that is valid JSON but has the wrong shape is a failure too. This is why the digest uses strict schemas.
- **The last step is always local.** A digest with no AI still gets posted, from the feed data alone.
- **Each step logs which provider answered.** Look for `Digest curation used ...` in the log to see the real chain in use.
- **Results are cached.** A digest curation result is reused for an hour, so a second server posting at the same time does not pay twice.

### Why the chat chain is shorter

Chat and proactive posts use OpenAI and Groq only. Chat needs web search, which the Responses API provides, and Groq has no web search. A Groq reply therefore runs under a stricter prompt that forbids figures not present in its context. Chat also needs `OPENAI_MINI_API_KEY`: without it the bot replies that chat is not configured, even if a Groq key is set.

The Groq fallback exists because chat once ran on OpenAI alone. When the account balance ran out, @mention chat returned errors, and proactive posting failed quietly into the log for a long time. A second provider keeps a single outage from silencing both features.

## Strict schemas for digest output

Digest curation and translation ask OpenAI and Groq for a strict `json_schema` response, not loose JSON mode. Loose JSON mode only promises valid JSON. The model was free to invent its own field names, such as `{"headline": ..., "source": ...}` where the code needed `{"index": N}`. Validation then failed, and the digest fell through to a weaker provider without anyone noticing.

Strict mode constrains the shape, so the primary model's answer is the one that gets used. Keep the validators too: a schema cannot check every rule, for example that an index is in range.

Claude's structured output rejects some JSON Schema keywords, such as `minItems`, `maxItems`, `minimum` and `maximum`. `claude_client.py` strips them before sending, and the code checks those counts itself after the answer comes back.

## Claude API lessons

These notes come from the Claude API as checked on 2026-10-20 with `anthropic` 1.15.0. The code is in `claude_client.py` (digest and portfolio) and `helper/answer.py` (helper bot).

**Thinking.** On `claude-opus-5-5`, thinking is always on. Omit the `thinking` field, or send `{"type": "adaptive"}`. Sending `disabled` or a `budget_tokens` value returns 400.

**Effort.** Set `output_config.effort` on every call. The default is `medium`, so an unset value silently gives a weaker answer. Valid values are `low`, `medium`, `high`, `xhigh` and `max`. The news bot uses `xhigh` by default. The helper uses `high`.

**Sampling.** `temperature` and `top_p` return 400. Do not send them.

**Prefill.** Assistant prefill returns 400.

**Forced tools.** A forced `tool_choice` of `any` or `tool` returns 400. Use `auto`, and set `strict: true` on the tool definition if the arguments must match the schema.

**Structured output.** `output_config: {"format": {"type": "json_schema", "schema": {...}}}`, or the SDK's parse helper. Structured output does not combine with citations.

**Stop reasons.** Check `stop_reason` before you read the content. `refusal` means the model declined. `max_tokens` means the answer was cut off, and any JSON in it is broken. `claude_client.py` raises a `ClaudeResponseError` for both, so the chain moves on.

**Streaming.** With a large `max_tokens`, the SDK insists on streaming, because a request could run past its timeout. The news bot streams and calls `get_final_message()`. The SDK's default timeout is 10 minutes, and the client sets `max_retries=2`. A high-effort call on a long prompt can take several minutes, so do not lower the timeout.

**Server-side fallback.** The `fallbacks: "default"` option, with the beta header `server-side-fallback-2026-07-01`, lets the API retry a declined request on Anthropic's recommended fallback model inside the same call. The news bot uses it. Check your beta header against the current docs before you rely on it.

**Tool loop.** While `stop_reason` is `tool_use`, append the full `response.content` to the conversation, thinking blocks included. Return every `tool_result` in one user message. Report a failed tool with `is_error: true`, so the model can recover. The helper bot caps the loop at 8 rounds, then sends one final request with a note that the budget is used up, so the model can still answer.

**Cost.** List prices (as of 2026-10-20): `claude-opus-5-5` at $4 per million input tokens and $20 per million output tokens, cache reads at $0.20 per million. `claude-sonnet-5-5` is cheaper at $2 and $10. `claude_client.py` holds these numbers for its logged estimates. Update them when the price list changes.

**Keys.** Keys can be workspace-scoped and can carry an expiry date. Check the expiry in the Console, and rotate the key before it lapses.

Source pages: [models overview](https://platform.claude.com/docs/en/about-claude/models/overview.md), [pricing](https://platform.claude.com/docs/en/about-claude/pricing.md), [effort](https://platform.claude.com/docs/en/build-with-claude/effort.md), [adaptive thinking](https://platform.claude.com/docs/en/build-with-claude/adaptive-thinking.md), [structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs.md), [prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching.md).

## OpenAI SDK lessons

These notes come from the `openai` upgrade from 1.x to 3.x, checked on 2026-10-18 and 2026-10-20 with `openai` 3.35.1.

- **HTTP client.** From 3.0.0, the SDK's default HTTP client is `httpx2`, and `httpx` is no longer installed with it. Code that uses `httpx` directly must pin it. This project pins `httpx>=0.28,<0.29` for its own fetchers. The OpenAI SDK's `http_client=` argument takes `DefaultAsyncHttpx2Client`, and an `httpx.Timeout` becomes `httpx2.Timeout`. A plain numeric `timeout=` works unchanged.
- **Digest calls use raw httpx.** `ai_processor.py` calls OpenAI over raw `httpx`, not through the SDK, so the upgrade did not change those calls. Chat uses the SDK.
- **Null content.** `choices[0].message.content` can be `None`. Guard it before you use it.
- **Error codes.** From 3.14.0, the API error `.code` is a string. Any comparison against an integer code must change.
- **Function calling.** For gpt-6-luna, Chat Completions allows function calling only with `reasoning_effort="none"`. A tool loop with reasoning therefore goes through the Responses API. Tool definitions take `{"type": "function", "name", "description", "parameters", "strict"}`. A call comes back as an output item with `type == "function_call"`, carrying `call_id`, `name` and `arguments` (a JSON string). Reply with `{"type": "function_call_output", "call_id", "output"}`. Pass reasoning items back alongside the tool outputs.
- **Retries.** From 3.19.0, only replayable request content is retried. `Retry-After` is honoured up to 2 minutes (from 2.52.0).
- **Model.** `gpt-6-luna` (as of 2026-10-18): a 1.05 million token context, up to 128k output tokens, and effort values `none`, `low`, `medium` (the default), `high`, `xhigh` and `max`. List price: $0.10 per million input tokens and $0.50 per million output tokens.

Not confirmed: whether `text.verbosity`, `response.status` and `response.incomplete_details` changed in 3.x. The project's tests and smoke tests cover them, but this guide does not claim it checked them against the source.

Source: [openai-python](https://github.com/openai/openai-python), [function calling guide](https://developers.openai.com/api/docs/guides/function-calling), [gpt-6-luna model page](https://developers.openai.com/api/docs/models/gpt-6-luna).

## Reasoning effort per task

- Digest curation on OpenAI: `high`, with a 25,000-token completion budget and a 180 s timeout. Reasoning tokens count against the completion budget, so a small budget can leave no room for the JSON answer.
- Chat: `high`, falling back to `medium` and then `low` if a level is rejected. Effort errors are matched by their message, and auth or billing errors are not retried at a lower effort.
- Translation, meme checks, F1 filtering and channel summaries: no reasoning. These are extraction or short rewrites, and reasoning would be paid for as output.

## Cost control

- **Pick the cheapest model for each task.** Extraction and rewriting need no reasoning. The portfolio and digest use the strongest model, once a day.
- **Cache what does not change.** The persona is loaded once, so the system prompt is byte-identical from request to request, which lets the provider's prompt cache work. The helper marks its system prompt with `cache_control`.
- **Cap the spend.** The helper bot adds each round's estimated cost to a per-day file and stops serving everyone but the owner once the day's budget is spent (`HELPER_DAILY_BUDGET_USD`). A failed answer still counts, because the call was paid for. The news bot caps proactive posts per channel per day (`PROACTIVE_MAX_POSTS_PER_DAY`).
- **Estimate, then check.** The logged dollar figures are estimates from token counts and the list prices in the code. Compare them with the provider's usage page before you set a budget.

## Pinning models

- Put model IDs in environment variables (`CLAUDE_MODEL`, `OPENAI_MODEL`, `GEMINI_MODEL`, `GROQ_MODEL`, `HELPER_CLAUDE_MODEL`). Changing a model then needs no code change, and rolling back is one line in `.env`.
- Pin exact model IDs, never an alias that can move under you. A model change can alter the answers, the cost and the schema behaviour.
- Test a new model on a copy of the bot before you point the live bot at it. The helper moved from Sonnet to Opus at one point, and its daily budget default was raised to cover the higher cost.
- Keep the price table in `claude_client.py` in step with the model you run. An unknown model is priced as Opus, so an estimate never runs low.
