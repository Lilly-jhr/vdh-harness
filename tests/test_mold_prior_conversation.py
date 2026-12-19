import json

from harness.stages import mold_stage


def _jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_prior_conversation_is_an_input_and_its_quotes_verify(tmp_path, monkeypatch):
    order_dir = tmp_path / "order"
    order_dir.mkdir()
    now = _jsonl(
        tmp_path / "now.jsonl",
        [
            {
                "persona_id": "aoife",
                "question": "limit?",
                "answer": {"reply": "Ask me about refunds, credits or invoices."},
            }
        ],
    )
    prior = _jsonl(
        tmp_path / "run1__acme-order-1.jsonl",
        [{"persona_id": "aoife", "question": "limit?", "answer": {"reply": "From 300 euro, I approve in #accounts."}}],
    )
    ws = tmp_path / "moldws"
    mold_stage.prepare_workspace(
        ws, order={}, order_dir=order_dir, conversation=now, request_text="x", prior_conversations=[prior]
    )
    rows = [json.loads(x) for x in (ws / "inputs" / "prior_conversation.jsonl").read_text().splitlines()]
    assert rows[0]["order_id"] == "run1__acme-order-1" and rows[0]["turn"] == 1
    assert "prior_conversation.jsonl" in (ws / "GUIDE.md").read_text()

    # check() must accept a verbatim quote from the earlier interview as a conversation source
    seen = {}

    def fake_errors(mold, conv, other):
        seen["conv"] = conv
        return []

    monkeypatch.setattr(mold_stage, "provenance_errors", fake_errors)
    monkeypatch.setattr(mold_stage.Mold, "model_validate", classmethod(lambda cls, d: object()))
    monkeypatch.setattr(mold_stage, "build_params", lambda m: None)
    (ws / "mold" / "mold.json").write_text("{}")
    mold_stage.check(ws)
    assert "From 300 euro, I approve in #accounts." in seen["conv"]


def test_no_prior_conversation_no_file(tmp_path):
    (tmp_path / "order").mkdir()
    ws = tmp_path / "moldws"
    mold_stage.prepare_workspace(
        ws, order={}, order_dir=tmp_path / "order", conversation=tmp_path / "none.jsonl", request_text=""
    )
    assert not (ws / "inputs" / "prior_conversation.jsonl").exists()
