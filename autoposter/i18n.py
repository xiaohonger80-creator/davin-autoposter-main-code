"""Lightweight JSON-based i18n loader supporting English (en) and Khmer (km)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

LOCALES_DIR = Path(__file__).resolve().parent / "locales"
SUPPORTED_LANGS = ("en", "km")


@lru_cache(maxsize=4)
def load_locale(lang: str) -> dict[str, str]:
    selected = lang if lang in SUPPORTED_LANGS else "en"
    path = LOCALES_DIR / f"{selected}.json"
    data: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
    return data


def t(key: str, lang: str = "en", **kwargs: object) -> str:
    table = load_locale(lang)
    template = table.get(key) or load_locale("en").get(key) or key
    return template.format(**kwargs) if kwargs else template
