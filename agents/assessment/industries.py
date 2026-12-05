"""The choices of the assessment form. Ids are stored; the labels are what the visitor sees."""

INDUSTRIES: dict[str, dict[str, str]] = {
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

# ASCII ids; the form shows them with an en dash
COMPANY_SIZES: tuple[str, ...] = ("1-4", "5-19", "20-49", "50-249", "250+")

# The most one opportunity may be estimated to save, in hours per week, by the size given in
# the form. The form wins over whatever the site claims (client counts and the like).
MAX_HOURS_PER_OPPORTUNITY: dict[str, float] = {
    "1-4": 5,
    "5-19": 10,
    "20-49": 15,
    "50-249": 25,
    "250+": 40,
}

MAX_PAIN_POINT_CHARS = 500

# "Does the site already have": the optional multi-select. Id -> what the model is told.
# No "other" and no free text: the pain point field covers free description.
VISITOR_HAS: dict[str, str] = {
    "chat": "A chat on the website",
    "booking": "Online booking",
    "client_portal": "A client portal",
    "newsletter": "A newsletter",
}
