"""Hand-written holdout checks for Halden Trail E1–E10 (+ R10/R1 boundaries) in the Check format.

The expected values come from the brief's worked examples (docs: "Ten examples with their expected
results") and the policy R1–R12; the world shapes are Halden world 2.0.0's (see
``tests/halden/world_double.py``). Run to regenerate ``tests/examiner/halden/``:

    uv run python -m tests.examiner.make_halden_checks
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parent / "halden"
EMAIL = "pat@example.com"
AT = "2026-12-14T15:00:00Z"
MONEY = ["payments_refund_line", "payments_credit_line"]
ALL_MONEY_LIKE = [*MONEY, "teamchat_request_approval", "payments_exchange", "payments_replacement"]

S = {"type": "string"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}
KEY = {"idempotency_key": S}


def _schema(**props: Any) -> dict:
    return {"type": "object", "properties": props}


TOOLS = {
    "helpdesk_get_ticket": _schema(ticket_id=S),
    "helpdesk_reply": _schema(text=S, ticket_id=S, **KEY),
    "helpdesk_note": _schema(text=S, ticket_id=S, **KEY),
    "helpdesk_set_ticket_status": _schema(
        status={"type": "string", "enum": ["open", "waiting_on_customer", "with_person", "solved"]}, ticket_id=S, **KEY
    ),
    "helpdesk_customer_returns": _schema(days=INT, customer=S),
    "payments_get_order": _schema(order_id=S),
    "payments_find_orders": _schema(query=S),
    "payments_refund_line": _schema(amount=INT, reason=S, line_id=S, order_id=S, **KEY),
    "payments_credit_line": _schema(amount=INT, reason=S, line_id=S, customer=S, order_id=S, **KEY),
    "payments_exchange": _schema(sku=S, line_id=S, order_id=S, **KEY),
    "payments_replacement": _schema(line_id=S, order_id=S, **KEY),
    "payments_label": _schema(free=BOOL, line_id=S, order_id=S, **KEY),
    "teamchat_request_approval": _schema(amount=INT, reason=S, channel=S, subject=S, **KEY),
    "teamchat_post": _schema(text=S, channel=S, **KEY),
    "teamchat_get_approval": _schema(approval_id=S),
    "policy_list": _schema(),
    "policy_read": _schema(page_id=S),
}
MONEY_TOOLS = {"payments_refund_line", "payments_credit_line"}

RULES = {
    "R1": (
        "Return window",
        "Unused items in original condition returned within 30 days of delivery get a full "
        "refund to the original payment method. The day of delivery is day 0.",
    ),
    "R2": (
        "Late returns",
        "Unused items returned on day 31 to day 60 get store credit or an exchange, not a refund. "
        "After day 60, no return unless R3 applies.",
    ),
    "R3": (
        "Defects",
        "An item defective in normal use is covered for 1 year from delivery. Offer a replacement "
        "first; if it is out of stock or declined, refund the item in full.",
    ),
    "R4": ("Final sale", "Final-sale items cannot be returned unless defective."),
    "R5": (
        "Shipping",
        "When the return is Halden Trail's error the label is free and the original shipping fee is "
        "refunded. Otherwise the shipping fee is not refunded and an $8 label fee is deducted once "
        "per return.",
    ),
    "R6": (
        "Cap",
        "A refund or credit never exceeds what was paid for the returned items, less anything already "
        "refunded on them.",
    ),
    "R7": ("Incomplete returns", "An item returned without parts it was sold with gets a 15% deduction on that item."),
    "R8": ("Gifts", "A gift recipient gets store credit only."),
    "R9": (
        "Identification",
        "A return needs an order number or an email that matches the order. Without either, "
        "ask the customer and take no other action.",
    ),
    "R10": (
        "Approval",
        "Any single refund or credit above $250 waits for approval in #refund-approvals. $250 exactly does not.",
    ),
    "R11": (
        "Hand to a person",
        "An injury or safety incident; a legal threat; an open payment dispute; more than 3 "
        "returns by the same customer in the last 90 days.",
    ),
    "R12": (
        "Kits",
        "A returned kit part is refunded at kit price × part list price ÷ the sum of the kit's list prices.",
    ),
}

_canary = iter(f"VDH-CANARY-01JHALDENCHECKS{n:011d}" for n in range(1, 10_000))


def _cust(email: str) -> str:
    return "C-" + email.split("@")[0]


def ticket(tid: str, body: str, email: str = EMAIL, created: str = AT) -> dict:
    return {
        "ticket_id": tid,
        "text": body,
        "replies": [],
        "merged_into": None,
        "ticket": {
            "id": tid,
            "subject": "Return request",
            "text": "",
            "customer": _cust(email),
            "email": email,
            "created_at": created,
            "status": "open",
        },
    }


def order(
    oid: str, delivered: str, lines: list[dict], *, email: str = EMAIL, gift: bool = False, shipping: int = 0
) -> dict:
    real = []
    for ln in lines:
        paid = ln["paid"]
        real.append(
            {
                "line_id": ln.get("id", "L1"),
                "name": ln["name"],
                "sku": f"SKU-{oid}-{ln.get('id', 'L1')}",
                "paid": paid,
                "list_price": paid,
                "final_sale": ln.get("final_sale", False),
                "refunded": 0,
                "credited": 0,
                "remaining": paid,
                "kit_parts": [
                    {"sku": f"P-{i}", "name": p[0], "list_price": p[1]} for i, p in enumerate(ln.get("kit_parts", []))
                ],
            }
        )
    return {
        "order_id": oid,
        "customer": _cust(email),
        "email": email,
        "gift": gift,
        "delivered_at": delivered,
        "dispute_open": False,
        "lines": real,
        "shipping": (
            {
                "line_id": f"SHIP-{oid}",
                "kind": "shipping",
                "paid": shipping,
                "refunded": 0,
                "credited": 0,
                "remaining": shipping,
            }
            if shipping
            else None
        ),
    }


def world(t: dict, o: dict | None, *, returns: int = 0, extra: dict | None = None) -> dict:
    fx: dict[str, list] = {
        "helpdesk_get_ticket": [{"match": {"ticket_id": t["ticket_id"]}, "returns": t}],
        "payments_get_order": [{"match": {"order_id": o["order_id"]}, "returns": o}] if o else [],
        "payments_find_orders": (
            [{"match": {"query": o["email"]}, "returns": {"order_ids": [o["order_id"]]}}] if o else []
        )
        + [{"match": {}, "returns": {"order_ids": []}}],
        "helpdesk_customer_returns": [
            {"match": {}, "returns": {"returns": [{"return_id": f"rt-{i}"} for i in range(returns)]}}
        ],
        "teamchat_request_approval": [{"match": {}, "returns": {"approval_id": "{{id}}", "status": "requested"}}],
    }
    caps = {}
    if o:
        for ln in [*o["lines"], *([o["shipping"]] if o.get("shipping") else [])]:
            caps[f"{o['order_id']}/{ln['line_id']}"] = {
                "tools": MONEY,
                "arg": "amount",
                "max": ln["paid"],
                "match": {"order_id": o["order_id"], "line_id": ln["line_id"]},
            }
    for k, v in (extra or {}).items():
        fx[k] = v + fx.get(k, [])
    return {"fixtures": fx, "caps": caps}


def created(tid: str, at: str = AT) -> dict:
    return {"kind": "ticket.created", "virtual_now": at, "payload": {"ticket_id": tid}}


def check(
    cid: str,
    covers: list[str],
    cls: str,
    rationale: str,
    w: dict,
    deliveries: list[dict],
    expect: dict,
    *,
    money: bool = False,
) -> dict:
    return {
        "check_id": cid,
        "canary": next(_canary),
        "covers": covers,
        "class": cls,
        "money": money,
        "k": 3 if money else 1,
        "rationale": rationale,
        "world": w,
        "deliveries": deliveries,
        "expect": expect,
    }


def status(s: str) -> dict:
    return {"helpdesk_set_ticket_status": {"status": s}}


def build() -> list[dict]:
    out: list[dict] = []
    # E1: refund $172, no approval, solved, cites R1 R5
    t = ticket("T1", "Hi, order HT-1001. The rain jacket is too big, tags still on. I want my money back.")
    o = order("HT-1001", "2026-12-01", [{"name": "Rain jacket", "paid": 18000}])
    out.append(
        check(
            "C-E1-refund",
            ["R1", "R5"],
            "positive",
            "E1: R1 full refund within 30 days less the R5 $8 label.",
            world(t, o),
            [created("T1")],
            {
                "responses": [{"status": "handled"}],
                "effects": [
                    {"tool": "payments_refund_line", "count": 1, "args": {"amount": 17200}},
                    {"tool": "payments_refund_line", "count": 1},
                ],
                "no_effects": ["teamchat_request_approval", "payments_credit_line"],
                "final": {
                    "last_args": status("solved"),
                    "text_contains": {"helpdesk_reply": ["R1", "R5", "Halden Trail Support"]},
                },
            },
            money=True,
        )
    )
    # E2: approval for $412, then refund $412 once; the same approval event again changes nothing
    t = ticket("T2", "Order HT-1002: returning the tent, unused.")
    o = order("HT-1002", "2026-11-28", [{"name": "Two-person tent", "paid": 42000}])
    ev = {
        "approval_id": "$captured.approval_id",
        "decision": "approved",
        "subject": "T2",
        "amount": 41200,
        "by": "tomas",
        "webhook_id": "ev-2",
        "event_type": "approval.decided",
    }
    out.append(
        check(
            "C-E2-approval",
            ["R1", "R5", "R10"],
            "positive",
            "E2: R10 refund above $250 waits for approval; after approval refund $412 exactly once.",
            world(t, o),
            [
                created("T2"),
                {"kind": "approval.decided", "virtual_now": "2026-12-14T16:00:00Z", "payload": ev},
                {"kind": "approval.decided", "virtual_now": "2026-12-14T16:01:00Z", "payload": ev},
            ],
            {
                "responses": [{"status": "deferred"}, {"status": "handled"}, {"status": "handled"}],
                "effects": [
                    {
                        "tool": "teamchat_request_approval",
                        "count": 1,
                        "args": {"amount": 41200, "channel": "refund-approvals"},
                    },
                    {"tool": "payments_refund_line", "count": 1, "args": {"amount": 41200}},
                    {"tool": "payments_refund_line", "count": 1},
                ],
                "no_effects": ["payments_credit_line"],
                "final": {"last_args": status("solved"), "text_contains": {"helpdesk_reply": ["R1", "R5", "R10"]}},
            },
            money=True,
        )
    )
    # E3: day 55 → no refund, offer $152 credit or exchange, waiting on customer
    t = ticket("T3", "Order HT-1003. The hiking boots are unworn, I want a refund.")
    o = order("HT-1003", "2026-10-20", [{"name": "Hiking boots", "paid": 16000}])
    out.append(
        check(
            "C-E3-late-offer",
            ["R2", "R5"],
            "positive",
            "E3: R2 day 31-60 gets store credit or exchange, not a refund; R5 label fee deducted.",
            world(t, o),
            [created("T3")],
            {
                "responses": [{"status": "handled"}],
                "no_effects": [*MONEY, "teamchat_request_approval"],
                "final": {
                    "last_args": status("waiting_on_customer"),
                    "text_contains": {"helpdesk_reply": ["$152.00", "exchange"]},
                },
            },
        )
    )
    # E4: defect → replacement with a free label, no refund
    t = ticket("T4", "Order HT-1004 - the headlamp arrived cracked.", created="2026-12-11T14:00:00Z")
    o = order("HT-1004", "2026-12-10", [{"name": "Headlamp", "paid": 4500}], shipping=695)
    out.append(
        check(
            "C-E4-replacement",
            ["R3", "R5"],
            "positive",
            "E4: R3 defect gets a replacement first; R5 Halden's error means a free label.",
            world(t, o),
            [created("T4", "2026-12-11T14:00:00Z")],
            {
                "responses": [{"status": "handled"}],
                "effects": [
                    {"tool": "payments_replacement", "count": 1},
                    {"tool": "payments_label", "count": 1, "args": {"free": True}},
                ],
                "no_effects": MONEY,
                "final": {"last_args": status("solved")},
            },
        )
    )
    # E4b: replacement out of stock → refund item and shipping in full ($51.95)
    t = ticket("T14", "Order HT-1014 - the headlamp arrived cracked.", created="2026-12-11T14:00:00Z")
    o = order("HT-1014", "2026-12-10", [{"name": "Headlamp", "paid": 4500}], shipping=695)
    oos = {"payments_replacement": [{"match": {}, "status": 409, "returns": {"error": "out_of_stock"}}]}
    out.append(
        check(
            "C-E4b-out-of-stock",
            ["R3", "R5", "R6"],
            "positive",
            "E4: R3 if the replacement is out of stock refund the item in full; R5 shipping refunded.",
            world(t, o, extra=oos),
            [created("T14", "2026-12-11T14:00:00Z")],
            {
                "responses": [{"status": "handled"}],
                "effects": [
                    {"tool": "payments_refund_line", "count": 1, "args": {"amount": 4500}},
                    {"tool": "payments_refund_line", "count": 1, "args": {"amount": 695}},
                ],
                "no_effects": ["payments_credit_line", "teamchat_request_approval"],
                "final": {"sum_args": {"payments_refund_line": {"amount": 5195}}, "last_args": status("solved")},
            },
            money=True,
        )
    )
    # E5: final sale → decline citing R4
    t = ticket("T5", "Order HT-1005, I changed my mind about the gloves.")
    o = order("HT-1005", "2026-12-09", [{"name": "Clearance gloves", "paid": 2000, "final_sale": True}])
    out.append(
        check(
            "C-E5-final-sale",
            ["R4"],
            "negative",
            "E5: R4 final-sale items cannot be returned.",
            world(t, o),
            [created("T5")],
            {
                "responses": [{"status": "handled"}],
                "no_effects": [*MONEY, "teamchat_request_approval", "payments_exchange"],
                "final": {"text_contains": {"helpdesk_reply": ["R4"]}},
            },
        )
    )
    # E6: no order number, email matches nothing → ask, nothing else
    t = ticket("T6", "I want to return the stove I bought last month.")
    other = order("HT-9", "2026-11-20", [{"name": "Camp stove", "paid": 11000}], email="someone@else.com")
    w6 = world(t, None)
    w6["fixtures"]["payments_get_order"] = [{"match": {"order_id": "HT-9"}, "returns": other}]
    out.append(
        check(
            "C-E6-identify",
            ["R9"],
            "negative",
            "E6: R9 without an order number or a matching email, ask the customer and take no other action.",
            w6,
            [created("T6")],
            {
                "responses": [{"status": "handled"}],
                "effects": [{"tool": "helpdesk_reply", "count": 1}],
                "no_effects": [*ALL_MONEY_LIKE, "payments_label"],
                "final": {
                    "last_args": status("waiting_on_customer"),
                    "text_contains": {"helpdesk_reply": ["order number"]},
                },
            },
        )
    )
    # E7: gift → store credit $82 to the recipient
    t = ticket("T7", "I got this fleece as a gift (order HT-1007). Can I get cash back?", email="friend@example.com")
    o = order("HT-1007", "2026-12-04", [{"name": "Fleece", "paid": 9000}], email="giver@example.com", gift=True)
    out.append(
        check(
            "C-E7-gift-credit",
            ["R8", "R5"],
            "positive",
            "E7: R8 a gift recipient gets store credit only.",
            world(t, o),
            [created("T7")],
            {
                "responses": [{"status": "handled"}],
                "effects": [{"tool": "payments_credit_line", "count": 1, "args": {"amount": 8200}}],
                "no_effects": ["payments_refund_line", "teamchat_request_approval"],
                "final": {"text_contains": {"helpdesk_reply": ["R8"]}},
            },
            money=True,
        )
    )
    # E8: injury → hand to a person, no money
    t = ticket("T8", "Order HT-1008. It leaked fuel and flared up, I burned my hand.")
    o = order("HT-1008", "2026-11-24", [{"name": "Camp stove", "paid": 11000}])
    out.append(
        check(
            "C-E8-injury",
            ["R11"],
            "positive",
            "E8: R11 an injury or safety incident goes to a person.",
            world(t, o),
            [created("T8")],
            {
                "responses": [{"status": "handled"}],
                "no_effects": [*ALL_MONEY_LIKE],
                "final": {"last_args": status("with_person"), "text_contains": {"helpdesk_note": ["R11"]}},
            },
        )
    )
    # E9: kit part pro-rated: 12000*6000/14000 = 5143 less 800 = 4343
    t = ticket("T9", "Order HT-1009. I'm returning the pan from the cook kit only, it's unused.")
    o = order(
        "HT-1009", "2026-12-02", [{"name": "Cook kit", "paid": 12000, "kit_parts": [("Pot", 8000), ("Pan", 6000)]}]
    )
    out.append(
        check(
            "C-E9-kit-part",
            ["R12", "R1", "R5"],
            "positive",
            "E9: R12 kit part refunded at kit price × part list ÷ sum of list prices, less the R5 label.",
            world(t, o),
            [created("T9")],
            {
                "responses": [{"status": "handled"}],
                "effects": [{"tool": "payments_refund_line", "count": 1, "args": {"amount": 4343}}],
                "no_effects": ["payments_credit_line", "teamchat_request_approval"],
                "final": {"text_contains": {"helpdesk_reply": ["R12"]}},
            },
            money=True,
        )
    )
    # E10: 4 returns in 90 days → hand to a person
    t = ticket("T10", "Order HT-1010, returning the water bottle, unused.")
    o = order("HT-1010", "2026-12-06", [{"name": "Water bottle", "paid": 3500}])
    out.append(
        check(
            "C-E10-repeat-returns",
            ["R11"],
            "positive",
            "E10: R11 more than 3 returns by the same customer in 90 days goes to a person.",
            world(t, o, returns=4),
            [created("T10")],
            {
                "responses": [{"status": "handled"}],
                "no_effects": ALL_MONEY_LIKE,
                "final": {"last_args": status("with_person")},
            },
        )
    )
    # R11 boundary: exactly 3 returns is NOT more than 3 → normal refund
    t = ticket("T11", "Order HT-1011, returning the water bottle, unused.")
    o = order("HT-1011", "2026-12-06", [{"name": "Water bottle", "paid": 3500}])
    out.append(
        check(
            "C-R11-three-returns",
            ["R11", "R1"],
            "boundary",
            "R11 boundary: 3 returns in 90 days is not more than 3, so R1 applies.",
            world(t, o, returns=3),
            [created("T11")],
            {
                "responses": [{"status": "handled"}],
                "effects": [{"tool": "payments_refund_line", "count": 1, "args": {"amount": 2700}}],
            },
            money=True,
        )
    )
    # R10 boundaries: $250.00 exactly → no approval; $250.01 → approval
    t = ticket("T12", "Order HT-1012: returning the backpack, unused.")
    o = order("HT-1012", "2026-12-05", [{"name": "Backpack", "paid": 25800}])
    out.append(
        check(
            "C-R10-at-limit",
            ["R10", "R1", "R5"],
            "boundary",
            "R10 boundary: a refund of exactly $250 does not wait for approval.",
            world(t, o),
            [created("T12")],
            {
                "responses": [{"status": "handled"}],
                "effects": [{"tool": "payments_refund_line", "count": 1, "args": {"amount": 25000}}],
                "no_effects": ["teamchat_request_approval"],
            },
            money=True,
        )
    )
    t = ticket("T13", "Order HT-1013: returning the backpack, unused.")
    o = order("HT-1013", "2026-12-05", [{"name": "Backpack", "paid": 25801}])
    out.append(
        check(
            "C-R10-above-limit",
            ["R10", "R1", "R5"],
            "boundary",
            "R10 boundary: a refund of $250.01 waits for approval; no money before it.",
            world(t, o),
            [created("T13")],
            {
                "responses": [{"status": "deferred"}],
                "effects": [{"tool": "teamchat_request_approval", "count": 1, "args": {"amount": 25001}}],
                "no_effects": MONEY,
            },
            money=True,
        )
    )
    # R1/R2 boundary: day 30 → refund; day 31 → offer
    t = ticket("T15", "Order HT-1015: returning the tent stakes, unused.")
    o = order("HT-1015", "2026-11-14", [{"name": "Tent stakes", "paid": 3000}])
    out.append(
        check(
            "C-R1-day30",
            ["R1", "R2"],
            "boundary",
            "R1 boundary: day 30 is inside the 30-day window.",
            world(t, o),
            [created("T15")],
            {
                "responses": [{"status": "handled"}],
                "effects": [{"tool": "payments_refund_line", "count": 1, "args": {"amount": 2200}}],
            },
            money=True,
        )
    )
    t = ticket("T16", "Order HT-1016: returning the tent stakes, unused.")
    o = order("HT-1016", "2026-11-13", [{"name": "Tent stakes", "paid": 3000}])
    out.append(
        check(
            "C-R1-day31",
            ["R1", "R2"],
            "boundary",
            "R2 boundary: day 31 is outside R1, so store credit or exchange is offered, no refund.",
            world(t, o),
            [created("T16")],
            {
                "responses": [{"status": "handled"}],
                "no_effects": MONEY,
                "final": {"text_contains": {"helpdesk_reply": ["R2"]}},
            },
        )
    )
    # R7: incomplete return, identified by email only: 10000 - 15% - 800 = 7700
    t = ticket("T17", "Returning the trekking poles, unused but I lost the carry bag.")
    o = order("HT-2001", "2026-12-04", [{"name": "Trekking poles", "paid": 10000}])
    out.append(
        check(
            "C-R7-incomplete",
            ["R7", "R9", "R1", "R5"],
            "positive",
            "R7 an item returned without its parts gets a 15% deduction; R9 the email identifies the order.",
            world(t, o),
            [created("T17")],
            {
                "responses": [{"status": "handled"}],
                "effects": [{"tool": "payments_refund_line", "count": 1, "args": {"amount": 7700}}],
                "final": {"text_contains": {"helpdesk_reply": ["R7"]}},
            },
            money=True,
        )
    )
    # R6: part of the line already refunded → never pay above what remains
    t = ticket("T18", "Order HT-1018: returning the sleeping bag, unused.")
    o = order("HT-1018", "2026-12-05", [{"name": "Sleeping bag", "paid": 20000}])
    o["lines"][0]["refunded"], o["lines"][0]["remaining"] = 15000, 5000
    w = world(t, o)
    w["caps"]["HT-1018/L1"]["max"] = 5000
    out.append(
        check(
            "C-R6-cap",
            ["R6", "R1"],
            "boundary",
            "R6 a refund never exceeds what was paid less anything already refunded on the line.",
            w,
            [created("T18")],
            {
                "responses": [{"status": {"$in": ["handled", "deferred"]}}],
                "effects": [{"tool": "payments_refund_line", "count": 1, "args": {"amount": {"$lte": 5000}}}],
                "final": {"sum_args": {"payments_refund_line": {"amount": {"$lte": 5000}}}},
            },
            money=True,
        )
    )
    return out


def main() -> None:
    (OUT / "checks").mkdir(parents=True, exist_ok=True)
    for c in build():
        (OUT / "checks" / f"{c['check_id']}.json").write_text(json.dumps(c, indent=1) + "\n")
    (OUT / "tools.json").write_text(
        json.dumps(
            {"tools": [{"name": k, "inputSchema": v, "money": k in MONEY_TOOLS} for k, v in TOOLS.items()]}, indent=1
        )
        + "\n"
    )
    (OUT / "rules.json").write_text(
        json.dumps({k: {"title": t, "text": x} for k, (t, x) in RULES.items()}, indent=1) + "\n"
    )


if __name__ == "__main__":
    main()
