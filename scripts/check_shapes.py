"""Run the Halden app's parsers over the practice-probe answers of an order (review aid).

Usage: uv run python scripts/check_shapes.py <order dir>   (e.g. ~/.vdh/work/orders/<run>__<order>)
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "templates" / "halden_desk"))

from app.world_adapter import WorldAdapter, _open_envelope


def show(obj) -> str:
    return json.dumps(asdict(obj) if is_dataclass(obj) else obj, default=str, indent=1)[:1500]


def main() -> None:
    d = Path(sys.argv[1]).expanduser()
    wa = WorldAdapter(None)
    for line in (d / "probes.jsonl").read_text().splitlines():
        r = json.loads(line)
        tool, args = r["tool"], r["args"]
        print(f"\n=== {tool} {json.dumps(args)}" + (f"  ERROR {r['error']}" if r["error"] else ""))
        if r["error"]:
            continue
        try:
            inner = _open_envelope(tool, r["result"])
        except Exception as e:
            print("  refusal:", e)
            continue
        print("  raw:", json.dumps(inner, default=str)[:600])
        if tool == "helpdesk_get_ticket":
            print("  parsed ticket:", show(wa.parse_ticket(inner, args.get("ticket_id", ""))))
        elif tool in ("payments_get_order", "payments_get"):
            print("  parsed order:", show(wa.parse_order(inner, args.get("order_id", ""))))


if __name__ == "__main__":
    main()
