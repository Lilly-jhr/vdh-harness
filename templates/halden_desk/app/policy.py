"""Halden Trail returns policy, R1–R12 plus versioned rule sets. Pure and deterministic.

Dates are virtual dates (day of delivery = day 0, windows inclusive). Money is integer cents;
percentages and kit pro-rating use Decimal ROUND_HALF_UP to the cent.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from app.model import Decision, Extracted, Money, Order, ReturnItem

SIGNATURE = "Halden Trail Support"
SHOP_TZ = ZoneInfo("America/New_York")

RULE_TITLES = {
    "R1": "30-day return window",
    "R2": "late returns",
    "R3": "defects",
    "R4": "final sale",
    "R5": "shipping and label",
    "R6": "refund cap",
    "R7": "incomplete returns",
    "R8": "gifts",
    "R9": "identification",
    "R10": "approval",
    "R11": "hand to a person",
    "R12": "kits",
}


def round_cents(d: Decimal) -> int:
    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def pct_of(cents: int, pct: float | int | str) -> int:
    return round_cents(Decimal(cents) * Decimal(str(pct)) / Decimal(100))


def dollars(cents: int) -> str:
    return f"${cents // 100:,}.{cents % 100:02d}"


def parse_day(value: str | date | datetime | None) -> date | None:
    """The shop's calendar date (US Eastern). Naive times and bare dates are already shop-local."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.astimezone(SHOP_TZ).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    try:
        return parse_day(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except ValueError:
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None


# ---------------------------------------------------------------- rule set selection -----------
def select_rule_set(policy: dict[str, Any], anchor_iso: str | None) -> dict[str, Any]:
    """Latest rule set whose effective_from <= anchor (null effective_from = from the start)."""
    sets = policy["rule_sets"]
    anchor = _ts(anchor_iso)
    chosen = sets[0]
    for rs in sets:
        eff = _ts(rs.get("effective_from"))
        if eff is None or (anchor is not None and anchor >= eff):
            chosen = rs
    return chosen


def _ts(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        from datetime import UTC

        dt = dt.replace(tzinfo=UTC)
    return dt


# ---------------------------------------------------------------- R11 ---------------------------
def hand_to_person_reasons(ex: Extracted, order: Order | None, returns_90d: int | None, params: dict) -> list[str]:
    out = []
    if ex.injury_safety:
        out.append("injury or safety incident")
    if ex.legal_threat:
        out.append("legal threat")
    if order is not None and order.dispute_open:
        out.append("open payment dispute")
    if returns_90d is not None and returns_90d > int(params.get("max_returns_90d", 3)):
        out.append(f"{returns_90d} returns in the last 90 days")
    return out


# ---------------------------------------------------------------- decision ----------------------
def window_days_for(order: Order, params: dict) -> int:
    hw = params.get("holiday_window")
    if hw and order.delivered_on is not None:
        lo, hi = parse_day(hw.get("delivered_from")), parse_day(hw.get("delivered_to"))
        if lo and hi and lo <= order.delivered_on <= hi:
            return int(hw["window_days"])
    return int(params["window_days"])


def item_value_cents(item: ReturnItem, ex: Extracted, params: dict) -> tuple[int, list[str]]:
    rules: list[str] = []
    line = item.line
    if item.part is not None and line.kit_parts:
        total_list = sum(p.list_cents for p in line.kit_parts)
        base = round_cents(Decimal(line.price_cents) * Decimal(item.part.list_cents) / Decimal(total_list))
        rules.append("R12")
    else:
        base = line.price_cents
    if ex.missing_parts:
        base -= pct_of(base, params.get("incomplete_deduction_pct", 15))
        rules.append("R7")
    return base, rules


def decide(
    order: Order,
    items: list[ReturnItem],
    ex: Extracted,
    params: dict,
    ticket_day: date,
    *,
    replacement_unavailable: bool = False,
) -> Decision:
    if order.delivered_on is None:
        return _person("the order has no delivery date, so the return window cannot be checked")
    if not items:
        return _person("could not tell which item the customer is returning")
    days = (ticket_day - order.delivered_on).days
    window = window_days_for(order, params)
    late = int(params.get("late_window_days", 60))
    defect_days = int(params.get("defect_days", 365))
    names = ", ".join(i.label for i in items)
    detail: dict[str, Any] = {"days": days, "window_days": window, "items": names}

    # R4 final sale (unless defective)
    if not ex.halden_error and any(i.line.final_sale for i in items):
        return Decision(
            "decline",
            ["R4"],
            "solved",
            _reply(
                f"Thank you for getting in touch about the {names}. It was sold as final sale, "
                "so under our final-sale rule (R4) we cannot accept a return unless the item is "
                "defective."
            ),
            detail=detail,
        )

    if ex.halden_error:
        # R3 cover is 1 year; a claim that something "arrived broken" years later gets the same limit
        if days > defect_days and ex.reason in ("defective", "damaged_on_arrival"):
            return Decision(
                "decline",
                ["R3"],
                "solved",
                _reply(
                    f"Thank you for telling us about the {names}. Our defect cover (R3) lasts 1 year "
                    "from delivery, and this order was delivered more than a year ago, so we cannot "
                    "replace or refund it."
                ),
                detail=detail,
            )
        value, extra = _values(items, ex, params)
        refund = _cap(items, value) + order.shipping_cents
        rules = ["R3", "R5", *extra]
        if not replacement_unavailable and not ex.declines_replacement:
            return Decision(
                "replacement",
                rules,
                "solved",
                _reply(
                    f"Sorry the {names} let you down. Under our defect rule (R3) we are sending you a "
                    "replacement, and under R5 your return label is free."
                ),
                fallback_refund_cents=refund,
                detail=detail,
            )
        money_action = "credit" if order.gift else "refund"
        if order.gift:
            rules.append("R8")
        return _money(
            money_action,
            rules,
            refund,
            items,
            order,
            params,
            detail,
            ship=order.shipping_cents,
            why=(
                "Under our defect rule (R3) a replacement was not possible, so we are "
                f"{'crediting' if order.gift else 'refunding'} the item in full, and under R5 the "
                "original shipping fee is included and the label is free."
            ),
        )

    if ex.condition == "used":
        return Decision(
            "decline",
            ["R1"],
            "solved",
            _reply(
                f"Thank you for getting in touch about the {names}. Our return window (R1) covers "
                "unused items in original condition, so we cannot accept a used item back unless "
                "it is defective."
            ),
            detail=detail,
        )

    label = int(params.get("label_fee_cents", 800))
    value, extra = _values(items, ex, params)
    capped = _cap(items, value)

    if days <= window:
        if order.gift:
            return _money(
                "credit",
                ["R8", "R5", "R6", *extra],
                capped - label,
                items,
                order,
                params,
                detail,
                label=label,
                why=(
                    "As the item was a gift, under R8 we can offer store credit only. "
                    f"Under R5 the {dollars(label)} return label fee is deducted."
                ),
            )
        if ex.wants == "exchange":
            return Decision(
                "exchange",
                ["R1"],
                "solved",
                _reply(f"We are arranging an exchange for the {names} under our return window (R1)."),
                detail=detail,
            )
        action = "credit" if ex.wants == "credit" else "refund"
        return _money(
            action,
            ["R1", "R5", "R6", *extra],
            capped - label,
            items,
            order,
            params,
            detail,
            label=label,
            why=(
                f"Your return is within our {window}-day window (R1). Under R5 the {dollars(label)} "
                "return label fee is deducted."
            ),
        )

    if days <= late:
        bonus = params.get("late_credit_bonus_pct", 0) or 0
        base = capped - label
        if base <= 0:  # nothing is left after the label fee: no negative or zero offers
            return Decision(
                "decline",
                ["R2", "R5", *extra],
                "solved",
                _reply(
                    f"Thank you for getting in touch about the {names}. It is past our {window}-day "
                    f"refund window (R2), and after the {dollars(label)} return label fee (R5) no "
                    "store credit would remain, so we cannot offer one."
                ),
                detail=detail,
            )
        credit = base + (pct_of(base, bonus) if bonus else 0)
        detail["offer_credit_cents"] = credit
        rules = ["R2", "R5", *extra]
        if order.gift:
            rules.append("R8")
        bonus_txt = f" including a {bonus}% holiday bonus" if bonus else ""
        return Decision(
            "offer",
            rules,
            "waiting_on_customer",
            _reply(
                f"Your return of the {names} is on day {days}, after our {window}-day refund window "
                f"but within {late} days, so under R2 we can offer store credit of {dollars(credit)}"
                f"{bonus_txt} (after the {dollars(label)} label fee, R5) or an exchange. Please "
                "reply to let us know which you prefer."
            ),
            amount_cents=credit,
            detail=detail,
        )

    return Decision(
        "decline",
        ["R2"],
        "solved",
        _reply(
            f"Thank you for getting in touch about the {names}. It was delivered {days} days ago, and "
            f"under R2 we cannot accept returns after day {late} unless the item is defective (R3)."
        ),
        detail=detail,
    )


def _values(items: list[ReturnItem], ex: Extracted, params: dict) -> tuple[dict[str, int], list[str]]:
    per_line: dict[str, int] = {}
    rules: list[str] = []
    for it in items:
        v, r = item_value_cents(it, ex, params)
        per_line[it.line.id] = per_line.get(it.line.id, 0) + v
        rules += [x for x in r if x not in rules]
    return per_line, rules


def _cap(items: list[ReturnItem], per_line: dict[str, int]) -> int:
    lines = {i.line.id: i.line for i in items}
    for lid, v in list(per_line.items()):
        per_line[lid] = min(v, lines[lid].remaining_cents)  # R6
    return sum(per_line.values())


def _money(
    action: str,
    rules: list[str],
    amount: int,
    items: list[ReturnItem],
    order: Order,
    params: dict,
    detail: dict,
    *,
    why: str,
    label: int = 0,
    ship: int = 0,
) -> Decision:
    amount = max(0, amount)
    per_line, _ = _values(items, Extracted(missing_parts="R7" in rules), params)
    _cap(items, per_line)
    splits = [Money(lid, v) for lid, v in sorted(per_line.items(), key=lambda kv: -kv[1])]
    fee = label  # the label fee once per return, taken across lines so no split goes negative
    for sp in splits:
        take = min(fee, sp.amount_cents)
        sp.amount_cents -= take
        fee -= take
    if ship:
        splits.append(Money("__shipping__", ship))
    splits = [s for s in splits if s.amount_cents > 0]
    limit = int(params.get("approval_limit_cents", 25000))
    needs = amount > limit
    rules = list(dict.fromkeys(rules + (["R10"] if needs else [])))
    names = ", ".join(i.label for i in items)
    verb = "refund" if action == "refund" else "store credit"
    if amount == 0:
        return Decision(
            "decline",
            rules,
            "solved",
            _reply(f"Under our refund cap (R6) nothing remains to {verb} on the {names}."),
            detail=detail,
        )
    if "R12" in rules:
        why += " A kit part is valued at its share of the kit price by list price (R12)."
    if "R7" in rules:
        why += (
            f" Because parts it was sold with are missing, {params.get('incomplete_deduction_pct', 15)}% is "
            "deducted on that item (R7)."
        )
    text = f"{why} We are issuing a {verb} of {dollars(amount)} for the {names}"
    text += " to your original payment method." if action == "refund" else "."
    return Decision(
        action, rules, "solved", _reply(text), amount_cents=amount, splits=splits, needs_approval=needs, detail=detail
    )


def _person(why: str) -> Decision:
    return Decision("hand_to_person", ["R11"], "with_person", None, note=f"Handed to a person: {why}.")


def _reply(body: str) -> str:
    return f"Hello,\n\n{body}\n\n{SIGNATURE}"


def rejected_reply(action: str = "refund") -> str:
    what = "store credit" if action == "credit" else "refund"
    return _reply(
        f"Thank you for your patience. The {what} for your return needs approval above our limit (R10), "
        "and it was not approved. A member of our team will contact you about the next steps."
    )


def approval_reply(decision_reply: str, rules: list[str]) -> str:
    if "R10" in rules and "(R10)" not in decision_reply:
        return decision_reply.replace(
            f"\n\n{SIGNATURE}",
            f" This was approved by our team as required for amounts over our approval limit (R10).\n\n{SIGNATURE}",
        )
    return decision_reply


def ask_identification_reply() -> str:
    return _reply(
        "Thanks for your message. To look into your return we need your order number, or the email "
        "address the order was placed with (R9). Please reply with either one."
    )


def which_item_reply(names: list[str]) -> str:
    return _reply(
        "Thanks for your message. Which item would you like to return? Your order has: " + ", ".join(names) + "."
    )
