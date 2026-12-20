"""Check that an answer only states numbers and ids that appear in tool results.

This is what turns "no fake intelligence" from a prompt request into something the code enforces. It is
deliberately conservative: anything it cannot match is *reported*, never silently dropped.
Pure functions, no I/O.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_REC_ID = re.compile(r"\brec-[0-9a-f]{10}\b")
_HEX_ID = re.compile(r"\b[0-9a-f]{32}\b")
_TIMESTAMP = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?Z?)?\b|\b\d{1,2}:\d{2}(?::\d{2})?\b")
_LIST_MARKER = re.compile(r"(?m)^\s*(?:\d+[.)]|[-*•])\s+")
_FENCE = re.compile(r"```.*?```", re.DOTALL)
# A number in the answer: not glued to a letter/underscore/hyphen before it (so 'db-2', 'Qwen3', 'rec-12' are
# names, not claims), optional thousands commas, optional decimals, optional percent.
_ANSWER_NUM = re.compile(r"(?<![\w.\-])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(\s?%)?")
_TOOL_NUM = re.compile(r"(?<![\w])-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


@dataclass
class VerifyResult:
    unsupported_numbers: list[str] = field(default_factory=list)
    unsupported_ids: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (self.unsupported_numbers or self.unsupported_ids)

    @property
    def items(self) -> list[str]:
        return self.unsupported_ids + self.unsupported_numbers


def strip_thinking(text: str) -> str:
    return _THINK.sub("", text).strip()


def numbers_in(text: str) -> list[float]:
    out: list[float] = []
    for m in _TOOL_NUM.finditer(text):
        try:
            out.append(abs(float(m.group())))
        except ValueError:
            pass
    return out


def _round_match(t: float, value: float, decimals: int) -> bool:
    if abs(t - value) <= 1e-9:
        return True
    if decimals >= 1:
        return round(t, decimals) == value  # 12.345 stated as 12.3
    # A whole number may round a measured value only when it is large (120m for 120.4m);
    # otherwise "4 replicas" would be "supported" by an unrelated 3.6 somewhere in the data.
    return value >= 100 and round(t) == value


def _supported(value: float, decimals: int, percent: bool, pool: list[float]) -> bool:
    for t in pool:
        if _round_match(t, value, decimals):
            return True
        if percent and _round_match(t * 100, value, decimals):  # a 0.0123 error rate stated as 1.2%
            return True
    return False


def check(answer: str, sources: list[str]) -> VerifyResult:
    """`sources` = every tool result plus the user's own messages (a number the user typed is fair to repeat)."""
    text = _FENCE.sub(" ", strip_thinking(answer))
    corpus = "\n".join(sources)
    res = VerifyResult()

    for rid in dict.fromkeys(_REC_ID.findall(text) + _HEX_ID.findall(text)):
        if rid not in corpus:
            res.unsupported_ids.append(rid)
    text = _HEX_ID.sub(" ", _REC_ID.sub(" ", text))
    text = _TIMESTAMP.sub(" ", text)
    text = _LIST_MARKER.sub("", text)

    pool = numbers_in(corpus)
    seen: set[str] = set()
    for m in _ANSWER_NUM.finditer(text):
        whole, frac, pct = m.group(1), m.group(2) or "", bool(m.group(3))
        raw = (whole + frac + (" %" if pct else "")).replace(" %", "%")
        if raw in seen:
            continue
        seen.add(raw)
        value = float(whole.replace(",", "") + frac)
        if not _supported(value, len(frac) - 1 if frac else 0, pct, pool):
            res.unsupported_numbers.append(raw)
    return res
