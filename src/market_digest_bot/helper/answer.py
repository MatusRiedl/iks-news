"""Claude tool loop that answers one question from the repos and the owner's memory.

The system prompt (persona plus repo catalog) only changes when a repo syncs, so
it carries a cache marker; top-level automatic caching covers the growing tool
transcript, so each round re-reads earlier rounds at the cache price.
"""
from __future__ import annotations

import dataclasses
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anthropic

from .. import claude_client
from .attachments import AttachmentPart, without_images
from .knowledge import KnowledgeBase, local_or_default
from .memory import MemoryEntry, MemoryStore, format_entries

LOGGER = logging.getLogger("market_digest_bot.helper")

PERSONA_FILE = local_or_default(Path(__file__).with_name("persona.md"))
ESCALATE_TOKEN = "[[ESCALATE]]"
MAX_TOOL_ROUNDS = 8
# Non-streaming is fine at this size: the SDK only insists on streaming when
# max_tokens implies a request could run past its 10-minute timeout.
MAX_TOKENS = 16_000
_BUDGET_NOTE = "Tool budget used up. Answer now from what you have, without calling more tools."
# Question text for messages with no text of their own. Kept out of the memory search,
# where words like "files" or "message" would only match unrelated answers.
EMPTY_QUESTION = "(No text. Answer the message this one replies to.)"
ATTACHMENT_QUESTION = "(No text. Help with what the attached files show.)"
_PLACEHOLDER_QUESTIONS = frozenset({EMPTY_QUESTION, ATTACHMENT_QUESTION})


def _tool(name: str, description: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }


_REPO = {"type": "string", "description": "Repo name from the catalog."}
TOOLS = [
    _tool(
        "search_repos",
        "Keyword search over the synced repo files. Returns path:line snippets.",
        {
            "query": {"type": "string", "description": "Keywords, e.g. 'install windows defender'."},
            "repo": {"type": "string", "description": "Repo name to search, or an empty string for all repos."},
        },
    ),
    _tool(
        "read_file",
        "Read lines of one repo file (at most 400 lines per call).",
        {
            "repo": _REPO,
            "path": {"type": "string", "description": "File path inside the repo, as shown by search or list_files."},
            "start_line": {"type": "integer", "description": "First line, 1-based."},
            "end_line": {"type": "integer", "description": "Last line, or 0 for up to 400 lines."},
        },
    ),
    _tool(
        "list_files",
        "List repo files under a path prefix, with sizes.",
        {"repo": _REPO, "prefix": {"type": "string", "description": "Path prefix, or an empty string for all files."}},
    ),
    _tool("recent_changes", "The last 20 commits of a repo: date, sha and message.", {"repo": _REPO}),
    _tool(
        "search_memory",
        "Search the owner's earlier answers and corrections.",
        {"query": {"type": "string", "description": "Keywords."}},
    ),
]

PosterFn = Callable[[str, str, str], Awaitable[str]]
ReaderFn = Callable[[str], Awaitable[str]]

READ_CHANNEL_TOOL = _tool(
    "read_channel_messages",
    "Read a channel's most recent messages, live from Discord. <server_history> only covers up to "
    "yesterday, so use this for today's or very recent activity it wouldn't have yet.",
    {"channel": {"type": "string", "description": "Channel name, without '#', e.g. 'nhl-legacy'."}},
)

POST_TOOL = _tool(
    "post_feature_request",
    "Post a message to a thread on another channel: finds a thread matching thread_title there, "
    "or creates it if none matches, then posts text as a new message in it. "
    "Only call this when the owner explicitly asks you to forward or post something to another channel.",
    {
        "channel": {
            "type": "string",
            "description": "Target text channel name, without '#'. For 'here'/'this channel', use the exact "
            "name from <current_channel>, not a guess from server history.",
        },
        "thread_title": {"type": "string", "description": "Thread to find or create, e.g. 'Feature requests'."},
        "text": {
            "type": "string",
            "description": "The message to post, written up from the source content and who it's from.",
        },
    },
)


@dataclass(slots=True)
class Question:
    text: str
    asker: str
    channel_name: str
    recent_messages: list[str]
    server_history: str | None = None
    replied_to: str | None = None
    # Files the asker sent, as ready content blocks, and the ones that couldn't be read.
    attachments: list[AttachmentPart] = field(default_factory=list)
    attachment_notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Answer:
    text: str
    escalate: bool
    rounds: int
    cost_usd: float


def build_system_prompt(kb: KnowledgeBase, *, owner_name: str) -> str:
    persona = PERSONA_FILE.read_text(encoding="utf-8").replace("{owner}", owner_name)
    return f"{persona}\n\n# Repositories\n\n{kb.catalog()}"


def build_user_prompt(question: Question, memory_hits: list[MemoryEntry], *, today: str) -> str:
    parts = [f"Today is {today}.", f'<current_channel name="{question.channel_name}"></current_channel>']
    if memory_hits:
        parts.append(f"<owner_answers>\n{format_entries(memory_hits)}\n</owner_answers>")
    if question.server_history:
        parts.append(f"<server_history>\n{question.server_history}\n</server_history>")
    if question.recent_messages:
        recent = "\n".join(question.recent_messages)
        parts.append(f'<recent_messages channel="{question.channel_name}">\n{recent}\n</recent_messages>')
    if question.replied_to:
        parts.append(f"<replied_to>\n{question.replied_to}\n</replied_to>")
    if question.attachment_notes:
        skipped = "\n".join(f"- {note}" for note in question.attachment_notes)
        parts.append(f"<attachments_skipped>\n{skipped}\n</attachments_skipped>")
    parts.append(f'<question from="{question.asker}">\n{question.text}\n</question>')
    return "\n\n".join(parts)


def build_user_content(question: Question, memory_hits: list[MemoryEntry], *, today: str) -> str | list[dict[str, Any]]:
    """The prompt text, after the attached files when there are any (files first, as the API docs advise)."""
    prompt = build_user_prompt(question, memory_hits, today=today)
    if not question.attachments:
        return prompt
    blocks = [block for part in question.attachments for block in part.blocks]
    return [*blocks, {"type": "text", "text": prompt}]


def run_tool(name: str, tool_input: dict[str, Any], *, kb: KnowledgeBase, memory: MemoryStore) -> tuple[str, bool]:
    """Run one tool call. Returns (content, is_error)."""
    try:
        if name == "search_repos":
            return kb.search_tool(str(tool_input.get("query", "")), str(tool_input.get("repo", ""))), False
        if name == "read_file":
            return kb.read_file(
                str(tool_input.get("repo", "")),
                str(tool_input.get("path", "")),
                int(tool_input.get("start_line") or 1),
                int(tool_input.get("end_line") or 0),
            ), False
        if name == "list_files":
            return kb.list_files(str(tool_input.get("repo", "")), str(tool_input.get("prefix", ""))), False
        if name == "recent_changes":
            return kb.recent_changes(str(tool_input.get("repo", ""))), False
        if name == "search_memory":
            hits = memory.search(str(tool_input.get("query", "")))
            return (format_entries(hits) if hits else "No remembered answers match."), False
    except (TypeError, ValueError) as exc:
        return f"Bad input for {name}: {exc}", True
    return f"Unknown tool {name}.", True


async def answer_question(
    question: Question,
    *,
    kb: KnowledgeBase,
    memory: MemoryStore,
    owner_name: str,
    model: str,
    effort: str,
    client: Any | None = None,
    on_cost: Callable[[float], None] | None = None,
    poster: PosterFn | None = None,
    reader: ReaderFn | None = None,
) -> Answer:
    """Run the tool loop. `on_cost` gets each round's estimated cost, failed answers included.

    `poster`, when given, grants the post_feature_request tool for this call only;
    callers pass it exclusively for the owner's own requests. `reader`, when given,
    grants read_channel_messages, for live content the rolling summaries don't have yet.
    """
    client = client or claude_client.get_client()
    tools = [*TOOLS]
    if poster is not None:
        tools.append(POST_TOOL)
    if reader is not None:
        tools.append(READ_CHANNEL_TOOL)
    system = [
        {"type": "text", "text": build_system_prompt(kb, owner_name=owner_name), "cache_control": {"type": "ephemeral"}}
    ]
    asked = "" if question.text in _PLACEHOLDER_QUESTIONS else question.text
    memory_hits = memory.search(asked + " " + (question.replied_to or ""))
    today = datetime.now(UTC).date().isoformat()
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": build_user_content(question, memory_hits, today=today)}
    ]

    async def create() -> Any:
        return await client.beta.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            system=system,
            messages=messages,
            tools=tools,
            output_config={"effort": effort},
            cache_control={"type": "ephemeral"},
            fallbacks="default",
            betas=[claude_client.FALLBACK_BETA],
        )

    cost = 0.0
    response = None
    rounds = 0
    # One extra request after the budget note, so the model can still answer.
    for rounds in range(1, MAX_TOOL_ROUNDS + 2):
        try:
            response = await create()
        except (anthropic.BadRequestError, anthropic.RequestTooLargeError):
            # One unreadable screenshot shouldn't sink the answer. Only the first round is
            # retried: later rounds carry thinking blocks tied to the original first message.
            if rounds != 1 or not any(part.kind == "image" for part in question.attachments):
                raise
            LOGGER.warning("Claude rejected the attached images; retrying without them", exc_info=True)
            kept, notes = without_images(question.attachments)
            question = dataclasses.replace(
                question, attachments=kept, attachment_notes=[*question.attachment_notes, *notes]
            )
            messages[0] = {"role": "user", "content": build_user_content(question, memory_hits, today=today)}
            response = await create()
        usage = response.usage
        round_cost = claude_client.estimate_cost_usd(usage, response.model)
        cost += round_cost
        if on_cost is not None:
            on_cost(round_cost)
        LOGGER.info(
            "Claude helper round %s: model=%s stop=%s in=%s out=%s cache_read=%s est=$%.4f",
            rounds,
            response.model,
            response.stop_reason,
            getattr(usage, "input_tokens", None),
            getattr(usage, "output_tokens", None),
            getattr(usage, "cache_read_input_tokens", None),
            round_cost,
        )
        if response.stop_reason == "refusal":
            raise claude_client.ClaudeResponseError("Claude declined the helper question.")

        tool_uses = [block for block in response.content if block.type == "tool_use"]
        if response.stop_reason != "tool_use" or not tool_uses or rounds > MAX_TOOL_ROUNDS:
            break

        # The full content goes back, thinking blocks included, as the API expects.
        messages.append({"role": "assistant", "content": response.content})
        results: list[dict[str, Any]] = []
        for block in tool_uses:
            tool_input = dict(block.input or {})
            if block.name == "post_feature_request" and poster is not None:
                try:
                    content = await poster(
                        str(tool_input.get("channel", "")),
                        str(tool_input.get("thread_title", "")),
                        str(tool_input.get("text", "")),
                    )
                    is_error = False
                except Exception as exc:  # noqa: BLE001 - surfaced to the model as a tool error
                    content, is_error = f"Could not post: {exc}", True
            elif block.name == "read_channel_messages" and reader is not None:
                try:
                    content = await reader(str(tool_input.get("channel", "")))
                    is_error = False
                except Exception as exc:  # noqa: BLE001 - surfaced to the model as a tool error
                    content, is_error = f"Could not read channel: {exc}", True
            else:
                content, is_error = run_tool(block.name, tool_input, kb=kb, memory=memory)
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": content, "is_error": is_error})
        if rounds == MAX_TOOL_ROUNDS:
            results.append({"type": "text", "text": _BUDGET_NOTE})
        messages.append({"role": "user", "content": results})

    text = "".join(block.text for block in response.content if block.type == "text").strip() if response else ""
    LOGGER.info("Claude helper answer: %s rounds, est=$%.4f", rounds, cost)
    if not text:
        raise claude_client.ClaudeResponseError(f"Claude returned no answer text (stop={response.stop_reason}).")
    escalate = ESCALATE_TOKEN in text
    return Answer(text=text, escalate=escalate, rounds=rounds, cost_usd=cost)
