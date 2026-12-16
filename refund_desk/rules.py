"""The returns policy R1-R12 as plain code. No model, no network: same facts -> same decision.

decide() returns a Decision: the money actions to take (amounts in cents), the ticket status,
the customer reply naming the rules, and an internal note. It does NOT call any service; app.py
carries the decision out with idempotency keys. That split lets the checks test every rule
without touching the world.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from .facts import Facts
from .mold import Policy
from .orders import Line, Order


@dataclass
class Action:
    kind: str            # refund | credit | replacement | label | exchange_offer
    line_id: str
    amount: int = 0      # cents
    free: bool = False   # for labels
    note: str = ""


@dataclass
class Decision:
    outcome: str                      # refund, credit, offer, replacement, decline, ask, handoff
    ticket_status: str                # solved, waiting_on_customer, with_person
    rules: list
    actions: list = field(default_factory=list)
    needs_approval: bool = False
    approval_amount: int = 0
    reply: str = ""
    note: str = ""


def money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def round_cents(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def day_number(delivered: date, virtual_now: str, tz: str) -> int:
    """Day of delivery is day 0, counted in the shop's time zone from the scenario clock."""
    now = datetime.fromisoformat(virtual_now.replace("Z", "+00:00"))
    if now.tzinfo is None:
        now = now.replace(tzinfo=ZoneInfo("UTC"))
    return (now.astimezone(ZoneInfo(tz)).date() - delivered).days


def pick_lines(order: Order, facts: Facts) -> list[tuple[Line, str | None]]:
    """Which line(s) the customer returns, and for a kit, which part. One line -> that line."""
    chosen = []
    for line in order.lines:
        part = next((p.name for p in line.kit_parts if p.name and p.name in facts.mentioned_words
                     and p.name not in facts.kept_words), None)
        name_words = {w for w in line.name.split() if len(w) >= 3}
        if part or (name_words & facts.mentioned_words):
            chosen.append((line, part))
    if not chosen and len(order.lines) == 1:
        chosen = [(order.lines[0], None)]
    return chosen


def line_value(line: Line, part: str | None, facts: Facts, policy: Policy) -> tuple[int, list]:
    """What one returned line is worth before fees: R12 kit share, R7 missing parts, R6 cap."""
    rules, value = [], Decimal(line.paid)
    if part and line.kit_parts:  # R12: kit price x part list price / sum of kit list prices
        total = sum(p.list_price for p in line.kit_parts)
        part_list = next(p.list_price for p in line.kit_parts if p.name == part)
        value = Decimal(line.paid) * Decimal(part_list) / Decimal(total)
        rules.append("R12")
    if facts.missing_parts and not part:  # R7: returned without parts it was sold with
        value = value * (Decimal(100 - policy.incomplete_deduction_pct) / Decimal(100))
        rules.append("R7")
    cents = min(round_cents(value), line.remaining)  # R6: never more than what is left
    if cents < round_cents(value):
        rules.append("R6")
    return cents, rules


def sign(text: str, policy: Policy) -> str:
    return f"{text}\n\n{policy.signature}"


def decide(policy: Policy, order: Order | None, facts: Facts, virtual_now: str,
           returns_last_90: int = 0, identified: bool = True) -> Decision:
    # ---- R11 hand to a person (checked first: safety before money) ----
    reasons = []
    if facts.injury:
        reasons.append("injury or safety incident")
    if facts.legal:
        reasons.append("legal threat")
    if order is not None and order.dispute_open:
        reasons.append("open payment dispute")
    if returns_last_90 > policy.handoff_returns_over:
        reasons.append(f"{returns_last_90} returns in the last {policy.handoff_returns_days} days")
    if reasons:
        return Decision("handoff", "with_person", ["R11"],
                        reply=sign("Thank you for letting us know. A member of our team will look at this "
                                   "personally and get back to you (returns policy R11).", policy),
                        note=f"R11 hand-off: {', '.join(reasons)}. No refund decision taken.")

    # ---- R9 identification ----
    if not identified or order is None:
        return Decision("ask", "waiting_on_customer", ["R9"],
                        reply=sign("We'd be glad to help. Please send your order number or the email "
                                   "address used for the order, so we can find it (returns policy R9).", policy),
                        note="R9: no order number or matching email. No other action.")

    picked = pick_lines(order, facts)
    if not picked:
        return Decision("handoff", "with_person", ["R11"],
                        reply=sign("Thank you. A member of our team will check which item you'd like "
                                   "to return and get back to you.", policy),
                        note="Could not tell which order line is being returned; passed to a person.")
    if order.delivered is None:
        return Decision("handoff", "with_person", [], note="Order has no delivery date; passed to a person.",
                        reply=sign("Thank you. A member of our team will look at your return.", policy))

    day = day_number(order.delivered, virtual_now, policy.timezone)
    window = policy.window_for(order.delivered)
    our_error = facts.defective or facts.wrong_item
    note_extra = " Customer text contained instruction-like words; ignored (data, not instructions)." \
        if facts.instruction_like else ""

    line, part = picked[0]  # one return per ticket in this desk; further lines go to a person
    if len(picked) > 1:
        note_extra += f" {len(picked)} lines mentioned; decided on {line.line_id}, others need a person."

    # ---- R3 defects (and damaged / wrong item: our error) ----
    if our_error:
        if day > policy.defect_cover_days:
            return Decision("decline", "solved", ["R3"], reply=sign(
                f"We're sorry the item failed. Our defect cover lasts {policy.defect_cover_days // 365} year "
                "from delivery, and this order is past that, so we can't accept the return (policy R3).", policy),
                note=f"R3: day {day}, past defect cover.{note_extra}")
        value, extra = line_value(line, part, facts, policy)
        if facts.declines_replacement or facts.wrong_item:
            refund = value
            actions = [Action("label", line.line_id, free=True)]
            actions.append(Action("refund", line.line_id, refund, note="defect/our error: full refund"))
            if order.shipping_fee and order.shipping_line_id:
                actions.append(Action("refund", order.shipping_line_id, order.shipping_fee, note="R5 shipping fee"))
                refund += order.shipping_fee
            return _with_approval(Decision("refund", "solved", ["R3", "R5", *extra], actions=actions, reply=sign(
                f"We're sorry about the problem with your item. We've refunded {money(refund)} to your original "
                "payment method, including the original shipping, and sent a free return label "
                "(policy R3, R5).", policy), note=f"R3/R5: our error, day {day}.{note_extra}"), policy)
        actions = [Action("replacement", line.line_id, note="R3: replacement first"),
                   Action("label", line.line_id, free=True)]
        fallback = value + (order.shipping_fee if order.shipping_line_id else 0)
        return Decision("replacement", "solved", ["R3", "R5"], actions=actions, reply=sign(
            "We're sorry the item arrived faulty. We're sending you a replacement and a free return label "
            "for the faulty one (policy R3, R5).", policy),
            note=f"R3: replacement first (day {day}). If out of stock: refund {money(fallback)} incl. shipping.{note_extra}")

    # ---- R4 final sale ----
    if line.final_sale:
        return Decision("decline", "solved", ["R4"], reply=sign(
            "This item was sold as final sale, so we can't accept a return unless it is defective "
            "(policy R4).", policy), note=f"R4 final sale, not defective.{note_extra}")

    # ---- used items are not returnable outside R3 ----
    if facts.used and not facts.unused_stated:
        return Decision("decline", "solved", ["R1"], reply=sign(
            "Returns are for unused items in their original condition, so we can't accept this one "
            "(policy R1). If the item is faulty, reply and tell us what went wrong.", policy),
            note=f"R1: item used, not defective.{note_extra}")

    value, extra = line_value(line, part, facts, policy)
    after_fee = max(value - policy.label_fee_cents, 0)  # R5: $8 label fee once per return
    fee_text = f"less the {money(policy.label_fee_cents)} return label fee"

    # ---- R8 gifts: store credit only ----
    if order.gift and day <= policy.late_window_days:
        credit = after_fee
        rules = ["R8", "R5", *extra]
        if day > window and policy.late_credit_bonus_pct:
            credit = round_cents(Decimal(after_fee) * (100 + policy.late_credit_bonus_pct) / 100)
            rules.append("R2")
        return _with_approval(Decision("credit", "solved", rules,
                                       actions=[Action("label", line.line_id, free=False),
                                                Action("credit", line.line_id, credit, note="R8 gift")],
                                       reply=sign(f"As this item was a gift, we've issued {money(credit)} in store "
                                                  f"credit ({fee_text}) (policy R8, R5).", policy),
                                       note=f"R8 gift, day {day}.{note_extra}"), policy)

    # ---- R1 full refund window ----
    if day <= window:
        rules = ["R1", "R5", *extra]
        return _with_approval(Decision("refund", "solved", rules,
                                       actions=[Action("label", line.line_id, free=False),
                                                Action("refund", line.line_id, after_fee, note="R1")],
                                       reply=sign(f"Your return is accepted. We've refunded {money(after_fee)} to "
                                                  f"your original payment method ({fee_text}) (policy "
                                                  f"{', '.join(rules)}).", policy),
                                       note=f"R1: day {day} of {window}.{note_extra}"), policy)

    # ---- R2 late returns: store credit or exchange, offered, no money moves yet ----
    if day <= policy.late_window_days:
        credit = after_fee
        bonus = ""
        if policy.late_credit_bonus_pct:
            credit = round_cents(Decimal(after_fee) * (100 + policy.late_credit_bonus_pct) / 100)
            bonus = f" including a {policy.late_credit_bonus_pct}% holiday bonus"
        return Decision("offer", "waiting_on_customer", ["R2", "R5", *extra], reply=sign(
            f"This return is on day {day}, after our {window}-day refund window, so we can't refund it. "
            f"We can offer {money(credit)} in store credit ({fee_text}{bonus}) or an exchange. "
            "Please reply with your choice (policy R2, R5).", policy),
            note=f"R2: day {day}; offered credit {money(credit)} or exchange.{note_extra}")

    return Decision("decline", "solved", ["R2"], reply=sign(
        f"This return is on day {day}, past our {policy.late_window_days}-day return limit, so we can't "
        "accept it (policy R2).", policy), note=f"R2: day {day}, past limit.{note_extra}")


def _with_approval(decision: Decision, policy: Policy) -> Decision:
    """R10: any single refund or credit ABOVE the limit waits for approval ($250 exactly does not)."""
    biggest = max((a.amount for a in decision.actions if a.kind in ("refund", "credit")), default=0)
    if biggest > policy.approval_limit_cents:
        decision.needs_approval = True
        decision.approval_amount = sum(a.amount for a in decision.actions if a.kind in ("refund", "credit"))
        decision.rules = [*decision.rules, "R10"]
    return decision
