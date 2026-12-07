# Runbook — A6 launch of the assessment

**Goal:** put the assessment live on www.bizvision.fi. Every command here is yours to run;
Claude Code runs nothing on the server, in Neon or in Vercel. Secrets are never typed on a
command line or into chat: use `read -rs` or edit on the server.

Run the steps in order. If what you see differs, stop there. **Rollback (§R) is only for a
failure.**

In every new server session:

```bash
ssh deploy@5.222.8.228
cd /srv/bizvision-agents
C='docker compose -f docker-compose.prod.yml'
```

**What this deploys:** the A6 commits (create-only kill switch, `reminders_enabled`,
`sender_address`, keyed-hash rate-limit keys, uniform 422s, smoke checks). **No migration:**
production stays at 0010, so there is no Neon branch rehearsal this time. For the next
migration, use `scripts/neon-url.sh --run <base>` (A4 runbook step 1).

**Expected LLM cost:** step 1 about EUR 0.10, steps 3–4 about EUR 0.10 per assessment
(about 6 assessments: EUR 0.60). Allow EUR 1.

## 0. Before you start

- [ ] The site pages are deployed on Vercel and reachable by URL, **not linked** from
      anywhere and **not in the sitemap** (contract §4). `https://www.bizvision.fi/kartoitus`
      shows the form; submitting it shows the "not available right now" text (the API answers
      403 while the assessment is off).
- [ ] `https://bizvision.fi/bot` redirects to the bot page (the crawler's user agent names the
      apex address).
- [ ] The privacy notice is **published** (draft: `docs/a6-privacy-notice-draft.md`, TODOs
      resolved), and the repo commit setting `handoff.privacy_notice_version: "2026-12"` in
      `tenants/bizvision.yaml` exists (ask Claude Code for it once the notice is live).
- [ ] The wording commit for the site copy is done (if you changed any).
- [ ] Unpushed commits scanned for eval company names and domains; you confirmed; pushed.
- [ ] Anthropic prod workspace limit covers EUR 45/month (chat + assessment).

**Server:**

```bash
git rev-parse HEAD                     # write it down: PREV
grep -c '^ASSESSMENT_TOKEN_SECRET=.\{32,\}' .env    # see: 1
$C run --rm api bv tenants show bizvision | grep -A2 '"assessment"'   # see: nothing
```

**Server, IP check** (for the privacy notice: logs must hold no visitor addresses):

```bash
$C logs --since 168h caddy api worker 2>&1 \
  | grep -oE '\b([0-9]{1,3}\.){3}[0-9]{1,3}\b' | sort | uniq -c | sort -rn | head
```

See: only Docker's internal addresses (`172.x.x.x`) and `127.0.0.1`, and version-like
strings that happen to look like addresses. Any public address: stop and report it (without
pasting it anywhere public).

## 1. Deploy while the worker is busy (A4 runbook step 9)

Create `deploytest` and the helpers exactly as in the A4 runbook, step 6 ("Create the test
tenant" and "Helpers"). Start the healthz watch loop in a second laptop terminal (A4 step 3).

**Laptop**, in this order, with no pause:

```bash
new_job                       # see: 202
scripts/deploy.sh <A6 sha>
```

See: `previous: <PREV>`, no "migrations changed" note, `waiting for api to become healthy…
ok`, **the API back before** `replacing the worker (…)`, then `deployed.` The watch loop
shows a short gap only. Then `jobs_now` until the newest job is `ready` with
`"attempts":1`. If the job had finished before `replacing the worker`, the test proved
nothing: say so in the report.

**Server:**

```bash
$C ps                                       # see: api and worker running (healthy), caddy running
$C run --rm api alembic current             # see: 0010 (head)
```

**Laptop:**

```bash
read -rs ADMIN_API_KEY && export ADMIN_API_KEY
ASSESSMENT=absent scripts/smoke.sh
```

See: `ALL SMOKE CHECKS PASSED`, with the assessment section answering 403 to the lookup and
the create (no stored block yet).

Delete `deploytest` (A4 runbook step 7, including the usage note and the nine-table check).

## 2. Enable

**Server:**

```bash
git log -1 --format=%h                       # see: the A6 sha
grep -E 'privacy_notice_version|^  enabled|sender_address' tenants/bizvision.yaml
```

See: `"2026-12"`, `enabled: false`, `sender_address: kartoitus@notify.bizvision.fi`.

```bash
$C run --rm api sh -c "sed -e 's/^  enabled: false.*$/  enabled: true/' tenants/bizvision.yaml > /tmp/b.yaml \
  && grep -c '^  enabled: true' /tmp/b.yaml && bv tenants create bizvision --config /tmp/b.yaml"
```

See: `1`, then the tenant stored. Wait **60 s** (the API caches tenants).

**Laptop:**

```bash
ASSESSMENT=on SKIP_CHAT=1 scripts/smoke.sh
```

See: `ALL SMOKE CHECKS PASSED`; create (honeypot) `202`, bad URL `invalid_url`.

The pages are still unlinked, so only you will find them until step 5.

## 3. Mail checks (on the live pages)

Per-IP limits: **3 creations and 3 unlocks per hour, 10 per day**. This step needs 4
assessments: do two, wait an hour, do two more, or use the phone on mobile data for some.
Each unlock to a new address sends one report email (limit per address: 1 per 24 h).

For each address below: on `https://www.bizvision.fi/kartoitus`, assess `www.bizvision.fi`
(or another site you own), unlock with that address, leave the reminder box **unticked**.

1. **mail-tester.com**: take the address the site gives you. Score ≥ 9/10. Note any
   remark on: missing HTML part, SPF/DKIM alignment, `List-Unsubscribe`, the From name.
2. **Gmail**, 3. **Outlook.com**, 4. **Yahoo**. For each: inbox or spam; From shows
   `Pekka Laine, BizVision <kartoitus@notify.bizvision.fi>`; Reply-To is `info@bizvision.fi`;
   the link opens the report page with the full report; **F5 on that page shows the report
   again**.

Report back the score and the four inbox/spam results. If mail-tester or Outlook penalises
text-only mail, Claude Code adds the HTML part (a later small deploy); the launch can go on.

## 4. First real end-to-end run

On a **phone** and a **laptop**, `https://www.bizvision.fi/kartoitus`, your own site:

- form → progress (the three steps) → preview within about 1–2 minutes;
- unlock with your own address, **reminder box ticked**;
- the report email arrives from `kartoitus@notify.bizvision.fi`; its link opens the full
  report;
- the lead notification arrives at `info@bizvision.fi`, Reply-To your address;
- admin listing: `email_link_opened_at` is set for this assessment:

```bash
printf 'header = "Authorization: Bearer %s"\n' "$ADMIN_API_KEY" \
  | curl -s -K - https://agents.bizvision.fi/v1/admin/tenants/bizvision/assessments
```

- the English flow once, on `https://www.bizvision.fi/en/assessment`;
- reload during progress (resumes), reload on the report page (still there).

**Server:** `$C run --rm api bv usage bizvision`. See: each assessment about EUR 0.10, under
EUR 0.15.

The reminder for the ticked run is due in 3 days: check it arrives, and that its
unsubscribe link opens the confirm page and the button answers "Done".

## 5. Link it

Site repo (one deploy): turn on the CTAs (home page, audit page "Kokeile ensin automaattista
kartoitusta") **and** the sitemap entries for `/kartoitus`, `/en/assessment` and the bot
pages. No header nav item (decided).

Watch for 24 h:
- the admin listing (status mix: many `failed`? which codes?);
- `bv usage bizvision`;
- `$C logs --since 24h worker | grep -ci traceback` → see `0`.

## 6. Report back

For each step: "as described", or the output (no secrets, no tokens, no visitor data).
Claude Code then updates spec §13.

---

## R. Rollback — only if something fails

Every switch below is a stored config change on the **server**, picked up within 60 s.
Existing reports keep working in (a) and (b).

**(a) A problem with new assessments** (cost, abuse, bad reports): stop new ones only.

```bash
$C run --rm api sh -c "sed -e 's/^  enabled: .*$/  enabled: false/' tenants/bizvision.yaml > /tmp/b.yaml \
  && bv tenants create bizvision --config /tmp/b.yaml"
```

Visitors then get "not available right now" on the form. Assessments already created still
run, unlock, email and remind. Also hide the CTAs on the site.

**(b) A problem with the reminder email:** stop reminders only.

```bash
$C run --rm api sh -c "sed -e 's/^  enabled: false.*$/  enabled: true/' \
  -e '/^  reminder_delay_days:/a\\  reminders_enabled: false' tenants/bizvision.yaml > /tmp/b.yaml \
  && grep -c 'reminders_enabled: false' /tmp/b.yaml && bv tenants create bizvision --config /tmp/b.yaml"
```

(Drop the first `-e` if the assessment should stay off as well.) **When you switch reminders
back on, every reminder that fell due while they were off goes out at once**, at the next
hourly run, as long as it is still within 14 days of its report email. Reminders past 14 days
are never sent. If that burst is unwanted, leave them off until the backlog has aged out.

For a problem with the **report email** itself, use (a): the report email goes out on each
unlock and has no separate switch.

**(c) The new code is broken:** back to `PREV`. No migration, so no downgrade. The old code
rejects config keys it does not know (`sender_address`, `reminders_enabled`), so store the
config without them **first**:

```bash
$C run --rm api sh -c "sed -e '/^  sender_address:/d' -e '/^  reminders_enabled:/d' \
  -e 's/^  enabled: .*$/  enabled: false/' tenants/bizvision.yaml > /tmp/b.yaml \
  && bv tenants create bizvision --config /tmp/b.yaml"
```

Then **laptop:** `scripts/deploy.sh <PREV>`, and `ASSESSMENT=off scripts/smoke.sh`. In the old
code `enabled: false` also refuses status, unlock and report: links already sent stop working
until the fix is deployed. Hide the CTAs.
