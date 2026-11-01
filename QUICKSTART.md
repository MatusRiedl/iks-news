# Quick start

**Iks News** is a Discord bot. It posts a daily market digest to a channel, answers @mentions with a persona, and can run a second bot that answers questions about your GitHub repositories. This guide takes you from nothing to a running bot.

## You need

- Python 3.11 or newer, or Docker with Docker Compose.
- A Discord account and a server where you can manage channels.
- Optional: an API key from [Anthropic](https://console.anthropic.com/), [OpenAI](https://platform.openai.com/) or another provider in the [AI provider chain](docs/guides/ai-providers.md).

## Set up the Discord bot (once)

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and choose **New Application**.
2. Open **Bot**, then **Reset Token**, and copy the token. Keep it private. Anyone with the token can run your bot.
3. On the same page, turn on **Message Content Intent**. The bot needs it for @mention chat.
4. Open **OAuth2**, then **URL Generator**. Tick the scopes `bot` and `applications.commands`.
5. Under bot permissions, tick **View Channels**, **Send Messages**, **Read Message History** and **Embed Links**. Embed Links is needed for meme images.
6. Copy the generated URL, open it in a browser, and invite the bot to your server. You need the **Manage Server** permission to do this.

The [Discord bot setup guide](docs/guides/discord-bot-setup.md) explains each setting.

## Install and configure

1. Clone the repository and open it in a terminal.

   ```bash
   git clone https://github.com/<your-account>/iks-news.git
   cd iks-news
   ```

2. Create a virtual environment and install the project.

   ```bash
   python -m venv .venv
   source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
   pip install -e .
   ```

3. Copy the example settings file.

   ```bash
   cp .env.example .env             # Windows PowerShell: Copy-Item .env.example .env
   ```

4. Open `.env` and set `DISCORD_TOKEN` to the token from step 2 of the Discord setup. Add `ANTHROPIC_API_KEY` or `OPENAI_NANO_API_KEY` if you have one. Leave the rest as they are for now.

## Run the bot

1. Start the bot.

   ```bash
   python -m market_digest_bot
   ```

   The log should show the bot logging in. Stop it with `Ctrl+C`.

2. In your server, run the slash command to set up the digest. Choose the channel and the time in Budapest time, in 24-hour format.

   ```text
   /news_setup channel:#news first_time_24h:08:30
   ```

3. Run `/news_now` to post a digest immediately and check the result.

Global slash commands can take a while to appear. For instant commands in one server, set `DISCORD_TEST_GUILD_ID` in `.env` to that server's ID.

## Turn on chat and posts (optional)

- `/chat_proactive_setup channel:#chat` enables proactive posts in a channel. Test it with `/chat_proactive_now`.
- `/meme_setup channel:#memes` posts memes. Test it with `/meme_now`.
- `/f1_setup channel:#f1` posts the Formula 1 digest.

Chat needs `OPENAI_MINI_API_KEY` in `.env`. Without it, the bot replies that chat is not configured.

## Run with Docker

1. Make sure `.env` is in the project folder and `DISCORD_TOKEN` is set.
2. Build and start the news bot.

   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```

3. Stop the bot from your local machine before you run it on a server. Two copies with the same token both answer the same events.

The [deployment guide](docs/guides/deployment.md) covers a server, data volumes and the deploy script.

## Set up the helper bot (optional)

The helper bot is a second bot with its own Discord application, token and settings.

1. Create a second Discord application for the helper. Turn on **Message Content Intent** and turn off **Public Bot**.
2. Invite it with the `bot` and `applications.commands` scopes. Give it View Channels, Send Messages, Send Messages in Threads, Read Message History and Add Reactions. Do not give it Mention Everyone.
3. Copy `.env.helper.example` to `.env.helper` and fill in the token, `ANTHROPIC_API_KEY`, `HELPER_OWNER_ID` (your Discord user ID) and `HELPER_GUILD_IDS` (the server IDs it may work in).
4. List your repositories in `src/market_digest_bot/helper/repos.local.json`. Copy `repos.json` to that name and edit it. Add a `GITHUB_TOKEN` in `.env.helper` only for private repositories.
5. Run the helper locally with `BOT_PROFILE=helper python -m market_digest_bot`. On Windows PowerShell, set `$env:BOT_PROFILE = "helper"` first. With Docker, `docker compose --profile helper up -d --build` starts it once `.env.helper` is filled in.
6. In a server the helper can see, mention the bot with a question about one of your repositories.

The [helper bot guide](docs/guides/helper-bot.md) explains the sync, the limits and the spend cap.

## Help

- Check the log for the line that explains the problem.
- The [guides](docs/guides/) cover each part in more detail.
- Open an issue on the repository if something here does not work.
