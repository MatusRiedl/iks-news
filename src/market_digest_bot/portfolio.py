"""Standing 5-year model portfolio, reviewed by Claude at most once per day.

The old recommendation was regenerated on every digest from that day's movers
with no memory, so it flip-flopped (buy QQQ one day, reduce it the next). This
keeps one portfolio per language on disk, shared by every guild, and asks the
model to change a position only when new information breaks its thesis.

If a review fails, the stored portfolio is shown as-is with its last review
date. There is deliberately no fallback to a weaker model: a different model
with a different view is exactly what caused the flip-flopping.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from . import claude_client
from .digest import format_crypto_trend_lines, format_index_lines
from .models import (
    ClosedPosition,
    IndexSnapshot,
    NewsItem,
    Portfolio,
    PortfolioChange,
    PortfolioPosition,
    PortfolioReview,
    RecommendationContext,
    ReturnEstimate,
)
from .storage import atomic_write_json

LOGGER = logging.getLogger("market_digest_bot")

VALID_ACTIONS = ("Buy", "Reduce", "Avoid")
VALID_CONFIDENCE = ("high", "medium", "low")
VALID_STATUSES = ("held", "new", "changed")
MANAGER_STYLES = (
    "Ray Dalio",
    "Stanley Druckenmiller",
    "Paul Tudor Jones",
    "George Soros",
    "Seth Klarman",
    "Howard Marks",
    "Bill Ackman",
    "Warren Buffett",
)
HORIZONS = ("y1", "y5", "y10")
MIN_POSITIONS = 3
MAX_POSITIONS = 6
# A reply with more positions than this ignored the rules; reject it outright.
_MAX_PARSED_POSITIONS = 10
_RETURN_FLOOR = -100.0
_RETURN_CEILING = 2000.0
_MAX_REVIEWS = 60
_MAX_CLOSED = 100
_PROMPT_REVIEWS = 10
_PROMPT_CLOSED = 5
# A failed xhigh review can take minutes; don't let every later digest that
# day (and the second guild) pay for it again right away.
_RETRY_AFTER_FAILURE_SECONDS = 2 * 3600.0

PriceFetcher = Callable[[list[str]], Awaitable[dict[str, float | None]]]


@dataclass(slots=True)
class ReviewInputs:
    overview: str
    headlines: list[NewsItem]
    indexes: list[IndexSnapshot]
    context: RecommendationContext


_locks: dict[str, asyncio.Lock] = {}
_last_failure: dict[str, float] = {}


def portfolio_path(data_dir: Path, language: str) -> Path:
    return data_dir / f"recommendation_portfolio_{language}.json"


def review_due(data_dir: Path, language: str, today: date) -> bool:
    if not claude_client.is_configured():
        return False
    failed_at = _last_failure.get(language)
    if failed_at is not None and time.monotonic() - failed_at < _RETRY_AFTER_FAILURE_SECONDS:
        return False
    stored = load_portfolio(portfolio_path(data_dir, language))
    return stored is None or stored.reviewed_on < today


async def get_portfolio(
    *,
    data_dir: Path,
    language: str,
    today: date,
    fetch_prices: PriceFetcher,
    inputs: ReviewInputs | None = None,
) -> Portfolio | None:
    """Return the standing portfolio with live prices, reviewing it first if due.

    Pass `inputs=None` to show the stored portfolio without a review (used when
    the day's news curation failed and there is nothing reliable to review on).
    """
    path = portfolio_path(data_dir, language)
    lock = _locks.setdefault(language, asyncio.Lock())
    async with lock:
        portfolio = load_portfolio(path)
        if inputs is not None and review_due(data_dir, language, today):
            try:
                portfolio = await review_portfolio(
                    portfolio,
                    inputs,
                    language=language,
                    today=today,
                    fetch_prices=fetch_prices,
                )
            except Exception as exc:  # noqa: BLE001
                _last_failure[language] = time.monotonic()
                LOGGER.warning("Portfolio review failed; keeping the stored portfolio: %s", exc)
            else:
                _last_failure.pop(language, None)
                save_portfolio(path, portfolio)
                LOGGER.info(
                    "Portfolio reviewed for %s: %d positions, %d changes.",
                    today.isoformat(),
                    len(portfolio.positions),
                    len(portfolio.latest_changes()),
                )

    if portfolio is None:
        return None

    prices = await _safe_fetch_prices(fetch_prices, [position.ticker for position in portfolio.positions])
    for position in portfolio.positions:
        position.current_price = prices.get(position.ticker)
    return portfolio


async def review_portfolio(
    previous: Portfolio | None,
    inputs: ReviewInputs,
    *,
    language: str,
    today: date,
    fetch_prices: PriceFetcher,
) -> Portfolio:
    held_tickers = [position.ticker for position in previous.positions] if previous else []
    current_prices = await _safe_fetch_prices(fetch_prices, held_tickers)
    prompt = build_review_prompt(previous, inputs, current_prices=current_prices, language=language, today=today)
    text = await claude_client.claude_json(
        system=_SYSTEM_PROMPT,
        prompt=prompt,
        schema=build_review_schema(),
        label="portfolio",
    )
    payload = json.loads(text)
    return await merge_review(
        previous,
        payload,
        today=today,
        fetch_prices=fetch_prices,
        current_prices=current_prices,
    )


# ---------------------------------------------------------------------------
# Prompt and schema
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = (
    "You manage a standing model portfolio for a Slovak investing community. "
    "You think like the best long-horizon investors and macro managers: a 5-year "
    "horizon, high conviction, very low turnover. You never trade on daily noise. "
    "Return only the JSON object the schema describes."
)


def build_review_prompt(
    previous: Portfolio | None,
    inputs: ReviewInputs,
    *,
    current_prices: dict[str, float | None],
    language: str,
    today: date,
) -> str:
    output_language = "Slovak" if language == "sk" else "English"
    lines = [
        f"Today is {today.isoformat()}. Review the standing portfolio below.",
        "",
        "Rules:",
        "- Horizon is 5 years. Price moves, single headlines, analyst calls and sentiment are NOT reasons to change anything.",
        "- Keep every current position (status `held`) unless new information breaks its long-term thesis. Most reviews change nothing; changes should happen a few times a year at most.",
        "- Any addition, removal or action change must name, in `change_reason` (or the removal `reason`), the specific new fact that broke or created the thesis.",
        "- A `held` position may refine its thesis wording and estimates, but keep estimates stable unless the long-term outlook materially changed.",
        f"- Hold {MIN_POSITIONS}-{MAX_POSITIONS} positions in total.",
        "- Actions: `Buy` = own or add for the 5-year horizon; `Reduce` = trim or underweight an asset many people hold; `Avoid` = stay out for the horizon. Most positions should be `Buy`.",
        "- Tickers must be Yahoo Finance symbols: US stocks and ETFs as-is (VT, MSFT), other listings with their exchange suffix (ASML.AS), crypto as BTC-USD. Prefer liquid, well-known instruments.",
        "- Return estimates are total (cumulative, NOT annualized) price returns in percent from today's price, for 1, 5 and 10 years: a base case plus a realistic low (bear) and high (bull). low <= base <= high, and low >= -100.",
        "- Calibrate them: broad world equity has historically compounded about 6-9 % a year (5-year base roughly +35 to +55 %, 10-year roughly +80 to +130 %). Single stocks and crypto need much wider ranges. Do not promise outsized returns.",
        "- `removed` lists current positions you close today, each with the fact that broke its thesis. Use an empty list when nothing is closed.",
        "- In `manager_styles`, name the 1-3 investors whose approach most shaped today's portfolio.",
        "- `confidence` is how sure you are of the overall 5-year positioning.",
        f"- Write summary, name, thesis, change_reason and reasons in {output_language}. Keep tickers unchanged.",
        "- `summary`: 2-3 sentences on the portfolio's core 5-year view, and what changed today if anything.",
        "",
    ]

    if previous is None or not previous.positions:
        lines += [
            "--- CURRENT PORTFOLIO ---",
            "  (empty: this is the first review. Build the initial portfolio; every position has status `new`.)",
        ]
    else:
        lines.append(f"--- CURRENT PORTFOLIO (last reviewed {previous.reviewed_on.isoformat()}) ---")
        for position in previous.positions:
            lines.append(_format_position_for_prompt(position, current_prices.get(position.ticker)))

    if previous is not None and previous.reviews:
        lines += ["", "--- RECENT REVIEWS (oldest first) ---"]
        for review in previous.reviews[-_PROMPT_REVIEWS:]:
            change_text = "; ".join(_format_change_for_prompt(change) for change in review.changes) or "no changes"
            lines.append(f"  {review.reviewed_on.isoformat()}: {review.summary} | {change_text}")

    if previous is not None and previous.closed:
        lines += ["", "--- RECENTLY CLOSED ---"]
        for closed in previous.closed[-_PROMPT_CLOSED:]:
            result = _format_percent(closed.result_percent)
            lines.append(
                f"  {closed.action} {closed.ticker}: {closed.first_recommended.isoformat()} -> "
                f"{closed.closed_on.isoformat()} ({result}). Reason: {closed.reason}"
            )

    lines += ["", "--- MARKET SNAPSHOT ---", *format_index_lines(inputs.indexes)]
    lines += ["", "--- BTC/ETH TREND ---", *format_crypto_trend_lines(inputs.context.crypto_trends)]

    lines += ["", "--- TODAY'S CURATED NEWS ---"]
    if inputs.overview:
        lines.append(f"  Overview: {inputs.overview}")
    lines += [f"  - {item.title} ({item.source})" for item in inputs.headlines] or ["  (none)"]

    lookback = [
        *inputs.context.macro_lookback,
        *inputs.context.stock_lookback,
        *inputs.context.crypto_lookback,
    ]
    lines += ["", "--- 7-DAY NEWS LOOKBACK ---"]
    lines += [f"  - {item.title} ({item.source})" for item in lookback] or ["  (none)"]
    return "\n".join(lines)


def _format_position_for_prompt(position: PortfolioPosition, current_price: float | None) -> str:
    entry = "n/a" if position.entry_price is None else f"{position.entry_price:,.2f}"
    now = "n/a" if current_price is None else f"{current_price:,.2f}"
    since = _format_percent(
        None
        if position.entry_price in (None, 0) or current_price is None
        else (current_price - position.entry_price) / position.entry_price * 100
    )
    estimates = ", ".join(
        f"{horizon} {_format_range(position.returns[horizon])}" for horizon in HORIZONS if horizon in position.returns
    )
    return (
        f"  - {position.action} {position.ticker} ({position.name}): since {position.first_recommended.isoformat()} "
        f"at {entry}, now {now} ({since}). Thesis: {position.thesis} Estimates: {estimates}."
    )


def _format_change_for_prompt(change: PortfolioChange) -> str:
    if change.kind == "added":
        return f"added {change.action} {change.ticker} ({change.reason})"
    if change.kind == "removed":
        return f"closed {change.ticker} ({change.reason})"
    if change.kind == "action_changed":
        return f"{change.ticker} {change.previous_action} -> {change.action} ({change.reason})"
    return f"updated {change.ticker} ({change.reason})"


def _format_percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:+.1f}%"


def _format_range(estimate: ReturnEstimate) -> str:
    return f"{estimate.base:+.0f}% ({estimate.low:+.0f}..{estimate.high:+.0f})"


def build_review_schema() -> dict[str, Any]:
    estimate = {
        "type": "object",
        "properties": {
            "base": {"type": "number", "description": "Base-case total return in percent."},
            "low": {"type": "number", "description": "Bear-case total return in percent (>= -100)."},
            "high": {"type": "number", "description": "Bull-case total return in percent."},
        },
        "required": ["base", "low", "high"],
        "additionalProperties": False,
    }
    position = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(VALID_ACTIONS)},
            "ticker": {"type": "string", "description": "Yahoo Finance symbol."},
            "name": {"type": "string", "description": "Short instrument name, at most 3 words, no parentheses."},
            "thesis": {"type": "string", "description": "1-2 sentence 5-year thesis."},
            "status": {"type": "string", "enum": list(VALID_STATUSES)},
            "change_reason": {
                "type": "string",
                "description": "The new fact behind a `new` or `changed` position; empty for `held`.",
            },
            "returns": {
                "type": "object",
                "properties": {horizon: estimate for horizon in HORIZONS},
                "required": list(HORIZONS),
                "additionalProperties": False,
            },
        },
        "required": ["action", "ticker", "name", "thesis", "status", "change_reason", "returns"],
        "additionalProperties": False,
    }
    removed = {
        "type": "object",
        "properties": {
            "ticker": {"type": "string"},
            "reason": {"type": "string", "description": "The fact that broke the thesis."},
        },
        "required": ["ticker", "reason"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "manager_styles": {
                "type": "array",
                "items": {"type": "string", "enum": list(MANAGER_STYLES)},
                "minItems": 1,
                "maxItems": 3,
            },
            "confidence": {"type": "string", "enum": list(VALID_CONFIDENCE)},
            "positions": {"type": "array", "items": position, "minItems": MIN_POSITIONS, "maxItems": MAX_POSITIONS},
            "removed": {"type": "array", "items": removed},
        },
        "required": ["summary", "manager_styles", "confidence", "positions", "removed"],
        "additionalProperties": False,
    }


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _ParsedPosition:
    action: str
    ticker: str
    name: str
    thesis: str
    status: str
    change_reason: str
    returns: dict[str, ReturnEstimate] | None


async def merge_review(
    previous: Portfolio | None,
    payload: Any,
    *,
    today: date,
    fetch_prices: PriceFetcher,
    current_prices: dict[str, float | None],
) -> Portfolio:
    """Apply a review to the stored portfolio, keeping each pick's track record.

    Held picks keep their first-recommended date and entry price. An action
    change closes the old pick and opens a new one, so each track record
    measures one call. A position the model silently left out is carried over:
    only an explicit `removed` entry closes a pick.
    """
    if not isinstance(payload, dict):
        raise ValueError("Portfolio review must be a JSON object.")

    summary = _required_text(payload.get("summary"), "summary")
    manager_styles = [style for style in payload.get("manager_styles") or [] if style in MANAGER_STYLES][:3]
    if not manager_styles:
        raise ValueError("manager_styles must name at least one known manager.")
    confidence = payload.get("confidence")
    if confidence not in VALID_CONFIDENCE:
        raise ValueError(f"confidence must be one of {VALID_CONFIDENCE}.")

    raw_positions = payload.get("positions")
    if not isinstance(raw_positions, list) or not raw_positions:
        raise ValueError("positions must be a non-empty list.")
    if len(raw_positions) > _MAX_PARSED_POSITIONS:
        raise ValueError(f"Too many positions ({len(raw_positions)}).")

    parsed: list[_ParsedPosition] = []
    seen: set[str] = set()
    for raw in raw_positions:
        position = _parse_position(raw)
        if position.ticker in seen:
            LOGGER.warning("Portfolio review listed %s twice; keeping the first.", position.ticker)
            continue
        seen.add(position.ticker)
        parsed.append(position)

    open_positions = {position.ticker: position for position in previous.positions} if previous else {}
    removals: dict[str, str] = {}
    for raw in payload.get("removed") or []:
        if not isinstance(raw, dict):
            continue
        ticker = _normalize_ticker(raw.get("ticker"))
        reason = raw.get("reason") if isinstance(raw.get("reason"), str) else ""
        if ticker not in open_positions:
            continue
        if ticker in seen:
            LOGGER.warning("Portfolio review both kept and removed %s; keeping it.", ticker)
            continue
        removals[ticker] = reason.strip()

    new_tickers = [
        position.ticker
        for position in parsed
        if position.ticker not in open_positions or open_positions[position.ticker].action != position.action
    ]
    new_prices = {**current_prices, **await _safe_fetch_prices(fetch_prices, [t for t in new_tickers if t not in current_prices])}

    positions: list[PortfolioPosition] = []
    closed: list[ClosedPosition] = []
    changes: list[PortfolioChange] = []

    for item in parsed:
        old = open_positions.get(item.ticker)
        if old is not None and old.action == item.action:
            returns = item.returns
            if returns is None:
                LOGGER.warning("Invalid estimates for held %s; keeping the previous ones.", item.ticker)
                returns = old.returns
            last_changed, change_reason = old.last_changed, old.change_reason
            if item.status == "changed" and item.change_reason:
                last_changed, change_reason = today, item.change_reason
                changes.append(PortfolioChange("updated", item.ticker, item.action, item.change_reason))
            entry_price = old.entry_price if old.entry_price is not None else current_prices.get(item.ticker)
            positions.append(
                PortfolioPosition(
                    action=item.action,
                    ticker=item.ticker,
                    name=item.name or old.name,
                    thesis=item.thesis,
                    first_recommended=old.first_recommended,
                    entry_price=entry_price,
                    returns=returns,
                    last_changed=last_changed,
                    change_reason=change_reason,
                )
            )
            continue

        price = new_prices.get(item.ticker)
        if price is None:
            LOGGER.warning("Dropping %s from the portfolio review: no Yahoo quote.", item.ticker)
            if old is not None:  # an action change on an unquotable held pick: keep the old call
                positions.append(old)
            continue
        if item.returns is None:
            LOGGER.warning("Dropping %s from the portfolio review: invalid estimates.", item.ticker)
            if old is not None:
                positions.append(old)
            continue

        reason = item.change_reason or item.thesis
        if old is not None:
            closed.append(_close(old, today=today, exit_price=price, reason=reason))
            changes.append(PortfolioChange("action_changed", item.ticker, item.action, reason, old.action))
        else:
            changes.append(PortfolioChange("added", item.ticker, item.action, reason))
        positions.append(
            PortfolioPosition(
                action=item.action,
                ticker=item.ticker,
                name=item.name,
                thesis=item.thesis,
                first_recommended=today,
                entry_price=price,
                returns=item.returns,
                last_changed=today,
                change_reason=reason,
            )
        )

    kept = {position.ticker for position in positions}
    for ticker, old in open_positions.items():
        if ticker in kept:
            continue
        if ticker in removals:
            reason = removals[ticker]
            closed.append(_close(old, today=today, exit_price=current_prices.get(ticker), reason=reason))
            changes.append(PortfolioChange("removed", ticker, old.action, reason))
        else:
            LOGGER.warning("Portfolio review omitted %s without removing it; carrying it over.", ticker)
            positions.append(old)

    if not positions:
        raise ValueError("Portfolio review left no valid positions.")

    previous_closed = previous.closed if previous else []
    previous_reviews = previous.reviews if previous else []
    return Portfolio(
        reviewed_on=today,
        summary=summary,
        manager_styles=manager_styles,
        confidence=confidence,
        positions=positions,
        closed=[*previous_closed, *closed][-_MAX_CLOSED:],
        reviews=[*previous_reviews, PortfolioReview(today, summary, changes)][-_MAX_REVIEWS:],
    )


def _parse_position(raw: Any) -> _ParsedPosition:
    if not isinstance(raw, dict):
        raise ValueError("Each position must be an object.")
    action = raw.get("action")
    if action not in VALID_ACTIONS:
        raise ValueError(f"Position action must be one of {VALID_ACTIONS}.")
    ticker = _normalize_ticker(raw.get("ticker"))
    if not ticker:
        raise ValueError("Each position needs a ticker.")
    status = raw.get("status")
    if status not in VALID_STATUSES:
        raise ValueError(f"Position status must be one of {VALID_STATUSES}.")
    change_reason = raw.get("change_reason")
    return _ParsedPosition(
        action=action,
        ticker=ticker,
        name=raw.get("name").strip() if isinstance(raw.get("name"), str) else "",
        thesis=_required_text(raw.get("thesis"), f"{ticker} thesis"),
        status=status,
        change_reason=change_reason.strip() if isinstance(change_reason, str) else "",
        returns=_parse_returns(raw.get("returns")),
    )


def _parse_returns(raw: Any) -> dict[str, ReturnEstimate] | None:
    """Return the estimates, or None when any horizon is missing or implausible."""
    if not isinstance(raw, dict):
        return None
    estimates: dict[str, ReturnEstimate] = {}
    for horizon in HORIZONS:
        value = raw.get(horizon)
        if not isinstance(value, dict):
            return None
        try:
            base, low, high = (float(value[key]) for key in ("base", "low", "high"))
        except (KeyError, TypeError, ValueError):
            return None
        if not (_RETURN_FLOOR <= low <= base <= high <= _RETURN_CEILING):
            return None
        estimates[horizon] = ReturnEstimate(base=base, low=low, high=high)
    return estimates


def _required_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string.")
    return value.strip()


def _normalize_ticker(value: Any) -> str:
    return value.strip().upper() if isinstance(value, str) else ""


def _close(position: PortfolioPosition, *, today: date, exit_price: float | None, reason: str) -> ClosedPosition:
    return ClosedPosition(
        action=position.action,
        ticker=position.ticker,
        name=position.name,
        first_recommended=position.first_recommended,
        entry_price=position.entry_price,
        closed_on=today,
        exit_price=exit_price,
        reason=reason,
    )


async def _safe_fetch_prices(fetch_prices: PriceFetcher, tickers: list[str]) -> dict[str, float | None]:
    if not tickers:
        return {}
    try:
        return await fetch_prices(tickers)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Portfolio price fetch failed: %s", exc)
        return {}


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def load_portfolio(path: Path) -> Portfolio | None:
    if not path.exists():
        return None
    try:
        return _portfolio_from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        LOGGER.warning("Could not read portfolio state %s: %s", path, exc)
        return None


def save_portfolio(path: Path, portfolio: Portfolio) -> None:
    atomic_write_json(path, _portfolio_to_dict(portfolio))


def _portfolio_to_dict(portfolio: Portfolio) -> dict[str, Any]:
    return {
        "version": 1,
        "reviewed_on": portfolio.reviewed_on.isoformat(),
        "summary": portfolio.summary,
        "manager_styles": portfolio.manager_styles,
        "confidence": portfolio.confidence,
        "positions": [
            {
                "action": p.action,
                "ticker": p.ticker,
                "name": p.name,
                "thesis": p.thesis,
                "first_recommended": p.first_recommended.isoformat(),
                "entry_price": p.entry_price,
                "returns": {h: {"base": e.base, "low": e.low, "high": e.high} for h, e in p.returns.items()},
                "last_changed": p.last_changed.isoformat(),
                "change_reason": p.change_reason,
            }
            for p in portfolio.positions
        ],
        "closed": [
            {
                "action": c.action,
                "ticker": c.ticker,
                "name": c.name,
                "first_recommended": c.first_recommended.isoformat(),
                "entry_price": c.entry_price,
                "closed_on": c.closed_on.isoformat(),
                "exit_price": c.exit_price,
                "reason": c.reason,
            }
            for c in portfolio.closed
        ],
        "reviews": [
            {
                "reviewed_on": r.reviewed_on.isoformat(),
                "summary": r.summary,
                "changes": [
                    {
                        "kind": ch.kind,
                        "ticker": ch.ticker,
                        "action": ch.action,
                        "reason": ch.reason,
                        "previous_action": ch.previous_action,
                    }
                    for ch in r.changes
                ],
            }
            for r in portfolio.reviews
        ],
    }


def _portfolio_from_dict(data: dict[str, Any]) -> Portfolio:
    return Portfolio(
        reviewed_on=date.fromisoformat(data["reviewed_on"]),
        summary=data["summary"],
        manager_styles=list(data["manager_styles"]),
        confidence=data["confidence"],
        positions=[
            PortfolioPosition(
                action=p["action"],
                ticker=p["ticker"],
                name=p["name"],
                thesis=p["thesis"],
                first_recommended=date.fromisoformat(p["first_recommended"]),
                entry_price=p.get("entry_price"),
                returns={h: ReturnEstimate(**e) for h, e in p["returns"].items()},
                last_changed=date.fromisoformat(p["last_changed"]),
                change_reason=p.get("change_reason", ""),
            )
            for p in data["positions"]
        ],
        closed=[
            ClosedPosition(
                action=c["action"],
                ticker=c["ticker"],
                name=c["name"],
                first_recommended=date.fromisoformat(c["first_recommended"]),
                entry_price=c.get("entry_price"),
                closed_on=date.fromisoformat(c["closed_on"]),
                exit_price=c.get("exit_price"),
                reason=c.get("reason", ""),
            )
            for c in data.get("closed", [])
        ],
        reviews=[
            PortfolioReview(
                reviewed_on=date.fromisoformat(r["reviewed_on"]),
                summary=r["summary"],
                changes=[PortfolioChange(**ch) for ch in r.get("changes", [])],
            )
            for r in data.get("reviews", [])
        ],
    )
