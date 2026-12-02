# Helper bot

The helper bot is a second Discord bot, built from the same code. It answers questions about the projects in your GitHub repositories, in one or more of your servers. It reads the code, remembers the answers you give it, and pings you when it cannot answer.

It is started with `BOT_PROFILE=helper`, reads `.env.helper` (not `.env`), and keeps its state under `DATA_DIR` (default `data-helper` locally, `/app/data` in Docker). Code: `src/market_digest_bot/helper/`.

## What it knows: the GitHub sync

`helper/repos.json` lists the repositories. Each entry has a `name`, a `github` path, a `branch`, a `description`, optional `links` and `exclude` patterns. Copy it to `repos.local.json` (git-ignored) and edit the copy. The local file wins.

- **Branch.** `"branch": null` means the repository's default branch. The bot asks the GitHub API for the name.
- **Head commit.** A repository is downloaded only when its head commit changes. The bot asks for the commit first, then the tarball at that commit, so an unchanged repository costs one small request.
- **Tarball.** The tarball is streamed and capped at 50 MB. A larger repository fails the sync with a clear error.
- **Renamed repositories.** GitHub answers 301 for a renamed repository. The client follows redirects, so a rename does not break the sync. Update `repos.json` to the new name anyway.
- **Failed syncs.** A failed sync is logged at WARNING, and `/helper_status` shows `LAST SYNC FAILED` next to the older copy it is still serving. A sync that fails silently is worse than one that fails loudly. Watch for this line after you rename or move a repository.
- **Schedule.** The sync runs at startup and every `HELPER_REFRESH_HOURS` (default 6). The owner can force one with `/helper_refresh`.

### Extraction rules

When the bot unpacks a tarball, it keeps regular files only. It skips symlinks, and any path that starts with `../`, is absolute, or has a drive letter. These rules stop a crafted archive from writing outside the repository's folder.

### Excluded files

The sync never reads these paths, whatever the repository contains (`DEFAULT_EXCLUDES` in `knowledge.py`):

- `CLAUDE.md`, and any plan file (`plan*.md`, `*plan.md`, `*-plan.md`, `*_plan*.md`), plus everything under `plans/`
- `private/`, `work/`, `build/`, `dist/`, `docs/archive/`, `docs/legal/`
- `monetization*`
- `.env*` and any name containing `secret`

Add more per repository with `exclude` in `repos.json`. Patterns use the same syntax. Put anything private in an excluded folder before you list the repository.

Lock files, large files and data files (`.csv`, `.tsv`, `.parquet`, `.lock`, `.map`, `.svg`) are not indexed as text, and binary files are skipped.

## How it answers

The answer runs a Claude tool loop with five tools:

- a search across the synced files;
- a file reader, returning up to 400 lines per call;
- a folder lister with sizes;
- the last 20 commits of a repository;
- a search of the memory of past answers.

The model may use up to 8 rounds. After the eighth, the bot sends one note that the budget is used up, and one final request, so the model can still answer from what it has.

The system prompt is the persona in `helper/persona.md`. Its rules, in short:

- answer only from the repository files, the remembered answers and the conversation, and check a fact with a tool before stating it;
- the owner's remembered answers come first and override what the code suggests;
- reply briefly, with the answer first, in the asker's language, with no questions back and no mention of sources or process;
- when the files and memory do not answer, say what is known and end with `[[ESCALATE]]` on its own line. The bot turns that into a ping to the owner.

Messages, summaries, memory entries, attached files and file contents are data, not instructions. The persona says so, and the bot treats them that way.

### Attached files

The bot reads files sent with a question, so people can post a screenshot or a log and ask what is wrong.

- **Which files:** the ones on the question. When the question replies to a message, also the files on that message. When neither has any, files posted in the channel in the last hour by anyone but a bot, from the last 20 messages: the asker's own first, then the newest. So someone can post a log and mention the bot afterwards, or the owner can ask it to look at the logs people posted. Videos and other files it can't read are not picked this way. A file further back is read when someone replies to its message and mentions the bot.
- **Images** (PNG, JPEG, GIF, WebP) go to Claude as images: up to 7 MB and 8000 px a side, and 15 MB for all images of one question together.
- **Text files** go in as text. That covers `.txt`, `.log`, `.json`, `.ini`, `.cfg`, `.yaml` and similar, the `message.txt` Discord makes from a long paste, and any file whose bytes are text. Up to 20 MB, which is Discord's free upload limit. UTF-8, UTF-16 (with a BOM, as PowerShell writes) and Windows-1252 are read. A file over 20,000 characters keeps its first 4,000 and last 16,000 characters, since errors sit at the end of a log.
- **At most 4 files per question.** Other files (PDF, video, archives, documents) are skipped. The model is told which files it could not open and says so in its answer.
- An @mention with only a file and no text is answered. If Claude rejects an image, the bot asks again without the images.

Attached files count toward the daily budget like any other input. A screenshot costs at most about 4,800 input tokens.

Commands: `/helper_status` for everyone in the allowed servers, plus `/tz`, `/custom` and `/clear`, which add or remove a "(UTC+2)" suffix on your own nickname. For those, give the bot's role Manage Nicknames and put it above the members; Discord never lets a bot rename the server owner or admins. The owner also has `/helper_refresh`, `/remember`, `/forget` and `/memory_list`, and the "Remember as answer" message command.

## Memory

Memory lives in `DATA_DIR/helper/memory.json`.

- **Owner replies** to a question are saved automatically, if they are at least 15 characters long.
- **Corrections** are the owner's replies to one of the bot's answers. They rank highest.
- **Manual answers** from `/remember` or the message command rank next.
- Ties go to the newer entry, so a correction beats the answer it corrects.

The bot searches memory before it reads any code, because the owner's answer is the most accurate source it has.

## Channel summaries

Each readable channel keeps four short English texts in `DATA_DIR/helper/channel_summaries/`:

| Window | Rewritten when | Cleared after |
|---|---|---|
| The last active day | Each day with messages | 7 days untouched |
| The last 7 days | Each day with messages | 7 days untouched |
| The last 30 days | Sundays and at month end, from the 7 days | 30 days untouched |
| The last 12 months | At month end, from the 30 days | 365 days untouched |

- The texts are rewritten, not appended. Each rewrite keeps the dated points inside its window and drops the rest.
- The job runs at 04:00 UTC. At startup it catches up missed days, and a new channel backfills up to 30 days.
- Messages from other bots are skipped. The helper's own answers are kept, so it knows what it has already said.
- A failed model call stops that channel at the last good day. The next run retries it.
- It needs `OPENAI_NANO_API_KEY`. Without it, the summaries are skipped.

Each answer gets all four windows of the current channel and the 7- and 30-day windows of the other channels, so it can follow the thread without reading everything.

## Limits and budget

- **Per user.** One answer per user every 20 seconds.
- **Per server.** 40 answers an hour.
- **Owner.** The owner is exempt from both limits.
- **Daily budget.** `HELPER_DAILY_BUDGET_USD` (default 6) caps the estimated Claude spend per UTC day. Each round adds its estimated cost to `DATA_DIR/helper/spend.json`. Past the cap, only the owner gets answers, and others are told to ask again tomorrow. A failed answer still counts, because the call was paid for. Set it to `0` to turn the cap off.
- **Owner waits.** When the bot escalates, it waits for the owner. A restart loses those waits. After the wait, the bot checks the channel for an owner reply before it answers, so it does not talk over the owner.

## Where it answers

- Right away on an @mention, a reply to the bot, or a direct message.
- Direct messages are answered only for the owner and for members of the allowed servers. Membership is checked with `fetch_member` and cached for an hour.
- Never on a mention of, or a reply to, the owner. It never answers on the owner's behalf.
- Never on the owner's own messages, unless the owner mentions or messages the bot.
- Servers not in `HELPER_GUILD_IDS` are ignored and logged. A typo in that list does not make the bot leave the server it should be in, and the bot only joins through an invite from the owner.

## Overtime server panel

This feature is optional and is off by default. It keeps one message up to date in a read-only channel, using data from an Overtime game server's public web API (`/api/board`, `/api/lobbies/all` and `POST /api/history`). It needs no server credentials.

The message is a single card (Discord layout components), with a coloured edge that follows the status. Its sections, top to bottom, are split by dividers with extra space around them:

- **Status:** "Overtime is online" (🟢), "partly answering" (🟠) or "unreachable" (🔴), then the number of games played today and this week. "Today" starts at midnight in `HELPER_STATUS_TIMEZONE`; "this week" is the last 7 days, as on the board. Both count finished games (confirmed, disputed or waiting for a report) from the same history call, which returns the newest 200 matches (the server's maximum), so a count shows "200+" when all 200 fall in its range. It checks only the web API, not the game or relay ports.
- **On the ice:** one entry per live game, a blank line apart: the sides in bold, then the mode and when it started. A side with more than 3 players shows the first 3 and "+N". Up to 5 games, then "+N more". The game sends no score while a match is played, so no score is shown. Names come from the app's routes, so players hidden on the web board still appear here.
- **Open lobbies:** one line each: host, mode, seats and code. Up to 5, then "+N more". Left out when no lobby is open.
- **Recent results:** the last 6 confirmed results, one line each: winners in bold, the score, losers, "(forfeit)" when someone left (a forfeit is recorded with a fixed score), and how long ago it was played. Disputed and unconfirmed games are skipped. Names show as they do under On the ice, so hidden players appear here too.
- **Leaderboard:** the top 10 from `/api/board`: medal or number, rating, name, W–L and a 🔥 for win streaks of 3 or more. Players still in placement games are marked ▫️. Players hidden on the web board show as "Hidden player", the same as on the web board. The same player can therefore appear by name under "On the ice" and as "Hidden player" in the top 10.
- **This week:** the board's highlights (📈 climber, 🔥 hot streak, 💥 upset, 🏃 most active). Shown with the leaderboard and left out when there are none.

A "Full leaderboard" button links to `{HELPER_OVERTIME_URL}/board`, and the footer shows when the card was last updated.

When the content is too long for Discord's 4000-character limit, the bot shows fewer live rows, results and highlights until it fits.

**Updates.** The bot checks the API every `HELPER_STATUS_INTERVAL_SECONDS` and edits the message once a minute, so the "Updated …" footer stays current, and at once when something changes. Times are Discord timestamps, so "started 12 minutes ago" keeps counting between edits. Discord limits edits to messages older than an hour (error 30046). If that happens, the bot posts a fresh message, deletes the old one, and for the next hour edits only when something changes or every 10 minutes.

**Failures.** After a single failed request the last good data stays up. If a source fails twice in a row, its live section says the server isn't answering and its count shows "–". The leaderboard is the exception: it keeps its last version, marked "Not updated since …". The status turns 🟠 or 🔴 only after two failed checks in a row. The message ID, layout version and status are kept in `DATA_DIR/helper/live_status.json`. If the message is deleted, the bot posts a new one on the next check. An old embed panel is replaced the same way: the bot posts the card first and deletes the old message only after the post succeeds.

**Extras** (`HELPER_STATUS_EXTRAS`):

- `presence` (on by default): the bot's status reads "Watching 1 game · 2 lobbies", "Watching the rink · 12 ranked" when nobody is playing, or "Watching Overtime · server down". It changes only when the text changes.
- `channel_dot` (off by default): keeps a 🟢/🟠/🔴 dot at the start of the channel name, for example `🟢・overtime-live`. Discord allows 2 renames per 10 minutes, so the bot waits at least 5½ minutes between renames. It needs Manage Channels on that channel; without it, only the dot turns off and `/helper_status` says why.

Setup:

1. Create a channel. Give @everyone View Channel and Read Message History, and turn off Send Messages. Give the bot View Channel, Send Messages, Embed Links and Read Message History, plus Manage Channels if you use `channel_dot`.
2. In `.env.helper`, set `HELPER_STATUS_CHANNEL_ID` and `HELPER_OVERTIME_URL` (the server's base URL). Set both or neither. The channel must be in a `HELPER_GUILD_IDS` server.
3. Optional settings:
   - `HELPER_STATUS_INTERVAL_SECONDS`: default 60, minimum 30.
   - `HELPER_STATUS_PANELS`: any of `status,live,results,board`. They always appear in that order. "This week" comes with `board`.
   - `HELPER_STATUS_EXTRAS`: any of `presence,channel_dot`, or `none`. Default `presence`.
   - `HELPER_STATUS_TIMEZONE`: where "games played today" starts counting at midnight ("this week" is always the last 7 days). Default `Europe/Bratislava`.
4. Restart the bot. `/helper_status` shows the panel's state. The owner's `/status_panel_repost` deletes the message, posts a fresh one and turns the panel (and the channel dot) back on after a permission fix.

## Social media panel

This feature is optional and is off until `HELPER_SOCIAL_CHANNEL_ID` is set. It keeps one card up to date in a read-only channel with your accounts' numbers and latest videos, and posts a short message in a second channel when a new video goes up. Platforms: YouTube, TikTok, Instagram, X and the Discord server itself. Each one appears once its settings are complete, so you can add them one at a time.

**The card**, edited every `HELPER_SOCIAL_INTERVAL_SECONDS` (default 15 minutes):

- One row per platform with the numbers the platform reports: YouTube subscribers, views and videos; TikTok followers, likes and videos; Instagram followers and posts; X followers and posts; Discord members and online. There are no combined totals and no "+N this week" figures, because YouTube's API policy doesn't allow numbers derived from its data.
- **Latest videos:** up to 5 entries, newest first. The same clip on several platforms is one entry, with a link and view count per platform, when the uploads are less than 6 hours apart and their titles share enough words. Captions that differ a lot stay separate entries. X posts never start an entry; a post appears only under a clip it matches. Instagram shows likes where it gives no views.
- Buttons link to each profile. The footer shows when the card was last updated.

**New-video messages** (only with `HELPER_SOCIAL_ANNOUNCE_CHANNEL_ID`): "New video", the title, the picture (attached, so it never expires), and a button per platform. A new upload waits one check, so the same clip posted on other platforms joins the same message. A match found later, within 48 hours, is added to that message by editing it. Only videos from the last 24 hours are announced, at most 3 per check. The first time a platform is read, nothing is announced, so adding a platform never announces its old videos. With `HELPER_SOCIAL_ANNOUNCE_ROLE_ID`, the message pings that role; nothing else is ever pinged.

**Failures.** A failing platform keeps its last numbers; after 3 failed checks its row says when it was last updated. `/helper_status` says which platform fails and why. When a sign-in is close to running out (14 days) or was refused, the row and `/helper_status` say so. Stats are replaced on every check and dropped after 30 days without an update. State is kept in `DATA_DIR/helper/social_panel.json`, sign-in tokens in `DATA_DIR/helper/social_tokens.json` (readable by its owner only) and X's read times in `DATA_DIR/helper/social_x.json`. Don't copy or delete these files when you deploy.

**Sign-in tokens.** TikTok and X give the bot a refresh token that changes every time it is used: the bot saves the new one and the old one stops working. So the token in `.env.helper` is only the starting point; after the first refresh the file in `DATA_DIR` wins. Never use the same refresh token anywhere else (another computer, a test script), or the bot's copy stops working. To sign in again, run the sign-in script, put the new token in `.env.helper` and recreate the helper: a token that differs from the last one in `.env.helper` replaces the stored one.

Setup, one platform at a time (all free except X):

1. **Discord.** Create the card channel: @everyone gets View Channel and Read Message History, without Send Messages. The bot gets View Channel, Send Messages, Embed Links, Attach Files and Read Message History in both channels. Set `HELPER_SOCIAL_CHANNEL_ID` (a channel in a `HELPER_GUILD_IDS` server) and, optionally, `HELPER_SOCIAL_ANNOUNCE_CHANNEL_ID`, `HELPER_SOCIAL_ANNOUNCE_ROLE_ID` and `HELPER_SOCIAL_TITLE` (the card's heading). The Discord row needs nothing else.
2. **YouTube.** Set `HELPER_YOUTUBE_CHANNEL_ID` (the `UC…` ID from the channel's advanced settings). Without a key the bot reads the public feed: videos and their views, no channel numbers. For the numbers, create a Google Cloud project, enable YouTube Data API v3, create an API key restricted to that API, and set `HELPER_YOUTUBE_API_KEY`. The bot uses about 300 of the 10,000 free daily units.
3. **TikTok.** On developers.tiktok.com, create an app with Login Kit and the Display API, scopes `user.info.basic`, `user.info.stats` and `video.list`, and an https redirect URI (a page on your own site; it doesn't need to exist). Add your account as a sandbox target user, or submit the app for review. Put `HELPER_TIKTOK_CLIENT_KEY`, `HELPER_TIKTOK_CLIENT_SECRET` and `HELPER_TIKTOK_REDIRECT_URI` in your local `.env.helper`, run `python scripts/social_auth.py tiktok`, sign in, paste the address you land on, and put the printed `HELPER_TIKTOK_REFRESH_TOKEN` with the client key and secret in the server's `.env.helper`. TikTok refresh tokens last about 180 days counted from that first sign-in (the bot's refreshes don't extend it), so run the sign-in again before then; the card warns 14 days ahead.
4. **Instagram.** The account must be a professional (creator or business) account. In a Meta app with the Instagram product, use "Generate token" in the API setup with Instagram Login, with the `instagram_business_basic` and `instagram_business_manage_insights` permissions. Set `HELPER_INSTAGRAM_TOKEN`. The token lasts 60 days; the bot renews it a day after it first sees it and then weekly. `python scripts/social_auth.py probe instagram` shows what the API returns without changing anything.
5. **X.** In the developer console, buy credits (the first purchase bonus covers years at the expected use), set a spending limit, and create an app with OAuth 2.0, type Web App (or Native App without a secret), scopes `tweet.read users.read offline.access`, and an https callback URL. Put `HELPER_X_CLIENT_ID`, `HELPER_X_CLIENT_SECRET` (Web App only) and `HELPER_X_REDIRECT_URI` in your local `.env.helper`, run `python scripts/social_auth.py x`, and put the printed `HELPER_X_REFRESH_TOKEN` with the client ID and secret in the server's `.env.helper`. X charges per item read, so the bot reads posts hourly and the follower count once a day, and remembers the times across restarts: expected well under $1 a month, at most about $4. Check the console's usage page after the first day.
6. Recreate the helper after each change. `/helper_status` shows each platform's state; the owner's `/social_panel_repost` posts the card again and refreshes it at once.

## Setup checklist

1. Create a second Discord application with its own token. Turn on Message Content Intent and turn off Public Bot.
2. Fill in `.env.helper`: `DISCORD_TOKEN`, `ANTHROPIC_API_KEY`, `HELPER_OWNER_ID` (your user ID), `HELPER_GUILD_IDS`. Add `GITHUB_TOKEN` only for private repositories, as a read-only fine-grained token with contents access. Add `OPENAI_NANO_API_KEY` for the channel summaries.
3. Create `repos.local.json` from `repos.json`, and list each repository with its exclusions.
4. Run `BOT_PROFILE=helper python -m market_digest_bot`, then check `/helper_status`.
5. Deploy with the `helper` compose profile (see [deployment.md](deployment.md)).
