"""The choices of the assessment form. Ids are stored; the labels are in `core.assessments.form`."""

from core.assessments.form import INDUSTRIES as INDUSTRIES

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
