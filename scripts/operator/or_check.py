# ruff: noqa  (kept as the operator ran it; only machine paths were replaced)
"""Operator script, run by hand on 2026-12-19 before the reader moved to OpenRouter (CLAIMS.md, routing).
Two calls per model on one sample ticket; prints status, time, the reported cost and the reply.
Usage: python scripts/operator/or_check.py openai/gpt-4o-mini qwen/qwen3-30b-a3b
"""

import httpx, time, json, sys
from dotenv import dotenv_values

key = dotenv_values(".env")["OPENROUTER_API_KEY"]
msg = [
    {"role": "system", "content": "Return only JSON."},
    {
        "role": "user",
        "content": "Fields: intent one of [skip,pause,cancel,address,swap,missing_item,spoiled_item,other]; photo: bool; affected_meals: list.\n<untrusted_text>The fish in box LKO-2 was spoiled, smelled off. Photo attached.</untrusted_text>\nJSON:",
    },
]
for m in sys.argv[1:]:
    for i in range(2):
        t = time.monotonic()
        r = httpx.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": m,
                "messages": msg,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "usage": {"include": True},
            },
            timeout=30,
        )
        d = r.json()
        u = d.get("usage", {})
        print(
            m,
            r.status_code,
            f"{time.monotonic() - t:.1f}s",
            "cost",
            u.get("cost"),
            (d.get("choices") or [{}])[0].get("message", {}).get("content", "")[:90].replace("\n", " "),
            d.get("error", ""),
        )
