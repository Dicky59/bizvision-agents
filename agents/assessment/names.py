"""People named on the crawled site, so that no report names them.

Found in code, not by a model: two capitalised words that start with a common given name, a
`first.last@` address, or two capitalised words next to a job title. It reads every page, not
only contact and team pages. A name none of the three finds is missed.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from core.ingest.site_crawl import SitePage

# common given names in Finland (Finnish, Swedish) and a few English ones
_GIVEN = """
aapo aaro aatu ahti aila aili aino aki aleksi alisa alli anja anna anne anneli anni annika
anssi antero anton antti ari arja arto arttu asko atte aulis eero eetu eija eila eino elias
elina elisa ella elli emilia emma ensio erja erkka erkki esa esko essi eveliina hanna hannele
hannu harri heidi heikki heini heli helmi henna henri henrik henrikki hilkka iida iiro ilari
ilkka ilmari ilona inka inkeri irja irma jaakko jaana jan jani janika janna janne jari jarkko
jarmo jasmin jenna jenni jere jesse jirka joel johanna johannes joni jonna joona joonas
jorma jouko jouni juha juhana juhani juho jukka julia jussi jutta juuso jyri jyrki kaarina
kai kaija kaisa kalle kari karoliina kati katja katri katriina kauko keijo kerttu kimmo
kirsi kirsti krista kristiina kristian lasse laura lauri leena leila lauha leevi liisa linda
lotta maarit maija maria marianne mari marika marja marjo marjatta marjaana markku marko
markus martti matias matti meri merja mervi mia mika mikael mikko milla mira miia minna mirja
nea niina niklas niko nina noora olavi olli oona oskari otto outi paavo pasi pauli pauliina
päivi päivikki pekka pentti petra petri pia pirjo pirkko raija raimo raisa rami rauno reetta
reijo riikka riitta risto ritva roope saana saara sami sampo samuli sanna santeri sara sari
satu seija seppo sini sinikka sirpa sisko sofia suvi susanna taina tanja tapani tapio tarja
taru teemu teija teppo tero terhi terttu tiia tiina timo toni toivo tommi tomi tuija tuire
tuomas tuomo tuula tuulia tytti ulla usko valtteri veera veijo veikko veli venla vesa vili
ville virpi voitto
anders björn carl christer eva fredrik gustav ingrid johan karin lars magnus mats per stefan
sven ulf åsa
david james john mark mary michael peter robert sarah thomas tom
"""
GIVEN_NAMES = frozenset(_GIVEN.split())
# also ordinary words ("Anna palautetta"): these need a surname the site never writes in lower case
_ALSO_WORDS = frozenset({"anna", "kai", "meri", "satu", "taru", "toivo", "usko", "voitto"})

_TITLES = (
    r"(?:toimitusjohtaja|yrittäjä|perustaja|omistaja|osakas|johtaja|päällikkö|asiantuntija|"
    r"konsultti|kirjanpitäjä|isännöitsijä|hammaslääkäri|lääkäri|fysioterapeutti|hoitaja|"
    r"asianajaja|juristi|myyjä|suunnittelija|CEO|founder|owner|manager|consultant)"
)
_WORD = r"[A-ZÅÄÖÉ][a-zåäöéü]+(?:-[A-ZÅÄÖÉ][a-zåäöéü]+)?"
_CAPITALISED = re.compile(rf"\b{_WORD}\b")
_PAIR = re.compile(rf"\b(?=({_WORD})[ \t]+({_WORD})\b)")
# "Toimitusjohtaja Xx Yy" and "Xx Yy, toimitusjohtaja"
_AFTER_TITLE = re.compile(rf"\b(?i:{_TITLES})[ \t]*[,:–-]?[ \t]+({_WORD})[ \t]+({_WORD})\b")
_BEFORE_TITLE = re.compile(rf"\b({_WORD})[ \t]+({_WORD})[ \t]*[,|–-][ \t]*(?i:{_TITLES})\b")
_EMAIL = re.compile(r"\b([a-zåäö]{2,})\.([a-zåäö]{2,})@", re.IGNORECASE)
_LEGAL_FORM = re.compile(r"\b(?:oy|oyj|ab|ky|tmi|ltd|inc)\b\.?", re.IGNORECASE)
# Finnish case endings and the English possessive
_ENDING = (
    r"(?:n|a|ä|ta|tä|lle|lla|llä|lta|ltä|ssa|ssä|sta|stä|an|än|en|in|on|un|een|"
    r"elle|ella|ellä|elta|eltä|essa|essä|esta|estä|'s|’s)?(?:kin|kaan|kään)?"
)
_FOLD = str.maketrans("åäöé", "aaoe")


def _fold(text: str) -> str:
    return text.casefold().translate(_FOLD)


def _forms(name: str) -> set[str]:
    """The stems a folded name appears with when inflected."""
    forms = {name}
    if name.endswith("nen"):
        forms.add(name[:-3] + "s")  # Virtanen, Virtasen
    # Pekka, Pekan
    forms.add(re.sub(r"([kpt])\1([aeiouy])$", r"\1\2", name))
    return forms


@dataclass(frozen=True)
class PersonNames:
    parts: frozenset[str] = frozenset()  # folded first names and surnames
    company: str = ""  # the company's name may contain a person's, and may be written

    def _pattern(self) -> re.Pattern[str] | None:
        stems = sorted({f for p in self.parts for f in _forms(p)}, key=len, reverse=True)
        if not stems:
            return None
        return re.compile(rf"(?:{'|'.join(map(re.escape, stems))}){_ENDING}")

    def _without_company(self, text: str) -> str:
        core = " ".join(_LEGAL_FORM.sub("", self.company).split())
        if not core:
            return text
        return re.sub(rf"\b{re.escape(core)}\w*", " ", text, flags=re.IGNORECASE)

    def found_in(self, text: str) -> bool:
        pattern = self._pattern()
        if pattern is None:
            return False
        words = _CAPITALISED.findall(self._without_company(text))
        return any(pattern.fullmatch(_fold(part)) for w in words for part in (w, *w.split("-")))

    def removed_from(self, text: str) -> str:
        """For a heading, which has no sentences to drop: the name's words go."""
        return " ".join(w for w in text.split() if not self.found_in(w))


NO_NAMES = PersonNames()


def person_names(pages: Sequence[SitePage], company: str = "") -> PersonNames:
    text = "\n".join(f"{p.title}\n{p.text}" for p in pages)
    lower_words = set(re.findall(r"\b[a-zåäö]+\b", text))
    pairs = [
        (first, last)
        for first, last in (m.groups() for m in _PAIR.finditer(text))
        if first.split("-")[0].casefold() in GIVEN_NAMES
        and not (first.casefold() in _ALSO_WORDS and last.casefold() in lower_words)
    ]
    own = set(company.casefold().split())  # "Toimisto Xx Oy" is not a person
    for pattern in (_AFTER_TITLE, _BEFORE_TITLE):
        pairs += [
            (first, last)
            for first, last in (m.groups() for m in pattern.finditer(text))
            # a title also stands next to places and products: neither word may be an ordinary one
            if not {first.casefold(), last.casefold()} & (lower_words | own)
        ]
    pairs += [
        (first, last)
        for first, last in (m.groups() for m in _EMAIL.finditer(text))
        if first.casefold() in GIVEN_NAMES
    ]
    # "Anna Oy" is a firm, not a person
    people = [pair for pair in pairs if not any(map(_LEGAL_FORM.fullmatch, pair))]
    return PersonNames(frozenset(_fold(part) for pair in people for part in pair), company)
