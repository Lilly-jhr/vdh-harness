"""Append-only, hash-chained JSONL ledger (PLAN.md D5, P0.7).

Each line is ``{...row fields..., "prev_sha256": <row_sha256 of previous line | "GENESIS">,
"row_sha256": sha256(canonical(row without row_sha256))}``.

* Appends hold an exclusive ``flock`` on ``<file>.lock`` and ``fsync`` before release, so concurrent
  writers (harness, examiner, exporters) cannot interleave or fork the chain.
* ``verify_file`` re-derives every hash. It reports edits, deletions, reordering, a truncated final
  line from a crash mid-write, and rows that no longer validate against their schema.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from harness.jsonutil import canonical, sha256_hex
from harness.ledger.models import ROW_TYPES, LedgerRow

GENESIS = "GENESIS"


def row_hash(fields_with_prev: dict[str, Any]) -> str:
    body = {k: v for k, v in fields_with_prev.items() if k != "row_sha256"}
    return sha256_hex(canonical(body))


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    lock = path.with_suffix(path.suffix + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _last_chained_row(path: Path) -> dict[str, Any] | None:
    """Last complete line that parses and carries ``row_sha256``.

    Partial lines (crash mid-write) and corrupt lines are skipped here, so new rows chain from the
    last good row. ``verify_file`` still reports them, because corruption is never repaired silently.
    Ledger files stay small (thousands of rows), so reading the whole file is fine.
    """
    if not path.exists():
        return None
    data = path.read_bytes()
    lines = data.split(b"\n")
    if not data.endswith(b"\n"):
        lines = lines[:-1]  # drop the trailing partial line
    for raw in reversed(lines):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(obj, dict) and "row_sha256" in obj:
            return obj
    return None


class Ledger:
    """Writer for the ledger directory (``<repo>/ledger`` or ``$WORKDIR/ledger``)."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for(self, row: LedgerRow | type[LedgerRow]) -> Path:
        return self.root / row.FILE

    def append(self, row: LedgerRow) -> dict[str, Any]:
        path = self.path_for(row)
        fields = row.model_dump(mode="json")
        with _locked(path):
            last = _last_chained_row(path)
            prev = last["row_sha256"] if last else GENESIS
            fields["prev_sha256"] = prev
            fields["row_sha256"] = row_hash(fields)
            line = canonical(fields) + "\n"
            with open(path, "a", encoding="utf-8") as fh:
                # if a previous writer crashed mid-line, start on a fresh line; the partial line
                # stays visible to verify_file as corruption (never silently repaired)
                if path.stat().st_size and not _ends_with_newline(path):
                    fh.write("\n")
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
        return fields

    def read(self, row_type: type[LedgerRow]) -> list[dict[str, Any]]:
        path = self.path_for(row_type)
        if not path.exists():
            return []
        out = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                try:
                    out.append(json.loads(raw))
                except json.JSONDecodeError:
                    continue  # verify_file reports it
        return out


def _ends_with_newline(path: Path) -> bool:
    with open(path, "rb") as fh:
        fh.seek(-1, os.SEEK_END)
        return fh.read(1) == b"\n"


@dataclass
class VerifyReport:
    file: str
    rows: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def verify_file(path: Path) -> VerifyReport:
    rep = VerifyReport(file=str(path))
    if not path.exists():
        return rep
    row_type = ROW_TYPES.get(path.name)
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):
        rep.problems.append("final line is truncated (no newline): a writer crashed mid-append")
    prev = GENESIS
    for n, raw in enumerate(data.decode("utf-8").split("\n"), start=1):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            rep.problems.append(f"line {n}: not valid JSON")
            continue
        rep.rows += 1
        if obj.get("prev_sha256") != prev:
            rep.problems.append(
                f"line {n}: prev_sha256 does not match the previous row (row deleted, inserted or reordered)"
            )
        if obj.get("row_sha256") != row_hash(obj):
            rep.problems.append(f"line {n}: row_sha256 mismatch (row edited after it was written)")
        if row_type is not None:
            body = {k: v for k, v in obj.items() if k not in ("prev_sha256", "row_sha256")}
            try:
                row_type.model_validate(body)
            except ValidationError as e:
                rep.problems.append(f"line {n}: schema: {e.errors()[0]['msg']}")
        prev = obj.get("row_sha256", "")
    return rep


def verify_dir(root: Path) -> list[VerifyReport]:
    root = Path(root)
    return [verify_file(p) for p in sorted(root.glob("*.jsonl"))]
