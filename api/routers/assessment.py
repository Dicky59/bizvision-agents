"""The public assessment endpoints (phase 2 spec §4).

The link token travels only in the `X-Assessment-Token` header, never in a path or query, which
the access log records (ADR-008). It is found by its hash and only while its assessment has not
expired, also on the routes that name the id. Before unlock nothing but the preview leaves.
"""

import logging
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field, StringConstraints, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agents.assessment.industries import (
    COMPANY_SIZES,
    INDUSTRIES,
    MAX_PAIN_POINT_CHARS,
    VISITOR_HAS,
)
from agents.assessment.schemas import (
    NotEnoughInformation,
    VisitorPreview,
    VisitorReport,
)
from api.deps import Deps, PublicTenant, Session, ip_of
from api.errors import ApiError, forbidden
from api.ratelimit import enforce
from core.assessments import repository as repo
from core.assessments import tokens
from core.assessments.emails import send_report_email
from core.config import get_settings
from core.db.models import Assessment
from core.ingest.errors import UnsafeUrl
from core.ingest.safety import parse_visitor_url
from core.ingest.site_crawl import site_domain
from core.leads import repository as lead_repo
from core.leads.service import notify_lead
from core.llm.budget import BudgetGuard
from core.llm.errors import BudgetExceeded
from core.tenants.config import AssessmentConfig, Lang
from core.tenants.service import ResolvedTenant

log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/assessment", tags=["assessment"])

TOKEN_HEADER = "X-Assessment-Token"
MAX_TOKEN_CHARS = 128
# error codes a visitor is told apart: the site could not be read (spec §3)
VISITOR_ERRORS = frozenset({"unreachable", "blocked", "robots_disallowed"})

Token = Annotated[str | None, Header(alias=TOKEN_HEADER)]
Text = Annotated[str, StringConstraints(strip_whitespace=True)]
# Hidden in the form, so only bots fill it. Not "website": that is what the form asks for.
Honeypot = Annotated[str | None, Field(max_length=500)]


class CreateRequest(BaseModel):
    url: Annotated[Text, Field(min_length=1, max_length=2000)]
    industry: str
    company_size: str
    pain_point: Annotated[Text | None, Field(max_length=MAX_PAIN_POINT_CHARS)] = None
    visitor_has: Annotated[list[str], Field(max_length=len(VISITOR_HAS))] = []
    language: Lang
    fax: Honeypot = None

    @field_validator("industry")
    @classmethod
    def _industry(cls, v: str) -> str:
        if v not in INDUSTRIES:
            raise ValueError("unknown industry")
        return v

    @field_validator("company_size")
    @classmethod
    def _size(cls, v: str) -> str:
        if v not in COMPANY_SIZES:
            raise ValueError("unknown company size")
        return v

    @field_validator("visitor_has")
    @classmethod
    def _has(cls, v: list[str]) -> list[str]:
        if any(item not in VISITOR_HAS for item in v):
            raise ValueError("unknown item")
        return list(dict.fromkeys(v))


class Created(BaseModel):
    assessment_id: uuid.UUID
    token: str


class UnlockRequest(BaseModel):
    name: Annotated[Text, Field(min_length=1, max_length=200)]
    email: Annotated[EmailStr, Field(max_length=320)]
    contact_consent: bool  # the required box (spec §2.4)
    reminder_consent: bool = False
    fax: Honeypot = None

    @field_validator("contact_consent")
    @classmethod
    def _required(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError("consent is required")
        return v


class AssessmentView(BaseModel):
    assessment_id: uuid.UUID
    status: repo.Status
    language: str
    error_code: str | None = None
    unlocked: bool = False
    preview: VisitorPreview | None = None  # a ready report, before unlock
    report: VisitorReport | None = None  # only after unlock
    insufficient: NotEnoughInformation | None = None


def _view(row: Assessment) -> AssessmentView:
    unlocked = row.unlocked_at is not None
    view = AssessmentView(
        assessment_id=row.id,
        status=row.status,  # type: ignore[arg-type]
        language=row.language,
        unlocked=unlocked,
    )
    if row.status == "failed":
        view.error_code = row.error_code if row.error_code in VISITOR_ERRORS else "internal"
    elif row.status == "insufficient" and row.result is not None:
        view.insufficient = NotEnoughInformation.model_validate(row.result)
    elif row.status == "ready" and row.result is not None:
        if unlocked:
            view.report = VisitorReport.model_validate(row.result)
        elif row.preview is not None:
            view.preview = VisitorPreview.model_validate(row.preview)
    return view


def _configured(tenant: ResolvedTenant) -> AssessmentConfig:
    """The tenant has the assessment at all. Existing assessments keep working through this
    while `enabled` is off: status, preview, unlock and report (owner, A6, ADR-017)."""
    settings = tenant.config.assessment
    if settings is None:
        raise forbidden()
    return settings


def _accepting(tenant: ResolvedTenant) -> AssessmentConfig:
    """New assessments: `enabled: false` is the switch that stops them, and only them."""
    settings = _configured(tenant)
    if not settings.enabled:
        raise forbidden()
    return settings


def _secret() -> str:
    secret = get_settings().assessment_token_secret
    if len(secret) < tokens.MIN_SECRET_CHARS:
        log.error("assessment unavailable: ASSESSMENT_TOKEN_SECRET is missing or too short")
        raise ApiError(503, "unavailable")
    return secret


async def _now(session: AsyncSession) -> datetime:
    return (await session.execute(select(func.clock_timestamp()))).scalar_one()


def _limit(
    deps: Deps, request: Request, tenant: ResolvedTenant, action: str, s: AssessmentConfig
) -> None:
    key = f"{tenant.slug}:{ip_of(request, deps)}"
    enforce(
        deps.limiter,
        [
            (f"assessment-{action}:hour:{key}", s.per_ip.per_hour, 3600),
            (f"assessment-{action}:day:{key}", s.per_ip.per_day, 86400),
        ],
    )


async def _row(
    session: AsyncSession,
    tenant: ResolvedTenant,
    token: str | None,
    assessment_id: uuid.UUID | None = None,
) -> tuple[Assessment, bool, datetime]:
    """The assessment this token opens, whether it is the emailed one, and the database's now.
    One answer for a missing, wrong, expired and mismatched token."""
    if token and len(token) <= MAX_TOKEN_CHARS:
        now = await _now(session)
        hashed = tokens.token_hash(token)
        row = await repo.get_by_token_hash(session, tenant.id, hashed, now=now)
        if row is not None and (assessment_id is None or row.id == assessment_id):
            return row, row.email_token_hash == hashed, now
    raise ApiError(404, "not_found")


async def _show(session: AsyncSession, tenant: ResolvedTenant, found: tuple) -> JSONResponse:
    row, emailed, now = found
    view = _view(row)
    if emailed and view.report is not None:
        # the sign that the address belongs to the person (spec §2.6)
        await repo.mark_email_opened(session, tenant.id, row.id, now=now)
        await session.commit()
    return JSONResponse(view.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


@router.post("/{slug}", status_code=202, response_model=Created)
async def create(
    slug: str,
    body: CreateRequest,
    request: Request,
    tenant: PublicTenant,
    deps: Deps,
    session: Session,
) -> Created:
    settings = _accepting(tenant)
    if body.fax:  # bot: looks like a success, stores and runs nothing
        return Created(assessment_id=uuid.uuid4(), token=secrets.token_urlsafe(32))
    try:
        url = parse_visitor_url(body.url)
    except UnsafeUrl as e:
        raise ApiError(422, "invalid_url") from e
    secret = _secret()
    runner = deps.job_runner()
    if runner is None:
        raise ApiError(503, "unavailable")
    _limit(deps, request, tenant, "create", settings)

    # refused now, so that a spent budget does not use up the visitor's go and the daily cap
    budget = BudgetGuard(deps.sessionmaker())
    try:
        await budget.check(tenant.id, tenant.config.limits.monthly_budget_eur)
        await budget.check(tenant.id, settings.monthly_budget_eur, "assessment_")
    except BudgetExceeded as e:
        log.warning("assessment refused tenant=%s: budget spent", tenant.id)
        raise ApiError(503, "unavailable") from e

    # the lock holds until commit, so parallel requests cannot both take the last place
    await repo.lock_creation(session, tenant.id)
    now = await _now(session)
    since = now - timedelta(days=1)
    if await repo.count_created_since(session, tenant.id, since) >= settings.daily_cap:
        log.warning("assessment refused tenant=%s: daily cap", tenant.id)
        raise ApiError(429, "daily_cap", headers={"Retry-After": "3600"})
    assessment_id = uuid.uuid4()
    token = tokens.derive(secret, assessment_id, "view")
    await repo.create_assessment(
        session,
        tenant.id,
        assessment_id=assessment_id,
        language=body.language,
        url=url,
        normalised_domain=site_domain(url),
        industry=body.industry,
        company_size=body.company_size,
        pain_point=body.pain_point or None,
        visitor_has=body.visitor_has,
        token_hash=tokens.token_hash(token),
        expires_at=now + repo.LOCKED_RETENTION,
    )
    await session.commit()
    runner.kick()
    log.info("assessment %s created tenant=%s", assessment_id, tenant.id)
    return Created(assessment_id=assessment_id, token=token)


# before the route with an id, or "report" would be read as one
@router.get("/{slug}/report", response_model=AssessmentView)
async def report(
    slug: str, tenant: PublicTenant, session: Session, token: Token = None
) -> Response:
    """Token-only lookup, for the page opened from a link."""
    _configured(tenant)
    return await _show(session, tenant, await _row(session, tenant, token))


@router.get("/{slug}/{assessment_id}", response_model=AssessmentView)
async def status(
    slug: str,
    assessment_id: uuid.UUID,
    tenant: PublicTenant,
    deps: Deps,
    session: Session,
    token: Token = None,
) -> Response:
    _configured(tenant)
    found = await _row(session, tenant, token, assessment_id)
    if found[0].status == "pending" and (runner := deps.job_runner()) is not None:
        runner.kick()  # in case the first kick never reached the worker
    return await _show(session, tenant, found)


@router.post("/{slug}/unsubscribe", status_code=204)
async def unsubscribe(
    slug: str, tenant: PublicTenant, session: Session, token: Token = None
) -> Response:
    """The site's confirm button. Not behind the enabled switch: it must keep working."""
    if token and len(token) <= MAX_TOKEN_CHARS:
        now = await _now(session)
        if await repo.unsubscribe(session, tenant.id, tokens.token_hash(token), now=now):
            await session.commit()
            return Response(status_code=204)
    raise ApiError(404, "not_found")


@router.post("/{slug}/{assessment_id}/unlock", response_model=AssessmentView)
async def unlock(
    slug: str,
    assessment_id: uuid.UUID,
    body: UnlockRequest,
    request: Request,
    background: BackgroundTasks,
    tenant: PublicTenant,
    deps: Deps,
    session: Session,
    token: Token = None,
) -> Response:
    settings = _configured(tenant)
    secret = _secret()
    _limit(deps, request, tenant, "unlock", settings)
    row, _, now = await _row(session, tenant, token, assessment_id)
    if row.status != "ready":
        raise ApiError(409, "not_ready")
    if body.fax:  # bot: nothing is stored and nothing is shown
        return JSONResponse(_view(row).model_dump(mode="json"))

    # only the request that unlocks creates the lead: a repeat just gets the report again
    unlocked = await repo.unlock(
        session,
        tenant.id,
        assessment_id,
        now=now,
        email_token_hash=tokens.token_hash(tokens.derive(secret, assessment_id, "email")),
        expires_at=now + timedelta(days=settings.report_retention_days),
        reminder_consent=body.reminder_consent,
    )
    if unlocked:
        lead = await lead_repo.create_lead(
            session,
            tenant.id,
            conversation_id=None,
            name=body.name,
            email=str(body.email),
            phone=None,
            message=None,
            language=row.language,
            consent_at=now,
            privacy_notice_version=tenant.config.handoff.privacy_notice_version,
        )
        await repo.link_lead(session, tenant.id, lead.id, assessment_id)
        await session.commit()
        log.info("assessment %s unlocked tenant=%s lead=%s", assessment_id, tenant.id, lead.id)
        # after the response: the unlock never fails or waits because mail does
        sm, sender, backoff = deps.sessionmaker(), deps.sender(), deps.notify_backoff
        to = (sm, sender, tenant.id, tenant.config)
        background.add_task(send_report_email, *to, assessment_id, backoff=backoff)
        background.add_task(notify_lead, *to, lead.id, backoff=backoff)
    await session.refresh(row)
    return JSONResponse(
        _view(row).model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
        background=background,
    )
