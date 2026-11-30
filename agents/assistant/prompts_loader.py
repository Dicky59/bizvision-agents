"""The assistant's prompt templates (`prompts/*.md`, see `core.prompts`)."""

from pathlib import Path

from core import prompts

PROMPTS_DIR = Path(__file__).parent / "prompts"


def render(name: str, **values: str) -> str:
    return prompts.render(PROMPTS_DIR, name, **values)
