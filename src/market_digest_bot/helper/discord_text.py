from __future__ import annotations

DISCORD_CHUNK_LIMIT = 1900
_FENCE = "```"


def split_for_discord(text: str, limit: int = DISCORD_CHUNK_LIMIT) -> list[str]:
    """Split a reply into Discord-sized messages at line boundaries.

    A code block cut by a split is closed at the end of one message and reopened,
    with its language tag, at the start of the next, so both halves still render
    as code.
    """
    piece_limit = limit - 20
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    open_fence: str | None = None

    for line in text.splitlines():
        pieces = [line[i:i + piece_limit] for i in range(0, len(line), piece_limit)] or [""]
        for piece in pieces:
            closing = len(_FENCE) + 1 if open_fence else 0
            if current and current_len + len(piece) + 1 + closing > limit:
                if open_fence:
                    current.append(_FENCE)
                chunks.append("\n".join(current))
                current = [open_fence] if open_fence else []
                current_len = len(open_fence) + 1 if open_fence else 0
            current.append(piece)
            current_len += len(piece) + 1
            if piece.lstrip().startswith(_FENCE):
                open_fence = None if open_fence else piece.strip()

    if current:
        chunks.append("\n".join(current))
    return [chunk for chunk in chunks if chunk.strip()]
