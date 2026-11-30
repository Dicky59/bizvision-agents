"""One structured LLM call of the assessment, through `core.llm` (rule 3)."""

import uuid
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from core.llm.budget import ScopedBudget
from core.llm.client import LLMClient
from core.llm.types import Message

OPERATION_PREFIX = "assessment_"


class ModelRefused(Exception):
    pass


class InvalidOutput(Exception):
    """Cut off, or not what the schema says. Worth one retry."""


@dataclass(frozen=True)
class CallContext:
    llm: LLMClient
    tenant_id: uuid.UUID
    assessment_id: uuid.UUID
    model: str
    monthly_budget_eur: float  # the tenant's overall budget
    assessment_budget_eur: float


async def structured_call[T: BaseModel](
    ctx: CallContext,
    output: type[T],
    *,
    operation: str,
    system: str,
    user: str,
    max_tokens: int,
) -> T:
    result = await ctx.llm.complete(
        tenant_id=ctx.tenant_id,
        assessment_id=ctx.assessment_id,
        monthly_budget_eur=ctx.monthly_budget_eur,
        scoped_budget=ScopedBudget(OPERATION_PREFIX, ctx.assessment_budget_eur),
        operation=f"{OPERATION_PREFIX}{operation}",
        messages=[Message("user", user)],
        system=system,
        model=ctx.model,
        max_tokens=max_tokens,
        output_schema=output.model_json_schema(),
    )
    # before parsing: a refused or cut-off reply need not match the schema
    if result.stop_reason == "refusal":
        raise ModelRefused
    if result.stop_reason == "max_tokens":
        raise InvalidOutput("reply was cut off")
    try:
        return output.model_validate_json(result.text)
    except ValidationError as e:
        # only the error types: messages would quote the reply
        raise InvalidOutput(", ".join(sorted({err["type"] for err in e.errors()}))) from None
