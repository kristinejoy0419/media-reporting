"""Checks that every number in the written summary comes from the data.

The prompt tells the model to use only the figures it was given; this makes
that a hard rule. Every figure in the draft (spend, percentages, counts) must
match, after rounding, a number in the payload the model saw. A draft that
fails is retried once with the offending numbers named, and if it still fails
the pipeline falls back to the template draft, which only uses payload numbers.
"""
from __future__ import annotations

import math
import re
from typing import Any, Iterable

NUMBER = re.compile(
    r"(?P<cur>[$€£])?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s?(?P<suf>%|k\b|K\b|M\b|m\b|pp\b)?"
)
ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
MONTH_DAY = re.compile(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}\b(?:,\s*\d{4})?")
LIST_MARKER = re.compile(r"^\s*\d+\.\s", re.MULTILINE)
DURATION = re.compile(r"\b\d{1,2}[- ](?:day|week|month|period)s?\b", re.IGNORECASE)
SCALE = {"k": 1e3, "K": 1e3, "M": 1e6, "m": 1e6}


def _numbers_in(value: Any) -> Iterable[float]:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        if not (isinstance(value, float) and math.isnan(value)):
            yield float(value)
    elif isinstance(value, str):
        for m in NUMBER.finditer(ISO_DATE.sub(" ", value)):
            n = float(m.group("num").replace(",", ""))
            yield n * SCALE.get(m.group("suf") or "", 1)
    elif isinstance(value, dict):
        for v in value.values():
            yield from _numbers_in(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _numbers_in(v)


def allowed_numbers(payload: dict) -> list[float]:
    """Every number the model may quote: payload values, and ratios as percentages."""
    out = set()
    for n in _numbers_in(payload):
        out.add(abs(n))
        if abs(n) < 50:  # ratios and change fractions (0.42 -> 42%)
            out.add(abs(n) * 100)
    return sorted(out)


def _names(payload: dict) -> list[str]:
    names = set()
    for f in payload.get("flags", []):
        names.add(str(f.get("campaign_name", "")))
    for key in ("wins", "pipeline_trend"):
        for w in payload.get(key, []):
            names.add(str(w.get("campaign", w.get("campaign_name", ""))))
    names.update(payload.get("campaign_names", []))
    return sorted((n for n in names if n), key=len, reverse=True)


def unverified_numbers(text: str, payload: dict) -> list[str]:
    """Figures in `text` that don't match any number in `payload` (after rounding)."""
    clean = text
    for name in _names(payload):  # "Lookalike 1%", "Tier 1", "Q4" are names, not figures
        clean = clean.replace(name, " ")
    for pattern in (ISO_DATE, MONTH_DAY, LIST_MARKER, DURATION):
        clean = pattern.sub(" ", clean)
    allowed = allowed_numbers(payload)
    bad = []
    for m in NUMBER.finditer(clean):
        raw, suf, cur = m.group("num"), m.group("suf") or "", m.group("cur")
        # The match must not be part of a word (e.g. "Q4", "v27").
        if m.start() > 0 and (clean[m.start() - 1].isalpha() or clean[m.start() - 1] == "_"):
            continue
        value = float(raw.replace(",", ""))
        decimals = len(raw.split(".")[1]) if "." in raw else 0
        if not suf and not cur and decimals == 0 and (value <= 10 or 2000 <= value <= 2100):
            continue  # small counts ("3 campaigns") and years
        scale = SCALE.get(suf, 1)
        tol = 0.5 * 10 ** (-decimals) * scale + 1e-9
        target = value * scale
        if not any(abs(a - target) <= tol for a in allowed):
            bad.append(m.group(0).strip())
    return bad
