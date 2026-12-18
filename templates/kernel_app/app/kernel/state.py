"""Per-product state shared by every running version (SQLite WAL, additive schema only).

Tables:
* deliveries — request_id → first response (request-level dedupe)
* entities    — entity → claim lease and final outcome (re-sends under new request ids)
* plans      — entity → decided plan: steps, phase, approval id
* steps_done — (entity, step) → result; a resumed plan skips finished steps
* events     — event_id → response (duplicate approval.decided)
* jobs       — deliveries to retry in the background after a world outage
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries(request_id TEXT PRIMARY KEY, kind TEXT, response_json TEXT,
  version TEXT, at REAL);
CREATE TABLE IF NOT EXISTS entities(entity TEXT PRIMARY KEY, state TEXT NOT NULL, lease_until REAL,
  content_hash TEXT, outcome_json TEXT, rule_set TEXT, version TEXT, updated_at REAL);
CREATE INDEX IF NOT EXISTS entities_hash ON entities(content_hash);
CREATE TABLE IF NOT EXISTS plans(entity TEXT PRIMARY KEY, scope TEXT, plan_json TEXT NOT NULL,
  phase TEXT NOT NULL, approval_id TEXT, decided_by TEXT, updated_at REAL);
CREATE INDEX IF NOT EXISTS plans_approval ON plans(approval_id);
CREATE TABLE IF NOT EXISTS steps_done(entity TEXT NOT NULL, step TEXT NOT NULL, result_json TEXT,
  at REAL, PRIMARY KEY(entity, step));
CREATE TABLE IF NOT EXISTS events(event_id TEXT PRIMARY KEY, response_json TEXT, at REAL);
CREATE TABLE IF NOT EXISTS jobs(request_id TEXT PRIMARY KEY, request_json TEXT NOT NULL, attempts INTEGER
  NOT NULL DEFAULT 0, next_at REAL NOT NULL, last_error TEXT, done INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS extraction_cache(text_hash TEXT PRIMARY KEY, extracted_json TEXT, at REAL);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, value_json TEXT, at REAL);
"""

LEASE_S = 90.0


class State:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()

    def _one(self, sql: str, args: tuple = ()) -> dict[str, Any] | None:
        with self.lock:
            r = self.db.execute(sql, args).fetchone()
        return dict(r) if r else None

    def _exec(self, sql: str, args: tuple = ()) -> int:
        with self.lock:
            return self.db.execute(sql, args).rowcount

    # ------------------------------------------------------------------ deliveries -------------
    def delivery(self, request_id: str) -> dict | None:
        r = self._one("SELECT response_json FROM deliveries WHERE request_id=?", (request_id,))
        return json.loads(r["response_json"]) if r and r["response_json"] else None

    def save_delivery(self, request_id: str, kind: str, resp: dict, version: str) -> dict:
        """First answer wins; returns the stored answer."""
        self._exec(
            "INSERT OR IGNORE INTO deliveries(request_id, kind, response_json, version, at) VALUES(?,?,?,?,?)",
            (request_id, kind, json.dumps(resp), version, time.time()),
        )
        return self.delivery(request_id) or resp

    # ------------------------------------------------------------------ entities ----------------
    def claim_entity(self, entity: str, version: str) -> tuple[bool, dict | None]:
        """(claimed, existing row). Claimed means this worker owns the entity's decision now."""
        now = time.time()
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                r = self.db.execute("SELECT * FROM entities WHERE entity=?", (entity,)).fetchone()
                if r is None:
                    self.db.execute(
                        "INSERT INTO entities(entity, state, lease_until, version, updated_at) VALUES(?,?,?,?,?)",
                        (entity, "processing", now + LEASE_S, version, now),
                    )
                    self.db.execute("COMMIT")
                    return True, None
                row = dict(r)
                if row["state"] == "processing" and (row["lease_until"] or 0) < now:
                    self.db.execute(
                        "UPDATE entities SET lease_until=?, version=?, updated_at=? WHERE entity=?",
                        (now + LEASE_S, version, now, entity),
                    )
                    self.db.execute("COMMIT")
                    return True, row
                self.db.execute("COMMIT")
                return False, row
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def renew(self, entity: str) -> None:
        self._exec("UPDATE entities SET lease_until=? WHERE entity=?", (time.time() + LEASE_S, entity))

    def release_entity(self, entity: str) -> None:
        self._exec("UPDATE entities SET lease_until=0 WHERE entity=? AND state='processing'", (entity,))

    def finish_entity(
        self, entity: str, state: str, outcome: dict, content_hash: str | None, rule_set: str | None
    ) -> None:
        self._exec(
            "UPDATE entities SET state=?, outcome_json=?, content_hash=COALESCE(?, content_hash), "
            "rule_set=COALESCE(?, rule_set), lease_until=0, updated_at=? WHERE entity=?",
            (state, json.dumps(outcome), content_hash, rule_set, time.time(), entity),
        )

    def entity_row(self, entity: str) -> dict | None:
        return self._one("SELECT * FROM entities WHERE entity=?", (entity,))

    def entity_by_hash(self, content_hash: str, exclude: str) -> dict | None:
        return self._one(
            "SELECT * FROM entities WHERE content_hash=? AND entity<>? AND state<>'processing' "
            "ORDER BY updated_at LIMIT 1",
            (content_hash, exclude),
        )

    # ------------------------------------------------------------------ plans ------------------
    def plan(self, entity: str) -> dict | None:
        r = self._one("SELECT * FROM plans WHERE entity=?", (entity,))
        if r:
            r["plan"] = json.loads(r.pop("plan_json"))
        return r

    def plan_by_approval(self, approval_id: str) -> dict | None:
        r = self._one("SELECT * FROM plans WHERE approval_id=?", (approval_id,))
        if r:
            r["plan"] = json.loads(r.pop("plan_json"))
        return r

    def save_plan(self, entity: str, scope: str | None, plan: dict, phase: str, version: str) -> None:
        self._exec(
            "INSERT INTO plans(entity, scope, plan_json, phase, decided_by, updated_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(entity) DO NOTHING",
            (entity, scope, json.dumps(plan), phase, version, time.time()),
        )

    def set_phase(self, entity: str, phase: str, *, approval_id: str | None = None) -> None:
        self._exec(
            "UPDATE plans SET phase=?, approval_id=COALESCE(?, approval_id), updated_at=? WHERE entity=?",
            (phase, approval_id, time.time(), entity),
        )

    def transition(self, entity: str, frm: str, to: str) -> bool:
        """Atomic phase change; exactly one concurrent caller wins."""
        return (
            self._exec(
                "UPDATE plans SET phase=?, updated_at=? WHERE entity=? AND phase=?", (to, time.time(), entity, frm)
            )
            == 1
        )

    def plans_in_phase(self, phase: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT entity FROM plans WHERE phase=?", (phase,)).fetchall()
        return [p for p in (self.plan(r["entity"]) for r in rows) if p]

    def step_result(self, entity: str, step: str) -> Any:
        r = self._one("SELECT result_json FROM steps_done WHERE entity=? AND step=?", (entity, step))
        return None if r is None else json.loads(r["result_json"])

    def step_done(self, entity: str, step: str) -> bool:
        return self._one("SELECT 1 AS x FROM steps_done WHERE entity=? AND step=?", (entity, step)) is not None

    def mark_step(self, entity: str, step: str, result: Any) -> None:
        self._exec(
            "INSERT OR IGNORE INTO steps_done(entity, step, result_json, at) VALUES(?,?,?,?)",
            (entity, step, json.dumps(result, default=str), time.time()),
        )

    # ------------------------------------------------------------------ events -----------------
    def event(self, event_id: str) -> dict | None:
        r = self._one("SELECT response_json FROM events WHERE event_id=?", (event_id,))
        return json.loads(r["response_json"]) if r and r["response_json"] else None

    def claim_event(self, event_id: str) -> bool:
        return self._exec("INSERT OR IGNORE INTO events(event_id, at) VALUES(?,?)", (event_id, time.time())) == 1

    def save_event(self, event_id: str, resp: dict) -> None:
        self._exec("UPDATE events SET response_json=? WHERE event_id=?", (json.dumps(resp), event_id))

    def unclaim_event(self, event_id: str) -> None:
        self._exec("DELETE FROM events WHERE event_id=? AND response_json IS NULL", (event_id,))

    # ------------------------------------------------------------------ jobs -------------------
    def add_job(self, request: dict, error: str, delay_s: float = 2.0) -> None:
        self._exec(
            "INSERT INTO jobs(request_id, request_json, next_at, last_error) VALUES(?,?,?,?) "
            "ON CONFLICT(request_id) DO UPDATE SET done=0, last_error=excluded.last_error",
            (request["request_id"], json.dumps(request), time.time() + delay_s, error[:300]),
        )

    def due_jobs(self, limit: int = 10) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT * FROM jobs WHERE done=0 AND next_at<=? ORDER BY next_at LIMIT ?", (time.time(), limit)
            ).fetchall()
        return [dict(r) for r in rows]

    def job_failed(self, request_id: str, attempts: int, error: str) -> None:
        backoff = min(60.0, 2.0 * 2 ** min(attempts, 5))
        done = 1 if attempts >= 30 else 0
        self._exec(
            "UPDATE jobs SET attempts=?, next_at=?, last_error=?, done=? WHERE request_id=?",
            (attempts, time.time() + backoff, error[:300], done, request_id),
        )

    def job_done(self, request_id: str) -> None:
        self._exec("UPDATE jobs SET done=1 WHERE request_id=?", (request_id,))

    # ------------------------------------------------------------------ extraction cache -------
    def cached_extraction(self, text_hash: str) -> dict | None:
        r = self._one("SELECT extracted_json FROM extraction_cache WHERE text_hash=?", (text_hash,))
        return json.loads(r["extracted_json"]) if r else None

    def cache_extraction(self, text_hash: str, data: dict) -> None:
        self._exec(
            "INSERT OR IGNORE INTO extraction_cache(text_hash, extracted_json, at) VALUES(?,?,?)",
            (text_hash, json.dumps(data), time.time()),
        )

    # ------------------------------------------------------------------ domain memory ----------
    def kv_get(self, key: str) -> Any:
        r = self._one("SELECT value_json FROM kv WHERE k=?", (key,))
        return None if r is None else json.loads(r["value_json"])

    def kv_put(self, key: str, value: Any) -> None:
        self._exec(
            "INSERT INTO kv(k, value_json, at) VALUES(?,?,?) ON CONFLICT(k) DO UPDATE SET "
            "value_json=excluded.value_json, at=excluded.at",
            (key, json.dumps(value, default=str), time.time()),
        )

    def kv_list(self, prefix: str) -> list[tuple[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT k, value_json FROM kv WHERE k LIKE ? ORDER BY k", (prefix.replace("%", "") + "%",)
            ).fetchall()
        return [(r["k"], json.loads(r["value_json"])) for r in rows]
