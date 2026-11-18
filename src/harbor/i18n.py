"""Texts of the service are written in German; for English they are looked up in messages_en.json."""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

language = "de"


def set_language(lang: str) -> None:
    global language
    language = lang


@cache
def _english() -> dict[str, str]:
    return json.loads((Path(__file__).parent / "messages_en.json").read_text(encoding="utf-8"))


def tr(text: str, /, **values) -> str:
    """The text in the current language, with ``{name}`` filled in from ``values``."""
    if language == "en":
        text = _english().get(text, text)
    return text.format(**values) if values else text
