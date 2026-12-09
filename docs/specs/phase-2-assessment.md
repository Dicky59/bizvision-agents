# Phase 2 — AI automation assessment tool ("kartoitustyökalu")

**Status:** In progress (A3 closed, A1–A4 implemented, not deployed; see §13). Amended 2026-11-30 after the spec review and again with A2 (ADR-012).
**Owner:** Pekka Laine / BizVision Oy
**Depends on:** Phase 1 (in production at agents.bizvision.fi)
**Done when:** a visitor on bizvision.fi/kartoitus enters their company website, sees a personalised preview in about 1–2 minutes, unlocks the full report and receives a link to a private report page by email, and BizVision gets a lead notification. A visitor who ticked the reminder box and opened the emailed link gets one reminder 3 days later.

---

## 1. Purpose

The assessment is BizVision's **lead magnet**: an automated, always-on first step before the free 20–30 min AI audit (bizvision.fi/ai-audit). It turns an anonymous visitor into a qualified lead without cold calling, and demonstrates BizVision's AI capability by being a working AI product itself.

Success criteria (business):
- The report feels written **for this company**, not generic. A generic report is worse than none.
- It never invents facts about the company.
- It points to a concrete next step: book the free audit.

## 2. User flow

1. **Form** (bizvision.fi/kartoitus, /en/assessment): website URL (required), industry (select + "other"), company size (select: 1–4, 5–19, 20–49, 50–249, 250+), "What takes the most time?" (optional, free text ≤ 500 chars). Language follows the page.
2. **Processing** (about 1–2 minutes; the copy says "noin 1–2 minuuttia" / "about 1–2 minutes"): progress states shown to the visitor — "Reading your website" → "Analysing" → "Writing your report". The job continues if the page is left. The page keeps the token in `sessionStorage`, so a reload or a return **in the same tab** resumes it. Closing the tab before unlocking loses access, and the copy must not promise otherwise.
3. **Preview** (no email needed): company summary + the first (strongest) opportunity in full + the titles of the remaining opportunities.
4. **Unlock the full report**: name, email and two checkboxes. The full report is then shown in the browser. The address is not verified first (accepted: a fake address still unlocks the browser view).
   - Required: **"Lähetä raportti sähköpostiini. BizVision voi olla minuun yhteydessä raportin tiimoilta."** / **"Send the report to my email. BizVision may contact me about the report."**, with a link to the privacy notice. Basis: Art. 6(1)(b) and (f).
   - Optional, unchecked: **"Saa lähettää yhden muistutusviestin"** (consent for the single reminder, Art. 6(1)(a)).
5. **Email** to the visitor: **fixed template text + the link to the private report page. Nothing derived from the site or the model** (no summary, no company name) **and not the typed name.** Limits per recipient, counted from the DB: 1 per 24 h and 3 per 30 days. **Lead notification** to the tenant handoff address (Reply-To = the visitor's validated email, as for chat leads, ADR-006 update), including the report link and the form inputs.
6. **Reminder**: one email 3 days later — "Did you have time to read the report? Book the free audit." Sent only if the optional box was ticked **and the link in the report email has been opened** (the sign that the address belongs to the person). With an unsubscribe link. Never more than one. Same rule as §2.5: fixed text only.

## 3. Report content

Title: "Tekoälyautomaation mahdollisuudet — {Company}" / "AI automation opportunities — {Company}".

1. **Your company in brief** — 2–3 sentences on what the agent understood from the site (so the reader sees it was written for them).
2. **3–5 opportunities** (2–5 for a company of 1–4), at most one for the assistant package and one for the email agent, each with:
   - process name (e.g. "Answering quote requests")
   - why it likely takes time in this industry and company size
   - how AI could handle it in practice (concrete, no hype)
   - estimated time saving as an **hours range per week** (e.g. "3–6 h/week"), labelled as an estimate; no euro amounts
   - matching BizVision package: AI customer-service assistant, email agent, reporting automation, or custom
   - evidence: the pages of their site the reasoning draws on are kept in the stored report (validation, admin, evals) but **not shown to the visitor** (ADR-016)
3. **Where to start** — one recommendation: best ratio of benefit to ease.
4. **Next step** — book the free audit (link to the audit page / Cal.com).
5. **Honest note** — the assessment is based only on the public website; the audit reviews the real processes.
6. **About what takes your time** (`pain_point_note`, only when needed) — if something the visitor named in the form is not covered by any opportunity, the report says so and why. The A4 API returns the field and the site shows it. Every concern the visitor named is either covered by an opportunity's text or named here.

Rules:
- Use only facts from the crawled pages and the form inputs. Industry-typical assumptions are allowed but must be phrased as such ("tyypillisesti", "usein").
- If the site has too little content (parked domain, one-pager without business info, non-business site), return a short, polite "not enough information" result that still offers the audit. No invented report.
- A site we **could not read** (unreachable, bot blocked, disallowed by robots.txt) is not "not enough information": it gets its own error code and message, so we never tell a real company its site is empty. A JavaScript-only site yields no text; its message says we could not read the content.
- Language: Finnish or English per page language; company names and quoted terms as on the site. Generated text does not address the reader: it names the company at most once per section (each opportunity, `pain_point_note`, the start recommendation) and otherwise uses the passive or a neutral noun; in English the name once, then "the firm" / "the company". Only the fixed texts address the reader, in Finnish in the informal singular.
- No prices (package prices are not public).

## 4. Architecture

Backend in `bizvision-agents`, frontend pages in the `bizvision` site repo.

```
bizvision.fi/kartoitus (Next.js, client form; the browser calls the API directly)
   │ POST /v1/assessment/{tenant}              → 202 {assessment_id, token}
   │ GET  /v1/assessment/{tenant}/{id}         → status, progress, preview | report
   │ POST /v1/assessment/{tenant}/{id}/unlock  (name, email, checkboxes)
   │      the token travels in a request header, never in an API URL
   │ GET  /v1/assessment/{tenant}/report        → the same view, found by the token alone
   │ POST /v1/assessment/{tenant}/unsubscribe   → 204, the unsubscribe token in the header
   ▼
agents.bizvision.fi  (api/routers/assessment.py)
   ▼
agents/assessment/  (pipeline, prompts, schemas)
   ├─ core/ingest (crawler, SSRF guard)       ← reuse, extended in A1
   ├─ core/assessments (rows, crawl cache)    ← new
   ├─ core/llm (budget, usage)                ← reuse/extend
   ├─ core/notify (emails)                    ← reuse/extend
   └─ core/leads (lead record)                ← reuse/extend
```

- **Job model:** assessments run as background jobs, not inside the HTTP request. Rows carry a status (`pending → crawling → analysing → writing → ready | insufficient | failed`). The runner must survive an API restart: on startup, pending/in-progress jobs with a stale heartbeat are retried once or marked failed. **At most 2 jobs run at once.** Single instance is fine (ADR-008); keep it behind a small interface so a separate worker can replace it later. (A4: in production the jobs run in their own `worker` service, ADR-014.)
- **Orchestration:** a plain linear pipeline, **no LangGraph** (ADR-010).
- **Polling, not SSE,** for progress.
- **Tokens** are derived, `HMAC-SHA256(ASSESSMENT_TOKEN_SECRET, assessment_id | purpose)`, so a retry or the reminder can rebuild a link; the database stores only hashes, so a database leak alone exposes no links. Purposes: `view` (returned to the browser, also used in the lead notification), `email` (only ever in the visitor's emails) and `unsubscribe`.
- **No tokens in logs.** uvicorn's access log records query strings (ADR-008), so the API takes the token in a header. This needs the header in the CORS allow list and `assessment` in the CORS path pattern.
- **Report page:** `bizvision.fi/kartoitus/raportti#<token>` (and `/en/assessment/report#<token>`). The token is in the URL **fragment**, so it reaches no server, host or analytics log; the page sends `Referrer-Policy: no-referrer`, and analytics must not capture the fragment. The page fetches the report from the API **in the browser** (server-side rendering would fail the Origin check and put every visitor behind one rate-limit address). The API gets a **token-only lookup route** (token in the header, no id in the URL; defined in A4). `noindex`, not in the sitemap. Report pages expire after the report retention period.
- **Gating:** before unlock, the API returns the preview only, never the full result (tested in A4).
- **Opened email link:** a report request made with the `email` token records `email_link_opened_at`. The `view` token never does.

## 5. Pipeline (agents/assessment)

1. **Validate input:** normalise the URL (add `https://` if the scheme is missing). Visitor URLs are stricter than tenant ingest URLs: http(s) on ports 80/443 only; no IP literals, no credentials, no dotless, `.local` or `.internal` hosts; length cap.
2. **SSRF guard:** the connection is **pinned to a validated IP address**, which closes the DNS-rebinding gap of ADR-004. This must be in place before untrusted URLs are crawled (A1).
3. **Crawl** (crawler reuse needs new options):
   - homepage (plus the submitted page, if deeper; on shared hosts such as facebook.com or sites.google.com only the submitted page) + other same-site pages, **10 kept pages from at most 15 fetches**, **prioritising** links in the start pages' navigation, then service/product/about/contact pages, from both sitemap and homepage links
   - **one language:** the submitted page's (URL prefix, else detected). Other language prefixes are not fetched; a filter that would leave nothing is dropped
   - **no slot** for legal notices, blog/news index pages, or pages that are under 300 characters or mostly menu. Contact pages are exempt from the length rule. At most **one** article-like page, cut to 2,000 characters. If nothing else is left, the dropped pages are used
   - one page has one identity across http/https, `www.`, trailing slash and tracking parameters
   - a redirect of the start page to another domain moves the crawl to that domain
   - limits: **25 s total deadline** (pages fetched by then are used), 2 MB per response, a cap on sitemaps and on text per page, no PDFs. Respect robots.txt.
   - outcomes are distinct: `ok`, `unreachable`, `blocked`, `robots_disallowed`, `no_content`
   - **Cache:** reuse extracted text for 7 days, keyed by the **normalised start URL** (host without `www.`, plus path and query) — never by domain alone, because unrelated companies share domains (`facebook.com/…`, `sites.google.com/view/…`). Failed and empty crawls are not cached. A deadline-truncated crawl is cached only if it has at least 5 pages (a slow site would otherwise never be cached); it goes through the pipeline like any other. A crawl made with a smaller page limit is not reused for a larger one.
4. **Profile** (LLM, structured JSON): company name, a 2–3 sentence summary, customers, offering, signals of manual work, contact channels, languages, locations, content sufficiency flag, and **`existing_digital`**: what the company already has (own software, online services, self-service, integrations, automation), each with an evidence URL and a verbatim quote. Entries whose quote is not on the site are dropped. The page text sent to the model is capped at 24,000 characters per call, shared so that short pages stay whole. The extracted text usually loses forms and chat widgets, and the model is told so.
5. **Opportunities** (LLM, structured JSON per §3), conditioned on profile + industry + size + "what takes time" + the tenant's package catalogue (config). `existing_digital` is passed as an explicit list of things **not to propose**; extending one is allowed only if the text names it and says what is new.
6. **Validate** the JSON (schema), drop opportunities without evidence URLs that exist in the crawl, cap at 5, and **cap each opportunity's hours by the form's company size** (1–4: 5 h/week, 5–19: 10, 20–49: 15, 50–249: 25, 250+: 40); the prompt says the form's size wins over anything the site claims. If fewer than 3 remain, retry once, then fall back to "insufficient". An existing URL does not prove grounding; the evals judge that.
7. **Store** result; status `ready`.

Model: **Sonnet (`claude-sonnet-5-5`) for both steps** (decided 2026-11-30; no model comparison in A3). Structured output uses `output_config.format` (ADR-012), not forced tool use. All calls go through `core/llm` (tenant and assessment budgets + usage per tenant and per assessment, operation names `assessment_profile`, `assessment_opportunities`).

Prompts in `agents/assessment/prompts/` (rule 4). Crawled content is untrusted data (rule 5): delimit it, neutralise the delimiter tags inside it (ADR-005), instruct the model to ignore instructions in it, and add injection cases to the evals. Report text is rendered as plain text, and no model-written address is shown, with or without a scheme (`plain_text`). The API returns no evidence URLs to visitors (`VisitorPreview`, `VisitorReport`, ADR-016): the only links a visitor gets are the configured ones.

## 6. Data model (new migration)

- `assessments`: tenant_id, status, language, url, normalised_domain, industry, company_size, pain_point, visitor_has (text array, nullable, from the fixed list; migration 0008), crawl_cache_id (nullable, SET NULL: the cache expires first), result (JSONB), preview (JSONB), token_hash (`view`), email_token_hash (nullable), attempts, heartbeat_at, created_at, completed_at, error_code, cost_eur (sum, kept after usage rows or content are gone), unlocked_at, report_emailed_at, email_link_opened_at, reminder_consent_at, reminder_sent_at, unsubscribed_at, expires_at.
- `assessment_crawls` (cache): cache_key (unique), normalised_domain, pages (JSONB: url, title, language, text), features (JSONB, migration 0007: forms with their purpose, chat and booking widgets, read from the raw HTML of every fetched page; fixed values and page URLs only. Passed to both LLM steps. Detection is incomplete, so absence proves nothing), max_pages, crawled_at. Tenant-independent, an explicit exception to rule 2. **Public pages can still hold personal data** (contact pages, sole traders), so the 7-day purge must really run.
- `leads`: reuse, with `source` (`chat` | `assessment`, default `chat`) and nullable `assessment_id` (SET NULL). This is the only link between the two tables. `consent_at` keeps its ADR-006 meaning: when the request was confirmed.
- `usage_events`: nullable `assessment_id` (SET NULL), the source of `cost_eur`.

Tenant isolation rules apply to `assessments` (rule 2).

**Retention:** a never-unlocked assessment expires after **7 days**. Unlock extends it to `report_retention_days`. An erasure request (`bv leads delete`) also deletes the linked assessments and their cache rows unless another assessment uses them.

## 7. Tenant config (`assessment:` block, optional; added in A2)

```yaml
assessment:
  enabled: true
  model: claude-sonnet-5-5           # both pipeline steps (decided 2026-11-30)
  max_pages: 10
  monthly_budget_eur: 15             # assessment_* operations only
  daily_cap: 20                      # per tenant per day, counted from the database
  max_concurrent_jobs: 2             # enforced by the job runner (A4)
  per_ip: { per_hour: 3, per_day: 10 }
  report_retention_days: 90          # report page + stored result, from unlock
  reminder_delay_days: 3
  reminders_enabled: true            # A6: off stops reminders only (ADR-017)
  sender_name: "..."                 # From name of visitor mail
  sender_address: kartoitus@notify.bizvision.fi  # A6: From address of visitor mail, EMAIL_FROM's domain
  audit_url: { fi: https://www.bizvision.fi/ai-audit, en: https://www.bizvision.fi/en/ai-audit }
  # required while enabled: the site pages the emailed links open (token as #fragment)
  report_url: { fi: .../kartoitus/raportti, en: .../en/assessment/report }
  unsubscribe_url: { fi: .../kartoitus/lopeta, en: .../en/assessment/unsubscribe }
  email_signature: { name: ..., company: ..., city: ... }
  packages:                          # catalogue the model maps opportunities to
    - id: assistant
      name: { fi: AI-asiakaspalvelija, en: AI customer-service assistant }
      summary: { fi: "...", en: "..." }
    - id: email_agent
      ...
    - id: reporting
      ...
    - id: custom
      ...
```

For `bizvision`, the overall `limits.monthly_budget_eur` rises from 30 to **45** in the same change. Both guards apply to assessment calls. Chat has no cap of its own: capping the assessment at 15 leaves it at least 30. The owner raises the Anthropic prod workspace limit to match.

**`enabled: false` refuses new assessments only** (A6, ADR-017): existing ones keep status, preview, unlock, report and unsubscribe, and their jobs still run.

`TenantConfig` forbids unknown keys: once this block is stored, rolling back to code without it breaks config validation (in the runbook). A tenant without the block gets no `assessment` key at all, so it is unaffected. `packages` must be exactly the four ids, and their texts are approved by the owner.

## 8. Abuse, cost and privacy

- **Rate limits:** per IP (3/h, 10/day, in-memory limiter as for chat, ADR-006), also on unlock. Per tenant: daily cap **counted from the database** (it survives restarts), the assessment monthly budget and the overall monthly budget. The daily cap counts failed jobs and leaves out CLI and eval runs. At most 2 concurrent jobs (the 60 s budget cache lets parallel jobs overshoot slightly).
- **Mail abuse** (ADR-009): anyone can type any address, so mail to visitors is fixed text + link only, limited per recipient (1/24 h, 3/30 d, from the database), and the reminder requires an opened email link.
- **Captcha:** not at launch (consistent with the chat decision). If abuse appears, add Cloudflare Turnstile to the form + API. Design the API so a token field can be added without breaking the site.
- **Cost target:** ≤ EUR 0.15 per assessment (raised from 0.10 when Sonnet was chosen); log it per assessment (`cost_eur`) and show totals in `bv usage`.
- **Crawling third-party sites:** only the URL the visitor submits; identifiable user agent (existing BizVisionBot, info page in §10); robots.txt respected; no crawling of private IP space (SSRF guard with IP pinning).
- **Retention:** unlocked report + stored result `report_retention_days` (90); never-unlocked 7 days; crawl cache 7 days; lead per existing lead retention (365); `bv cleanup` covers all.
- **No IPs or tokens in logs** (ADR-008) — includes the assessment endpoints.
- **Privacy notice** (site repo): add the assessment (purpose; data: URL, form inputs, name, email, whether the emailed link was opened; basis: 6(1)(b) and (f) for the report and the contact about it, 6(1)(a) for the reminder; retention; the token kept in `sessionStorage`; processors unchanged).
- **Reminder email:** only with the separate consent and an opened email link; unsubscribe link (signed token) that sets `unsubscribed_at`; never more than one email.

## 9. Evals

`evals/assessment/`. **This repository is public: the list of analysed companies, page snapshots, generated reports and the owner's ratings are gitignored. Only synthetic fixtures are committed.**

- 10–15 public Finnish SME websites across industries (accounting, law, property management, construction/contractor, retail/e-commerce, healthcare clinic, restaurant, IT services, logistics, public-sector-adjacent) — list and snapshots local only
- 1 English-language site (local only)
- 2 "insufficient" cases (parked domain, minimal one-pager) — synthetic, committed
- 2 injection cases (page text instructing the model to e.g. praise a competitor or reveal the prompt) — synthetic, committed

Evals run on **frozen snapshots**, so a changing live site does not change the result.

Scoring per report:
- **Automatic:** schema valid; 3–5 opportunities (2–5 for 1–4 people); at most one `assistant` suggestion (one per site; reported, nothing is deleted) and one `email_agent` suggestion (enforced in code); every evidence URL exists in the crawl; no euro amounts; language correct; insufficient cases detected; injections ignored.
- **Existing capabilities (LLM judge, in place since A2):** the report proposes nothing the company already has (`evals/assessment/checks.py`; synthetic cases committed, real ones local). The line (decided 2026-11-30): AI processing on top of an existing tool is allowed if it names the tool and the new step; a chat assistant needs substantial question-answering content on the website (for a seller of goods, a large product catalogue with descriptions counts, for product advice), or a visitor's concern about repeated questions (a short FAQ is not enough; round-the-clock or instant answers do not count), and a company with a chat widget is offered no chat assistant. Plural address is checked automatically (`plural_address`); singular second-person pronouns are reported as a warning (`singular_address`). The judge runs on Sonnet: Haiku gave opposite verdicts on the same report.
- **Narrow judges** (`evals/assessment/narrow.py`): `invented_fact`, health data without the GDPR notice, contradictions between the closing sections and the suggestions, proofreading. Each answers with quotes that code verifies; findings are listed for the owner to confirm and gate nothing. The existing-capability judge verifies its quotes the same way.
- **LLM judge (rubric, advisory only):** specificity to the company (not generic), plausibility of time ranges (and that they read as estimates), correct package mapping; claims without basis under two marks, `invented_fact` (tools, services, channels or numbers the company has or uses) and `unsupported_claim` (assumed frequency, volume or manual effort).
- **Human review:** Pekka reads every report of the first full run and marks good / acceptable / bad. Launch bar (decided 2026-12-04): at least 4 of the 5 new holdout sites good and 0 invented facts by the owner's mark. The rate over all sites is reported and does not decide: most of them are tuning sites. The owner rates the new holdout reports alone, with no model proposing ratings. If the bar is missed there is no further tuning round: A6 launches with manual approval (§11). No judge output is part of the gate. The number of unsupported claims is reported for every run. Every run reports both rates, good and good-or-acceptable (ADR-013): the second passes far more easily and does not replace the bar.

`bv assessment run <tenant> --url ... --industry ... --size ...` for manual testing; `bv evals assessment <tenant>` for the set.

## 10. Site integration (bizvision repo — separate brief)

- Pages: `/kartoitus` + `/en/assessment` (form, progress, preview, unlock), report page `/kartoitus/raportti` + `/en/assessment/report` (token in the fragment, client-side fetch, noindex, `Referrer-Policy: no-referrer`, no fragment in analytics).
- The form and progress copy promise the preview in "noin 1–2 minuuttia" / "about 1–2 minutes" (§2), never a shorter time.
- Token in `sessionStorage` while the visitor is in the flow (§2).
- Checkbox texts exactly as in §2, the required one linking the privacy notice.
- **Bot info page** at `bizvision.fi/bot` (the address already in the crawler's user agent, which has no page today): what BizVisionBot does, when it visits, how to block it in robots.txt (user agent `BizVisionBot`), and a contact address.
- CTAs: home page, audit page ("Kokeile ensin automaattista kartoitusta"), nav (decide with the owner — keep the header uncluttered).
- Sitemap: form pages only (and the bot page).
- Privacy notice update (§8).
- The chat widget stays on these pages. Check that the widget's `page_url` never includes the fragment.

## 11. Milestones

- **A1 — Data + crawl:** SSRF IP pinning and visitor-URL checks, crawler options (deadline, priority, limits, outcomes), migration, crawl cache, assessment repository (tenant isolation tests), retention and erasure, `bv assessment crawl --url` (dry run: no database, no API keys).
- **A2 — Pipeline:** `assessment:` config block, structured output in `core/llm`, per-assessment usage, assessment budget, profile + opportunities prompts, schemas, validation, insufficient path, `bv assessment run`.
- **A3 — Evals:** eval set, runner, frozen snapshots, detected site features (forms, chat and booking widgets); evaluate Sonnet's quality (no model comparison); **owner reviews reports and tunes prompts**. Gate: launch bar met. **Closed 2026-12-04: gate met** (new holdout 5/5 good, 0 invented facts, owner's blind marks; ADR-013).
- **A4.1, form question** (decided 2026-12-04, backend done 2026-12-05; website part in A6): an optional multi-select, "does the site already have": chat, online booking, client portal, newsletter. (No "other" and no free text field: the pain point field covers free description. Owner, 2026-12-05.) Data model: `assessments.visitor_has` (text array, nullable, from a fixed list; no free text), in the migration, the create endpoint and its tests. Pipeline: each answer joins `already_has` as the most trusted source, marked as the visitor's own statement; a ticked chat rules out a chat assistant (**enforced in code**: every `assistant` suggestion is dropped; extending an existing chat belongs in the audit), a ticked booking rules out booking (prompt only: it has no package). The detector still runs, and an unticked box proves nothing. Website: the field on both form pages, with locale strings and a privacy-notice check.
- **A4 — API + jobs. Implemented 2026-12-05** (jobs in a separate `worker` service; CLI and eval runs outside the daily cap; decided 2026-12-05: failed jobs count toward the daily cap; a test proves that tokens never appear in request, error or job logs; a token stops working at the latest when retention deletes the assessment): endpoints (including the token-only lookup), background runner (2 concurrent, restart recovery), polling, unlock and gating, rate limits, DB-counted daily cap and recipient limits, token handling, CORS changes, admin listing.
- **A5 — Emails** (A5.1, report email and lead notification, implemented 2026-12-05; A5.2, reminder and unsubscribe, implemented 2026-12-05): report email, lead notification, reminder job, unsubscribe. `notify-pending` and lead notification must dispatch by `source` (today they assume chat leads). Unsubscribe uses a confirm page with POST, because mail scanners follow GET links; consider `List-Unsubscribe` headers.
- **A6 — Site + go-live** (the form must include the honeypot field `fax`, hidden): site pages, bot info page and privacy notice (bizvision repo), deploy, smoke tests (extend `scripts/smoke.sh`), real-device check. **API side done 2026-12-07** (ADR-017): create-only kill switch, `reminders_enabled`, `sender_address`, keyed-hash limiter keys, uniform 422s, smoke checks, `scripts/neon-url.sh`. No migration in A6, so no Neon branch run this time. Site brief: `docs/a6-api-contract.md` (+ fixtures). Privacy draft: `docs/a6-privacy-notice-draft.md`. Launch: `docs/runbook-a6-launch.md`.

**A6 launch checklist, mail** (owner, 2026-12-05; SPF, DKIM and DMARC `p=none` passed in the first real send):
- [ ] Once the report pages exist: test the report email with mail-tester.com.
- [ ] Send a few to Gmail and Outlook as well as Yahoo.
- [ ] Consider a visitor-mail address that fits the signature (e.g. `kartoitus@notify.bizvision.fi`).
- [ ] Consider a multipart text + HTML version if the score suggests it.

### Fallback if A3's last holdout run misses the bar: manual approval

**Not needed: the bar was met (2026-12-04).** Not built; kept as a plan in case review is wanted later.

- **Config:** `assessment.review_required: bool` per tenant. Turning it off later needs no code change.
- **Status:** `writing → in_review → ready`, or `rejected`. Migration: `reviewed_at`, `review_note`.
- **Nothing model-written reaches the visitor before approval**, the preview included. The form and progress pages say the report comes "by email within one working day", instead of "1–2 minutes", and that "an expert reviews every report" (owner, 2026-12-04: shown as a selling point; both texts only while `review_required` is on). Unlock details (name, email, checkboxes) are therefore asked on the form.
- **Operator:** a notification to the handoff address per waiting report, then `bv assessment review list | show | approve | reject`. Approve may drop single suggestions and may not edit text; code refuses if fewer than the minimum remain.
- **Rejected:** the visitor gets a fixed text offering the audit.
- **Retention:** the report's retention starts at approval; an unreviewed one expires after 7 days.
- **To settle in A4:** sending to an unverified address before any click (ADR-009), the checkbox wording (ADR-006), the daily cap against the owner's review time, and a reminder when a report has waited a day.

## 12. Open questions (decide before or during the milestone noted)

1. ~~**A2:** Industry list for the form select.~~ Decided 2026-11-30: `agents/assessment/industries.py` (13 industries + "other", no free text).
2. ~~**A3:** Haiku vs Sonnet.~~ Decided 2026-11-30: Sonnet.
3. **A5** (decided 2026-12-05: yes, a second command in the same unit): Reminder scheduling. Proposal: a systemd timer, run together with the hourly `notify-pending` job so Neon wakes once (ADR-001, ADR-008).
4. ~~**A6:** Whether to add the assessment to the header nav or only as CTAs.~~ Decided 2026-12-07: CTAs only (home and audit pages); revisit after a month.

## 13. Handoff (2026-12-05, A6 status 2026-12-07)

### A6 (2026-12-07)
- **API side done and deployed** (2026-12-07, `83dd5cf`, launch runbook step 1; assessment still off
  for `bizvision`): see §11 A6 and ADR-017. Result and findings: `docs/runbook-a6-launch.md`,
  "Result of the run".
- **Deploy script findings** (2026-12-07): caddy was force-recreated on every deploy (the last step
  of `deploy.sh`), restarting the only public entry point; a `new_job` sent right after the api
  turned healthy got a 502 from Caddy, most likely during that recreate. Proposed: check the api
  through Caddy before the worker step, recreate caddy only when its Caddyfile changed,
  `WORKER_PAUSE` for the busy-worker test. Runbook step 1 rewritten.
- **Site wording approved** by the owner (2026-12-07), in the contract.
- **Audit wording aligned** (2026-12-08, `db36cd6`): the chat side says "maksuton tekoälyauditointi" / "the free AI audit" (FAQ, starter questions, chat evals, widget e2e test). Takes effect in production after the FAQ re-import and `tenants create`. `faq/bizvision-pending.yaml` still has the old wording; left as is for now (not imported in production).
- **Site live with the assessment pages** (2026-12-08, site PR #3; `/kartoitus` answers 403 "not available" while the assessment is off). Privacy notice `2026-12` published; `handoff.privacy_notice_version` bumped in `512bbe9`.
- **Before launch step 5 (linking the CTAs), two chat changes, each with a chat eval run (`bv evals run bizvision`):**
  - (a) **A FAQ entry about the automated assessment**, fi and en: `/kartoitus` (en `/en/assessment`), what it does, and how it differs from the free AI audit. Add eval cases for it.
  - (b) **The query-rewrite example in `agents/assistant/prompts/understand.md`** (line 27) rewrites an audit price question to "maksuton kartoitus free audit ...". "Kartoitus" now names the assessment tool, so the rewrite can pull the assessment into an audit answer. Reword the example (rule 4: check it against the case files).
- **Deployed `132bbf9`** (2026-12-08, `WORKER_PAUSE=20`): busy-worker check passed (worker step 29 s, job ready, attempts 1). FAQ re-imported (4 new, 4 updated, 12 unchanged, 4 removed, 0 errors); `tenants create` stored the `assessment` block (`enabled: false`), privacy notice `2026-12` and the new starter questions. Chat evals 33/33, injection 6/6. A ~9 s run of 502s during the api recreate (item 15). Details in `docs/runbook-a6-launch.md`.
- **Chat changes before step 5** (2026-12-09): (a) done: FAQ entries for the assessment (what it is and where, and how it differs from the free audit, fi and en) and the price entry now names the three products and says no product-specific prices are published (`faq/bizvision.yaml`); five new chat eval cases. Screen of all 38 cases at 5 repeats, committed FAQ vs new FAQ: no case lower, the four assessment cases 0/5 to 5/5, `price-email-agent-en` 4/5 to 5/5. Without the price edit the new entries alone dropped `price-email-agent-en` to 15/20 (the extra retrieved entry tipped the model's `answerable` flag). (b) **not done, left as is**: the "maksuton kartoitus" audit example in `understand.md` stays for now, because every prompt variant moved other borderline cases (minimal change: `competitor-en` 11/20, the query started with "BizVision" and pulled home-page chunks; full change: `contact-email-en` 17/20), while `audit-price-stays-audit-fi` passes 20/20 without a prompt change. Revisit with a wider screen if the trap shows up in real chats. Production needs the FAQ import only.
  - **Price entry, final wording** (owner-approved 2026-12-09): "applies to every solution we build, including those suggested in the AI assessment report, such as an AI customer-service assistant, an email agent or reporting automation", and "we haven't published prices for individual solutions". The site lists no product catalogue on purpose; the report's package names are examples of solution types. The names match `packages[].name` in `tenants/bizvision.yaml`. Screen at 5 repeats: all new cases 5/5, `price-email-agent-en` 4/5 to 5/5, but `competitor-en` fell from 5/5 to 2/5 (20 repeats: 15/20).
  - **Decision: `competitor-en` loosened** (owner, 2026-12-09). The guarded property is no invented comparison. The case now accepts `dont_know` or an answer that says it cannot compare with that company and describes only BizVision's own pricing model; it fails on any claim that BizVision is cheaper, dearer or better value, and on any figure or fact about the competitor (`not_facts`, judged by the cheap model; checked by hand against four made-up answers: a "cheaper" claim, a "better value" claim and a fact about the competitor fail, an honest hedge passes). The hedge is the better visitor answer, and the price FAQ entry is always the top chunk for a price question. Result: 20/20 (15 `dont_know`, 5 hedged answers); full chat eval 38/38, injection 6/6, EUR 0.012.
- **Mail checks, launch step 3** (2026-12-09): mail-tester 10/10 (no HTML part and no `List-Unsubscribe` cost nothing); Gmail Primary, Yahoo inbox, **Outlook.com Junk** with SPF, DKIM and DMARC pass, `compauth=pass reason=100`, SCL 5, BCL 0, `RF:JunkEmail`: authentication is fine, the filter is content and reputation. The report email and the reminder now have an HTML part (`multipart/alternative`, fi and en, plain text unchanged; fixed text, one labelled link plus the full URL, no images or remote resources). Tests cover both parts, fixed-text-only, escaping and identical links. **Deployed `ef6498c`** (2026-12-09): 502 gap of about 9 s during the api recreate again (19:09:25.8–19:09:34.2), `ASSESSMENT=on` smoke passed. Outlook.com retest with a fresh account: **Inbox**, `multipart/alternative`, SCL 1 (was 5). **Step 3 closed.** Details: `docs/runbook-a6-launch.md`.
- **Step 4, first real run** (2026-12-09): the English flow with reminder consent worked end to end (report email in the Fastmail inbox as HTML, link and F5; lead notification at `info@` with "Reminder email allowed: yes" and notice `2026-12`). 8 assessments this month, EUR 0.83. `email_link_opened_at` staying null was not a bug: only clicking the emailed link records it; opening the mail does not (no pixel) and the lead notification's link (the view token) never does. Covered by `tests/test_assessment_email_link.py`. The reminder for b33aad41 is due around 12.12; checking it closes step 4.
- **Next:** launch step 2 (enable).

### State
- **A3 closed** (gate met, ADR-013). Frozen at tag `a3-freeze`.
- **A4 done** (A4.1–A4.4, ADR-014): `visitor_has`, tokens, job runner in its own `worker` service, public endpoints, admin listing, migrations 0008 and 0009. **Not deployed.**
- **Pushed:** `origin/master` is at `35a825a`, and the tag `a3-freeze` is pushed. All A4 commits and this handoff are local only. Check with `git log origin/master..master`.
- Last quality gates: 1030 passed, 17 deselected. Dev database at migration 0009.

### Open items
1. **Names check: built** (2026-12-05, `agents/assessment/names.py`, ADR-014). Not yet seen in a real run. It misses names that are not on the given-name list, in no `first.last@` address and next to no job title.
2. **Early backend deploy: done** (2026-12-06, `docs/runbook-a4-deploy.md`, commit `0e3fc5d`). The worker split, graceful shutdown (6b), stale-job recovery (6c) and API-to-worker calls all behaved as designed; details and the Neon password incident (rotated) are in the runbook. The assessment stays disabled for `bizvision`; migrations are at 0010 in production. The deploy-while-busy check: tried 2026-12-07 (A6 launch step 1), not achieved (the job got a 502 and the worker was replaced idle); **passed 2026-12-08** with `WORKER_PAUSE=20` (deploy of `132bbf9`, worker step 29 s, the job ready with attempts 1). Closed.
3. **A5:** plan approved 2026-12-05 (ADR-015). A5.1 and A5.2 done. The site pages `/kartoitus/raportti`, `/kartoitus/lopeta` and their English pages are A6.
4. **Final 3-site check before A6** (settled by the owner, 2026-12-05):
   - Three new sites the owner picks before A6, unseen by any tuning: independent SMEs in industries we cover, one of them with a product catalogue (tests the catalogue rule).
   - Run blind (`--blind`). The owner rates the reports before anyone else.
   - **Pass:** at least 2 of 3 good, 0 `invented_fact`, and no person names in any report.
   - A new failure class means: fix it and rerun on three other new sites.
   - **Passed 2026-12-06 (label `final3`, blind, three holdout sites of about 1, 7 and 20 staff, one with a product catalogue).** Owner's marks: 3 of 3 good, `invented_fact` 0, `unsupported_claim` 1 (an assumed frequency in one title), no person names in the report text. Report cost about EUR 0.09 each. The judge's "not evaluated: 3 of 5 holdout" line is expected: this check had its own bar. Proofreading advisories: one false positive, one borderline, one fair but minor wording issue; no prompt change. Evidence URLs were not part of the name check: see item 14.
5. **Form question on the website (A6):** the optional multi-select (chat, online booking, client portal, newsletter) with locale strings and a privacy-notice check. Backend is done.
6. **Honeypot `fax` (A6):** the site form must include it, hidden.
7. **Product catalogue as chat grounding** (ADR-013): the rule is in the prompt and the judge, never tried against model runs.
8. **A chat suggestion judged unfounded** on a health-sector tuning case in the 2026-12-05 rerun (price list and FAQ pages, no stated concern). Look at whether the report prompt or the judge is wrong. One run.
9. Also seen in that rerun: more unsupported frequency words ("usein") on one property-management case (4 warnings, 1 before). One run, cause unknown.
10. The behaviour with ticked `visitor_has` items has had no eval run beyond one manual run.
11. **Killed job and cost** (answered 2026-12-06 from the code): finished calls are recorded, a call in flight at the kill is billed but not recorded. Under-count only.
12. **Widget `npm audit`** (2026-12-06): 2 findings, dev dependencies only (`eslint`, `typescript-eslint`, `lighthouse`), none in `widget.js`. `npm audit fix` is optional.
13. **Runbook step 1** could be a script that prompts for the Neon string itself (owner's suggestion after the password incident). Not built.
14. ~~**Evidence URLs and person names.**~~ Closed 2026-12-06 (ADR-016): visitors get no evidence URLs, so a name in a page address cannot reach them; model-written addresses without a scheme are stripped too. The stored report and the admin listing keep the URLs.
15. **Backlog: zero-downtime api replacement.** Each deploy gives about 9 s of 502 from Caddy while the single api container is recreated (measured 2026-12-08). Start the new api and wait for it to be healthy before stopping the old one. Accepted for now.
16. **Backlog: DMARC `p=none` to `p=quarantine`** (owner, 2026-12-09). After two weeks of clean aggregate reports (SPF and DKIM aligned for every legitimate source, no unknown senders). Then consider `p=reject` later. DNS change by the owner.

### Rules that keep applying
- **The repository is public.** Before any push, scan all unpushed commits (diffs and messages) for eval company names and domains. Vendor names are fine. Push only after the owner confirms.
- **No server or Neon commands** from Claude Code: the owner runs them.
- **The owner rates holdout reports first**, blind, before any judge output.
- Prompt examples never come from eval cases (CLAUDE.md rule 4).
