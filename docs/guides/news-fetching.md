# News fetching

This guide covers where the bot's data comes from, which URLs work, which ones are dead, and how a failed source is handled. The code is in `direct_feeds.py`, `news_fetcher.py`, `meme_fetcher.py`, `f1_news.py` and `f1_standings.py`. Checked on 2026-10-20 unless a line says otherwise.

## The layers

1. **Curated RSS feeds first.** `direct_feeds.py` lists the feeds per category: macro, stock and crypto. Each feed is fetched with a 10 second timeout. A feed that fails is logged as a warning and skipped, and the rest of the digest carries on.
2. **Low-signal filter.** Personal-finance advice, listicles, live-stream teasers, trading setups and similar items are dropped before the AI sees them.
3. **Google News RSS as a fallback.** If a category is still thin after filtering, the bot uses Google News RSS, limited to a list of preferred sources.
4. **AI ranking and translation.** The AI chain selects, de-duplicates and ranks the items, and translates the selected headlines into Slovak. See [ai-providers.md](ai-providers.md).

## Feeds that work and feeds that do not

| Source | URL pattern | Notes |
|---|---|---|
| CNBC | `search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=...` | Several IDs in the code, one per CNBC section. |
| MarketWatch | `feeds.marketwatch.com/marketwatch/topstories`, `.../marketpulse` | |
| ECB | `ecb.europa.eu/rss/press.html` | Euro area macro. |
| CoinDesk | `coindesk.com/arc/outboundfeeds/rss/` | Crypto. |
| Cointelegraph | `cointelegraph.com/rss` | |
| Decrypt | `decrypt.co/feed` | |
| Yahoo Finance headlines | `feeds.finance.yahoo.com/rss/2.0/headline?s=%5EGSPC,%5EDJI,%5EIXIC&region=US&lang=en-US` | Per-symbol headline feed for the three US indexes. |

**Dead URL.** `finance.yahoo.com/news/rssindex` returns 404 (checked 2026-10-20). The per-symbol headline feed above replaces it. Check every feed URL before you add it, and again every few months. A dead feed does not crash the bot. It just stops contributing, and the log shows a warning, so read the logs after you change the sources.

## Market data: Yahoo endpoints

Index snapshots, prices and top movers do not come from RSS. They come from Yahoo's JSON endpoints.

- **Chart endpoint.** `query1.finance.yahoo.com/v8/finance/chart/<symbol>` returns the latest price for one symbol. It returns an `error` object or an empty `result` for an unknown symbol, and the code raises on either. A failed symbol is `None`, and the snapshot shows the rest.
- **Screener.** `query1.finance.yahoo.com/v1/finance/screener/predefined/saved` with `scrIds=day_gainers` or `day_losers` returns the top movers. The request sends `Origin` and `Referer` headers that match Yahoo's own pages, as the code in `news_fetcher.py` does.
- **Caching.** The market data block is cached per server for `DIGEST_CONTEXT_TTL_MINUTES` (default 30). Chat and proactive posts read the cache, so a busy channel does not hammer Yahoo.

Yahoo's endpoints are not an official API. They can change or block requests without notice. Keep the failure handling in place, and do not promise live data in a user-facing message.

## Reddit

Memes and the F1 subreddit feed use Reddit's RSS endpoints, for example `reddit.com/r/<subreddit>/<sort>/.rss`.

**Set a unique User-Agent.** Reddit blocks generic User-Agent strings, and asks for a unique, descriptive one of the form `<platform>:<app-id>:<version> (by /u/<username>)`. Set it with `REDDIT_USER_AGENT` in `.env`. The default in the code is a placeholder, so replace it with your own Reddit username.

Other feeds use plain identifiers. The F1 news fetcher sends `market-digest-bot/f1`, and the standings fetcher sends `market-digest-bot`. Keep these short and identifiable.

## F1 sources

- **Jolpica-F1** (`api.jolpi.ca/ergast/f1`) for the season calendar, standings and results. It is a free successor to the Ergast API. Its limit is 500 requests an hour and 15,000 a day, far more than one weekend needs. The standings request asks for `limit=30`.
- **OpenF1** (`api.openf1.org/v1`) for practice and sprint-qualifying lap data that Jolpica does not expose. It needs no key.
- **RSS feeds** from Autosport, Motorsport.com, The Race, Formula1.com, PlanetF1 and RacingNews365. They are de-duplicated by URL and title. The F1 news fetcher keeps only three times the requested limit before it spends AI calls on the filter.

## Failure handling

- **Per feed.** A failed feed is logged with `Direct RSS fetch failed for <source> (<url>)` and skipped.
- **Per symbol.** A failed Yahoo chart call returns `None` for that symbol.
- **Per provider.** An AI failure moves to the next provider. If every provider fails, the digest is posted without AI.
- **Per post.** The scheduler wraps each post in a try block and logs the failure. The proactive scheduler counts consecutive failures per server, and logs a critical alert after `PROACTIVE_FAILURE_ALERT_THRESHOLD` (default 3).
- **Redirects.** Some URLs answer with a 301 when a resource moves. Follow redirects for sources that you sync. The helper bot does this (see [helper-bot.md](helper-bot.md)). A sync that silently keeps an old copy is worse than one that fails loudly.

## Freshness

The digest fetches a two-day window (`DIGEST_FRESHNESS_BUFFER_DAYS = 2` in `news_fetcher.py`). A same-day-only window leaves `/news_now` with almost nothing in the minutes just after local midnight. Freshness ranking still prefers the newest items, so the buffer changes little during a normal run.

The bot uses the Europe/Budapest timezone for all posting times, whatever the server's timezone.

## Grounding

Every chat and proactive prompt carries the market data block, with an "as of" UTC timestamp, so the model can flag stale data instead of presenting it as live. When the daily digest has not run, the block is built from quotes alone, without AI curation.

The rules that stop the bot from inventing numbers are in the persona (`## Factual Claims`) and in the prompt. Keep the timestamp. Without it, a stale price is posted as today's price.
