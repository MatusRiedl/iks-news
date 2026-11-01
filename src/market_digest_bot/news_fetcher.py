from __future__ import annotations

import asyncio
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote

import httpx

from . import ai_processor, direct_feeds, portfolio
from .models import CryptoTrendSnapshot, DigestData, IndexSnapshot, Mover, NewsItem, Portfolio, RecommendationContext

LOGGER = logging.getLogger("market_digest_bot")

GOOGLE_NEWS_BASE = "https://news.google.com/rss/search"
YAHOO_SCREENER_BASE = "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved"
YAHOO_CHART_BASE = "https://query1.finance.yahoo.com/v8/finance/chart"
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
}
CATEGORY_LIMITS = {
    "macro": 4,
    "stock": 4,
    "crypto": 3,
}
# A strict same-calendar-day window is fine for a normal 15:35/21:55 run, but
# right after local midnight it leaves only minutes of possible content, so a
# manual /news_now can come back with nothing. A one-day buffer fixes that
# without changing normal-hours behavior: _freshness_score already ranks
# today's items above yesterday's, so the buffer day only ever matters when
# today's pool is empty or thin.
DIGEST_FRESHNESS_BUFFER_DAYS = 2
RECOMMENDATION_LOOKBACK_DAYS = 7
RECOMMENDATION_LOOKBACK_LIMITS = {
    "macro": 2,
    "stock": 2,
    "crypto": 2,
}

PREFERRED_MACRO_SOURCES = {
    "Reuters",
    "AP News",
    "Bloomberg",
    "CNBC",
    "ECB",
    "European Central Bank",
    "Yahoo Finance",
    "MarketWatch",
    "Fortune",
    "Barron's",
    "Financial Times",
    "The Wall Street Journal",
}

PREFERRED_STOCK_SOURCES = {
    "Reuters",
    "AP News",
    "Bloomberg",
    "CNBC",
    "Yahoo Finance",
    "MarketWatch",
    "Barron's",
    "The Wall Street Journal",
    "Investor's Business Daily",
    "The Motley Fool",
}

PREFERRED_CRYPTO_SOURCES = {
    "CoinDesk",
    "Cointelegraph",
    "Decrypt",
    "The Block",
    "Forbes",
    "Yahoo Finance",
    "Reuters",
}

HARD_NEWS_REQUIRED_KEYWORDS = {
    "macro": (
        "inflation",
        "fed",
        "federal reserve",
        "interest rate",
        "rates",
        "treasury",
        "yield",
        "economy",
        "gdp",
        "unemployment",
        "payroll",
        "jobs report",
        "jobs data",
        "cpi",
        "pce",
        "oil",
        "crude",
        "opec",
        "tariff",
        "trade war",
        "trade talks",
        "consumer confidence",
        "consumer spending",
        "budget deficit",
        "fiscal",
        "recession",
        "central bank",
        "ecb",
        "european central bank",
        "eurozone",
        "euro area",
        "pmi",
        "hicp",
        "bond yield",
        "middle east",
        "hormuz",
        "sanction",
        "geopolitical",
    ),
    "stock": (
        "earnings",
        "guidance",
        "revenue",
        "profit",
        "results",
        "forecast",
        "outlook",
        "merger",
        "acquisition",
        "ipo",
        "bankruptcy",
        "layoff",
        "sec",
        "investigation",
        "lawsuit",
        "shares",
        "share price",
        "dividend",
        "buyback",
        "bid",
        "upgraded",
        "downgraded",
        "production",
        "factory",
        "plant",
        "sales",
        "deliveries",
        "orders",
        "contract",
        "trial",
        "drug",
        "recall",
        "antitrust",
    ),
    "crypto": (
        "bitcoin",
        "ethereum",
        "btc",
        "eth",
        "crypto",
        "etf",
        "sec",
        "stablecoin",
        "exchange",
        "token",
        "mining",
        "miner",
        "blockchain",
        "hack",
        "exploit",
        "holdings",
        "treasury",
        "protocol",
    ),
}

HARD_NEWS_BLOCK_PHRASES = {
    "all": (
        "maximize your wealth",
        "tax strateg",
        "how to ",
        "biggest moves",
        "biggest movers",
        "with options",
        "trading another",
        "personal finance",
        "retirement",
        "credit card",
        "mortgage",
        "student loan",
        "savings",
        "budgeting",
        "one of the best times",
    ),
    "stock": (
        "buy this",
        "buy these",
        "sell this",
        "top picks",
        "trading at a discount",
        "could soar",
        "could benefit",
        "may benefit",
        "profit from",
        "tailwinds",
        "screaming buys",
        "price targets suggest",
        "potential gains",
        "overdue for a rally",
        "countertrend move",
        "massive catalyst",
        "wall street may be overlooking",
        "growth stocks",
        "buy right now",
        "worst-performing",
        "research says",
        "nyse insider",
        "all eyes on the s&p 500",
        "best of the bunch",
        "winners and losers of",
        "unpacking q4 earnings",
        "spotting winners",
        "for long-term investors",
        "favorite stock",
        "don't forget this one",
        "looked this gloomy before",
        "vs the rest",
        "the rest of the",
        "market today",
        "(live)",
        "underwhelm",
        "reflecting on",
        "plenty of upside",
        "top analyst calls",
        "earnings call highlights",
        "getting closer to its ending",
        "analysts see them rebounding",
        "time to buy the dip",
        "what's likely to move the market",
        "will get a boost",
        "one possibility",
        "dividend sector",
        "quote & history",
        "earnings call summary",
        "earnings call transcript",
    ),
}

HARD_NEWS_BLOCK_PATTERNS = (
    re.compile(r"\bwatch\b.*\blive\b"),
    re.compile(r"\bmade .* list\b"),
    re.compile(r"^\d+\b.*\bstocks?\b"),
)

HARD_TITLE_BLOCK_PATTERNS = (re.compile(r"\?"),)

LOW_SIGNAL_TITLE_PATTERNS = (
    re.compile(r"^(why|how)\b"),
    re.compile(r"\bhere'?s what\b"),
    re.compile(r"\bhere'?s who\b"),
    re.compile(r"\bwhat to know\b"),
    re.compile(r"\bcould lead to\b"),
    re.compile(r"\bprepare for\b"),
    re.compile(r"\bnears buy point\b"),
    re.compile(r"\bride to the .* rescue\b"),
    re.compile(r"\bstop panicking\b"),
)

MACRO_MARKET_KEYWORDS = (
    "inflation",
    "fed",
    "federal reserve",
    "interest rate",
    "rates",
    "treasury",
    "yield",
    "bond yield",
    "economy",
    "gdp",
    "unemployment",
    "payroll",
    "jobs report",
    "jobs data",
    "cpi",
    "pce",
    "oil",
    "crude",
    "opec",
    "tariff",
    "trade war",
    "trade talks",
    "consumer confidence",
    "consumer spending",
    "budget deficit",
    "fiscal",
    "recession",
    "central bank",
    "ecb",
    "european central bank",
    "eurozone",
    "euro area",
    "pmi",
    "hicp",
    "middle east",
    "hormuz",
    "sanction",
    "geopolitical",
    "real yield",
)

BROAD_MARKET_INDEX_TERMS = (
    "s&p 500",
    "nasdaq",
    "dow",
    "dow jones",
    "wall street",
    "stock market",
    "dow futures",
    "s&p futures",
    "nasdaq futures",
    "futures fall",
    "futures rise",
    "market selloff",
    "market rally",
    "stocks fall",
    "stocks rise",
)

STOCK_COMPANY_EVENT_KEYWORDS = (
    "earnings",
    "guidance",
    "revenue",
    "profit",
    "results",
    "forecast",
    "outlook",
    "dividend",
    "merger",
    "acquisition",
    "ipo",
    "bankruptcy",
    "layoff",
    "sec",
    "investigation",
    "lawsuit",
    "shares",
    "share price",
    "buyback",
    "bid",
    "upgraded",
    "downgraded",
    "production",
    "factory",
    "plant",
    "sales",
    "deliveries",
    "orders",
    "contract",
    "trial",
    "drug",
    "recall",
    "antitrust",
)

CORPORATE_SUFFIX_HINTS = (
    "inc",
    "corp",
    "corporation",
    "plc",
    "ltd",
    "holdings",
    "group",
    "technologies",
    "therapeutics",
    "pharmaceuticals",
    "pharma",
    "semiconductor",
    "chipmaker",
)

WEAK_STOCK_EVENT_KEYWORDS = (
    "earnings",
    "guidance",
    "revenue",
    "profit",
    "results",
    "forecast",
    "outlook",
    "dividend",
)

STRONG_STOCK_EVENT_KEYWORDS = tuple(
    keyword for keyword in STOCK_COMPANY_EVENT_KEYWORDS if keyword not in WEAK_STOCK_EVENT_KEYWORDS
)

ENTITY_STOPWORDS = {
    "a",
    "ai",
    "an",
    "analysts",
    "before",
    "best",
    "bitcoin",
    "brakes",
    "buy",
    "chip",
    "could",
    "consumer",
    "dow",
    "dividend",
    "earnings",
    "east",
    "fed",
    "friday",
    "fuels",
    "growth",
    "heres",
    "here's",
    "iran",
    "investors",
    "market",
    "markets",
    "middle",
    "monday",
    "month",
    "morning",
    "more",
    "nasdaq",
    "next",
    "now",
    "oil",
    "outlook",
    "p",
    "pension",
    "powell",
    "report",
    "reports",
    "retail",
    "right",
    "rough",
    "s",
    "sector",
    "slam",
    "squawk",
    "stock",
    "stocks",
    "street",
    "subscription",
    "the",
    "their",
    "these",
    "this",
    "thursday",
    "trump",
    "tuesday",
    "wall",
    "wednesday",
    "what",
    "why",
}

BREAKING_URGENCY_KEYWORDS = (
    "attack",
    "bankruptcy",
    "beats",
    "ceasefire",
    "charges",
    "cut",
    "cuts",
    "deal",
    "drop",
    "drops",
    "fall",
    "falls",
    "halt",
    "halts",
    "investigation",
    "jump",
    "jumps",
    "lawsuit",
    "merger",
    "misses",
    "plunge",
    "plunges",
    "probe",
    "raise",
    "raises",
    "rally",
    "recall",
    "rise",
    "rises",
    "slash",
    "slashes",
    "strike",
    "surge",
    "surges",
    "warning",
    "warns",
)

CATEGORY_MIN_SCORE = {
    "macro": 1.2,
    "stock": 1.35,
    "crypto": 1.1,
}

INDEX_DEFINITIONS = (
    ("S&P 500", "^GSPC"),
    ("Nasdaq 100", "^NDX"),
    ("MSCI World", "URTH"),
    ("Europe 600", "^STOXX"),
    ("Bitcoin", "BTC-USD"),
)
CRYPTO_TREND_DEFINITIONS = (
    ("Bitcoin", "BTC-USD"),
    ("Ethereum", "ETH-USD"),
)


@dataclass(slots=True)
class NewsBundle:
    macro_news: list[NewsItem]
    stock_news: list[NewsItem]
    crypto_news: list[NewsItem]
    indexes: list[IndexSnapshot]
    gainers: list[Mover]
    losers: list[Mover]


@dataclass(frozen=True, slots=True)
class CandidateNewsItem:
    item: NewsItem
    origin_categories: frozenset[str]


async def fetch_news_bundle(target_date: date, *, target_timezone: tzinfo = UTC) -> NewsBundle:
    exact_queries = {
        "macro": _build_google_news_query(
            '("Federal Reserve" OR inflation OR GDP OR unemployment OR payrolls OR recession OR economy OR oil OR crude OR tariff OR geopolitics OR ECB OR eurozone OR "euro area" OR PMI OR HICP)',
            target_date,
            window_days=DIGEST_FRESHNESS_BUFFER_DAYS,
        ),
        "stock": _build_google_news_query(
            '("earnings" OR guidance OR merger OR acquisition OR lawsuit OR bankruptcy OR layoff OR dividend OR buyback OR production)',
            target_date,
            window_days=DIGEST_FRESHNESS_BUFFER_DAYS,
        ),
        "crypto": _build_google_news_query(
            "(bitcoin OR ethereum OR BTC OR ETH OR stablecoin OR crypto ETF OR exchange hack)",
            target_date,
            window_days=DIGEST_FRESHNESS_BUFFER_DAYS,
        ),
    }

    async with httpx.AsyncClient(timeout=20.0, headers=BROWSER_HEADERS, follow_redirects=True) as client:
        direct_tasks = {
            "macro": direct_feeds.fetch_direct_feeds(
                client, "macro", target_date, timezone=target_timezone, window_days=DIGEST_FRESHNESS_BUFFER_DAYS
            ),
            "stock": direct_feeds.fetch_direct_feeds(
                client, "stock", target_date, timezone=target_timezone, window_days=DIGEST_FRESHNESS_BUFFER_DAYS
            ),
            "crypto": direct_feeds.fetch_direct_feeds(
                client, "crypto", target_date, timezone=target_timezone, window_days=DIGEST_FRESHNESS_BUFFER_DAYS
            ),
        }
        direct_responses = await asyncio.gather(*direct_tasks.values(), return_exceptions=True)

        parsed: dict[str, list[NewsItem]] = {"macro": [], "stock": [], "crypto": []}
        for name, payload in zip(direct_tasks, direct_responses, strict=True):
            if isinstance(payload, Exception):
                LOGGER.warning("Direct feed collection failed for %s: %s", name, payload)
                continue
            parsed[name] = _filter_low_signal_news(payload, name)

        provisional_macro, provisional_stock = _rank_macro_and_stock_news(
            macro_items=parsed["macro"],
            stock_items=parsed["stock"],
        )
        provisional_crypto = _rank_single_category_news(parsed["crypto"], category="crypto")
        provisional_counts = {
            "macro": len(provisional_macro),
            "stock": len(provisional_stock),
            "crypto": len(provisional_crypto),
        }

        google_tasks = {
            name: _fetch_google_news_feed(client, exact_queries[name])
            for name, count in provisional_counts.items()
            if count < CATEGORY_LIMITS[name]
        }
        google_responses = await asyncio.gather(*google_tasks.values(), return_exceptions=True) if google_tasks else []
        mover_responses = await asyncio.gather(
            _fetch_yahoo_movers(client, "day_gainers"),
            _fetch_yahoo_movers(client, "day_losers"),
            _fetch_index_snapshots(client),
            return_exceptions=True,
        )

    google_results: dict[str, list[NewsItem] | Exception] = {}
    for name, payload in zip(google_tasks, google_responses, strict=True):
        google_results[name] = payload

    merged: dict[str, list[NewsItem]] = {}
    for name, direct_items in parsed.items():
        preferred_sources = _preferred_sources_for(name)
        google_items: list[NewsItem] = []

        if name in google_results:
            payload = google_results[name]
            if isinstance(payload, Exception):
                LOGGER.warning("Google News fallback failed for %s: %s", name, payload)
            else:
                google_items = _filter_low_signal_news(_filter_preferred_sources(payload, preferred_sources), name)

        merged[name] = _dedupe_news([*direct_items, *google_items])

    merged["macro"], merged["stock"] = _rank_macro_and_stock_news(
        macro_items=merged["macro"],
        stock_items=merged["stock"],
    )
    merged["crypto"] = _rank_single_category_news(merged["crypto"], category="crypto")

    return NewsBundle(
        macro_news=merged["macro"],
        stock_news=merged["stock"],
        crypto_news=merged["crypto"],
        indexes=[] if isinstance(mover_responses[2], Exception) else mover_responses[2],
        gainers=[] if isinstance(mover_responses[0], Exception) else mover_responses[0],
        losers=[] if isinstance(mover_responses[1], Exception) else mover_responses[1],
    )


async def build_live_digest(
    *,
    target_date: date,
    language: str = "en",
    target_timezone: tzinfo = UTC,
    digest_mode: str = "full",
    data_dir: Path | None = None,
) -> DigestData:
    """Build one digest. With `data_dir`, a full digest also carries the standing portfolio."""
    digest = DigestData(generated_at=datetime.now(UTC), target_date=target_date)
    bundle = await fetch_news_bundle(target_date, target_timezone=target_timezone)

    if digest_mode == "compact":
        digest.indexes = bundle.indexes
        digest.gainers = bundle.gainers
        digest.losers = bundle.losers
        digest.generated_at = datetime.now(UTC)
        return digest

    # The 7-day lookback only feeds the portfolio review, which runs at most
    # once a day, so skip the fetch when today's review already happened.
    recommendation_context_task: asyncio.Task[RecommendationContext] | None = None
    if data_dir is not None and portfolio.review_due(data_dir, language, target_date):
        recommendation_context_task = asyncio.create_task(
            _fetch_recommendation_context(target_date, target_timezone=target_timezone)
        )
    ai_result = await ai_processor.process_bundle(bundle, language=language, target_date=target_date)
    if ai_result is not None:
        digest.overview = ai_result.overview
        digest.macro_summary = ai_result.macro_summary or None

        selected_news = [*ai_result.macro_news, *ai_result.stock_news, *ai_result.crypto_news]
        review_inputs: portfolio.ReviewInputs | None = None
        if recommendation_context_task is not None:
            try:
                raw_context = await recommendation_context_task
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Recommendation context fetch failed: %s", exc)
                raw_context = RecommendationContext()
            review_inputs = portfolio.ReviewInputs(
                overview=ai_result.overview,
                headlines=selected_news,
                indexes=bundle.indexes,
                context=_finalize_recommendation_context(raw_context, selected_news=selected_news),
            )
        if data_dir is not None:
            digest.recommendation = await _load_portfolio(data_dir, language, target_date, review_inputs)

        macro_news = ai_result.macro_news
        stock_news = ai_result.stock_news
        crypto_news = ai_result.crypto_news
        if language == "sk" and any(selected_news):
            LOGGER.info("Translating headlines to %s...", language)
            translated_news = await ai_processor.translate_headlines(
                [*macro_news, *stock_news, *crypto_news],
                language=language,
            )
            macro_count = len(macro_news)
            stock_count = len(stock_news)
            macro_news = translated_news[:macro_count]
            stock_news = translated_news[macro_count: macro_count + stock_count]
            crypto_news = translated_news[macro_count + stock_count:]

        digest.macro_news = macro_news
        digest.crypto_news = crypto_news
        digest.news = stock_news
    else:
        if recommendation_context_task is not None:
            await _cancel_task(recommendation_context_task)
        # Without curated news there is nothing reliable to review on, but the
        # standing portfolio is still valid, so show it unchanged.
        if data_dir is not None:
            digest.recommendation = await _load_portfolio(data_dir, language, target_date, None)
        macro_news = bundle.macro_news[: CATEGORY_LIMITS["macro"]]
        stock_news = bundle.stock_news[: CATEGORY_LIMITS["stock"]]
        crypto_news = bundle.crypto_news[: CATEGORY_LIMITS["crypto"]]
        if language == "sk" and any((macro_news, stock_news, crypto_news)):
            LOGGER.info("Translating headlines to %s...", language)
            translated_news = await ai_processor.translate_headlines(
                [*macro_news, *stock_news, *crypto_news],
                language=language,
            )
            macro_count = len(macro_news)
            stock_count = len(stock_news)
            macro_news = translated_news[:macro_count]
            stock_news = translated_news[macro_count: macro_count + stock_count]
            crypto_news = translated_news[macro_count + stock_count:]

        fallback_bundle = NewsBundle(
            macro_news=macro_news,
            stock_news=stock_news,
            crypto_news=crypto_news,
            indexes=bundle.indexes,
            gainers=bundle.gainers,
            losers=bundle.losers,
        )
        digest.overview = _build_overview(fallback_bundle, language=language)
        digest.macro_news = macro_news
        digest.crypto_news = crypto_news
        digest.news = stock_news

    digest.generated_at = datetime.now(UTC)
    digest.indexes = bundle.indexes
    digest.gainers = bundle.gainers
    digest.losers = bundle.losers
    return digest


async def _load_portfolio(
    data_dir: Path,
    language: str,
    today: date,
    inputs: portfolio.ReviewInputs | None,
) -> Portfolio | None:
    try:
        return await portfolio.get_portfolio(
            data_dir=data_dir,
            language=language,
            today=today,
            fetch_prices=fetch_last_prices,
            inputs=inputs,
        )
    except Exception:  # noqa: BLE001 - the portfolio must never block the digest
        LOGGER.exception("Could not load the standing portfolio.")
        return None


async def fetch_last_prices(symbols: list[str]) -> dict[str, float | None]:
    """Latest Yahoo chart price per symbol; None for unknown or failed symbols."""
    unique = list(dict.fromkeys(symbols))
    if not unique:
        return {}
    async with httpx.AsyncClient(timeout=20.0, headers=BROWSER_HEADERS, follow_redirects=True) as client:
        results = await asyncio.gather(
            *(fetch_last_price(client, symbol) for symbol in unique),
            return_exceptions=True,
        )
    prices: dict[str, float | None] = {}
    for symbol, result in zip(unique, results, strict=True):
        if isinstance(result, Exception):
            LOGGER.warning("Price fetch failed for %s: %s", symbol, result)
            prices[symbol] = None
        else:
            prices[symbol] = result
    return prices


async def fetch_last_price(client: httpx.AsyncClient, symbol: str) -> float | None:
    snapshot = await _fetch_single_index_snapshot(client, label=symbol, symbol=symbol)
    return snapshot.value


async def _fetch_recommendation_context(
    target_date: date,
    *,
    target_timezone: tzinfo = UTC,
) -> RecommendationContext:
    async with httpx.AsyncClient(timeout=20.0, headers=BROWSER_HEADERS, follow_redirects=True) as client:
        direct_tasks = {
            "macro": direct_feeds.fetch_direct_feeds(
                client,
                "macro",
                target_date,
                timezone=target_timezone,
                window_days=RECOMMENDATION_LOOKBACK_DAYS,
            ),
            "stock": direct_feeds.fetch_direct_feeds(
                client,
                "stock",
                target_date,
                timezone=target_timezone,
                window_days=RECOMMENDATION_LOOKBACK_DAYS,
            ),
            "crypto": direct_feeds.fetch_direct_feeds(
                client,
                "crypto",
                target_date,
                timezone=target_timezone,
                window_days=RECOMMENDATION_LOOKBACK_DAYS,
            ),
        }
        trend_task = _fetch_crypto_trend_snapshots(client)
        responses = await asyncio.gather(*direct_tasks.values(), trend_task, return_exceptions=True)

    lookback_items: dict[str, list[NewsItem]] = {"macro": [], "stock": [], "crypto": []}
    for name, payload in zip(direct_tasks, responses[:-1], strict=True):
        if isinstance(payload, Exception):
            LOGGER.warning("Recommendation lookback fetch failed for %s: %s", name, payload)
            continue
        preferred_sources = _preferred_sources_for(name)
        lookback_items[name] = _filter_low_signal_news(_filter_preferred_sources(payload, preferred_sources), name)

    trend_payload = responses[-1]
    crypto_trends = [] if isinstance(trend_payload, Exception) else trend_payload
    if isinstance(trend_payload, Exception):
        LOGGER.warning("BTC/ETH trend fetch failed: %s", trend_payload)

    return RecommendationContext(
        macro_lookback=lookback_items["macro"],
        stock_lookback=lookback_items["stock"],
        crypto_lookback=lookback_items["crypto"],
        crypto_trends=crypto_trends,
    )


def _finalize_recommendation_context(
    context: RecommendationContext,
    *,
    selected_news: list[NewsItem],
) -> RecommendationContext:
    selected_title_keys = {_normalized_title_key(item.title) for item in selected_news}
    macro_lookback = _exclude_selected_titles(context.macro_lookback, selected_title_keys)
    stock_lookback = _exclude_selected_titles(context.stock_lookback, selected_title_keys)
    crypto_lookback = _exclude_selected_titles(context.crypto_lookback, selected_title_keys)

    ranked_macro, ranked_stock = _rank_macro_and_stock_news(
        macro_items=macro_lookback,
        stock_items=stock_lookback,
        include_freshness=False,
    )
    ranked_crypto = _rank_single_category_news(
        crypto_lookback,
        category="crypto",
        include_freshness=False,
    )

    return RecommendationContext(
        macro_lookback=ranked_macro[: RECOMMENDATION_LOOKBACK_LIMITS["macro"]],
        stock_lookback=ranked_stock[: RECOMMENDATION_LOOKBACK_LIMITS["stock"]],
        crypto_lookback=ranked_crypto[: RECOMMENDATION_LOOKBACK_LIMITS["crypto"]],
        crypto_trends=context.crypto_trends,
    )


async def _cancel_task(task: asyncio.Task[RecommendationContext]) -> None:
    if task.done():
        try:
            await task
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Ignoring unused recommendation context task failure: %s", exc)
        return

    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Ignoring canceled recommendation context task failure: %s", exc)


def _exclude_selected_titles(items: list[NewsItem], selected_title_keys: set[str]) -> list[NewsItem]:
    return [
        item
        for item in items
        if _normalized_title_key(item.title) not in selected_title_keys
    ]


def _normalized_title_key(title: str) -> str:
    normalized = (
        title.casefold()
        .replace("â€™", "'")
        .replace("â€˜", "'")
        .replace("â€“", "-")
        .replace("â€”", "-")
    )
    return re.sub(r"\s+", " ", normalized).strip()


async def _fetch_google_news_feed(client: httpx.AsyncClient, query: str) -> list[NewsItem]:
    response = await client.get(
        GOOGLE_NEWS_BASE,
        params={
            "q": query,
            "hl": "en-US",
            "gl": "US",
            "ceid": "US:en",
        },
    )
    response.raise_for_status()
    root = ET.fromstring(response.text)

    items: list[NewsItem] = []
    for raw in root.findall("./channel/item"):
        source_element = raw.find("source")
        source = (source_element.text or "").strip() if source_element is not None and source_element.text else "Google News"
        link = (raw.findtext("link") or "").strip()
        title = (raw.findtext("title") or "").strip()

        if not title or not link:
            continue

        items.append(
            NewsItem(
                title=_strip_title_suffix(title, source),
                summary="",
                source=source,
                url=link,
                published_at=_parse_rfc822(raw.findtext("pubDate")),
            )
        )

    return _dedupe_news(items)


async def _fetch_yahoo_movers(client: httpx.AsyncClient, screener_id: str) -> list[Mover]:
    response = await client.get(
        YAHOO_SCREENER_BASE,
        params={
            "count": 5,
            "scrIds": screener_id,
        },
        headers={
            **BROWSER_HEADERS,
            "Origin": "https://finance.yahoo.com",
            "Referer": "https://finance.yahoo.com/markets/stocks/gainers/",
        },
    )
    response.raise_for_status()
    payload = response.json()

    results = payload.get("finance", {}).get("result", [])
    if not results:
        return []

    movers: list[Mover] = []
    for row in results[0].get("quotes", [])[:5]:
        symbol = str(row.get("symbol") or "").strip()
        if not symbol:
            continue

        name = (
            row.get("shortName")
            or row.get("longName")
            or row.get("displayName")
            or symbol
        )
        movers.append(
            Mover(
                symbol=symbol,
                name=str(name).strip(),
                change_percent=_to_float(row.get("regularMarketChangePercent")),
                price=_to_float(row.get("regularMarketPrice")),
            )
        )

    return movers


async def _fetch_index_snapshots(client: httpx.AsyncClient) -> list[IndexSnapshot]:
    responses = await asyncio.gather(
        *[_fetch_single_index_snapshot(client, label=label, symbol=symbol) for label, symbol in INDEX_DEFINITIONS],
        return_exceptions=True,
    )

    snapshots: list[IndexSnapshot] = []
    for (label, symbol), payload in zip(INDEX_DEFINITIONS, responses, strict=True):
        if isinstance(payload, Exception):
            LOGGER.warning("Index snapshot fetch failed for %s (%s): %s", label, symbol, payload)
            continue
        snapshots.append(payload)

    return snapshots


async def _fetch_single_index_snapshot(
    client: httpx.AsyncClient,
    *,
    label: str,
    symbol: str,
) -> IndexSnapshot:
    encoded_symbol = quote(symbol, safe="-._~")
    response = await client.get(
        f"{YAHOO_CHART_BASE}/{encoded_symbol}",
        params={
            "range": "5d",
            "interval": "1d",
            "includePrePost": "false",
        },
    )
    response.raise_for_status()
    payload = response.json()

    chart = payload.get("chart", {})
    if chart.get("error"):
        raise ValueError(f"Yahoo chart error for {symbol}: {chart['error']}")

    results = chart.get("result") or []
    if not results:
        raise ValueError(f"Yahoo chart returned no results for {symbol}.")

    result = results[0]
    meta = result.get("meta", {})
    quote_data = result.get("indicators", {}).get("quote", [{}])[0]
    closes = [value for value in quote_data.get("close", []) if isinstance(value, (int, float))]

    current_value = _to_float(meta.get("regularMarketPrice"))
    if current_value is None and closes:
        current_value = float(closes[-1])

    previous_close = float(closes[-2]) if len(closes) >= 2 else None
    change_percent: float | None = None
    if current_value is not None and previous_close not in (None, 0):
        change_percent = ((current_value - previous_close) / previous_close) * 100

    return IndexSnapshot(
        label=label,
        symbol=symbol,
        value=current_value,
        change_percent=change_percent,
    )


async def _fetch_crypto_trend_snapshots(client: httpx.AsyncClient) -> list[CryptoTrendSnapshot]:
    responses = await asyncio.gather(
        *[
            _fetch_single_crypto_trend_snapshot(client, label=label, symbol=symbol)
            for label, symbol in CRYPTO_TREND_DEFINITIONS
        ],
        return_exceptions=True,
    )

    snapshots: list[CryptoTrendSnapshot] = []
    for (label, symbol), payload in zip(CRYPTO_TREND_DEFINITIONS, responses, strict=True):
        if isinstance(payload, Exception):
            LOGGER.warning("Crypto trend fetch failed for %s (%s): %s", label, symbol, payload)
            continue
        snapshots.append(payload)

    return snapshots


async def _fetch_single_crypto_trend_snapshot(
    client: httpx.AsyncClient,
    *,
    label: str,
    symbol: str,
) -> CryptoTrendSnapshot:
    encoded_symbol = quote(symbol, safe="-._~")
    response = await client.get(
        f"{YAHOO_CHART_BASE}/{encoded_symbol}",
        params={
            "range": "30d",
            "interval": "1d",
            "includePrePost": "false",
        },
    )
    response.raise_for_status()
    payload = response.json()

    chart = payload.get("chart", {})
    if chart.get("error"):
        raise ValueError(f"Yahoo chart error for {symbol}: {chart['error']}")

    results = chart.get("result") or []
    if not results:
        raise ValueError(f"Yahoo chart returned no results for {symbol}.")

    result = results[0]
    meta = result.get("meta", {})
    quote_data = result.get("indicators", {}).get("quote", [{}])[0]
    closes = [float(value) for value in quote_data.get("close", []) if isinstance(value, (int, float))]

    current_price = _to_float(meta.get("regularMarketPrice"))
    if current_price is None and closes:
        current_price = closes[-1]

    return CryptoTrendSnapshot(
        label=label,
        symbol=symbol,
        current_price=current_price,
        change_7d_percent=_calculate_trailing_change_percent(current_price, closes, days=7),
        change_30d_percent=_calculate_trailing_change_percent(current_price, closes, days=30),
    )


def _calculate_trailing_change_percent(
    current_value: float | None,
    closes: list[float],
    *,
    days: int,
) -> float | None:
    if current_value is None or len(closes) < 2:
        return None

    baseline = _select_trailing_baseline(closes, days=days)
    if baseline in (None, 0):
        return None

    return ((current_value - baseline) / baseline) * 100


def _select_trailing_baseline(closes: list[float], *, days: int) -> float | None:
    required_points = days + 1
    if len(closes) >= required_points:
        return closes[-required_points]
    if days == 30 and len(closes) >= 2:
        return closes[0]
    return None


def _build_google_news_query(base_terms: str, target_date: date, *, window_days: int = 1) -> str:
    """Build a Google News date-boxed query, with an optional lookback buffer.

    A strict single-day box (the default) is fine hours into the day, but right
    after local midnight it covers only minutes of possible content. Callers
    that need resilience to that (see DIGEST_FRESHNESS_BUFFER_DAYS) widen the
    start of the window instead of the end, so "before" always stays exclusive
    of the day after target_date.
    """
    if window_days < 1:
        raise ValueError("window_days must be at least 1.")
    start_date = target_date - timedelta(days=window_days - 1)
    next_date = target_date + timedelta(days=1)
    return f"{base_terms} after:{start_date.isoformat()} before:{next_date.isoformat()}"


def _parse_rfc822(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _strip_title_suffix(title: str, source: str) -> str:
    suffix = f" - {source}"
    if title.endswith(suffix):
        return title[: -len(suffix)].strip()
    return title


def _dedupe_news(items: list[NewsItem]) -> list[NewsItem]:
    seen: set[tuple[str, str]] = set()
    deduped: list[NewsItem] = []

    for item in items:
        key = (item.title.casefold(), item.source.casefold())
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)

    return deduped


def _filter_low_signal_news(items: list[NewsItem], category: str) -> list[NewsItem]:
    return [item for item in items if not _is_low_signal_news(item, category)]


def _is_low_signal_news(item: NewsItem, category: str) -> bool:
    text = _news_text(item)

    if any(pattern.search(text) for pattern in HARD_NEWS_BLOCK_PATTERNS):
        return True
    if any(pattern.search(_title_text(item)) for pattern in HARD_TITLE_BLOCK_PATTERNS):
        return True

    blocked_phrases = [*HARD_NEWS_BLOCK_PHRASES["all"]]
    if category in {"macro", "stock"}:
        blocked_phrases.extend(HARD_NEWS_BLOCK_PHRASES["stock"])
    else:
        blocked_phrases.extend(HARD_NEWS_BLOCK_PHRASES.get(category, ()))
    if any(phrase in text for phrase in blocked_phrases):
        return True

    if category in {"macro", "stock"} and any(pattern.search(_title_text(item)) for pattern in LOW_SIGNAL_TITLE_PATTERNS):
        return True

    return False


def _rank_macro_and_stock_news(
    *,
    macro_items: list[NewsItem],
    stock_items: list[NewsItem],
    include_freshness: bool = True,
) -> tuple[list[NewsItem], list[NewsItem]]:
    candidates = _merge_candidate_news(
        ("macro", macro_items),
        ("stock", stock_items),
    )

    macro_ranked: list[tuple[float, datetime, NewsItem]] = []
    stock_ranked: list[tuple[float, datetime, NewsItem]] = []

    for candidate in candidates:
        macro_score = _score_candidate(candidate, "macro", include_freshness=include_freshness)
        stock_score = _score_candidate(candidate, "stock", include_freshness=include_freshness)
        best_score = max(macro_score, stock_score)
        if best_score < min(CATEGORY_MIN_SCORE["macro"], CATEGORY_MIN_SCORE["stock"]):
            continue

        assigned_category = _choose_macro_stock_category(candidate, macro_score=macro_score, stock_score=stock_score)
        sort_key = _published_sort_key(candidate.item.published_at)
        if assigned_category == "macro" and macro_score >= CATEGORY_MIN_SCORE["macro"]:
            macro_ranked.append((macro_score, sort_key, candidate.item))
        elif assigned_category == "stock" and stock_score >= CATEGORY_MIN_SCORE["stock"]:
            stock_ranked.append((stock_score, sort_key, candidate.item))

    macro_news = _sort_scored_items(macro_ranked)
    stock_news = _sort_scored_items(stock_ranked)
    stock_news = _remove_duplicate_titles(primary=macro_news, secondary=stock_news)
    return macro_news, stock_news


def _rank_single_category_news(
    items: list[NewsItem],
    *,
    category: str,
    include_freshness: bool = True,
) -> list[NewsItem]:
    candidates = _merge_candidate_news((category, items))
    ranked: list[tuple[float, datetime, NewsItem]] = []

    for candidate in candidates:
        score = _score_candidate(candidate, category, include_freshness=include_freshness)
        if score < CATEGORY_MIN_SCORE[category]:
            continue
        ranked.append((score, _published_sort_key(candidate.item.published_at), candidate.item))

    return _sort_scored_items(ranked)


def _merge_candidate_news(*category_items: tuple[str, list[NewsItem]]) -> list[CandidateNewsItem]:
    merged: dict[tuple[str, str], CandidateNewsItem] = {}

    for origin_category, items in category_items:
        for item in items:
            key = (item.title.casefold(), item.source.casefold())
            current = merged.get(key)
            if current is None:
                merged[key] = CandidateNewsItem(item=item, origin_categories=frozenset({origin_category}))
                continue

            richer_item = _pick_richer_item(current.item, item)
            merged[key] = CandidateNewsItem(
                item=richer_item,
                origin_categories=frozenset({*current.origin_categories, origin_category}),
            )

    return list(merged.values())


def _pick_richer_item(current: NewsItem, candidate: NewsItem) -> NewsItem:
    current_summary = bool(current.summary.strip())
    candidate_summary = bool(candidate.summary.strip())
    if candidate_summary and not current_summary:
        return candidate
    if current_summary and not candidate_summary:
        return current

    current_published = current.published_at or datetime.min.replace(tzinfo=UTC)
    candidate_published = candidate.published_at or datetime.min.replace(tzinfo=UTC)
    if candidate_published > current_published:
        return candidate
    return current


def _choose_macro_stock_category(
    candidate: CandidateNewsItem,
    *,
    macro_score: float,
    stock_score: float,
) -> str:
    if stock_score > macro_score + 0.35:
        return "stock"
    if macro_score > stock_score + 0.35:
        return "macro"

    if "stock" in candidate.origin_categories and _has_named_company_hint(candidate.item):
        return "stock"
    return "macro"


def _score_candidate(
    candidate: CandidateNewsItem,
    category: str,
    *,
    include_freshness: bool = True,
) -> float:
    item = candidate.item
    text = _news_text(item)
    named_company = _has_named_company_hint(item)
    ticker_hint = _has_ticker_hint(item)
    urgency_hits = min(_match_count(text, BREAKING_URGENCY_KEYWORDS), 2)
    preferred_sources = {source.casefold() for source in _preferred_sources_for(category)}

    score = 0.0
    if category in candidate.origin_categories:
        score += 1.1
    if item.source.casefold() in preferred_sources:
        score += 0.9
    if item.summary.strip():
        score += 0.2
    if include_freshness:
        score += _freshness_score(item.published_at)

    if category == "macro":
        macro_hits = min(_match_count(text, MACRO_MARKET_KEYWORDS), 2)
        broad_market_hits = min(_match_count(text, BROAD_MARKET_INDEX_TERMS), 2)
        strong_stock_hits = min(_match_count(text, STRONG_STOCK_EVENT_KEYWORDS), 2)
        score += 1.0 * macro_hits
        score += 0.7 * broad_market_hits
        score += 0.25 * urgency_hits
        if named_company:
            score -= 0.35
        if ticker_hint:
            score -= 0.75
        score -= 0.5 * strong_stock_hits
        return score

    if category == "stock":
        strong_hits = min(_match_count(text, STRONG_STOCK_EVENT_KEYWORDS), 2)
        weak_hits = min(_match_count(text, WEAK_STOCK_EVENT_KEYWORDS), 2)
        broad_market_hits = min(_match_count(text, BROAD_MARKET_INDEX_TERMS), 2)
        macro_hits = min(_match_count(text, MACRO_MARKET_KEYWORDS), 2)

        score += 1.2 * strong_hits
        score += 0.6 * weak_hits
        score += 0.3 * urgency_hits
        if named_company:
            score += 1.4
        if ticker_hint:
            score += 1.2
        if _contains_any_keyword(text, CORPORATE_SUFFIX_HINTS):
            score += 0.7
        if not named_company and strong_hits == 0 and weak_hits == 0:
            score -= 0.8
        score -= 0.8 * broad_market_hits
        score -= 0.45 * macro_hits
        if broad_market_hits and not named_company:
            score -= 1.0
        return score

    if category == "crypto":
        score += 1.1 * _match_count(text, HARD_NEWS_REQUIRED_KEYWORDS["crypto"])
        score += 0.25 * urgency_hits
        return score

    raise ValueError(f"Unsupported category: {category}")


def _sort_scored_items(scored_items: list[tuple[float, datetime, NewsItem]]) -> list[NewsItem]:
    ordered = sorted(
        scored_items,
        key=lambda item: (item[0], item[1]),
        reverse=True,
    )
    return [item for _, _, item in ordered]


def _published_sort_key(published_at: datetime | None) -> datetime:
    return published_at or datetime.min.replace(tzinfo=UTC)


def _freshness_score(published_at: datetime | None) -> float:
    if published_at is None:
        return 0.25

    age_hours = max((datetime.now(UTC) - published_at.astimezone(UTC)).total_seconds() / 3600, 0)
    if age_hours <= 2:
        return 1.3
    if age_hours <= 6:
        return 1.0
    if age_hours <= 12:
        return 0.75
    if age_hours <= 24:
        return 0.45
    return 0.2


def _news_text(item: NewsItem) -> str:
    return (
        f"{item.title} {item.summary}"
        .casefold()
        .replace("’", "'")
        .replace("‘", "'")
        .replace("–", "-")
        .replace("—", "-")
    )


def _title_text(item: NewsItem) -> str:
    return (
        item.title
        .casefold()
        .replace("’", "'")
        .replace("‘", "'")
        .replace("–", "-")
        .replace("—", "-")
    )


def _has_named_company_hint(item: NewsItem) -> bool:
    text = f"{item.title} {item.summary}"

    if re.search(r"\([A-Z]{1,5}\)", text):
        return True

    for token in re.findall(r"[A-Za-z][A-Za-z'&.-]*", text):
        cleaned = token.strip(".,:;!?()[]{}'\"").casefold()
        cleaned = re.sub(r"['’]s$", "", cleaned)
        if not cleaned or cleaned in ENTITY_STOPWORDS:
            continue
        if token.upper() == token and any(character.isalpha() for character in token):
            continue
        if token[0].isupper() and len(cleaned) >= 3:
            return True

    return False


def _has_ticker_hint(item: NewsItem) -> bool:
    return re.search(r"\([A-Z]{1,5}\)", f"{item.title} {item.summary}") is not None


def _match_count(text: str, keywords: tuple[str, ...]) -> int:
    return sum(1 for keyword in keywords if _contains_keyword(text, keyword))


def _contains_any_keyword(text: str, keywords: tuple[str, ...]) -> bool:
    return any(_contains_keyword(text, keyword) for keyword in keywords)


def _contains_keyword(text: str, keyword: str) -> bool:
    escaped = re.escape(keyword.casefold()).replace(r"\ ", r"\s+")
    pattern = rf"(?<!\w){escaped}(?!\w)"
    return re.search(pattern, text) is not None


def _remove_duplicate_titles(*, primary: list[NewsItem], secondary: list[NewsItem]) -> list[NewsItem]:
    primary_titles = {item.title.casefold() for item in primary}
    return [item for item in secondary if item.title.casefold() not in primary_titles]


def _filter_preferred_sources(items: list[NewsItem], preferred_sources: set[str]) -> list[NewsItem]:
    normalized = {source.casefold() for source in preferred_sources}
    return [item for item in items if item.source.casefold() in normalized]


def _preferred_sources_for(category: str) -> set[str]:
    if category == "macro":
        return PREFERRED_MACRO_SOURCES
    if category == "stock":
        return PREFERRED_STOCK_SOURCES
    if category == "crypto":
        return PREFERRED_CRYPTO_SOURCES
    raise ValueError(f"Unsupported category: {category}")


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except ValueError:
        return None


def _build_overview(bundle: NewsBundle, *, language: str = "en") -> str | None:
    macro_titles = [item.title for item in bundle.macro_news]
    stock_titles = [item.title for item in bundle.stock_news]
    titles = [*macro_titles, *stock_titles]
    if not titles and bundle.crypto_news:
        titles = [item.title for item in bundle.crypto_news]
    if not titles:
        return None

    theme_rules = [
        (
            "oil",
            {"oil", "crude", "iran", "middle east", "war", "ground troops", "energy"},
            {
                "en": "Oil and geopolitical risk are the main market driver today, shaping both inflation worries and equity sentiment.",
                "sk": "Ropa a geopolitické riziko sú dnes hlavným hybateľom trhu a ovplyvňujú obavy z inflácie aj náladu na akciách.",
            },
        ),
        (
            "inflation",
            {
                "inflation",
                "fed",
                "rate",
                "rates",
                "treasury",
                "yield",
                "pce",
                "cpi",
                "payroll",
                "unemployment",
                "ecb",
                "eurozone",
                "euro area",
                "pmi",
                "hicp",
            },
            {
                "en": "Inflation and Fed expectations are the main macro focus today, keeping rate pressure front and center.",
                "sk": "Inflácia a očakávania ohľadom Fedu sú dnes hlavnou makro témou a držia vývoj sadzieb v centre pozornosti.",
            },
        ),
        (
            "earnings",
            {"earnings", "guidance", "outlook", "revenue", "profit"},
            {
                "en": "Earnings and company guidance are setting the tone for today's stock-specific moves.",
                "sk": "Výsledky firiem a ich výhľady dnes určujú tón akciových pohybov.",
            },
        ),
        (
            "tech",
            {"ai", "chip", "semiconductor", "nvidia", "micron", "tesla", "tech"},
            {
                "en": "Tech and AI-linked names are one of the clearest market themes today.",
                "sk": "Technologické a AI tituly patria dnes medzi najvýraznejšie trhové témy.",
            },
        ),
        (
            "crypto",
            {"bitcoin", "ethereum", "btc", "eth", "crypto"},
            {
                "en": "Bitcoin and crypto sentiment are a visible part of today's market story.",
                "sk": "Bitcoin a nálada na kryptotrhu sú dnes viditeľnou súčasťou trhového diania.",
            },
        ),
    ]

    lowered_titles = [title.casefold() for title in titles]
    best_message: str | None = None
    best_score = 0
    for _, keywords, messages in theme_rules:
        score = 0
        for title in lowered_titles:
            if any(_contains_keyword(title, keyword) for keyword in keywords):
                score += 1
        if score > best_score:
            best_score = score
            best_message = messages["sk"] if language == "sk" else messages["en"]

    if best_message:
        if stock_titles:
            if language == "sk":
                return f"{best_message} Medzi firmami vyniká: {_trim_headline(stock_titles[0])}."
            return f"{best_message} Key company focus: {_trim_headline(stock_titles[0])}."
        return best_message

    if macro_titles and stock_titles:
        if language == "sk":
            return (
                f"Hlavná makro téma dnes: {_trim_headline(macro_titles[0])}. "
                f"Medzi firmami vyniká: {_trim_headline(stock_titles[0])}."
            )
        return (
            f"Main macro focus today: {_trim_headline(macro_titles[0])}. "
            f"Key company focus: {_trim_headline(stock_titles[0])}."
        )

    if language == "sk":
        return f"Hlavná téma dnes: {_trim_headline(titles[0])}."
    return f"Main focus today: {_trim_headline(titles[0])}."


def _trim_headline(title: str, limit: int = 120) -> str:
    text = title.strip().rstrip(".")
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."
