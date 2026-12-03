"""Code's side of a judge's evidence: is the quoted text where the judge says it is? That proves
the text exists, not that it means what the judge says."""

import re

_NOT_ALNUM = re.compile(r"[\W_]+")
# letters and digits; anything shorter is found in almost any text
MIN_QUOTE_CHARS = 4


def normalise(text: str) -> str:
    return _NOT_ALNUM.sub("", text.casefold())


def found_in(quote: str, text: str) -> bool:
    wanted = normalise(quote)
    return len(wanted) >= MIN_QUOTE_CHARS and wanted in normalise(text)
