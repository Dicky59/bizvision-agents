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
from core.db.models import Tenant
from core.leads import repository as lead_repo
from core.leads.service import notify_pending
from core.notify.sender import EmailMessage, ResendSender, SendResult
from core.tenants.config import AssessmentConfig, TenantConfig
from core.tenants.service import clear_cache
from tests.api_helpers import api_tenant, client_for
from tests.assessment_helpers import assessment_block, config
from tests.test_api_assessment import (
    PERSON,
    SECRET,
    FakeRunner,
    create,
    deps,
    finish,
    secret,  # noqa: F401  (autouse fixture: sets the token secret)
    tenant,
    with_token,
)

SM = async_sessionmaker[AsyncSession]


class Outbox:
    def __init__(self, ok: bool = True, refused: bool = False) -> None:
        self.ok = ok
        self.refused = refused
        self.messages: list[EmailMessage] = []

    async def send(self, message: EmailMessage) -> SendResult:
        self.messages.append(message)
        return SendResult(ok=self.ok, refused=self.refused)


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


async def switch(sm: SM, tid: uuid.UUID, **assessment: object) -> None:
    """Store the tenant's assessment block with these changes, as `bv tenants create` would."""
    async with sm() as s, s.begin():
        row = await s.get(Tenant, tid)
        assert row is not None
        data = dict(row.config)
        if assessment.get("absent"):
            data.pop("assessment")
        else:
            data["assessment"] = dict(data["assessment"]) | assessment
        TenantConfig.model_validate(data)
        row.config = data
    clear_cache()


async def test_switching_off_stops_only_new_assessments(sessionmaker: SM) -> None:
    """A visitor whose job ran when the switch flipped still gets everything (ADR-017)."""
    outbox = Outbox()
    api = ApiDeps(
        sessionmaker=lambda: sessionmaker,
        job_runner=lambda: FakeRunner(),
        sender=lambda: outbox,
        notify_backoff=(0.0,),
    )
    async with tenant(sessionmaker) as t, client_for(api) as c:
        made = (await create(c, t)).json()
        aid, token = made["assessment_id"], made["token"]
        await switch(sessionmaker, t.id, enabled=False)
        assert (await create(c, t)).status_code == 403

        one = f"/v1/assessment/{t.slug}/{aid}"
        assert (await c.get(one, headers=with_token(token))).json()["status"] == "pending"
        await finish(sessionmaker, t.id, aid)
        preview = await c.get(f"/v1/assessment/{t.slug}/report", headers=with_token(token))
        assert preview.status_code == 200 and preview.json()["preview"] is not None
        opened = await c.post(f"{one}/unlock", json=PERSON, headers=with_token(token))
        assert opened.status_code == 200 and opened.json()["report"] is not None
        assert sorted(m.to for m in outbox.messages) == [
            "info@test.example.com",
            "testi@example.com",
        ]
        emailed = tokens.derive(SECRET, uuid.UUID(aid), "email")
        report = await c.get(f"/v1/assessment/{t.slug}/report", headers=with_token(emailed))
        assert report.status_code == 200 and report.json()["report"] is not None
        unsubscribe = tokens.derive(SECRET, uuid.UUID(aid), "unsubscribe")
        async with sessionmaker() as s, s.begin():
            row = await repo.get_assessment(s, t.id, uuid.UUID(aid))
            assert row is not None
            row.unsubscribe_token_hash = tokens.token_hash(unsubscribe)
        out = await c.post(f"/v1/assessment/{t.slug}/unsubscribe", headers=with_token(unsubscribe))
        assert out.status_code == 204


async def test_without_the_block_only_unsubscribe_answers_and_says_not_found(
    sessionmaker: SM,
) -> None:
    async with tenant(sessionmaker) as t, client_for(deps(sessionmaker)) as c:
        made = (await create(c, t)).json()
        aid, token = made["assessment_id"], made["token"]
        await finish(sessionmaker, t.id, aid)
        await switch(sessionmaker, t.id, absent=True)
        base = f"/v1/assessment/{t.slug}"
        h = with_token(token)
        assert (await create(c, t)).status_code == 403
        assert (await c.get(f"{base}/{aid}", headers=h)).status_code == 403
        assert (await c.get(f"{base}/report", headers=h)).status_code == 403
        assert (await c.post(f"{base}/{aid}/unlock", json=PERSON, headers=h)).status_code == 403
        assert (await c.post(f"{base}/unsubscribe", headers=h)).status_code == 404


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


@pytest.mark.parametrize(
    ("address", "visitor_from"),
    [
        ("kartoitus@notify.test", '"Maija Esimerkki, Testi" <kartoitus@notify.test>'),
        # another domain is not verified in Resend: the default address is used
        ("kartoitus@elsewhere.test", '"Maija Esimerkki, Testi" <ai@notify.test>'),
    ],
)
async def test_visitor_mail_uses_its_own_address_and_the_lead_notification_does_not(
    sessionmaker: SM, tenant_id: uuid.UUID, address: str, visitor_from: str
) -> None:
    aid = await unlocked(sessionmaker, tenant_id)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "x"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sender = ResendSender("key", "BizVision AI <ai@notify.test>", client)
    cfg = config(sender_name="Maija Esimerkki, Testi", sender_address=address)
    await emails.send_report_email(sessionmaker, sender, tenant_id, cfg, aid)
    await notify_pending(sessionmaker, sender, tenant_id, cfg)
    assert [json.loads(r.content)["from"] for r in seen] == [
        visitor_from,
        "BizVision AI <ai@notify.test>",
    ]


async def test_the_reminder_uses_the_sender_address(sessionmaker: SM, tenant_id: uuid.UUID) -> None:
    await reminder_ready(sessionmaker, tenant_id)
    outbox = Outbox()
    cfg = config(sender_address="kartoitus@notify.test")
    assert (
        await emails.send_due_reminders(sessionmaker, outbox, tenant_id, cfg, backoff=())
    ).sent == 1
    assert outbox.messages[0].from_address == "kartoitus@notify.test"


def test_a_sender_address_without_a_name_keeps_the_default_name() -> None:
    sender = ResendSender("key", "BizVision AI <ai@notify.test>")
    assert sender._sender(None, "kartoitus@notify.test") == '"BizVision AI" <kartoitus@notify.test>'
    assert sender._sender(None, None) == "BizVision AI <ai@notify.test>"


@pytest.mark.parametrize(
    "bad",
    ["Kartoitus <k@notify.test>", "k@notify", "K@Notify.test", "k@notify.test\nBcc: x@y.z"],
)
def test_the_sender_address_must_be_a_plain_address(bad: str) -> None:
    with pytest.raises(ValueError):
        config(sender_address=bad)


async def reminder_ready(
    sm: SM,
    tid: uuid.UUID,
    email: str = "testi@example.com",
    changes: dict[str, object] | None = None,
) -> uuid.UUID:
    """Unlocked, mailed 4 days ago and opened; `changes` override columns."""
    aid = await unlocked(sm, tid, email)
    now = datetime.now(UTC)
    values: dict[str, object] = {
        "report_emailed_at": now - timedelta(days=4),
        "email_link_opened_at": now - timedelta(days=3),
    } | (changes or {})
    async with sm() as s, s.begin():
        row = await repo.get_assessment(s, tid, aid)
        for name, value in values.items():
            setattr(row, name, value)
    return aid


async def remind(sm: SM, tid: uuid.UUID, outbox: Outbox) -> tuple[int, int, int]:
    res = await emails.send_due_reminders(sm, outbox, tid, config(), backoff=())
    return res.sent, res.failed, res.skipped


async def test_the_reminder_is_fixed_text_with_its_three_links_and_goes_once(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    aid = await reminder_ready(sessionmaker, tenant_id)
    outbox = Outbox()
    assert await remind(sessionmaker, tenant_id, outbox) == (1, 0, 0)
    assert await remind(sessionmaker, tenant_id, outbox) == (0, 0, 0)
    [mail] = outbox.messages
    assert mail.subject == "Ehditkö lukea tekoälykartoituksesi?"
    assert "https://a.test/r#" + tokens.derive(SECRET, aid, "email") in mail.text
    assert "https://a.test/u#" + tokens.derive(SECRET, aid, "unsubscribe") in mail.text
    assert "https://a.test/fi" in mail.text and "Tämä on ainoa muistutus" in mail.text
    assert mail.reply_to == "a@t.fi" and mail.idempotency_key == f"reminder/{aid}"
    assert not [s for s in ("NIMI", "LOMAKETEKSTI", "sivu.test") if s in mail.text]


async def test_reminders_switched_off_wait_and_go_when_switched_on(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    aid = await reminder_ready(sessionmaker, tenant_id)
    outbox = Outbox()
    off = await emails.send_due_reminders(
        sessionmaker, outbox, tenant_id, config(reminders_enabled=False), backoff=()
    )
    assert (off.sent, off.failed, off.skipped) == (0, 0, 0) and outbox.messages == []
    async with sessionmaker() as s:
        row = await repo.get_assessment(s, tenant_id, aid)
        assert row is not None and row.reminder_claimed_at is None
    assert await remind(sessionmaker, tenant_id, outbox) == (1, 0, 0)


async def test_reminders_still_go_while_new_assessments_are_switched_off(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    await reminder_ready(sessionmaker, tenant_id)
    res = await emails.send_due_reminders(
        sessionmaker, Outbox(), tenant_id, config(enabled=False), backoff=()
    )
    assert res.sent == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"reminder_consent_at": None},
        {"email_link_opened_at": None},
        {"unsubscribed_at": datetime.now(UTC)},
        {"report_emailed_at": None},
        {"report_emailed_at": datetime.now(UTC) - timedelta(days=2)},
        {"report_emailed_at": datetime.now(UTC) - timedelta(days=15)},
        {"expires_at": datetime.now(UTC) - timedelta(minutes=1)},
        {"reminder_claimed_at": datetime.now(UTC) - timedelta(days=1)},
    ],
)
async def test_each_condition_alone_stops_the_reminder(
    sessionmaker: SM, tenant_id: uuid.UUID, changes: dict[str, object]
) -> None:
    await reminder_ready(sessionmaker, tenant_id, changes=changes)
    assert await remind(sessionmaker, tenant_id, Outbox()) == (0, 0, 0)


@pytest.mark.parametrize("column", ["unsubscribed_at", "reminder_sent_at"])
async def test_an_address_that_unsubscribed_or_was_reminded_is_left_alone(
    sessionmaker: SM, tenant_id: uuid.UUID, column: str
) -> None:
    await reminder_ready(sessionmaker, tenant_id, changes={column: datetime.now(UTC)})
    await reminder_ready(sessionmaker, tenant_id, "Testi@example.com")
    assert await remind(sessionmaker, tenant_id, Outbox()) == (0, 0, 1)


async def test_parallel_senders_remind_an_address_once(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    ids = [await reminder_ready(sessionmaker, tenant_id) for _ in range(3)]
    outbox = Outbox()
    outcomes = await asyncio.gather(
        *(emails.send_reminder(sessionmaker, outbox, tenant_id, config(), i) for i in ids)
    )
    assert sorted(outcomes) == ["sent", "skipped", "skipped"] and len(outbox.messages) == 1


@pytest.mark.parametrize(("refused", "tried_again"), [(True, 1), (False, 0)])
async def test_only_a_certainly_unsent_reminder_is_tried_again(
    sessionmaker: SM, tenant_id: uuid.UUID, refused: bool, tried_again: int
) -> None:
    await reminder_ready(sessionmaker, tenant_id)
    down = Outbox(ok=False, refused=refused)
    assert await remind(sessionmaker, tenant_id, down) == (0, 1, 0)
    assert await remind(sessionmaker, tenant_id, Outbox()) == (tried_again, 0, 0)


@pytest.mark.parametrize(
    ("status", "refused"), [(422, True), (429, True), (409, False), (500, False)]
)
async def test_what_counts_as_certainly_not_sent(status: int, refused: bool) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(status, json={}))
    sender = ResendSender("k", "a@b.test", httpx.AsyncClient(transport=transport))
    result = await sender.send(EmailMessage(to="c@d.test", subject="s", text="t"))
    assert (result.ok, result.refused) == (False, refused)


async def test_unsubscribe_is_idempotent_needs_the_token_and_survives_the_switch(
    sessionmaker: SM,
) -> None:
    api = ApiDeps(sessionmaker=lambda: sessionmaker, job_runner=lambda: FakeRunner())
    async with tenant(sessionmaker, enabled=False) as t, client_for(api) as c:
        aid = await reminder_ready(sessionmaker, t.id)
        await remind(sessionmaker, t.id, Outbox())
        token = tokens.derive(SECRET, aid, "unsubscribe")
        url = f"/v1/assessment/{t.slug}/unsubscribe"
        for bad in ("wrong", tokens.derive(SECRET, aid, "email"), "x" * 500):
            assert (await c.post(url, headers=with_token(bad))).status_code == 404
        async with sessionmaker() as s:
            row = await repo.get_assessment(s, t.id, aid)
            assert row is not None and row.unsubscribed_at is None
        first = await c.post(url, headers=with_token(token))
        async with sessionmaker() as s:
            row = await repo.get_assessment(s, t.id, aid)
            assert row is not None and row.unsubscribed_at is not None
            when = row.unsubscribed_at
        assert (first.status_code, (await c.post(url, headers=with_token(token))).status_code) == (
            204,
            204,
        )
        async with sessionmaker() as s:
            row = await repo.get_assessment(s, t.id, aid)
            assert row is not None and row.unsubscribed_at == when


async def test_reminder_state_stays_within_the_tenant(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    aid = await reminder_ready(
        sessionmaker, tenant_id, changes={"unsubscribe_token_hash": "h" * 64}
    )
    now, delay, other = datetime.now(UTC), timedelta(days=3), other_tenant_id
    async with sessionmaker() as s, s.begin():
        assert await repo.due_reminder(s, other, aid, now=now, delay=delay) is None
        assert await repo.list_due_reminders(s, other, now=now, delay=delay) == []
        assert (
            await repo.claim_reminder(s, other, aid, now=now, unsubscribe_token_hash="x") is False
        )
        assert await repo.finish_reminder(s, other, aid, sent=True, now=now) is False
        assert await repo.unsubscribe(s, other, "h" * 64, now=now) is False
        assert await repo.unsubscribe(s, tenant_id, "h" * 64, now=now) is True
        assert await repo.recipient_may_be_reminded(s, other, "testi@example.com", now=now)
        assert not await repo.recipient_may_be_reminded(s, tenant_id, "testi@example.com", now=now)
