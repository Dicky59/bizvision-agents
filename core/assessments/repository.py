"""Persistence for assessments.

Every function takes `tenant_id` and filters by it (architecture rule 2). None of them commits.
Inputs and results can hold personal data: contents are never logged.
"""

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.assessments import crawl_cache
from core.db.models import Assessment, AssessmentCrawl, Lead, UsageEvent

Status = Literal["pending", "crawling", "analysing", "writing", "ready", "insufficient", "failed"]
FINISHED: frozenset[Status] = frozenset({"ready", "insufficient", "failed"})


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
) -> Assessment:
    """The caller picks the id, because the tokens are derived from it."""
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
        token_hash=token_hash,
        expires_at=expires_at,
    )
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
