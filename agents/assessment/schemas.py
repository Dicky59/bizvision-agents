"""Two kinds of model: what the LLM returns (every field required, sent as the structured
output schema), and the report we store and later show.

Ranges and counts are not declared on the LLM models: the API cannot enforce them, and one bad
value must cost one opportunity, not the whole reply. `validate.py` checks them.
"""

from typing import Literal

from pydantic import BaseModel

from core.tenants.config import Lang, PackageId

# ---------------------------------------------------------------- LLM output


class WorkSignal(BaseModel):
    description: str
    evidence_url: str


class ExistingCapability(BaseModel):
    """Something the company already has digitally: never to be proposed to it."""

    what: str
    kind: Literal["own_software", "online_service", "self_service", "integration", "automation"]
    # who does their own work with it: "customers" when the company only sells or provides it
    used_by: Literal["company", "customers", "unclear"]
    functions: list[str]  # what it does, one function per item, as the pages list them
    evidence_url: str
    quote: str


class Profile(BaseModel):
    company_name: str
    summary: str
    customers: str
    offering: list[str]
    manual_work_signals: list[WorkSignal]
    contact_channels: list[str]
    languages: list[str]
    locations: list[str]
    existing_digital: list[ExistingCapability]
    sufficient: bool


class DraftOpportunity(BaseModel):
    process_name: str
    # numbers of the `already_has` entries this overlaps. Before the text, so that the model
    # settles it first; not part of the report
    overlaps_already_has: list[int]
    why_time_consuming: str
    how_ai_helps: str
    hours_per_week_min: float
    hours_per_week_max: float
    package: PackageId
    builds_on_existing: str  # '' unless it extends something the company already has
    evidence_urls: list[str]


class WhereToStart(BaseModel):
    opportunity_number: int  # 1-based, in the order of `opportunities`
    reason: str


class Opportunities(BaseModel):
    opportunities: list[DraftOpportunity]
    # what the visitor said takes time that the opportunities do not cover, and why; '' if all
    pain_point_note: str
    where_to_start: WhereToStart


# ---------------------------------------------------------------- the report


class VisitorOpportunity(BaseModel):
    """An opportunity as the visitor sees it: no page addresses (ADR-016)."""

    process_name: str
    why_time_consuming: str
    how_ai_helps: str
    hours_per_week_min: float
    hours_per_week_max: float
    package: PackageId
    package_name: str
    builds_on_existing: str


class Opportunity(VisitorOpportunity):
    """What is stored. The addresses are internal: validator, admin listing, evals."""

    evidence_urls: list[str]  # addresses of crawled pages, nothing the model made up


class StartHere(BaseModel):
    process_name: str
    reason: str


class NextStep(BaseModel):
    text: str
    audit_url: str


class _ReportBody[O: VisitorOpportunity](BaseModel):
    kind: Literal["report"] = "report"
    language: Lang
    title: str
    company_name: str
    company_summary: str
    opportunities: list[O]
    # shown to the reader when something they named is not covered; '' otherwise
    pain_point_note: str = ""
    where_to_start: StartHere
    next_step: NextStep
    honest_note: str


class Report(_ReportBody[Opportunity]):
    """The stored report."""


class VisitorReport(_ReportBody[VisitorOpportunity]):
    """What the API returns after unlock: the stored report without the page addresses."""


class _PreviewBody[O: VisitorOpportunity](BaseModel):
    title: str
    company_summary: str
    first_opportunity: O
    other_titles: list[str]


class Preview(_PreviewBody[Opportunity]):
    """What is stored for a visitor before unlocking: never the full result."""


class VisitorPreview(_PreviewBody[VisitorOpportunity]):
    """What the API returns before unlock, without the page addresses."""


class NotEnoughInformation(BaseModel):
    kind: Literal["insufficient"] = "insufficient"
    language: Lang
    message: str
    next_step: NextStep
