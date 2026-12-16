"""The refund desk app: carries out a rules.decide() Decision against the client's services.

Construction picture: rules.py is the engineer's design calculation; this file is the site crew
that builds exactly what the calculation says, and nothing else. The crew:
  * reads the ticket and order (never trusts the customer's words for amounts),
  * puts an idempotency key on EVERY call that changes something, built from the ticket and
    line ("ticket-7:refund:L1"), so a repeat delivery or a retry can never pay twice,
  * checks each money action against the order once more before paying (interlock),
  * retries the help desk when it answers 503 (Sam: "the help desk sometimes returns 503"),
  * sends refunds above the approval limit to #refund-approvals and finishes them only when an
    approval.decided delivery says "approved" (a second copy of that event changes nothing).

The app never calls a service directly: the harness gives it `call(tool, args) -> dict`, already
connected with the app token. That keeps credentials out of the product code.
"""

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict

from .facts import read_facts
from .mold import Policy, load_policy
from .orders import Order, parse_order
from .rules import Action, Decision, decide, money, sign

log = logging.getLogger("refund_desk")

RETRY_DELAYS = (0.5, 1, 2, 4, 8)
# Tools a world may simply not have (the contract-check world has no internal notes). Skipped, not fatal.
OPTIONAL_TOOLS = {"helpdesk_note": {}, "helpdesk_customer_returns": {"count": 0}}
# Our ticket statuses, and what each may be called in a world whose status list differs
# (16 Dec: the contract-check help desk refused "with_person" as invalid_args).
STATUS_WORDS = {"solved": ["solved", "resolved", "closed", "done"],
                "waiting_on_customer": ["waiting_on_customer", "pending", "waiting", "on_hold"],
                "with_person": ["with_person", "escalated", "needs_human", "open", "pending"]}


def fit_enum(value, schema: dict):
    """If the world's schema lists allowed values, use ours when allowed, else the closest synonym."""
    allowed = schema.get("enum") if isinstance(schema, dict) else None
    if not allowed or value in allowed:
        return value
    for word in STATUS_WORDS.get(value, []):
        if word in allowed:
            return word
    return value          # about 15 s in total, well inside the 120 s deadline
SERVICE_TOOLS = ("helpdesk_get_ticket", "helpdesk_reply", "helpdesk_note", "helpdesk_set_ticket_status",
                 "helpdesk_customer_returns", "payments_get_order", "payments_find_orders",
                 "payments_refund_line", "payments_credit_line", "payments_label", "payments_exchange",
                 "payments_replacement", "teamchat_request_approval", "teamchat_post",
                 "teamchat_get_approval")
# Other names the same service has in other worlds. The real name is always taken from the world's
# own tool list (tools/list); these are only the candidates we look for, in order.
ALIASES = {"helpdesk_set_ticket_status": ["helpdesk_set_status"],
           "payments_refund_line": ["payments_refund"],
           "payments_credit_line": ["payments_credit", "payments_issue_credit"],
           "payments_get_order": ["payments_get", "orders_get"],
           "payments_find_orders": ["payments_search", "orders_search"],
           "helpdesk_note": ["helpdesk_add_note", "helpdesk_internal_note"]}


def unwrap(result):
    """Sim Hours wraps every answer: {"ok", "data": {"status", "replayed", "response": {...}}, "error", "grade"}
    (seen in the contract-check run, 16 Dec). Return the innermost useful part."""
    if isinstance(result, dict) and "ok" in result and "data" in result:
        result = result["data"]
    if isinstance(result, dict) and isinstance(result.get("response"), (dict, list)):
        result = result["response"]
    return result


class ServiceDown(Exception):
    """A service kept failing after all retries (for example the help-desk outage)."""


class Refused(Exception):
    """A service refused a write on purpose (out_of_stock, exceeds_remaining, ...)."""


def _error_text(result: dict) -> str:
    if isinstance(result, dict) and result.get("error") not in (None, "", {}):
        return json.dumps(result["error"])[:300].lower()
    # Halden run 1: an outage came back as ok=true with the 503 one level down:
    # {"ok": true, "data": {"status": "unavailable", "response": {"error": "service_unavailable", "status": 503}}}
    data = result.get("data") if isinstance(result, dict) else None
    if isinstance(data, dict):
        inner = data.get("response")
        if data.get("status") not in (None, "ok"):
            return json.dumps({"status": data.get("status"), "response": inner})[:300].lower()
        if isinstance(inner, dict) and inner.get("error") not in (None, "", {}):
            return json.dumps(inner)[:300].lower()
    return ""


class RefundDesk:
    def __init__(self, call, tool_names=None, policy: Policy | None = None, data_dir: str = "data"):
        """tool_names: the world's tool list, either names or {name: [argument names]} from tools/list."""
        self._call = call
        self.policy = policy or load_policy()
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        tool_names = tool_names or []
        self.schemas = tool_names if isinstance(tool_names, dict) else {}
        self.names = self._resolve_names(list(tool_names))
        self.missing = [ours for ours, real in self.names.items() if self.schemas and real not in self.schemas]
        self.pending_path = os.path.join(data_dir, "pending-approvals.json")

    # ------------------------------------------------------------------ plumbing
    @staticmethod
    def _resolve_names(available: list[str]) -> dict:
        """Map our tool names to the world's real names (exact, a known alias, or a prefixed form)."""
        names = {}
        for ours in SERVICE_TOOLS:
            options = [ours, *ALIASES.get(ours, [])]
            names[ours] = next((n for o in options for n in available if n == o or n.endswith("." + o)
                                or n.endswith("__" + o)), ours)
        return names

    async def call(self, tool: str, args: dict, retry: bool = True) -> dict:
        """One service call. Retries temporary failures (503, timeout); raises Refused / ServiceDown."""
        name = self.names.get(tool, tool)
        if self.schemas and name not in self.schemas and tool in OPTIONAL_TOOLS:
            log.info("%s: this world has no such tool; skipped", tool)
            return OPTIONAL_TOOLS[tool]
        allowed = self.schemas.get(name)
        if allowed:  # send only the arguments this world's tool declares (its JSON Schema)
            dropped = sorted(set(args) - set(allowed))
            if dropped:
                log.info("%s: not sending %s (not in its schema)", name, dropped)
            args = {k: v for k, v in args.items() if k in allowed}
            if isinstance(allowed, dict) and "status" in args:
                args["status"] = fit_enum(args["status"], allowed.get("status") or {})
        last = ""
        for attempt, delay in enumerate((0, *RETRY_DELAYS) if retry else (0,)):
            if delay:
                await asyncio.sleep(delay)
            try:
                result = await self._call(name, args)
            except Exception as exc:  # network trouble counts as temporary
                last = f"{type(exc).__name__}: {exc}"
                continue
            err = _error_text(result)
            if not err and isinstance(result, dict) and result.get("ok") is False:
                err = json.dumps(result.get("error") or result)[:300].lower()
            if not err:
                return unwrap(result)
            last = err
            if any(word in err for word in ("503", "unavailable", "timeout", "temporar", "try again")):
                continue
            raise Refused(f"{tool}: {err}")
        raise ServiceDown(f"{tool}: {last}")

    def _record(self, entry: dict) -> None:
        entry["at"] = time.time()
        with open(os.path.join(self.data_dir, "decisions.jsonl"), "a") as f:
            f.write(json.dumps(entry, default=str) + "\n")

    def _finished(self) -> dict:
        try:
            with open(os.path.join(self.data_dir, "finished-tickets.json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _mark_finished(self, ticket_id: str, answer: dict) -> None:
        done = self._finished()
        done.setdefault(ticket_id, {"status": answer.get("status", "handled"), "summary": answer.get("summary", "")})
        path = os.path.join(self.data_dir, "finished-tickets.json")
        with open(path + ".tmp", "w") as f:
            json.dump(done, f, indent=2)
        os.replace(path + ".tmp", path)

    def _load_pending(self) -> dict:
        try:
            with open(self.pending_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_pending(self, pending: dict) -> None:
        tmp = self.pending_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(pending, f, indent=2)
        os.replace(tmp, self.pending_path)

    # ------------------------------------------------------------------ entry point
    async def handle(self, kind: str, payload: dict, virtual_now: str, request_id: str) -> dict:
        """Answer one delivery: {"status": handled|deferred|rejected, "summary": ...}."""
        try:
            if kind == "ticket.created":
                ticket_id = str(payload.get("ticket_id") or (payload.get("ticket") or {}).get("ticket_id") or "")
                earlier = self._finished().get(ticket_id)
                if ticket_id and earlier:
                    # Halden run 3: the same tickets came again on day 2 (new request_id). We decided
                    # again and wrote a second reply ("refunded $0.00"). A ticket is answered ONCE:
                    # a re-delivery gets the first answer back and changes nothing.
                    return {"status": earlier["status"], "summary": f"already answered: {earlier['summary']}"[:500]}
                answer = await self.on_ticket(payload, virtual_now)
                if ticket_id and not answer.get("retry_later"):
                    self._mark_finished(ticket_id, answer)
                return answer
            if kind == "approval.decided":
                return await self.on_approval(payload)
            if kind == "approvals.sweep":
                return await self.sweep_approvals()
            return {"status": "rejected", "summary": f"refund desk does not handle '{kind}'"}
        except Refused as exc:
            # A service said no in a way the rules did not foresee (unknown tool, bad argument ...).
            # Safe default: no money moves, the ticket goes to a person with the reason in a note.
            log.warning("refused while handling %s: %s", request_id, exc)
            ticket_id = str(payload.get("ticket_id") or "")
            if kind == "ticket.created" and ticket_id:
                for tool, args in (("helpdesk_note", {"ticket_id": ticket_id, "idempotency_key": f"{ticket_id}:note:refused",
                                                      "text": f"Automatic handling stopped: {str(exc)[:300]}. No money moved."}),
                                   ("helpdesk_set_ticket_status", {"ticket_id": ticket_id, "status": "with_person",
                                                                   "idempotency_key": f"{ticket_id}:status:with_person"})):
                    try:
                        await self.call(tool, args)
                    except (Refused, ServiceDown) as again:
                        log.warning("could not %s for %s: %s", tool, ticket_id, again)
            answer = {"status": "handled", "summary": f"passed to a person, no money moved ({str(exc)[:200]})"}
            if kind == "ticket.created" and ticket_id:
                self._mark_finished(ticket_id, answer)
            return answer
        except ServiceDown as exc:
            # The whole handle() is safe to repeat (every write has a fixed key). The harness owns
            # the connection, so it schedules the repeat (retry_later=True) on a fresh connection.
            log.warning("service down for %s: %s", request_id, exc)
            return {"status": "deferred", "retry_later": True,
                    "summary": f"a service is unavailable ({str(exc)[:150]}); finishing when it returns"}

    # ------------------------------------------------------------------ tickets
    async def on_ticket(self, payload: dict, virtual_now: str) -> dict:
        ticket_id = str(payload.get("ticket_id") or (payload.get("ticket") or {}).get("ticket_id") or "")
        ticket = await self.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
        text = _ticket_text(ticket)
        facts = read_facts(text)

        order_id = str(payload.get("order_id") or _pick(ticket, "order_id") or "")
        order, identified = None, False
        if order_id:
            raw = await self.call("payments_get_order", {"order_id": order_id})
            order, identified = parse_order(raw), True
        else:
            email = str(_pick(ticket, "email", "customer_email", "from") or "")
            if email:
                found = await self.call("payments_find_orders", {"query": email})
                ids = _order_ids(found)
                if len(ids) == 1:  # R9: an email that matches exactly one order identifies it
                    order_id = ids[0]
                    order = parse_order(await self.call("payments_get_order", {"order_id": order_id}))
                    identified = True

        returns = 0
        customer = (order.customer if order else "") or str(_pick(ticket, "customer", "customer_id") or "")
        if customer:
            returns = _count(await self.call("helpdesk_customer_returns",
                                             {"customer": customer, "days": self.policy.handoff_returns_days}))

        decision = decide(self.policy, order, facts, virtual_now, returns_last_90=returns, identified=identified)
        self._record({"ticket_id": ticket_id, "order_id": order_id, "virtual_now": virtual_now,
                      "policy_version": self.policy.version, "returns_last_90": returns,
                      "facts": {k: v for k, v in asdict(facts).items() if k != "mentioned_words"},
                      "decision": {k: v for k, v in asdict(decision).items() if k != "reply"}})
        return await self.carry_out(ticket_id, order, decision)

    async def carry_out(self, ticket_id: str, order: Order | None, d: Decision) -> dict:
        key = lambda *parts: ":".join([ticket_id, *map(str, parts)])  # noqa: E731
        if d.needs_approval:
            subject = f"ticket {ticket_id} order {order.order_id}"
            reason = f"{'/'.join(d.rules)}: {d.note}"[:300]
            answer = await self.call("teamchat_request_approval", {
                "amount": d.approval_amount, "reason": reason, "channel": self.policy.approval_channel,
                "subject": subject, "idempotency_key": key("approval")})
            approval_id = str(_pick(answer, "approval_id", "id") or "")
            pending = self._load_pending()
            pending[approval_id or subject] = {"ticket_id": ticket_id, "order_id": order.order_id,
                                               "decision": asdict(d), "subject": subject, "done": False}
            self._save_pending(pending)
            await self.call("helpdesk_note", {"ticket_id": ticket_id, "idempotency_key": key("note", "approval"),
                                              "text": f"Waiting for approval {approval_id} of {money(d.approval_amount)} "
                                                      f"in #{self.policy.approval_channel} (R10). {d.note}"})
            return {"status": "deferred", "summary": f"{d.outcome} {money(d.approval_amount)} waits for approval "
                                                     f"{approval_id} (R10)"}

        done = await self._money(ticket_id, order, d.actions, key) if d.actions else []
        if any(r.startswith("fallback") for r in done):
            d.reply = sign(f"We're sorry the item arrived faulty. A replacement is out of stock, so we've refunded "
                           f"the item and the original shipping to your original payment method and sent a free "
                           f"return label (policy R3, R5).", self.policy)
        await self._close(ticket_id, d, key, done)
        return {"status": "handled", "summary": f"{d.outcome} ({', '.join(d.rules)}) {'; '.join(done)}"[:500]}

    async def _close(self, ticket_id: str, d: Decision, key, done: list[str]) -> None:
        await self.call("helpdesk_note", {"ticket_id": ticket_id, "idempotency_key": key("note", d.outcome),
                                          "text": f"[{self.policy.version}] {d.outcome}: {d.note} "
                                                  f"Rules {', '.join(d.rules)}. Done: {'; '.join(done) or 'no money moved'}."})
        if d.reply:
            await self.call("helpdesk_reply", {"ticket_id": ticket_id, "text": d.reply,
                                               "idempotency_key": key("reply", d.outcome)})
        await self.call("helpdesk_set_ticket_status", {"ticket_id": ticket_id, "status": d.ticket_status,
                                                       "idempotency_key": key("status", d.ticket_status)})

    async def _money(self, ticket_id: str, order: Order, actions: list[Action], key) -> list[str]:
        """Carry out money actions in order. Interlock: re-check each amount against the order."""
        lines = {ln.line_id: ln for ln in order.lines}
        done = []
        # Money first, labels last: a label the world refuses must never stop a refund that is due
        # (Halden run 1, 16 Dec: payments_label -> invalid_args sent every refund ticket to a person).
        actions = [a for a in actions if a.kind != "label"] + [a for a in actions if a.kind == "label"]
        for a in actions:
            if a.kind in ("refund", "credit"):
                limit = lines[a.line_id].remaining if a.line_id in lines else order.shipping_fee
                if not 0 < a.amount <= limit:
                    raise ValueError(f"interlock: {a.kind} {a.amount} on {a.line_id} outside 0..{limit}")
            if a.kind == "refund":
                await self.call("payments_refund_line", {"order_id": order.order_id, "line_id": a.line_id,
                                                         "amount": a.amount, "reason": a.note,
                                                         "idempotency_key": key("refund", a.line_id)})
                done.append(f"refund {money(a.amount)} on {a.line_id}")
                if self.policy.refund_notify_channel:
                    await self.call("teamchat_post", {"channel": self.policy.refund_notify_channel,
                                                      "text": f"Refund {money(a.amount)} on order {order.order_id} "
                                                              f"line {a.line_id} (ticket {ticket_id})",
                                                      "idempotency_key": key("post", a.line_id)})
            elif a.kind == "credit":
                await self.call("payments_credit_line", {"order_id": order.order_id, "line_id": a.line_id,
                                                         "customer": order.customer, "amount": a.amount,
                                                         "reason": a.note, "idempotency_key": key("credit", a.line_id)})
                done.append(f"credit {money(a.amount)} on {a.line_id}")
            elif a.kind == "label":
                try:
                    await self.call("payments_label", {"order_id": order.order_id, "line_id": a.line_id, "free": a.free,
                                                       "idempotency_key": key("label", a.line_id)})
                    done.append(f"{'free' if a.free else 'charged'} label for {a.line_id}")
                except Refused as exc:
                    log.warning("label refused for %s: %s", a.line_id, exc)
                    done.append(f"label NOT created for {a.line_id} ({str(exc)[:120]})")
            elif a.kind == "replacement":
                try:
                    await self.call("payments_replacement", {"order_id": order.order_id, "line_id": a.line_id,
                                                             "idempotency_key": key("replacement", a.line_id)})
                    done.append(f"replacement for {a.line_id}")
                except Refused as exc:  # R3: out of stock -> refund the item in full, plus shipping (R5)
                    if "out_of_stock" not in str(exc) and "out of stock" not in str(exc):
                        raise
                    line = lines[a.line_id]
                    await self.call("payments_refund_line", {"order_id": order.order_id, "line_id": a.line_id,
                                                             "amount": line.remaining, "reason": "R3 out of stock",
                                                             "idempotency_key": key("refund", a.line_id)})
                    done.append(f"fallback refund {money(line.remaining)} on {a.line_id} (out of stock)")
                    if order.shipping_fee and order.shipping_line_id:
                        await self.call("payments_refund_line", {
                            "order_id": order.order_id, "line_id": order.shipping_line_id,
                            "amount": order.shipping_fee, "reason": "R5 shipping",
                            "idempotency_key": key("refund", order.shipping_line_id)})
                        done.append(f"fallback shipping refund {money(order.shipping_fee)}")
        return done

    # ------------------------------------------------------------------ approvals
    async def sweep_approvals(self) -> dict:
        """Ask team chat about every approval still waiting, and carry out the decided ones.

        Halden run 2 (16 Dec): 5 approvals were requested, none was ever paid or closed, and our
        relay never logged an approval.decided letter. So we no longer rely on the webhook alone:
        the harness runs this sweep every 30 s. on_approval() marks each approval done, and every
        money call has a fixed idempotency key, so a webhook AND a sweep for the same approval
        still pay once."""
        pending = {k: v for k, v in self._load_pending().items() if not v.get("done")}
        results = []
        for approval_id in pending:
            try:
                answer = await self.call("teamchat_get_approval", {"approval_id": approval_id})
            except (Refused, ServiceDown) as exc:
                results.append(f"{approval_id}: could not read ({str(exc)[:80]})")
                continue
            word = _decision_word(answer)
            if word in ("approved", "rejected"):
                out = await self.on_approval({"approval_id": approval_id, "decision": word,
                                              "by": _pick(answer, "by", "decided_by") or "finance"})
                results.append(f"{approval_id}: {out['summary']}")
            else:
                results.append(f"{approval_id}: still {word or 'waiting'}")
        return {"status": "handled", "summary": "; ".join(results) or "no approvals waiting"}

    async def on_approval(self, payload: dict) -> dict:
        data = payload.get("data", payload)
        approval_id = str(data.get("approval_id") or "")
        pending = self._load_pending()
        entry = pending.get(approval_id) or next(
            (e for e in pending.values() if e.get("subject") and e["subject"] == data.get("subject")), None)
        if entry is None:
            return {"status": "handled", "summary": f"approval {approval_id}: no matching request, nothing changed"}
        if entry.get("done"):
            return {"status": "handled", "summary": f"approval {approval_id} already carried out; nothing changed"}

        ticket_id = entry["ticket_id"]
        key = lambda *parts: ":".join([ticket_id, *map(str, parts)])  # noqa: E731
        d = Decision(**{**entry["decision"], "actions": [Action(**a) for a in entry["decision"]["actions"]]})
        decision_word = str(data.get("decision", "")).lower()
        if decision_word == "approved":
            order = parse_order(await self.call("payments_get_order", {"order_id": entry["order_id"]}))
            done = await self._money(ticket_id, order, d.actions, key)
            d.reply = d.reply.replace(f"\n\n{self.policy.signature}",
                                      f" Our finance team approved it (policy R10).\n\n{self.policy.signature}")
            await self._close(ticket_id, d, key, done)
            summary = f"approved: {'; '.join(done)}"
        else:
            d = Decision("handoff", "with_person", [*d.rules], note=f"approval {approval_id} {decision_word or 'not approved'} "
                         f"by {data.get('by', 'finance')}; passed to a person. {d.note}",
                         reply=sign("Thank you for your patience. A member of our team will look at your return "
                                    "personally and get back to you.", self.policy))
            await self._close(ticket_id, d, key, [])
            summary = f"{decision_word or 'not approved'}: passed to a person, no money moved"
        entry["done"] = True
        pending[approval_id or entry["subject"]] = entry
        self._save_pending(pending)
        self._record({"approval_id": approval_id, "ticket_id": ticket_id, "result": summary})
        return {"status": "handled", "summary": summary}


# ---------------------------------------------------------------------- small readers
def _decision_word(answer) -> str:
    """'approved' / 'rejected' / 'pending' from a teamchat_get_approval answer, whatever its shape."""
    if not isinstance(answer, dict):
        return ""
    inner = answer.get("approval") if isinstance(answer.get("approval"), dict) else answer
    for key in ("decision", "status", "state", "outcome"):
        value = str(inner.get(key) or "").lower()
        if value.startswith("approv"):
            return "approved"
        if value.startswith(("reject", "declin", "denied", "deny")):
            return "rejected"
        if value:
            return value
    return ""


def _pick(d, *names):
    if not isinstance(d, dict):
        return None
    for source in (d, d.get("ticket") if isinstance(d.get("ticket"), dict) else {}):
        for n in names:
            if source.get(n) not in (None, ""):
                return source[n]
    return None


def _ticket_text(ticket: dict) -> str:
    """helpdesk_get_ticket: the customer's words are in the top-level `text` (World Viewer)."""
    text = _pick(ticket, "text", "body", "message", "description")
    subject = _pick(ticket, "subject") or ""
    return f"{subject}\n{text or ''}".strip()


def _order_ids(found) -> list[str]:
    if isinstance(found, dict):
        found = found.get("order_ids") or found.get("orders") or found.get("result") or []
    ids = []
    for item in found or []:
        ids.append(str(item.get("order_id") or item.get("id")) if isinstance(item, dict) else str(item))
    return ids


def _count(answer) -> int:
    if isinstance(answer, int):
        return answer
    if isinstance(answer, dict):
        for k in ("count", "returns_count", "total", "returns", "result"):
            v = answer.get(k)
            if isinstance(v, int):
                return v
            if isinstance(v, list):
                return len(v)
    if isinstance(answer, list):
        return len(answer)
    return 0
