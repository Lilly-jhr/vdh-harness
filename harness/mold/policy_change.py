"""Turn a change order's text into a new versioned rule set (pure, regex-based, never guesses).

``apply_change(policy, change_text, effective_from)`` copies the latest rule set's params, applies
every change it can parse, and appends the result as a new rule set effective from
``effective_from``. Sentences that carry numbers but match no known pattern are reported as
``unparsed: ...`` in the notes and change nothing.
"""

from __future__ import annotations

import copy
import re
from datetime import date, datetime
from decimal import Decimal

MONTHS = {
    m: i
    for i, m in enumerate(
        [
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ],
        start=1,
    )
}
_MON = (
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|"
    r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DATE = rf"{_MON}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?"

HOLIDAY_RE = re.compile(
    rf"delivered\s+(?:from|between)\s+{_DATE}\s+(?:to|and|through|until|-|–)\s+{_DATE}"
    rf"[^.]{{0,80}}?(\d+)\s*days?",
    re.IGNORECASE,
)
BONUS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*bonus", re.IGNORECASE)
APPROVAL_RE = re.compile(
    r"approval\s+(?:limit|threshold)\s+(?:\w+\s+){0,3}?(?:to|is|of|at)\s+\$\s?([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE
)
LABEL_RE = re.compile(r"label\s+fee\s+(?:\w+\s+){0,3}?(?:to|is|of|at)\s+\$\s?([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE)
WINDOW_RE = re.compile(r"(\d+)\s*days?\s+for\s+a\s+full\s+refund", re.IGNORECASE)
REPEAT_RE = re.compile(r"more\s+than\s+(\d+)\s+returns", re.IGNORECASE)
SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|\n+")


def _month(tok: str) -> int:
    t = tok.lower().rstrip(".")
    for name, n in MONTHS.items():
        if name.startswith(t[:3]):
            return n
    raise ValueError(tok)


def _cents(s: str) -> int:
    return int((Decimal(s.replace(",", "")) * 100).to_integral_value())


def _year_of(effective_from: str) -> int:
    try:
        return datetime.fromisoformat(effective_from.replace("Z", "+00:00")).year
    except ValueError:
        return date.today().year


def apply_change(policy: dict, change_text: str, effective_from: str) -> tuple[dict, list[str]]:
    out = copy.deepcopy(policy)
    latest = out["rule_sets"][-1]
    params = copy.deepcopy(latest["params"])
    notes: list[str] = []
    consumed: list[tuple[int, int]] = []
    text = change_text
    year = _year_of(effective_from)

    m = HOLIDAY_RE.search(text)
    if m:
        m1, d1, y1, m2, d2, y2, days = m.groups()
        start = date(int(y1) if y1 else year, _month(m1), int(d1))
        end_year = (
            int(y2) if y2 else (start.year if (_month(m2), int(d2)) >= (start.month, start.day) else start.year + 1)
        )
        end = date(end_year, _month(m2), int(d2))
        params["holiday_window"] = {
            "delivered_from": start.isoformat(),
            "delivered_to": end.isoformat(),
            "window_days": int(days),
        }
        notes.append(
            f"holiday_window: orders delivered {start}..{end} (inclusive) get {days} days for a full "
            f"refund; others keep {params['window_days']}"
        )
        consumed.append(m.span())
    else:
        w = WINDOW_RE.search(text)
        if w:
            notes.append(f"window_days: {params['window_days']} -> {w.group(1)}")
            params["window_days"] = int(w.group(1))
            consumed.append(w.span())

    for rx, field, conv, label in (
        (
            BONUS_RE,
            "late_credit_bonus_pct",
            lambda s: float(s) if "." in s else int(s),
            "late-return store credit bonus %, after the label fee",
        ),
        (APPROVAL_RE, "approval_limit_cents", _cents, "approval limit (cents, strictly above needs approval)"),
        (LABEL_RE, "label_fee_cents", _cents, "label fee (cents)"),
        (REPEAT_RE, "max_returns_90d", int, "returns in 90 days before handing to a person"),
    ):
        m = rx.search(text)
        if m:
            new = conv(m.group(1))
            notes.append(f"{field}: {params.get(field)} -> {new} ({label})")
            params[field] = new
            consumed.append(m.span())

    pos = 0
    for sent in SENTENCE_RE.split(text):
        start = text.find(sent, pos)
        end = start + len(sent)
        pos = end
        if not re.search(r"\d|%|\$", sent):
            continue
        if any(not (e <= start or s >= end) for s, e in consumed):
            continue
        notes.append(f"unparsed: {sent.strip()}")

    n = len(out["rule_sets"]) + 1
    out["rule_sets"].append(
        {"id": f"policy-v{n}", "effective_from": effective_from, "params": params, "change_text": change_text}
    )
    latest.setdefault("status", "active")
    return out, notes
