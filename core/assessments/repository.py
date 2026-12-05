"""Persistence for assessments.

Every function takes `tenant_id` and filters by it (architecture rule 2). None of them commits.
Inputs and results can hold personal data: contents are never logged.
"""

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import ColumnElement, and_, case, delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.assessments import crawl_cache
from core.db.models import Assessment, AssessmentCrawl, Lead, UsageEvent

Status = Literal["pending", "crawling", "analysing", "writing", "ready", "insufficient", "failed"]
FINISHED: frozenset[Status] = frozenset({"ready", "insufficient", "failed"})
IN_PROGRESS: tuple[Status, ...] = ("crawling", "analysing", "writing")
MAX_ATTEMPTS = 2  # the first run and one retry
LOCKED_RETENTION = timedelta(days=7)  # until unlocked (spec §6)
# report emails to one address (spec §2.5)
RECIPIENT_PER_DAY = 1
RECIPIENT_PER_30_DAYS = 3
REPORT_EMAIL_RETRY_FOR = timedelta(hours=24)  # after the unlock
ABANDONED_CLAIM = timedelta(minutes=15)  # a sender that never reported back
REMINDER_CUT_OFF = timedelta(days=14)  # after the report email
ONE_REMINDER_PER_ADDRESS = timedelta(days=30)


async def create_assessment(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    assessment_id: uuid.UUID,
    language: str,
    url: str,
    normalised_domain: str,
    industry: str,
    company_size: str,
    pain_point: str | None,
    token_hash: str,
    expires_at: datetime,
    visitor_has: Sequence[str] = (),
    run_by_caller: bool = False,
) -> Assessment:
    """The caller picks the id, because the tokens are derived from it. A new row is `pending`,
    for the job runner. With `run_by_caller` (CLI, evals) it starts as taken and without a retry
    left, so the runner never runs it: if its process dies, it ends as failed."""
    assessment = Assessment(
        id=assessment_id,
        tenant_id=tenant_id,
        language=language,
        url=url,
        normalised_domain=normalised_domain,
        industry=industry,
        company_size=company_size,
        pain_point=pain_point,
        visitor_has=list(visitor_has) or None,
        run_by_caller=run_by_caller,
        token_hash=token_hash,
        expires_at=expires_at,
    )
    if run_by_caller:
        assessment.status = "crawling"
        assessment.attempts = MAX_ATTEMPTS
        assessment.heartbeat_at = func.clock_timestamp()
    session.add(assessment)
    await session.flush()
    return assessment


async def get_assessment(
    session: AsyncSession, tenant_id: uuid.UUID, assessment_id: uuid.UUID
) -> Assessment | None:
    stmt = select(Assessment).where(
        Assessment.tenant_id == tenant_id, Assessment.id == assessment_id
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_by_token_hash(
    session: AsyncSession, tenant_id: uuid.UUID, token_hash: str, *, now: datetime
) -> Assessment | None:
    """Token-only lookup, by either the view or the email token. Expired rows are not found,
    even before cleanup has removed them. The caller compares hashes to tell which it was."""
    stmt = select(Assessment).where(
        Assessment.tenant_id == tenant_id,
        or_(Assessment.token_hash == token_hash, Assessment.email_token_hash == token_hash),
        Assessment.expires_at > now,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_assessments(
    session: AsyncSession, tenant_id: uuid.UUID, *, limit: int = 100, offset: int = 0
) -> list[Assessment]:
    stmt = (
        select(Assessment)
        .where(Assessment.tenant_id == tenant_id)
        .order_by(Assessment.created_at.desc(), Assessment.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list((await session.execute(stmt)).scalars())


async def set_status(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    assessment_id: uuid.UUID,
    status: Status,
    *,
    now: datetime,
    error_code: str | None = None,
) -> bool:
    """Also beats the heartbeat; a finished status stamps `completed_at`."""
    stmt = (
        update(Assessment)
        .where(Assessment.tenant_id == tenant_id, Assessment.id == assessment_id)
        .values(
            status=status,
            error_code=error_code,
            heartbeat_at=now,
            completed_at=now if status in FINISHED else None,
        )
    )
    return (await session.execute(stmt)).rowcount > 0  # type: ignore[attr-defined]


async def claim_next(
    session: AsyncSession, tenant_id: uuid.UUID, *, now: datetime
) -> uuid.UUID | None:
    """Take the oldest pending assessment and count the attempt. Other claimers skip the locked
    row, so only one gets it. Takes effect when the caller commits."""
    stmt = (
        select(Assessment)
        .where(
            Assessment.tenant_id == tenant_id,
            Assessment.status == "pending",
            Assessment.expires_at > now,
        )
        .order_by(Assessment.created_at, Assessment.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        return None
    row.status, row.heartbeat_at, row.attempts = "crawling", now, row.attempts + 1
    await session.flush()
    return row.id


async def beat(
    session: AsyncSession, tenant_id: uuid.UUID, assessment_id: uuid.UUID, *, now: datetime
) -> bool:
    """Say that the job is alive. A finished or waiting assessment is left alone."""
    stmt = (
        update(Assessment)
        .where(
            Assessment.tenant_id == tenant_id,
            Assessment.id == assessment_id,
            Assessment.status.in_(IN_PROGRESS),
        )
        .values(heartbeat_at=now)
    )
    return (await session.execute(stmt)).rowcount > 0  # type: ignore[attr-defined]


@dataclass(frozen=True)
class Recovered:
    requeued: list[uuid.UUID]
    failed: list[uuid.UUID]


async def recover_stale(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    now: datetime,
    stale_before: datetime,
    running: Collection[uuid.UUID] = (),
) -> Recovered:
    """Jobs in progress whose heartbeat stopped: back to `pending` if an attempt is left, else
    `failed` ("interrupted"). `running` are the caller's own live jobs, never touched."""
    stale = (
        Assessment.tenant_id == tenant_id,
        Assessment.status.in_(IN_PROGRESS),
        func.coalesce(Assessment.heartbeat_at, Assessment.created_at) < stale_before,
        Assessment.id.not_in(running),
    )
    requeued = await session.execute(
        update(Assessment)
        .where(*stale, Assessment.attempts < MAX_ATTEMPTS)
        .values(status="pending", heartbeat_at=None)
        .returning(Assessment.id)
    )
    failed = await session.execute(
        update(Assessment)
        .where(*stale, Assessment.attempts >= MAX_ATTEMPTS)
        .values(status="failed", error_code="interrupted", completed_at=now)
        .returning(Assessment.id)
    )
    return Recovered(list(requeued.scalars()), list(failed.scalars()))


async def fail_pending(session: AsyncSession, tenant_id: uuid.UUID, *, now: datetime) -> int:
    """For a tenant whose assessment is off or whose account is paused: nothing will run these."""
    stmt = (
        update(Assessment)
        .where(Assessment.tenant_id == tenant_id, Assessment.status == "pending")
        .values(status="failed", error_code="unavailable", completed_at=now)
    )
    return (await session.execute(stmt)).rowcount  # type: ignore[attr-defined]


async def count_unfinished(session: AsyncSession, tenant_id: uuid.UUID, *, now: datetime) -> int:
    """Assessments still to be run or being run. An expired pending one never will be."""
    stmt = select(func.count()).where(
        Assessment.tenant_id == tenant_id,
        or_(
            Assessment.status.in_(IN_PROGRESS),
            and_(Assessment.status == "pending", Assessment.expires_at > now),
        ),
    )
    return (await session.execute(stmt)).scalar_one()


async def lock_creation(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Held to the end of the transaction: count and insert as one step, per tenant."""
    key = func.hashtextextended(f"assessment-create:{tenant_id}", 0)
    await session.execute(select(func.pg_advisory_xact_lock(key)))


async def count_created_since(session: AsyncSession, tenant_id: uuid.UUID, since: datetime) -> int:
    """For the daily cap: visitors' assessments. Failed ones count too, as they cost money;
    the operator's own CLI and eval runs do not."""
    stmt = select(func.count()).where(
        Assessment.tenant_id == tenant_id,
        Assessment.created_at > since,
        Assessment.run_by_caller.is_(False),
    )
    return (await session.execute(stmt)).scalar_one()


async def unlock(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    assessment_id: uuid.UUID,
    *,
    now: datetime,
    email_token_hash: str,
    expires_at: datetime,
    reminder_consent: bool,
) -> bool:
    """Unlock a ready assessment, once. False if it already was, or is not ready."""
    stmt = (
        update(Assessment)
        .where(
            Assessment.tenant_id == tenant_id,
            Assessment.id == assessment_id,
            Assessment.status == "ready",
            Assessment.unlocked_at.is_(None),
        )
        .values(
            unlocked_at=now,
            email_token_hash=email_token_hash,
            expires_at=expires_at,
            reminder_consent_at=now if reminder_consent else None,
        )
    )
    return (await session.execute(stmt)).rowcount > 0  # type: ignore[attr-defined]


async def mark_email_opened(
    session: AsyncSession, tenant_id: uuid.UUID, assessment_id: uuid.UUID, *, now: datetime
) -> bool:
    """Only the first opening is recorded."""
    stmt = (
        update(Assessment)
        .where(
            Assessment.tenant_id == tenant_id,
            Assessment.id == assessment_id,
            Assessment.email_link_opened_at.is_(None),
        )
        .values(email_link_opened_at=now)
    )
    return (await session.execute(stmt)).rowcount > 0  # type: ignore[attr-defined]


async def lock_recipient(session: AsyncSession, tenant_id: uuid.UUID, email: str) -> None:
    """Held to the end of the transaction: check the limit and claim as one step, per address."""
    key = func.hashtextextended(f"assessment-mail:{tenant_id}:{email.strip().lower()}", 0)
    await session.execute(select(func.pg_advisory_xact_lock(key)))


async def recipient_may_be_mailed(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    email: str,
    *,
    now: datetime,
    besides: uuid.UUID | None = None,
) -> bool:
    """Whether another report email to this address is within the limits. Sends under way
    count too; `besides` is the assessment being sent."""
    sent = func.coalesce(
        Assessment.report_emailed_at,
        case(
            (Assessment.report_email_claimed_at > now - ABANDONED_CLAIM, now),
        ),
    )
    stmt = (
        select(
            func.count().filter(sent > now - timedelta(days=1)),
            func.count(),
        )
        .select_from(Assessment)
        .where(
            Assessment.tenant_id == tenant_id,
            Assessment.id != (besides or uuid.UUID(int=0)),
            sent > now - timedelta(days=30),
            exists().where(
                Lead.tenant_id == tenant_id,
                Lead.assessment_id == Assessment.id,
                func.lower(Lead.email) == email.strip().lower(),
            ),
        )
    )
    day, month = (await session.execute(stmt)).one()
    return day < RECIPIENT_PER_DAY and month < RECIPIENT_PER_30_DAYS


def _report_email_due(tenant_id: uuid.UUID, now: datetime) -> tuple[ColumnElement[bool], ...]:
    claimed = Assessment.report_email_claimed_at
    return (
        Assessment.tenant_id == tenant_id,
        Assessment.unlocked_at > now - REPORT_EMAIL_RETRY_FOR,
        Assessment.expires_at > now,
        Assessment.report_emailed_at.is_(None),
        Assessment.report_email_skipped_at.is_(None),
        or_(claimed.is_(None), claimed <= now - ABANDONED_CLAIM),
    )


async def due_report_email(
    session: AsyncSession, tenant_id: uuid.UUID, assessment_id: uuid.UUID, *, now: datetime
) -> Assessment | None:
    """The assessment, if its report email is still to be sent and nobody is sending it."""
    stmt = select(Assessment).where(
        *_report_email_due(tenant_id, now), Assessment.id == assessment_id
    )
    return (await session.execute(stmt.with_for_update())).scalar_one_or_none()


async def list_due_report_emails(
    session: AsyncSession, tenant_id: uuid.UUID, *, now: datetime, limit: int = 100
) -> list[uuid.UUID]:
    stmt = (
        select(Assessment.id)
        .where(*_report_email_due(tenant_id, now))
        .order_by(Assessment.unlocked_at)
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars())


async def _set(
    session: AsyncSession, tenant_id: uuid.UUID, assessment_id: uuid.UUID, **values: Any
) -> bool:
    stmt = (
        update(Assessment)
        .where(Assessment.tenant_id == tenant_id, Assessment.id == assessment_id)
        .values(**values)
    )
    return (await session.execute(stmt)).rowcount > 0  # type: ignore[attr-defined]


async def claim_report_email(
    session: AsyncSession, tenant_id: uuid.UUID, assessment_id: uuid.UUID, *, now: datetime
) -> bool:
    return await _set(session, tenant_id, assessment_id, report_email_claimed_at=now)


async def skip_report_email(
    session: AsyncSession, tenant_id: uuid.UUID, assessment_id: uuid.UUID, *, now: datetime
) -> bool:
    return await _set(session, tenant_id, assessment_id, report_email_skipped_at=now)


async def finish_report_email(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    assessment_id: uuid.UUID,
    *,
    sent: bool,
    now: datetime,
) -> bool:
    """Sent: marked so. Not sent: the claim is given back."""
    values: dict[str, Any] = {"report_email_claimed_at": None}
    if sent:
        values["report_emailed_at"] = now
    return await _set(session, tenant_id, assessment_id, **values)


def _reminder_due(
    tenant_id: uuid.UUID, now: datetime, delay: timedelta
) -> tuple[ColumnElement[bool], ...]:
    """A claim is never taken over: whoever claimed may have sent it (never twice)."""
    return (
        Assessment.tenant_id == tenant_id,
        Assessment.reminder_consent_at.is_not(None),
        Assessment.email_link_opened_at.is_not(None),
        Assessment.unsubscribed_at.is_(None),
        Assessment.reminder_claimed_at.is_(None),
        Assessment.reminder_sent_at.is_(None),
        Assessment.report_emailed_at <= now - delay,
        Assessment.report_emailed_at > now - REMINDER_CUT_OFF,
        Assessment.expires_at > now,
    )


async def due_reminder(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    assessment_id: uuid.UUID,
    *,
    now: datetime,
    delay: timedelta,
) -> Assessment | None:
    stmt = select(Assessment).where(
        *_reminder_due(tenant_id, now, delay), Assessment.id == assessment_id
    )
    return (await session.execute(stmt.with_for_update())).scalar_one_or_none()


async def list_due_reminders(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    now: datetime,
    delay: timedelta,
    limit: int = 100,
) -> list[uuid.UUID]:
    stmt = (
        select(Assessment.id)
        .where(*_reminder_due(tenant_id, now, delay))
        .order_by(Assessment.report_emailed_at)
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars())


async def recipient_may_be_reminded(
    session: AsyncSession, tenant_id: uuid.UUID, email: str, *, now: datetime
) -> bool:
    """Not if the address has unsubscribed on any stored assessment, or was reminded lately."""
    reminded = func.coalesce(Assessment.reminder_sent_at, Assessment.reminder_claimed_at)
    stmt = select(func.count()).where(
        Assessment.tenant_id == tenant_id,
        or_(
            Assessment.unsubscribed_at.is_not(None),
            reminded > now - ONE_REMINDER_PER_ADDRESS,
        ),
        exists().where(
            Lead.tenant_id == tenant_id,
            Lead.assessment_id == Assessment.id,
            func.lower(Lead.email) == email.strip().lower(),
        ),
    )
    return (await session.execute(stmt)).scalar_one() == 0


async def claim_reminder(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    assessment_id: uuid.UUID,
    *,
    now: datetime,
    unsubscribe_token_hash: str,
) -> bool:
    return await _set(
        session,
        tenant_id,
        assessment_id,
        reminder_claimed_at=now,
        unsubscribe_token_hash=unsubscribe_token_hash,
    )


async def finish_reminder(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    assessment_id: uuid.UUID,
    *,
    sent: bool,
    now: datetime,
) -> bool:
    """Sent: marked so. Else the claim is given back; only for a send certainly not made."""
    values: dict[str, Any] = {"reminder_sent_at": now} if sent else {"reminder_claimed_at": None}
    return await _set(session, tenant_id, assessment_id, **values)


async def unsubscribe(
    session: AsyncSession, tenant_id: uuid.UUID, token_hash: str, *, now: datetime
) -> bool:
    """False for an unknown token. Repeating keeps the first time. Works after expiry too."""
    stmt = (
        update(Assessment)
        .where(Assessment.tenant_id == tenant_id, Assessment.unsubscribe_token_hash == token_hash)
        .values(unsubscribed_at=func.coalesce(Assessment.unsubscribed_at, now))
    )
    return (await session.execute(stmt)).rowcount > 0  # type: ignore[attr-defined]


async def save_result(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    assessment_id: uuid.UUID,
    *,
    result: dict[str, Any],
    preview: dict[str, Any] | None,
) -> bool:
    stmt = (
        update(Assessment)
        .where(Assessment.tenant_id == tenant_id, Assessment.id == assessment_id)
        .values(result=result, preview=preview)
    )
    return (await session.execute(stmt)).rowcount > 0  # type: ignore[attr-defined]


async def refresh_cost(
    session: AsyncSession, tenant_id: uuid.UUID, assessment_id: uuid.UUID
) -> float:
    """Copy the sum of the assessment's usage rows onto it, where it outlives them."""
    total = (
        await session.execute(
            select(func.coalesce(func.sum(UsageEvent.cost_eur), 0)).where(
                UsageEvent.tenant_id == tenant_id, UsageEvent.assessment_id == assessment_id
            )
        )
    ).scalar_one()
    await session.execute(
        update(Assessment)
        .where(Assessment.tenant_id == tenant_id, Assessment.id == assessment_id)
        .values(cost_eur=total)
    )
    return float(total)


async def link_crawl(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    assessment_id: uuid.UUID,
    crawl_cache_id: uuid.UUID,
) -> bool:
    stmt = (
        update(Assessment)
        .where(
            Assessment.tenant_id == tenant_id,
            Assessment.id == assessment_id,
            exists().where(AssessmentCrawl.id == crawl_cache_id),
        )
        .values(crawl_cache_id=crawl_cache_id)
    )
    return (await session.execute(stmt)).rowcount > 0  # type: ignore[attr-defined]


async def link_lead(
    session: AsyncSession, tenant_id: uuid.UUID, lead_id: uuid.UUID, assessment_id: uuid.UUID
) -> bool:
    """Mark a lead as coming from an assessment. Both rows must belong to the tenant."""
    stmt = (
        update(Lead)
        .where(
            Lead.tenant_id == tenant_id,
            Lead.id == lead_id,
            exists().where(Assessment.tenant_id == tenant_id, Assessment.id == assessment_id),
        )
        .values(source="assessment", assessment_id=assessment_id)
    )
    return (await session.execute(stmt)).rowcount > 0  # type: ignore[attr-defined]


async def delete_expired(session: AsyncSession, tenant_id: uuid.UUID, now: datetime) -> int:
    stmt = delete(Assessment).where(Assessment.tenant_id == tenant_id, Assessment.expires_at < now)
    return (await session.execute(stmt)).rowcount  # type: ignore[attr-defined]


async def erase(
    session: AsyncSession, tenant_id: uuid.UUID, assessment_ids: Sequence[uuid.UUID]
) -> int:
    """Erasure request: delete these assessments, and their cached pages unless another
    assessment still uses them."""
    if not assessment_ids:
        return 0
    owned = (Assessment.tenant_id == tenant_id, Assessment.id.in_(assessment_ids))
    cache_ids = [
        c
        for c in (await session.execute(select(Assessment.crawl_cache_id).where(*owned))).scalars()
        if c is not None
    ]
    deleted = (await session.execute(delete(Assessment).where(*owned))).rowcount  # type: ignore[attr-defined]
    await crawl_cache.delete_unreferenced(session, cache_ids)
    return deleted
