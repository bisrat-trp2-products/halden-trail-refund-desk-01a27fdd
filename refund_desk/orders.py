"""Turn the payments_get_order answer into one clean shape. The world's field names are
read from several likely spellings, so a small naming difference does not break a decision.
All money in cents."""

from dataclasses import dataclass, field
from datetime import date, datetime


def _pick(d: dict, *names, default=None):
    for n in names:
        if isinstance(d, dict) and n in d and d[n] is not None:
            return d[n]
    return default


def cents(value) -> int:
    """The world uses minor units (cents). Accept int cents, or {"amount": ...} wrappers."""
    if isinstance(value, dict):
        value = _pick(value, "amount", "cents", "value", default=0)
    if value is None:
        return 0
    return int(round(float(value)))


def to_date(value) -> date | None:
    if not value:
        return None
    s = str(value)
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date() if "T" in s else date.fromisoformat(s[:10])
    except ValueError:
        return None


@dataclass
class KitPart:
    name: str
    list_price: int


@dataclass
class Line:
    line_id: str
    name: str
    sku: str
    paid: int
    list_price: int
    final_sale: bool
    refunded: int
    credited: int
    remaining: int
    kit_parts: list = field(default_factory=list)


@dataclass
class Order:
    order_id: str
    customer: str
    email: str
    gift: bool
    dispute_open: bool
    delivered: date | None
    shipping_fee: int
    shipping_line_id: str | None
    lines: list


def _is_shipping(ln: dict) -> bool:
    return (str(ln.get("sku", "")).lower() == "shipping"
            or str(ln.get("line_id", "")).upper() in ("SHIP", "SHIPPING"))


def parse_order(raw: dict) -> Order:
    o = _pick(raw, "order", default=raw) or {}
    lines = []
    raw_lines = _pick(o, "lines", "items", default=[]) or []
    if isinstance(raw_lines, dict):            # Halden: {"L1": {...}, "SHIP": {...}} keyed by line id
        raw_lines = [{"line_id": k, **v} if isinstance(v, dict) else {} for k, v in raw_lines.items()]
    ship_from_lines = None
    for ln in raw_lines:
        if not isinstance(ln, dict):
            continue
        if _is_shipping(ln):                   # Halden: shipping is a line (sku "shipping", id "SHIP")
            ship_from_lines = ln
            continue
        paid = cents(_pick(ln, "paid", "price_paid", "paid_cents", "amount_paid", default=0))
        refunded = cents(_pick(ln, "refunded", "refunded_cents", default=0))
        credited = cents(_pick(ln, "credited", "credited_cents", default=0))
        remaining = cents(_pick(ln, "remaining", "remaining_cents", default=paid - refunded - credited))
        parts = [KitPart(str(_pick(p, "name", "sku", default="")).lower(), cents(_pick(p, "list_price", "list", default=0)))
                 for p in (_pick(ln, "kit_parts", "parts", default=[]) or [])]
        lines.append(Line(
            line_id=str(_pick(ln, "line_id", "id", default="")),
            name=str(_pick(ln, "name", "title", "description", default="")).lower(),
            sku=str(_pick(ln, "sku", default="")),
            paid=paid, list_price=cents(_pick(ln, "list_price", default=paid)),
            final_sale=bool(_pick(ln, "final_sale", "is_final_sale", default=False)),
            refunded=refunded, credited=credited, remaining=remaining, kit_parts=parts))
    ship = _pick(o, "shipping", "shipping_line", default=None)
    if ship is None and ship_from_lines is not None:
        ship = {"line_id": ship_from_lines.get("line_id"),
                "amount": _pick(ship_from_lines, "remaining", "paid", default=0)}
    ship_fee = cents(ship) if ship is not None else cents(_pick(o, "shipping_fee", "shipping_cents", default=0))
    ship_id = _pick(ship, "line_id", "id") if isinstance(ship, dict) else None
    return Order(
        order_id=str(_pick(o, "order_id", "id", default="")),
        customer=str(_pick(o, "customer", "customer_id", default="")),
        email=str(_pick(o, "email", "customer_email", default="")).lower(),
        gift=bool(_pick(o, "gift", "is_gift", default=False)),
        dispute_open=bool(_pick(o, "dispute_open", "open_dispute", "dispute", default=False)),
        delivered=to_date(_pick(o, "delivered_at", "delivery_date", "delivered_on", "delivered", default=None)),
        shipping_fee=ship_fee, shipping_line_id=str(ship_id) if ship_id else None, lines=lines)
