"""The report's fixed texts. They are not model output, so they cannot drift or be injected."""

from core.tenants.config import Lang

TITLE: dict[Lang, str] = {
    "fi": "Tekoälyautomaation mahdollisuudet — {company}",
    "en": "AI automation opportunities — {company}",
}
NEXT_STEP: dict[Lang, str] = {
    "fi": "Varaa maksuton 20–30 minuutin tekoälyauditointi. Käymme yhdessä läpi, miten työt "
    "hoituvat yrityksessäsi nyt, ja saat lyhyen kirjallisen suunnitelman.",
    "en": "Book the free 20–30 minute AI audit. We'll go through how work gets done in your "
    "company today, and you get a short written plan.",
}
HONEST_NOTE: dict[Lang, str] = {
    "fi": "Arvio perustuu vain julkiseen verkkosivustoosi ja lomakkeella antamiisi tietoihin. "
    "Ajansäästöt ovat arvioita. Auditoinnissa käymme läpi todelliset työtapasi.",
    "en": "This assessment is based only on your public website and what you entered in the form. "
    "Time savings are estimates. The audit reviews your actual processes.",
}
NOT_ENOUGH_INFORMATION: dict[Lang, str] = {
    "fi": "Verkkosivustolta ei saatu tarpeeksi tietoa luotettavan arvion tekemiseen. Se ei "
    "kerro mitään yrityksesi mahdollisuuksista, ainoastaan sivuston sisällöstä. "
    "Maksuttomassa auditoinnissa käymme tilanteesi läpi yhdessä.",
    "en": "The website didn't give us enough information for a reliable assessment. That says "
    "nothing about your company's opportunities, only about the site's content. In the free "
    "audit we go through your situation together.",
}
# when the model's own choice did not survive validation, and its reason went with it
START_WITH_FIRST: dict[Lang, str] = {
    "fi": "Tämä on arvion vahvin mahdollisuus.",
    "en": "This is the strongest opportunity in the assessment.",
}
# only when removing a price sentence empties a required text and the suggestion cannot be
# dropped without going below the minimum
UNNAMED_OPPORTUNITY: dict[Lang, str] = {
    "fi": "Automaatiomahdollisuus",
    "en": "Automation opportunity",
}
WHY_REMOVED: dict[Lang, str] = {
    "fi": "Käymme auditoinnissa läpi, kuinka paljon aikaa tähän työvaiheeseen kuluu.",
    "en": "In the audit we go through how much time this step takes.",
}
HOW_REMOVED: dict[Lang, str] = {
    "fi": "Tarkennamme auditoinnissa, miten tekoäly voi tukea tätä työvaihetta.",
    "en": "In the audit we work out how AI can support this step.",
}
