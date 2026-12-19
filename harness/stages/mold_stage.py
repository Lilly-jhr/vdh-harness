"""Stage ``mold``: turn an order's evidence into a validated mold (+ MOLD.md and params.json).

Inputs (from the order dir): the request text, ``view.json`` (people, brief, delivery kinds),
``tools.json`` (tool schemas), ``policy_pages.json``, ``probes.jsonl`` (practice reads), and the
discovery conversation (``conversations/<product>/<order>.jsonl``).

The mold writer (routing stage ``mold``; Claude Code locally) works in a scratch dir that holds only
those inputs, the mold JSON schema and the guide below, and writes ``mold/mold.json``. The harness then
validates it with ``harness.mold.models.Mold``, checks that every quoted conversation source really
appears in the logged conversation, and sends the errors back for a repair round (at most 3 rounds).
"""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from harness.mold.models import Mold
from harness.mold.params import ParamsError, build_params

log = logging.getLogger("vdh.stages.mold")
REPO_ROOT = Path(__file__).resolve().parents[2]

GUIDE = """# Write the mold for this order

You are the analyst of a software factory. A client ordered an app (see `inputs/request.txt`). The
factory has already read the world (`inputs/view.json`: the brief, the people, the delivery kinds;
`inputs/tools.json`: every tool with its input schema; `inputs/policy_pages.json`: written policy;
`inputs/samples.jsonl`: real responses from the practice copy of the services) and interviewed the
client's people (`inputs/conversation.jsonl`: every question and answer, in order).

Write `mold/mold.json`: ONE JSON object valid against `schema/mold.schema.json` (schema `vdh.mold/1`).
It is the single source the app is built from and the checks are written from, so:

1. Rules. One rule per distinct requirement the client's people or written policy state (written
   policy rules keep their ids, e.g. R1..R12; requirements learned only from people get ids like
   P1, P2...). `text` states the rule precisely in the client's own terms. Put every number in
   `params` with a machine value (money as integer cents with type "cents", percentages as numbers
   with type "percent", day counts with type "days", and `inclusive` for every boundary). Give each
   rule `boundaries` (what happens exactly at and just past each threshold) and `examples` where the
   brief or people gave them. `precedence`: lower runs first (safety / hand-to-person and
   identification rules before money rules).
   Each rule's `text` must also say what the APP does, as an action: which tool it calls, or that it
   only offers/asks and waits. Where a rule allows alternatives ("credit or an exchange", "replacement
   first, otherwise refund"), state who chooses and what the app does first: when the customer
   chooses, the app OFFERS the options in a reply and moves no money until the customer answers;
   when the business chooses, say which one the app picks. If the sources do not say, set a `default`.
2. Provenance. Every rule, service, delivery kind, approval/escalation/reply section and decision
   has `source` entries: kind "conversation" with `ref` = the turn number (`turn` field) and
   `persona`; kind "request" for request.txt; kind "brief" for written policy pages and the brief;
   "view" for view.json; "tool_schema" for tools.json; "practice_probe" for samples. (No other kinds.) `quote` must be
   copied EXACTLY (verbatim substring) from that record. Never invent a quote.
3. Defaults. Where nobody answered and you had to decide, set `default` on that item with the
   decision's `reason`, `alternatives`, `confirm_question` and `confirm_with` (persona id), and list
   it in `defaults[]` too. Prefer the safe choice (hand to a person, no money) for anything unclear.
4. Services: every tool from tools.json the app may need: `mutating` (true if it changes something),
   `money` (true if it moves money), `idempotency_param` (the input property name for the key, if any),
   `input_schema` copied, a `sample_response` from samples.jsonl when one exists, and the money units
   in `purpose` (cents or dollars, from the schema/description/samples).
5. Deliveries: every delivery kind the brief/view names (customer messages, approval decisions,
   schedule.<name>, notifications) with its payload fields and `handler` "domain:decide" (approval
   decisions: "kernel:approvals").
6. `approvals` (limit in cents, inclusive_at_limit, channel without '#', request_tool, decision_kind),
   `escalation` (status for hand-to-person, trigger rule ids), `replies` (style, signature, cite rules),
   `guards` (money_tools, cap kind), `extraction.fields` (what must be read from customer text, as
   enums/bools with `evidence_required` for safety flags), `success` metrics, `personas`.
7. `product`: use the product_id, client_name and version given in `inputs/order.json`; `orders` from
   it too. `rule_sets`: one rule set "rules-v1" with `effective_from` null unless the order is a change.

Client memory. If `inputs/prior_conversation.jsonl` exists, it is this client's earlier interview, from an
earlier order (each line's `order_id` names it; its `turn` numbers are that order's). The current
conversation comes first. Where a question got no usable answer now (a persona replied with a generic
line such as "Ask me about ..." or "What would you like to know?") and the earlier interview answered
it, use the earlier answer instead of a default: cite it as kind "conversation", `ref`
"<that order_id>.jsonl#t<turn>", its `persona` and a verbatim `quote`, and record in `decisions[]` that
the fact comes from the client's earlier interview. Never let an earlier answer override a current one.

Work carefully and completely: rules missed here will be missed by the app. When done, run
`python3 check_mold.py` (it validates your file and prints errors) and fix every error. Finish when it
prints OK.
"""

CHECKER = """import json, sys
sys.path.insert(0, %r)
from harness.mold.models import Mold
try:
    m = Mold.model_validate(json.load(open("mold/mold.json")))
except Exception as e:
    print("ERRORS:\\n" + str(e)[:6000]); sys.exit(1)
print("OK", len(m.active_rule_ids()), "rules")
"""


@dataclass
class MoldResult:
    mold: Mold | None
    path: Path | None
    rounds: int
    errors: list[str] = field(default_factory=list)
    runs: list[dict[str, Any]] = field(default_factory=list)


Runner = Callable[..., Awaitable[dict[str, Any]]]


def prepare_workspace(
    ws: Path,
    *,
    order: dict[str, Any],
    order_dir: Path,
    conversation: Path,
    request_text: str,
    prior_conversations: list[Path] | None = None,
) -> None:
    if ws.exists():
        shutil.rmtree(ws)
    (ws / "inputs").mkdir(parents=True)
    (ws / "mold").mkdir()
    (ws / "schema").mkdir()
    (ws / "inputs" / "request.txt").write_text(request_text or "", encoding="utf-8")
    (ws / "inputs" / "order.json").write_text(json.dumps(order, indent=1, default=str), encoding="utf-8")
    for name in ("view.json", "tools.json", "policy_pages.json"):
        src = order_dir / name
        (ws / "inputs" / name).write_text(
            src.read_text(encoding="utf-8") if src.is_file() else "null", encoding="utf-8"
        )
    probes = order_dir / "probes.jsonl"
    (ws / "inputs" / "samples.jsonl").write_text(
        probes.read_text(encoding="utf-8") if probes.is_file() else "", encoding="utf-8"
    )
    turns = []
    if conversation.is_file():
        for i, line in enumerate(conversation.read_text(encoding="utf-8").splitlines(), 1):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            rec.setdefault("turn", i)
            turns.append(rec)
    (ws / "inputs" / "conversation.jsonl").write_text("".join(json.dumps(t) + "\n" for t in turns), encoding="utf-8")
    prior = [t for p in prior_conversations or [] for t in _turns(p, order_id=p.stem)]
    if prior:
        (ws / "inputs" / "prior_conversation.jsonl").write_text(
            "".join(json.dumps(t) + "\n" for t in prior), encoding="utf-8"
        )
    shutil.copy(REPO_ROOT / "schemas" / "mold.schema.json", ws / "schema" / "mold.schema.json")
    (ws / "GUIDE.md").write_text(GUIDE, encoding="utf-8")
    (ws / "check_mold.py").write_text(CHECKER % str(REPO_ROOT), encoding="utf-8")


def _turns(path: Path, *, order_id: str) -> list[dict[str, Any]]:
    out = []
    if path.is_file():
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            rec.setdefault("turn", i)
            rec["order_id"] = order_id
            out.append(rec)
    return out


def _unescaped(text: str) -> str:
    """JSON records as their text: ``\\u20ac`` back to the euro sign, so verbatim quotes with non-ASCII match."""
    out = []
    for line in text.splitlines():
        try:
            out.append(json.dumps(json.loads(line), ensure_ascii=False))
        except ValueError:
            out.append(line)
    return "\n".join(out)


def provenance_errors(mold: Mold, conversation_text: str, other_text: str) -> list[str]:
    """Quotes that are not verbatim in the record they cite."""
    norm = " ".join(_unescaped(conversation_text).split()).lower()
    other = " ".join((other_text + "\n" + _unescaped(other_text)).split()).lower()
    errs = []
    for src in mold._all_sources():
        q = " ".join(src.quote.split()).lower()
        hay = norm if src.kind == "conversation" else other
        if q and q not in hay:
            errs.append(f"source quote not found verbatim in the {src.kind} record ({src.ref}): {src.quote[:120]!r}")
    return errs


def check(ws: Path) -> tuple[Mold | None, list[str]]:
    p = ws / "mold" / "mold.json"
    if not p.is_file():
        return None, ["mold/mold.json was not written"]
    try:
        mold = Mold.model_validate(json.loads(p.read_text(encoding="utf-8")))
    except (ValidationError, ValueError) as e:
        return None, [str(e)[:6000]]
    conv = (ws / "inputs" / "conversation.jsonl").read_text(encoding="utf-8")
    prior = ws / "inputs" / "prior_conversation.jsonl"
    if prior.is_file():
        conv += prior.read_text(encoding="utf-8")
    other = "".join(
        (ws / "inputs" / n).read_text(encoding="utf-8")
        for n in ("request.txt", "view.json", "tools.json", "policy_pages.json", "samples.jsonl")
    )
    errs = provenance_errors(mold, conv, other)
    try:
        build_params(mold)
    except ParamsError as e:
        errs.append(str(e))
    return mold, errs


async def run_mold_stage(
    ws: Path, runner: Runner, *, model: str, max_rounds: int = 3, max_turns: int = 60, timeout_s: float = 1500
) -> MoldResult:
    res = MoldResult(mold=None, path=None, rounds=0)
    prompt = "Read GUIDE.md and do what it says. Write mold/mold.json and make `python3 check_mold.py` print OK."
    for rnd in range(1, max_rounds + 1):
        res.rounds = rnd
        run = await runner(ws, prompt, model=model, max_turns=max_turns, timeout_s=timeout_s, purpose=f"mold r{rnd}")
        res.runs.append(run)
        mold, errs = check(ws)
        res.errors = errs
        if mold is not None and not errs:
            res.mold, res.path = mold, ws / "mold" / "mold.json"
            return res
        log.warning("mold round %d: %d error(s)", rnd, len(errs))
        prompt = (
            "mold/mold.json has these problems. Fix all of them, keep everything else, and run "
            "`python3 check_mold.py` until it prints OK:\n\n" + "\n".join(f"- {e}" for e in errs)[:8000]
        )
    if mold is not None and all("source quote not found" in e for e in errs):
        res.mold, res.path = mold, ws / "mold" / "mold.json"  # usable; provenance gaps are reported, not fatal
    return res


def render_mold_md(mold: Mold) -> str:
    """Human-readable mold: rules with their sources, and every default marked with its reason."""
    out = [
        f"# Mold: {mold.product.name} ({mold.product.product_id}) v{mold.product.version}",
        "",
        f"Client: {mold.product.client_name}",
        "",
    ]
    if mold.success:
        out += ["## Success", *[f"- {m.metric}: {m.target}" for m in mold.success], ""]
    for rs in mold.rule_sets:
        eff = rs.effective_from.isoformat() if rs.effective_from else "the start"
        out += [f"## Rule set {rs.id} (effective from {eff})", ""]
        for r in sorted(rs.rules, key=lambda r: (r.precedence, r.id)):
            out.append(f"### {r.id} {r.title}{'  _(default)_' if r.default else ''}")
            out.append(r.text)
            if r.params:
                out.append(
                    "Params: "
                    + ", ".join(f"`{k}`={v.value}{' ' + v.unit if v.unit else ''}" for k, v in r.params.items())
                )
            for s in r.source:
                who = f" ({s.persona})" if s.persona else ""
                out.append(f'> {s.kind} {s.ref}{who}: "{s.quote}"')
            if r.default:
                out.append(
                    f"**Default:** {r.default.reason} Confirm with {r.default.confirm_with or 'the client'}: "
                    f"{r.default.confirm_question or ''}"
                )
            out.append("")
    if mold.defaults:
        out += ["## Defaults (decided by the factory; to confirm with the client)", ""]
        for d in mold.defaults:
            out.append(
                f"- **{d.id}** ({d.topic}): {d.decision}. Why: {d.reason}"
                + (f" Confirm with {d.confirm_with}." if d.confirm_with else "")
            )
        out.append("")
    if mold.decisions:
        out += ["## Decisions", *[f"- **{d.id}**: {d.decision}. Why: {d.reason}" for d in mold.decisions], ""]
    if mold.open_questions:
        out += ["## Open questions", *[f"- {q.topic}: {q.why_unresolved}" for q in mold.open_questions], ""]
    return "\n".join(out) + "\n"
