<div align="center">

# 📰 Iks News

### A self-hosted **Discord news bot** with an AI provider chain.
*A daily market digest, an @mention chat persona and a helper bot that answers questions from your GitHub repositories.*

[**Quick start**](QUICKSTART.md)&nbsp;·&nbsp; [What's new](CHANGELOG.md) &nbsp;·&nbsp; [Guides](docs/guides/)

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](pyproject.toml)

<img src="docs/hero.png" width="720" alt="A daily digest posted by the bot">

</div>

## ✨ Highlights

- 📰 **A daily market digest.** The bot posts a short digest at the times you choose: macro, stock and crypto headlines, index snapshots and the top gainers and losers. It writes in Slovak by default, or in English.
- 🧠 **An AI provider chain.** Claude runs first. If it fails, OpenAI, OpenRouter, a local Ollama model, Gemini and Groq take over in that order. If all of them fail, the bot posts a digest without AI.
- 💬 **A chat persona with web search.** Mention the bot and it replies in a persona you define. When a question needs live data, it searches the web before it answers.
- 🗣 **Proactive posts.** The bot can post into a channel without being mentioned. It stays silent when it has nothing new to add.
- 🧾 **Channel context memory.** Daily, weekly, monthly and yearly summaries of a channel are kept on disk and added to every chat prompt.
- 🐸 **Memes and subreddit feeds.** Optional posts from r/wallstreetbets and r/formula1, checked by AI before they are posted.
- 🏎 **A Formula 1 race-weekend digest.** A preview before each weekend, classifications after each session and updated standings after the race.
- 📈 **A standing 5-year portfolio.** One portfolio per language, reviewed by Claude at most once a day. It changes only when a pick's long-term thesis breaks.
- 🔎 **A helper bot for your repositories.** A second bot, built from the same code, answers questions from the GitHub repositories you list. It escalates to you when it cannot answer.
- 🐳 **Runs in Docker.** `docker compose` runs the bot on any server with Docker. Two compose services cover the news bot and the helper bot.

## 🚀 Get started

1. Create a Discord application with a bot user, turn on the **Message Content** intent and invite the bot to your server. [QUICKSTART.md](QUICKSTART.md) lists every step.
2. Install the project with `pip install -e .`, copy `.env.example` to `.env` and set `DISCORD_TOKEN`. Add an AI key if you have one.
3. Run `python -m market_digest_bot`, then run `/news_setup channel:#news first_time_24h:08:30` in your server. That is all.

<details>
<summary><b>Everything it does, in detail</b></summary>

## What you need

- Python 3.11 or newer.
- A Discord bot token from the [Discord Developer Portal](https://discord.com/developers/applications).
- A machine that stays online when the bot should post. Docker is optional but recommended for a server.
- At least one AI key. Without any AI key the bot still posts a digest, but without AI curation or translation. Chat needs an OpenAI key.

## Configuration

Copy `.env.example` to `.env`. The bot reads it at startup. Blank values count as unset.

### Required

| Variable | What it does |
|---|---|
| `DISCORD_TOKEN` | The bot token. The bot exits at startup without it. |

### AI providers

| Variable | Default | What it does |
|---|---|---|
| `ANTHROPIC_API_KEY` | blank | Enables Claude for digest curation and the standing portfolio. Use a key from the Anthropic Console. |
| `CLAUDE_MODEL` | `claude-opus-5-5` | Claude model for the digest and the portfolio. |
| `CLAUDE_EFFORT` | `xhigh` | One of `low`, `medium`, `high`, `xhigh`, `max`. Any other value falls back to `xhigh`. |
| `OPENAI_NANO_API_KEY` | blank | Digest fallback, headline translation, F1 filtering, channel summaries and meme checks. |
| `OPENAI_MINI_API_KEY` | blank | @mention chat and proactive posts. Chat replies that it is not configured without this key. |
| `OPENAI_MODEL` | `gpt-6-luna` | The OpenAI model for every OpenAI task. Both keys above use it. |
| `OPENROUTER_API_KEY` | blank | Free fallback for digest, translation and meme checks. The model is `google/gemma-4-31b-it:free`. |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Local Ollama server. Blank it, or blank `OLLAMA_MODEL`, to turn Ollama off. |
| `OLLAMA_MODEL` | `gemma4:26b` | Local model used for the digest and translation fallback. |
| `OLLAMA_TIMEOUT_SECONDS` | `180` | Timeout per Ollama request. |
| `OLLAMA_KEEP_ALIVE` | `10m` | How long Ollama keeps the model loaded. |
| `OLLAMA_NUM_CTX` | `8192` | Context window for Ollama requests. |
| `GEMINI_API_KEY` | blank | Gemini fallback for the digest and translation. |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Gemini model. |
| `GROQ_API_KEY` | blank | Last provider in the digest chain, and the fallback for @mention chat. |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Groq model. |

### Posting and behaviour

| Variable | Default | What it does |
|---|---|---|
| `DEFAULT_POST_TIME` | `08:30` | `HH:MM` in 24-hour time, Budapest time. The fallback single-slot setting, used before `/news_setup` is configured or when migrating older saved settings. |
| `DEFAULT_LANGUAGE` | `sk` | `sk` or `en`. New guilds start with this language. |
| `DATA_DIR` | `data` | Where the bot keeps its state. Docker sets it to `/app/data`. |
| `DISCORD_TEST_GUILD_ID` | blank | A server ID that gets slash commands at once. Global commands stay on. |
| `F1_ENABLED_GLOBAL` | `true` | Set to `false` to stop every F1 post without removing the channel bindings. |
| `DIGEST_CONTEXT_TTL_MINUTES` | `30` | How long the market data used for chat and proactive posts stays cached. |
| `PROACTIVE_WEEKDAY_MIN_MINUTES` / `_MAX_MINUTES` | `90` / `240` | Random gap between proactive posts on weekdays. |
| `PROACTIVE_WEEKEND_MIN_MINUTES` / `_MAX_MINUTES` | `240` / `480` | Random gap between proactive posts on weekends. |
| `PROACTIVE_MAX_POSTS_PER_DAY` | `6` | Hard cap on proactive posts per channel per local day. |
| `PROACTIVE_MAX_AGE_MINUTES` | `90` | Only messages newer than this are given to a proactive post as context. |
| `PROACTIVE_FAILURE_ALERT_THRESHOLD` | `3` | Logs a critical alert after this many failed proactive posts in a row. |
| `REDDIT_USER_AGENT` | `python:market-digest-bot:1.0 (by /u/your-reddit-username)` | Reddit asks for a unique, descriptive User-Agent. Set your own. |
| `MEMBER_PROFILES_ENABLED` | `false` | Writes a monthly AI profile of each active chat member. Off unless you turn it on, see the warning under Channel context. |

## AI provider chain

Each task tries its providers in order and stops at the first valid answer. A provider is skipped when its key or URL is blank.

| Task | Chain | If all fail |
|---|---|---|
| Digest curation | Claude → OpenAI (nano key) → OpenRouter → Ollama → Gemini → Groq | the digest is posted without AI curation |
| Headline translation | OpenAI (nano key) → OpenRouter → Ollama → Gemini → Groq | the original headlines are kept |
| Standing portfolio | Claude only | the stored portfolio is kept |
| @mention chat | OpenAI (mini key) → Groq | an error reply |
| Proactive chat | OpenAI (mini key) → Groq | the post is skipped |
| Channel summaries | OpenAI (nano key) | skipped |
| Meme check and caption | OpenAI (nano key) → OpenRouter | with no key, the meme is posted with the Reddit title |

Claude calls stream, send `output_config.effort` and a JSON schema, and opt into the server-side refusal fallback. Each Claude call logs its token counts and an estimated cost.

Digest curation is cached for an hour, so a second server that posts at the same slot reuses the first result.

Digest curation and translation ask OpenAI and Groq for a strict `json_schema` response, not loose JSON mode. This keeps the field names right, so a valid answer is not rejected and the next provider is not used by accident.

Chat uses the OpenAI Responses API with the `web_search` tool and reasoning effort `high`, then `medium`, then `low`, if a level is rejected. Groq has no web search, so its replies use a stricter prompt that forbids figures not present in the context.

## Digest

The digest is built in layers:

1. Curated RSS feeds are fetched first for macro, stock and crypto coverage.
2. A low-signal filter removes personal-finance advice, listicles, live-stream teasers and similar items.
3. If a category is still thin, Google News RSS is used as a fallback, limited to an allowlist of sources.
4. The AI chain ranks the items, removes duplicates, and writes a short overview and a short macro summary. Stock news is limited to 4 headlines and crypto to 3.
5. Slovak digests translate only the headlines that were selected.

News is fetched with a two-day lookback buffer (`DIGEST_FRESHNESS_BUFFER_DAYS` in `news_fetcher.py`), so `/news_now` still has items just after local midnight.

### Standing portfolio

The portfolio is one stored file per language (`DATA_DIR/recommendation_portfolio_<language>.json`), shared by every server.

- Claude reviews it at most once a day, after the first digest of the day. A failed review is not retried for two hours, and the old portfolio stays in place.
- The review sees the current picks with their prices, the last 10 reviews, recently closed picks, index and crypto snapshots, the day's headlines and the 7-day lookback.
- It uses a 5-year view. Each pick is `Buy`, `Reduce` or `Avoid`. A pick changes only when a new fact breaks its thesis, and every change names that fact.
- Estimates are total returns, not annual, for 1, 5 and 10 years, in a base case and a low-high range.
- Tickers are checked against Yahoo Finance quotes. Unknown tickers are dropped.
- Without `ANTHROPIC_API_KEY` no review runs, and the section is left out.

The portfolio is informational. It is not investment advice, and the bot does not trade.

## Chat and proactive posts

### @mention chat

When someone mentions the bot in a channel, it replies with:

- a **persona** from `iksAI/chat_persona.md` (or your `chat_persona.local.md`, see [Customising the personas](#customising-the-personas));
- the last 30 messages of the channel, fetched fresh each time;
- the market data block (indexes, movers and the latest digest, with an "as of" time);
- the channel context summaries;
- the `web_search` tool, used when a question needs live data.

If the reply would add nothing, the bot reacts with the server's `shiner` emoji, or with the text `:shiner:` if the server has no such emoji.

Chat can be turned off per channel with `/chat_disable` and back on with `/chat_enable`.

The persona is loaded once at startup, so the system prompt stays identical from one request to the next, which helps the provider's prompt cache.

### Grounding

Market statements are limited in three ways:

1. The market data block is injected into every chat and proactive prompt, with an "as of" time. It is cached per server for `DIGEST_CONTEXT_TTL_MINUTES`.
2. The persona's `## Factual Claims` section forbids stating a number, price, percentage, date or company action that is not in the context or a web search result. Opinions must be labelled as opinions.
3. A reply with a market claim that is not in the context needs a web search first.

### Proactive posts

When enabled for a channel, the bot reads the last 30 messages, decides whether it has something to add, and posts only if it does.

- Weekdays: a random gap of 90 to 240 minutes. Weekends: 4 to 8 hours.
- At most 6 posts per channel per local day.
- No posts between 00:00 and 07:00 Budapest time.
- The bot keeps a log of its own recent posts (`data/proactive_log/<channel_id>.json`). It keeps 7 days and gives the model the latest 20, so it does not repeat a point.
- The next fire time and the log survive restarts.

Enable it with `/chat_proactive_setup`, disable it with `/chat_proactive_disable`, and test it with `/chat_proactive_now`.

## Channel context

The bot keeps summaries of each channel's recent conversation and adds them to chat and proactive prompts.

| Section | Source | Kept |
|---|---|---|
| Last 14 days | daily summaries | 14 |
| Last 12 weeks | weekly summaries | 12 |
| Last 24 months | monthly summaries | 24 |
| Yearly | yearly summaries | all |
| Member profiles | a short description of each active member, see the warning below | refreshed monthly |

A daily job runs at 04:00 UTC and summarises the previous day, with gpt-6-luna through the nano key. Weekly, monthly and yearly summaries are built on Mondays, on the first of the month and on 1 January. On startup, a missed daily summary is caught up.

Each channel's file is `data/channel_context/<channel_id>.json`.

> **Warning: member profiles.** Once a month the bot writes a profile of each active member, from their messages. The profiles describe real people. It is off by default (`MEMBER_PROFILES_ENABLED`). Turn it on only for a server whose members know about it and agree to it. Do not publish the `data/` folder.

## Memes and subreddit feeds

`/meme_setup` posts memes from r/wallstreetbets. It creates a subreddit feed on the `wsb` source.

- A feed fires every 3 to 6 hours, with a random gap, and never between 00:00 and 07:00 Budapest time.
- Before posting, the bot checks the image with a vision model. Only memes get through. The same model writes a short caption.
- Each meme is posted once. The log is `data/meme_log/<channel_id>.json` and keeps 30 days.
- Without a usable AI key, the bot skips the check and posts the Reddit title as the caption.

`/subreddit_setup` binds a channel to a subreddit feed. The choices are `wsb` (memes) and `f1` (news from r/formula1). `/subreddit_disable`, `/subreddit_now` and `/subreddit_status` manage the bindings.

Reddit blocks requests with a generic User-Agent, so `REDDIT_USER_AGENT` must be unique and descriptive.

## Formula 1 digest

Bind a channel with `/f1_setup`. The bot then posts on a schedule that follows the race weekend, in Budapest time:

| Event | Fires at | Content |
|---|---|---|
| Preview | 24 hours before the first practice session | Breaking news, driver and constructor standings and the weekend schedule |
| Practice top 10 (FP1, FP2, FP3) | 30 minutes after each session | Fastest laps with the gap to the leader |
| Sprint qualifying and sprint | 30 minutes after each session | Classifications |
| Pre-qualifying news | 1 hour before qualifying and sprint qualifying | Breaking news only |
| Qualifying top 10 | 30 minutes after qualifying | Q1, Q2 and Q3 times |
| Race top 10 | 30 minutes after the race | Final classification with gaps |
| Updated standings | About 90 minutes after the race, retried for up to 3 hours | Drivers and constructors |

Each event is recorded once per season and round, so it does not fire twice.

Sources:

- [Jolpica-F1](https://api.jolpi.ca/ergast/f1/), the Ergast successor, for the calendar, standings and results.
- [OpenF1](https://openf1.org/) for practice and sprint-qualifying lap data.
- RSS feeds from Autosport, Motorsport.com, The Race, Formula1.com, PlanetF1 and RacingNews365.

With `OPENAI_NANO_API_KEY`, the bot removes off-topic items and translates the rest into Slovak. Without it, the items stay in English.

Slash commands: `/f1_setup`, `/f1_disable` (keeps the binding), `/f1_status` and `/f1_now event:<choice>`.

## Helper bot

The helper bot is a second bot built from the same code. It answers questions about the projects in your GitHub repositories, in your server. Start it with `BOT_PROFILE=helper`. It reads `.env.helper`, not `.env`.

- **Knowledge.** Each repository in `helper/repos.json` is downloaded as a tarball when its head commit changes. It is synced at startup and every `HELPER_REFRESH_HOURS`. Files are capped at 50 MB per repository.
- **Excluded files.** The sync skips `CLAUDE.md`, plan files, `private/`, `work/`, `build/`, `dist/`, `docs/archive/`, `docs/legal/`, `.env*` and anything with `secret` in its name. Add more per repository with `exclude`.
- **Private repositories** need a read-only `GITHUB_TOKEN` with contents access. Public repositories work without one.
- **Answers.** Claude runs a tool loop with five strict tools: search, read a file, list a folder, recent commits and search memory. It makes up to 8 rounds. It answers briefly, from what it finds, and when it cannot answer, it pings you.
- **Memory** (`DATA_DIR/helper/memory.json`). Your replies to questions are saved automatically, and so are your corrections to the bot's answers. Corrections rank highest, then your `/remember` answers, then plain replies. Newer entries win ties. The bot checks memory before it reads code.
- **Channel summaries** (`DATA_DIR/helper/channel_summaries/`). Each readable channel keeps four short texts: the last active day, the last 7 days, the last 30 days and the last 12 months. They are rewritten at 04:00 UTC, not appended. This needs `OPENAI_NANO_API_KEY`.
- **Limits.** One answer per user every 20 seconds and 40 per server per hour. The owner is exempt.
- **Budget.** `HELPER_DAILY_BUDGET_USD` (default `6`) caps the estimated Claude spend per UTC day. Past the cap, only the owner gets answers. `0` turns the cap off.
- **Overtime server panel** (optional). This keeps one card up to date in a read-only channel. It shows server status, live games, open lobbies, recent results and a top-10 leaderboard, all read from an Overtime server's public API. It can also show live counts in the bot's status and a status dot in the channel name. Turn it on with `HELPER_STATUS_CHANNEL_ID` and `HELPER_OVERTIME_URL`. See [docs/guides/helper-bot.md](docs/guides/helper-bot.md#overtime-server-panel).
- **When it answers.** On a mention, a reply to the bot, or a direct message. It ignores servers not listed in `HELPER_GUILD_IDS`. It never answers on your behalf when someone mentions or replies to you.

Discord setup for the helper: create a separate application, turn on **Message Content Intent**, turn off **Public Bot**, and invite the bot with the `bot` and `applications.commands` scopes. Give it View Channels, Send Messages, Send Messages in Threads, Read Message History and Add Reactions. Do not give it Mention Everyone.

Commands: `/helper_status` for everyone in the allowed servers, plus `/tz`, `/custom` and `/clear`, which add or remove a "(UTC+2)" suffix on your own nickname (the bot's role needs Manage Nicknames and must sit above the members). The owner also has `/helper_refresh`, `/remember`, `/forget` and `/memory_list`, plus the "Remember as answer" message command. When the Overtime panel is on, the owner also has `/status_panel_repost`.

## Slash commands

### News

- `/news_setup`: choose the channel, one or two post times in Budapest time, and the language.
- `/news_status`, `/news_now`, `/news_disable`, `/news_pause`, `/news_resume`.

### Chat

- `/chat_disable`, `/chat_enable`.
- `/chat_proactive_setup`, `/chat_proactive_disable`, `/chat_proactive_now`.

### Memes and subreddits

- `/meme_setup`, `/meme_disable`, `/meme_now`, `/meme_status`.
- `/subreddit_setup`, `/subreddit_disable`, `/subreddit_now`, `/subreddit_status`.

### Formula 1

- `/f1_setup`, `/f1_disable`, `/f1_status`, `/f1_now`.

Commands that change settings need the **Manage Channels** permission by default. A server admin can change this under **Server Settings → Integrations**.

Example:

```text
/news_setup channel:#market-digest first_time_24h:15:35 second_time_24h:21:55 language:English
```

The second time is optional. Times are in Budapest time.

Global commands take a while to appear in Discord. Set `DISCORD_TEST_GUILD_ID` to see them at once in one server.

## Offline scripts

Two manual tools live in `scripts/`. Neither runs in the bot. Both write to `data/`, which is git-ignored.

- `python scripts/scrape_history.py --guild <GUILD_ID> [--after YYYY-MM-DD] [--channel <CHANNEL_ID>]` downloads a server's channel history to `data/history_<guild_id>.json`, using `DISCORD_TOKEN`.
- `python scripts/build_profiles.py --input data/history_<guild_id>.json [--min-messages 20] [--sample 150] [--only a,b] [--resume]` writes a behaviour profile for each author, using OpenAI (`OPENAI_MINI_API_KEY`, or `OPENAI_NANO_API_KEY` if the mini key is blank).

> **Consent.** Use these scripts only on a server whose members know that their messages are analysed and agree to it. The profiles describe real people. Keep the output private, and never publish it.

The bot does not read either output. The persona file is the only persona source.

## Running from source

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
pip install -e .
cp .env.example .env             # Windows: Copy-Item .env.example .env
python -m market_digest_bot
```

Run the tests with:

```bash
pip install pytest
python -m pytest
```

For the helper bot, copy `.env.helper.example` to `.env.helper`, set `BOT_PROFILE=helper` and run `python -m market_digest_bot` again.

Before you push, run the public-data check:

```bash
python scripts/check_public.py          # staged files
python scripts/check_public.py --all    # every tracked file
```

## Deployment

The repository runs anywhere with Docker and Docker Compose. The guide is in [docs/guides/deployment.md](docs/guides/deployment.md).

- `docker-compose.yml` defines the `bot` service for the news bot, and a `helper` service behind a profile.
- Data lives in a volume: `${DATA_PATH:-./data}` for the news bot and `${HELPER_DATA_PATH:-./data-helper}` for the helper.
- `.env` and `.env.helper` are read by compose. Neither is copied into the image.
- `deploy.sh` copies the code to a server over `scp`, rebuilds the image and restarts the containers. It reads `DEPLOY_HOST` and `DEPLOY_PATH` from `.deploy.env`, which is git-ignored. It starts the helper only when `.env.helper` has the token, owner ID and guild IDs.
- Run one container per Discord token. Two containers with the same token both answer the same events.

## Customising the personas

The repository ships samples. Copy each one and edit the copy. The local copy wins, and it is git-ignored.

| Sample | Your copy |
|---|---|
| `iksAI/chat_persona.md` | `iksAI/chat_persona.local.md` |
| `src/market_digest_bot/helper/persona.md` | `src/market_digest_bot/helper/persona.local.md` |
| `src/market_digest_bot/helper/repos.json` | `src/market_digest_bot/helper/repos.local.json` |

The helper persona takes `{owner}`, which is replaced with the owner's Discord display name.

## Data sources

- Curated RSS feeds: CNBC, MarketWatch, the ECB press releases, Yahoo Finance headlines, CoinDesk, Cointelegraph and Decrypt.
- Google News RSS, as a fallback for thin categories.
- Yahoo Finance screener and chart data for the index snapshots and top movers.
- Reddit RSS for the meme and subreddit feeds.
- Jolpica-F1, OpenF1 and the F1 RSS feeds listed above.
- AI providers: Anthropic, OpenAI, OpenRouter, Google Gemini, Groq and a local Ollama server, as configured.

## Credits and legal

Iks News is an unofficial project. It is not affiliated with, endorsed by or sponsored by Discord, OpenAI, Anthropic, Google, Groq, OpenRouter, Reddit, Yahoo, CNBC, MarketWatch or any other data source. All trademarks and content belong to their owners. Headlines and quotes come from the feeds. Market data is for information only, not investment advice.

Read the terms of every service you connect, including the Discord, Reddit and data-provider terms, before you run the bot.

</details>

Code is under the [MIT licence](LICENSE) (c) 2026 Matus Riedl.
