"""The app's reader turns Qwen3 thinking off (it is on by default and costs seconds per ticket against a
12 s reader timeout), and asks again without the switch when a gateway rejects it."""

from __future__ import annotations

import json

import httpx


def _reader(kapp, monkeypatch, model, handler):
    monkeypatch.setenv("VDH_LLM_BASE_URL", "https://llm.test/v1")
    monkeypatch.setenv("VDH_LLM_API_KEY", "k")
    monkeypatch.setenv("VDH_LLM_MODEL", model)
    real = httpx.AsyncClient
    monkeypatch.setattr(kapp.llm.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return kapp.llm.LLM(state=None)


def _ok(item="pan"):
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"item": item})}}], "usage": {}})


FIELDS = {"item": {"type": "str"}}


async def test_qwen3_reader_turns_thinking_off(kapp, monkeypatch):
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content))
        return _ok()

    llm = _reader(kapp, monkeypatch, "qwen3.8-flash", handler)
    assert await llm._call("t", FIELDS, "the pan is dented", "", None) == {"item": "pan"}
    assert bodies[0]["enable_thinking"] is False


async def test_gateway_that_rejects_the_switch_is_asked_again_without_it(kapp, monkeypatch):
    bodies = []

    def handler(req):
        b = json.loads(req.content)
        bodies.append(b)
        return httpx.Response(400, json={"error": "unknown field"}) if "enable_thinking" in b else _ok()

    llm = _reader(kapp, monkeypatch, "qwen3-32b", handler)
    assert await llm._call("t", FIELDS, "the pan is dented", "", None) == {"item": "pan"}
    assert ["enable_thinking" in b for b in bodies] == [True, False]


async def test_other_models_get_no_switch(kapp, monkeypatch):
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content))
        return _ok()

    llm = _reader(kapp, monkeypatch, "gpt-5-mini", handler)
    await llm._call("t", FIELDS, "the pan is dented", "", None)
    assert "enable_thinking" not in bodies[0]
