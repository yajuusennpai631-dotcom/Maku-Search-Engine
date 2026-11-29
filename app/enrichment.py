from __future__ import annotations

import re
import unicodedata

from datasketch import MinHash
from lingua import LanguageDetectorBuilder

_detector = None
_NUM_PERM = 64
_SHINGLE_SIZE = 3


def detect_language(text: str, min_length: int = 20) -> tuple[str, float]:
    global _detector
    sample = " ".join(text.split())[:10000]
    if len(sample) < min_length:
        return "und", 0.0
    if _detector is None:
        _detector = (
            LanguageDetectorBuilder.from_all_languages()
            .with_low_accuracy_mode()
            .build()
        )
    try:
        matches = _detector.compute_language_confidence_values(sample)
    except (ValueError, RuntimeError):
        return "und", 0.0
    if not matches:
        return "und", 0.0
    language = matches[0].language.iso_code_639_1
    if language is None:
        return "und", float(matches[0].value)
    return language.name.lower(), float(matches[0].value)


def _minhash(text: str) -> MinHash | None:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    normalized = re.sub(r"\s+", " ", normalized)[:20000]
    if len(normalized) < _SHINGLE_SIZE:
        return None
    signature = MinHash(num_perm=_NUM_PERM)
    for index in range(len(normalized) - _SHINGLE_SIZE + 1):
        signature.update(normalized[index:index + _SHINGLE_SIZE].encode("utf-8"))
    return signature


def find_near_duplicate(
    db, content: str, language: str, exclude_id: int | None = None
) -> int | None:
    if language == "und":
        return None
    current = _minhash(content)
    if current is None:
        return None
    rows = db.execute(
        """
        SELECT id, content FROM pages
        WHERE language=? AND length(content)>=? AND id != COALESCE(?, -1)
        ORDER BY fetched_at DESC
        LIMIT 50
        """,
        (language, _SHINGLE_SIZE, exclude_id),
    ).fetchall()
    for row in rows:
        candidate = _minhash(row["content"])
        if candidate is not None and current.jaccard(candidate) >= 0.92:
            return int(row["id"])
    return None


def content_quality_adjustment(title: str, content: str) -> float:
    if len(content) < 100:
        return -0.15
    if len(content) < 250:
        return -0.08

    scripts = set()
    for character in content:
        if not character.isalpha():
            continue
        try:
            script = unicodedata.name(character).split(" ", 1)[0]
        except ValueError:
            continue
        if script in {"HIRAGANA", "KATAKANA", "CJK"}:
            script = "CJK"
        scripts.add(script)
        if len(scripts) >= 4:
            break

    if len(scripts) >= 4 and len(content) <= 12000:
        return -0.22
    if len(scripts) >= 3 and len(content) <= 4000:
        return -0.12
    return 0.0


def multilingual_navigation_penalty(text: str) -> float:
    if len(text) < 100:
        return 0.0
    scripts = set()
    for character in text:
        if not character.isalpha():
            continue
        try:
            script = unicodedata.name(character).split(" ", 1)[0]
        except ValueError:
            continue
        if script in {"HIRAGANA", "KATAKANA", "CJK"}:
            script = "CJK"
        scripts.add(script)
        if len(scripts) >= 4:
            return -0.25
    if len(scripts) >= 3 and len(text) >= 180:
        return -0.12
    return 0.0
