"""The assessment's emails (spec §2.5, ADR-009).

Mail to the visitor (plain text and an HTML twin) is fixed text, the link and its last day:
nothing from the site, the model or the form, as anyone can type any address. The notification
goes to the tenant's handoff address.
"""

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from core.notify.leads import _env, reply_to_address
from core.notify.sender import EmailMessage
from core.tenants.config import EmailSignature, Lang

_HELSINKI = ZoneInfo("Europe/Helsinki")
_EN_MONTHS = (
    "January February March April May June July August September October November December"
).split()


def _day(when: datetime, language: Lang) -> str:
    if language == "fi":
        return f"{when.day}.{when.month}.{when.year}"
    return f"{when.day} {_EN_MONTHS[when.month - 1]} {when.year}"


def _time(when: datetime, language: Lang) -> str:
    local = when.astimezone(_HELSINKI)
    zone = "Suomen aikaa" if language == "fi" else "Finnish time"
    return f"{_day(local, language)} {local:%H:%M} ({zone})"


def _render(name: str, language: Lang, ctx: dict[str, object]) -> tuple[str, str]:
    base = f"{language}/{name}"
    return (
        _env.get_template(f"{base}.subject.txt").render(ctx).strip(),
        _env.get_template(f"{base}.txt").render(ctx),
    )


def _render_html(name: str, language: Lang, ctx: dict[str, object], title: str) -> str:
    """The HTML part of a visitor mail; autoescaped because the template ends in .html."""
    return _env.get_template(f"{language}/{name}.html").render(ctx | {"title": title})


def render_report_email(
    *,
    to: str,
    language: Lang,
    link: str,
    works_until: datetime,
    signature: EmailSignature,
    reply_to: str,
    idempotency_key: str,
    from_name: str = "",
    from_address: str = "",
) -> EmailMessage:
    ctx: dict[str, object] = {
        "link": link,
        "date": _day(works_until, language),
        "signature": signature,
    }
    subject, text = _render("assessment_report", language, ctx)
    html = _render_html("assessment_report", language, ctx, subject)
    return EmailMessage(
        to=to,
        subject=subject,
        text=text,
        html=html,
        reply_to=reply_to,
        idempotency_key=idempotency_key,
        from_name=from_name or None,
        from_address=from_address or None,
    )


def render_reminder_email(
    *,
    to: str,
    language: Lang,
    link: str,
    audit_url: str,
    unsubscribe_link: str,
    signature: EmailSignature,
    reply_to: str,
    idempotency_key: str,
    from_name: str = "",
    from_address: str = "",
) -> EmailMessage:
    ctx: dict[str, object] = {
        "link": link,
        "audit_url": audit_url,
        "unsubscribe_link": unsubscribe_link,
        "signature": signature,
    }
    subject, text = _render("assessment_reminder", language, ctx)
    html = _render_html("assessment_reminder", language, ctx, subject)
    return EmailMessage(
        to=to,
        subject=subject,
        text=text,
        html=html,
        reply_to=reply_to,
        idempotency_key=idempotency_key,
        from_name=from_name or None,
        from_address=from_address or None,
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
        "consent": _time(lead.consent_at, lead.language),
    }
    subject, text = _render("new_assessment_lead", lead.language, ctx)
    return EmailMessage(
        to=lead.handoff_email,
        subject=subject,
        text=text,
        reply_to=reply_to_address(lead.email, lead.handoff_email),
        idempotency_key=idempotency_key,
    )
