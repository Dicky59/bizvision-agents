"""The report email and the assessment's lead notification."""

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.deps import ApiDeps
from core.assessments import emails, tokens
from core.assessments import repository as repo
from core.leads import repository as lead_repo
from core.leads.service import notify_pending
from core.notify.sender import EmailMessage, ResendSender, SendResult
from core.tenants.config import AssessmentConfig, TenantConfig
from tests.api_helpers import api_tenant, client_for
from tests.assessment_helpers import assessment_block, config
from tests.test_api_assessment import (
    PERSON,
    SECRET,
    FakeRunner,
    create,
    finish,
    secret,  # noqa: F401  (autouse fixture: sets the token secret)
    tenant,
    with_token,
)

SM = async_sessionmaker[AsyncSession]


class Outbox:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.messages: list[EmailMessage] = []

    async def send(self, message: EmailMessage) -> SendResult:
        self.messages.append(message)
        return SendResult(ok=self.ok)


async def unlocked(
    sm: SM, tid: uuid.UUID, email: str = "testi@example.com", language: str = "fi"
) -> uuid.UUID:
    aid = uuid.uuid4()
    now = datetime.now(UTC)
    async with sm() as s, s.begin():
        await repo.create_assessment(
            s,
            tid,
            assessment_id=aid,
            language=language,
            url="https://sivu.test/",
            normalised_domain="sivu.test",
            industry="other",
            company_size="1-4",
            pain_point="LOMAKETEKSTI",
            token_hash=uuid.uuid4().hex,
            expires_at=now + timedelta(days=7),
        )
        await repo.set_status(s, tid, aid, "ready", now=now)
        await repo.unlock(
            s,
            tid,
            aid,
            now=now,
            email_token_hash=uuid.uuid4().hex,
            expires_at=datetime(2031, 3, 5, 12, tzinfo=UTC),
            reminder_consent=True,
        )
        lead = await lead_repo.create_lead(
            s,
            tid,
            conversation_id=None,
            name="NIMI Henkilö",
            email=email,
            phone=None,
            message=None,
            language=language,
            consent_at=now,
            privacy_notice_version="v1",
        )
        await repo.link_lead(s, tid, lead.id, aid)
    return aid


@pytest.mark.parametrize(
    ("language", "subject", "date", "base"),
    [
        ("fi", "Tekoälykartoituksesi on valmis", "toimii 5.3.2031 asti", "https://a.test/r#"),
        ("en", "Your AI assessment is ready", "until 5 March 2031", "https://a.test/en/r#"),
    ],
)
async def test_the_report_email_is_fixed_text_and_the_link(
    sessionmaker: SM,
    tenant_id: uuid.UUID,
    language: str,
    subject: str,
    date: str,
    base: str,
) -> None:
    aid = await unlocked(sessionmaker, tenant_id, language=language)
    outbox = Outbox()
    assert await emails.send_report_email(sessionmaker, outbox, tenant_id, config(), aid) == "sent"
    [mail] = outbox.messages
    assert mail.subject == subject and date in mail.text and mail.to == "testi@example.com"
    assert base + tokens.derive(SECRET, aid, "email") in mail.text
    assert mail.reply_to == "a@t.fi" and mail.idempotency_key == f"report/{aid}"
    assert "Maija Esimerkki\nTesti Oy" in mail.text and mail.html is None
    assert not [s for s in ("NIMI", "LOMAKETEKSTI", "sivu.test") if s in mail.text + mail.subject]
    # once only
    again = await emails.send_report_email(sessionmaker, outbox, tenant_id, config(), aid)
    assert again == "not_due" and len(outbox.messages) == 1


async def test_a_failed_send_gives_the_claim_back_and_is_retried_for_a_day(
    sessionmaker: SM, tenant_id: uuid.UUID, caplog: pytest.LogCaptureFixture
) -> None:
    aid = await unlocked(sessionmaker, tenant_id)
    down = Outbox(ok=False)
    with caplog.at_level(logging.DEBUG):
        outcome = await emails.send_report_email(
            sessionmaker, down, tenant_id, config(), aid, backoff=()
        )
    assert outcome == "failed"
    assert not [s for s in ("testi@", "NIMI", "a.test/r#") if s in caplog.text]
    async with sessionmaker() as s:
        now = datetime.now(UTC)
        assert await repo.list_due_report_emails(s, tenant_id, now=now) == [aid]
        later = now + timedelta(hours=25)
        assert await repo.list_due_report_emails(s, tenant_id, now=later) == []
    up = Outbox()
    sent = await emails.send_pending_report_emails(sessionmaker, up, tenant_id, config())
    assert (sent.sent, sent.failed, sent.skipped) == (1, 0, 0)


async def test_two_unlocks_for_one_address_send_one_mail_also_in_parallel(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    ids = [await unlocked(sessionmaker, tenant_id, "Sama@example.com") for _ in range(3)]
    outbox = Outbox()
    outcomes = await asyncio.gather(
        *(emails.send_report_email(sessionmaker, outbox, tenant_id, config(), i) for i in ids)
    )
    assert sorted(outcomes) == ["sent", "skipped", "skipped"] and len(outbox.messages) == 1
    async with sessionmaker() as s:  # skipped is for good
        assert await repo.list_due_report_emails(s, tenant_id, now=datetime.now(UTC)) == []


async def test_an_abandoned_claim_is_taken_over(sessionmaker: SM, tenant_id: uuid.UUID) -> None:
    aid = await unlocked(sessionmaker, tenant_id)
    now = datetime.now(UTC)
    async with sessionmaker() as s, s.begin():
        await repo.claim_report_email(s, tenant_id, aid, now=now)
    async with sessionmaker() as s:
        assert await repo.list_due_report_emails(s, tenant_id, now=now) == []
        later = now + timedelta(minutes=16)
        assert await repo.list_due_report_emails(s, tenant_id, now=later) == [aid]


async def test_sending_state_stays_within_the_tenant(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    aid = await unlocked(sessionmaker, tenant_id)
    now = datetime.now(UTC)
    async with sessionmaker() as s, s.begin():
        other = other_tenant_id
        assert await repo.due_report_email(s, other, aid, now=now) is None
        assert await repo.list_due_report_emails(s, other, now=now) == []
        assert await repo.claim_report_email(s, other, aid, now=now) is False
        assert await repo.skip_report_email(s, other, aid, now=now) is False
        assert await repo.finish_report_email(s, other, aid, sent=True, now=now) is False
        assert await lead_repo.get_by_assessment(s, other, aid) is None
        assert await lead_repo.get_by_assessment(s, tenant_id, aid) is not None


async def test_the_lead_notification_has_the_form_and_the_view_link(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    aid = await unlocked(sessionmaker, tenant_id)
    outbox = Outbox()
    result = await notify_pending(sessionmaker, outbox, tenant_id, config())
    assert (result.sent, result.failed) == (1, 0)
    [mail] = outbox.messages
    assert mail.to == "a@t.fi" and mail.reply_to == "testi@example.com"
    assert mail.subject == "Uusi yhteydenotto kartoituksesta: NIMI Henkilö"
    assert mail.from_name is None  # the platform's own name
    for part in (
        "LOMAKETEKSTI",
        "https://sivu.test/",
        "Toimiala: Muu",
        "Henkilöstö: 1–4",
        "Sivustolla on jo: ei valittu",
        "(Suomen aikaa)",
        "Muistutusviesti sallittu: kyllä",
    ):
        assert part in mail.text, part
    assert "https://a.test/r#" + tokens.derive(SECRET, aid, "view") in mail.text
    assert tokens.derive(SECRET, aid, "email") not in mail.text
    async with sessionmaker() as s, s.begin():  # the assessment is gone: still notified
        lead = await lead_repo.get_by_assessment(s, tenant_id, aid)
        assert lead is not None
        lead.notified_at = None
        await repo.erase(s, tenant_id, [aid])
    await notify_pending(sessionmaker, outbox, tenant_id, config())
    assert "ei ole enää saatavilla" in outbox.messages[-1].text


async def test_unlock_sends_both_mails_once(sessionmaker: SM) -> None:
    outbox = Outbox()
    api = ApiDeps(
        sessionmaker=lambda: sessionmaker,
        job_runner=lambda: FakeRunner(),
        sender=lambda: outbox,
        notify_backoff=(0.0,),
    )
    async with tenant(sessionmaker) as t, client_for(api) as c:
        made = (await create(c, t)).json()
        await finish(sessionmaker, t.id, made["assessment_id"])
        url = f"/v1/assessment/{t.slug}/{made['assessment_id']}/unlock"
        for _ in range(2):
            r = await c.post(url, json=PERSON, headers=with_token(made["token"]))
            assert r.status_code == 200
    assert sorted(m.to for m in outbox.messages) == ["info@test.example.com", "testi@example.com"]


async def test_unlock_succeeds_when_mail_is_down(sessionmaker: SM) -> None:
    api = ApiDeps(
        sessionmaker=lambda: sessionmaker,
        job_runner=lambda: FakeRunner(),
        sender=lambda: Outbox(ok=False),
        notify_backoff=(0.0,),
    )
    async with api_tenant(sessionmaker, assessment=assessment_block()) as t:
        async with client_for(api) as c:
            made = (await create(c, t)).json()
            await finish(sessionmaker, t.id, made["assessment_id"])
            url = f"/v1/assessment/{t.slug}/{made['assessment_id']}/unlock"
            r = await c.post(url, json=PERSON, headers=with_token(made["token"]))
    assert r.status_code == 200 and r.json()["unlocked"] is True


async def test_resend_gets_the_idempotency_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "x"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sender = ResendSender("key", "a@b.test", client)
    await sender.send(EmailMessage(to="c@d.test", subject="s", text="t", idempotency_key="k/1"))
    assert seen[0].headers["Idempotency-Key"] == "k/1"


def test_mail_settings_are_required_only_while_enabled() -> None:
    block = assessment_block()
    for key in ("report_url", "unsubscribe_url", "email_signature"):
        missing = {k: v for k, v in block.items() if k != key}
        with pytest.raises(ValueError):
            AssessmentConfig.model_validate(missing)
        assert AssessmentConfig.model_validate(missing | {"enabled": False})
    with pytest.raises(ValueError):
        AssessmentConfig.model_validate(
            block | {"report_url": {"fi": "https://a.test/#x", "en": "https://a.test/"}}
        )
    assert isinstance(config(), TenantConfig)


async def test_visitor_mail_carries_the_tenants_sender_name_at_the_same_address(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    aid = await unlocked(sessionmaker, tenant_id)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "x"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sender = ResendSender("key", "BizVision AI <ai@notify.test>", client)
    cfg = config(sender_name="Maija Esimerkki, Testi")
    await emails.send_report_email(sessionmaker, sender, tenant_id, cfg, aid)
    await notify_pending(sessionmaker, sender, tenant_id, cfg)
    assert [json.loads(r.content)["from"] for r in seen] == [
        '"Maija Esimerkki, Testi" <ai@notify.test>',
        "BizVision AI <ai@notify.test>",
    ]
