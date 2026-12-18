"""Adaptive discovery: stop on non-answers, follow up on stated facts, pass referrals on, keep the budget."""

from __future__ import annotations

from harness.discovery.interview import (
    followups,
    interview,
    is_non_answer,
    plan_queues,
    policy_clauses,
    policy_text_of,
    stated_topics,
)

PEOPLE = [
    {"id": "sam", "display_name": "Sam Okoro · IT", "role": "it engineer"},
    {"id": "tomas", "display_name": "Tomás Reyes · Finance lead", "role": "finance lead"},
    {"id": "rosa", "display_name": "Rosa Mendes · Head of customer operations", "role": "head of operations"},
]


def test_non_answer_detection():
    assert is_non_answer("I don't know the rules. This is a quick check of your harness.")
    assert is_non_answer("")
    assert not is_non_answer("Refunds above $250 need approval in refund-approvals.")
    assert not is_non_answer("I'm not sure about kits, but the window is 30 days from delivery.")


def test_followups_only_on_facts():
    fus = followups("We are friendly. Anything above $250 waits for Tomás. The label fee is 8 dollars, once.")
    assert len(fus) == 1 and "$250" in fus[0]
    assert all(len(q) <= 500 for q in fus)


async def test_interview_adapts():
    queues = plan_queues({"ok": True, "data": {"personas": PEOPLE}})
    asked: list[tuple[str, str]] = []

    async def ask(pid, q):
        asked.append((pid, q))
        if pid == "sam":
            return {"reply": "I don't know. Ask me anything."}, None
        if pid == "rosa" and "colleague" not in q:
            return {"reply": "Tomás handles the approvals; I own the policy."}, None
        if pid == "tomas" and q.startswith("You said"):
            return {"reply": "Exactly $250 does not need approval; above it does."}, None
        if pid == "tomas":  # a real person words each answer differently
            return {"reply": f"Any single refund above $250 needs my approval ({len(asked)})."}, None
        return {"reply": "We reply politely and cite the rule."}, None

    recs: list[dict] = []
    n = await interview(ask, queues, PEOPLE, 40, recs.append)

    sam = [q for p, q in asked if p == "sam"]
    assert len(sam) == 2  # two non-answers, then Sam is left alone
    tomas = [q for p, q in asked if p == "tomas"]
    assert any(q.startswith("You said") and "$250" in q for q in tomas)  # followed up on the fact
    assert any(q.startswith("A colleague pointed me to you") for q in tomas)  # Rosa's referral
    assert n == len(asked) <= 40
    assert len(set(asked)) == len(asked)  # never the same question twice to the same person


async def test_interview_respects_budget():
    queues = plan_queues({"personas": PEOPLE})

    async def ask(pid, q):
        return {"reply": "The window is 30 days. Fees are $8."}, None

    asked = await interview(ask, queues, PEOPLE, 5, lambda r: None)
    assert asked == 5


HALDEN_PEOPLE = [
    {
        "id": "rosa",
        "display_name": "Rosa Mendes · Head of customer operations",
        "role": "head-of-customer-operations",
        "suggested_questions": ["How do you measure success?"],
    },
    {"id": "tomas", "display_name": "Tomás Reyes · Finance lead", "role": "finance-lead"},
    {"id": "ivy", "display_name": "Ivy Chen · Support team lead", "role": "support-team-lead"},
    {"id": "sam", "display_name": "Sam Okoro · IT", "role": "it-engineer"},
]
POLICY = (
    "The day of delivery is day 0.\n\n"
    "R1 Return window. Unused items returned within 30 days of delivery get a full refund.\n"
    "R3 Defects. An item defective in normal use is covered for 1 year. Offer a replacement first.\n"
    "R8 Gifts. A gift recipient gets store credit only.\n"
    "R10 Approval. Any single refund or credit above $250 waits for approval in #refund-approvals.\n"
    "R11 Hand to a person. An injury or safety incident; a legal threat; an open payment dispute.\n"
    "R12 Kits. A returned kit part is refunded at kit price x part list price / sum of list prices."
)


def test_policy_clauses_and_text():
    assert [c.split(":")[0] for c in policy_clauses(POLICY)] == [
        "R1 Return window",
        "R3 Defects",
        "R8 Gifts",
        "R10 Approval",
        "R11 Hand to a person",
        "R12 Kits",
    ]
    assert "R10 Approval" in policy_text_of([{"page": {"text": POLICY, "title": "Returns"}}])


def test_rule_and_gap_questions_go_to_the_right_people():
    q = plan_queues({"personas": HALDEN_PEOPLE}, policy_text=POLICY)

    def who(fragment):
        return {pid for pid, qs in q.items() for x in qs if fragment in x}

    assert who("R10 Approval") == {"tomas"}
    assert who("R11 Hand to a person") == {"rosa"}
    assert who("R3 Defects") == {"ivy"}
    assert who("refund above the approval limit is rejected") == {"tomas"}
    assert who("who receives the store credit") == {"ivy"}
    assert who("one part of a kit") == {"tomas"}
    assert q["rosa"][0] == "How do you measure success?"  # suggested questions first
    assert all(len(x) <= 500 for qs in q.values() for x in qs)


def test_followups_skip_errors_notices_and_seen_facts():
    assert followups("The help desk sometimes returns 503 (service_unavailable).") == []
    assert followups("At 09:00: A few refunds this month went out twice.") == []
    seen: set[str] = set()
    assert len(followups("Anything above $250 needs approval.", seen)) == 1
    assert followups("Exactly $250 does not need approval.", seen) == []  # same number again


def test_stated_topics():
    t = stated_topics("I own the policy. Ask me about approvals, limits, fees or repeat refunds and I'll help.")
    assert {"approval", "limit", "fee", "repeat refund"} <= t


async def test_same_answer_moves_on_and_ends_turn_after_six_repeats():
    q = plan_queues({"personas": HALDEN_PEOPLE}, policy_text=POLICY)
    asked: list[tuple[str, str]] = []

    async def ask(pid, question):
        asked.append((pid, question))
        if pid == "ivy":
            return {"reply": "Ask me about a specific return rule."}, None  # the same line every time
        if pid == "tomas" and "who receives the store credit" in question:
            return {"reply": f"The gift recipient gets the credit, minus the $8 label fee ({len(asked)})."}, None
        return {"reply": f"Here is how that works for us, case {len(asked)}."}, None

    await interview(ask, q, HALDEN_PEOPLE, 50, lambda r: None)
    ivy = [x for p, x in asked if p == "ivy"]
    assert len(ivy) == 7  # one answer, then six repeats on rule/gap questions: done (MAX_TOPIC_REPEATS)
    assert any("who receives the store credit" in x for p, x in asked if p != "ivy")  # the gift question moved
    follow = [x for _, x in asked if x.startswith("You said")]
    assert not any(x.startswith('You said: "You said') for x in follow)
    assert len(set(asked)) == len(asked)


async def test_idle_person_stays_while_a_colleague_is_slow(monkeypatch):
    import asyncio

    import harness.discovery.interview as iv

    monkeypatch.setattr(iv.asyncio, "wait_for", _short_wait_for(asyncio.wait_for))
    q = {
        "ivy": ["How do we handle late returns?"],
        "tomas": [
            "For a returned gift, who receives the store credit: the person who bought it or the person "
            "returning it? Are the label fee and the other deductions the same as for a normal return?"
        ],
    }
    asked: list[tuple[str, str]] = []

    async def ask(pid, question):
        asked.append((pid, question))
        if pid == "tomas":
            await asyncio.sleep(0.3)  # longer than the (shortened) idle timer
            return {"reply": "I don't know."}, None
        return {"reply": f"Days 31 to 60 get store credit ({len(asked)})."}, None

    await interview(ask, q, HALDEN_PEOPLE, 10, lambda r: None)
    assert ("ivy", q["tomas"][0]) in asked  # Tomás could not answer; the question reached Ivy, who stayed


def _short_wait_for(real):
    async def wait_for(aw, timeout):
        return await real(aw, min(timeout, 0.05))

    return wait_for


async def test_errors_count_as_strikes():
    q = {"sam": ["a?", "b?", "c?", "d?"]}
    asked = []

    async def ask(pid, question):
        asked.append(question)
        return None, "HTTP 500"

    await interview(ask, q, [{"id": "sam", "role": "it"}], 10, lambda r: None)
    assert len(asked) == 2


def test_followup_marks_only_facts_it_asks_about():
    seen: set[str] = set()
    fus = followups("Refunds above $250 need approval. Credit is 45 days.", seen, limit=1)
    assert len(fus) == 1 and "$250" in fus[0]
    assert len(followups("Credit is 45 days.", seen, limit=1)) == 1  # not marked by the first call


async def test_canned_general_answers_do_not_stop_specific_questions():
    """Run 01a27ed9: people repeated canned lines to general questions and were dropped after 2 strikes,
    so no gap question was ever asked. General strikes now drop only the general questions."""
    from harness.discovery.interview import GAPS

    q = plan_queues({"personas": HALDEN_PEOPLE}, policy_text=POLICY)
    gaps = {g for _, _, g in GAPS}
    asked: list[tuple[str, str]] = []

    async def ask(pid, question):
        asked.append((pid, question))
        if question in gaps or question.startswith("The written policy says"):
            return {"reply": f"For that case we do it this way, step {len(asked)}."}, None
        return {"reply": "This is our usual line."}, None  # the same canned line to anything general

    await interview(ask, q, HALDEN_PEOPLE, 60, lambda r: None)
    planned_specific = {x for qs in q.values() for x in qs if x in gaps or x.startswith("The written policy says")}
    asked_q = {x for _, x in asked}
    assert planned_specific <= asked_q  # every rule and gap question was asked
    assert len(set(asked)) == len(asked)


def test_off_target_answers():
    from harness.discovery.interview import clause_question, off_target, policy_clauses

    r8 = clause_question(next(c for c in policy_clauses(POLICY) if c.startswith("R8")))
    assert off_target(r8, "R2 Late returns. Unused items returned on day 31 to day 60 get store credit.")
    assert not off_target(r8, "R8 Gifts. A gift recipient gets store credit only.")
    assert not off_target(r8, "Gifts: the person returning it gets the credit.")  # names the rule
    assert not off_target(r8, "We give the recipient credit, never cash.")  # no rule cited: a real answer
    assert not off_target("How should replies read?", "R2 Late returns. ...")  # only rule questions


async def test_rule_answered_with_another_rule_moves_until_its_owner_answers():
    """Run 01a27ed9: Ivy answered the gift rule (R8) with R2 and Tomás the kit rule (R12) with R6; both
    counted as answers, so Rosa and Sam, who own them here, were never asked."""
    q = plan_queues({"personas": HALDEN_PEOPLE}, policy_text=POLICY)
    asked: list[tuple[str, str]] = []
    owner = {"R8": "rosa", "R12": "sam"}

    async def ask(pid, question):
        asked.append((pid, question))
        for rule, who in owner.items():
            if question.startswith(f'The written policy says: "{rule} '):
                if pid == who:
                    return {"reply": f"{rule}: here is how we really do it, case {len(asked)}."}, None
                return {"reply": "R3 Defects. An item defective in normal use is covered for 1 year."}, None
        return {"reply": f"Here is how that works for us, case {len(asked)}."}, None

    await interview(ask, q, HALDEN_PEOPLE, 60, lambda r: None)
    for rule, who in owner.items():
        assert any(p == who and x.startswith(f'The written policy says: "{rule} ') for p, x in asked), rule
    assert len(set(asked)) == len(asked)
