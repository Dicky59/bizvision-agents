"""Link tokens: derivation, and that they die with their assessment."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.assessments import repository as repo
from core.assessments import tokens
from core.leads.service import cleanup_tenant
from tests.api_helpers import tenant_config

SM = async_sessionmaker[AsyncSession]
SECRET = "s" * 32


def test_a_token_depends_on_the_secret_the_assessment_and_the_purpose() -> None:
    aid = uuid.uuid4()
    view = tokens.derive(SECRET, aid, "view")
    assert view == tokens.derive(SECRET, aid, "view") and len(view) == 43
    others = {
        tokens.derive(SECRET, aid, "email"),
        tokens.derive(SECRET, aid, "unsubscribe"),
        tokens.derive(SECRET, uuid.uuid4(), "view"),
        tokens.derive("t" * 32, aid, "view"),
    }
    assert len(others) == 4 and view not in others
    assert len(tokens.token_hash(view)) == 64 and view not in tokens.token_hash(view)


@pytest.mark.parametrize("secret", ["", "short", "x" * 31])
def test_a_missing_or_short_secret_derives_nothing(secret: str) -> None:
    with pytest.raises(tokens.TokenSecretMissing):
        tokens.derive(secret, uuid.uuid4(), "view")


async def test_a_token_stops_working_at_expiry_and_stays_dead_after_retention(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    aid = uuid.uuid4()
    hashed = tokens.token_hash(tokens.derive(SECRET, aid, "view"))
    now = datetime.now(UTC)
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
            token_hash=hashed,
            expires_at=now + timedelta(days=7),
        )
    later = now + timedelta(days=8)
    async with sessionmaker() as s:
        assert await repo.get_by_token_hash(s, tenant_id, hashed, now=now) is not None
        # before any cleanup has run
        assert await repo.get_by_token_hash(s, tenant_id, hashed, now=later) is None
    await cleanup_tenant(sessionmaker, tenant_id, tenant_config("firma"), now=later)
    async with sessionmaker() as s:
        assert await repo.get_by_token_hash(s, tenant_id, hashed, now=now) is None
