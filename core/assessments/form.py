"""The form's labels, as the visitor sees them."""

from core.tenants.config import Lang

INDUSTRIES: dict[str, dict[Lang, str]] = {
    "accounting": {
        "fi": "Tilitoimisto ja taloushallinto",
        "en": "Accounting and financial services",
    },
    "legal": {"fi": "Lakiasiaintoimisto", "en": "Legal services"},
    "property": {
        "fi": "Kiinteistönvälitys ja isännöinti",
        "en": "Real estate and property management",
    },
    "construction": {"fi": "Rakentaminen ja remontointi", "en": "Construction and renovation"},
    "retail": {"fi": "Kauppa ja verkkokauppa", "en": "Retail and e-commerce"},
    "health": {"fi": "Terveys- ja hyvinvointipalvelut", "en": "Health and wellbeing"},
    "hospitality": {"fi": "Ravintola ja majoitus", "en": "Hospitality"},
    "it": {"fi": "IT ja ohjelmistot", "en": "IT and software"},
    "logistics": {"fi": "Logistiikka ja kuljetus", "en": "Logistics and transport"},
    "manufacturing": {"fi": "Teollisuus ja valmistus", "en": "Manufacturing"},
    "consulting": {
        "fi": "Asiantuntija- ja konsultointipalvelut",
        "en": "Professional services and consulting",
    },
    "education": {"fi": "Koulutus", "en": "Education"},
    "association_public": {
        "fi": "Yhdistys tai julkinen sektori",
        "en": "Association or public sector",
    },
    "other": {"fi": "Muu", "en": "Other"},
}

VISITOR_HAS_LABELS: dict[str, dict[Lang, str]] = {
    "chat": {"fi": "chat", "en": "chat"},
    "booking": {"fi": "verkkoajanvaraus", "en": "online booking"},
    "client_portal": {"fi": "asiakasportaali", "en": "client portal"},
    "newsletter": {"fi": "uutiskirje", "en": "newsletter"},
}


def industry_label(industry: str, language: Lang) -> str:
    return INDUSTRIES.get(industry, {}).get(language, industry)


def size_label(company_size: str) -> str:
    return company_size.replace("-", "–")


def visitor_has_labels(ids: list[str], language: Lang) -> tuple[str, ...]:
    return tuple(VISITOR_HAS_LABELS.get(i, {}).get(language, i) for i in ids)
