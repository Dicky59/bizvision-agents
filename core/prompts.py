"""Prompt templates (`agents/<name>/prompts/*.md`, architecture rule 4) and the defusing of
delimiter tags inside untrusted text (rule 5). Shared, because agents never import each other.

Placeholders are `{lower_snake}` only; every other brace (e.g. JSON examples) is left alone.
Substitution is single-pass, so values are never re-scanned for placeholders.
"""

import re
from collections.abc import Collection
from functools import cache
from pathlib import Path

_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


@cache
def _template(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def render(directory: Path, name: str, **values: str) -> str:
    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        if key not in values:
            raise KeyError(f"prompt '{name}' needs a value for {{{key}}}")
        return values[key]

    return _PLACEHOLDER.sub(sub, _template(directory / f"{name}.md"))


@cache
def _tag_pattern(tags: tuple[str, ...]) -> re.Pattern[str]:
    names = "|".join(map(re.escape, tags))
    return re.compile(rf"<(?=\s*/?\s*(?:{names})\b)", re.IGNORECASE)


def neutralize_tags(text: str, tags: Collection[str]) -> str:
    """Defuse our delimiter tags inside untrusted text so it cannot close or fake a block."""
    return _tag_pattern(tuple(tags)).sub("&lt;", text)
