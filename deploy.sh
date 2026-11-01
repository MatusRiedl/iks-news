#!/usr/bin/env bash
set -euo pipefail

# Server details live in .deploy.env (git-ignored); see .deploy.env.example.
if [ -f .deploy.env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.deploy.env
  set +a
fi
SERVER="${DEPLOY_HOST:?Set DEPLOY_HOST (user@host) in .deploy.env}"
REMOTE_DIR="${DEPLOY_PATH:-/opt/market-digest-bot}"

echo "==> Ensuring remote directory exists..."
ssh "${SERVER}" "mkdir -p ${REMOTE_DIR}/src ${REMOTE_DIR}/iksAI"

echo "==> Copying code to server..."
scp -r src/ iksAI/ pyproject.toml README.md Dockerfile docker-compose.yml .dockerignore \
    "${SERVER}:${REMOTE_DIR}/"

# Runtime data (data/) is owned by the server and never copied from here:
# local channel_context copies are stale and would roll back live summaries.

echo "==> Rebuilding and restarting bot on server..."
ssh "${SERVER}" REMOTE_DIR="${REMOTE_DIR}" bash -s <<'REMOTE'
  set -euo pipefail
  cd "${REMOTE_DIR}"
  # The helper bot starts only once .env.helper has its token and IDs.
  PROFILE_ARGS=""
  if grep -Eq '^DISCORD_TOKEN=.+' .env.helper 2>/dev/null \
    && grep -Eq '^HELPER_OWNER_ID=.+' .env.helper \
    && grep -Eq '^HELPER_GUILD_IDS=.+' .env.helper; then
    PROFILE_ARGS="--profile helper"
    mkdir -p data-helper
  fi
  docker compose build
  docker compose ${PROFILE_ARGS} up -d --force-recreate
  echo ""
  echo "==> Last 20 log lines:"
  docker compose ${PROFILE_ARGS} logs --tail=20
REMOTE

echo ""
echo "Deploy complete! Bot updated and running."
