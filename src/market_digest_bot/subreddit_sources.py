from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SourceSpec:
    key: str
    subreddit: str
    display_label: str    # shown in embed footer / suffix
    pipeline: str         # "meme" | "topic"
    require_image: bool
    max_age_hours: float | None
    sort: str             # "hot" | "top" | "new"


SOURCES: dict[str, SourceSpec] = {
    "wsb": SourceSpec(
        key="wsb",
        subreddit="wallstreetbets",
        display_label="wsb",
        pipeline="meme",
        require_image=True,
        max_age_hours=None,
        sort="hot",
    ),
    "f1": SourceSpec(
        key="f1",
        subreddit="formula1",
        display_label="f1",
        pipeline="topic",
        require_image=False,
        max_age_hours=24.0,
        sort="hot",
    ),
}
