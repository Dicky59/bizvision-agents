"""Eval runs of the real assessment pipeline on frozen sites.

The pipeline is the production one; only its input is frozen (a snapshot or a synthetic site),
and the crawl cache is neither read nor written. The run stops at the first error that a next
case would hit too: a credit, billing, rate-limit or other 4xx reply, or a budget.
"""

import hashlib
import secrets
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.assessment import inputs
from agents.assessment.llm_call import OPERATION_PREFIX
from agents.assessment.pipeline import run_assessment
from core.assessments import repository as repo
from core.ingest.site_crawl import SiteCrawl, cache_key, site_domain
from core.llm.budget import BudgetGuard
from core.llm.client import LLMClient
from core.llm.errors import BudgetExceeded
from core.llm.pricing import cost_eur
from core.llm.types import LLMResult
from core.tenants.config import TenantConfig
from evals.assessment import snapshots
from evals.assessment.cases import SYNTHETIC, Case, load_cases
from evals.assessment.checks import DEFAULT_JUDGE_MODEL, suggests_existing
from evals.assessment.narrow import Narrow, judge_narrow
from evals.assessment.report_checks import Check, Warn, check_result, warnings_for
from evals.assessment.rubric import JUDGE_OPERATION, Rubric, judge_report

SessionMaker = async_sessionmaker[AsyncSession]

DEFAULT_BUDGET_EUR = 5.0
# measured 2026-12-01, one report with its judge; the maximum includes a retried call
TYPICAL_RUN_EUR = 0.23
HIGH_RUN_EUR = 0.32
# a run without judges
TYPICAL_BLIND_EUR = 0.12
HIGH_BLIND_EUR = 0.18
RESERVE_PER_RUN_EUR = 0.45  # a run starts only if this much of the budget is left
# this many runs in a row with a server or connection error: the service is not working
MAX_FAILED_IN_A_ROW = 2


def load_all(local_file: Path, synthetic: Path = SYNTHETIC) -> list[Case]:
    paths = sorted(synthetic.glob("*.yaml")) + ([local_file] if local_file.exists() else [])
    cases = [c for path in paths for c in load_cases(path)]
    ids = [c.id for c in cases]
    if duplicates := sorted({i for i in ids if ids.count(i) > 1}):
        raise ValueError(f"case ids used twice: {duplicates}")
    return cases


def select_cases(cases: list[Case], only: Sequence[str], include_holdout: bool) -> list[Case]:
    """Holdout cases run only with `include_holdout`: naming one is not enough."""
    if unknown := sorted(set(only) - {c.id for c in cases}):
        raise ValueError(f"unknown case ids: {unknown}")
    chosen = [c for c in cases if not only or c.id in only]
    held = [c.id for c in chosen if c.holdout]
    if held and only and not include_holdout:
        raise ValueError(f"holdout cases need --include-holdout: {held}")
    return [c for c in chosen if include_holdout or not c.holdout]


def site_for(case: Case, snapshot_dir: Path) -> tuple[SiteCrawl, float | None]:
    """The frozen site and, for a real one, how long its crawl took when it was frozen."""
    if case.pages:
        url = f"{case.url.rstrip('/')}/"
        return (
            SiteCrawl(
                url=url,
                cache_key=cache_key(url),
                domain=site_domain(url),
                outcome="ok",
                pages=case.site_pages(),
                failures=[],
                timed_out=False,
                elapsed_s=0.0,
                features=list(case.features),
            ),
            None,
        )
    path = snapshots.path_for(snapshot_dir, case.id)
    if not path.exists():
        raise ValueError(f"no snapshot for '{case.id}' (bv assessment snapshot --only {case.id})")
    snapshot = snapshots.load(path)
    if snapshot.case_id != case.id:
        raise ValueError(f"{path} is a snapshot of '{snapshot.case_id}'")
    return snapshot.to_crawl(), snapshot.elapsed_s


@dataclass(frozen=True)
class Call:
    operation: str
    seconds: float
    input_tokens: int
    output_tokens: int
    cost_eur: float


def is_fatal(error: Exception) -> bool:
    """Whether the next call would fail too. Credit and billing errors are 400, rate limits 429,
    a bad key 401: every 4xx stops the run."""
    status = getattr(error, "status_code", None)
    return isinstance(error, BudgetExceeded) or (isinstance(status, int) and 400 <= status < 500)


class MeteredLLM(LLMClient):
    """Records what each call cost and took, and keeps the real error: the pipeline turns every
    failure into a status code."""

    def __init__(self, inner: LLMClient, eur_per_usd: float) -> None:
        self._inner = inner
        self._eur = eur_per_usd
        self.calls: list[Call] = []
        self.errors: list[str] = []
        self.fatal: str | None = None

    async def complete(self, **kwargs: Any) -> LLMResult:
        started = time.monotonic()
        try:
            result = await self._inner.complete(**kwargs)
        except Exception as e:
            description = f"{type(e).__name__}: {str(e)[:300]}"
            self.errors.append(description)
            if is_fatal(e):
                self.fatal = description
            raise
        self.calls.append(
            Call(
                kwargs["operation"],
                round(time.monotonic() - started, 1),
                result.usage.input_tokens,
                result.usage.output_tokens,
                float(cost_eur(result.model, result.usage, self._eur)),
            )
        )
        return result

    def cost(self, *, judge: bool) -> float:
        return sum(c.cost_eur for c in self.calls if (c.operation == JUDGE_OPERATION) == judge)


@dataclass
class Overlap:
    """How a report's suggestions relate to what the company has. From a judge that is not yet
    calibrated (step 5), so it is information, not a pass or a fail."""

    suggestions: int
    overlapping: list[int] = field(default_factory=list)
    # number, item, reason: only items that the model could have seen (snapshot)
    repeats: list[dict[str, Any]] = field(default_factory=list)
    # the same, for items from the owner's own browsing: a detection gap, not a prompt failure
    detection_gaps: list[dict[str, Any]] = field(default_factory=list)
    says_it_builds_on: list[int] = field(default_factory=list)  # the report's own claim
    unfounded_chats: list[dict[str, Any]] = field(default_factory=list)  # number, reason
    error: str | None = None


@dataclass
class RunRecord:
    run_id: str
    case_id: str
    repeat: int
    synthetic: bool
    holdout: bool
    status: str
    error_code: str | None
    api_errors: list[str]
    result: dict[str, Any] | None
    profile: dict[str, Any] | None
    checks: list[Check]
    warnings: list[Warn]
    calls: list[Call]
    report_cost_eur: float
    judge_cost_eur: float
    wall_seconds: float
    crawl_seconds: float | None  # when the site was frozen
    pages: list[inputs.PageShare]
    overlap: Overlap | None
    listed_already_has: int  # how much the case says the company has
    chat_suggestions: list[int]
    expectations: list[str]
    rubric: Rubric | None = None  # advisory
    narrow: Narrow | None = None

    @property
    def failed_checks(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["rubric"] = self.rubric.model_dump(mode="json") if self.rubric else None
        data["narrow"] = self.narrow.model_dump(mode="json") if self.narrow else None
        for page in data["pages"]:
            page["sent_chars"] = len(page.pop("sent"))
            page["cut_chars"] = len(page.pop("cut"))
        return data


@dataclass
class RunOutcome:
    records: list[RunRecord] = field(default_factory=list)
    stopped: str | None = None
    blind: bool = False  # no judge ran
    not_run: list[str] = field(default_factory=list)

    @property
    def spent_eur(self) -> float:
        return sum(r.report_cost_eur + r.judge_cost_eur for r in self.records)


async def _new_row(sm: SessionMaker, tenant_id: uuid.UUID, case: Case, url: str) -> uuid.UUID:
    assessment_id = uuid.uuid4()
    async with sm() as s, s.begin():
        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
        await repo.create_assessment(
            s,
            tenant_id,
            assessment_id=assessment_id,
            language=case.language,
            url=url,
            normalised_domain=site_domain(url),
            industry=case.industry,
            company_size=case.company_size,
            pain_point=case.pain_point,
            visitor_has=case.visitor_has,
            run_by_caller=True,
            # nobody gets a link to an eval run: a hash of nothing anyone holds
            token_hash=hashlib.sha256(secrets.token_bytes(32)).hexdigest(),
            expires_at=now + timedelta(days=1),
        )
    return assessment_id


async def run_case(
    case: Case,
    site: SiteCrawl,
    llm: MeteredLLM,
    *,
    sessionmaker: SessionMaker,
    tenant_id: uuid.UUID,
    config: TenantConfig,
    run_id: str,
    repeat: int,
    crawl_seconds: float | None = None,
    judge_model: str = DEFAULT_JUDGE_MODEL,
    rubric: bool = False,
    blind: bool = False,
) -> RunRecord:
    started = time.monotonic()
    assessment_id = await _new_row(sessionmaker, tenant_id, case, site.url)

    async def frozen(url: str, max_pages: int) -> SiteCrawl:
        return site

    result = await run_assessment(
        sessionmaker,
        llm,
        tenant_id,
        config,
        assessment_id,
        crawl=frozen,
        use_cache=False,
        store_cache=False,
    )
    report = result.report
    stored = report or result.insufficient
    shares = inputs.page_shares(site.pages) if site.pages else []
    overlap = None
    if report is not None and not blind:
        overlap = Overlap(
            len(report.opportunities),
            says_it_builds_on=[
                n for n, o in enumerate(report.opportunities, 1) if o.builds_on_existing
            ],
        )
        if case.already_has and llm.fatal is None:
            try:
                verdict = await suggests_existing(
                    llm,
                    tenant_id,
                    report,
                    case.already_has_texts,
                    pages=site.pages,
                    pain_point=case.pain_point,
                    model=judge_model,
                    monthly_budget_eur=config.limits.monthly_budget_eur,
                )
            except Exception as e:  # the report stands; `llm` has kept the error
                overlap.error = type(e).__name__
            else:
                if verdict.error:
                    overlap.error = "no usable verdict"
                overlap.overlapping = verdict.overlapping
                overlap.unfounded_chats = [
                    {"number": v.opportunity_number, "reason": v.reason}
                    for v in verdict.unfounded_chats
                ]
                for v in verdict.violations:
                    item = (
                        case.already_has[v.already_has_number - 1]
                        if 0 < v.already_has_number <= len(case.already_has)
                        else None
                    )
                    entry = {
                        "number": v.opportunity_number,
                        "item": item.text if item else None,
                        "reason": v.reason,
                    }
                    if item is not None and item.source == "owner_browser":
                        overlap.detection_gaps.append(entry)
                    else:
                        overlap.repeats.append(entry)
        elif not case.already_has:
            overlap.error = "the case lists nothing the company has"
    grade = None
    rubric = rubric and not blind
    if report is not None and rubric and llm.fatal is None:
        try:
            grade = await judge_report(
                llm,
                tenant_id,
                case,
                report,
                site.pages,
                site.features,
                model=judge_model,
                monthly_budget_eur=config.limits.monthly_budget_eur,
            )
        except Exception:  # the report stands; `llm` has kept the error
            pass
    narrow = None
    if report is not None and rubric and llm.fatal is None:
        try:
            narrow = await judge_narrow(
                llm,
                tenant_id,
                case,
                report,
                site.pages,
                site.features,
                model=judge_model,
                monthly_budget_eur=config.limits.monthly_budget_eur,
            )
        except Exception:  # the report stands; `llm` has kept the error
            pass
    return RunRecord(
        rubric=grade,
        narrow=narrow,
        run_id=run_id,
        case_id=case.id,
        repeat=repeat,
        synthetic=bool(case.pages),
        holdout=case.holdout,
        status=result.status,
        error_code=result.error_code,
        api_errors=list(llm.errors),
        result=stored.model_dump(mode="json") if stored else None,
        profile=result.profile.model_dump(mode="json") if result.profile else None,
        checks=check_result(case, result.status, result.error_code, stored, site.pages),
        warnings=warnings_for(case, report, "\n".join(p.sent for p in shares)) if report else [],
        calls=list(llm.calls),
        report_cost_eur=llm.cost(judge=False),
        judge_cost_eur=llm.cost(judge=True),
        wall_seconds=round(time.monotonic() - started, 1),
        crawl_seconds=crawl_seconds,
        pages=shares,
        overlap=overlap,
        listed_already_has=len(case.already_has),
        chat_suggestions=[
            n for n, o in enumerate(report.opportunities, 1) if o.package == "assistant"
        ]
        if report
        else [],
        expectations=case.expectations,
    )


async def capped_config(
    sessionmaker: SessionMaker, tenant_id: uuid.UUID, config: TenantConfig, budget_eur: float
) -> TenantConfig:
    """Both monthly caps, in memory only, set to what is spent already plus this run's budget."""
    if config.assessment is None:
        raise ValueError("the tenant has no assessment config")
    guard = BudgetGuard(sessionmaker)
    total = await guard.month_spend(tenant_id)
    own = await guard.month_spend(tenant_id, OPERATION_PREFIX)
    return config.model_copy(
        update={
            "limits": config.limits.model_copy(update={"monthly_budget_eur": total + budget_eur}),
            "assessment": config.assessment.model_copy(
                update={"monthly_budget_eur": own + budget_eur}
            ),
        }
    )


def run_ids(cases: Sequence[Case], repeats: int) -> list[tuple[Case, int, str]]:
    """One pass over all cases, then the next: an early stop leaves no case far behind."""
    return [
        (case, r, case.id if repeats == 1 else f"{case.id}-r{r}")
        for r in range(1, repeats + 1)
        for case in cases
    ]


async def run_evals(
    cases: Sequence[Case],
    *,
    sessionmaker: SessionMaker,
    make_llm: Callable[[], LLMClient],
    tenant_id: uuid.UUID,
    config: TenantConfig,
    snapshot_dir: Path,
    eur_per_usd: float,
    repeats: int = 1,
    budget_eur: float = DEFAULT_BUDGET_EUR,
    judge_model: str = DEFAULT_JUDGE_MODEL,
    rubric: bool = False,
    blind: bool = False,
    on_record: Callable[[RunOutcome], None] = lambda outcome: None,
) -> RunOutcome:
    """Raises ValueError, before any money is spent, if a site is missing."""
    sites = {case.id: site_for(case, snapshot_dir) for case in cases}
    config = await capped_config(sessionmaker, tenant_id, config, budget_eur)
    planned = run_ids(cases, repeats)
    outcome = RunOutcome(blind=blind)
    failed_in_a_row = 0
    for position, (case, repeat, run_id) in enumerate(planned):
        if outcome.spent_eur + RESERVE_PER_RUN_EUR > budget_eur:
            outcome.stopped = (
                f"budget: EUR {outcome.spent_eur:.2f} of {budget_eur:.2f} spent, and a run "
                f"starts only with EUR {RESERVE_PER_RUN_EUR:.2f} left"
            )
        if outcome.stopped:
            outcome.not_run = [rid for _, _, rid in planned[position:]]
            break
        llm = MeteredLLM(make_llm(), eur_per_usd)
        site, crawl_seconds = sites[case.id]
        record = await run_case(
            case,
            site,
            llm,
            sessionmaker=sessionmaker,
            tenant_id=tenant_id,
            config=config,
            run_id=run_id,
            repeat=repeat,
            crawl_seconds=crawl_seconds,
            judge_model=judge_model,
            rubric=rubric,
            blind=blind,
        )
        outcome.records.append(record)
        failed_in_a_row = failed_in_a_row + 1 if llm.errors else 0
        if llm.fatal:
            outcome.stopped = f"API or budget error in '{run_id}': {llm.fatal}"
        elif failed_in_a_row >= MAX_FAILED_IN_A_ROW:
            outcome.stopped = f"{failed_in_a_row} runs in a row had API errors: {llm.errors[-1]}"
        if outcome.stopped:
            outcome.not_run = [rid for _, _, rid in planned[position + 1 :]]
        on_record(outcome)
        if outcome.stopped:
            break
    return outcome
