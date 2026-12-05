"""Synthetic pages, model replies and config for the assessment tests. No real companies."""

import json
from typing import Any

from core.ingest.site_crawl import SitePage
from core.llm.types import LLMResult, Usage
from core.tenants.config import AssessmentConfig, TenantConfig
from tests.fakes import FakeLLMProvider

BASE = "https://firma.test"


def pages(base: str = BASE) -> list[SitePage]:
    return [
        SitePage(f"{base}/", "Etusivu", "fi", "Firma Oy huoltaa lämpöpumppuja Tampereella."),
        SitePage(
            f"{base}/palvelut",
            "Palvelut",
            "fi",
            "Pyydä tarjous lomakkeella. Huoltoaika varataan **verkossa** ajanvarauksessa.",
        ),
        SitePage(f"{base}/yhteystiedot", "Yhteystiedot", "fi", "Soita tai lähetä sähköpostia."),
    ]


def profile_json(base: str = BASE, **patch: Any) -> str:
    data: dict[str, Any] = {
        "company_name": "Firma Oy",
        "summary": "Firma Oy huoltaa lämpöpumppuja Tampereella.",
        "customers": "Omakotiasujat",
        "offering": ["Lämpöpumppuhuolto"],
        "manual_work_signals": [
            {"description": "Tarjouspyynnöt", "evidence_url": f"{base}/palvelut"}
        ],
        "contact_channels": ["puhelin"],
        "languages": ["fi"],
        "locations": ["Tampere"],
        "existing_digital": [
            {
                "what": "Verkkoajanvaraus",
                "kind": "self_service",
                "used_by": "customers",
                "functions": ["Ajanvaraus"],
                "evidence_url": f"{base}/palvelut",
                "quote": "Huoltoaika varataan verkossa ajanvarauksessa.",
            }
        ],
        "sufficient": True,
    }
    return json.dumps(data | patch, ensure_ascii=False)


def opportunity(n: int, base: str = BASE, **patch: Any) -> dict[str, Any]:
    return {
        "process_name": f"Mahdollisuus {n}",
        "overlaps_already_has": [],
        "why_time_consuming": "Tarjouspyyntöihin vastataan tyypillisesti käsin.",
        "how_ai_helps": "Tekoäly laatii luonnoksen, ja ihminen hyväksyy sen.",
        "hours_per_week_min": 1,
        "hours_per_week_max": 3,
        "package": "email_agent" if n == 1 else "custom",  # one email agent at most
        "builds_on_existing": "",
        "evidence_urls": [f"{base}/palvelut"],
    } | patch


def opportunities_json(
    items: list[dict[str, Any]] | int = 3, *, start: int = 1, base: str = BASE, note: str = ""
) -> str:
    if isinstance(items, int):
        items = [opportunity(n, base) for n in range(1, items + 1)]
    return json.dumps(
        {
            "opportunities": items,
            "pain_point_note": note,
            "where_to_start": {"opportunity_number": start, "reason": "Helpoin aloittaa."},
        },
        ensure_ascii=False,
    )


class ScriptedStops(FakeLLMProvider):
    """A script entry may be (text, stop_reason), or an exception to raise."""

    def __init__(self, *scripts: Any) -> None:
        super().__init__(*scripts)

    async def complete(self, **kw: Any) -> LLMResult:
        script: Any = self._next("complete", **kw)
        if isinstance(script, Exception):
            raise script
        text, stop = script if isinstance(script, tuple) else (script, "end_turn")
        return LLMResult(
            text=text,
            usage=Usage(input_tokens=1000, output_tokens=500),
            model=kw["model"],
            stop_reason=stop,
        )


def assessment_block(**patch: Any) -> dict[str, Any]:
    names = ("assistant", "email_agent", "reporting", "custom")
    return {
        "audit_url": {"fi": "https://a.test/fi", "en": "https://a.test/en"},
        "report_url": {"fi": "https://a.test/r", "en": "https://a.test/en/r"},
        "unsubscribe_url": {"fi": "https://a.test/u", "en": "https://a.test/en/u"},
        "email_signature": {"name": "Maija Esimerkki", "company": "Testi Oy"},
        "packages": [
            {
                "id": i,
                "name": {"fi": f"{i} fi", "en": f"{i} en"},
                "summary": {"fi": "Kuvaus.", "en": "Summary."},
            }
            for i in names
        ],
    } | patch


def config(slug: str = "firma", **assessment: Any) -> TenantConfig:
    return TenantConfig.model_validate(
        {
            "slug": slug,
            "name": "T",
            "handoff": {"email": "a@t.fi", "privacy_notice_version": "1"},
            "assessment": assessment_block(**assessment),
        }
    )


def assessment_config(**patch: Any) -> AssessmentConfig:
    return AssessmentConfig.model_validate(assessment_block(**patch))
