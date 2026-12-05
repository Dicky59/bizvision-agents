"""Lead notification and retention. This notifies the tenant only. The one mail a visitor can
get is the assessment's own (`core.assessments.emails`, ADR-009)."""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.assessments import repository as assessment_repo
from core.assessments import tokens
from core.assessments.emails import link
from core.assessments.form import industry_label, size_label, visitor_has_labels
from core.config import get_settings
from core.db.models import Lead
from core.leads import repository as repo
from core.notify.assessment import AssessmentLead, render_assessment_lead
from core.notify.leads import (
    TRANSCRIPT_MAX_MESSAGES,
    NewLead,
    Sleep,
    TranscriptLine,
    send_new_lead,
)
from core.notify.sender import EmailMessage, EmailSender, SendResult
from core.tenants.config import TenantConfig

log = logging.getLogger(__name__)

SessionMaker = async_sessionmaker[AsyncSession]
DEFAULT_BACKOFF = (1.0, 4.0)


async def _assessment_message(
    session: AsyncSession, tenant_id: uuid.UUID, cfg: TenantConfig, lead: Lead
) -> EmailMessage:
    row = None
    if lead.assessment_id is not None:
        row = await assessment_repo.get_assessment(session, tenant_id, lead.assessment_id)
    language: Literal["fi", "en"] = "en" if lead.language == "en" else "fi"
    secret = get_settings().assessment_token_secret
    report_link = None
    base = cfg.assessment.report_url.get(language) if cfg.assessment else None
    if row is not None and base and len(secret) >= tokens.MIN_SECRET_CHARS:
        # the view token: opening it records nothing about the visitor's mailbox
        report_link = link(base, tokens.derive(secret, row.id, "view"))
    payload = AssessmentLead(
        tenant_name=cfg.name,
        handoff_email=str(cfg.handoff.email),
        language=language,
        name=lead.name,
        email=lead.email,
        consent_at=lead.consent_at,
        privacy_notice_version=lead.privacy_notice_version,
        url=row.url if row else None,
        industry=industry_label(row.industry, language) if row else None,
        company_size=size_label(row.company_size) if row else None,
        pain_point=row.pain_point if row else None,
        visitor_has=visitor_has_labels(row.visitor_has or [], language) if row else (),
        reminder_consent=bool(row and row.reminder_consent_at),
        report_link=report_link,
    )
    return render_assessment_lead(payload, idempotency_key=f"lead/{lead.id}")


async def _send(
    sender: EmailSender, message: EmailMessage, backoff: tuple[float, ...], sleep: Sleep
) -> SendResult:
    result = SendResult(ok=False)
    for attempt in range(3):
        result = await sender.send(message)
        if result.ok or attempt == 2:
            break
        await sleep(backoff[min(attempt, len(backoff) - 1)])
    return result


async def notify_lead(
    sessionmaker: SessionMaker,
    sender: EmailSender,
    tenant_id: uuid.UUID,
    cfg: TenantConfig,
    lead_id: uuid.UUID,
    *,
    backoff: tuple[float, ...] = DEFAULT_BACKOFF,
    sleep: Sleep = asyncio.sleep,
) -> bool:
    """Send the new_lead email and set `notified_at`. Idempotent; never raises on send failure
    (the lead stays stored with notified_at NULL and `notify_pending` retries it)."""
    async with sessionmaker() as s:
        lead = await repo.get_lead(s, tenant_id, lead_id)
        if lead is None:
            return False
        if lead.notified_at is not None:
            return True
        message = (
            await _assessment_message(s, tenant_id, cfg, lead)
            if lead.source == "assessment"
            else None
        )
        transcript: list[TranscriptLine] = []
        page_url: str | None = None
        if lead.conversation_id is not None:
            page_url = await repo.conversation_page_url(s, tenant_id, lead.conversation_id)
            if cfg.handoff.include_transcript:
                msgs = await repo.recent_messages(
                    s, tenant_id, lead.conversation_id, TRANSCRIPT_MAX_MESSAGES
                )
                transcript = [
                    TranscriptLine("user" if role == "user" else "assistant", text)
                    for role, text in msgs
                ]
        language: Literal["fi", "en"] = "en" if lead.language == "en" else "fi"
        payload = NewLead(
            tenant_name=cfg.name,
            handoff_email=str(cfg.handoff.email),
            language=language,
            name=lead.name,
            email=lead.email,
            phone=lead.phone,
            message=lead.message,
            page_url=page_url,
            consent_at=lead.consent_at,
            privacy_notice_version=lead.privacy_notice_version,
            transcript=transcript,
        )
    if message is None:
        result = await send_new_lead(sender, payload, backoff=backoff, sleep=sleep)
    else:
        result = await _send(sender, message, backoff, sleep)
    if not result.ok:
        log.error("lead notification failed tenant=%s lead=%s", tenant_id, lead_id)
        return False
    async with sessionmaker() as s, s.begin():
        await repo.mark_notified(s, tenant_id, lead_id, datetime.now(UTC))
    log.info(
        "lead notified tenant=%s lead=%s provider_id=%s", tenant_id, lead_id, result.provider_id
    )
    return True


@dataclass(frozen=True)
class PendingResult:
    sent: int
    failed: int


async def notify_pending(
    sessionmaker: SessionMaker,
    sender: EmailSender,
    tenant_id: uuid.UUID,
    cfg: TenantConfig,
    *,
    backoff: tuple[float, ...] = DEFAULT_BACKOFF,
) -> PendingResult:
    async with sessionmaker() as s:
        ids = [lead.id for lead in await repo.list_unnotified(s, tenant_id)]
    sent = failed = 0
    for lead_id in ids:
        if await notify_lead(sessionmaker, sender, tenant_id, cfg, lead_id, backoff=backoff):
            sent += 1
        else:
            failed += 1
    return PendingResult(sent, failed)


@dataclass(frozen=True)
class CleanupResult:
    conversations: int
    leads: int
    assessments: int


async def cleanup_tenant(
    sessionmaker: SessionMaker,
    tenant_id: uuid.UUID,
    cfg: TenantConfig,
    now: datetime | None = None,
) -> CleanupResult:
    """Retention job for one tenant: expired conversations (messages cascade), expired
    assessments, and leads older than `handoff.lead_retention_days`."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=cfg.handoff.lead_retention_days)
    async with sessionmaker() as s, s.begin():
        conversations = await repo.delete_expired_conversations(s, tenant_id, now)
        leads = await repo.delete_expired_leads(s, tenant_id, cutoff)
        assessments = await assessment_repo.delete_expired(s, tenant_id, now)
    return CleanupResult(conversations, leads, assessments)
