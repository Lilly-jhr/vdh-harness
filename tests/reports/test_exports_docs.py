import hashlib
import json
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from harness.jsonutil import new_id, utcnow
from harness.ledger.models import ModelCall, RoutingChange
from harness.ledger.stages import stage_run
from harness.ledger.writer import Ledger
from harness.reports.docs import releases_md, results_md
from harness.reports.exports import export_deliveries
from harness.store import SCHEMA

RUN = "01aaaaaa-0000-7000-8000-000000000001"


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "harness.db"
    c = sqlite3.connect(p)
    c.executescript(SCHEMA)
    c.execute("INSERT INTO products VALUES('acme-1','Acme',?,?,60,'2026-12-16T09:00:00Z')", (RUN, f"{RUN}__o1"))
    for ver, start in (("1.0.0", "2026-12-16T09:05:00Z"), ("1.1.0", "2026-12-16T09:20:00Z")):
        c.execute("INSERT INTO versions VALUES('acme-1',?,1,1,'running','/r',NULL,?,NULL)", (ver, start))
    for oid, kind, ver in ((f"{RUN}__o1", "new_product", "1.0.0"), (f"{RUN}__c1", "change", "1.1.0")):
        rel = json.dumps({"commit_sha": "b" * 40, "product_id": "acme-1", "version": ver})
        c.execute(
            "INSERT INTO orders(order_id, run_id, kind, product_id, received_at, state, response_json, "
            "raw_sealed, updated_at, release_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (oid, RUN, kind, "acme-1", "2026-12-16T09:00:00Z", "live", "{}", b"x", "t", rel),
        )
    rows = [
        (
            "acme-1|TK-1",
            "ticket.created",
            "2026-12-16T09:10:00Z",
            "2026-12-16T09:10:02Z",
            2000,
            "handled",
            "1.0.0",
            None,
            0,
        ),
        (
            "acme-1|TK-2",
            "ticket.created",
            "2026-12-16T09:11:00Z",
            "2026-12-16T09:11:05Z",
            5000,
            "deferred",
            "1.0.0",
            "1.1.0",
            1,
        ),
        (
            "acme-1|wh:msg_evt_1",
            "approval.decided",
            "2026-12-16T09:12:00Z",
            "2026-12-16T09:12:00Z",
            30,
            "handled",
            "1.1.0",
            None,
            0,
        ),
    ]
    for rid, kind, rec, ans, lat, st, sv, cv, dup in rows:
        c.execute(
            "INSERT INTO deliveries(request_id, product_id, kind, virtual_now, received_at, answered_at, latency_ms,"
            " state, status, served_by_version, completed_by_version, summary, attempts, duplicates, sim_run_id)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, "acme-1", kind, "2026-12-14T10:00:00Z", rec, ans, lat, "final", st, sv, cv, "s|x", 1, dup, RUN),
        )
    c.execute(
        "INSERT INTO deliveries(request_id, product_id, received_at, state, sim_run_id) "
        "VALUES('other|X','other','2026-12-16T09:00:00Z','final','other-run')"
    )
    c.commit()
    c.close()
    log = tmp_path / "relay_items.jsonl"
    items = [
        {
            "at": "2026-12-16T09:10:03Z",
            "reply_status": "accepted",
            "total_s": 3.5,
            "item": {
                "run_id": RUN,
                "kind": "call",
                "tool": "deliver",
                "sent_at": "2026-12-16T09:09:59Z",
                "deadline": "2026-12-16T09:11:59Z",
                "args": {"request_id": "TK-1"},
            },
        },
        {
            "at": "2026-12-16T09:12:01Z",
            "reply_status": "expired",
            "total_s": 11.0,
            "item": {"run_id": RUN, "kind": "webhook", "webhook_id": "msg_evt_1", "sent_at": "2026-12-16T09:11:50Z"},
        },
        {
            "at": "2026-12-16T09:12:02Z",
            "reply_status": "accepted",
            "total_s": 1.0,
            "item": {"run_id": "another", "kind": "call", "tool": "deliver", "args": {"request_id": "TK-1"}},
        },
    ]
    log.write_text("".join(json.dumps(i) + "\n" for i in items))
    return p, log


def test_export_deliveries_joins_relay_and_is_deterministic(db, tmp_path):
    p, log = db
    before = hashlib.sha256(p.read_bytes()).hexdigest()
    out = export_deliveries(RUN, db_path=p, relay_log=log, out_dir=tmp_path / "deliveries")
    rows = [json.loads(x) for x in out.read_text().splitlines()]
    assert [r["sim_request_id"] for r in rows] == ["TK-1", "TK-2", "wh:msg_evt_1"]
    assert rows[0]["relay_total_s"] == 3.5 and rows[0]["relay_items"] == 1 and rows[0]["latency_ms"] == 2000
    assert rows[1]["relay_items"] == 0 and rows[1]["completed_by_version"] == "1.1.0" and rows[1]["duplicate"]
    assert rows[2]["relay_reply_status"] == "expired"
    md = (tmp_path / "deliveries" / f"{RUN}.md").read_text()
    assert "| deliveries | 3 |" in md and "relay replies matched / expired | 2 / 1" in md
    first = out.read_bytes()
    export_deliveries(RUN, db_path=p, relay_log=log, out_dir=tmp_path / "deliveries")
    assert out.read_bytes() == first
    assert hashlib.sha256(p.read_bytes()).hexdigest() == before  # read-only
    with pytest.raises(LookupError):
        export_deliveries("nope", db_path=p, relay_log=log, out_dir=tmp_path / "deliveries")


def test_releases_from_db_and_ledger(db, tmp_path):
    p, _ = db
    led = tmp_path / "ledger"
    md = releases_md(ledger_root=led, db_path=p, harness_repo_url="https://github.com/o/h")
    assert "<!-- fig:release.acme-1.1.0.0 -->" in md and "<!-- fig:release.acme-1.1.1.0 -->" in md
    assert f"https://github.com/o/h/commit/{'b' * 40}" in md and f"`{RUN}__c1`" in md
    import asyncio

    async def deploy():
        async with stage_run(
            "deploy",
            harness_run_id="hr",
            product_id="acme-2",
            product_version="1.0.0",
            sim_run_id=RUN,
            order_id="o2",
            ledger=led,
        ) as sr:
            sr.commit_sha = "c" * 40
            sr.artifacts.append("repo:https://github.com/acme/acme-2")

    asyncio.run(deploy())
    md = releases_md(ledger_root=led, db_path=p)
    assert f"[`cccccccccc`](https://github.com/acme/acme-2/commit/{'c' * 40})" in md
    assert releases_md(ledger_root=led, db_path=p, products=["acme-2"]).count("fig:release.") == 1


async def test_results_md_figures_from_ledger(tmp_path, db):
    p, log = db
    led = tmp_path / "ledger"
    dd = tmp_path / "deliveries"
    export_deliveries(RUN, db_path=p, relay_log=log, out_dir=dd)
    async with stage_run(
        "implement",
        harness_run_id="hr",
        order_id="c1",
        order_kind="change",
        product_id="acme-1",
        product_version="1.1.0",
        ledger=led,
    ) as sr:
        sr.record(
            ModelCall(
                call_id=new_id("mc"),
                scope="build",
                stage_run_id=sr.stage_run_id,
                harness="claude_code",
                provider="claude_code_cli",
                model="sonnet",
                base_url_kind="claude_code_cli",
                started_at=utcnow(),
                latency_ms=1,
                ok=True,
                tokens_in=1,
                tokens_out=2,
                tokens_cache_read=0,
                tokens_cache_write=0,
                cost_usd=Decimal("0.25"),
                cost_basis="subscription_notional",
            )
        )
    Ledger(led).append(
        ModelCall(
            call_id=new_id("mc"),
            scope="runtime",
            delivery_request_id="acme-1|TK-1",
            harness="direct",
            provider="free_openai_compat",
            model="m",
            base_url_kind="openai_compat",
            started_at=utcnow(),
            latency_ms=1,
            ok=True,
            tokens_in=5,
            tokens_out=5,
            cost_usd=Decimal("0.03"),
            cost_basis="gateway_reported",
        )
    )
    Ledger(led).append(
        RoutingChange(
            change_id="rc_1",
            at=utcnow(),
            from_version=1,
            to_version=2,
            route="runtime.extract",
            before={"model": "a"},
            after={"model": "b"},
            reason="cheaper model with equal accuracy",
            trigger="experiment",
            measured_effect="-40% cost",
        )
    )
    md = results_md(ledger_root=led, deliveries_dir=dd)
    assert "<!-- fig:stage.acme-1.implement -->" in md and "$0.250000" in md
    assert "<!-- fig:order.c1 --> `c1` | change" in md
    assert f"<!-- fig:delivery.{RUN} -->" in md and "| 3 | 1 | $0.030000 | $0.010000 |" in md
    assert "<!-- fig:routing.rc_1 -->" in md and "-40% cost" in md
    assert results_md(ledger_root=led, deliveries_dir=dd) == md  # deterministic


REAL_DB = Path.home() / ".vdh" / "work" / "harness.db"
HALDEN = {
    "01a27e3f-e186-72e5-a919-bfc2d9eca9c2": ("halden-trail-3znapw", 71),
    "01a27ed9-ab21-73a0-bed8-549c4318d953": ("halden-trail-2vem47", 72),
    "01a27fa2-461a-76b0-b395-39307bf8e1e5": ("halden-trail-3aaw2w", 72),
}


@pytest.mark.skipif(not REAL_DB.is_file(), reason="no local harness.db with the Halden runs")
def test_real_halden_runs_export(tmp_path):
    before = REAL_DB.stat().st_mtime_ns
    for run, (pid, n) in HALDEN.items():
        try:
            out = export_deliveries(
                run, db_path=REAL_DB, relay_log=REAL_DB.parent / "logs" / "relay_items.jsonl", out_dir=tmp_path
            )
        except LookupError:
            pytest.skip("Halden runs not in this harness.db")
        rows = [json.loads(x) for x in out.read_text().splitlines()]
        assert len(rows) == n and {r["product_id"] for r in rows} == {pid}
        assert all(r["status"] in ("handled", "deferred") for r in rows)
    md = releases_md(ledger_root=tmp_path / "ledger", db_path=REAL_DB, products=["halden-trail"])
    assert md.count("fig:release.halden-trail") == 6
    assert REAL_DB.stat().st_mtime_ns == before


def test_releases_link_product_repo_and_take_commit_from_ledger(db, tmp_path):
    """A change release has no release record in harness.db: its commit comes from the ledger (change.fast
    row, or the last gate record that let the version out), and every row of the product links to the
    product's own repo, not the harness repo."""
    import asyncio

    from harness.ledger.models import GateSummary

    p, _ = db
    c = sqlite3.connect(p)
    c.execute("INSERT INTO products VALUES('acme-3','Acme',?,?,60,'2026-12-16T10:00:00Z')", (RUN, f"{RUN}__o3"))
    for ver, start in (
        ("1.0.0", "2026-12-16T10:05:00Z"),
        ("1.1.0", "2026-12-16T10:20:00Z"),
        ("1.2.0", "2026-12-16T10:40:00Z"),
    ):
        c.execute("INSERT INTO versions VALUES('acme-3',?,1,1,'running','/r',NULL,?,NULL)", (ver, start))
    rel = json.dumps(
        {"commit_sha": "d" * 40, "product_id": "acme-3", "version": "1.0.0", "repo_url": "https://github.com/f/acme-3"}
    )
    c.execute(
        "INSERT INTO orders(order_id, run_id, kind, product_id, received_at, state, response_json, "
        "raw_sealed, updated_at, release_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (f"{RUN}__o3", RUN, "new_product", "acme-3", "2026-12-16T10:00:00Z", "live", "{}", b"x", "t", rel),
    )
    c.commit()
    c.close()
    led = tmp_path / "ledger3"

    async def change_fast():
        async with stage_run(
            "change",
            harness_run_id="hr",
            product_id="acme-3",
            product_version="1.1.0",
            sim_run_id=RUN,
            order_id="c3",
            ledger=led,
        ) as sr:
            sr.commit_sha = "1" * 40
            sr.note = "step change.fast"

    asyncio.run(change_fast())
    L = Ledger(led)
    for sha, verdict in (("e" * 40, "release_degraded"), ("f" * 40, "reject")):
        L.append(
            GateSummary(
                gate_id=new_id("g"),
                stage_run_id="s",
                product_id="acme-3",
                version="1.2.0",
                commit_sha=sha,
                verdict=verdict,
                rules_total=1,
                rules_covered=1,
                checks_total=1,
                checks_passed=1,
                money_checks_k=1,
                record_path="x",
            )
        )
    md = releases_md(ledger_root=led, db_path=p, harness_repo_url="https://github.com/o/h", products=["acme-3"])
    for sha in ("d" * 40, "1" * 40, "e" * 40):
        assert f"https://github.com/f/acme-3/commit/{sha}" in md
    assert "f" * 40 not in md and "github.com/o/h" not in md


def test_releases_provenance_traces_each_commit_to_its_stage_run_issue_and_route(db, tmp_path):
    """The provenance table names, for each release commit in a product repo, the stage run that made it, its
    issue, its route and the harness run; an operator hand-fix release row counts too."""
    import asyncio

    p, _ = db
    c = sqlite3.connect(p)
    c.execute("INSERT INTO products VALUES('acme-4','Acme',?,?,60,'2026-12-16T10:00:00Z')", (RUN, f"{RUN}__o4"))
    for ver, start in (("1.0.0", "2026-12-16T10:05:00Z"), ("1.0.1", "2026-12-16T10:30:00Z")):
        c.execute("INSERT INTO versions VALUES('acme-4',?,1,1,'running','/r',NULL,?,NULL)", (ver, start))
    rel = json.dumps(
        {"commit_sha": "a" * 40, "product_id": "acme-4", "version": "1.0.0", "repo_url": "https://github.com/f/acme-4"}
    )
    c.execute(
        "INSERT INTO orders(order_id, run_id, kind, product_id, received_at, state, response_json, "
        "raw_sealed, updated_at, release_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (f"{RUN}__o4", RUN, "new_product", "acme-4", "2026-12-16T10:00:00Z", "live", "{}", b"x", "t", rel),
    )
    c.commit()
    c.close()
    led = tmp_path / "ledger4"

    async def rows():
        async with stage_run(
            "implement",
            harness_run_id="hr-1",
            product_id="acme-4",
            product_version="1.0.0",
            sim_run_id=RUN,
            order_id=f"{RUN}__o4",
            harness="claude_code",
            provider="claude_code_cli",
            model="opus",
            ledger=led,
            stage_run_id="sr_build",
        ) as sr:
            sr.commit_sha, sr.issue_ref = "a" * 40, "#1"
        async with stage_run(
            "doctor",
            harness_run_id="hr-2",
            product_id="acme-4",
            product_version="1.0.1",
            sim_run_id=RUN,
            ledger=led,
            stage_run_id="sr_hand",
        ) as sr:
            sr.commit_sha, sr.issue_ref, sr.note = "b" * 40, "#3", "operator hand fix 1.0.0 -> 1.0.1"

    asyncio.run(rows())
    md = releases_md(ledger_root=led, db_path=p, products=["acme-4"])
    prov = md.split("## Provenance of each release commit", 1)[1]
    assert f"| `acme-4` | 1.0.0 | `{'a' * 40}` | #1 | `sr_build` | implement" in prov
    assert "claude_code / claude_code_cli / opus | `hr-1`" in prov
    assert f"| `acme-4` | 1.0.1 | `{'b' * 40}` | #3 | `sr_hand` | doctor" in prov
    assert f"https://github.com/f/acme-4/commit/{'b' * 40}" in md  # the main table takes the hand-fix commit too


def test_results_split_spend_by_cost_basis(tmp_path):
    """Provider-reported cash, price-table estimates, subscription-notional figures and unknown costs are kept
    in separate columns, per order (build calls) and per live app (runtime calls)."""
    import asyncio

    led = tmp_path / "ledger5"

    async def row():
        async with stage_run("implement", harness_run_id="hr", order_id="o-5", ledger=led, stage_run_id="sr5"):
            pass

    asyncio.run(row())
    L = Ledger(led)

    def call(scope, basis, cost, **kw):
        L.append(
            ModelCall(
                call_id=new_id("mc"),
                scope=scope,
                harness="direct",
                provider="p",
                model="m",
                base_url_kind="openai_compat",
                started_at=utcnow(),
                latency_ms=1,
                ok=True,
                tokens_in=1,
                tokens_out=1,
                tokens_cache_read=0,
                tokens_cache_write=0,
                cost_usd=None if cost is None else Decimal(cost),
                cost_basis=basis,
                **kw,
            )
        )

    call("build", "subscription_notional", "2.5", stage_run_id="sr5")
    call("build", "price_table", "0.25", stage_run_id="sr5", price_ref="prices.yaml#m@test")
    call("build", "unknown", None, stage_run_id="sr5")
    call("runtime", "gateway_reported", "0.001", product_id="app-5", delivery_request_id="app-5|T-1")
    md = results_md(ledger_root=led, deliveries_dir=tmp_path / "none")
    sec = md.split("## Spend by cost basis", 1)[1].split("\n## ", 1)[0]
    assert "order `o-5` | 3 | $0.000000 | $0.250000 | $2.500000 | 0 calls | 1 |" in sec
    assert "live app `app-5` | 1 | $0.001000 | $0.000000 | $0.000000 | 0 calls | 0 |" in sec
