"""The public assessment endpoints: gating, tokens, limits, unlock, CORS and what gets logged."""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import uvicorn
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.deps import ApiDeps
from api.main import create_app
from core.assessments import repository as repo
from core.config import get_settings
from core.db.models import Assessment, Lead
from core.leads import repository as lead_repo
from tests.api_helpers import ORIGIN, ApiTenant, api_tenant, client_for
from tests.assessment_helpers import assessment_block, opportunity

SM = async_sessionmaker[AsyncSession]
SECRET = "k" * 40
HEADERS = {"Origin": ORIGIN}
FORM = {
    "url": "www.firma.test",
    "industry": "construction",
    "company_size": "5-19",
    "pain_point": "Tarjoukset vievät aikaa",
    "visitor_has": ["booking"],
    "language": "fi",
}
PERSON = {"name": "Testi Henkilö", "email": "testi@example.com", "contact_consent": True}


class FakeRunner:
    def __init__(self) -> None:
        self.kicks = 0

    def start(self) -> None: ...

    def kick(self) -> None:
        self.kicks += 1

    async def stop(self) -> None: ...


@pytest.fixture(autouse=True)
def secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "assessment_token_secret", SECRET)


@asynccontextmanager
async def tenant(sm: SM, **assessment: Any) -> AsyncIterator[ApiTenant]:
    async with api_tenant(sm, assessment=assessment_block(**assessment)) as t:
        yield t


def deps(sm: SM, runner: FakeRunner | None = None) -> ApiDeps:
    fake = runner or FakeRunner()
    return ApiDeps(sessionmaker=lambda: sm, job_runner=lambda: fake)


def stored_report() -> tuple[dict[str, Any], dict[str, Any]]:
    fields = ("process_name", "why_time_consuming", "how_ai_helps", "evidence_urls")
    fields += ("hours_per_week_min", "hours_per_week_max", "package", "builds_on_existing")
    items = [
        {k: opportunity(n)[k] for k in fields} | {"package_name": "Paketti"} for n in (1, 2, 3)
    ]
    items[1]["how_ai_helps"] = "VAIN-AVAUKSEN-JALKEEN"
    report = {
        "kind": "report",
        "language": "fi",
        "title": "Otsikko",
        "company_name": "Firma Oy",
        "company_summary": "Tiivistelmä",
        "opportunities": items,
        "where_to_start": {"process_name": "Mahdollisuus 1", "reason": "Helpoin."},
        "next_step": {"text": "Varaa", "audit_url": "https://a.test/fi"},
        "honest_note": "Arvio",
    }
    preview = {
        "title": "Otsikko",
        "company_summary": "Tiivistelmä",
        "first_opportunity": items[0],
        "other_titles": ["Mahdollisuus 2", "Mahdollisuus 3"],
    }
    return report, preview


async def finish(sm: SM, tid: uuid.UUID, aid: str) -> None:
    result, preview = stored_report()
    async with sm() as s, s.begin():
        await repo.save_result(s, tid, uuid.UUID(aid), result=result, preview=preview)
        await repo.set_status(s, tid, uuid.UUID(aid), "ready", now=datetime.now(UTC))


async def create(client: httpx.AsyncClient, t: ApiTenant, **patch: Any) -> httpx.Response:
    return await client.post(f"/v1/assessment/{t.slug}", json=FORM | patch, headers=HEADERS)


def with_token(token: str) -> dict[str, str]:
    return HEADERS | {"X-Assessment-Token": token}


async def rows(sm: SM, tid: uuid.UUID) -> list[Assessment]:
    async with sm() as s:
        return await repo.list_assessments(s, tid)


async def test_create_status_unlock_and_gating(sessionmaker: SM) -> None:
    runner = FakeRunner()
    async with tenant(sessionmaker) as t, client_for(deps(sessionmaker, runner)) as c:
        made = await create(c, t)
        assert made.status_code == 202 and runner.kicks == 1
        aid, token = made.json()["assessment_id"], made.json()["token"]
        [row] = await rows(sessionmaker, t.id)
        assert (row.status, row.url) == ("pending", "https://www.firma.test")
        assert row.visitor_has == ["booking"] and token not in str(row.__dict__)
        one = f"/v1/assessment/{t.slug}/{aid}"
        by_token = f"/v1/assessment/{t.slug}/report"

        waiting = (await c.get(one, headers=with_token(token))).json()
        assert waiting["status"] == "pending" and waiting["preview"] is None
        early = await c.post(f"{one}/unlock", json=PERSON, headers=with_token(token))
        assert early.status_code == 409

        await finish(sessionmaker, t.id, aid)
        for path in (one, by_token):
            before = await c.get(path, headers=with_token(token))
            assert before.json()["preview"]["other_titles"] and before.json()["report"] is None
            assert "VAIN-AVAUKSEN-JALKEEN" not in before.text
            assert before.headers["cache-control"] == "no-store"

        body = PERSON | {"reminder_consent": True}
        first = await c.post(f"{one}/unlock", json=body, headers=with_token(token))
        assert first.status_code == 200 and "VAIN-AVAUKSEN-JALKEEN" in first.text
        again = await c.post(f"{one}/unlock", json=body, headers=with_token(token))
        assert again.json()["report"] == first.json()["report"]

        [row] = await rows(sessionmaker, t.id)
        assert row.unlocked_at and row.reminder_consent_at and row.email_token_hash
        assert row.expires_at - row.unlocked_at == timedelta(days=90)
        assert row.email_link_opened_at is None  # the browser's token never counts
        async with sessionmaker() as s:
            [lead] = list((await s.execute(select(Lead).where(Lead.tenant_id == t.id))).scalars())
            assert (lead.source, lead.assessment_id) == ("assessment", row.id)
            assert (lead.privacy_notice_version, lead.language) == ("v1", "fi")
            assert await lead_repo.list_unnotified(s, t.id) == []  # not as a chat lead

        from core.assessments import tokens

        emailed = tokens.derive(SECRET, row.id, "email")
        opened = await c.get(by_token, headers=with_token(emailed))
        assert opened.json()["report"] is not None
        [row] = await rows(sessionmaker, t.id)
        assert row.email_link_opened_at is not None


async def test_visitor_never_gets_the_pages_the_report_drew_on(sessionmaker: SM) -> None:
    """ADR-016: the addresses stay in the stored report; neither preview nor report carries one."""
    async with tenant(sessionmaker) as t, client_for(deps(sessionmaker)) as c:
        made = (await create(c, t)).json()
        aid, token = made["assessment_id"], made["token"]
        await finish(sessionmaker, t.id, aid)
        stored, _ = stored_report()
        evidence = {u for o in stored["opportunities"] for u in o["evidence_urls"]}
        assert evidence  # the test is empty otherwise
        [row] = await rows(sessionmaker, t.id)
        assert row.result is not None and row.preview is not None
        assert evidence <= set(str(row.result).replace("'", '"').split('"'))  # kept, internal
        assert "evidence_urls" in row.preview["first_opportunity"]

        one = f"/v1/assessment/{t.slug}/{aid}"
        before = await c.get(one, headers=with_token(token))
        after = await c.post(f"{one}/unlock", json=PERSON, headers=with_token(token))
        assert before.json()["preview"] and after.json()["report"]
        for answer in (before, after):
            assert "evidence" not in answer.text
            assert "firma.test" not in answer.text  # the assessed site's domain
            assert not any(u in answer.text for u in evidence)
        # configured links still come through
        assert after.json()["report"]["next_step"]["audit_url"] == "https://a.test/fi"


@pytest.mark.parametrize("which", ["none", "wrong", "other assessment", "other tenant", "expired"])
async def test_every_token_route_gives_one_answer_for_a_token_that_does_not_open(
    sessionmaker: SM, which: str
) -> None:
    async with tenant(sessionmaker) as t, tenant(sessionmaker) as other:
        async with client_for(deps(sessionmaker)) as c:
            mine = (await create(c, t)).json()
            second = (await create(c, t)).json()
            await finish(sessionmaker, t.id, mine["assessment_id"])
            slug, token = t.slug, mine["token"]
            if which == "none":
                token = ""
            elif which == "wrong":
                token = "x" * 43
            elif which == "other assessment":
                token = second["token"]
            elif which == "other tenant":
                slug = other.slug
            else:
                async with sessionmaker() as s, s.begin():
                    await s.execute(
                        update(Assessment)
                        .where(Assessment.tenant_id == t.id)
                        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
                    )
            one = f"/v1/assessment/{slug}/{mine['assessment_id']}"
            headers = with_token(token)
            answers = [
                await c.get(one, headers=headers),
                await c.post(f"{one}/unlock", json=PERSON, headers=headers),
            ]
            if which != "other assessment":  # that token opens its own on the token-only route
                answers.append(await c.get(f"/v1/assessment/{slug}/report", headers=headers))
            assert {(a.status_code, a.text) for a in answers} == {
                (404, '{"error":{"code":"not_found"}}')
            }


async def test_a_token_in_the_query_opens_nothing(sessionmaker: SM) -> None:
    async with tenant(sessionmaker) as t, client_for(deps(sessionmaker)) as c:
        token = (await create(c, t)).json()["token"]
        answer = await c.get(
            f"/v1/assessment/{t.slug}/report", params={"token": token}, headers=HEADERS
        )
        assert answer.status_code == 404


@pytest.mark.parametrize(
    ("code", "shown"), [("blocked", "blocked"), ("budget_exceeded", "internal")]
)
async def test_failed_and_insufficient_say_only_what_a_visitor_needs(
    sessionmaker: SM, code: str, shown: str
) -> None:
    async with tenant(sessionmaker) as t, client_for(deps(sessionmaker)) as c:
        made = (await create(c, t)).json()
        aid = uuid.UUID(made["assessment_id"])
        async with sessionmaker() as s, s.begin():
            await repo.set_status(s, t.id, aid, "failed", now=datetime.now(UTC), error_code=code)
        answer = await c.get(f"/v1/assessment/{t.slug}/{aid}", headers=with_token(made["token"]))
        assert answer.json()["error_code"] == shown


@pytest.mark.parametrize(
    "patch",
    [
        {"url": "http://127.0.0.1/"},
        {"industry": "nope"},
        {"company_size": "7"},
        {"visitor_has": ["other"]},
        {"pain_point": "x" * 501},
        {"language": "sv"},
    ],
)
async def test_bad_input_stores_nothing(sessionmaker: SM, patch: dict[str, Any]) -> None:
    async with tenant(sessionmaker) as t, client_for(deps(sessionmaker)) as c:
        assert (await create(c, t, **patch)).status_code == 422
        assert await rows(sessionmaker, t.id) == []


async def test_validation_errors_name_fields_and_echo_nothing(sessionmaker: SM) -> None:
    async with tenant(sessionmaker) as t, client_for(deps(sessionmaker)) as c:
        bad = await create(c, t, industry="SECRET-INDUSTRY", visitor_has=["chat", "x"])
        assert bad.status_code == 422
        assert bad.json() == {
            "error": {"code": "invalid_request", "fields": ["industry", "visitor_has"]}
        }
        made = (await create(c, t)).json()
        await finish(sessionmaker, t.id, made["assessment_id"])
        url = f"/v1/assessment/{t.slug}/{made['assessment_id']}/unlock"
        person = PERSON | {"email": "not-an-address-SECRET", "contact_consent": False}
        unlock = await c.post(url, json=person, headers=with_token(made["token"]))
        assert unlock.status_code == 422 and "SECRET" not in unlock.text
        assert unlock.json()["error"]["fields"] == ["email", "contact_consent"]
        broken = await c.post(
            f"/v1/assessment/{t.slug}",
            content=b"{not json",
            headers=HEADERS | {"Content-Type": "application/json"},
        )
        assert broken.json() == {"error": {"code": "invalid_request", "fields": ["body"]}}
        assert broken.headers["access-control-allow-origin"] == ORIGIN
        not_an_id = await c.get(f"/v1/assessment/{t.slug}/nope", headers=with_token("x"))
        assert not_an_id.json()["error"]["fields"] == ["assessment_id"]


async def test_other_routes_keep_the_default_validation_answer(sessionmaker: SM) -> None:
    async with api_tenant(sessionmaker) as t, client_for(deps(sessionmaker)) as c:
        r = await c.post(f"/v1/assistant/{t.slug}/chat", json={}, headers=HEADERS)
        assert r.status_code == 422 and "detail" in r.json()


async def test_honeypot_looks_like_success_and_stores_nothing(sessionmaker: SM) -> None:
    runner = FakeRunner()
    async with tenant(sessionmaker) as t, client_for(deps(sessionmaker, runner)) as c:
        answer = await create(c, t, fax="123")
        assert answer.status_code == 202 and set(answer.json()) == {"assessment_id", "token"}
        assert await rows(sessionmaker, t.id) == [] and runner.kicks == 0


async def test_honeypot_and_bad_input_use_up_no_limit_and_write_nothing(
    sessionmaker: SM,
) -> None:
    """What the smoke test sends at every deploy must cost the visitor's go nothing."""
    from api.ratelimit import InMemoryLimiter

    limiter = InMemoryLimiter()
    runner = FakeRunner()
    api = ApiDeps(sessionmaker=lambda: sessionmaker, job_runner=lambda: runner, limiter=limiter)
    per_ip = {"per_hour": 1, "per_day": 1}
    async with tenant(sessionmaker, per_ip=per_ip, daily_cap=1) as t, client_for(api) as c:
        for _ in range(20):
            assert (await create(c, t, fax="x")).status_code == 202
            bad_url = await create(c, t, url="http://127.0.0.1/")
            assert (bad_url.status_code, bad_url.json()) == (
                422,
                {"error": {"code": "invalid_url"}},
            )
            assert (await create(c, t, industry="nope")).status_code == 422
        assert await rows(sessionmaker, t.id) == [] and runner.kicks == 0
        assert not [k for k in limiter._hits if k.startswith("assessment-")]
        assert (await create(c, t)).status_code == 202  # the one real go is still there


async def test_origin_disabled_and_missing_secret_are_refused(
    sessionmaker: SM, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with tenant(sessionmaker, enabled=False) as off, tenant(sessionmaker) as t:
        async with client_for(deps(sessionmaker)) as c:
            assert (await create(c, off)).status_code == 403
            foreign = await c.post(
                f"/v1/assessment/{t.slug}", json=FORM, headers={"Origin": "https://evil.test"}
            )
            assert foreign.status_code == 403
            monkeypatch.setattr(get_settings(), "assessment_token_secret", "short")
            assert (await create(c, t)).status_code == 503
        assert await rows(sessionmaker, t.id) == []


async def test_per_ip_limit_and_budget(sessionmaker: SM) -> None:
    per_ip = {"per_hour": 2, "per_day": 10}
    async with (
        tenant(sessionmaker, per_ip=per_ip) as t,
        tenant(sessionmaker, monthly_budget_eur=0) as spent,
    ):
        async with client_for(deps(sessionmaker)) as c:
            codes = [(await create(c, t)).status_code for _ in range(3)]
            assert codes == [202, 202, 429]
            assert (await create(c, spent)).status_code == 503
        assert await rows(sessionmaker, spent.id) == []


async def test_the_limit_holds_per_address_and_its_keys_hold_no_address(
    sessionmaker: SM,
) -> None:
    from api.ratelimit import InMemoryLimiter

    limiter = InMemoryLimiter()
    api = ApiDeps(sessionmaker=lambda: sessionmaker, job_runner=FakeRunner, limiter=limiter)
    async with tenant(sessionmaker, per_ip={"per_hour": 2, "per_day": 10}) as t:
        async with client_for(api) as c:
            assert [(await create(c, t)).status_code for _ in range(3)] == [202, 202, 429]
    keys = [k for k in limiter._hits if k.startswith("assessment-")]
    assert keys and not [k for k in keys if "203.0.113.9" in k]


async def test_daily_cap_counts_failed_ones_and_holds_against_parallel_requests(
    sessionmaker: SM,
) -> None:
    per_ip = {"per_hour": 100, "per_day": 100}
    async with tenant(sessionmaker, daily_cap=3, per_ip=per_ip) as t:
        async with client_for(deps(sessionmaker)) as c:
            first = (await create(c, t)).json()
            async with sessionmaker() as s, s.begin():
                await repo.set_status(
                    s,
                    t.id,
                    uuid.UUID(first["assessment_id"]),
                    "failed",
                    now=datetime.now(UTC),
                    error_code="internal",
                )
            answers = await asyncio.gather(*(create(c, t) for _ in range(6)))
            assert sorted(a.status_code for a in answers) == [202, 202, 429, 429, 429, 429]
            assert len(await rows(sessionmaker, t.id)) == 3


async def test_new_repository_functions_stay_within_the_tenant(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    aid = uuid.uuid4()
    async with sessionmaker() as s, s.begin():
        await repo.create_assessment(
            s,
            tenant_id,
            assessment_id=aid,
            language="fi",
            url="https://x.test/",
            normalised_domain="x.test",
            industry="other",
            company_size="1-4",
            pain_point=None,
            token_hash=uuid.uuid4().hex,
            expires_at=now + timedelta(days=7),
        )
        await repo.set_status(s, tenant_id, aid, "ready", now=now)
        await repo.lock_creation(s, tenant_id)
    since = now - timedelta(days=1)
    unlock: dict[str, Any] = {
        "now": now,
        "email_token_hash": uuid.uuid4().hex,
        "expires_at": now + timedelta(days=90),
        "reminder_consent": False,
    }
    async with sessionmaker() as s, s.begin():
        assert await repo.count_created_since(s, other_tenant_id, since) == 0
        assert await repo.count_created_since(s, tenant_id, since) == 1
        assert not await repo.unlock(s, other_tenant_id, aid, **unlock)
        assert not await repo.mark_email_opened(s, other_tenant_id, aid, now=now)
        assert await repo.unlock(s, tenant_id, aid, **unlock)
        assert not await repo.unlock(s, tenant_id, aid, **unlock)
        assert await repo.mark_email_opened(s, tenant_id, aid, now=now)
        assert not await repo.mark_email_opened(s, tenant_id, aid, now=now)


@pytest.mark.parametrize(
    ("days_ago", "allowed"),
    [
        ([], True),
        ([0.5], False),
        ([2], True),
        ([2, 5], True),
        ([2, 5, 20], False),
        ([31] * 3, True),
    ],
)
async def test_recipient_limits(
    sessionmaker: SM,
    tenant_id: uuid.UUID,
    other_tenant_id: uuid.UUID,
    days_ago: list[float],
    allowed: bool,
) -> None:
    now = datetime.now(UTC)
    async with sessionmaker() as s, s.begin():
        for days in days_ago:
            aid = uuid.uuid4()
            row = await repo.create_assessment(
                s,
                tenant_id,
                assessment_id=aid,
                language="fi",
                url="https://x.test/",
                normalised_domain="x.test",
                industry="other",
                company_size="1-4",
                pain_point=None,
                token_hash=uuid.uuid4().hex,
                expires_at=now + timedelta(days=90),
            )
            row.report_emailed_at = now - timedelta(days=days)
            lead = await lead_repo.create_lead(
                s,
                tenant_id,
                conversation_id=None,
                name="N",
                email="A@Example.com",
                phone=None,
                message=None,
                language="fi",
                consent_at=now,
                privacy_notice_version="v1",
            )
            await repo.link_lead(s, tenant_id, lead.id, aid)
    async with sessionmaker() as s:
        mine = await repo.recipient_may_be_mailed(s, tenant_id, "a@example.com ", now=now)
        assert mine is allowed
        assert await repo.recipient_may_be_mailed(s, other_tenant_id, "a@example.com", now=now)


@pytest.mark.parametrize("path", ["", "/report", "/0b7f3c52-0000-0000-0000-000000000000/unlock"])
async def test_preflight_allows_the_token_header(sessionmaker: SM, path: str) -> None:
    async with tenant(sessionmaker) as t, client_for(deps(sessionmaker)) as c:
        answer = await c.options(f"/v1/assessment/{t.slug}{path}", headers=HEADERS)
        assert answer.status_code == 204
        assert answer.headers["access-control-allow-origin"] == ORIGIN
        assert "x-assessment-token" in answer.headers["access-control-allow-headers"]


async def test_a_failed_statement_does_not_show_its_values(sessionmaker: SM) -> None:
    with pytest.raises(Exception) as failed:  # noqa: PT011
        async with sessionmaker() as s:
            await s.execute(text("SELECT :v / 0"), {"v": 424242})
    assert "424242" not in str(failed.value)


@asynccontextmanager
async def served(app_deps: ApiDeps) -> AsyncIterator[str]:
    """A real uvicorn on a free local port, so that its access and error logs are covered."""
    config = uvicorn.Config(
        create_app(app_deps),
        host="127.0.0.1",
        port=0,
        lifespan="off",
        log_config=None,
        log_level="debug",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:  # noqa: ASYNC110
                await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def test_no_token_or_personal_data_in_request_or_error_logs(
    sessionmaker: SM, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.assessments import tokens

    async with tenant(sessionmaker) as t:
        with caplog.at_level(logging.DEBUG):
            async with served(deps(sessionmaker)) as base:
                async with httpx.AsyncClient(base_url=base) as c:
                    made = (await create(c, t)).json()
                    aid, view = made["assessment_id"], made["token"]
                    await finish(sessionmaker, t.id, aid)
                    one = f"/v1/assessment/{t.slug}/{aid}"
                    await c.get(one, headers=with_token(view))
                    await c.post(f"{one}/unlock", json=PERSON, headers=with_token(view))
                    emailed = tokens.derive(SECRET, uuid.UUID(aid), "email")
                    await c.get(f"/v1/assessment/{t.slug}/report", headers=with_token(emailed))
                    await c.get(one, headers=with_token("wrong-" + view))

                    # an unhandled error in a route that holds a token
                    async def broken(*a: Any, **kw: Any) -> None:
                        raise RuntimeError("database gone")

                    monkeypatch.setattr(repo, "get_by_token_hash", broken)
                    assert (await c.get(one, headers=with_token(view))).status_code == 500
    everything = caplog.text + json.dumps([str(r.__dict__) for r in caplog.records])
    names = {r.name for r in caplog.records}
    assert {"uvicorn.access", "uvicorn.error"} <= names and "database gone" in everything
    secret_texts = [view, emailed, tokens.token_hash(view), SECRET]
    secret_texts += [PERSON["name"], PERSON["email"], FORM["pain_point"]]
    # httpx and the test's own client are not the server's logs
    server_side = "".join(
        f"{r.getMessage()} {r.exc_text}"
        for r in caplog.records
        if not r.name.startswith(("httpx", "httpcore", "asyncio"))
    )
    assert not [s for s in secret_texts if str(s) in server_side]
    assert server_side


async def test_the_operators_own_runs_do_not_use_up_the_daily_cap(sessionmaker: SM) -> None:
    async with tenant(sessionmaker, daily_cap=1) as t, client_for(deps(sessionmaker)) as c:
        async with sessionmaker() as s, s.begin():
            for _ in range(3):
                await repo.create_assessment(
                    s,
                    t.id,
                    assessment_id=uuid.uuid4(),
                    language="fi",
                    url="https://x.test/",
                    normalised_domain="x.test",
                    industry="other",
                    company_size="1-4",
                    pain_point=None,
                    token_hash=uuid.uuid4().hex,
                    expires_at=datetime.now(UTC) + timedelta(days=1),
                    run_by_caller=True,
                )
        assert [(await create(c, t)).status_code for _ in range(2)] == [202, 429]


async def test_polling_a_waiting_assessment_kicks_again(sessionmaker: SM) -> None:
    runner = FakeRunner()
    async with tenant(sessionmaker) as t, client_for(deps(sessionmaker, runner)) as c:
        made = (await create(c, t)).json()
        one = f"/v1/assessment/{t.slug}/{made['assessment_id']}"
        await c.get(one, headers=with_token(made["token"]))
        assert runner.kicks == 2
        await finish(sessionmaker, t.id, made["assessment_id"])
        await c.get(one, headers=with_token(made["token"]))
        assert runner.kicks == 2
