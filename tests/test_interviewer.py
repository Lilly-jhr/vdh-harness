"""Model-driven discovery: questions planned per person from the scenario, follow-ups from each answer,
and the static fallback for businesses whose policy is not numbered."""

from __future__ import annotations

import json

from harness.discovery import interviewer as iv
from harness.discovery.interview import interview, plan_queues, policy_clauses, run_discovery
from harness.discovery.probes import query_words

# A business nothing like the returns desk the static plan was tuned on.
STUDIO_PEOPLE = [
    {"id": "maya", "display_name": "Maya Chen", "role": "studio owner", "suggested_questions": ["What matters most?"]},
    {"id": "leo", "display_name": "Leo Park", "role": "front desk"},
    {"id": "ana", "display_name": "Ana Silva", "role": "bookkeeper"},
]
STUDIO_POLICY = """Membership and booking policy

- Cancellations more than 12 hours before class get the class back on the member's pack.
- Late cancellations and no-shows lose the class; a second no-show in a month adds a $10 fee.
- Class packs expire 6 months after purchase. Unused classes are not refunded.
- Memberships can be frozen once a year for up to 30 days with a doctor's note.
"""


class FakeModel:
    """Answers like a model would; records prompts."""

    name, source = "fake-model", "dashscope"

    def __init__(self, plan=None, followups=None, fail=False):
        self.plan, self.followups, self.fail, self.prompts = plan, followups or {}, fail, []

    async def json(self, system, prompt, *, max_tokens=8000):
        self.prompts.append(prompt)
        usage = {"model": self.name, "ok": not self.fail, "latency_ms": 1, "tokens_in": 10, "tokens_out": 5}
        if self.fail:
            return None, usage
        if "Plan the discovery interview" in prompt:
            return self.plan, usage
        for key, fus in self.followups.items():
            if key in prompt.split("THEIR ANSWER:")[1]:
                return {"followups": [{"q": f, "why": "open"} for f in fus]}, usage
        return {"followups": []}, usage


PLAN = {
    "people": [
        {
            "persona_id": "ana",
            "topics": ["fee", "refund", "pack", "money"],
            "questions": [
                {
                    "q": "The policy adds a $10 fee for a second no-show in a month: calendar month or 30 days?",
                    "kind": "rule",
                    "about": "no-show fee",
                },
                {
                    "q": "When a pack expires with classes left, is any part ever refunded or extended?",
                    "kind": "gap",
                    "about": "expiry",
                },
            ],
        },
        {
            "persona_id": "leo",
            "topics": ["booking", "cancellation", "class"],
            "questions": [
                {
                    "q": "When does the 12-hour cancellation cut-off start: class start in which time zone?",
                    "kind": "rule",
                    "about": "cancel",
                },
            ],
        },
        {
            "persona_id": "maya",
            "topics": ["freeze", "membership", "exceptions"],
            "questions": [
                {
                    "q": "Which requests must always come to you instead of being handled automatically?",
                    "kind": "general",
                    "about": "escalation",
                },
                {
                    "q": "Which requests must always come to you instead of being handled automatically?",
                    "kind": "general",
                    "about": "dup",
                },
            ],
        },
        {
            "persona_id": "ghost",
            "questions": [{"q": "Someone not in the view should never be asked anything.", "kind": "gap"}],
        },
    ]
}


def test_unnumbered_policy_still_gives_one_question_per_rule():
    clauses = policy_clauses(STUDIO_POLICY)
    assert len(clauses) == 4 and clauses[0].startswith("Cancellations more than 12 hours")
    prose = "Deliveries\n\nWe deliver within 3 business days.\n\nIf a parcel is lost we resend it once; then refund."
    assert len(policy_clauses(prose)) == 2
    q = plan_queues({"personas": STUDIO_PEOPLE}, policy_text=STUDIO_POLICY)
    asked = [x for qs in q.values() for x in qs if x.startswith("The written policy says")]
    assert len(asked) == 4


def test_static_fallback_is_business_neutral():
    q = plan_queues(
        {"personas": [*STUDIO_PEOPLE, {"id": "sam", "role": "it engineer"}, {"id": "kim", "role": "support agent"}]},
        policy_text=STUDIO_POLICY,
    )
    text = " ".join(x for qs in q.values() for x in qs).lower()
    for word in ("help desk", "gift", "kit", "final-sale", "ticket status"):
        assert word not in text, word


def test_probe_words_come_from_the_clients_text():
    words = query_words("We run a yoga studio. Members book classes. Classes cancelled late are lost. " + STUDIO_POLICY)
    assert "class" in words and "refund" not in words
    assert query_words('{"title": "x", "kind": "y", "description": "booking booking booking"}') == ["booking"]


async def test_model_plan_is_per_person_and_drops_unknown_people_and_duplicates():
    model = FakeModel(plan=PLAN)
    calls = []
    plan = await iv.plan_with_model(
        model,
        people=STUDIO_PEOPLE,
        request_text="Automate bookings and cancellations for our yoga studio.",
        policy_text=STUDIO_POLICY,
        view={"business": "yoga studio", "people": STUDIO_PEOPLE},
        tools=[
            {
                "name": "booking_cancel",
                "description": "Cancel a booking",
                "inputSchema": {"properties": {"booking_id": {}}},
            }
        ],
        budget=20,
        opening="OPEN?",
        on_call=calls.append,
    )
    assert plan is not None and calls[0]["purpose"] == "interview.plan"
    assert set(plan.queues) == {"maya", "leo", "ana"}
    assert plan.queues["maya"][:2] == ["What matters most?", "OPEN?"]  # suggested questions, then the opening
    assert sum("always come to you" in x for x in plan.queues["maya"]) == 1
    assert any("no-show" in x for x in plan.queues["ana"]) and not any("no-show" in x for x in plan.queues["leo"])
    assert len(plan.specific) == 3 and "fee" in plan.topics["ana"]
    prompt = model.prompts[0]
    assert "yoga studio" in prompt and "booking_cancel(booking_id)" in prompt and "Maya Chen" in prompt
    assert '"people"' not in prompt.split("THE BUSINESS")[1].split("THE WRITTEN POLICY")[0]  # people sent once


async def test_unusable_model_plan_returns_none():
    assert (
        await iv.plan_with_model(
            FakeModel(fail=True),
            people=STUDIO_PEOPLE,
            request_text="",
            policy_text="",
            view={},
            tools=[],
            budget=10,
            opening=None,
        )
        is None
    )
    assert (
        iv.plan_from_model(
            {"people": [{"persona_id": "ghost", "questions": [{"q": "x" * 40}]}]}, STUDIO_PEOPLE, 10, None
        )
        is None
    )


async def test_model_followups_drive_the_interview_and_fall_back_on_failure():
    answers = {
        "calendar month": "It's per calendar month; the $10 fee goes on the next invoice.",
        "time zone": "Studio local time. Late cancellations depend on the instructor.",
    }

    async def ask(pid, q):
        for k, a in answers.items():
            if k in q:
                return {"reply": a}, None
        return {"reply": "Nothing more to add on that, it's covered by the policy as written."}, None

    plan = iv.plan_from_model(PLAN, STUDIO_PEOPLE, 20, None)
    model = FakeModel(
        followups={
            "depend on the instructor": ["You said it depends on the instructor: which instructors, and what changes?"]
        }
    )
    records = []

    async def follow(pid, q, text, hist, room):
        return await iv.followup_with_model(
            model, person={"id": pid}, question=q, answer=text, history=hist, context="yoga studio", room=room
        )

    await interview(
        ask,
        plan.queues,
        STUDIO_PEOPLE,
        30,
        records.append,
        specific=plan.specific,
        extra_topics=plan.topics,
        followup=follow,
    )
    asked = [(r["persona_id"], r["question"]) for r in records]
    assert ("leo", "You said it depends on the instructor: which instructors, and what changes?") in asked
    assert not any(q.startswith("You said:") for _, q in asked)  # no regex follow-up while the model works

    failing = FakeModel(fail=True)
    records2 = []

    async def follow_fail(pid, q, text, hist, room):
        return await iv.followup_with_model(
            failing, person={"id": pid}, question=q, answer=text, history=hist, context="", room=room
        )

    await interview(
        ask,
        plan.queues,
        STUDIO_PEOPLE,
        30,
        records2.append,
        specific=plan.specific,
        extra_topics=plan.topics,
        followup=follow_fail,
    )
    assert any(r["question"].startswith("You said:") for r in records2)  # regex follow-up on the stated fee


async def test_run_discovery_uses_the_model_plan_and_saves_it(tmp_path, monkeypatch):
    asked = []

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def call(self, tool, args):
            asked.append((args["persona_id"], args["question"]))
            return {"ok": True, "data": {"reply": "Covered by the policy as written, nothing to add."}}

    import harness.discovery.interview as mod

    monkeypatch.setattr(mod, "WorldClient", FakeClient)
    conv = tmp_path / "conv" / "order-1.jsonl"
    calls = []
    n = await run_discovery(
        {"mcp_url": "http://x", "factory_token": "t"},
        {"personas": STUDIO_PEOPLE},
        conv,
        max_questions=12,
        policy_text=STUDIO_POLICY,
        model=FakeModel(plan=PLAN),
        request_text="yoga studio bookings",
        on_call=calls.append,
    )
    assert n == len(asked) and any("no-show" in q for _, q in asked)
    saved = json.loads(conv.with_suffix(".plan.json").read_text())
    assert saved["model"] == "fake-model" and saved["plan"]["people"]
    assert {c["purpose"] for c in calls} >= {"interview.plan", "interview.followup"}


def test_every_written_rule_gets_a_question_even_when_the_model_skips_it():
    from harness.discovery.interview import fill_uncovered, rule_ids

    ids = rule_ids(STUDIO_POLICY)
    assert [c for c, _ in ids] == ["C1", "C2", "C3", "C4"]
    assert [c for c, _ in rule_ids("R1 Window. Thirty days.\nR2 Late. Credit only.")] == ["R1", "R2"]
    plan_json = {
        "people": [
            {
                "persona_id": "ana",
                "topics": ["fee", "pack", "expire"],
                "questions": [
                    {"q": "Is the $10 fee per calendar month or rolling 30 days?", "kind": "rule", "about": "C2"}
                ],
            },
            {
                "persona_id": "leo",
                "topics": ["cancel", "booking"],
                "questions": [{"q": "Which time zone decides the 12-hour cut-off?", "kind": "rule", "about": "C1"}],
            },
        ]
    }
    plan = iv.plan_from_model(plan_json, STUDIO_PEOPLE, 20, "OPEN?", {c for c, _ in ids})
    assert plan.covered == {"C1", "C2"}
    added = fill_uncovered(plan, ids, STUDIO_PEOPLE, opening="OPEN?")
    assert added == ["C3", "C4"] and plan.covered == {"C1", "C2", "C3", "C4"}
    filled = [q for qs in plan.queues.values() for q in qs if q.startswith("The written policy says")]
    assert len(filled) == 2 and all(q in plan.specific for q in filled)
    assert any("expire 6 months" in q for q in plan.queues["ana"])  # routed by the model's topics
    assert plan.queues["ana"].index("OPEN?") + 1 == next(
        i for i, q in enumerate(plan.queues["ana"]) if "expire 6 months" in q
    )  # asked right after the opening
