#!/usr/bin/env bash
# langfuse-up.sh — Start local Langfuse container (127.0.0.1:3000) and write ~/.pi/agent/langfuse.env.
#
# Switching later to remote Langfuse (e.g. https://langfuse.firstdigital.top):
#   Edit ~/.pi/agent/langfuse.env (LANGFUSE_HOST + keys), then run `/langfuse reload` in Pi.
#
# Usage:
#   bash scripts/langfuse-up.sh
#   bash scripts/langfuse-up.sh --down

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE_DIR="$REPO_DIR/docker/langfuse"
ENV_FILE="$COMPOSE_DIR/.env"
PI_AGENT_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
PI_LANGFUSE_ENV="$PI_AGENT_DIR/langfuse.env"

if [[ "${1:-}" == "--down" || "${1:-}" == "down" ]]; then
  echo "[langfuse] Stopping local Langfuse stack..."
  docker compose -f "$COMPOSE_DIR/docker-compose.yml" --env-file "$ENV_FILE" down
  exit 0
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "[langfuse] docker not found on PATH." >&2
  exit 1
fi

if [[ ! -f "$ENV_FILE" ]]; then
  echo "[langfuse] Generating local secrets in $ENV_FILE (gitignored)..."
  NEXTAUTH_SECRET="$(openssl rand -hex 32)"
  SALT="$(openssl rand -hex 32)"
  ENCRYPTION_KEY="$(openssl rand -hex 32)"
  PUBLIC_KEY="pk-lf-local-$(openssl rand -hex 12)"
  SECRET_KEY="sk-lf-local-$(openssl rand -hex 20)"
  ADMIN_PASS="local-$(openssl rand -hex 8)"

  umask 077
  cat > "$ENV_FILE" <<EOF
LANGFUSE_PORT=3000
POSTGRES_USER=langfuse
POSTGRES_PASSWORD=langfuse
POSTGRES_DB=langfuse
NEXTAUTH_SECRET=$NEXTAUTH_SECRET
SALT=$SALT
ENCRYPTION_KEY=$ENCRYPTION_KEY
LANGFUSE_INIT_ORG_ID=local-org
LANGFUSE_INIT_ORG_NAME="Local Org"
LANGFUSE_INIT_PROJECT_ID=pi-workflow
LANGFUSE_INIT_PROJECT_NAME=pi-workflow
LANGFUSE_INIT_USER_EMAIL=admin@local.dev
LANGFUSE_INIT_USER_NAME="Local Admin"
LANGFUSE_INIT_USER_PASSWORD=$ADMIN_PASS
LANGFUSE_PUBLIC_KEY=$PUBLIC_KEY
LANGFUSE_SECRET_KEY=$SECRET_KEY
EOF
fi

# Read keys & port from local .env without printing secret values
# shellcheck disable=SC1090
set -a
source "$ENV_FILE"
set +a
PORT="${LANGFUSE_PORT:-3000}"

echo "[langfuse] Starting local Langfuse containers on http://localhost:${PORT} ..."
docker compose -f "$COMPOSE_DIR/docker-compose.yml" --env-file "$ENV_FILE" up -d

mkdir -p "$PI_AGENT_DIR"
if [[ ! -f "$PI_LANGFUSE_ENV" ]]; then
  umask 077
  cat > "$PI_LANGFUSE_ENV" <<EOF
# Active Langfuse target for Pi (pi-workflow/extensions/langfuse-trace.ts)
# To switch to remote later, replace LANGFUSE_HOST and keys below, then run /langfuse reload in Pi:
#   LANGFUSE_HOST=https://langfuse.firstdigital.top
LANGFUSE_HOST=http://localhost:${PORT}
LANGFUSE_PUBLIC_KEY=${LANGFUSE_PUBLIC_KEY}
LANGFUSE_SECRET_KEY=${LANGFUSE_SECRET_KEY}
LANGFUSE_CAPTURE=sanitized
EOF
  echo "[langfuse] Wrote $PI_LANGFUSE_ENV -> http://localhost:${PORT}"
else
  echo "[langfuse] $PI_LANGFUSE_ENV already exists; leaving untouched."
fi

echo "[langfuse] Waiting for http://localhost:${PORT}/api/public/health ..."
for i in $(seq 1 45); do
  if curl -fsS "http://localhost:${PORT}/api/public/health" >/dev/null 2>&1; then
    echo "[langfuse] Ready! UI: http://localhost:${PORT}  (login email: ${LANGFUSE_INIT_USER_EMAIL:-admin@local.dev}, password in $ENV_FILE)"
    exit 0
  fi
  sleep 2
done

echo "[langfuse] Timed out waiting for health check. Inspect logs with:" >&2
echo "  docker logs langfuse-web --tail 50" >&2
exit 1
