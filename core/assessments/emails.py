"""Sending the report email and the reminder: claimed in the database, sent, then marked.

The claim keeps parallel senders (the request's background task and the hourly job) and the
per-recipient limits honest. A failed send gives the claim back and the hourly job tries again,
for 24 h after the unlock. A reminder claim is given back only when the mail was certainly not
sent: there is never a second reminder. Only ids are logged: never addresses or links.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.assessments import repository as repo
from core.assessments import tokens
from core.config import get_settings
from core.leads import repository as lead_repo
from core.notify.assessment import render_reminder_email, render_report_email
from core.notify.sender import EmailSender, SendResult
from core.tenants.config import Lang, TenantConfig

log = logging.getLogger(__name__)

SessionMaker = async_sessionmaker[AsyncSession]
Sleep = Callable[[float], Awaitable[None]]
Outcome = Literal["sent", "skipped", "failed", "not_due"]


def link(base: str, token: str) -> str:
    """The token goes in the fragment, which no server or log sees (spec §4)."""
    return f"{base}#{token}"


async def send_report_email(
    sessionmaker: SessionMaker,
    sender: EmailSender,
    tenant_id: uuid.UUID,
    cfg: TenantConfig,
    assessment_id: uuid.UUID,
    *,
    backoff: tuple[float, ...] = (1.0, 4.0),
    sleep: Sleep = asyncio.sleep,
) -> Outcome:
    """Never raises on a send failure. "skipped": over the recipient's limit, for good."""
    settings = cfg.assessment
    secret = get_settings().assessment_token_secret
    if settings is None or settings.email_signature is None or not settings.report_url:
        log.error("report email not configured tenant=%s", tenant_id)
        return "not_due"
    if len(secret) < tokens.MIN_SECRET_CHARS:
        log.error("report email not sent: ASSESSMENT_TOKEN_SECRET is missing or too short")
        return "failed"

    async with sessionmaker() as s, s.begin():
        lead = await lead_repo.get_by_assessment(s, tenant_id, assessment_id)
        if lead is None:
            return "not_due"
        await repo.lock_recipient(s, tenant_id, lead.email)
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        row = await repo.due_report_email(s, tenant_id, assessment_id, now=now)
        if row is None:
            return "not_due"
        if not await repo.recipient_may_be_mailed(
            s, tenant_id, lead.email, now=now, besides=assessment_id
        ):
            await repo.skip_report_email(s, tenant_id, assessment_id, now=now)
            log.warning("assessment %s: report email over the recipient limit", assessment_id)
            return "skipped"
        await repo.claim_report_email(s, tenant_id, assessment_id, now=now)
        language: Lang = "en" if row.language == "en" else "fi"
        message = render_report_email(
            to=lead.email,
            language=language,
            link=link(settings.report_url[language], tokens.derive(secret, assessment_id, "email")),
            works_until=row.expires_at,
            signature=settings.email_signature,
            reply_to=str(cfg.handoff.email),
            idempotency_key=f"report/{assessment_id}",
            from_name=settings.sender_name,
            from_address=settings.sender_address,
        )

    result = SendResult(ok=False)
    for attempt in range(len(backoff) + 1):
        result = await sender.send(message)
        if result.ok or attempt == len(backoff):
            break
        await sleep(backoff[attempt])

    async with sessionmaker() as s, s.begin():
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        await repo.finish_report_email(s, tenant_id, assessment_id, sent=result.ok, now=now)
    if not result.ok:
        log.error("assessment %s: report email failed", assessment_id)
        return "failed"
    log.info("assessment %s: report email sent provider_id=%s", assessment_id, result.provider_id)
    return "sent"


@dataclass(frozen=True)
class Sent:
    sent: int
    failed: int
    skipped: int


async def send_pending_report_emails(
    sessionmaker: SessionMaker,
    sender: EmailSender,
    tenant_id: uuid.UUID,
    cfg: TenantConfig,
    *,
    backoff: tuple[float, ...] = (1.0, 4.0),
) -> Sent:
    async with sessionmaker() as s:
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        ids = await repo.list_due_report_emails(s, tenant_id, now=now)
    outcomes = [
        await send_report_email(sessionmaker, sender, tenant_id, cfg, i, backoff=backoff)
        for i in ids
    ]
    return Sent(*(outcomes.count(o) for o in ("sent", "failed", "skipped")))


async def send_reminder(
    sessionmaker: SessionMaker,
    sender: EmailSender,
    tenant_id: uuid.UUID,
    cfg: TenantConfig,
    assessment_id: uuid.UUID,
    *,
    backoff: tuple[float, ...] = (1.0, 4.0),
    sleep: Sleep = asyncio.sleep,
) -> Outcome:
    """ "skipped": the address has unsubscribed or was reminded lately."""
    settings = cfg.assessment
    secret = get_settings().assessment_token_secret
    if (
        settings is None
        or settings.email_signature is None
        or not (settings.report_url and settings.unsubscribe_url)
    ):
        log.error("reminder not configured tenant=%s", tenant_id)
        return "not_due"
    if len(secret) < tokens.MIN_SECRET_CHARS:
        log.error("reminder not sent: ASSESSMENT_TOKEN_SECRET is missing or too short")
        return "failed"

    delay = timedelta(days=settings.reminder_delay_days)
    async with sessionmaker() as s, s.begin():
        lead = await lead_repo.get_by_assessment(s, tenant_id, assessment_id)
        if lead is None:
            return "not_due"
        await repo.lock_recipient(s, tenant_id, lead.email)
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        row = await repo.due_reminder(s, tenant_id, assessment_id, now=now, delay=delay)
        if row is None:
            return "not_due"
        if not await repo.recipient_may_be_reminded(s, tenant_id, lead.email, now=now):
            return "skipped"
        unsubscribe = tokens.derive(secret, assessment_id, "unsubscribe")
        await repo.claim_reminder(
            s,
            tenant_id,
            assessment_id,
            now=now,
            unsubscribe_token_hash=tokens.token_hash(unsubscribe),
        )
        language: Lang = "en" if row.language == "en" else "fi"
        message = render_reminder_email(
            to=lead.email,
            language=language,
            link=link(settings.report_url[language], tokens.derive(secret, assessment_id, "email")),
            audit_url=settings.audit_url[language],
            unsubscribe_link=link(settings.unsubscribe_url[language], unsubscribe),
            signature=settings.email_signature,
            reply_to=str(cfg.handoff.email),
            idempotency_key=f"reminder/{assessment_id}",
            from_name=settings.sender_name,
            from_address=settings.sender_address,
        )

    result = SendResult(ok=False)
    certainly_not_sent = True
    for attempt in range(len(backoff) + 1):
        result = await sender.send(message)
        certainly_not_sent = certainly_not_sent and result.refused
        if result.ok or attempt == len(backoff):
            break
        await sleep(backoff[attempt])

    if result.ok or certainly_not_sent:
        async with sessionmaker() as s, s.begin():
            now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
            await repo.finish_reminder(s, tenant_id, assessment_id, sent=result.ok, now=now)
    if not result.ok:
        log.error("assessment %s: reminder failed", assessment_id)
        return "failed"
    log.info("assessment %s: reminder sent provider_id=%s", assessment_id, result.provider_id)
    return "sent"


async def send_due_reminders(
    sessionmaker: SessionMaker,
    sender: EmailSender,
    tenant_id: uuid.UUID,
    cfg: TenantConfig,
    *,
    backoff: tuple[float, ...] = (1.0, 4.0),
) -> Sent:
    if cfg.assessment is None:
        return Sent(0, 0, 0)
    if not cfg.assessment.reminders_enabled:
        log.info("reminders off tenant=%s", tenant_id)
        return Sent(0, 0, 0)
    delay = timedelta(days=cfg.assessment.reminder_delay_days)
    async with sessionmaker() as s:
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        ids = await repo.list_due_reminders(s, tenant_id, now=now, delay=delay)
    outcomes = [
        await send_reminder(sessionmaker, sender, tenant_id, cfg, i, backoff=backoff) for i in ids
    ]
    return Sent(*(outcomes.count(o) for o in ("sent", "failed", "skipped")))
