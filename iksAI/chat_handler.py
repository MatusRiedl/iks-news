"""
IksNews AI Chat Handler
-----------------------
Handles @mention messages in Discord and responds using DEFAULT_OPENAI_MODEL via the
OpenAI Responses API. Injects today's news digest as context so the AI can
reference current headlines, and exposes the `web_search` tool so it can verify
claims it would otherwise have to guess at.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from openai import AsyncOpenAI

from market_digest_bot.config import DEFAULT_OPENAI_MODEL, FIXED_NEWS_TIMEZONE, model_env

LOGGER = logging.getLogger("market_digest_bot.chat")

# Model constants resolve at import, which happens before AppConfig loads dotenv,
# so a .env override would otherwise be ignored on local runs.
load_dotenv()

# chat_persona.md is the shipped sample; a local chat_persona.local.md (not in git) wins.
_LOCAL_PERSONA_PATH = Path(__file__).parent / "chat_persona.local.md"
PERSONA_PATH = _LOCAL_PERSONA_PATH if _LOCAL_PERSONA_PATH.exists() else Path(__file__).parent / "chat_persona.md"
OPENAI_MODEL = model_env("OPENAI_MODEL", DEFAULT_OPENAI_MODEL)
DISCORD_MAX_LENGTH = 1900  # leave headroom under 2000 char Discord limit

REASONING_EFFORTS = ("high", "medium", "low")
OUTPUT_VERBOSITY = "medium"

# Groq speaks the OpenAI chat-completions dialect, so it can serve the same
# system prompt when OpenAI is unreachable. It has no `web_search` tool and no
# reasoning ladder, so a fallback reply is deliberately more conservative than
# a primary one — see _FALLBACK_GUARDRAIL.
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = os.getenv("GROQ_MODEL", "").strip() or "openai/gpt-oss-120b"
_FALLBACK_GUARDRAIL = (
    "\n\nDOLEZITE: nemas teraz pristup k web_search. "
    "Odpovedaj vylucne z toho, co je v tomto systemovom prompte, teda z digestu, "
    "kontextu kanala a konverzacie. Ziadne konkretne cisla, ceny, percenta ani "
    "datumy, ktore tu nie su uvedene. Ak na odpoved potrebujes udaje, ktore tu "
    "nemas, povedz to priamo alebo odpovedz SKIP."
)

_openai_clients: dict[str, AsyncOpenAI] = {}
_groq_api_key: str | None = None


def configure_fallback(*, groq_api_key: str | None = None) -> None:
    """Register the secondary provider used when OpenAI is unavailable.

    Chat and proactive posting ran on a single provider with no fallback, so a
    lapsed OpenAI balance took both features down silently for months. This is
    the safety net for that failure mode.
    """
    global _groq_api_key
    _groq_api_key = (groq_api_key or "").strip() or None


def _get_openai_client(api_key: str) -> AsyncOpenAI:
    if api_key not in _openai_clients:
        # High-effort reasoning plus web_search can run for minutes; the SDK
        # default (10 min) would let one stuck reply block the chat handler.
        _openai_clients[api_key] = AsyncOpenAI(api_key=api_key, timeout=180.0)
    return _openai_clients[api_key]

# Loaded once at startup. Keeps the system prompt identical across requests so
# OpenAI's automatic prompt caching kicks in (cached rate ~10x cheaper).
_PERSONA = PERSONA_PATH.read_text(encoding="utf-8")


_BOT_TIMEZONE = ZoneInfo(FIXED_NEWS_TIMEZONE)


def _current_time_line() -> str:
    """Return a current-time string for injection into the system prompt."""
    now = datetime.now(_BOT_TIMEZONE)
    return f"Current time: {now.strftime('%H:%M')} ({now.strftime('%Y-%m-%d')}, {FIXED_NEWS_TIMEZONE})"


def _build_news_context(digest_text: str | None) -> str:
    """Wrap today's digest in a clear context block for the system prompt."""
    if not digest_text:
        return "No digest is available for today yet."
    return f"--- TODAY'S NEWS DIGEST ---\n{digest_text}\n--- END OF DIGEST ---"



def strip_mention(content: str, bot_id: int) -> str:
    """Remove the @mention from the start of the message."""
    return re.sub(rf"<@!?{bot_id}>", "", content).strip()


def _build_mention_context(mentioned_users: list[dict[str, str]] | None) -> str:
    """Describe the exact Discord users the current reply may need to tag."""
    if not mentioned_users:
        return "No specific Discord users were tagged in the current message."

    lines = ["--- CURRENT MENTION TARGETS ---"]
    for user in mentioned_users:
        display_name = user.get("display_name") or user.get("username") or "unknown"
        user_id = user.get("id")
        if user_id:
            lines.append(f"- {display_name} (<@{user_id}>)")
        else:
            lines.append(f"- {display_name}")
    lines.append("--- END OF CURRENT MENTION TARGETS ---")
    lines.append(
        "If you refer to one of these users, use the exact `<@ID>` mention only. "
        "Do not invent a new @handle or tag a different person."
    )
    return "\n".join(lines)


def _build_my_statements_block(messages: list[dict[str, str]] | None, *, allow_skip: bool = False) -> str:
    """Build a salient block listing what the bot has already said, to prevent repetition."""
    if not messages:
        return ""
    own = [
        (f"[{m['timestamp']}] " if m.get("timestamp") else "") + f"\"{m['content']}\""
        for m in messages
        if m.get("role") == "assistant" and m.get("content")
    ]
    if not own:
        return ""
    lines = "\n".join(own)
    suffix = (
        "Neopakuj žiadny z týchto bodov ani ich nepreformulovávaj. "
        "Ak nemáš čo nové dodať k aktuálnej téme, odpovedz SKIP."
        if allow_skip
        else "Neopakuj žiadny z týchto bodov ani ich nepreformulovávaj."
    )
    return f"\n\n<my_recent_statements>\n{lines}\n</my_recent_statements>\n{suffix}"


def _build_prior_statements_block(statements: list[str] | None) -> str:
    """Inject persistent proactive history so the bot does not re-tread old ground.

    This used to ban revisiting any prior *topic* outright. Paired with a short
    firing interval, that left the model no way to comply except to invent a
    fresh angle on every pass. The ban is now on repeating a *point*, with an
    explicit escape hatch when new data actually changes the picture.
    """
    if not statements:
        return ""
    lines = "\n".join(f'- "{s}"' for s in statements)
    return (
        f"\n\n<prior_proactive_statements>\n{lines}\n</prior_proactive_statements>\n"
        "You have already made the points above in previous proactive messages. "
        "Do not repeat or rephrase any of them. You may return to a topic only when "
        "new information in the market data or digest above genuinely changes the "
        "picture, and if so, say what changed. "
        "Having nothing new to add is a normal and expected outcome: if the current "
        "conversation only revisits ground you have covered, reply SKIP. Do not "
        "reach for a novel angle just to have something to say."
    )


async def _create_reasoning_response(
    client: AsyncOpenAI,
    *,
    model: str,
    messages: list[dict[str, str]],
    max_output_tokens: int,
) -> tuple[object, str]:
    """
    Call the OpenAI Responses API with reasoning enabled, trying effort levels
    high → medium → low and falling back when the model rejects a level.
    """
    last_effort_error: Exception | None = None

    for effort in REASONING_EFFORTS:
        try:
            response = await client.responses.create(
                model=model,
                input=messages,
                reasoning={"effort": effort, "summary": "auto"},
                text={"verbosity": OUTPUT_VERBOSITY},
                tools=[{"type": "web_search"}],
                max_output_tokens=max_output_tokens,
            )

            status = getattr(response, "status", None)
            if not (getattr(response, "output_text", "") or "").strip():
                # Usually reasoning used the whole output budget; a lower
                # effort leaves room for the answer.
                LOGGER.warning(
                    "OpenAI returned no text model=%s effort=%s status=%s details=%r",
                    model,
                    effort,
                    status,
                    getattr(response, "incomplete_details", None),
                )
                last_effort_error = RuntimeError(f"OpenAI returned no text at effort {effort}")
                continue
            if status == "incomplete":
                LOGGER.warning(
                    "OpenAI response incomplete model=%s effort=%s details=%r",
                    model,
                    effort,
                    getattr(response, "incomplete_details", None),
                )

            LOGGER.info("OpenAI reasoning effort accepted: %s", effort)
            return response, effort

        except Exception as exc:
            msg = str(exc).lower()
            # Auth and billing failures are not effort problems. Matching a bare
            # "invalid" caught `invalid_api_key` too, so a dead key burned three
            # round-trips before surfacing. Check those first and fail fast.
            if any(
                token in msg
                for token in (
                    "invalid_api_key",
                    "insufficient_quota",
                    "credit_balance",
                    "rate_limit",
                    "authentication",
                )
            ):
                raise

            effort_related = any(
                token in msg
                for token in ("reasoning", "effort", "unsupported", "invalid")
            )
            if effort_related:
                LOGGER.warning(
                    "Reasoning effort %s rejected for model=%s: %s",
                    effort,
                    model,
                    exc,
                )
                last_effort_error = exc
                continue
            raise

    if last_effort_error:
        raise last_effort_error
    raise RuntimeError("No supported reasoning effort found.")


async def _groq_fallback_response(
    *, system_prompt: str, messages: list[dict[str, str]], max_output_tokens: int
) -> str:
    """Answer via Groq when OpenAI fails, under a stricter no-invented-data rule."""
    if not _groq_api_key:
        raise RuntimeError("No fallback provider configured.")

    payload = {
        "model": GROQ_MODEL,
        "max_completion_tokens": max_output_tokens,
        "reasoning_effort": "low",
        "messages": [
            {"role": "system", "content": system_prompt + _FALLBACK_GUARDRAIL},
            *messages[1:],
        ],
    }
    async with httpx.AsyncClient(timeout=60.0) as client:
        response = await client.post(
            GROQ_API_URL,
            headers={
                "Authorization": f"Bearer {_groq_api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        response.raise_for_status()

    data = response.json()
    return (data["choices"][0]["message"].get("content") or "").strip()


async def _respond(
    *,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    max_output_tokens: int,
) -> str:
    """Primary OpenAI call, falling back to Groq rather than failing the whole reply."""
    client = _get_openai_client(api_key)
    try:
        response, effort_used = await _create_reasoning_response(
            client, model=model, messages=messages, max_output_tokens=max_output_tokens
        )
        LOGGER.debug("Reasoning effort used: %s", effort_used)
        return response.output_text or ""
    except Exception:
        if not _groq_api_key:
            raise
        LOGGER.exception("OpenAI chat request failed, falling back to Groq (%s)", GROQ_MODEL)

    text = await _groq_fallback_response(
        system_prompt=messages[0]["content"],
        messages=messages,
        max_output_tokens=max_output_tokens,
    )
    LOGGER.warning("Chat reply served by the Groq fallback, not %s", model)
    return text


def _resolve_mentions(text: str, mentioned_users: list[dict[str, str]] | None) -> str:
    """Replace plain @names with real Discord mentions when we know the target."""
    if not mentioned_users:
        return text

    resolved = text
    for user in sorted(
        mentioned_users,
        key=lambda item: len(item.get("display_name") or item.get("username") or ""),
        reverse=True,
    ):
        user_id = user.get("id")
        if not user_id:
            continue

        candidates = {
            user.get("display_name"),
            user.get("username"),
            user.get("nickname"),
        }
        for candidate in filter(None, candidates):
            resolved = re.sub(
                rf"(?<!\w)@{re.escape(candidate)}(?!\w)",
                f"<@{user_id}>",
                resolved,
                flags=re.IGNORECASE,
            )
    return resolved


def _sanitize_reply(text: str) -> str:
    """Keep replies concise and remove punctuation that makes the bot sound too formal.

    The persona bans ending on a question. This used to be enforced by deleting
    every `?` in the reply, which also flattened mid-sentence hedging into flat
    assertions — the opposite of what the accuracy rules now ask for. Only the
    trailing question mark is rewritten.
    """
    text = re.sub(r"[—–]", ",", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    text = re.sub(r"[?？]+(?=\s*$)", ".", text)
    return text


_AGREEMENT_REACTION_RULES: list[tuple[str, tuple[str, ...]]] = [
    (
        "shiner",
        (
            r"\bconcur\b",
            r"\bfully agree\b",
            r"\bon point\b",
            r"\bnailed it\b",
            r"\bfakt\b.*\bgood\b",
            r"\bskvel\b",
            r"\bsuper\b",
        ),
    ),
    (
        "👌",
        (
            r"\bpresne\b",
            r"\bexactly\b",
            r"\bspot on\b",
            r"\bsuhlasim\b",
            r"\bsúhlasím\b",
            r"\bjasne\b",
            r"\bjasné\b",
            r"\b100\s?%",
        ),
    ),
    (
        "👍",
        (
            r"\bagree\b",
            r"\btrue\b",
            r"\bright\b",
            r"\bgood point\b",
            r"\bmakes sense\b",
            r"\bfair\b",
            r"\bvalid\b",
            r"\btotally\b",
            r"\byes\b",
            r"\byeah\b",
            r"\bhej\b",
        ),
    ),
]


def classify_agreement_reaction(text: str) -> str | None:
    """Return a light-weight reaction emoji when a reply is clearly affirmative."""
    normalized = _normalize_reply_for_comparison(text)
    if not normalized:
        return None

    original = text.lower()
    for emoji, patterns in _AGREEMENT_REACTION_RULES:
        if any(re.search(pattern, original, flags=re.IGNORECASE) for pattern in patterns):
            return emoji
    return None


def _normalize_reply_for_comparison(text: str) -> str:
    """Normalize text so tiny formatting changes do not bypass repetition checks."""
    normalized = text.lower()
    normalized = re.sub(r"<@\d+>", "@user", normalized)
    normalized = re.sub(r"https?://\S+", "link", normalized)
    normalized = re.sub(r"[\W_]+", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def _is_effectively_same_message(candidate: str, previous: str) -> bool:
    """Return True when two normalized messages are effectively the same reply."""
    if not candidate or not previous:
        return False
    if candidate == previous:
        return True

    min_len = min(len(candidate), len(previous))
    if min_len >= 24 and (candidate in previous or previous in candidate):
        return True

    if min_len >= 18 and SequenceMatcher(None, candidate, previous).ratio() >= 0.92:
        return True

    return False


def _is_repetitive_reply(text: str, recent_messages: list[dict[str, str]] | None) -> bool:
    """Suppress replies that would repeat one of the bot's own recent messages."""
    if not recent_messages:
        return False

    candidate = _normalize_reply_for_comparison(text)
    if not candidate:
        return False

    assistant_messages = [
        item.get("content", "")
        for item in recent_messages
        if item.get("role") == "assistant" and item.get("content")
    ]
    return any(
        _is_effectively_same_message(candidate, _normalize_reply_for_comparison(previous))
        for previous in assistant_messages
    )


def _finalize_reply(
    raw_text: str,
    *,
    mentioned_users: list[dict[str, str]] | None = None,
    recent_messages: list[dict[str, str]] | None = None,
) -> str | None:
    """Apply mention resolution, sanitization, skip handling, and length limits."""
    text = _sanitize_reply(_resolve_mentions(raw_text.strip(), mentioned_users))
    if not text or text.upper() == "SKIP":
        return None
    if _is_repetitive_reply(text, recent_messages):
        return None

    if len(text) > DISCORD_MAX_LENGTH:
        text = text[:DISCORD_MAX_LENGTH] + "\n*(skratene)*"

    return text


async def get_ai_response(
    user_message: str,
    channel_history: list[dict[str, str]] | None = None,
    digest_text: str | None = None,
    mentioned_users: list[dict[str, str]] | None = None,
    channel_context: str | None = None,
    *,
    api_key: str,
    model: str = OPENAI_MODEL,
) -> str | None:
    """
    Send a user message to OpenAI and return the response text.

    The model answers from the provided persona, member profiles, conversation
    history and digest context, and may call the `web_search` tool to verify or
    look up anything those do not cover.

    Args:
        user_message: The cleaned user message (mention already stripped).
        channel_history: Recent channel messages as role/content dicts for context.
        digest_text: Today's news digest as plain text, injected as context.
        mentioned_users: Discord users explicitly mentioned in the triggering message.
        api_key: OpenAI API key.
        model: OpenAI model name.

    Returns:
        AI response string, or None if the AI decided nothing is worth saying.
    """
    news_context = _build_news_context(digest_text)
    mention_context = _build_mention_context(mentioned_users)
    my_statements_block = _build_my_statements_block(channel_history)
    context_block = f"\n\n{channel_context}" if channel_context else ""
    system_prompt = (
        f"{_PERSONA}\n\n"
        f"{_current_time_line()}\n\n"
        f"{mention_context}\n\n{news_context}"
        f"{context_block}"
        f"{my_statements_block}"
    )

    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]

    if channel_history:
        for item in channel_history:
            author = item.get("author")
            author_id = item.get("author_id")
            timestamp = item.get("timestamp", "")
            content = item.get("content", "")
            prefix = f"[{timestamp}] " if timestamp else ""
            if author and author_id:
                rendered_content = f"{prefix}{author} (<@{author_id}>): {content}"
            elif author:
                rendered_content = f"{prefix}{author}: {content}"
            else:
                rendered_content = f"{prefix}{content}"
            messages.append({"role": item["role"], "content": rendered_content})

    messages.append({"role": "user", "content": f"<current_user_message>\n{user_message}\n</current_user_message>"})

    answer = (
        await _respond(api_key=api_key, model=model, messages=messages, max_output_tokens=6000)
    ).strip()

    LOGGER.debug("Raw AI response: %r", answer)

    return _finalize_reply(
        answer,
        mentioned_users=mentioned_users,
        recent_messages=channel_history,
    )


async def get_proactive_response(
    recent_messages: list[dict[str, str]],
    digest_text: str | None = None,
    prior_bot_statements: list[str] | None = None,
    channel_context: str | None = None,
    *,
    api_key: str,
    model: str = OPENAI_MODEL,
) -> str | None:
    """
    Generate an unprompted opinion on the current channel conversation.

    Args:
        recent_messages: Recent channel messages as [{"author": str, "content": str}, ...].
        digest_text: Today's news digest as plain text, injected as context.
        prior_bot_statements: Persistent log of what the bot has said in previous proactive
            messages (across sessions), used to prevent topic repetition.
        channel_context: Pre-rendered multi-granularity channel history block, or None.
        api_key: OpenAI API key.
        model: OpenAI model name.

    Returns:
        AI response string, or None if the AI decided nothing is worth saying.
    """
    news_context = _build_news_context(digest_text)
    my_statements_block = _build_my_statements_block(recent_messages, allow_skip=True)
    prior_block = _build_prior_statements_block(prior_bot_statements)
    context_block = f"\n\n{channel_context}" if channel_context else ""
    system_prompt = (
        f"{_PERSONA}\n\n"
        f"{_current_time_line()}\n\n"
        f"{news_context}"
        f"{context_block}"
        f"{my_statements_block}"
        f"{prior_block}"
    )

    transcript = "\n".join(
        (f"[{m['timestamp']}] " if m.get("timestamp") else "") +
        (f"{m['author']} (<@{m['author_id']}>): {m['content']}" if m.get("author_id") else f"{m['author']}: {m['content']}")
        for m in recent_messages
    )
    user_message = f"<recent_channel_messages>\n{transcript}\n</recent_channel_messages>"

    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]

    answer = await _respond(
        api_key=api_key, model=model, messages=messages, max_output_tokens=3000
    )

    return _finalize_reply(answer, recent_messages=recent_messages)
