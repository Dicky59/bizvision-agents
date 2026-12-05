"""The two LLM steps: profile the company from its pages, then write the opportunities."""

import logging
from collections.abc import Sequence

from agents.assessment import inputs, validate
from agents.assessment.industries import MAX_HOURS_PER_OPPORTUNITY
from agents.assessment.llm_call import CallContext, InvalidOutput, structured_call
from agents.assessment.names import person_names
from agents.assessment.schemas import Opportunities, Profile, Report
from core.ingest.features import DetectedFeature
from core.ingest.site_crawl import SitePage
from core.tenants.config import AssessmentConfig, Lang

log = logging.getLogger(__name__)

ATTEMPTS = 2  # one retry
PROFILE_MAX_TOKENS = 8000  # functions per item: one profile used 3900 of 5000 without them
OPPORTUNITIES_MAX_TOKENS = 6000


async def profile_company(
    ctx: CallContext,
    pages: Sequence[SitePage],
    features: Sequence[DetectedFeature],
    visitor: inputs.Visitor,
    language: Lang,
) -> Profile:
    system = inputs.render("profile", language_name=inputs.LANGUAGE_NAMES[language])
    user = "\n\n".join(
        [inputs.visitor_block(visitor), inputs.features_block(features), inputs.site_block(pages)]
    )
    for attempt in range(1, ATTEMPTS + 1):
        try:
            profile = await structured_call(
                ctx,
                Profile,
                operation="profile",
                system=system,
                user=user,
                max_tokens=PROFILE_MAX_TOKENS,
            )
            break
        except InvalidOutput as e:
            log.warning("assessment %s profile attempt %d: %s", ctx.assessment_id, attempt, e)
            if attempt == ATTEMPTS:
                raise
    grounded = validate.grounded_capabilities(profile, pages)
    dropped = len(profile.existing_digital) - len(grounded)
    if dropped:
        log.info("assessment %s: %d unquoted capabilities dropped", ctx.assessment_id, dropped)
    return profile.model_copy(update={"existing_digital": grounded})


async def write_report(
    ctx: CallContext,
    profile: Profile,
    pages: Sequence[SitePage],
    features: Sequence[DetectedFeature],
    visitor: inputs.Visitor,
    config: AssessmentConfig,
    language: Lang,
) -> Report | None:
    """None: two attempts and fewer than three opportunities that hold up. Raises InvalidOutput
    if no attempt gave a readable reply at all."""
    system = inputs.render(
        "opportunities",
        language_name=inputs.LANGUAGE_NAMES[language],
        company_size=visitor.company_size,
        max_hours=f"{MAX_HOURS_PER_OPPORTUNITY[visitor.company_size]:g}",
        min_opportunities=str(validate.min_opportunities(visitor.company_size)),
    )
    # a healthcare provider gets the full health rule, everyone else only the payroll one
    health = "health_provider" if visitor.industry == "health" else "payroll_data"
    system += "\n" + inputs.render(health)
    signals = inputs.possible_signals_block(features)
    if signals is not None:
        # only then: without a signal the model wrote the instruction's condition into a report
        system += "\n" + inputs.render("possible_signals")
    stated = inputs.stated_capabilities(visitor.has)
    if stated:
        # only then: with nothing ticked the prompt is the one the A3 gate passed
        system += "\n" + inputs.render("visitor_has")
    has_chat = "chat" in visitor.has
    names = person_names(pages, profile.company_name)
    already_has = inputs.numbered_capabilities(
        stated
        + [
            c.model_dump(include={"what", "kind", "used_by", "functions", "quote"})
            for c in profile.existing_digital
        ]
        + inputs.detected_capabilities(features)
        + inputs.linked_capabilities(features)
    )
    user = "\n\n".join(
        block
        for block in [
            inputs.packages_block(config.packages, language),
            inputs.visitor_block(visitor),
            inputs.json_block("profile", profile.model_dump(exclude={"existing_digital"})),
            inputs.json_block("already_has", already_has),
            signals,
            inputs.site_block(pages),
        ]
        if block is not None
    )

    def build(
        draft: Opportunities, expendable: set[int], minimum: int | None = None
    ) -> Report | None:
        return validate.build_report(
            profile,
            draft,
            pages,
            config,
            language,
            visitor.company_size,
            has_pain_point=bool((visitor.pain_point or "").strip()),
            minimum=minimum,
            expendable=expendable,
            has_chat=has_chat,
            names=names,
        )

    def code_drops(draft: Opportunities) -> bool:
        """Whether `build_report` leaves suggestions out of this draft by rule."""
        return validate.repeats_email_agent(draft) or (
            has_chat and validate.proposes_assistant(draft)
        )

    readable = False
    last_error: InvalidOutput | None = None
    # drafts that may still make a report if the retry fails, with their expendable suggestions
    held: list[tuple[Opportunities, set[int]]] = []
    for attempt in range(1, ATTEMPTS + 1):
        try:
            draft = await structured_call(
                ctx,
                Opportunities,
                operation="opportunities",
                system=system,
                user=user,
                max_tokens=OPPORTUNITIES_MAX_TOKENS,
            )
        except InvalidOutput as e:
            log.warning("assessment %s opportunities attempt %d: %s", ctx.assessment_id, attempt, e)
            last_error = e
            continue
        readable = True
        if validate.needs_cleaning(draft, names):
            log.warning("assessment %s attempt %d: amount or name", ctx.assessment_id, attempt)
            clean = validate.cleaned(draft, language, names)
            held.append((clean, validate.emptied_by_cleaning(draft, names)))
            continue
        if (report := build(draft, set())) is not None:
            return report
        if code_drops(draft):
            held.append((draft, set()))
        log.warning("assessment %s attempt %d: too few valid", ctx.assessment_id, attempt)
    # the retry did no better
    for draft, expendable in reversed(held):
        if (report := build(draft, expendable)) is not None:
            return report
    # dropping a suggestion by rule must not tell the visitor that the site said too little
    for draft, expendable in reversed(held):
        if code_drops(draft):
            report = build(draft, expendable, validate.MIN_OPPORTUNITIES_SMALLEST)
            if report is not None:
                return report
    if not readable and last_error is not None:
        raise last_error
    return None
