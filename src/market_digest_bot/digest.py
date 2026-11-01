from __future__ import annotations

import re
from datetime import date

from .models import DigestData, IndexSnapshot, Mover, NewsItem, Portfolio, PortfolioChange, ReturnEstimate

LABELS = {
    "en": {
        "overview": "Overview",
        "macro": "Macro / Economics",
        "stock": "Stock News",
        "crypto": "Crypto News",
        "indexes": "Indexes",
        "gainers": "Top Gainers",
        "losers": "Top Losers",
        "recommendation": "Recommendation (5-year horizon)",
        "reviewed": "reviewed",
        "action_buy": "Buy",
        "action_reduce": "Reduce",
        "action_avoid": "Avoid",
        "since": "since",
        "horizon_y1": "1Y",
        "horizon_y5": "5Y",
        "horizon_y10": "10Y",
        "changes": "Changes",
        "closed": "Closed",
        "notes": "Data Source Notes",
        "no_macro": "No macro items were returned for today.",
        "no_stock": "No stock news was returned.",
    },
    "sk": {
        "overview": "Preh\u013ead",
        "macro": "Makro / Ekonomika",
        "stock": "Akciov\u00e9 spr\u00e1vy",
        "crypto": "Krypto spr\u00e1vy",
        "indexes": "Indexy",
        "gainers": "Najv\u00e4\u010d\u0161ie rasty",
        "losers": "Najv\u00e4\u010d\u0161ie poklesy",
        "recommendation": "Odpor\u00fa\u010danie (5-ro\u010dn\u00fd horizont)",
        "reviewed": "rev\u00edzia",
        "action_buy": "K\u00fapi\u0165",
        "action_reduce": "Zn\u00ed\u017ei\u0165",
        "action_avoid": "Vyhn\u00fa\u0165 sa",
        "since": "od",
        "horizon_y1": "1R",
        "horizon_y5": "5R",
        "horizon_y10": "10R",
        "changes": "Zmeny",
        "closed": "Uzavret\u00e9",
        "notes": "Pozn\u00e1mky k zdrojom",
        "no_macro": "Na dne\u0161ok sa nepodarilo na\u010d\u00edta\u0165 \u017eiadne makro spr\u00e1vy.",
        "no_stock": "Nepodarilo sa na\u010d\u00edta\u0165 \u017eiadne akciov\u00e9 spr\u00e1vy.",
    },
}


def resolve_digest_mode(
    schedule_slot: str | None,
    post_times: list[str],
    weekday: int | None = None,
) -> str:
    if weekday == 6:
        return "full"
    if schedule_slot is None or len(post_times) <= 1:
        return "full"
    sorted_slots = sorted(post_times)
    return "full" if schedule_slot == sorted_slots[0] else "compact"


def build_digest_messages(
    data: DigestData,
    language: str = "en",
    digest_mode: str = "full",
) -> list[str]:
    labels = LABELS["sk"] if language == "sk" else LABELS["en"]
    movers_section = _join_sections(
        _build_movers_section(labels["gainers"], data.gainers),
        _build_movers_section(labels["losers"], data.losers),
    )
    if digest_mode == "compact":
        paragraphs = [
            _build_header(data),
            _build_indexes_section(labels["indexes"], data.indexes),
            movers_section,
        ]
    else:
        paragraphs = [
            _build_header(data),
            _build_overview_section(data.overview, labels["overview"]),
            _build_macro_section(data.macro_summary, data.macro_news, labels["macro"], labels["no_macro"]),
            _build_news_section(data.news, labels["stock"], labels["no_stock"]),
            _build_crypto_section(data.crypto_news, labels["crypto"]),
            _build_indexes_section(labels["indexes"], data.indexes),
            movers_section,
            _build_recommendation_section(data.recommendation, labels, today=data.target_date),
            _build_error_section(data.errors, labels["notes"]),
        ]

    return _chunk_for_discord([item for item in paragraphs if item])


def _build_header(data: DigestData) -> str:
    return f"**[{data.target_date.strftime('%d-%m-%Y')}]**"


def _build_overview_section(overview: str | None, title: str) -> str:
    if not overview:
        return ""
    return f"**{title}**\n{overview}"


def _build_macro_section(
    macro_summary: str | None,
    macro_news: list[NewsItem],
    title: str,
    empty_message: str,
) -> str:
    if macro_summary:
        return f"**{title}**\n{macro_summary}"
    if not macro_news:
        return f"**{title}**\n- {empty_message}"

    # No AI summary (fallback mode): a couple of headlines stand in for it.
    lines = [f"**{title}**"]
    for item in macro_news[:2]:
        lines.append(f"- {_format_news_line(item)}")

    return "\n".join(lines)


def _build_news_section(
    news: list[NewsItem],
    title: str,
    empty_message: str,
) -> str:
    if not news:
        return f"**{title}**\n- {empty_message}"

    lines = [f"**{title}**"]
    for item in news[:4]:
        lines.append(f"- {_format_news_line(item)}")
    return "\n".join(lines)


def _build_crypto_section(crypto_news: list[NewsItem], title: str) -> str:
    if not crypto_news:
        return ""

    lines = [f"**{title}**"]
    for item in crypto_news[:3]:
        lines.append(f"- {_format_news_line(item)}")
    return "\n".join(lines)


def _build_movers_section(title: str, movers: list[Mover]) -> str:
    if not movers:
        return ""

    lines = [f"**{title}**"]
    for item in movers[:5]:
        percent_text = "n/a" if item.change_percent is None else f"**{item.change_percent:+.2f}%**"
        detail = percent_text
        if item.price is not None:
            detail = f"{detail} | ${item.price:,.2f}"
        lines.append(f"- `{item.symbol}` *{item.name}*: {detail}")
    return "\n".join(lines)


def _build_indexes_section(title: str, indexes: list[IndexSnapshot]) -> str:
    if not indexes:
        return ""

    lines = [f"**{title}**"]
    for item in indexes:
        detail = "n/a" if item.change_percent is None else f"**{item.change_percent:+.2f}%**"
        if item.value is not None:
            detail = f"{detail} | {item.value:,.2f}"
        lines.append(f"- *{item.label}*: {detail}")
    return "\n".join(lines)


def _build_error_section(errors: list[str], title: str) -> str:
    if not errors:
        return ""

    lines = [f"**{title}**"]
    for item in errors[:4]:
        lines.append(f"- {item}")
    return "\n".join(lines)


_ACTION_LABEL_MAP = {
    "Buy": "action_buy",
    "Reduce": "action_reduce",
    "Avoid": "action_avoid",
}
_RECENT_CLOSED_SHOWN = 3
_PARENTHETICAL_RE = re.compile(r"\s*\([^)]*\)")


def _build_recommendation_section(portfolio: Portfolio | None, labels: dict[str, str], *, today: date) -> str:
    # One line per pick: action, ticker, name and base-case returns. The summary,
    # thesis, ranges and confidence stay in the state file and the chat context.
    if portfolio is None or not portfolio.positions:
        return ""

    lines = [f"**{labels['recommendation']}** \u00b7 {labels['reviewed']} {_format_day(portfolio.reviewed_on)}"]
    for position in portfolio.positions:
        line = f"- **{_action_label(position.action, labels)}** `{position.ticker}`"
        name = _PARENTHETICAL_RE.sub("", position.name).strip()
        if name:
            line += f" *{name}*"
        estimates = ", ".join(
            f"{labels[f'horizon_{horizon}']} {position.returns[horizon].base:+.0f}%"
            for horizon in ("y1", "y5", "y10")
            if horizon in position.returns
        )
        line += f" \u00b7 {estimates}"
        # On the day a pick is added its result is always ~0%.
        if position.first_recommended < today:
            since = _format_signed_percent(position.change_since_entry_percent, decimals=1)
            line += f" \u00b7 {labels['since']} {_format_day(position.first_recommended)}: **{since}**"
        lines.append(line)

    # The first review only adds every pick, which the list above already shows.
    if portfolio.reviewed_on == today and len(portfolio.reviews) > 1:
        changes = portfolio.latest_changes()
        if changes:
            rendered = "; ".join(_format_change(change, labels) for change in changes)
            lines.append(f"{labels['changes']}: {rendered}")

    if portfolio.closed:
        recent = portfolio.closed[-_RECENT_CLOSED_SHOWN:]
        rendered = "; ".join(
            f"`{closed.ticker}` {_action_label(closed.action, labels)} "
            f"{_format_day(closed.first_recommended)}\u2013{_format_day(closed.closed_on)}: "
            f"{_format_signed_percent(closed.result_percent, decimals=1)}"
            for closed in reversed(recent)
        )
        lines.append(f"{labels['closed']}: {rendered}")

    return "\n".join(lines)


def _action_label(action: str, labels: dict[str, str]) -> str:
    key = _ACTION_LABEL_MAP.get(action)
    return labels.get(key, action) if key else action


def _format_change(change: PortfolioChange, labels: dict[str, str]) -> str:
    action = _action_label(change.action, labels)
    if change.kind == "added":
        return f"+ **{action}** `{change.ticker}` - {change.reason}"
    if change.kind == "removed":
        return f"\u2212 `{change.ticker}` - {change.reason}"
    if change.kind == "action_changed":
        previous = _action_label(change.previous_action or "", labels)
        return f"`{change.ticker}` {previous} \u2192 **{action}** - {change.reason}"
    return f"`{change.ticker}` - {change.reason}"


def _format_day(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def _format_signed_percent(value: float | None, *, decimals: int) -> str:
    if value is None:
        return "n/a"
    # Adding 0.0 turns a rounded -0.0 into 0.0, so a flat pick never shows "-0.0%".
    return f"{round(value, decimals) + 0.0:+.{decimals}f}%"


def _format_estimate(estimate: ReturnEstimate) -> str:
    return f"{estimate.base:+.0f}% ({estimate.low:+.0f}\u2026{estimate.high:+.0f})"


def _join_sections(*sections: str) -> str:
    return "\n\n".join(section for section in sections if section)


def _format_news_line(item: NewsItem) -> str:
    symbol_prefix = f"`{item.symbol}` " if item.symbol else ""
    return f"{symbol_prefix}{item.title}"


def _chunk_for_discord(paragraphs: list[str], limit: int = 1900) -> list[str]:
    chunks: list[str] = []
    current = ""

    for paragraph in paragraphs:
        block = paragraph.strip()
        if not block:
            continue

        candidate = block if not current else f"{current}\n\n{block}"
        if len(candidate) <= limit:
            current = candidate
            continue

        if current:
            chunks.append(current)
            current = ""

        if len(block) <= limit:
            current = block
            continue

        lines = block.splitlines()
        partial = ""
        for line in lines:
            candidate = line if not partial else f"{partial}\n{line}"
            if len(candidate) <= limit:
                partial = candidate
                continue

            if partial:
                chunks.append(partial)
            partial = line

        if partial:
            current = partial

    if current:
        chunks.append(current)

    return chunks


# ---------------------------------------------------------------------------
# Plain-text rendering for model context
#
# These are deliberately not Discord-formatted. They feed the chat and proactive
# prompts, which previously received no market data at all: `digest_text` was
# hardcoded to None at every call site, so the bot wrote finance opinions with
# nothing but chat history and model priors to go on.
# ---------------------------------------------------------------------------


def format_index_lines(indexes: list[IndexSnapshot], *, empty: str = "  (none available)") -> list[str]:
    if not indexes:
        return [empty]
    lines = []
    for idx in indexes:
        val = f"{idx.value:,.2f}" if idx.value is not None else "N/A"
        chg = f"{idx.change_percent:+.2f}%" if idx.change_percent is not None else "N/A"
        lines.append(f"  {idx.label} ({idx.symbol}): {val} ({chg})")
    return lines


def format_mover_lines(movers: list[Mover], *, empty: str = "  (none)") -> list[str]:
    if not movers:
        return [empty]
    lines = []
    for mover in movers:
        chg = f"{mover.change_percent:+.2f}%" if mover.change_percent is not None else "N/A"
        lines.append(f"  {mover.symbol} ({mover.name}): {chg}")
    return lines


def format_crypto_trend_lines(trends, *, empty: str = "  (no BTC/ETH trend data available)") -> list[str]:
    if not trends:
        return [empty]
    lines = []
    for trend in trends:
        price = f"{trend.current_price:,.2f}" if trend.current_price is not None else "N/A"
        chg_7d = f"{trend.change_7d_percent:+.2f}%" if trend.change_7d_percent is not None else "N/A"
        chg_30d = f"{trend.change_30d_percent:+.2f}%" if trend.change_30d_percent is not None else "N/A"
        lines.append(f"  {trend.label} ({trend.symbol}): price {price}, 7d {chg_7d}, 30d {chg_30d}")
    return lines


def _headline_lines(items: list[NewsItem]) -> list[str]:
    return [f"  - {item.title} ({item.source})" for item in items]


def format_model_context(digest: DigestData, *, timezone_key: str) -> str:
    """Render a digest as a plain-text grounding block for the chat/proactive prompt.

    The timestamp is explicit so the model can say the data is stale instead of
    presenting an hours-old snapshot as live.
    """
    stamp = digest.generated_at.strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"--- MARKET DATA (as of {stamp}; bot timezone {timezone_key}) ---",
        "Use only these figures when stating numbers. Do not invent others.",
        "",
        "[Indexes]",
        *format_index_lines(digest.indexes),
        "",
        "[Top gainers]",
        *format_mover_lines(digest.gainers),
        "",
        "[Top losers]",
        *format_mover_lines(digest.losers),
    ]

    if digest.overview:
        lines += ["", "[Today's overview]", f"  {digest.overview}"]
    if digest.macro_summary:
        lines += ["", "[Macro summary]", f"  {digest.macro_summary}"]

    for label, items in (
        ("Macro headlines", digest.macro_news),
        ("Stock headlines", digest.news),
        ("Crypto headlines", digest.crypto_news),
    ):
        if items:
            lines += ["", f"[{label}]", *_headline_lines(items)]

    if digest.recommendation is not None and digest.recommendation.positions:
        portfolio = digest.recommendation
        lines += [
            "",
            f"[Bot's standing portfolio, 5-year horizon, reviewed {portfolio.reviewed_on.isoformat()}]",
            f"  {portfolio.summary} (confidence: {portfolio.confidence})",
        ]
        for position in portfolio.positions:
            since = _format_signed_percent(position.change_since_entry_percent, decimals=1)
            estimates = ", ".join(
                f"{horizon} {_format_estimate(estimate)}" for horizon, estimate in position.returns.items()
            )
            lines.append(
                f"  - {position.action} {position.ticker} ({position.name}) since "
                f"{position.first_recommended.isoformat()}, {since}: {position.thesis} "
                f"Est. total return {estimates}."
            )

    lines.append("--- END MARKET DATA ---")
    return "\n".join(lines)
