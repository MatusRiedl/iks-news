# Deployment

This guide runs Iks News on a server with Docker Compose. It works on any Linux VPS, or any machine that stays online. The examples use `/opt/market-digest-bot` as the folder on the server, but any path works.

## What runs

`docker-compose.yml` defines two services, built from the same image:

| Service | Starts | Data |
|---|---|---|
| `bot` | always | `${DATA_PATH:-./data}` mounted at `/app/data` |
| `helper` | only with `--profile helper` | `${HELPER_DATA_PATH:-./data-helper}` mounted at `/app/data` |

Both use `restart: unless-stopped`, so they come back after a crash or a reboot, but not after `docker compose stop`. Both set `TZ=Europe/Budapest`, and both write logs as JSON files, rotated at 10 MB with 3 files kept.

The helper service sets `BOT_PROFILE=helper` and reads `.env.helper`. It uses `pull_policy: never`, so compose uses the image the news bot built instead of pulling one.

The container names come from `container_name` in `docker-compose.yml`. Change them to suit your project. `deploy.sh` does not depend on the names.

## Files on the server

```
/opt/market-digest-bot/
  src/                     code, copied by deploy.sh
  iksAI/                   chat persona, copied by deploy.sh
  pyproject.toml, README.md, Dockerfile, docker-compose.yml, .dockerignore
  .env                     news bot secrets, created once on the server
  .env.helper              helper secrets, created once on the server, if you run the helper
  data/                    news bot state, never copied from your machine
  data-helper/             helper state, never copied from your machine
```

`.env` and `.env.helper` are never in the image. `.dockerignore` excludes them, and compose reads them at runtime with `env_file`.

## The Dockerfile

- It starts from `python:3.12-slim`, sets the time zone, and installs the dependencies from `pyproject.toml` first, so the layer is cached while only code changes.
- It copies `src/` and `iksAI/` after that, and sets `PYTHONPATH=/app/src`. The package installed in the first step holds only metadata, and Python loads the real source from `src/`.
- It needs `README.md` in the build context, because `pyproject.toml` names it as the readme. Do not delete it.
- Its command is `python -m market_digest_bot`. `__main__.py` chooses the helper or the news bot from `BOT_PROFILE`.

## Set up a server

1. Install Docker and the Compose plugin on the server.
2. Create the folder and put the project files in it (or let `deploy.sh` do it, below).
3. Create `.env` from `.env.example`, with at least `DISCORD_TOKEN`. Leave `OLLAMA_BASE_URL` and `OLLAMA_MODEL` blank on a server without a local model. Compose sets `DATA_DIR` itself, and its `environment` block overrides anything in `.env`.
4. Create `.env.helper` from `.env.helper.example` if you run the helper.
5. Start the news bot.

   ```bash
   cd /opt/market-digest-bot
   docker compose up -d --build
   docker compose logs -f
   ```

Keep the `.env` files readable only by the account that runs Docker, for example with `chmod 600`. Anyone who can read them can run your bots.

## Deploy a change with deploy.sh

`deploy.sh` runs from your own machine. It copies the code to the server and restarts the containers.

1. Copy `.deploy.env.example` to `.deploy.env` (git-ignored) and set your server:

   ```bash
   DEPLOY_HOST=user@your-server
   DEPLOY_PATH=/opt/market-digest-bot
   ```

   `DEPLOY_PATH` defaults to `/opt/market-digest-bot`.

2. Run `bash deploy.sh` from the project root. It:
   - makes sure the remote folders exist;
   - copies `src/`, `iksAI/`, `pyproject.toml`, `README.md`, `Dockerfile`, `docker-compose.yml` and `.dockerignore` with `scp`;
   - on the server, starts the helper profile only if `.env.helper` has `DISCORD_TOKEN`, `HELPER_OWNER_ID` and `HELPER_GUILD_IDS`, and creates `data-helper` for it;
   - runs `docker compose build`, then `docker compose up -d --force-recreate`;
   - prints the last 20 log lines.

What `deploy.sh` does not copy: `.env`, `.env.helper`, `data/`, `data-helper/`, tests, scripts and docs. Those stay on the server.

The `scp` copy includes the git-ignored local files inside `src/` and `iksAI/`, such as `chat_persona.local.md`, `persona.local.md` and `repos.local.json`. The server needs them to run your persona. Deploy only to a server you trust.

The image has the same files, because the Dockerfile copies `src/` and `iksAI/` into it. Do not push the image to a public registry.

Never copy runtime data (`data/`, `data-helper/`) from your machine to the server. A local copy is older than the live one, and copying it would overwrite the live channel summaries with stale ones.

## One container per token

Run one container per Discord token, and never two. Two containers that log in with the same token both receive every event, so the bot answers twice. This is the most common deployment mistake.

When you move the bot to a server, stop the local copy first:

```bash
docker compose stop      # on your own machine
```

## Health checks

`docker-compose.yml` defines no health check. Check the bot yourself:

```bash
docker compose ps                   # the container should show "Up"
docker compose logs --tail=50       # look for "Logged in as" and no traceback
```

A container that restarts in a loop shows a rising restart count in `docker compose ps`. Read the logs, because a configuration error, such as a missing `DISCORD_TOKEN`, stops the bot at startup with a clear message.

To check that the bot is answering, run `/news_status` in your Discord server. For the helper, run `/helper_status`.

## Data and backups

- The data folder holds your settings, channel summaries, the proactive and meme logs, the portfolio and, if you enabled them, the member profiles. Back it up, and keep it private. Do not commit it, and do not share it.
- Stop the container before you copy the data folder, so a file is not written halfway through.
- Restoring means putting the folder back in place and starting the container again.

## Useful commands

```bash
docker compose logs -f                       # watch the news bot
docker compose restart                       # restart the news bot
docker compose stop                          # stop it; it stays stopped after a reboot
docker compose start                         # start it again
docker compose --profile helper up -d        # start the news bot and the helper
```

## Checklist

- [ ] One token per container, and the local copy stopped
- [ ] `.env` and `.env.helper` readable only by the account that runs Docker
- [ ] `DATA_DIR=/app/data` in `.env`
- [ ] `OLLAMA_BASE_URL` and `OLLAMA_MODEL` blank on a server without a local model
- [ ] `data/` and `data-helper/` backed up and kept private
- [ ] `docker compose logs` shows the bot logged in without a traceback
