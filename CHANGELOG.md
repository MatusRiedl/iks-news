# Changelog

What changed in each version.

## Unreleased

- **The helper bot reads attached files.** Screenshots go to Claude as images; text and log files (including the `message.txt` Discord makes from a long paste) go in as text. It also reads the files on the message a question replies to, or, when neither has any, files anyone posted in the channel in the last hour (the asker's own first). Up to 4 files per question. The bot says which files it could not open. See "Attached files" in `docs/guides/helper-bot.md`.

## 1.0.0 (2026-11-01)

The first public release. The bot, the helper bot and the chat persona, with the setup guides in `docs/guides/`.

### What is new

- **Daily news digest.** Posts at the times you choose, in Slovak or English. It covers macro, stock and crypto headlines, index snapshots and the top gainers and losers. Each server gets its own schedule and channel.
- **AI provider chain.** Digest curation runs Claude first, then OpenAI, OpenRouter, a local Ollama model, Gemini and Groq. Each step falls back to the next one. If all of them fail, the digest is posted without AI.
- **Standing 5-year portfolio.** One portfolio per language, reviewed by Claude at most once a day. A pick changes only when its long-term thesis breaks, and every change names the reason.
- **@mention chat persona.** Replies in a persona you define, with OpenAI's web search for questions that need live data. Falls back to Groq when OpenAI fails.
- **Proactive posts.** The bot can post into a channel without being mentioned, within daily and time-of-day limits. It stays silent when it has nothing new to add.
- **Channel context.** Daily, weekly, monthly and yearly summaries of each channel, kept on disk and added to chat prompts.
- **Memes and subreddit feeds.** Memes from r/wallstreetbets, checked by AI before they are posted, plus subreddit feeds for r/formula1.
- **Formula 1 digest.** A preview before each race weekend, classifications after each session and updated standings after the race.
- **Helper bot.** A second bot that answers questions from the GitHub repositories you list. It keeps a memory of your answers, rolling channel summaries and a daily spend cap.
- **Docker.** `docker-compose.yml` runs the news bot and, behind a profile, the helper bot. `deploy.sh` copies the code to a server.

**Member profiles are opt-in.** The monthly profile of each active chat member only runs with `MEMBER_PROFILES_ENABLED=true`.
