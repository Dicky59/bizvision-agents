# Runbook — early backend deploy of phase 2 (before A5)

**Goal:** try `scripts/deploy.sh`, the worker service and graceful shutdown on the real server,
apart from the A6 launch. The assessment stays **disabled for `bizvision`**. Every command here is
yours to run; Claude Code runs nothing on the server or in Neon.

**What this deploys:** migrations 0006–0009, the `worker` service, the assessment endpoints
(answering 403 for `bizvision`). No website change, no emails.

**Test tenant:** a job only reaches the worker through the public endpoint of a tenant with the
assessment enabled (the CLI runs jobs itself, and the worker fails the pending jobs of a disabled
tenant). Step 5 creates `deploytest` for this and step 7 disables it. Cost: about EUR 0.10 a job,
three jobs.

Cautions:
- Until A5 an unlock notifies nobody. Do not unlock during the test.
- Secrets: never on a command line or in chat; use `read -rs` or edit on the server.

Shorthand on the server, in every new session:

```bash
cd /srv/bizvision-agents
C='docker compose -f docker-compose.prod.yml'
```

## 0. Before you start (laptop)

**Deploy commit `2e3a4b4`** (A4 and the names check, migrations up to 0009), not a later one: A5 is
separate work. Push it first, `git checkout 2e3a4b4` for step 1, and run
`scripts/deploy.sh 2e3a4b4` in step 3. `git checkout master` afterwards.

The commit to deploy must be pushed. Note what runs now:

```bash
git log --oneline -1 origin/master
ssh deploy@5.222.8.228 'cd /srv/bizvision-agents && git rev-parse HEAD'   # keep this: PREV
```

## 1. Migrations on a Neon branch (console + laptop)

1. Neon console → project `lucky-haze-24832414` → Branches → create `migration-test` from
   `production`. It holds a copy of real data: delete it in step 1.4.
2. Copy its **direct** connection string (host without `-pooler`).
3. On the laptop, in the repo, at the commit to deploy:

```bash
read -rs NEON_URL        # paste the string, Enter
export ALEMBIC_DATABASE_URL="postgresql+asyncpg://${NEON_URL#postgresql://}"
uv run alembic current           # expected 0005. Anything else: stop and tell me
uv run alembic upgrade head
uv run alembic current           # 0009 (head)
uv run alembic downgrade 0005    # the rollback path
uv run alembic current           # 0005
uv run alembic upgrade head      # 0009 again
unset NEON_URL ALEMBIC_DATABASE_URL
```

4. Delete the `migration-test` branch.

The code now in production works with the new schema (new tables, and columns that are nullable
or have defaults), so chat keeps running between the migration and the new containers.

## 2. Server `.env`

```bash
grep -c '^ASSESSMENT_TOKEN_SECRET=' .env
```

If it prints `0`:

```bash
printf '\nASSESSMENT_TOKEN_SECRET=%s\n' "$(openssl rand -hex 32)" >> .env
```

If it prints `1`, make sure the value is at least 32 characters (`nano .env`). Copy the updated
`.env` to your password manager, then `stat -c '%a %U' .env` → `600 deploy`.

**`ASSESSMENT_WORKER_URL` does not go in `.env`.** `docker-compose.prod.yml` sets it on the `api`
service, so it cannot be forgotten or point somewhere else.

## 3. Backup, then deploy

On the server:

```bash
sudo systemctl start bv-backup.service && journalctl -u bv-backup.service -n 5 --no-pager
```

On the laptop. In a second terminal, watch for downtime while it runs:

```bash
while true; do date +%T; curl -s -o /dev/null -w '%{http_code}\n' --max-time 3 https://agents.bizvision.fi/healthz; sleep 2; done
```

```bash
scripts/deploy.sh
```

**Pass:** ends with `remote steps done` and `deployed.`; the watch loop shows only a short gap.

## 4. Check the containers (server)

```bash
$C ps                                        # api, worker, caddy: running; api and worker healthy
$C logs --tail 30 worker                     # started, no traceback
$C run --rm api alembic current              # 0009 (head)
$C exec api printenv ASSESSMENT_WORKER_URL   # http://worker:8001
$C run --rm api bv tenants show bizvision | grep -A3 '"assessment"'
```

`deploy.sh` does not wait for the worker's health, so `$C ps` is the check.

**`bizvision` must be disabled.** No output from the last command, or `"assessment": null`, means
it already is: store nothing. If it shows `"enabled": true`:

```bash
$C run --rm api bv tenants create bizvision --config tenants/bizvision.yaml   # has enabled: false
```

From the laptop, either way:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://agents.bizvision.fi/v1/assessment/bizvision \
  -H 'Origin: https://www.bizvision.fi' -H 'Content-Type: application/json' \
  -d '{"url":"www.bizvision.fi","industry":"consulting","company_size":"1-4","language":"fi"}'
# 403
```

Then check that chat still works in the widget.

## 5. Test tenant (server)

```bash
$C run --rm api sh -c "sed -e 's/^slug: bizvision$/slug: deploytest/' \
  -e 's|^  - https://bizvision.fi$|  - https://deploytest.invalid|' \
  -e '\|^  - https://www.bizvision.fi$|d' \
  -e 's/^  enabled: false.*$/  enabled: true/' \
  tenants/bizvision.yaml > /tmp/t.yaml && bv tenants create deploytest --config /tmp/t.yaml"
```

## 6. Worker and shutdown tests

On the laptop:

```bash
read -rs ADMIN_API_KEY && export ADMIN_API_KEY
new_job() {
  curl -s -o /dev/null -w '%{http_code}\n' -X POST https://agents.bizvision.fi/v1/assessment/deploytest \
    -H 'Origin: https://deploytest.invalid' -H 'Content-Type: application/json' \
    -d '{"url":"www.bizvision.fi","industry":"consulting","company_size":"1-4","language":"fi"}'
}
jobs_now() {   # the key goes in through stdin, not the command line
  printf 'header = "Authorization: Bearer %s"\n' "$ADMIN_API_KEY" \
    | curl -s -K - https://agents.bizvision.fi/v1/admin/tenants/deploytest/assessments
  echo
}
```

(The per-IP limit is 3 creations an hour: exactly the three tests.)

**6a. The API reaches the worker.** `new_job` → `202`, then `jobs_now` a few times.
**Pass:** leaves `pending` within seconds, ends `ready` in under two minutes, `attempts` 1. On the
server, `$C logs api | grep -c 'worker not reached'` → `0`.

**6b. Graceful shutdown.** `new_job`, wait until `jobs_now` shows `crawling`, `analysing` or
`writing`, then on the server:

```bash
time $C up -d --force-recreate --no-deps worker     # no -t
```

**Pass:** the command takes about as long as the job had left; the watch loop stays `200`;
`jobs_now` shows `ready`, `attempts` 1.

**6c. Recovery after a kill.** `new_job`, wait until it is running, then on the server:

```bash
$C kill worker && $C up -d worker
```

**Pass:** the job is picked up again once its heartbeat is 120 s old, and ends `ready` with
`attempts` 2.

**6d. Logs hold no input.** On the server: `$C logs api worker | grep -ci 'bizvision.fi/'` and look
at any hit; no tokens, no form text.

## 7. Disable the test tenant (server)

```bash
$C run --rm api sh -c "sed -e 's/^slug: bizvision$/slug: deploytest/' \
  -e 's|^  - https://bizvision.fi$|  - https://deploytest.invalid|' \
  -e '\|^  - https://www.bizvision.fi$|d' \
  tenants/bizvision.yaml > /tmp/t.yaml && bv tenants create deploytest --config /tmp/t.yaml"
```

After 60 s the `new_job` command from step 6 answers `403`. Its assessments expire in 7 days.
On the laptop: `unset ADMIN_API_KEY`.

## 8. The next deploy

`deploy.sh` replacing a **busy** worker can only be seen when there is a new image. At the first
later deploy, start a `deploytest` job first (re-enable with step 5, disable again with step 7).
**Pass:** the API is back before the script prints `replacing the worker`, and the job ends
`ready` with `attempts` 1.

## Rollback

On the server, with the new image, first remove the assessment block from the test tenant (old
code rejects it), then downgrade:

```bash
$C run --rm api sh -c "sed -e 's/^slug: bizvision$/slug: deploytest/' -e '/^assessment:/,\$d' \
  tenants/bizvision.yaml > /tmp/t.yaml && bv tenants create deploytest --config /tmp/t.yaml"
$C run --rm api alembic downgrade 0005      # deletes the test assessments
```

Then from the laptop: `scripts/deploy.sh <PREV>`. See also "Tenant config from phase 2" in
`runbook-m7.md`: it applies to `bizvision` too if its stored config has the block.

## Report back

For each of 3, 4 and 6a–6d: pass or the output (no secrets).
