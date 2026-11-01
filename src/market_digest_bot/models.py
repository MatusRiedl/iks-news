from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime


@dataclass(slots=True)
class SubredditFeed:
    channel_id: int
    source: str               # "wsb" | "f1"
    enabled: bool = True
    next_fire: str | None = None  # ISO datetime string (tz-aware)


@dataclass(slots=True)
class GuildSettings:
    guild_id: int
    channel_id: int | None
    timezone: str
    post_times: list[str] = field(default_factory=list)
    last_posted_slots: dict[str, str] = field(default_factory=dict)
    language: str = "en"
    muted_channel_ids: list[int] = field(default_factory=list)
    paused: bool = False
    proactive_enabled: bool = False
    proactive_channel_id: int | None = None
    next_proactive_fire: str | None = None  # ISO datetime string (tz-aware)
    # DEPRECATED: migrated into subreddit_feeds on load
    meme_enabled: bool = False
    meme_channel_id: int | None = None
    next_meme_fire: str | None = None  # ISO datetime string (tz-aware)
    subreddit_feeds: list[SubredditFeed] = field(default_factory=list)
    f1_channel_id: int | None = None
    f1_enabled: bool = False
    f1_posted_sessions: dict[str, str] = field(default_factory=dict)  # "{season}:{round}:{event}" -> ISO posted time


@dataclass(slots=True)
class NewsItem:
    title: str
    summary: str
    source: str
    url: str
    published_at: datetime | None
    symbol: str | None = None


@dataclass(slots=True)
class Mover:
    symbol: str
    name: str
    change_percent: float | None
    price: float | None = None


@dataclass(slots=True)
class IndexSnapshot:
    label: str
    symbol: str
    value: float | None
    change_percent: float | None


@dataclass(slots=True)
class ReturnEstimate:
    """Total (cumulative, not annualized) return estimate in percent."""

    base: float
    low: float
    high: float


@dataclass(slots=True)
class PortfolioPosition:
    action: str  # Buy, Reduce or Avoid
    ticker: str  # Yahoo Finance symbol
    name: str
    thesis: str
    first_recommended: date
    entry_price: float | None
    returns: dict[str, ReturnEstimate]  # keyed "y1", "y5", "y10"
    last_changed: date
    change_reason: str = ""
    # Filled per digest from a live quote; never persisted.
    current_price: float | None = None

    @property
    def change_since_entry_percent(self) -> float | None:
        return _percent_change(self.entry_price, self.current_price)


@dataclass(slots=True)
class ClosedPosition:
    action: str
    ticker: str
    name: str
    first_recommended: date
    entry_price: float | None
    closed_on: date
    exit_price: float | None
    reason: str

    @property
    def result_percent(self) -> float | None:
        return _percent_change(self.entry_price, self.exit_price)


@dataclass(slots=True)
class PortfolioChange:
    kind: str  # added, removed, action_changed, updated
    ticker: str
    action: str
    reason: str
    previous_action: str | None = None


@dataclass(slots=True)
class PortfolioReview:
    reviewed_on: date
    summary: str
    changes: list[PortfolioChange] = field(default_factory=list)


@dataclass(slots=True)
class Portfolio:
    reviewed_on: date
    summary: str
    manager_styles: list[str]
    confidence: str  # high, medium or low
    positions: list[PortfolioPosition]
    closed: list[ClosedPosition] = field(default_factory=list)
    reviews: list[PortfolioReview] = field(default_factory=list)

    def latest_changes(self) -> list[PortfolioChange]:
        if self.reviews and self.reviews[-1].reviewed_on == self.reviewed_on:
            return self.reviews[-1].changes
        return []


def _percent_change(start: float | None, end: float | None) -> float | None:
    if start is None or end is None or start == 0:
        return None
    return (end - start) / start * 100


@dataclass(slots=True)
class CryptoTrendSnapshot:
    label: str
    symbol: str
    current_price: float | None
    change_7d_percent: float | None
    change_30d_percent: float | None


@dataclass(slots=True)
class RecommendationContext:
    macro_lookback: list[NewsItem] = field(default_factory=list)
    stock_lookback: list[NewsItem] = field(default_factory=list)
    crypto_lookback: list[NewsItem] = field(default_factory=list)
    crypto_trends: list[CryptoTrendSnapshot] = field(default_factory=list)


@dataclass(slots=True)
class RaceWeekend:
    season: int
    round: int
    race_name: str
    circuit_name: str
    locality: str
    country: str
    is_sprint: bool
    sessions: dict[str, datetime]  # keys: fp1, fp2, fp3, sq, sprint, quali, race (tz-aware UTC)


@dataclass(slots=True)
class DriverStanding:
    position: int
    code: str  # 3-letter code e.g. VER
    driver_name: str
    constructor_name: str
    points: float
    wins: int


@dataclass(slots=True)
class ConstructorStanding:
    position: int
    constructor_name: str
    points: float
    wins: int


@dataclass(slots=True)
class SessionResult:
    position: int  # or 0 for DNF/NC
    code: str
    driver_name: str
    constructor_name: str
    time_text: str | None   # classification time / gap / "DNF"
    best_lap_text: str | None  # best lap as "m:ss.SSS"
    q1: str | None = None
    q2: str | None = None
    q3: str | None = None


@dataclass(slots=True)
class PracticeResult:
    position: int
    code: str
    driver_name: str
    constructor_name: str
    best_lap_text: str  # "m:ss.SSS"
    gap_text: str | None  # "+0.123" or None for leader


@dataclass(slots=True)
class DigestData:
    generated_at: datetime
    target_date: date
    overview: str | None = None
    macro_summary: str | None = None
    macro_news: list[NewsItem] = field(default_factory=list)
    crypto_news: list[NewsItem] = field(default_factory=list)
    news: list[NewsItem] = field(default_factory=list)
    indexes: list[IndexSnapshot] = field(default_factory=list)
    gainers: list[Mover] = field(default_factory=list)
    losers: list[Mover] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    recommendation: Portfolio | None = None
