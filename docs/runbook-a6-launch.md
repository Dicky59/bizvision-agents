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

## Result of the run (2026-12-07, step 1)

Run by the owner, deploying `83dd5cf`.

- Step 0, server: `PREV` = `0e3fc5d`, the secret is present, no stored `assessment` block. IP
  check over 168 h of caddy, api and worker logs: 0 public addresses.
- Deploy: build about 40 s, no migration note, `deployed.`, the public `/healthz` answered.
- **Busy-worker test not achieved.** `new_job` was sent right after `waiting for api to become
  healthy… ok` and got **502 from Caddy**, so the worker was replaced while idle. The healthz watch
  loop (every 2 s) showed no non-200 line.
- After the deploy: `new_job` 202, `ready` in 26 s, attempts 1, EUR 0.099 (2 calls: the crawl
  came from the cache). `ps` healthy, alembic 0010, `ASSESSMENT=absent` smoke passed.
  `deploytest` deleted; `new_job` answered 403 afterwards.

**Findings (read-only, 2026-12-07):**

1. *Caddy restarted on every deploy.* It is not the worker step: `deploy.sh` force-recreated caddy
   at its end on every deploy (for Caddyfile changes), and that output follows `replacing the
   worker (…)` with no heading of its own. A local repro of the deploy sequence (Compose v5.7,
   same depends_on, bind mount, volumes and ports) shows the worker step leaving caddy
   `Running`; only the final step recreates it. To confirm on the server: in the deploy output
   the caddy `Recreate` lines come after `worker-1 Started`. If they come before it, the server's
   Compose behaves differently: report `docker compose version`.
2. *The 502.* The api never answers 502 itself, and an unreachable worker still gives 202 (the
   kick is fire-and-forget). After `ok` the api container is not touched again (the worker step
   shows it `Running`). So the 502 came from Caddy failing to complete the request upstream, and
   the only thing on that path after `ok` is the caddy recreate a few seconds later, which is
   where the `new_job` sent by hand would land. Most likely: the request hit the old caddy as it
   shut down. Not proven: the old container's log, which would show it, was deleted by that
   recreate. The watch loop missed it because the outage was shorter than its 2 s step.
3. *Changed in `deploy.sh`:* after `healthy`, the server checks `/healthz` **through Caddy**
   (`waiting for the api through caddy… ok`, its own address under the public name); caddy is
   recreated only when the Caddyfile it runs differs from the checkout; the worker step prints
   its duration; `WORKER_PAUSE=<s>` waits between the two so the busy-worker test has a real
   window. `--no-deps` on the worker step was not taken: the step lists no services, so it would
   change nothing there, and naming only the worker would stop compose-file changes to caddy
   from being applied.
4. Step 1 below is rewritten accordingly. The busy-worker test is repeated at the next deploy
   (the privacy-notice version bump).

## Result of the run (2026-12-08, step 1 repeated)

Run by the owner, deploying `132bbf9` with `WORKER_PAUSE=20`.

- Deploy: `waiting for the api through caddy… ok`; `new_job` sent during the pause; `worker step
  took 29 s`; the job `ready`, attempts 1, EUR 0.109 (2 calls). `caddy: Caddyfile unchanged, not
  restarted` (caddy up 27 h).
- **Busy-worker check (A4 runbook step 9): passed, closed.**
- Watch loop (every 0.5 s): one run of 502s, about 9 s (18:16:16.7–18:16:25.1), during the api
  container recreate. That is the single-replica api restart: no gap at the worker step and none
  from caddy. Accepted for now; zero-downtime api replacement is a backlog item (spec §13).
- `ps` healthy, alembic 0010, `ASSESSMENT=absent` smoke passed. `deploytest` deleted (nine-table
  check 0, `new_job` 403 afterwards).
- Server, after the deploy: `bv faq import bizvision faq/bizvision.yaml`: 4 new, 4 updated,
  12 unchanged, 4 removed, 0 errors. `bv tenants create bizvision --config
  tenants/bizvision.yaml` stored: the `assessment` block is now present with `enabled: false`,
  privacy notice `2026-12`, the new starter questions. Chat evals 33/33, injection 6/6,
  EUR 0.011. `ASSESSMENT=off` smoke passed.
- **Next:** step 2 (enable).

## Result of the run (2026-12-09, step 3, mail checks)

Run by the owner on the live pages, reminder box unticked.

- **mail-tester: 10/10.** Remarks: no HTML part, no `List-Unsubscribe`; neither cost points.
- **Gmail:** Primary inbox. **Yahoo:** inbox.
- **Outlook.com: Junk.** Microsoft headers: `spf=pass`, `dkim=pass`, `dmarc=pass`,
  `compauth=pass reason=100`, SCL 5, BCL 0, `RF:JunkEmail`. Authentication is fine, so this is
  Microsoft's content and reputation filtering (a new sending domain with plain-text-only mail).
- **Action (A6 plan item 5):** the report email and the reminder now go as `multipart/alternative`,
  fi and en. The plain text part is unchanged. The HTML part is minimal: the same sentences, one
  labelled link ("Avaa raportti" / "Open the report") with the full URL as text under it, the
  signature; no images, no remote resources, no tracking pixels, a few inline styles, `lang` and
  `<title>` set.
- `List-Unsubscribe` is not added in this change (mail-tester gave no points for it); the
  reminder's unsubscribe link is in its body.
- **Deployed `ef6498c`** (HTML part), 2026-12-09. Watch loop (every 0.5 s): one run of 502s from
  19:09:25.8 to 19:09:34.2 (about 9 s) during the api recreate, the same as on 2026-12-08, so the
  gap expected in step 1's "See:" is confirmed. `ASSESSMENT=on` smoke passed (admin check
  skipped: the key was not set in that shell).
- **Outlook.com retest after the deploy, with a fresh account: Inbox.** `Content-Type:
  multipart/alternative`, `X-MS-Exchange-Organization-SCL: 1` (it was 5 with the text-only mail,
  same authentication results).
- **Step 3 is closed:** mail-tester 10/10, Gmail Primary, Yahoo Inbox, Outlook Inbox.

### Step 4, first real end-to-end run (2026-12-09)

- **English flow with reminder consent** on `pekka.laine@bizvision.fi` worked end to end. The
  report email arrived in the Fastmail inbox as HTML, and its link and F5 both showed the report.
  The lead notification at `info@` read "Reminder email allowed: yes" and named privacy notice
  `2026-12`.
- **Usage:** 8 assessments this month, EUR 0.83 in total.
- **`email_link_opened_at` looked broken and is not** (investigated 2026-12-09, closed). The
  report email carries the email token and the lead notification carries the view token, as
  designed (checked by hash on b33aad41 and 61d4797a). Opening the emailed link records the
  open: seen for Yahoo (776a31d6), Gmail in incognito (7d4b86ea), Outlook mobile (c5925184) and
  Outlook web in a normal window (61d4797a, 2 minutes after the click; DevTools showed one
  `GET /report` 200 with the fragment's token). The rows still null were mails whose link was
  never clicked, and b33aad41, whose report was most likely opened from the lead notification's
  view-token link.
- **For the runbook: only clicking the emailed link counts as opened.** Opening the mail does not
  (no tracking pixel, by design), and the lead notification's link never does. Test a reminder
  by clicking the link in the report email, not by opening the report some other way.
- A test now takes the token from the rendered mails (text and HTML part) and checks both
  outcomes through `GET /report`.
- **Open:** the reminder for b33aad41 is due around 12.12. Checking it closes step 4.

- **Backlog:** DMARC from `p=none` to `p=quarantine` after two weeks of clean aggregate reports
  (spec §13).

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
tenant" and "Helpers").

**Laptop, second terminal**, the watch loop (every 0.5 s, leave it running to the end of the step):

```bash
while true; do echo "$(date +%T.%3N) $(curl -s -o /dev/null -w '%{http_code}' --max-time 3 https://agents.bizvision.fi/healthz)"; sleep 0.5; done
```

See: `200` twice a second.

**Why the timing below:** the build takes about 40 s and a job with a cached crawl about 25 s,
so a job sent before `deploy.sh` is finished before the worker is replaced. A job sent after the
api is `healthy` must reach the old worker before the worker step starts, which without a
pause comes within a second. `WORKER_PAUSE` holds the script there.

**Laptop, first terminal:**

```bash
WORKER_PAUSE=20 scripts/deploy.sh <sha>
```

Wait for these two lines, then **at once** `new_job` (see `202`):

```
waiting for the api through caddy… ok
pausing 20 s before replacing the worker (WORKER_PAUSE)
```

See: `previous: <PREV>`, the migrations note only if the deploy has one, `waiting for api to
become healthy… ok`, `waiting for the api through caddy… ok`, then `replacing the worker (…)`
and **`worker step took N s` with N well over 2** (the old worker finished the job first; an
idle worker takes 1–2 s). `caddy: Caddyfile unchanged, not restarted` (unless the deploy changes
the Caddyfile), `deployed.` The watch loop shows **one** run of `502` lasting about 9 s while
the api container is recreated (single replica; before `waiting for api to become healthy… ok`),
and no other non-200 line: none at the worker step or at the end. Then `jobs_now` until the
newest job is `ready` with `"attempts":1`. If N is 1–2 s, or `new_job` did not answer 202, the
test proved nothing: say so in the report.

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
(Done 2026-12-09, see "Result of the run" for step 3.)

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
