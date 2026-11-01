"""Discord message builders for the F1 feature (Slovak output)."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from .models import (
    ConstructorStanding,
    DriverStanding,
    NewsItem,
    PracticeResult,
    RaceWeekend,
    SessionResult,
)

SESSION_SK: dict[str, str] = {
    "fp1": "1. tréning",
    "fp2": "2. tréning",
    "fp3": "3. tréning",
    "sq": "Šprintová kvalifikácia",
    "sprint": "Šprint",
    "quali": "Kvalifikácia",
    "race": "Preteky",
}

SESSION_SHORT_SK: dict[str, str] = {
    "fp1": "FP1",
    "fp2": "FP2",
    "fp3": "FP3",
    "sq": "SQ",
    "sprint": "Šprint",
    "quali": "Kvalifikácia",
    "race": "Preteky",
}

WEEKDAY_SK = ("Pon", "Uto", "Str", "Štv", "Pia", "Sob", "Ned")

MAX_MSG = 1900  # stay under Discord's 2000 limit


def build_weekly_preview(
    *,
    weekend: RaceWeekend,
    news_items: list[NewsItem],
    drivers: list[DriverStanding],
    constructors: list[ConstructorStanding],
    display_tz: ZoneInfo,
) -> str:
    lines: list[str] = []
    title_country = weekend.country or weekend.locality or "?"
    lines.append(f"**🏁 F1 — {weekend.race_name} ({title_country}) — víkendový prehľad**")

    if news_items:
        lines.append("")
        lines.append("**Prelomové správy:**")
        for item in news_items[:6]:
            bullet = f"• {item.title}"
            if item.source:
                bullet += f"  _({item.source})_"
            lines.append(_cap(bullet, 200))

    if drivers:
        lines.append("")
        lines.append("**Poradie jazdcov:**")
        lines.append(_fmt_drivers_table(drivers[:10]))
    if constructors:
        lines.append("")
        lines.append("**Poradie tímov:**")
        lines.append(_fmt_constructors_table(constructors[:10]))

    schedule_text = _fmt_weekend_schedule(weekend, display_tz)
    if schedule_text:
        lines.append("")
        lines.append("**Program víkendu (Európsky čas):**")
        lines.append(schedule_text)

    return _cap_total("\n".join(lines), MAX_MSG)


def build_session_summary_practice(
    *,
    weekend: RaceWeekend,
    session_key: str,
    results: list[PracticeResult],
) -> str:
    header = f"**{SESSION_SHORT_SK.get(session_key, session_key.upper())} — {weekend.race_name} — top 10**"
    if not results:
        return header + "\n_(výsledky momentálne nedostupné)_"
    body = _fmt_practice_results(results[:10])
    return header + "\n" + body


def build_session_summary_classification(
    *,
    weekend: RaceWeekend,
    session_key: str,
    results: list[SessionResult],
) -> str:
    header = f"**{SESSION_SHORT_SK.get(session_key, session_key.upper())} — {weekend.race_name} — top 10**"
    if not results:
        return header + "\n_(výsledky momentálne nedostupné)_"
    if session_key == "quali":
        body = _fmt_quali_results(results[:10])
    else:
        body = _fmt_classification_results(results[:10])
    return header + "\n" + body


def build_pre_quali_news(
    *,
    weekend: RaceWeekend,
    session_key: str,
    news_items: list[NewsItem],
) -> str:
    session_label = SESSION_SK.get(session_key, "Kvalifikácia")
    header = f"**⚠️ Pred kvalifikáciou — {weekend.race_name}** ({session_label} o hodinu)"
    if not news_items:
        return header + "\n_Žiadne prelomové správy. Všetko pokojné v paddocku._"
    lines = [header, ""]
    for item in news_items[:6]:
        bullet = f"• {item.title}"
        if item.source:
            bullet += f"  _({item.source})_"
        lines.append(_cap(bullet, 200))
    return _cap_total("\n".join(lines), MAX_MSG)


def build_post_race_standings(
    *,
    weekend: RaceWeekend,
    drivers: list[DriverStanding],
    constructors: list[ConstructorStanding],
) -> str:
    lines: list[str] = [
        f"**📊 Aktualizované poradie po {weekend.race_name}**",
        "",
        "**Poradie jazdcov:**",
        _fmt_drivers_table(drivers[:10]),
        "",
        "**Poradie tímov:**",
        _fmt_constructors_table(constructors[:10]),
    ]
    return _cap_total("\n".join(lines), MAX_MSG)


# ---- table formatting ----

def _fmt_drivers_table(drivers: list[DriverStanding]) -> str:
    if not drivers:
        return "_(žiadne dáta)_"
    name_w = max((len(d.driver_name) for d in drivers), default=10)
    name_w = min(name_w, 20)
    team_w = max((len(d.constructor_name) for d in drivers), default=10)
    team_w = min(team_w, 16)
    rows = []
    for d in drivers:
        pos = f"{d.position:>2}"
        code = f"{d.code:<3}"
        name = _trim(d.driver_name, name_w).ljust(name_w)
        team = _trim(d.constructor_name, team_w).ljust(team_w)
        pts = f"{_fmt_points(d.points):>5} b."
        rows.append(f"{pos}. {code}  {name}  {team}  {pts}")
    return "```\n" + "\n".join(rows) + "\n```"


def _fmt_constructors_table(constructors: list[ConstructorStanding]) -> str:
    if not constructors:
        return "_(žiadne dáta)_"
    name_w = max((len(c.constructor_name) for c in constructors), default=10)
    name_w = min(name_w, 22)
    rows = []
    for c in constructors:
        pos = f"{c.position:>2}"
        name = _trim(c.constructor_name, name_w).ljust(name_w)
        pts = f"{_fmt_points(c.points):>5} b."
        rows.append(f"{pos}. {name}  {pts}")
    return "```\n" + "\n".join(rows) + "\n```"


def _fmt_practice_results(results: list[PracticeResult]) -> str:
    rows = []
    for r in results:
        pos = f"{r.position:>2}"
        code = f"{r.code:<3}"
        team = _trim(r.constructor_name, 14).ljust(14)
        best = r.best_lap_text if r.position == 1 else (r.gap_text or r.best_lap_text)
        rows.append(f"{pos}. {code}  {team}  {best}")
    return "```\n" + "\n".join(rows) + "\n```"


def _fmt_classification_results(results: list[SessionResult]) -> str:
    rows = []
    for r in results:
        pos = f"{r.position:>2}" if r.position else " -"
        code = f"{r.code:<3}"
        team = _trim(r.constructor_name, 14).ljust(14)
        time_text = r.time_text or r.best_lap_text or ""
        rows.append(f"{pos}. {code}  {team}  {time_text}")
    return "```\n" + "\n".join(rows) + "\n```"


def _fmt_quali_results(results: list[SessionResult]) -> str:
    rows = []
    for r in results:
        pos = f"{r.position:>2}" if r.position else " -"
        code = f"{r.code:<3}"
        team = _trim(r.constructor_name, 12).ljust(12)
        best = r.q3 or r.q2 or r.q1 or r.best_lap_text or ""
        rows.append(f"{pos}. {code}  {team}  {best}")
    return "```\n" + "\n".join(rows) + "\n```"


def _fmt_weekend_schedule(weekend: RaceWeekend, tz: ZoneInfo) -> str:
    order = ["fp1", "fp2", "fp3", "sq", "sprint", "quali", "race"]
    grouped: dict[str, list[tuple[str, datetime]]] = {}
    for key in order:
        dt = weekend.sessions.get(key)
        if dt is None:
            continue
        local = dt.astimezone(tz)
        day_key = local.strftime("%Y-%m-%d")
        grouped.setdefault(day_key, []).append((key, local))
    if not grouped:
        return ""
    lines = []
    for day in sorted(grouped):
        entries = grouped[day]
        first_local = entries[0][1]
        day_label = f"{WEEKDAY_SK[first_local.weekday()]} {first_local.strftime('%d.%m.')}"
        parts = [
            f"{dt.strftime('%H:%M')} {SESSION_SHORT_SK.get(key, key.upper())}"
            for key, dt in entries
        ]
        lines.append(f"• {day_label}  " + "  |  ".join(parts))
    return "\n".join(lines)


def _fmt_points(value: float) -> str:
    if abs(value - int(value)) < 1e-6:
        return str(int(value))
    return f"{value:.1f}"


def _trim(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    if width <= 1:
        return text[:width]
    return text[: width - 1] + "…"


def _cap(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def _cap_total(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 20] + "\n…(skrátené)"
