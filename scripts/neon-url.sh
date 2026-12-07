#!/usr/bin/env bash
# Check a Neon connection string, and optionally run the migration round trip on it, without the
# string ever being shown, written to a file, put in shell history or passed on a command line.
# Run from Git Bash on your laptop, in the repo:
#
#   scripts/neon-url.sh                 # prompt, show the masked shape, nothing else
#   scripts/neon-url.sh --run 0010      # the same, then: current, upgrade head, current,
#                                       # downgrade 0010, upgrade head, current
#
# Paste the branch's DIRECT string (host without -pooler) at the prompt. For --run you then type
# the endpoint id (ep-...) shown in the host: that is the check that you are on the test branch,
# not production. The string lives only in this script's environment and is gone when it exits.
set -euo pipefail

usage() { echo "usage: $0 [--run <base revision>]" >&2; }
mode=check
base=""
case "${1:-}" in
  "") ;;
  --run)
    mode=run
    base="${2:-}"
    [[ "$base" =~ ^[A-Za-z0-9_]+$ ]] || { usage; exit 2; }
    ;;
  *) usage; exit 2 ;;
esac
cd "$(dirname "$0")/.."

printf 'Paste the direct connection string and press Enter (nothing is shown): ' >&2
IFS= read -rs input
echo >&2
# surrounding spaces, then one pair of quotes, as copied from a console snippet
input="${input#"${input%%[![:space:]]*}"}"
input="${input%"${input##*[![:space:]]}"}"
if [[ "$input" == \"*\" || "$input" == \'*\' ]]; then
  input="${input:1:${#input}-2}"
fi
case "$input" in
  psql\ *) echo "STOP: paste the string only, without psql in front" >&2; exit 1 ;;
  postgresql://*|postgres://*) ;;
  *) echo "STOP: the string must start with postgresql:// or postgres://" >&2; exit 1 ;;
esac

# exported for the child processes only: python reads it, alembic/env.py reads it
export ALEMBIC_DATABASE_URL="postgresql+asyncpg://${input#*://}"
unset input
if ! endpoint="$(uv run python -m core.db.url)"; then
  exit 1
fi

if [ "$mode" = check ]; then
  echo "OK: endpoint $endpoint. Nothing was run." >&2
  exit 0
fi

echo >&2
echo "Endpoint: $endpoint. It must be the TEST branch's, not production's." >&2
printf 'Type the endpoint id to continue: ' >&2
IFS= read -r typed
if [ "$typed" != "$endpoint" ]; then
  echo "STOP: it does not match. Nothing was run." >&2
  exit 1
fi

step() {
  echo >&2
  echo "== alembic $*" >&2
  uv run alembic "$@"
}
step current
step upgrade head
step current
step downgrade "$base"
step current
step upgrade head
step current
echo >&2
echo "Round trip done. Delete the test branch in the Neon console." >&2
