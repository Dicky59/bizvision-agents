"""Person names collected from the crawled pages never reach a report. All names are invented."""

import pytest

from agents.assessment.names import NO_NAMES, person_names
from core.ingest.site_crawl import SitePage


def page(text: str, title: str = "Yhteystiedot") -> SitePage:
    return SitePage(url="https://x.example/yhteys", title=title, language="fi", text=text)


@pytest.mark.parametrize(
    "site",
    [
        "Meillä vastaa Pekka Virtanen. Soita.",
        "Sähköposti: pekka.virtanen@x.example",
        "Toimitusjohtaja Pekka Virtanen",
    ],
)
def test_names_are_found_and_matched_when_inflected(site: str) -> None:
    names = person_names([page(site)])
    for said in (
        "Pekka tarkistaa vastaukset.",
        "Viesti menee Pekalle.",
        "Hyväksyntä on Virtasen vastuulla.",
        "Virtanen allekirjoittaa.",
    ):
        assert names.found_in(said), said
    assert not names.found_in("Tarjous tarkistetaan ja virta katkaistaan.")


def test_a_name_unknown_to_the_list_is_found_next_to_a_title() -> None:
    names = person_names([page("Zorvan Quell, toimitusjohtaja")])
    assert names.found_in("Quell hyväksyy.")


def test_ordinary_words_are_not_names() -> None:
    names = person_names(
        [page("Anna Palautetta meille. Kerro palautetta. Johtaja Hyvä Palvelu. hyvä palvelu")]
    )
    assert not names.parts


def test_the_company_name_may_hold_a_persons_name() -> None:
    names = person_names([page("Isännöitsijä Erkki Virtanen")], "Tilit Erkki Virtanen Oy")
    assert not names.found_in("Tilit Erkki Virtanen Oy:n asiakkaat ottavat yhteyttä.")
    assert names.found_in("Erkki Virtanen vastaa viesteihin.")


def test_no_names_matches_nothing() -> None:
    assert not NO_NAMES.found_in("Pekka Virtanen")
