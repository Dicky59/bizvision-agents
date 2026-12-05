"""The assessment's emails (spec §2.5, ADR-009).

Mail to the visitor is fixed text, the link and its last day: nothing from the site, the model or
the form, as anyone can type any address. The notification goes to the tenant's handoff address.
"""

from dataclasses import dataclass
from datetime import datetime

from core.notify.leads import _env, reply_to_address
from core.notify.sender import EmailMessage
from core.tenants.config import EmailSignature, Lang

_EN_MONTHS = (
    "January February March April May June July August September October November December"
).split()


def _day(when: datetime, language: Lang) -> str:
    if language == "fi":
        return f"{when.day}.{when.month}.{when.year}"
    return f"{when.day} {_EN_MONTHS[when.month - 1]} {when.year}"


def _render(name: str, language: Lang, ctx: dict[str, object]) -> tuple[str, str]:
    base = f"{language}/{name}"
    return (
        _env.get_template(f"{base}.subject.txt").render(ctx).strip(),
        _env.get_template(f"{base}.txt").render(ctx),
    )


def render_report_email(
    *,
    to: str,
    language: Lang,
    link: str,
    works_until: datetime,
    signature: EmailSignature,
    reply_to: str,
    idempotency_key: str,
) -> EmailMessage:
    ctx: dict[str, object] = {
        "link": link,
        "date": _day(works_until, language),
        "signature": signature,
    }
    subject, text = _render("assessment_report", language, ctx)
    return EmailMessage(
        to=to, subject=subject, text=text, reply_to=reply_to, idempotency_key=idempotency_key
    )


@dataclass(frozen=True)
class AssessmentLead:
    tenant_name: str
    handoff_email: str
    language: Lang
    name: str
    email: str
    consent_at: datetime
    privacy_notice_version: str
    # None when the assessment has been deleted since
    url: str | None = None
    industry: str | None = None
    company_size: str | None = None
    pain_point: str | None = None
    visitor_has: tuple[str, ...] = ()
    reminder_consent: bool = False
    report_link: str | None = None


def render_assessment_lead(lead: AssessmentLead, *, idempotency_key: str) -> EmailMessage:
    ctx: dict[str, object] = {
        "lead": lead,
        "consent": lead.consent_at.strftime("%Y-%m-%d %H:%M UTC"),
    }
    subject, text = _render("new_assessment_lead", lead.language, ctx)
    return EmailMessage(
        to=lead.handoff_email,
        subject=subject,
        text=text,
        reply_to=reply_to_address(lead.email, lead.handoff_email),
        idempotency_key=idempotency_key,
    )
