import json

from harness.discovery.interview import OPENING, ask_again, revealing_questions


def _conv(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


def test_only_questions_that_drew_a_rule_are_asked_again(tmp_path):
    rows = [
        {
            "persona_id": "tomas",
            "question": "Q-office",
            "answer": {"reply": "Office customers need my approval in #office-orders."},
        },
        {"persona_id": "roisin", "question": "Q-chat", "answer": {"reply": "At 09:00: Sunday evenings are busy."}},
        *[
            {"persona_id": "tomas", "question": f"Q{i}", "answer": {"reply": "About 20 office customers order weekly."}}
            for i in range(3)
        ],
        {
            "persona_id": "aoife",
            "question": "Q-vague",
            "answer": {"reply": "Happy to help, what would you like to know?"},
        },
        {
            "persona_id": "aoife",
            "question": "Q-limit",
            "answer": {"reply": "Refunds of €300.00 or more need my approval."},
        },
    ]
    got = revealing_questions([_conv(tmp_path / "a.jsonl", rows)])
    assert [(p, q) for p, q, _ in got] == [("tomas", "Q-office"), ("aoife", "Q-limit")]


def test_asked_again_right_after_the_opening_and_once(tmp_path):
    queues = {"tomas": [OPENING, "planned"], "aoife": ["planned"]}
    specific: set[str] = set()
    people = [{"id": "tomas"}, {"id": "aoife"}]
    rev = [("tomas", "Q-office", "a"), ("aoife", "Q-limit", "b"), ("ghost", "Q", "c")]
    assert ask_again(queues, rev, specific, people) == 2
    assert queues["tomas"] == [OPENING, "Q-office", "planned"] and queues["aoife"] == ["Q-limit", "planned"]
    assert ask_again(queues, rev, specific, people) == 0 and specific == {"Q-office", "Q-limit"}
