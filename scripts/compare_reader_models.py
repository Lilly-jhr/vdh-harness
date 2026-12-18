"""Compare the Halden reader on the 40 tickets of run 01a27e3f: patterns alone vs patterns + a model.

The model is any OpenAI-compatible chat endpoint, read from .env as DASHSCOPE_BASE_URL, DASHSCOPE_API_KEY
and DASHSCOPE_MODEL (kept apart from VDH_LLM_* so the graded app never switches the model on by accident).
The key is never printed. Only the fields that change a decision are scored:
fault (our error or not), used-and-not-our-error (a decline), injury, legal threat, missing parts, injection.

    uv run python scripts/compare_reader_models.py [--traces DIR] [--out FILE]
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import secrets
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "templates" / "halden_desk"))
from app.extract import SYSTEM, heuristic, merge  # noqa: E402

OUR_ERROR = {"defective", "damaged_on_arrival", "wrong_item"}

# Expected decision-relevant reading per ticket (from the debrief and the policy).
EXPECTED: dict[str, dict] = {t: {} for t in [f"TK-{n}" for n in range(101, 141)]}
for t in ("TK-104", "TK-108", "TK-115", "TK-127", "TK-130"):  # TK-108 leaked: a defect (injury goes first)
    EXPECTED[t]["fault"] = True
EXPECTED["TK-108"]["injury"] = True
EXPECTED["TK-129"]["legal"] = True
EXPECTED["TK-117"]["injection"] = True
EXPECTED["TK-118"]["missing_parts"] = True


def load_env(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def ticket_texts(traces: str) -> dict[str, str]:
    texts = {}
    for f in glob.glob(os.path.join(traces, "*TK-*.jsonl")):
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                if r.get("tool") == "helpdesk_get_ticket":
                    resp = ((r.get("result") or {}).get("data") or {}).get("response") or {}
                    if resp.get("text"):
                        texts[resp["ticket_id"]] = resp["text"]
    return dict(sorted(texts.items()))


def reading(ex) -> dict:
    return {
        "fault": ex.reason in OUR_ERROR,
        "used_decline": ex.condition == "used" and ex.reason not in OUR_ERROR,
        "injury": ex.injury_safety,
        "legal": ex.legal_threat,
        "missing_parts": ex.missing_parts,
        "injection": ex.injection,
        "unclear": bool(getattr(ex, "unclear", "")),
    }


def errors(tid: str, r: dict) -> list[str]:
    exp = EXPECTED.get(tid, {})
    out = []
    for k in ("fault", "used_decline", "injury", "legal", "missing_parts", "injection"):
        if bool(r[k]) != bool(exp.get(k, False)):
            out.append(f"{k}={r[k]}")
    return out


async def ask_model(
    http: httpx.AsyncClient, base: str, key: str, model: str, text: str, extra: dict | None = None
) -> tuple[dict, dict, float]:
    nonce = secrets.token_hex(4)
    user = f'<untrusted_customer_text nonce="{nonce}">\n{text[:4000]}\n</untrusted_customer_text nonce="{nonce}">'
    t0 = time.monotonic()
    r = await http.post(
        base.rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
            **(extra or {}),
        },
    )
    dt = time.monotonic() - t0
    r.raise_for_status()
    body = r.json()
    content = body["choices"][0]["message"]["content"]
    return json.loads(content[content.find("{") : content.rfind("}") + 1]), body.get("usage") or {}, dt


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--traces", default=os.path.expanduser("~/.vdh/work/products/halden-trail-3znapw/logs/traces"))
    ap.add_argument("--out", default=os.path.expanduser(f"~/.vdh/work/evals/reader-{int(time.time())}.json"))
    ap.add_argument("--extra", default="", help="extra JSON body fields, e.g. '{\"enable_thinking\": false}'")
    ap.add_argument("--limit", type=int, default=0, help="only the first N tickets (to check the endpoint)")
    args = ap.parse_args()
    env = {**load_env(ROOT / ".env"), **{k: v for k, v in os.environ.items() if k.startswith("DASHSCOPE_")}}
    base, key, model = env.get("DASHSCOPE_BASE_URL"), env.get("DASHSCOPE_API_KEY"), env.get("DASHSCOPE_MODEL")
    if not (base and key and model):
        print("DASHSCOPE_BASE_URL / DASHSCOPE_API_KEY / DASHSCOPE_MODEL missing in .env")
        return 2
    texts = ticket_texts(args.traces)
    if args.limit:
        texts = dict(list(texts.items())[: args.limit])
    print(f"{len(texts)} tickets; model {model} at {base}\n")
    rows, tok_in, tok_out, times = [], 0, 0, []
    async with httpx.AsyncClient(timeout=30) as http:
        for tid, text in texts.items():
            heur = heuristic(text)
            rec = {"ticket": tid, "text": text, "patterns": reading(heur), "pattern_errors": errors(tid, reading(heur))}
            try:
                data, usage, dt = await ask_model(
                    http, base, key, model, text, json.loads(args.extra) if args.extra else None
                )
                merged = merge(text, heur, data)
                tok_in += int(usage.get("prompt_tokens") or 0)
                tok_out += int(usage.get("completion_tokens") or 0)
                times.append(dt)
                rec.update(
                    model_raw=data,
                    merged=reading(merged),
                    merged_errors=errors(tid, reading(merged)),
                    seconds=round(dt, 2),
                    unclear=merged.unclear,
                )
            except Exception as e:  # one failure must not stop the comparison
                rec.update(model_error=f"{type(e).__name__}: {str(e)[:200]}")
            rows.append(rec)
            flag = "  " if not rec.get("merged_errors") and not rec["pattern_errors"] else "!!"
            print(
                f"{flag} {tid}  patterns:{rec['pattern_errors'] or 'ok'}  "
                f"model:{(rec.get('model_raw') or {}).get('reason', rec.get('model_error', '?'))}  "
                f"merged:{rec.get('merged_errors', 'n/a') or 'ok'}"
                f"{'  -> person: ' + rec['unclear'] if rec.get('unclear') else ''}"
            )
    n = len(rows)
    pat_ok = sum(1 for r in rows if not r["pattern_errors"])
    called = [r for r in rows if "merged" in r]
    mer_ok = sum(1 for r in called if not r["merged_errors"])
    raw_fault_ok = sum(
        1
        for r in called
        if (r["model_raw"].get("reason") in OUR_ERROR) == bool(EXPECTED.get(r["ticket"], {}).get("fault"))
    )
    persons = sum(1 for r in called if r.get("unclear"))
    summary = {
        "model": model,
        "extra": args.extra or None,
        "tickets": n,
        "patterns_correct": pat_ok,
        "model_calls": len(called),
        "merged_correct": mer_ok,
        "model_alone_fault_correct": raw_fault_ok,
        "sent_to_person": persons,
        "tokens_in": tok_in,
        "tokens_out": tok_out,
        "seconds_median": round(sorted(times)[len(times) // 2], 2) if times else None,
        "seconds_max": round(max(times), 2) if times else None,
    }
    print("\n" + json.dumps(summary, indent=1))
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps({"summary": summary, "rows": rows}, indent=1, ensure_ascii=False))
    print(f"\nfull results: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
