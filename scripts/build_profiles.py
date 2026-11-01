"""
Discord Author Psychological Profile Builder
---------------------------------------------
Only use this on a server whose members know and agree that their messages are
analysed. The profiles describe real people and must stay private: output goes
to data/ (git-ignored) and should never be published or shared.

Reads a scraped Discord history JSON, groups messages by author,
samples up to --sample messages per author spread across their full history,
then calls OpenAI to build a psychological/behavioural profile for each author.

Output: data/profiles_<guild_id>.json

Usage
-----
    python scripts/build_profiles.py --input data/history_<guild_id>.json [--min-messages 20] [--sample 150]

Arguments
---------
  --input          Path to the scraped history JSON file.
  --output         Output JSON path. Default: data/profiles_<input_stem>.json
  --min-messages   Skip authors with fewer messages than this. Default: 20
  --sample         Max messages to sample per author. Default: 150
  --only           Comma-separated list of author names to profile (skip others).
  --resume         Skip authors already present in the output file.
"""

from __future__ import annotations

import argparse
import json
import logging
import asyncio
from pathlib import Path

from dotenv import load_dotenv
import os
from openai import AsyncOpenAI

from market_digest_bot.config import DEFAULT_OPENAI_MODEL, model_env

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
LOGGER = logging.getLogger("profiler")

PROFILE_PROMPT = """\
You are a behavioural analyst. Below are sampled Discord messages written by one person in a community server. \
Analyse their communication style and write a structured psychological and behavioural profile.

Be specific and evidence-based — reference what you actually observe in the messages, not generic filler. \
If there is not enough data for a category, say so briefly.

Return a JSON object with exactly these keys:
{{
  "summary": "2-3 sentence overall impression",
  "communication_style": "how they write — tone, vocabulary, formality, humour, verbosity",
  "emotional_profile": "emotional range, positivity/negativity, how they express feelings",
  "intelligence_indicators": "reasoning quality, topic breadth, how they handle complexity",
  "social_behaviour": "how they interact — helpful, dominant, passive, confrontational, empathetic etc.",
  "behavioural_patterns": "recurring habits, topics they gravitate to, triggers, quirks",
  "strengths": ["list", "of", "observed", "strengths"],
  "red_flags": ["list", "of", "concerning", "patterns", "or", "empty list"],
  "topics_of_interest": ["main", "topics", "they", "discuss"],
  "message_count_analysed": {count}
}}

Messages from user '{author}':
{messages}
"""


def sample_messages(messages: list[dict], n: int) -> list[dict]:
    """Return up to n messages spread evenly across the full history."""
    if len(messages) <= n:
        return messages
    step = len(messages) / n
    return [messages[int(i * step)] for i in range(n)]


def collect_author_messages(data: dict, author: str) -> list[dict]:
    """Collect all messages from a given author across all channels, sorted by time."""
    msgs = []
    for channel_data in data.values():
        for msg in channel_data["messages"]:
            if msg["author"] == author and msg["content"].strip():
                msgs.append(msg)
    msgs.sort(key=lambda m: m["timestamp"])
    return msgs


async def build_profile(
    client: AsyncOpenAI,
    author: str,
    messages: list[dict],
    model: str,
    sample_size: int,
) -> dict:
    sampled = sample_messages(messages, sample_size)
    msg_block = "\n".join(
        f"[{m['timestamp'][:10]}] {m['content']}" for m in sampled
    )
    prompt = PROFILE_PROMPT.format(
        author=author,
        messages=msg_block,
        count=len(sampled),
    )

    response = await client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
        # GPT-5.x/6 reject `max_tokens` and any non-default temperature.
        max_completion_tokens=1024,
        reasoning_effort="none",
    )

    raw = response.choices[0].message.content or "{}"
    try:
        profile = json.loads(raw)
    except json.JSONDecodeError:
        profile = {"raw": raw, "parse_error": True}

    profile["_total_messages"] = len(messages)
    profile["_sampled_messages"] = len(sampled)
    return profile


async def run(
    input_path: Path,
    output_path: Path,
    min_messages: int,
    sample_size: int,
    only_authors: set[str] | None,
    resume: bool,
    api_key: str,
    model: str,
) -> None:
    LOGGER.info("Loading %s …", input_path)
    data = json.loads(input_path.read_text(encoding="utf-8"))

    # Count messages per author
    from collections import Counter
    author_counts: Counter = Counter()
    for ch in data.values():
        for msg in ch["messages"]:
            if msg["content"].strip():
                author_counts[msg["author"]] += 1

    eligible = [
        author for author, count in author_counts.most_common()
        if count >= min_messages and (only_authors is None or author in only_authors)
    ]
    LOGGER.info("%d authors eligible (>= %d messages)", len(eligible), min_messages)

    # Load existing profiles if resuming
    existing: dict[str, dict] = {}
    if resume and output_path.exists():
        existing = json.loads(output_path.read_text(encoding="utf-8"))
        LOGGER.info("Resuming — %d profiles already done", len(existing))

    client = AsyncOpenAI(api_key=api_key, timeout=120.0)
    results: dict[str, dict] = dict(existing)

    for i, author in enumerate(eligible, 1):
        if resume and author in existing:
            LOGGER.info("[%d/%d] Skipping %s (already profiled)", i, len(eligible), author)
            continue

        LOGGER.info("[%d/%d] Profiling %s (%d messages) …", i, len(eligible), author, author_counts[author])
        messages = collect_author_messages(data, author)

        try:
            profile = await build_profile(client, author, messages, model, sample_size)
            results[author] = profile
            LOGGER.info("  Done: %s", profile.get("summary", "")[:80])
        except Exception:
            LOGGER.exception("  Failed to profile %s", author)
            results[author] = {"error": "API call failed"}

        # Save after each author so progress isn't lost on interruption
        output_path.write_text(
            json.dumps(results, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    total = len([v for v in results.values() if "error" not in v])
    LOGGER.info("Done. %d profiles saved to %s", total, output_path)


def main() -> None:
    load_dotenv()
    api_key = os.getenv("OPENAI_MINI_API_KEY", "").strip() or os.getenv("OPENAI_NANO_API_KEY", "").strip()
    if not api_key:
        LOGGER.error("OPENAI_MINI_API_KEY not set in .env")
        raise SystemExit(1)

    parser = argparse.ArgumentParser(description="Build psychological profiles from Discord history.")
    parser.add_argument("--input", type=Path, required=True, help="Path to history JSON file.")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--min-messages", type=int, default=20)
    parser.add_argument("--sample", type=int, default=150)
    parser.add_argument("--only", type=str, default=None, help="Comma-separated author names to include.")
    parser.add_argument("--resume", action="store_true", help="Skip authors already in output file.")
    parser.add_argument("--model", type=str, default=model_env("OPENAI_MODEL", DEFAULT_OPENAI_MODEL))
    args = parser.parse_args()

    output_path = args.output or args.input.parent / f"profiles_{args.input.stem}.json"
    only_authors = set(args.only.split(",")) if args.only else None

    asyncio.run(run(
        input_path=args.input,
        output_path=output_path,
        min_messages=args.min_messages,
        sample_size=args.sample,
        only_authors=only_authors,
        resume=args.resume,
        api_key=api_key,
        model=args.model,
    ))


if __name__ == "__main__":
    main()
