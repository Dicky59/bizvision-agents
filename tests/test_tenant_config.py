import copy
from pathlib import Path

import pytest
from pydantic import ValidationError

from core.tenants.config import TenantConfig
from core.tenants.loader import load_yaml
from core.tenants.service import origin_allowed

ROOT = Path(__file__).resolve().parent.parent
MIN = {
    "slug": "acme",
    "name": "Acme",
    "handoff": {"email": "a@acme.fi", "privacy_notice_version": "1"},
}


def test_bizvision_yaml_loads() -> None:
    cfg = load_yaml(ROOT / "tenants" / "bizvision.yaml")
    assert cfg.slug == "bizvision"
    assert cfg.assistant.model == "claude-haiku-5-5"
    assert "https://bizvision.fi" in cfg.allowed_origins


def test_minimal_config_gets_defaults() -> None:
    cfg = TenantConfig.model_validate(MIN)
    assert cfg.default_language == "fi" and cfg.retention_days == 90
    assert cfg.limits.monthly_budget_eur == 30


def test_display_name_is_optional_and_set_for_bizvision() -> None:
    assert TenantConfig.model_validate(MIN).branding.display_name is None
    cfg = load_yaml(ROOT / "tenants" / "bizvision.yaml")
    assert cfg.name == "BizVision Oy" and cfg.branding.display_name == "BizVision"


@pytest.mark.parametrize(
    "patch",
    [
        {"slug": "Bad Slug"},
        {"default_language": "en", "languages": ["fi"]},
        {"allowed_origins": ["bizvision.fi"]},
        {"allowed_origins": ["https://x.fi/path"]},
        {"unknown_field": 1},
        {"assistant": {"retrieval": {"min_relevance": 1.5}}},
        {"handoff": {"email": "not-an-email", "privacy_notice_version": "1"}},
        {"branding": {"primary_color": "red"}},
    ],
)
def test_invalid_configs_rejected(patch: dict) -> None:
    with pytest.raises(ValidationError):
        TenantConfig.model_validate({**copy.deepcopy(MIN), **patch})


def test_origin_matrix() -> None:
    cfg = TenantConfig.model_validate({**MIN, "allowed_origins": ["https://Acme.fi/"]})
    assert origin_allowed(cfg, "https://acme.fi")
    assert origin_allowed(cfg, "https://acme.fi/")
    assert not origin_allowed(cfg, "https://evil.fi")
    assert not origin_allowed(cfg, "http://acme.fi")
    assert not origin_allowed(cfg, None)


def test_bizvision_assessment_block_and_budgets() -> None:
    cfg = load_yaml(ROOT / "tenants" / "bizvision.yaml")
    a = cfg.assessment
    assert a is not None
    assert (cfg.limits.monthly_budget_eur, a.monthly_budget_eur) == (45, 15)
    assert (a.daily_cap, a.max_concurrent_jobs, a.max_pages) == (20, 2, 10)
    assert a.model == "claude-sonnet-5-5"
    assert [p.id for p in a.packages] == ["assistant", "email_agent", "reporting", "custom"]
    texts = " ".join(t for p in a.packages for t in [*p.name.values(), *p.summary.values()])
    assert "€" not in texts and "EUR" not in texts


def assessment_block(**patch: object) -> dict:
    packages = [
        {"id": i, "name": {"fi": i, "en": i}, "summary": {"fi": "s", "en": "s"}}
        for i in ("assistant", "email_agent", "reporting", "custom")
    ]
    urls = {"fi": "https://a/fi", "en": "https://a/en"}
    return {
        "audit_url": urls,
        "report_url": urls,
        "unsubscribe_url": urls,
        "email_signature": {"name": "N", "company": "C"},
        "packages": packages,
    } | patch


def test_assessment_is_optional() -> None:
    assert TenantConfig.model_validate(MIN).assessment is None
    cfg = TenantConfig.model_validate({**MIN, "assessment": assessment_block()})
    assert cfg.assessment is not None and cfg.assessment.monthly_budget_eur == 15


@pytest.mark.parametrize(
    "patch",
    [
        {"audit_url": {"fi": "https://a/fi"}},
        {"packages": []},
        {"packages": assessment_block()["packages"][:3]},
        {"packages": [*assessment_block()["packages"], assessment_block()["packages"][0]]},
        {
            "packages": [
                {"id": "assistant", "name": {"fi": "x", "en": " "}, "summary": {}},
                *assessment_block()["packages"][1:],
            ]
        },
        {"max_pages": 11},
        {"price": 1},
    ],
)
def test_invalid_assessment_blocks_rejected(patch: dict) -> None:
    with pytest.raises(ValidationError):
        TenantConfig.model_validate({**MIN, "assessment": assessment_block(**patch)})
