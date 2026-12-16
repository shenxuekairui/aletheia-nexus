"""Shared pure rules for Chinese title translation eligibility and output validation.

Used consistently by library filtering, batch translation services, and UI presenters
so candidate counts, selection sets, cache hits, and write-time validation never drift.
"""

from __future__ import annotations

import re
from typing import Any, Literal

TitleTranslationState = Literal[
    "MISSING_ORIGINAL",
    "CHINESE_ORIGINAL",
    "MANUAL_PROTECTED",
    "NEEDS_CHINESE_TITLE",
    "HAS_MACHINE_TITLE",
]

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_ALPHA_TOKEN_RE = re.compile(r"[^\W\d_]+", flags=re.UNICODE)


def contains_cjk(value: str | None) -> bool:
    """Return True when the text contains at least one CJK unified ideograph."""
    return bool(value and _CJK_RE.search(value))


def contains_latin_word(value: str | None) -> bool:
    """Return True when the text contains at least one multi-letter Latin token."""
    return bool(value and _LATIN_WORD_RE.search(value))


def is_likely_formula_or_code_title(value: str | None) -> bool:
    """Heuristic for titles consisting mainly of chemical formulas, symbols, or codes."""
    text = (value or "").strip()
    if not text:
        return False
    tokens = _ALPHA_TOKEN_RE.findall(text)
    return not any(
        sum(1 for ch in tok if ch.isalpha() and ch.islower()) >= 3 for tok in tokens
    )


def is_manual_translation(row: dict[str, Any]) -> bool:
    """Return True if the row holds a user-entered or user-confirmed translation."""
    title_zh = str(row.get("title_zh") or "").strip()
    if not title_zh:
        return False
    trans = row.get("translation")
    if not isinstance(trans, dict):
        return False
    return bool(trans.get("confirmed") or trans.get("source") == "manual")


def classify_title_translation_state(row: dict[str, Any]) -> TitleTranslationState:
    """Classify a library row's Chinese title translation state deterministically.

    Manual/confirmed translations are classified as ``MANUAL_PROTECTED`` even when
    the user intentionally entered an English or formula title, so they are never
    auto-overwritten unless the caller explicitly enables ``override_manual=True``.
    """
    original = str(row.get("title_original") or row.get("title") or "").strip()
    if not original:
        return "MISSING_ORIGINAL"
    if contains_cjk(original):
        return "CHINESE_ORIGINAL"
    if is_manual_translation(row):
        return "MANUAL_PROTECTED"
    title_zh = str(row.get("title_zh") or "").strip()
    if not title_zh or not contains_cjk(title_zh):
        return "NEEDS_CHINESE_TITLE"
    return "HAS_MACHINE_TITLE"


def needs_chinese_title(row: dict[str, Any]) -> bool:
    """Return True iff the row belongs to the shared missing-Chinese-title candidate set."""
    return classify_title_translation_state(row) == "NEEDS_CHINESE_TITLE"


def validate_target_title(
    original: str,
    translated: str | None,
    target_language: str,
) -> tuple[bool, str | None]:
    """Validate that a cached or model-returned translation is usable for target_language."""
    del original
    cleaned = translated.strip() if isinstance(translated, str) else ""
    if not cleaned or len(cleaned) > 5000:
        return False, "invalid_title_translation"
    if target_language in {"zh-CN", "zh-TW"} and not contains_cjk(cleaned):
        return False, "untranslated_title_output"
    return True, None
