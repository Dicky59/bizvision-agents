"""The crawl cache: extracted page text per start URL, reused for 7 days.

Deliberately **tenant-independent** (an exception to architecture rule 2, ADR-011): it holds what
anyone can read on a public site, keyed by `site_crawl.cache_key`, and nothing about who asked.
Public pages may still contain personal data, so `delete_expired` must keep running.
Callers decide what is cacheable (`SiteCrawl.cacheable`). No function commits.
"""

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import Assessment, AssessmentCrawl

CACHE_TTL = timedelta(days=7)


async def get_fresh(
    session: AsyncSession, cache_key: str, *, max_pages: int, now: datetime
) -> AssessmentCrawl | None:
    """A crawl younger than the TTL that was allowed at least `max_pages` pages."""
    stmt = select(AssessmentCrawl).where(
        AssessmentCrawl.cache_key == cache_key,
        AssessmentCrawl.crawled_at > now - CACHE_TTL,
        AssessmentCrawl.max_pages >= max_pages,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def upsert(
    session: AsyncSession,
    cache_key: str,
    *,
    normalised_domain: str,
    pages: list[dict[str, Any]],
    features: list[dict[str, Any]],
    max_pages: int,
    now: datetime,
) -> uuid.UUID:
    """Insert or replace the entry. Safe when two jobs crawl the same site at once."""
    values: dict[str, Any] = {
        "normalised_domain": normalised_domain,
        "pages": pages,
        "features": features,
        "max_pages": max_pages,
        "crawled_at": now,
    }
    stmt = (
        insert(AssessmentCrawl)
        .values(id=uuid.uuid4(), cache_key=cache_key, **values)
        .on_conflict_do_update(
            index_elements=[AssessmentCrawl.cache_key], set_={**values, "updated_at": now}
        )
        .returning(AssessmentCrawl.id)
    )
    return (await session.execute(stmt)).scalar_one()


async def delete_expired(session: AsyncSession, now: datetime) -> int:
    stmt = delete(AssessmentCrawl).where(AssessmentCrawl.crawled_at <= now - CACHE_TTL)
    return (await session.execute(stmt)).rowcount  # type: ignore[attr-defined]


async def delete_unreferenced(session: AsyncSession, ids: Sequence[uuid.UUID]) -> int:
    """Delete those of `ids` that no assessment (of any tenant) points to any more."""
    if not ids:
        return 0
    stmt = delete(AssessmentCrawl).where(
        AssessmentCrawl.id.in_(ids),
        ~exists().where(Assessment.crawl_cache_id == AssessmentCrawl.id),
    )
    return (await session.execute(stmt)).rowcount  # type: ignore[attr-defined]
