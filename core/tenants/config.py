import re
from typing import Literal, Self, get_args
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

Lang = Literal["fi", "en"]
SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RetrievalConfig(_Strict):
    top_k: int = Field(default=6, ge=1, le=20)
    min_relevance: float = Field(default=0.35, ge=0, le=1)


class MessagesConfig(_Strict):
    """Optional per-tenant wording for the assistant's static (non-LLM) replies."""

    dont_know: dict[Lang, str] = {}
    decline: dict[Lang, str] = {}


class AssistantConfig(_Strict):
    model: str = "claude-haiku-5-5"
    max_output_tokens: int = Field(default=600, ge=1, le=8192)
    temperature: float = Field(default=0.2, ge=0, le=1)
    tone: str = ""
    company_description: str = ""
    greeting: dict[Lang, str] = {}
    starter_questions: dict[Lang, list[str]] = {}
    retrieval: RetrievalConfig = RetrievalConfig()
    history_turns: int = Field(default=8, ge=0, le=50)
    messages: MessagesConfig = MessagesConfig()


class IngestConfig(_Strict):
    start_urls: list[str] = []
    use_sitemap: bool = True
    max_pages: int = Field(default=200, ge=1, le=5000)
    include_patterns: list[str] = []
    exclude_patterns: list[str] = []


class HandoffConfig(_Strict):
    email: EmailStr
    privacy_notice_url: dict[Lang, str] = {}
    privacy_notice_version: str
    # Whether the notification email carries a summary of the visitor's messages.
    include_transcript: bool = True
    # Leads are personal data: `bv cleanup` deletes leads older than this.
    lead_retention_days: int = Field(default=365, ge=1, le=3650)


class LimitsConfig(_Strict):
    monthly_budget_eur: float = Field(default=30, ge=0)
    messages_per_conversation: int = Field(default=40, ge=1)
    max_message_chars: int = Field(default=1500, ge=1)
    chat_requests_per_day: int = Field(default=2000, ge=1)


class BrandingConfig(_Strict):
    primary_color: str = Field(default="#1f6f8b", pattern=r"^#[0-9a-fA-F]{6}$")
    position: Literal["bottom-right", "bottom-left"] = "bottom-right"
    launcher_label: dict[Lang, str] = {}
    # Short name used in running text (e.g. in prompts); falls back to `name`.
    display_name: str | None = Field(default=None, min_length=1, max_length=100)


PackageId = Literal["assistant", "email_agent", "reporting", "custom"]


def _both_languages(value: dict[Lang, str]) -> dict[Lang, str]:
    if any(not value.get(lang, "").strip() for lang in ("fi", "en")):
        raise ValueError("needs a text in both fi and en")
    return value


class PackageConfig(_Strict):
    """A BizVision package that the assessment can map an opportunity to."""

    id: PackageId
    name: dict[Lang, str]
    summary: dict[Lang, str]

    _languages = field_validator("name", "summary")(_both_languages)


class PerIpLimits(_Strict):
    per_hour: int = Field(default=3, ge=1)
    per_day: int = Field(default=10, ge=1)


class EmailSignature(_Strict):
    """Who signs the mail to visitors."""

    name: str = Field(min_length=1, max_length=200)
    company: str = Field(min_length=1, max_length=200)
    city: str = ""


class AssessmentConfig(_Strict):
    """The assessment tool (phase 2). The daily cap, the per-IP limits and the number of
    concurrent jobs are enforced by the API and job runner (milestone A4)."""

    enabled: bool = True
    model: str = "claude-sonnet-5-5"  # both pipeline steps
    max_pages: int = Field(default=10, ge=1, le=10)
    # assessment_* operations only; limits.monthly_budget_eur applies on top
    monthly_budget_eur: float = Field(default=15, ge=0)
    daily_cap: int = Field(default=20, ge=0)
    max_concurrent_jobs: int = Field(default=2, ge=1, le=10)
    per_ip: PerIpLimits = PerIpLimits()
    report_retention_days: int = Field(default=90, ge=1, le=3650)
    reminder_delay_days: int = Field(default=3, ge=1, le=30)
    # off: no reminders go out; due ones wait (still within their window) until it is on again.
    # Independent of `enabled`, for a problem with mail (ADR-017)
    reminders_enabled: bool = True
    audit_url: dict[Lang, str]
    packages: list[PackageConfig]
    # the site pages the emailed links open; the token is added as the URL fragment.
    # These three are required while enabled.
    report_url: dict[Lang, str] = {}
    unsubscribe_url: dict[Lang, str] = {}
    email_signature: EmailSignature | None = None
    # the From name of mail to visitors; empty: the platform's (EMAIL_FROM)
    sender_name: str = Field(default="", max_length=100)
    # the From address of mail to visitors, on EMAIL_FROM's domain (checked when sending);
    # empty: EMAIL_FROM's address. Lead notifications always use EMAIL_FROM
    sender_address: str = Field(default="", max_length=254)

    _languages = field_validator("audit_url")(_both_languages)

    @field_validator("sender_address")
    @classmethod
    def _plain_address(cls, v: str) -> str:
        v = v.strip()
        if v and not re.fullmatch(r"[a-z0-9._+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+", v):
            raise ValueError("sender_address must be a plain lowercase ASCII address")
        return v

    @model_validator(mode="after")
    def _can_send_mail(self) -> Self:
        if self.enabled:
            _both_languages(self.report_url)
            _both_languages(self.unsubscribe_url)
            if self.email_signature is None:
                raise ValueError("email_signature is required while enabled")
        if any("#" in url for url in [*self.report_url.values(), *self.unsubscribe_url.values()]):
            raise ValueError("the link pages must have no fragment of their own")
        return self

    @field_validator("packages")
    @classmethod
    def _each_package_once(cls, v: list[PackageConfig]) -> list[PackageConfig]:
        expected = sorted(get_args(PackageId))
        if sorted(p.id for p in v) != expected:
            raise ValueError(f"packages must be exactly: {', '.join(expected)}")
        return v


class TenantConfig(_Strict):
    slug: str = Field(pattern=SLUG_PATTERN)
    name: str = Field(min_length=1, max_length=200)
    allowed_origins: list[str] = []
    languages: list[Lang] = Field(default=["fi", "en"], min_length=1)
    default_language: Lang = "fi"
    assistant: AssistantConfig = AssistantConfig()
    ingest: IngestConfig = IngestConfig()
    handoff: HandoffConfig
    limits: LimitsConfig = LimitsConfig()
    retention_days: int = Field(default=90, ge=1, le=3650)
    branding: BrandingConfig = BrandingConfig()
    assessment: AssessmentConfig | None = None

    @field_validator("allowed_origins")
    @classmethod
    def _origins(cls, v: list[str]) -> list[str]:
        out = []
        for o in v:
            p = urlparse(o)
            if p.scheme not in ("http", "https") or not p.netloc or p.path not in ("", "/"):
                raise ValueError(f"invalid origin (expected scheme://host[:port]): {o}")
            out.append(o.rstrip("/").lower())
        return out

    @model_validator(mode="after")
    def _default_lang(self) -> Self:
        if self.default_language not in self.languages:
            raise ValueError("default_language must be one of languages")
        return self
