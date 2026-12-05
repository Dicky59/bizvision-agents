# bizvision-agents

Multi-tenant agent platform of BizVision Oy. Phase 1 (shared core + AI customer-service assistant)
is in production; phase 2 (AI automation assessment) is in progress.
See `CLAUDE.md` for conventions and `docs/specs/` for the specs.

## Quick start (Git Bash)

```bash
cp .env.example .env            # fill in API keys when needed
docker compose up -d db         # postgres 16 + pgvector (also creates the bv_test database)
uv sync
uv run alembic upgrade head
uv run uvicorn api.main:app --reload --port 8000   # GET /healthz -> 200
```

Locally, create the tenant from `tenants/bizvision.local.yaml` (gitignored; adds the localhost origins), not the committed production `tenants/bizvision.yaml`:
`uv run bv tenants create bizvision --config tenants/bizvision.local.yaml`.

## Quality gates

```bash
uv run ruff format .
uv run ruff check . --fix
uv run pyright
uv run pytest
```

Tests use the separate `bv_test` database (`TEST_DATABASE_URL`). It is created by
`docker/initdb/01-create-test-db.sql`, which Postgres only runs on a **fresh volume**. If your
volume predates it, either `docker compose down -v && docker compose up -d db` (wipes dev data)
or run `docker compose exec db psql -U bv -d bv -c "CREATE DATABASE bv_test OWNER bv"`.

Live tests (real Anthropic/OpenAI calls, a few cents; write only to `bv_test`):
`uv run pytest -m live` — needs `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` in `.env`.

## Tenants

```bash
uv run bv tenants create bizvision --config tenants/bizvision.yaml   # slug must match the YAML
uv run bv tenants show bizvision
uv run bv tenants list
```

## Knowledge base (ingestion & retrieval)

Needs `OPENAI_API_KEY` in `.env` (embeddings). Re-running any of these skips unchanged content.

```bash
uv run bv ingest bizvision --dry-run            # crawl + show extraction only (no embeddings, no DB writes)
uv run bv ingest bizvision                      # crawl the tenant's website and index it
uv run bv ingest bizvision --files docs/a.pdf --files docs/b.md   # index local files instead of crawling
uv run bv faq import bizvision faq/bizvision.yaml   # FAQ becomes exactly the entries in the file
uv run bv search bizvision "Paljonko AI-asiakaspalvelija maksaa?" --lang fi --top-k 5
```

## Chat with the assistant (terminal)

Needs `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` in `.env` and an ingested tenant. Uses the same
graph, guards and persistence as the API will; empty line or `/quit` leaves and prints the session cost.

```bash
uv run bv chat bizvision                       # language detected per message
uv run bv chat bizvision --lang en --show-debug   # intent, search query, relevance, timings
```

## Evals

```bash
uv run bv evals run bizvision --repeat 3                       # golden set, tenant's model
uv run bv evals run bizvision --model claude-haiku-5-5 --model claude-sonnet-5-5 --repeat 3
uv run bv evals run bizvision --only seo-fi --repeat 6         # a single case, repeated
```

Real API calls (Haiku run: about EUR 0.04; Sonnet about 20x). Prints pass rate, injection rate,
TTFT median/p90, cost, flaky cases and a min_relevance calibration table; exits 1 below target
(>= 90 % pass, 100 % injection). Cases live in `evals/<slug>.yaml`.

## Assessment (phase 2, in progress)

```bash
uv run bv assessment crawl --url yritys.fi     # dry run: which pages would be read
```

No database, tenant or API keys. It applies the rules for visitor-typed URLs and the assessment
crawl limits (10 pages, 25 s), prints the pages in priority order and the outcome, and exits 1 if
nothing was readable.

## Public API

```bash
uv run uvicorn api.main:app --reload --port 8000
```

| Endpoint | Purpose |
|---|---|
| `GET /v1/widget/{tenant}/config` | Public widget config (whitelisted fields) |
| `POST /v1/assistant/{tenant}/chat` | SSE stream: `meta`, `token`*, `sources`, `lead_form`, `done`, `error` |
| `POST /v1/assistant/{tenant}/leads` | Lead with explicit consent; the tenant is notified by email |
| `/v1/admin/tenants/{slug}/assessments` | Assessments, metadata only |
| `/v1/assessment/...` | Assessment: create, status/preview, report by token, unlock (`X-Assessment-Token`) |
| `/v1/admin/...` | Tenants, ingest, files, FAQ, usage, leads (`Authorization: Bearer $ADMIN_API_KEY`) |
| `GET /widget.v1.js` | The built widget (`Cache-Control: public, max-age=86400`) |
| `GET /healthz` | Liveness |

Public routes require an `Origin` listed in the tenant's `allowed_origins`. Relevant env vars:
`RESEND_API_KEY`, `EMAIL_FROM` (sending subdomain, e.g. `BizVision AI <ai@notify.bizvision.fi>`),
`ADMIN_API_KEY` (admin routes answer 503 while it is empty), `TRUSTED_PROXY_COUNT` (1 behind Caddy).

```bash
uv run bv leads list bizvision                 # newest first; PENDING = notification not sent
uv run bv leads notify-pending bizvision       # retry failed notification emails
uv run bv leads delete bizvision a@example.com # erasure request (lead, conversation, assessment)
uv run bv cleanup                              # retention: conversations, leads, assessments, crawl cache
uv run bv usage bizvision --month 2026-11
uv run pytest -m live -k resend                # sends ONE real test email to the handoff address
```


## Widget

One script tag on the customer's site (Shadow DOM, no runtime dependencies, about 11 KB gzipped):

```html
<script src="https://agents.bizvision.fi/widget.v1.js" data-tenant="bizvision" defer></script>
```

Optional attributes: `data-lang="fi|en"` (pins the language; leave it out to follow `<html lang>` live), `data-position="bottom-left|bottom-right"`, `data-open="true"`, `data-api` (API base URL; default is the script's own origin).

To hide the widget (for example while a mobile menu is open), set an attribute on `<html>` and remove it afterwards: `document.documentElement.toggleAttribute("data-bizvision-hidden", menuOpen)`.

```bash
cd widget && npm install
npm run dev                                   # test pages on http://localhost:5173 (needs the API on :8000)
npm run build                                 # -> widget/dist/widget.js (fails above 40 KB gzipped)
npm run typecheck && npm run lint && npm test # unit tests (SSE parser, Markdown/XSS, storage, colours)
npx playwright install                        # once: chromium, firefox, webkit
npm run test:e2e                              # 5 browser profiles against a mocked API
npm run a11y:lighthouse                       # accessibility >= 95 (dev server + API running)
LIVE=1 npx playwright test e2e/live.spec.ts --project=chromium   # real API and LLM, never sends a lead
```

The API serves the built file at `/widget.v1.js`; add the site to the tenant's `allowed_origins` (for the dev pages use the gitignored `tenants/bizvision.local.yaml`, which adds the localhost origins; the committed `tenants/bizvision.yaml` is the production config).

## Production database (Neon)

Use Neon's direct connection string with the `postgresql+asyncpg://` scheme and its query as-is
(`?sslmode=require&channel_binding=require`); `core.db.url.normalize_db_url` converts the query for
asyncpg. The default branch is `production`. See `docs/decisions.md` (ADR-001).

## Deployment (Hetzner + Caddy)

`Dockerfile` (builds the widget too), `docker-compose.prod.yml` (`api` + `caddy`), `deploy/`
(Caddyfile, env template, systemd timers) and `scripts/` (`server-bootstrap.sh`,
`server-lockdown-ssh.sh`, `deploy.sh`, `backup.sh`, `smoke.sh`). The step-by-step guide is
`docs/runbook-m7.md`; the decisions are in ADR-008. Set `ENABLE_DOCS=true` in your local `.env`
if you want `/docs`.
