"""Durable harness state: one SQLite file at ``$WORKDIR/harness.db`` (WAL).

Everything here survives a harness restart: orders and their stage, products, the live route per
product, running versions, delivery idempotency records, the re-drive queue and seen webhook ids.

All access goes through a single worker thread, so SQLite sees one writer and the asyncio front door
never blocks on disk. Use ``await store.call(fn, *args)`` or the async helpers below.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);

CREATE TABLE IF NOT EXISTS webhook_ids(
  id TEXT PRIMARY KEY, ts INTEGER NOT NULL, body_sha256 TEXT NOT NULL, seen_at REAL NOT NULL,
  response BLOB);
CREATE INDEX IF NOT EXISTS webhook_ids_seen ON webhook_ids(seen_at);

CREATE TABLE IF NOT EXISTS orders(
  order_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, kind TEXT NOT NULL, product_id TEXT,
  client_name TEXT, request_text TEXT, virtual_now TEXT, received_at TEXT NOT NULL,
  state TEXT NOT NULL, stage TEXT, note TEXT DEFAULT '', release_json TEXT,
  response_json TEXT NOT NULL, raw_sealed BLOB NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS products(
  product_id TEXT PRIMARY KEY, client_name TEXT, sim_run_id TEXT, created_order_id TEXT,
  deadline_s INTEGER NOT NULL DEFAULT 60, created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS routes(
  product_id TEXT PRIMARY KEY, version TEXT NOT NULL, port INTEGER NOT NULL, epoch INTEGER NOT NULL,
  updated_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS versions(
  product_id TEXT NOT NULL, version TEXT NOT NULL, port INTEGER, pid INTEGER, state TEXT NOT NULL,
  release_dir TEXT NOT NULL, commit_sha TEXT, started_at TEXT, stopped_at TEXT,
  PRIMARY KEY(product_id, version));

CREATE TABLE IF NOT EXISTS deliveries(
  request_id TEXT PRIMARY KEY, product_id TEXT NOT NULL, kind TEXT, virtual_now TEXT,
  payload_sha256 TEXT, received_at TEXT NOT NULL, answered_at TEXT, latency_ms INTEGER,
  state TEXT NOT NULL, status TEXT, served_by_version TEXT, completed_by_version TEXT,
  summary TEXT, response_json TEXT, attempts INTEGER NOT NULL DEFAULT 0,
  duplicates INTEGER NOT NULL DEFAULT 0, sim_run_id TEXT, request_json TEXT);

CREATE TABLE IF NOT EXISTS redrive(
  request_id TEXT PRIMARY KEY, product_id TEXT NOT NULL, reason TEXT, attempts INTEGER NOT NULL DEFAULT 0,
  next_at REAL NOT NULL, last_error TEXT);
"""


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vdh-store")
        self._lock = threading.Lock()
        self._db = self._pool.submit(self._open).result()

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA busy_timeout=5000")
        db.executescript(SCHEMA)
        db.execute("INSERT OR IGNORE INTO meta(k, v) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
        return db

    # ------------------------------------------------------------------ plumbing ---------------
    def sync(self, fn: Callable[..., T], *args: Any) -> T:
        """Run ``fn(db, *args)`` on the store thread and wait (for non-async callers)."""
        return self._pool.submit(self._run, fn, *args).result()

    async def call(self, fn: Callable[..., T], *args: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, self._run, fn, *args)

    def _run(self, fn: Callable[..., T], *args: Any) -> T:
        return fn(self._db, *args)

    def close(self) -> None:
        self._pool.submit(self._db.close).result()
        self._pool.shutdown(wait=True)

    # ------------------------------------------------------------------ helpers ----------------
    @staticmethod
    def row(r: sqlite3.Row | None) -> dict[str, Any] | None:
        return None if r is None else dict(r)

    @staticmethod
    def tx(db: sqlite3.Connection, fn: Callable[[sqlite3.Connection], T]) -> T:
        db.execute("BEGIN IMMEDIATE")
        try:
            out = fn(db)
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")
        return out


def dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
