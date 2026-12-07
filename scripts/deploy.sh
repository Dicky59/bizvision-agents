#!/usr/bin/env bash
# Deploy to the production server. Run from Git Bash on your laptop:
#
#   scripts/deploy.sh              # deploy the current commit (must be pushed, tree clean)
#   scripts/deploy.sh <sha|tag>    # deploy / roll back to a specific ref
#
# Env: DEPLOY_HOST (default deploy@5.222.8.228), PUBLIC_URL (default https://agents.bizvision.fi),
#      SKIP_PUBLIC_CHECK=1 to skip the checks through caddy (e.g. before DNS exists),
#      WORKER_PAUSE=<s> to wait that long between "api answers" and replacing the worker (tests).
# Steps on the server: fetch -> checkout ref -> build image -> validate Caddyfile -> alembic
# upgrade head -> new api -> wait until it is healthy and answers through caddy -> the rest
# (worker) -> recreate caddy only if its Caddyfile changed. Migrations are forward-only: rolling
# back across a migration needs a manual `alembic downgrade` first (the script warns you).
set -euo pipefail

HOST="${DEPLOY_HOST:-deploy@5.222.8.228}"
PUBLIC_URL="${PUBLIC_URL:-https://agents.bizvision.fi}"
APP_DIR=/srv/bizvision-agents
WORKER_PAUSE="${WORKER_PAUSE:-0}"
[[ "$WORKER_PAUSE" =~ ^[0-9]+$ ]] || { echo "bad WORKER_PAUSE: $WORKER_PAUSE" >&2; exit 2; }
# The server checks the api through caddy on its own address, under the public name (the
# certificate). Empty: no such check, as with SKIP_PUBLIC_CHECK.
PUBLIC_HOST=""
if [ -z "${SKIP_PUBLIC_CHECK:-}" ]; then
  PUBLIC_HOST="${PUBLIC_URL#https://}"; PUBLIC_HOST="${PUBLIC_HOST%%/*}"
  [[ "$PUBLIC_HOST" =~ ^[A-Za-z0-9.-]+$ ]] || { echo "bad PUBLIC_URL: $PUBLIC_URL" >&2; exit 2; }
fi

REF="${1:-$(git rev-parse HEAD)}"
[[ "$REF" =~ ^[A-Za-z0-9._/-]+$ ]] || { echo "bad ref: $REF" >&2; exit 2; }

if [ -z "${1:-}" ]; then
  git diff --quiet && git diff --cached --quiet \
    || { echo "working tree is dirty: commit first" >&2; exit 1; }
  [ -n "$(git branch -r --contains "$REF" 2>/dev/null)" ] \
    || { echo "$REF is not pushed to origin: git push first" >&2; exit 1; }
fi

echo "==> deploying $REF to $HOST"
# The remote script arrives on the remote bash's stdin, so any command there that reads stdin
# eats the remaining steps and the shell still exits 0. `compose run` does (-T only disables the
# TTY): give it </dev/null. The final marker proves the script ran to its end.
log="$(mktemp)"
trap 'rm -f "$log"' EXIT
ssh "$HOST" bash -s -- "$APP_DIR" "$REF" "$PUBLIC_HOST" "$WORKER_PAUSE" <<'REMOTE' | tee "$log"
set -euo pipefail
APP_DIR="$1"; REF="$2"; PUBLIC_HOST="$3"; WORKER_PAUSE="$4"
cd "$APP_DIR"
[ -f .env ] || { echo "$APP_DIR/.env is missing (see docs/runbook-m7.md)" >&2; exit 1; }
PREV="$(git rev-parse HEAD)"
git fetch --tags --prune origin
git rev-parse --verify --quiet "$REF^{commit}" >/dev/null \
  || { echo "unknown ref on the server: $REF (is it pushed?)" >&2; exit 1; }
git checkout --quiet --detach "$REF"
NEW="$(git rev-parse HEAD)"
echo "previous: $PREV"
echo "now:      $NEW"
if ! git diff --quiet "$PREV" "$NEW" -- alembic/versions; then
  echo "NOTE: migrations changed between $PREV and $NEW."
  echo "      To roll back past them, run 'alembic downgrade' BEFORE deploying the old ref."
fi
C="docker compose -f docker-compose.prod.yml"
# The api as visitors reach it: through caddy. A healthy container alone does not prove that.
via_caddy() {
  [ -n "$PUBLIC_HOST" ] || return 0
  echo -n "waiting for the api through caddy"
  for _ in $(seq 1 30); do
    curl -fsS -o /dev/null --max-time 3 --resolve "$PUBLIC_HOST:443:127.0.0.1"       "https://$PUBLIC_HOST/healthz" && { echo " ok"; return 0; }
    echo -n "."; sleep 1
  done
  echo; echo "the api does not answer through caddy:"; $C logs --tail 30 caddy; return 1
}
$C build </dev/null
$C run --rm -T --no-deps caddy caddy validate --config /etc/caddy/Caddyfile </dev/null
$C run --rm -T api alembic upgrade head </dev/null
# The api first, on its own: the old worker may take two minutes to finish its jobs, and the
# site must not wait for that.
$C up -d --no-deps api
echo -n "waiting for api to become healthy"
for _ in $(seq 1 30); do
  status="$(docker inspect --format '{{.State.Health.Status}}' "$($C ps -q api)" 2>/dev/null || true)"
  [ "$status" = "healthy" ] && { echo " ok"; break; }
  echo -n "."; sleep 2
done
[ "${status:-}" = "healthy" ] || { echo; echo "api is not healthy:"; $C logs --tail 50 api; exit 1; }
via_caddy
if [ "$WORKER_PAUSE" -gt 0 ]; then
  echo "pausing ${WORKER_PAUSE} s before replacing the worker (WORKER_PAUSE)"
  sleep "$WORKER_PAUSE"
fi
# Then the rest, the worker included. No -t/--timeout here: it would override
# stop_grace_period and kill running assessments. Not --no-deps either: this is also the step that
# applies compose-file changes to caddy (ports, volumes), and it leaves an unchanged caddy alone.
echo "replacing the worker (waits for running assessments, up to two minutes)"
SECONDS=0
$C up -d --remove-orphans
echo "worker step took ${SECONDS} s"
# The Caddyfile is a single-file bind mount: `up -d` does not notice that it changed, and the
# checkout replaces the file, so a running container keeps the old one. Compare what caddy runs
# with the checkout, so that a deploy that died after the checkout is caught too. A recreate
# restarts the only public entry point (a few seconds of downtime, and it drops the old
# container's log), so only when the file differs.
if $C exec -T caddy cat /etc/caddy/Caddyfile </dev/null | cmp -s - deploy/Caddyfile; then
  echo "caddy: Caddyfile unchanged, not restarted"
else
  echo "caddy: Caddyfile changed (or caddy is down), recreating"
  $C up -d --force-recreate --no-deps caddy
  via_caddy
fi
echo "rollback with: scripts/deploy.sh $PREV"
echo "remote steps done"
REMOTE

grep -qxF 'remote steps done' "$log" || {
  echo "DEPLOY FAILED: the remote script stopped before its last step (output above)." >&2
  echo "Check the containers on $HOST: docker compose -f docker-compose.prod.yml ps" >&2
  exit 1
}

if [ -z "${SKIP_PUBLIC_CHECK:-}" ]; then
  echo "==> public health check: $PUBLIC_URL/healthz"
  curl -fsS --retry 10 --retry-delay 3 --retry-connrefused "$PUBLIC_URL/healthz"
  echo
fi
echo "deployed."
