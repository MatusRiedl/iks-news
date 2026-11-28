"""Files people attach to a question: images go to Claude as image blocks, text and
log files as text. Everything else is listed as skipped, so the answer can say so.

The type comes from the bytes, not from Discord's content type: a renamed JPEG is
still sent as image/jpeg, and a text file with an odd extension is still read.
"""
from __future__ import annotations

import asyncio
import base64
import codecs
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

LOGGER = logging.getLogger("market_digest_bot.helper")

MAX_FILES = 4
# The API takes up to 10 MB of base64 per image; base64 adds a third.
MAX_IMAGE_BYTES = 7_000_000
# All images of one question together, so the request stays well under the API's size limit.
MAX_TOTAL_IMAGE_BYTES = 15_000_000
MAX_IMAGE_SIDE = 8000
# Discord's upload limit for accounts without Nitro.
MAX_TEXT_BYTES = 20 * 1024 * 1024
# Files with no known type are only downloaded to check whether they are text.
MAX_UNKNOWN_BYTES = 2 * 1024 * 1024
TEXT_HEAD_CHARS = 4_000
TEXT_TAIL_CHARS = 16_000
RECENT_WINDOW = timedelta(minutes=60)
DOWNLOAD_TIMEOUT_SECONDS = 30.0
_NAME_CHARS = 80

TEXT_EXTENSIONS = frozenset(
    {".txt", ".log", ".json", ".ini", ".cfg", ".conf", ".xml", ".yaml", ".yml", ".csv", ".md", ".toml"}
)
_TEXT_TYPES = frozenset({"application/json", "application/xml", "application/yaml", "application/x-yaml", "application/toml"})
_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_UNREADABLE = frozenset({"other", "image_unsupported"})
# Longest BOM first: the UTF-32 LE BOM starts with the UTF-16 LE one.
_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)
WHERE = {
    "question": "on the question",
    "replied_to": "on the message replied to",
    "recent": "posted earlier in the channel",
}


@dataclass(slots=True)
class Source:
    origin: str  # a key of WHERE
    author: str
    attachment: Any  # discord.Attachment, or anything with the same fields


@dataclass(slots=True)
class AttachmentPart:
    kind: str  # "image" or "text"
    name: str
    blocks: list[dict[str, Any]]
    size: int = 0  # image bytes, or characters of text


@dataclass(slots=True)
class Attachments:
    parts: list[AttachmentPart] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def clean_name(value: str, *, fallback: str = "file") -> str:
    """A filename or display name that is safe inside a label or tag attribute."""
    text = re.sub(r"[\x00-\x1f\x7f\"'<>`]", "", value or "")
    text = " ".join(text.split())[:_NAME_CHARS]
    return text or fallback


def with_attachment_names(text: str, attachments: Sequence[Any]) -> str:
    """Message text plus an [attachment: …] tag, so image-only messages still show up."""
    if not attachments:
        return text
    tag = "[attachment: " + ", ".join(clean_name(a.filename) for a in attachments) + "]"
    return f"{text} {tag}" if text else tag


def pick_sources(
    message: Any, reference: Any | None, recent: Sequence[Any], *, now: datetime
) -> list[Source]:
    """Files on the question, then on the message it replies to. Only when both have none,
    readable files posted in the channel within RECENT_WINDOW by anyone but a bot: the asker's own
    first, then the newest, at most MAX_FILES (`recent` is newest first)."""
    sources = [Source("question", message.author.display_name, a) for a in message.attachments]
    if reference is not None:
        sources += [Source("replied_to", reference.author.display_name, a) for a in reference.attachments]
    if sources:
        return sources
    own: list[Source] = []
    others: list[Source] = []
    for msg in recent:
        if getattr(msg.author, "bot", False) or now - msg.created_at > RECENT_WINDOW:
            continue
        # Videos and other unreadable files would only fill the slots with "couldn't open" notes.
        files = [a for a in msg.attachments if guess_kind(a.filename, a.content_type) not in _UNREADABLE]
        target = own if msg.author.id == message.author.id else others
        target += [Source("recent", msg.author.display_name, a) for a in files]
    return (own + others)[:MAX_FILES]


def guess_kind(filename: str, content_type: str | None) -> str:
    """Before downloading: "image", "image_unsupported", "text", "unknown" or "other"."""
    ext = os.path.splitext(filename or "")[1].lower()
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype in _IMAGE_TYPES or ext in _IMAGE_EXTENSIONS:
        return "image"
    if ctype.startswith("image/"):
        return "image_unsupported"
    if ext in TEXT_EXTENSIONS or ctype.startswith("text/") or ctype in _TEXT_TYPES:
        return "text"
    if not ctype or ctype == "application/octet-stream":
        return "unknown"
    return "other"


def sniff_image(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def decode_text(data: bytes, *, known_text: bool) -> str | None:
    """Decode by BOM (PowerShell writes UTF-16), else UTF-8, else cp1252.

    Returns None for binary data. A file with a text extension skips that test,
    since crashed programs often leave NUL padding at the end of a log.
    """
    for bom, codec in _BOMS:
        if data.startswith(bom):
            return data.decode(codec, errors="replace").replace("\x00", "")
    if not known_text and b"\x00" in data:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    return text.replace("\x00", "")


def clip(text: str) -> str:
    """Keep the start and the end of a long file: errors sit at the end of logs."""
    if len(text) <= TEXT_HEAD_CHARS + TEXT_TAIL_CHARS:
        return text
    cut = len(text) - TEXT_HEAD_CHARS - TEXT_TAIL_CHARS
    return f"{text[:TEXT_HEAD_CHARS]}\n[… {cut:,} characters cut …]\n{text[-TEXT_TAIL_CHARS:]}"


def _mb(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB"


def _tag_attrs(n: int, name: str, source: Source) -> str:
    author = clean_name(source.author, fallback="someone")
    return f'n="{n}" filename="{name}" from="{author}" where="{WHERE[source.origin]}"'


def _image_part(n: int, name: str, source: Source, data: bytes, media_type: str) -> AttachmentPart:
    encoded = base64.standard_b64encode(data).decode("ascii")
    return AttachmentPart(
        kind="image",
        name=name,
        blocks=[
            {"type": "text", "text": f'<attachment {_tag_attrs(n, name, source)} type="image"/>'},
            {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": encoded}},
        ],
        size=len(data),
    )


def _text_part(n: int, name: str, source: Source, text: str) -> AttachmentPart:
    body = re.sub(r"</(attachment)", r"<\\/\1", clip(text), flags=re.IGNORECASE)
    block = {"type": "text", "text": f"<attachment {_tag_attrs(n, name, source)}>\n{body}\n</attachment>"}
    return AttachmentPart(kind="text", name=name, blocks=[block], size=len(text))


async def _download(attachment: Any) -> bytes:
    return await asyncio.wait_for(attachment.read(), timeout=DOWNLOAD_TIMEOUT_SECONDS)


async def _load_one(n: int, name: str, source: Source, image_budget: int) -> AttachmentPart | str:
    """One file as a part, or the reason it was skipped. `image_budget` is the image bytes still allowed."""
    att = source.attachment
    kind = guess_kind(att.filename, att.content_type)
    size = att.size or 0
    if kind == "other":
        return f"{name}: file type not supported"
    if kind == "image_unsupported":
        return f"{name}: image format not supported (PNG, JPEG, GIF or WebP work)"
    if kind == "image":
        if size > MAX_IMAGE_BYTES:
            return f"{name}: image too large ({_mb(size)}, max {_mb(MAX_IMAGE_BYTES)})"
        if size > image_budget:
            return f"{name}: not read (the images of one question may total {_mb(MAX_TOTAL_IMAGE_BYTES)})"
        width, height = att.width or 0, att.height or 0
        if max(width, height) > MAX_IMAGE_SIDE:
            return f"{name}: image too big ({width}x{height} px, max {MAX_IMAGE_SIDE} px a side)"
        data = await _download(att)
        media_type = sniff_image(data)
        if media_type is None:
            return f"{name}: not a readable image"
        return _image_part(n, name, source, data, media_type)

    limit = MAX_TEXT_BYTES if kind == "text" else MAX_UNKNOWN_BYTES
    if size > limit:
        if kind == "text":
            return f"{name}: file too large ({_mb(size)}, max {_mb(MAX_TEXT_BYTES)}); the end of the log as a .txt would work"
        return f"{name}: file type not supported"
    data = await _download(att)
    media_type = sniff_image(data)
    if media_type is not None:
        if len(data) > MAX_IMAGE_BYTES:
            return f"{name}: image too large ({_mb(len(data))}, max {_mb(MAX_IMAGE_BYTES)})"
        if len(data) > image_budget:
            return f"{name}: not read (the images of one question may total {_mb(MAX_TOTAL_IMAGE_BYTES)})"
        return _image_part(n, name, source, data, media_type)
    text = decode_text(data, known_text=kind == "text")
    if text is None:
        return f"{name}: file type not supported"
    if not text.strip():
        return f"{name}: the file is empty"
    return _text_part(n, name, source, text)


async def load_attachments(sources: Sequence[Source]) -> Attachments:
    """Read up to MAX_FILES files, in order. Skipped files become notes."""
    result = Attachments()
    image_budget = MAX_TOTAL_IMAGE_BYTES
    for source in sources:
        name = clean_name(source.attachment.filename)
        if len(result.parts) >= MAX_FILES:
            result.notes.append(f"{name}: not read (at most {MAX_FILES} files per question)")
            continue
        try:
            loaded = await _load_one(len(result.parts) + 1, name, source, image_budget)
        except Exception:  # noqa: BLE001 - a broken download must not cost the asker their answer
            LOGGER.warning("Could not download attachment %s", name, exc_info=True)
            loaded = f"{name}: download failed"
        if isinstance(loaded, str):
            result.notes.append(loaded)
            continue
        result.parts.append(loaded)
        if loaded.kind == "image":
            image_budget -= loaded.size
    return result


def without_images(parts: Sequence[AttachmentPart]) -> tuple[list[AttachmentPart], list[str]]:
    """The parts minus images, plus a note for each image dropped."""
    kept = [part for part in parts if part.kind != "image"]
    notes = [f"{part.name}: the image couldn't be read" for part in parts if part.kind == "image"]
    return kept, notes
