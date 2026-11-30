"""The report's fixed texts. They are not model output, so they cannot drift or be injected."""

from core.tenants.config import Lang

TITLE: dict[Lang, str] = {
    "fi": "Tekoälyautomaation mahdollisuudet — {company}",
    "en": "AI automation opportunities — {company}",
}
NEXT_STEP: dict[Lang, str] = {
    "fi": "Varaa maksuton 20–30 minuutin tekoälyauditointi. Käymme läpi, miten asiat hoituvat "
    "yrityksessäsi tänään.",
    "en": "Book the free 20–30 minute AI audit. We walk through how things work in your company "
    "today.",
}
HONEST_NOTE: dict[Lang, str] = {
    "fi": "Arvio perustuu vain julkiseen verkkosivustoosi ja lomakkeella antamiisi tietoihin. "
    "Ajansäästöt ovat arvioita. Auditoinnissa käydään läpi todelliset prosessit.",
    "en": "This assessment is based only on your public website and what you entered in the form. "
    "Time savings are estimates. The audit reviews your actual processes.",
}
NOT_ENOUGH_INFORMATION: dict[Lang, str] = {
    "fi": "Verkkosivustolta ei saatu tarpeeksi tietoa luotettavan arvion tekemiseen. "
    "Maksuttomassa auditoinnissa käymme tilanteesi läpi yhdessä.",
    "en": "The website did not give us enough information for a reliable assessment. In the free "
    "audit we go through your situation together.",
}
# when the model's own choice did not survive validation, and its reason went with it
START_WITH_FIRST: dict[Lang, str] = {
    "fi": "Tämä on arvion vahvin mahdollisuus.",
    "en": "This is the strongest opportunity in the assessment.",
}
