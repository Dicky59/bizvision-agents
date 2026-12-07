# Runbook — early backend deploy of phase 2 (A4 + A5)

**Goal:** try `scripts/deploy.sh`, the worker service and graceful shutdown on the real server,
apart from the A6 launch. The assessment stays **disabled for `bizvision`**. Every command here is
yours to run; Claude Code runs nothing on the server or in Neon.

**Deploys commit `0e3fc5d`** (pushed 2026-12-05): migrations 0006–0010, the `worker` service, the
assessment endpoints (403 for `bizvision`), the assessment emails and the second command in the
hourly job. No website change. No mail is sent by this runbook: nothing is unlocked.

**Worker test (step 6):** a throwaway tenant `deploytest` with the assessment enabled, assessing
**www.bizvision.fi**. It is deleted afterwards (step 7).
**Expected LLM cost on the production Anthropic key: about EUR 0.40** (three jobs at about
EUR 0.10, and the job killed in 6c is billed partly twice; allow up to EUR 0.50). Step 9, at a
later deploy, adds about EUR 0.10.

Secrets are never typed on a command line or into chat: use `read -rs` or edit on the server.

Run the steps in order. If what you see differs, stop there. **The rollback at the end is only for
a failure**; it is not a step.

In every new server session:

```bash
ssh deploy@5.222.8.228
cd /srv/bizvision-agents
C='docker compose -f docker-compose.prod.yml'
```

## Result of the run (2026-12-06)

Run by the owner, deploying `0e3fc5d`. Everything was as described:

- Step 1: Neon branch 0005 -> 0010 -> 0005 -> 0010, no errors.
- Step 3: no gap in the watch loop; `caddy` was recreated too. Step 4: two `ExecStart` lines, three
  timers, both send steps report 0. Step 5: containers healthy, alembic 0010, worker URL set,
  `bizvision` 403, chat works.
- 6a ready in 37 s, attempts 1. 6b: the worker recreate took 17 s, the job was ready with
  attempts 1. 6c: the stale job was queued again and ended ready with attempts 2. 6d: 0 tokens,
  0 site mentions in the logs.
- Step 7: `deploytest` deleted, nine-table check all 0. Usage before the delete: EUR 0.28, 3 calls
  per step.

**Incident:** the owner typed the Neon `neondb_owner` password on a command line and pasted it into
a chat. It was rotated in Neon, `DATABASE_URL` and `DATABASE_URL_DIRECT` were updated on the
server, the API was force-recreated, chat and backup work with the new password, and the old
`migration-test` branch was deleted. Lesson: step 1 relies on the owner not pasting the string
anywhere but the `read -rs` prompt.
**Open (suggestion from the owner):** make step 1 harder to get wrong, for example a small script
that prompts for the string itself and runs the whole sequence. Not built.

**Open questions from this run, answered by reading the code (not tested on a server):**

1. *Cost of a killed job.* `core/llm` writes the `usage_events` row in its own short session right
   after each call returns (`record_usage`), so every call that finished before the kill is
   recorded and a retry adds its own rows. A call that is **in flight** at the kill is billed by
   Anthropic but never recorded, because the row is written after the reply. In 6c the kill came
   during the crawl, so nothing was lost. The cost is a small under-count in `bv usage` after a
   kill, never an over-count.
2. *`npm audit` in `widget/`: 2 findings (1 critical `cross-spawn`, 1 low `minimatch`).* Both come
   in only through `eslint`, `typescript-eslint` and `lighthouse`, which are dev dependencies; the
   widget has no runtime dependencies, `npm audit --omit=dev` reports 0, and neither name occurs
   in `dist/widget.js`. They are build-time only and do not reach the widget. The advisories are
   about spawning processes on Windows. `npm audit fix` is available; it is not run here.

## 0. Before you start

**Server:**

```bash
git rev-parse HEAD
```
See: one SHA. **Write it down: this is `PREV`.**

```bash
$C run --rm api bv tenants show bizvision | grep -A2 '"assessment"'
```
See: **nothing**. If a block appears, stop and tell me: the new code may reject a stored block
from before A5, which would break chat.

**Laptop**, in the repo:

```bash
git fetch && git branch -r --contains 0e3fc5d
git status --short
```
See: `origin/master`; and nothing from `git status`.

## 1. Migrations on a Neon branch

1. Neon console → project `lucky-haze-24832414` → Branches → create `migration-test` from
   `production`. It holds a copy of real data.
2. Copy its **direct** connection string (host without `-pooler`).
3. **Laptop.** Since A6, use the script: `git checkout <sha>`, then
   `scripts/neon-url.sh --run <base revision>` (it prompts for the string, shows only its masked
   shape, asks you to type the branch's endpoint id, then runs the round trip below), then
   `git checkout master`. The manual sequence it replaces, kept for reference:

```bash
git checkout 0e3fc5d
read -rs NEON_URL        # paste the string only (no "psql", no quotes), Enter
case "$NEON_URL" in
  postgresql://*|postgres://*) export ALEMBIC_DATABASE_URL="postgresql+asyncpg://${NEON_URL#*://}" ;;
  *) echo "STOP: the string must start with postgresql:// or postgres://" ;;
esac
# shows the URL alembic will use, without user and password
uv run python -c "import os; from urllib.parse import urlsplit; from core.db.url import normalize_db_url; u = urlsplit(normalize_db_url(os.environ['ALEMBIC_DATABASE_URL'])); print(f'{u.scheme}://***:***@{u.hostname}{u.path}?{u.query}')"
```
See exactly this shape, where the host is the **`migration-test`** branch's and has no `-pooler`:

```
postgresql+asyncpg://***:***@ep-<branch-id>.<region>.aws.neon.tech/<database>?ssl=require
```

The full value is `postgresql+asyncpg://<user>:<password>@<that host>/<database>?...`. The query is
converted by `alembic/env.py` with the same function as production's `DATABASE_URL`
(`core/db/url.py`): `sslmode=require` becomes `ssl=require`, `channel_binding` is dropped, other
parameters stay. If you see `STOP`, a `KeyError`, `sslmode`, `channel_binding` or `-pooler`, stop.

```bash
uv run alembic current          # see: 0005   (anything else: stop)
uv run alembic upgrade head     # see: five "Running upgrade" lines, 0005 -> ... -> 0010
uv run alembic current          # see: 0010 (head)
uv run alembic downgrade 0005   # see: five "Running downgrade" lines
uv run alembic current          # see: 0005
uv run alembic upgrade head     # see: five "Running upgrade" lines
uv run alembic current          # see: 0010 (head)
unset NEON_URL ALEMBIC_DATABASE_URL
git checkout master
```

4. Delete the `migration-test` branch in the console. See: only your usual branches.

## 2. Server `.env`

**Server:**

```bash
grep -c '^ASSESSMENT_TOKEN_SECRET=.\{32,\}' .env
```
See `1`: nothing to do. See `0`:

```bash
sed -i '/^ASSESSMENT_TOKEN_SECRET=/d' .env
printf '\nASSESSMENT_TOKEN_SECRET=%s\n' "$(openssl rand -hex 32)" >> .env
grep -c '^ASSESSMENT_TOKEN_SECRET=.\{32,\}' .env     # see: 1
```

Copy the updated `.env` to your password manager. Then:

```bash
grep -cE '^(RESEND_API_KEY|EMAIL_FROM|ADMIN_API_KEY|ANTHROPIC_API_KEY)=.+' .env   # see: 4
stat -c '%a %U' .env                                                              # see: 600 deploy
```

**Do not add `ASSESSMENT_WORKER_URL`.** `docker-compose.prod.yml` sets it on the `api` service.

## 3. Backup, then deploy

**Server:**

```bash
sudo systemctl start bv-backup.service && journalctl -u bv-backup.service -n 5 --no-pager
```
See: no error, and a new dump in `ls -lh /var/backups/bizvision`.

**Laptop, second terminal** (leave it running until step 7):

```bash
while true; do date +%T; curl -s -o /dev/null -w '%{http_code}\n' --max-time 3 https://agents.bizvision.fi/healthz; sleep 2; done
```
See: `200` every couple of seconds.

**Laptop, first terminal:**

```bash
scripts/deploy.sh 0e3fc5d
```
See, in this order: `previous: <PREV>`, `now: 0e3fc5d…`, the NOTE that migrations changed, five
"Running upgrade" lines, `waiting for api to become healthy… ok`,
`replacing the worker (…)`, `remote steps done`, the health check's `{"status":"ok"}`, `deployed.`
The watch loop shows a short gap only.

## 4. Systemd units

**Server:**

```bash
sudo cp deploy/systemd/bv-* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart bv-notify-pending.timer
grep -c '^ExecStart=' /etc/systemd/system/bv-notify-pending.service    # see: 2
sudo systemctl start bv-notify-pending.service
journalctl -u bv-notify-pending.service -n 20 --no-pager
```
See: `Sent 0, failed 0.` (or the number of chat leads that were waiting), then
`Report emails: sent 0, failed 0, skipped 0.` and `Reminders: sent 0, failed 0, skipped 0.`

```bash
systemctl list-timers 'bv-*'
```
See: all three timers with a next run.

## 5. Containers and the disabled assessment

**Server:**

```bash
$C ps
```
See: `api` and `worker` `running (healthy)`, `caddy` running. (`deploy.sh` does not wait for the
worker, so this is the check.)

```bash
$C logs --tail 20 worker                      # see: "Application startup complete", no traceback
$C run --rm api alembic current               # see: 0010 (head)
$C exec api printenv ASSESSMENT_WORKER_URL    # see: http://worker:8001
$C run --rm api bv tenants show bizvision | grep -A2 '"assessment"'   # see: nothing
```

Store nothing for `bizvision`: without a stored block the assessment is off, and
`tenants/bizvision.yaml` now says `enabled: false` if it is stored later.

**Laptop:**

```bash
curl -s -w ' %{http_code}\n' -X POST https://agents.bizvision.fi/v1/assessment/bizvision \
  -H 'Origin: https://www.bizvision.fi' -H 'Content-Type: application/json' \
  -d '{"url":"www.bizvision.fi","industry":"consulting","company_size":"1-4","language":"fi"}'
```
See: `{"error":{"code":"forbidden"}} 403`.

Then send one message in the chat widget on bizvision.fi. See: a normal answer.

## 6. Worker split and graceful shutdown

### Create the test tenant (server)

```bash
$C run --rm api sh -c "sed -e 's/^slug: bizvision$/slug: deploytest/' \
  -e 's|^  - https://bizvision.fi$|  - https://deploytest.invalid|' \
  -e '\|^  - https://www.bizvision.fi$|d' \
  -e 's/^  enabled: false.*$/  enabled: true/' \
  tenants/bizvision.yaml > /tmp/t.yaml && bv tenants create deploytest --config /tmp/t.yaml"
```
See: `Created tenant 'deploytest' (public_key=…)`.

### Helpers (laptop)

```bash
read -rs ADMIN_API_KEY && export ADMIN_API_KEY      # the production key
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

The per-IP limit is 3 creations an hour: exactly 6a–6c. A failed try uses one up.

### 6a. The API reaches the worker

```bash
new_job     # see: 202
jobs_now    # repeat
```
See: `"status"` leaves `pending` within seconds and ends `ready` in under two minutes;
`"attempts":1`; `"normalised_domain":"bizvision.fi"`.

**Server:** `$C logs api | grep -c 'worker not reached'` → see: `0`.

### 6b. Graceful shutdown

Have both terminals ready: the job takes about 30–60 s.

**Laptop:** `new_job` (see `202`). **Server, within about 10 s:**

```bash
time $C up -d --force-recreate --no-deps worker     # no -t: it would cut the wait
```
See: the command takes as long as the job had left (tens of seconds, under 100 s), and the watch
loop stays `200`. **Laptop:** `jobs_now` → the newest is `ready`, `"attempts":1`.
If the command returns in a second or two, the job had already finished or not started: the test
proved nothing. Say so in the report.

### 6c. Recovery after a kill

**Laptop:** `new_job`, then `jobs_now` until the newest is `crawling`, `analysing` or `writing`.
**Server:**

```bash
$C kill worker && $C up -d worker
$C logs -f worker       # Ctrl+C when done
```
See: after about 2 minutes `assessment <id>: stale, queued again`, then the job runs.
**Laptop:** `jobs_now` → `ready`, `"attempts":2`.

### 6d. Logs hold no input

**Server:**

```bash
$C logs api worker | grep -ci 'www.bizvision.fi'
$C logs api worker | grep -ci 'x-assessment-token'
```
See: `0` for the second. For the first, crawler lines naming a fetched page are acceptable; look
at any other hit and report it.

## 7. Delete the test tenant

In the Neon console, **SQL editor, branch `production`**. First, the tenant's id:

```sql
SELECT id FROM tenants WHERE slug = 'deploytest';
```
See: one UUID. Write it down.

Then, **before deleting** (the usage rows go with the tenant), on the **server**:

```bash
$C run --rm api bv usage deploytest
```
See: the tenant's LLM usage and cost, about EUR 0.40. Write it down.

Back in the SQL editor:

```sql
DELETE FROM tenants WHERE slug = 'deploytest';
```
See: 1 row affected. Everything of the tenant goes with it (`ON DELETE CASCADE`).

Check that nothing remains (put the UUID in place of `<ID>`):

```sql
SELECT 'tenants' AS t, count(*) FROM tenants WHERE id = '<ID>'
UNION ALL SELECT 'assessments',  count(*) FROM assessments   WHERE tenant_id = '<ID>'
UNION ALL SELECT 'leads',        count(*) FROM leads         WHERE tenant_id = '<ID>'
UNION ALL SELECT 'usage_events', count(*) FROM usage_events  WHERE tenant_id = '<ID>'
UNION ALL SELECT 'conversations',count(*) FROM conversations WHERE tenant_id = '<ID>'
UNION ALL SELECT 'messages',     count(*) FROM messages      WHERE tenant_id = '<ID>'
UNION ALL SELECT 'sources',      count(*) FROM sources       WHERE tenant_id = '<ID>'
UNION ALL SELECT 'chunks',       count(*) FROM chunks        WHERE tenant_id = '<ID>'
UNION ALL SELECT 'ingest_jobs',  count(*) FROM ingest_jobs   WHERE tenant_id = '<ID>';
```
See: nine rows, all `0`.

The crawl cache belongs to no tenant. The cached public pages of bizvision.fi expire in 7 days
and the daily cleanup removes them.

**Laptop**, after a minute (the API caches tenants for 60 s):

```bash
new_job              # see: 403
unset ADMIN_API_KEY
```

Stop the watch loop in the second terminal.

## 8. Report back

For each of steps 3–7 and 6a–6d: "as described", or the output (no secrets).

## 9. At the next deploy

`deploy.sh` replacing a **busy** worker can only be seen when there is a new image. At the first
later deploy: create `deploytest` again (step 6), run `new_job` just before `scripts/deploy.sh`,
then delete the tenant again (step 7). See: the API is back before the script prints
`replacing the worker`, and the job ends `ready` with `"attempts":1`.

---

## Rollback — only if something fails

Not part of the normal steps. Use it if the new version is broken and cannot wait for a fix.

1. If `deploytest` exists, delete it (step 7). Old code rejects its config.
2. **Server**, only if you stored a `bizvision` config after the deploy (the runbook does not ask
   you to): store it without the assessment block.

```bash
$C run --rm api sh -c "sed '/^assessment:/,\$d' tenants/bizvision.yaml > /tmp/b.yaml \
  && bv tenants create bizvision --config /tmp/b.yaml"
```

3. **Server**, with the new image still in place:

```bash
$C run --rm api alembic downgrade 0005    # see: five "Running downgrade" lines
```
This deletes all assessments. Go on at once: the new code does not work against the old schema
(saving a contact request fails until step 4 is done).

4. **Laptop:** `scripts/deploy.sh <PREV>`. See: `deployed.`
5. **Server**, put the old units back (the old code has no `send-emails`):

```bash
$C ps                                          # see: api, caddy; no worker
sudo cp deploy/systemd/bv-* /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl restart bv-notify-pending.timer
$C run --rm api alembic current                # see: 0005
```

`ASSESSMENT_TOKEN_SECRET` can stay in `.env`. See also "Tenant config from phase 2" in
`runbook-m7.md`.
