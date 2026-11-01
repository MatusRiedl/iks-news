# Discord bot setup

This guide covers the Discord side of Iks News: the application, the intents, the invite, slash commands, mentions and the welcome image. The steps are for the Discord Developer Portal as it works in late 2026. Screens move, so the names of the settings are what matters.

## 1. Create the application

1. Open the [Developer Portal](https://discord.com/developers/applications) and choose **New Application**.
2. Open **Bot** and add a bot user if the page asks for one.
3. Choose **Reset Token**, copy the token once, and store it in `.env` as `DISCORD_TOKEN`. Never commit it. If it leaks, reset it at once, because the old one stops working.

Run the news bot and the helper bot as two separate applications, each with its own token. Two processes must never share one token (see [deployment.md](deployment.md)).

## 2. Turn on the message intent

The news bot reads @mentions, so it needs the **Message Content** intent. Two places must agree:

- In the portal, under **Bot → Privileged Gateway Intents**, turn on **Message Content Intent**. Without this, Discord sends the bot empty message text.
- In the code, `bot.py` sets `intents.message_content = True` when it builds the client. The helper bot does the same.

The helper bot also needs **Message Content Intent** on, and **Public Bot** off. Public Bot off means only the owner of the application can add it to a server.

## 3. Invite the bot

Under **OAuth2 → URL Generator**:

- Scopes: `bot` and `applications.commands`. `applications.commands` is a scope, not a permission. It lets the bot register slash commands.
- Bot permissions for the news bot:
  - View Channels
  - Send Messages
  - Read Message History (the bot reads the last 30 messages for chat and proactive posts)
  - Embed Links (meme images)
  - Add Reactions (the `shiner` reaction used when the bot has nothing to add)
- Bot permissions for the helper bot: View Channels, Send Messages, Send Messages in Threads, Read Message History and Add Reactions. It needs no more than that, so do not give it **Mention Everyone**.

Open the generated URL, pick the server, and confirm. Whoever adds the bot needs the **Manage Server** permission.

## 4. Slash commands

The bot registers its commands with `tree.sync()` when it starts.

- Without a test guild, the commands are global. Discord can take a while to show new or changed global commands.
- Set `DISCORD_TEST_GUILD_ID` to one server ID. The bot then syncs its commands to that server at once, while global commands stay on everywhere. Use this for development.
- Commands that change settings carry `default_permissions(manage_channels=True)`. A server admin can change who may run them in **Server Settings → Integrations**.
- The news bot's commands carry `guild_only()`, so they do not appear in direct messages. The helper syncs its commands only to the servers listed in `HELPER_GUILD_IDS`.

If a command is missing, check the `tree.sync` line in the log, then try the test guild.

## 5. Mentions and allowed mentions

The bot must not ping people by accident. Discord lets you limit what a message may ping, through `allowed_mentions`.

- News bot: `AllowedMentions(everyone=False, roles=False, users=True, replied_user=True)`. It can ping users and the person it replies to, never `@everyone` or roles.
- Helper bot: the default is `AllowedMentions.none()`. Only an escalation, or the failure message, allows a ping, and then only of the owner.

Reading mentions: the helper bot reads the mentions from the raw message fields (`raw_mentions` and `raw_role_mentions`), not from the displayed text. Discord's automatic ping when someone replies to the bot does not count as a mention. The bot's own managed role counts as a mention, because the autocomplete sometimes inserts it.

## 6. Message length

Discord rejects messages over its length limit. The helper bot splits long answers, and keeps code fences intact when it does. Split on paragraph or line breaks where you can, and never inside a code block, or the rest of the message renders wrongly.

## 7. Welcome image (optional)

A welcome image is a picture posted to a channel, usually made once and reused. The method the author used:

- Gather the facts first, from the project's own README, website and app. Write each fact down with its source (a file path or a URL). Do not put a claim in the image that you cannot point to. This matters most for numbers, dates and feature lists.
- Keep the working notes out of the repository. The notes in this project's `docs/notes/` are git-ignored for that reason.
- Design the image as a plain HTML file with the project's colours and font as CSS variables. Then render it to a PNG with a headless browser, for example `msedge --headless --screenshot --window-size=1280,720 welcome.html`. Chrome accepts the same flags. Check the result at the size Discord will show it.
- Re-render after every text change, and look at the PNG, not the HTML, before you post it.

## Checklist

- [ ] Bot token stored only in `.env` or `.env.helper`
- [ ] Message Content Intent on in the portal and in the code
- [ ] Scopes `bot` and `applications.commands`
- [ ] Permissions listed in section 3
- [ ] Helper: Public Bot off, Mention Everyone not granted
- [ ] `/news_setup` answers in the server after a restart
