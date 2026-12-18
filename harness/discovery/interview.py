"""Discovery interviews over ``ask_person`` (PLAN.md D3).

What is asked:
  * each person's suggested questions and one opening question;
  * one question per written rule in the policy page ("R3 Defects. ..."), routed to the person whose
    area it is (role words, then the topics people say they cover: "Ask me about approvals, fees...");
  * gap questions for cases the written rules leave open (a rejected approval, who receives a gift's
    credit, part of a kit kept, damaged on arrival vs defective in use, no replacement in stock, ...),
    asked only when the policy mentions the subject.

How it adapts:
  * a non-answer, or the same answer as before, is a strike. Two strikes in a row on general questions
    drop that person's remaining general questions only: the simulated people fall back on a canned line
    for questions outside their script, yet still hold facts for specific ones (run 01a27ed9 stopped at 20
    of 38 planned questions and never asked a gap question). Three strikes in a row on rule/gap
    questions and that person is done;
  * a rule or gap question that got a non-answer moves to the colleague whose area fits best. So does
    one answered with a different rule, or with something a colleague already said: that person does
    not own it (run 01a27ed9 never confirmed final sale, gifts or kits that way). A question keeps
    moving until everyone has been asked it;
  * at most one follow-up per person, on a stated number, never on error codes or on a follow-up;
  * at most 2 interviews at once, one question at a time per person, within a shared budget.
Every Q/A is appended to the conversation log as JSONL.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

from harness.jsonutil import iso, utcnow
from harness.world.client import WorldClient, WorldError

log = logging.getLogger("vdh.discovery")

DISCOVERY_BUDGET = 50  # of 60 per order (a change order has its own budget)
MAX_PARALLEL = 2

OPENING = (
    "List every rule, number and exception you apply in your area that the software must follow, "
    "including anything a new hire usually gets wrong. Give exact amounts, limits and day counts."
)

# role words -> topic words that person is likely to own
ROLE_TOPICS: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (
        ("head", "owner", "director", "manager", "operations"),
        (
            "person",
            "hand",
            "escalat",
            "injur",
            "safety",
            "legal",
            "dispute",
            "success",
            "exception",
            "status",
            "returns by the same",
        ),
    ),
    (
        ("finance", "approv", "account"),
        (
            "refund",
            "credit",
            "approval",
            "approve",
            "limit",
            "fee",
            "cap",
            "paid",
            "amount",
            "price",
            "deduct",
            "%",
            "$",
            "bonus",
            "kit",
            "money",
            "twice",
            "repeat",
        ),
    ),
    (
        ("support", "agent", "desk", "service"),
        (
            "return",
            "window",
            "day",
            "defect",
            "replacement",
            "final",
            "gift",
            "identif",
            "order number",
            "email",
            "reply",
            "parts",
            "item",
            "unused",
            "exchange",
            "damaged",
            "label",
            "shipping",
        ),
    ),
    (
        ("it", "engineer", "system", "tech", "integration"),
        ("system", "error", "retry", "webhook", "idempot", "outage", "duplicate", "test mode", "time zone", "event"),
    ),
]

# role words -> general questions, asked after the rule questions (they still surfaced facts in practice)
CHECKLIST: list[tuple[tuple[str, ...], list[str]]] = [
    (
        ("head", "owner", "director", "manager", "operations"),
        [
            "How do you measure success, and which cases must always come to your team instead of being handled "
            "automatically? Please list every trigger.",
            "Are any rule changes coming soon, or exceptions you allow that are not written in the policy?",
        ],
    ),
    (
        ("finance", "approv", "account"),
        [
            "How should amounts be calculated and rounded (tax, fees, deductions, caps on what was paid, the "
            "order of deductions)? Please walk me through one worked example.",
        ],
    ),
    (
        ("support", "agent", "desk", "service"),
        [
            "How should replies to customers look: tone, length, what they must cite, a signature?",
            "What should happen with gifts, kits or bundles, final-sale items, items returned with missing "
            "parts, and customers with many recent returns?",
        ],
    ),
    (
        ("it", "engineer", "system", "tech", "integration"),
        [
            "Which quirks of the help desk, payments and chat systems should the software know about: "
            "errors, outages, retries, duplicate events, idempotency keys, units of money?",
            "Which events or webhooks will the software receive (approvals, settlements, schedules), with what "
            "fields, and can they arrive twice or out of order?",
            "Is everything in test mode, and are there any limits on access or on which tools the software may use?",
        ],
    ),
]

# (policy words that make the gap relevant, owner role words, question)
GAPS: list[tuple[tuple[str, ...], tuple[str, ...], str]] = [
    (
        ("approval",),
        ("finance",),
        "If a refund above the approval limit is rejected, what should happen next: what do we tell the "
        "customer, do we offer anything instead (credit, exchange), and which status should the ticket end in?",
    ),
    (
        ("gift",),
        ("support",),
        "For a returned gift, who receives the store credit: the person who bought it or the person returning "
        "it? Are the label fee and the other deductions the same as for a normal return?",
    ),
    (
        ("kit",),
        ("finance",),
        "When a customer returns one part of a kit and keeps the rest, how is the amount worked out? Please "
        "give one example with numbers, including the label fee.",
    ),
    (
        ("defect", "damaged"),
        ("support",),
        "How do we tell 'damaged on arrival' from 'defective in normal use' (for example bent, cracked, a hole, "
        "a split sole), and what does each get: replacement, refund, free label, shipping refunded?",
    ),
    (
        ("replacement",),
        ("support",),
        "If a replacement is out of stock or the customer does not want one, what happens: refund or credit, "
        "and does the original shipping fee come back too?",
    ),
    (
        ("refund",),
        ("finance",),
        "A few refunds went out twice this month. What must the software check before paying a refund, and "
        "can one return ever be paid in several parts or to a different card?",
    ),
    (
        ("day", "window"),
        ("support",),
        "Which date and time zone decide the day count: delivery date, order date or when the customer wrote? "
        "If a customer writes late in the evening, which day is it?",
    ),
    (
        ("person", "hand"),
        ("head", "operations"),
        "For each outcome (refund, credit offer, decline, waiting for the customer, handed to your team), "
        "which ticket status should it end in, and should the customer always get a reply?",
    ),
    (
        ("final sale",),
        ("support",),
        "A final-sale item that turns out defective: do we replace it, refund it, or hand it to your team?",
    ),
]

CHANGE_QUESTIONS = [
    "About the change you just sent: does it apply to requests opened from now on, or to everything still "
    "open? Which date decides it (order, delivery or request date), and are the date ranges inclusive?",
    "About the change: in what order are fees, deductions and any bonus applied? Please give one worked "
    "example with numbers. Does anything else in the policy change?",
]

CLAUSE_RE = re.compile(r"^\s*((?:R|§|Rule\s*)?\d{1,2})[.)]?\s+([^.\n]{2,60})\.\s*(.+)$", re.M)


def _people(view: Any) -> list[dict[str, Any]]:
    if not isinstance(view, dict):
        return []
    if isinstance(view.get("data"), dict):  # the world wraps answers as {"ok": true, "data": {...}}
        view = view["data"]
    people = view.get("people") or view.get("personas") or []
    out = []
    for p in people if isinstance(people, list) else []:
        if isinstance(p, dict) and (p.get("id") or p.get("persona_id")):
            out.append(p)
    return out


def _pid(p: dict[str, Any]) -> str:
    return str(p.get("id") or p.get("persona_id"))


def _role_text(p: dict[str, Any]) -> str:
    return (
        " ".join(str(p.get(k, "")) for k in ("role", "display_name", "name", "ask_about", "title"))
        .lower()
        .replace("-", " ")
    )


def _word_in(key: str, text: str) -> bool:
    if len(key) <= 2:  # short keys like "it" must be whole words
        return f" {key} " in f" {text.replace(',', ' ').replace('·', ' ')} "
    return key in text


def role_topics(p: dict[str, Any]) -> set[str]:
    role = _role_text(p)
    out: set[str] = set()
    for keys, topics in ROLE_TOPICS:
        if any(_word_in(k, role) for k in keys):
            out |= set(topics)
    return out


def topic_score(question: str, topics: set[str]) -> int:
    """How many of a person's topic words start a word in the question."""
    low = question.lower()
    return sum(1 for t in topics if re.search(r"(?<![a-z])" + re.escape(t), low))


def _subject(question: str) -> str:
    """The part of a question that says what it is about (the rule text, not our wrapper)."""
    m = re.match(r'The written policy says: "(.*)" How do you apply', question, re.S)
    return m.group(1) if m else question


def policy_clauses(policy_text: str) -> list[str]:
    """Numbered rules of a policy page ("R3 Defects. An item ...") as one line each."""
    return [f"{m.group(1)} {m.group(2).strip()}: {m.group(3).strip()}" for m in CLAUSE_RE.finditer(policy_text or "")]


def clause_question(clause: str) -> str:
    head = 'The written policy says: "'
    tail = (
        '" How do you apply this in practice: what counts and what does not, one example with numbers, '
        "and the case new staff most often get wrong?"
    )
    room = 500 - len(head) - len(tail)
    body = clause if len(clause) <= room else clause[: room - 3] + "..."
    return head + body + tail


def topic_questions(policy_text: str | None) -> list[str]:
    """Rule-by-rule questions plus the gap questions the policy makes relevant."""
    if not policy_text:
        return []
    low = policy_text.lower()
    qs = [clause_question(c) for c in policy_clauses(policy_text)]
    qs += [q for keys, _, q in GAPS if any(k in low for k in keys)]
    return qs


GAP_OWNERS = {q: owner for _, owner, q in GAPS}


def best_person(
    question: str, people: list[dict[str, Any]], topics: dict[str, set[str]], exclude: set[str] = frozenset()
) -> str | None:
    """Who should get a rule or gap question: the gap's owner role if present, else the best topic match
    on the rule text; ties go to the person who owns the written rules (support), then list order."""
    cands = [p for p in people if _pid(p) not in exclude]
    owner = GAP_OWNERS.get(question)
    if owner:
        for p in cands:
            if any(_word_in(k, _role_text(p)) for k in owner):
                return _pid(p)
    subject = _subject(question)

    def key(p: dict[str, Any]) -> tuple[int, int]:
        support = any(_word_in(k, _role_text(p)) for k in ("support", "desk", "agent"))
        return topic_score(subject, topics.get(_pid(p), set())), int(support)

    return _pid(max(cands, key=key)) if cands else None


def plan_questions(
    view: Any, budget: int, change_text: str | None = None, policy_text: str | None = None
) -> list[tuple[str, str]]:
    """Return ``[(persona_id, question)]`` interleaved across people, within ``budget``."""
    people = _people(view)
    topics = {_pid(p): role_topics(p) for p in people}
    per: dict[str, list[str]] = {_pid(p): [] for p in people}
    for p in people:
        role = _role_text(p)
        if change_text:
            if any(k in role for k in ("head", "owner", "operations", "finance")):
                per[_pid(p)].extend(CHANGE_QUESTIONS)
            continue
        per[_pid(p)].extend(s for s in p.get("suggested_questions") or [] if isinstance(s, str))
        per[_pid(p)].append(OPENING)
    if not change_text and people:
        for q in topic_questions(policy_text):
            per[best_person(q, people, topics)].append(q)
        for p in people:
            role = _role_text(p)
            suggested = [x.rstrip("?").lower() for x in p.get("suggested_questions") or [] if isinstance(x, str)]
            for keys, extra in CHECKLIST:
                if any(_word_in(k, role) for k in keys):
                    per[_pid(p)].extend(x for x in extra if not any(x.lower().startswith(sq) for sq in suggested))
    queues = []
    for p in people:
        seen: set[str] = set()
        queues.append((_pid(p), [q[:500] for q in per[_pid(p)] if not (q in seen or seen.add(q))]))
    plan: list[tuple[str, str]] = []
    i = 0
    while len(plan) < budget and any(i < len(qs) for _, qs in queues):
        for pid, qs in queues:
            if i < len(qs) and len(plan) < budget:
                plan.append((pid, qs[i]))
        i += 1
    return plan


NON_ANSWER = re.compile(
    r"(i\s+don.?t\s+(know|have)|not\s+sure|no\s+idea|i\s+can.?t\s+(say|tell|list|give)|not\s+my\s+area|"
    r"you.?d\s+(have|need)\s+to\s+ask|ask\s+(someone|my\s+colleague))",
    re.I,
)
FACT = re.compile(
    r"(\$\s?\d|\d+(\.\d+)?\s?%|\b\d+\s*(day|days|hour|hours|minutes?|weeks?|months?|years?)\b|"
    r"\bday\s+\d+|\b\d{2,}\b)",
    re.I,
)
MAX_STRIKES = 2  # general questions (opening, checklist, follow-ups) in a row
MAX_TOPIC_STRIKES = 3  # rule and gap questions in a row that got a non-answer or an error
MAX_TOPIC_REPEATS = 6  # rule and gap questions in a row answered with something this person already said
MAX_FOLLOWUPS = 1  # per person: a second "you said ..." rarely adds a fact
# sentences not worth a follow-up: error codes, clock-stamped notices, the "ask me about ..." line
NO_FOLLOWUP = re.compile(r"(\berror\b|\b[45]\d\d\b|status code|outage|\bask me about\b|^at \d{1,2}:\d{2})", re.I)
ASK_ME_ABOUT = re.compile(r"ask me (?:about|on)\s+([^.?!]+)", re.I)


CLAUSE_Q = re.compile(r'^The written policy says: "((?:R|§|Rule\s*)?\d{1,2}) ([^:"]{2,60}):')
CLAUSE_ID = re.compile(r"(?:\bR|§|\bRule\s*)(\d{1,2})\b")


def off_target(question: str, text: str) -> bool:
    """A rule question answered only with *other* rules: this person does not own the asked rule.

    In run 01a27ed9 Ivy answered the final-sale (R4) and gift (R8) questions with R3 and R2, and Tomás
    the kit (R12) question with R6. Those counted as answers, so the questions never reached the
    people who own those rules and the facts behind them were never disclosed.
    """
    m = CLAUSE_Q.match(question)
    if not m:
        return False
    want, title = re.sub(r"\D", "", m.group(1)), m.group(2).strip().lower()
    ids = set(CLAUSE_ID.findall(text))
    if want in ids or title in text.lower():
        return False
    return bool(ids)


def answer_text(ans: Any) -> str:
    if isinstance(ans, dict):
        return str(ans.get("reply") or ans.get("answer") or ans.get("text") or "")
    return str(ans or "")


def is_non_answer(text: str) -> bool:
    return not text.strip() or (bool(NON_ANSWER.search(text)) and not FACT.search(text))


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9$%]+", " ", text.lower()).strip()


def followups(text: str, seen_facts: set[str] | None = None, limit: int | None = None) -> list[str]:
    """Follow-ups on the concrete facts (amounts, %, day counts) a person just stated, skipping facts
    already followed up and sentences about errors or system notices. Only facts actually followed up
    are marked as seen."""
    seen = seen_facts if seen_facts is not None else set()
    out = []
    for sent in re.split(r"(?<=[.!?;])\s+|\n", text):
        s = sent.strip()
        if len(s) <= 12 or not FACT.search(s) or NO_FOLLOWUP.search(s):
            continue
        facts = {m.group(0).lower().replace(" ", "") for m in FACT.finditer(s)}
        if facts <= seen:
            continue
        if limit is not None and len(out) >= limit:
            break
        seen |= facts
        snippet = s if len(s) <= 220 else s[:217] + "..."
        out.append(
            f'You said: "{snippet}" Can you walk me through one real example with the numbers, and '
            "say exactly what happens at that limit and just past it?"
        )
    return out


def stated_topics(text: str) -> set[str]:
    """Topic words from "Ask me about approvals, limits, fees or repeat refunds"."""
    out: set[str] = set()
    for m in ASK_ME_ABOUT.finditer(text):
        for part in re.split(r",|\bor\b|\band\b", m.group(1).lower()):
            w = part.strip()
            if len(w) > 2:
                out.add(w[:-1] if w.endswith("s") and len(w) > 3 else w)
    return out


def referrals(text: str, people: list[dict[str, Any]], asker: str) -> list[str]:
    """Persona ids of colleagues the answer points to by first name."""
    low = text.lower()
    out = []
    for p in people:
        pid = _pid(p)
        first = str(p.get("display_name") or p.get("name") or pid).split()[0].lower()
        if pid != asker and len(first) > 2 and re.search(rf"\b{re.escape(first)}\b", low):
            out.append(pid)
    return out


def plan_queues(view: Any, change_text: str | None = None, policy_text: str | None = None) -> dict[str, list[str]]:
    plan = plan_questions(view, 10_000, change_text, policy_text)
    queues: dict[str, list[str]] = {}
    for pid, q in plan:
        queues.setdefault(pid, []).append(q)
    return queues


async def interview(ask, queues: dict[str, list[str]], people: list[dict[str, Any]], budget: int, on_record) -> int:
    """Adaptive interview. ``ask(pid, q) -> (answer, error)``; ``on_record(rec)`` logs each turn."""
    pending = {pid: list(qs) for pid, qs in queues.items()}
    strikes: dict[str, int] = {}  # general questions
    tstrikes: dict[str, int] = {}  # rule and gap questions
    n_follow: dict[str, int] = {}
    referred: set[tuple[str, str]] = set()
    asked_q: set[tuple[str, str]] = set()
    answers_seen: dict[str, set[str]] = {}
    facts_seen: set[str] = set()
    derived: set[str] = set()  # follow-ups and referrals: never followed up or moved again
    moved: dict[str, int] = {}  # how often each rule or gap question was handed on
    said: dict[str, str] = {}  # every answer so far -> who said it first
    topics = {_pid(p): role_topics(p) for p in people}
    movable = set(topic_questions_from(queues))
    gaps = {g for _, _, g in GAPS}
    specific = {q for q in movable if q.startswith("The written policy says") or q in gaps}
    sem = asyncio.Semaphore(MAX_PARALLEL)
    state = {"left": budget, "turn": 0, "answered": 0}
    wake = asyncio.Event()
    active, idle = set(pending), set()

    trepeats: dict[str, int] = {}

    def done(pid: str) -> bool:
        # A person repeating a stock answer to related rules (Halden run 01a27fa2: Ivy gave her R1 answer
        # to the R1, R2 and R3 questions) still owns other rules: repeats move the question on but only end
        # the person's turn after MAX_TOPIC_REPEATS in a row. Non-answers and errors end it sooner.
        return tstrikes.get(pid, 0) >= MAX_TOPIC_STRIKES or trepeats.get(pid, 0) >= MAX_TOPIC_REPEATS

    def drop_general(pid: str) -> None:
        if strikes.get(pid, 0) >= MAX_STRIKES:
            pending[pid] = [q for q in pending.get(pid, []) if q in specific]

    def move(q: str, frm: str) -> None:
        """Give a rule or gap question that ``frm`` could not answer to the best colleague."""
        if q not in movable or moved.get(q, 0) >= len(people) - 1:
            return
        tried = {p for p, qq in asked_q if qq == q} | {frm}
        out = {p for p in active if done(p)}
        to = best_person(q, [p for p in people if _pid(p) in active], topics, tried | out)
        if to is None:
            return
        moved[q] = moved.get(q, 0) + 1
        pending.setdefault(to, []).append(q)
        wake.set()

    def strike(pid: str, q: str) -> str:
        if q in specific:
            tstrikes[pid] = tstrikes.get(pid, 0) + 1
            return f"{tstrikes[pid]}/{MAX_TOPIC_STRIKES} (rule/gap)"
        strikes[pid] = strikes.get(pid, 0) + 1
        return f"{strikes[pid]}/{MAX_STRIKES} (general)"

    async def worker(pid: str) -> None:
        try:
            await _work(pid)
        finally:
            active.discard(pid)
            idle.discard(pid)
            wake.set()

    async def _work(pid: str) -> None:
        while True:
            drop_general(pid)
            if done(pid) or state["left"] <= 0:
                for q in pending.get(pid, []):  # hand the unasked rule questions on
                    move(q, pid)
                pending[pid] = []
                return
            if not pending.get(pid):
                # only a colleague still being asked, or with questions waiting, can refer or move one here
                if not any(o != pid and (o not in idle or pending.get(o)) for o in active):
                    return
                idle.add(pid)
                wake.clear()
                try:
                    await asyncio.wait_for(wake.wait(), 30)
                except TimeoutError:
                    pass  # re-check: stay while a colleague is still asking (an ask can take minutes)
                finally:
                    idle.discard(pid)
                continue
            q = pending[pid].pop(0)
            if (pid, q) in asked_q:
                continue
            asked_q.add((pid, q))
            state["left"] -= 1
            async with sem:
                ans, err = await ask(pid, q)
            state["turn"] += 1
            text = answer_text(ans)
            note = None
            if err is None:
                state["answered"] += 1
                topics[pid] = topics.get(pid, set()) | stated_topics(text)
                key = _norm(text)
                repeat = key in answers_seen.setdefault(pid, set())
                answers_seen[pid].add(key)
                known = said.setdefault(key, pid) != pid  # a colleague already told us this
                if repeat and q in specific and not is_non_answer(text):
                    trepeats[pid] = trepeats.get(pid, 0) + 1
                    note = f"same answer as before ({trepeats[pid]}/{MAX_TOPIC_REPEATS} repeats); moved"
                    move(q, pid)
                elif repeat or is_non_answer(text):
                    note = f"{'same answer as before' if repeat else 'non-answer'} " + strike(pid, q)
                    move(q, pid)
                elif q in specific and (known or off_target(q, text)):
                    # a real answer, but not to this rule: ask the next colleague; strike only if it adds nothing
                    note = "answered another rule; moved"
                    if known:
                        note += f" (already said by {said[key]}) " + strike(pid, q)
                    move(q, pid)
                else:
                    (tstrikes if q in specific else strikes)[pid] = 0
                    trepeats[pid] = 0
                    fus: list[str] = []
                    if q not in derived and n_follow.get(pid, 0) < MAX_FOLLOWUPS:
                        fus = followups(text, facts_seen, MAX_FOLLOWUPS - n_follow.get(pid, 0))
                    n_follow[pid] = n_follow.get(pid, 0) + len(fus)
                    derived.update(fus)
                    pending[pid][:0] = fus  # follow up first, while it is fresh
                    for other in referrals(text, people, pid):
                        if (pid, other) not in referred and other in active and not done(other):
                            referred.add((pid, other))
                            rq = f"A colleague pointed me to you about this: {q}"[:500]
                            derived.add(rq)
                            pending[other].insert(0, rq)
                            wake.set()
                    if fus:
                        note = f"{len(fus)} follow-up(s) queued"
            if err is not None:
                note = "error " + strike(pid, q)
            on_record(
                {"turn": state["turn"], "persona_id": pid, "question": q, "answer": ans, "error": err, "note": note}
            )

    await asyncio.gather(*(worker(pid) for pid in pending))
    return state["answered"]


def topic_questions_from(queues: dict[str, list[str]]) -> list[str]:
    """The rule and gap questions in a plan (the ones that may move to a colleague)."""
    general = {q for _, _, q in GAPS} | {q for _, qs in CHECKLIST for q in qs}
    return [q for qs in queues.values() for q in qs if q.startswith("The written policy says") or q in general]


def policy_text_of(pages: Any) -> str:
    """All text fields of the saved policy pages, joined."""
    out: list[str] = []

    def walk(x: Any) -> None:
        if isinstance(x, dict):
            for k, v in x.items():
                if k in ("text", "body", "content") and isinstance(v, str):
                    out.append(v)
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(pages)
    return "\n".join(out)


async def run_discovery(
    world: dict[str, Any],
    view: Any,
    conv_path: Path,
    *,
    max_questions: int,
    change_text: str | None = None,
    policy_text: str | None = None,
) -> int:
    queues = plan_queues(view, change_text, policy_text)
    if not queues:
        return 0
    conv_path.parent.mkdir(parents=True, exist_ok=True)

    def record(rec: dict[str, Any]) -> None:
        with open(conv_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at_utc": iso(utcnow()), **rec}, default=str) + "\n")

    # one attempt per question: the world counts every ask_person call against its limit
    async with WorldClient(world["mcp_url"], world["factory_token"], timeout_s=60, max_attempts=1) as wc:

        async def ask(pid: str, q: str) -> tuple[Any, str | None]:
            try:
                ans = await wc.call("ask_person", {"persona_id": pid, "question": q[:500]})
            except WorldError as e:
                return None, str(e)
            except Exception as e:  # e.g. an unreadable reply: record it, never crash the other interviews
                return None, f"{type(e).__name__}: {str(e)[:200]}"
            if isinstance(ans, dict) and ans.get("ok") is False:
                return None, json.dumps(ans.get("error") or ans, default=str)
            if isinstance(ans, dict) and isinstance(ans.get("data"), dict):
                ans = ans["data"]
            return ans, None

        answered = await interview(ask, queues, _people(view), max_questions, record)
    _render_md(conv_path)
    log.info("discovery: %d questions answered → %s", answered, conv_path)
    return answered


def _render_md(conv_path: Path) -> None:
    lines = [f"# Conversation {conv_path.stem}", ""]
    for line in conv_path.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        ans = r["answer"]
        if isinstance(ans, dict):
            ans = ans.get("reply") or ans.get("answer") or ans.get("text") or json.dumps(ans)
        lines += [f"**Q{r['turn']} → {r['persona_id']}:** {r['question']}", "", f"> {ans or r['error']}", ""]
    conv_path.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8")
