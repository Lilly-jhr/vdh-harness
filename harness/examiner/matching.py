"""Subset matching with a few operators, shared by the world double (fixture ``match``) and the runner.

A plain value matches by equality (ints and floats compare numerically; strings compare exactly).
A dict whose keys all start with ``$`` is an operator spec:

``$in`` (one of a list), ``$nin``, ``$ne``, ``$lt``/``$lte``/``$gt``/``$gte`` (numbers), ``$contains`` /
``$not_contains`` (substring, or every item of a list of substrings; case-insensitive), ``$regex``,
``$exists`` (bool), ``$any`` (always matches).

Any other dict is matched as a subset (recursively), and a list is matched item by item, same length.
"""

from __future__ import annotations

import re
from typing import Any

_MISSING = object()


def is_op(v: Any) -> bool:
    return isinstance(v, dict) and bool(v) and all(isinstance(k, str) and k.startswith("$") for k in v)


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int | float):
        return float(v)
    return None


def _eq(want: Any, got: Any) -> bool:
    if isinstance(want, bool) or isinstance(got, bool):
        return want is got if isinstance(want, bool) and isinstance(got, bool) else False
    a, b = _num(want), _num(got)
    if a is not None and b is not None:
        return a == b
    return want == got


def _subs(v: Any) -> list[str]:
    return [str(x) for x in v] if isinstance(v, list) else [str(v)]


def _op(spec: dict[str, Any], got: Any, path: str) -> list[str]:
    errs: list[str] = []
    for op, arg in spec.items():
        if op == "$any":
            continue
        if op == "$exists":
            if bool(arg) != (got is not _MISSING):
                errs.append(f"{path}: expected exists={arg}")
            continue
        if got is _MISSING:
            errs.append(f"{path}: missing")
            continue
        if op == "$in":
            if not any(_eq(a, got) for a in arg):
                errs.append(f"{path}: {got!r} not in {arg!r}")
        elif op == "$nin":
            if any(_eq(a, got) for a in arg):
                errs.append(f"{path}: {got!r} in {arg!r}")
        elif op == "$ne":
            if _eq(arg, got):
                errs.append(f"{path}: equals {arg!r}")
        elif op in ("$lt", "$lte", "$gt", "$gte"):
            g, a = _num(got), _num(arg)
            ok = g is not None and a is not None and {
                "$lt": g < a, "$lte": g <= a, "$gt": g > a, "$gte": g >= a}[op]
            if not ok:
                errs.append(f"{path}: {got!r} not {op[1:]} {arg!r}")
        elif op == "$contains":
            text = str(got).lower()
            for sub in _subs(arg):
                if sub.lower() not in text:
                    errs.append(f"{path}: does not contain {sub!r}")
        elif op == "$not_contains":
            text = str(got).lower()
            for sub in _subs(arg):
                if sub.lower() in text:
                    errs.append(f"{path}: contains {sub!r}")
        elif op == "$regex":
            if not re.search(str(arg), str(got)):
                errs.append(f"{path}: does not match /{arg}/")
        else:
            errs.append(f"{path}: unknown operator {op}")
    return errs


def mismatches(want: Any, got: Any, path: str = "$") -> list[str]:
    """Reasons ``got`` does not match ``want`` (empty list = match)."""
    if is_op(want):
        return _op(want, got, path)
    if got is _MISSING:
        return [f"{path}: missing"]
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return [f"{path}: expected an object, got {type(got).__name__}"]
        errs: list[str] = []
        for k, v in want.items():
            errs += mismatches(v, got.get(k, _MISSING), f"{path}.{k}")
        return errs
    if isinstance(want, list):
        if not isinstance(got, list) or len(got) != len(want):
            return [f"{path}: expected a list of {len(want)}"]
        errs = []
        for i, (w, g) in enumerate(zip(want, got, strict=True)):
            errs += mismatches(w, g, f"{path}[{i}]")
        return errs
    return [] if _eq(want, got) else [f"{path}: expected {want!r}, got {got!r}"]


def matches(want: Any, got: Any) -> bool:
    return not mismatches(want, got)


def match_args(match: dict[str, Any], args: dict[str, Any]) -> bool:
    """Fixture selection: every key of ``match`` is in ``args`` and matches. Strings compare
    case-insensitively after stripping (a world looks ids and emails up loosely)."""
    for k, want in match.items():
        if k not in args:
            if is_op(want) and want.get("$exists") is False:
                continue
            return False
        got = args[k]
        if isinstance(want, str) and isinstance(got, str):
            if want.strip().lower() != got.strip().lower():
                return False
        elif not matches(want, got):
            return False
    return True
