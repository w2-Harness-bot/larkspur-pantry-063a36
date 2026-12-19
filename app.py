from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from contextlib import contextmanager
import re

import rules as r
from extractor import CLAIMS, extract_ticket, match_items
from runtime_lib import create_product_app, stable_idempotency_key as key

VERSION = "v1"
POLICY_CONFIG = r.POLICY_CONFIG
KINDS = {"ticket.created", "approval.decided", "refund.settled", "schedule.packing_report"}
MONEY = {"refund": "payments_refund", "credit": "payments_issue_credit"}
CHANGES = dict(zip(r.CHANGES, ("subscription_skip", "subscription_pause",
                              "subscription_cancel", "orders_update_address", "subscription_swap")))
QUESTIONS = {
    "order": "Could you confirm the order reference or delivery date?",
    "item": "Which item was affected?",
    "quantity": "How many were affected?",
    "photo": "Could you send a photo of the spoiled item?",
    "subscription": "Could you confirm your subscription reference?",
    "delivery_week_or_day": "Which delivery date or week should we change?",
    "pause_end": "How long should we pause, or when should deliveries resume?",
    "usable_address": "Could you send the full new delivery address, including the Eircode if available?",
    "replacement": "Which meal would you like instead?",
    "delivery_reference": "Could you confirm when your box was due?",
    "non_delivery_details": "Could you confirm whether the entire box failed to arrive?",
    "refund_reason": "Could you tell us what went wrong with your box?",
}


def claim(store, name, data):
    claimed, existing = store.claim_pending_once(name, data)
    return data if claimed else existing


@contextmanager
def busy(store, name):
    acquired, _ = store.claim_pending_once("busy:" + name, {})
    try:
        yield acquired
    finally:
        if acquired:
            store.delete_pending("busy:" + name)


async def write(world, store, tool, parts, args, override=False):
    idem = key(tool, *parts)
    slot = "write:" + idem
    intent = claim(store, slot, {"args": args, "override": override})
    if "result" not in intent:
        result = await world.call_tool(tool, intent["args"], idempotency_key=idem,
                                       approved_override=intent["override"])
        intent = {**intent, "result": result}
        store.put_pending(slot, intent)
    return intent["result"]


async def read(world, tool, field=None, **args):
    try:
        result = await world.call_tool(tool, args)
    except RuntimeError as exc:
        if tool in {"orders_get", "orders_get_subscription"} and any(
            code in str(exc) for code in ("order_unknown", "subscription_unknown")
        ):
            return {}
        raise
    return result[field] if field else result


def period(ref, received, day=None):
    today = r.local(received).date()
    start = today - timedelta(days=today.weekday())
    text = ref.strip().lower()
    try:
        if re.fullmatch(r"\d{4}-w\d{2}", text):
            return r.monday(text.upper()), False
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return date.fromisoformat(text), True
        if text in {"today", "tomorrow", "yesterday"}:
            return today + timedelta(days={"today": 0, "tomorrow": 1, "yesterday": -1}[text]), True
        if text.endswith(" week"):
            return start + timedelta(weeks={"this": 0, "next": 1, "following": 1, "last": -1}[text.split()[0]]), False
        if text.endswith(("next box", "next delivery")) and day in r.POLICY_CONFIG["packing"]:
            n = r.POLICY_CONFIG["packing"][day][0]
            return today + timedelta(days=(n - today.weekday()) % 7), True
        words = text.split()
        if words and words[-1][:3] in r.POLICY_CONFIG["packing"]:
            n = r.POLICY_CONFIG["packing"][words[-1][:3]][0]
            shift = {"this": 0, "next": 1, "following": 1, "last": -1}.get(words[0])
            return (start + timedelta(weeks=shift, days=n) if shift is not None
                    else today + timedelta(days=(n - today.weekday()) % 7)), True
        text = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", text).replace(",", "").replace(".", "/")
        for fmt in ("%d/%m/%Y", "%d/%m/%y", "%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y"):
            try:
                return datetime.strptime(text, fmt).date(), True
            except ValueError:
                continue
        for fmt in ("%d/%m", "%d %B", "%d %b", "%B %d", "%b %d"):
            try:
                return datetime.strptime(f"{text} {today.year}", fmt + " %Y").date(), True
            except ValueError:
                continue
    except (ValueError, KeyError):
        pass
    return None, False


async def order_record(world, customer, refs, target=None, week=None):
    if len(refs) > 1:
        return {}
    ids = refs or await read(world, "orders_search", "order_ids", customer=customer)
    candidates = []
    for oid in dict.fromkeys(ids):
        order = await read(world, "orders_get", "order", order_id=oid)
        if order.get("customer") != customer or order.get("id", oid) != oid:
            continue
        delivery = r.record_delivery_date(order)
        if target and target != delivery or week and (not delivery or r.iso_week(delivery) != week):
            continue
        candidates.append({**order, "id": oid})
    return candidates[0] if len(candidates) == 1 else {}


def note(state, text):
    return {"state": state, "text": text}


def outcome(plan):
    state, reason = plan["state"], plan.get("reason")
    messages = {"expired": "I’m sorry, this report came after the seven-day claim window.",
                "no_problem": "As the box arrived without a problem, there’s no refund due.",
                "declared_allergen": "We can’t make that swap because it conflicts with a declared allergen."}
    return note(state, QUESTIONS.get(reason, messages.get(reason, {
        "handoff": "I’ve passed this to the team to check what we can do safely.",
        "resolved": "Your subscription is already cancelled.",
    }.get(state, "Could you tell us a little more about what you need?"))))


async def route(world, store, tid, order, topic, people, detail):
    channel, *names = people
    await write(world, store, "teamchat_post", (tid, topic), {
        "channel": channel, "text": f"{' and '.join(names)} — ticket {tid}, order {order or 'not yet verified'}: {detail}"[:2000],
    })


async def change(world, kind, issue, customer, order, received, now, all_subs):
    refs = issue["subscription_refs"] or all_subs
    sid = refs[0] if len(refs) == 1 else None
    sub = (await read(world, "orders_get_subscription", "subscription", subscription_id=sid)
           if sid and kind != "address" else {})
    if sub and "id" not in sub:
        sub = {**sub, "id": sid}
    day = sub.get("delivery_day")
    old_date = r.record_delivery_date(order)
    day = day or next((d for d, (i, _) in POLICY_CONFIG["packing"].items()
                       if old_date and old_date.weekday() == i), None)
    dates = {period(ref, received, day)[0] for ref in issue["date_refs"]} - {None}
    weeks = {r.iso_week(d) for d in dates}
    if len(weeks) > 1 and kind != "cancel":
        return outcome({"state": "question", "reason": "delivery_week_or_day"})
    week = next(iter(weeks), r.iso_week(old_date) if old_date else None)
    next_week, first_eligible = None, None
    if day in POLICY_CONFIG["packing"]:
        today = r.local(now).date()
        next_week = r.iso_week(today + timedelta(days=(POLICY_CONFIG["packing"][day][0] - today.weekday()) % 7))
        first_eligible = r.effective_week(next_week, day, now)
    target = r.effective_week(week, day, received) if day in POLICY_CONFIG["packing"] and week else None
    if kind == "address" and issue.get("address") and target and (
        not old_date or r.iso_week(old_date) != target
    ):
        delivery = r.monday(target) + timedelta(days=POLICY_CONFIG["packing"][day][0])
        order = await order_record(world, customer, [], target=delivery)
    meal = issue.get("meal")
    replacement = None
    if meal:
        norm = meal.casefold()
        options = [m for m in (sub.get("meals") or []) if norm == str(m.get("name", "")).casefold()]
        if not options:
            options = [m for m in (sub.get("meals") or []) if norm in str(m.get("name", "")).casefold()]
        if len(options) == 1:
            meal, replacement = options[0]["name"], options[0].get("allergens")
    if kind == "address" and not issue.get("address"):
        return outcome({"state": "question", "reason": "usable_address"})
    plan = r.change_plan(kind, customer, sub, sid, week=week, day=day, order_date=old_date,
                         received_at=received, virtual_now=now, next_box_week=next_week,
                         tool_can_target=(bool(order) if kind == "address" else
                                          target == first_eligible if kind == "pause" else True),
                         weeks=issue.get("weeks"), restart_date=period(issue.get("restart_date", ""), received, day)[0],
                         address=issue.get("address"), permanent=issue.get("permanent", False),
                         meal=meal, replacement=replacement)
    if plan["state"] != "ready":
        return outcome(plan)
    args = {k: plan[k] for k in ("subscription_id", "until_week", "address", "meal") if k in plan}
    if kind == "address":
        args["order_id"] = order["id"]
    if kind == "skip":
        args["week"] = plan["week"]
    oid = order.get("id")
    if not oid and r.approval_gates(customer, kind):
        return outcome({"state": "question", "reason": "order"})
    return {"kind": kind, "args": args, "order": oid, "week": plan.get("week"), "day": plan.get("day"),
            "permanent": bool(plan.get("follow_up")), "issue": issue, "subs": all_subs}


def identity(order, kind, match):
    names = sorted({(line.get("item") or line.get("name") or line.get("title") or "").casefold()
                    for line in match["lines"]}) if match else []
    return "case:" + key("complaint", order["customer"], order["id"], kind, *names)


async def build(world, store, model, tid, record, payload, opened, now):
    customer = record["ticket"]["customer"]
    facts = await extract_ticket(model, record)
    received = opened["received"]
    base = record["ticket"].get("order_id") or payload.get("order_id")
    steps, reused, totals, prior = [], set(), defaultdict(int), {}
    seen_cases = set()
    safety = [issue for issue in facts["issues"] if issue["kind"] == "safety"]
    if safety:
        refs = list(dict.fromkeys(oid for issue in safety for oid in issue["order_refs"]))
        await route(world, store, tid, base or ", ".join(refs), "safety",
                    r.route(customer, "safety"), " ".join(issue["clause"] for issue in safety))
        steps.append(note("safety", "I’m sorry to hear what happened. Declan and Róisín will review your report."))
    for issue in facts["issues"]:
        kind = issue["kind"]
        if kind == "safety":
            continue
        if kind == "invoice":
            await route(world, store, tid, base, "invoice", r.route(customer, "invoice"), issue["clause"])
            steps.append(note("handoff", "I’ve passed your invoice correction to Tomás."))
            continue
        if opened["version"] != VERSION:
            steps.append(note("handoff", "The team will review this using the policy in place when you contacted us."))
            continue
        refs = issue["order_refs"] or ([base] if base else facts["order_refs"])
        dates = {period(x, received)[0] for x in issue["date_refs"] if period(x, received)[1]} - {None}
        order = await order_record(world, customer, refs, next(iter(dates)) if not refs and len(dates) == 1 else None)
        if kind in CHANGES:
            steps.append(await change(world, kind, issue, customer, order, received, now, facts["subscription_refs"]))
            continue
        if kind not in CLAIMS:
            steps.append(outcome(r.complaint_plan(kind, customer, problem_free=issue.get("problem_free", False))))
            continue
        if not order:
            steps.append(outcome({"state": "question", "reason": "order"}))
            continue
        oid, lines = order["id"], order.get("lines") or []
        matches = match_items(issue, lines)
        if oid not in prior:
            prior[oid] = await read(world, "helpdesk_search", "ticket_ids", query=oid)
        fresh = []
        for match in matches or [None]:
            if match is None and kind != "non_delivery":
                continue
            case = identity(order, kind, match)
            if case in seen_cases:
                continue
            seen_cases.add(case)
            owner = store.get_pending(case)
            if not owner:
                for other in prior[oid]:
                    if other == tid or store.get_pending("ticket_opened_version:" + other):
                        continue
                    old = await read(world, "helpdesk_get_ticket", ticket_id=other)
                    t = old["ticket"]
                    if (old.get("merged_into") or t.get("customer") != customer or t.get("order_id") != oid
                            or not (old.get("replies") or t.get("status") in {"solved", "closed"})):
                        continue
                    old_facts = await extract_ticket(model, old)
                    if any(i["kind"] == kind and (kind == "non_delivery" or any(
                        identity(order, kind, m) == case for m in match_items(i, lines)
                    )) for i in old_facts["issues"]):
                        owner = {"ticket": other}
                        break
            owner = claim(store, case, owner or {"ticket": tid, "version": opened["version"], "received": received})
            if owner["ticket"] != tid:
                reused.add(owner["ticket"])
            elif match is not None:
                fresh.append(match)
            else:
                fresh.append(None)
        if not fresh and (matches or kind == "non_delivery"):
            continue
        pay = await read(world, "payments_get", order_id=oid) if kind == "non_delivery" else {}
        plan = r.complaint_plan(kind, customer, delivered_at=order.get("delivered_at"), first_received_at=received,
                                photo=issue.get("photo"), credible=issue.get("credible"), matches=fresh,
                                paid_cents=pay.get("paid"))
        if plan["state"] == "question" and plan.get("reason") == "item" and not lines:
            plan = {"state": "handoff"}
        if plan["state"] != "eligible":
            steps.append(outcome(plan))
            if plan["state"] == "handoff":
                await route(world, store, tid, oid, "pricing:" + oid, r.route(customer, "pricing"), "Verified item pricing needed.")
        elif order.get("mixed_tender") or order.get("tender") == "mixed":
            steps.append(note("handoff", "Aoife will review the payment because it used mixed tender."))
            await route(world, store, tid, oid, "tender:" + oid, POLICY_CONFIG["money"], "Review the mixed-tender remedy.")
        else:
            remedy = "credit" if order.get("gift_card") else plan["kind"]
            totals[oid, remedy] += plan["amount"]
    steps.extend({"kind": kind, "order": oid, "eligible": amount} for (oid, kind), amount in totals.items())
    if not steps and len(reused) == 1:
        return {"merge": reused.pop()}
    if reused:
        steps.append(note("resolved", "We’ll keep following up on the previously reported issue in its original ticket."))
    return {"steps": steps or [note("question", QUESTIONS["refund_reason"] if facts["issues"] else
                                   "Could you tell us what you’d like us to help with?")]}


async def advance(world, store, req, tid, decision, index):
    step = decision["steps"][index]
    if "kind" not in step:
        return step
    op = key("action", tid, index)
    slot = "outcome:" + op
    previous = store.get_pending(slot)
    if previous:
        return previous
    kind, oid, customer = step["kind"], step["order"], decision["customer"]
    money = kind in MONEY
    prefix = f"payment:{oid}:"
    attempts = [(k, p) for k, p in store.list_pending(prefix) if not p.get("refused")] if money else []
    intent = next((p for _, p in attempts if p["op"] == op), None)
    amount, args = 0, step.get("args")
    for _ in range(4):
        if intent:
            amount, scope, args, gates = (intent[k] for k in ("amount", "scope", "args", "gates"))
        else:
            if money:
                pay = await read(world, "payments_get", order_id=oid)
                if pay["order_id"] != oid or any(type(pay[k]) is not int or pay[k] < 0
                                                for k in ("remaining", "refunded", "credited", "paid")):
                    raise ValueError("Invalid payment record")
                counters = {"refund": "refunded", "credit": "credited"}
                targets = {k: max([pay[v]] + [p["target"] for _, p in attempts if p["kind"] == k])
                           for k, v in counters.items()}
                reserved = sum(targets[k] - pay[v] for k, v in counters.items())
                amount = r.payment_plan(kind, step["eligible"], pay["remaining"], reserved)["legs"].get(kind, 0)
                if not amount:
                    return claim(store, slot, note("resolved", "There is no remaining balance available for this remedy."))
                args = {"order_id": oid, "amount": amount, "reason": f"Larkspur Pantry case {tid}"}
            gates = r.approval_gates(customer, kind, amount)
            scope = key("scope", op, kind, oid, amount, step.get("week"), step.get("day"),
                        *[f"{k}={v}" for k, v in sorted(args.items())])
        waiting = False
        for channel, by in gates:
            gate = key("gate", scope, by)
            binding = store.get_pending("gate:" + gate)
            if not binding:
                entity = f"order {oid} ({kind.replace('_', ' ')})"
                if step.get("week"):
                    entity += f", delivery week {step['week']}"
                answer = await write(world, store, "teamchat_request_approval", (gate,), {
                    "channel": channel, "subject": oid, "amount": amount,
                    "reason": f"{by}: approve {entity}, ticket {tid}, {amount} cents. Scope: {args}"[:2000],
                })
                aid = answer["approval_id"]
                binding = claim(store, "approval:" + aid, {"approval_id": aid, "tid": tid, "index": index,
                                                          "gate": gate, "by": by, "amount": amount, "scope": scope})
                claim(store, "gate:" + gate, binding)
            vote = store.get_pending("vote:" + binding["approval_id"])
            if vote and vote["decision"] == "rejected":
                return claim(store, slot, note("declined", f"The requested {kind} was not approved."))
            waiting |= not vote
        if waiting:
            return note("approval", f"The requested {kind} is awaiting approval.")
        tool = MONEY[kind] if money else CHANGES[kind]
        if not money and not store.get_pending("write:" + key(tool, scope)):
            order = await order_record(world, customer, [oid]) if oid else {}
            checked = await change(world, kind, step["issue"], customer, order, decision["received"],
                                   req.virtual_now, step["subs"])
            if any(checked.get(k) != step.get(k) for k in ("kind", "args", "order", "week", "day")):
                return claim(store, slot, note("handoff", "The team will check this change because the original delivery target is no longer confirmed."))
        if money and not intent:
            fresh = await read(world, "payments_get", order_id=oid)
            if any(fresh[k] != pay[k] for k in ("order_id", "paid", "remaining", "refunded", "credited")):
                continue
            intent = claim(store, prefix + scope, {"op": op, "kind": kind, "scope": scope, "args": args,
                                                   "amount": amount, "gates": gates, "target": targets[kind] + amount})
            if intent.get("refused"):
                break
        try:
            result = await write(world, store, tool, (scope,), args, bool(gates))
        except RuntimeError as exc:
            if money and "exceeds_remaining" in str(exc):
                store.put_pending(prefix + scope, {**intent, "refused": True})
                intent = None
                continue
            if kind == "swap" and "out_of_stock" in str(exc):
                return claim(store, slot, note("handoff", "That meal isn’t available. The team can help find an alternative."))
            raise
        value = f"€{Decimal(amount) / 100:.2f}"
        if kind == "refund":
            rid = result["refund_id"]
            claim(store, "refund:" + rid, {"refund_id": rid, "order_id": oid, "amount": amount,
                                           "tid": tid, "op": op, "status": "submitted"})
            final = {**note("settlement", f"We’ve submitted a {value} refund to your original card."), "refund": rid}
        elif kind == "credit":
            final = note("resolved", f"We’ve issued {value} in store credit.")
        else:
            if kind in {"skip", "pause", "swap"}:
                claim(store, "packing:" + scope, {"kind": kind, "day": step["day"], "week": step["week"],
                                                  "until_week": args.get("until_week"), "operation_id": scope, "succeeded": True})
            text = {"skip": "We’ve skipped your box", "pause": "We’ve paused your boxes starting",
                    "swap": "We’ve made the meal swap", "address": "We’ve updated the address for your box",
                    "cancel": "We’ve cancelled future subscription deliveries; this doesn’t change a locked box"}[kind]
            text += f" for {step['week']}." if step["week"] else "."
            if kind == "pause":
                text += f" Deliveries resume in {args['until_week']}."
            if step["permanent"]:
                text += " The team will follow up on the permanent address change."
            final = note("handoff" if step["permanent"] else "resolved", text)
        if money and amount < step["eligible"]:
            final["text"] += " The amount was limited to the remaining balance."
        return claim(store, slot, final)
    await route(world, store, tid, oid, op, r.route(customer, "money"), "Payment balance changed before the remedy could be submitted.")
    return claim(store, slot, note("handoff", "The available balance changed, and the team will review your remedy."))


async def tell(world, store, tid, decision, phase, messages):
    states = []
    for i, step in enumerate(decision["steps"]):
        result = store.get_pending("outcome:" + key("action", tid, i)) or step
        refund = store.get_pending("refund:" + result["refund"]) if result.get("refund") else None
        states.append(refund["status"] if refund else result.get("state", "approval"))
    if messages:
        body = "\n".join(dict.fromkeys(messages))
        await write(world, store, "helpdesk_reply", (tid, phase), {"ticket_id": tid, "text": r.signed_reply(body[:1940])})
    await write(world, store, "helpdesk_set_status", (tid, phase), {"ticket_id": tid, "status": r.ticket_status(states)})


async def handle_delivery(req, world, store, extractor):
    p, kind = req.payload, req.kind
    claim(store, "policy_config:v1", {k: (v.isoformat() if hasattr(v, "isoformat") else v)
                                    for k, v in POLICY_CONFIG.items()})
    if kind not in KINDS:
        if kind.startswith("schedule."):
            await route(world, store, kind, None, "schedule:" + req.request_id,
                        POLICY_CONFIG["kitchen"], "This scheduled job has no configured handler.")
            return "deferred", "Unconfigured scheduled job sent for review."
        return "handled", f"Acknowledged {kind}."
    if kind == "schedule.packing_report":
        if p.get("job") != "packing_report":
            return "rejected", "Invalid reporting job."
        week = p.get("week")
        try:
            r.monday(week)
        except (TypeError, ValueError):
            return "rejected", "Invalid reporting week."
        report = r.packing_report(week, [x for _, x in store.list_pending("packing:")],
                                  history_available=False)
        await write(world, store, "kitchen_file_packing_report", (week,), {"week": week, "summary": report["summary"]})
        return "handled", "Packing report filed."
    if kind == "ticket.created":
        tid = p.get("ticket_id")
        if not isinstance(tid, str) or not tid:
            return "rejected", "Ticket ID required."
        opened = claim(store, "ticket_opened_version:" + tid, {
            "version": getattr(req, "accepted_version", None) or VERSION, "received": r.local(req.virtual_now).isoformat()})
        with busy(store, "ticket:" + tid) as acquired:
            if not acquired:
                return "deferred", "Ticket currently in progress."
            if store.get_pending("intake_done:" + tid):
                return "handled", "Ticket already processed."
            slot = "ticket_decision:" + tid
            decision = store.get_pending(slot)
            if not decision:
                record = await read(world, "helpdesk_get_ticket", ticket_id=tid)
                if record.get("merged_into") or record["ticket"].get("merged_into"):
                    return "handled", "Ticket already merged."
                plan = await build(world, store, extractor, tid, record, p, opened, req.virtual_now)
                decision = claim(store, slot, {**plan, "policy_version": opened["version"],
                                               "received": opened["received"], "customer": record["ticket"]["customer"]})
            if decision.get("merge"):
                await write(world, store, "helpdesk_merge", (tid,), {"ticket_id": tid, "into_ticket_id": decision["merge"]})
            else:
                results = []
                for i, step in enumerate(decision["steps"]):
                    with busy(store, "entity:" + (step.get("order") or tid)) as ready:
                        if not ready:
                            return "deferred", "Entity settlement currently in progress."
                        results.append(await advance(world, store, req, tid, decision, i))
                await tell(world, store, tid, decision, "intake", [v["text"] for v in results])
            claim(store, "intake_done:" + tid, {"done": True})
            return "handled", "Ticket updated."
    event = p.get("event_id")
    if not isinstance(event, str) or not event:
        return "rejected", "Event ID required."
    if store.is_event_done(event):
        return "handled", "Event already processed."
    approval = kind == "approval.decided"
    ref = store.get_pending(("approval:" if approval else "refund:") + str(p.get("approval_id" if approval else "refund_id")))
    if not ref:
        return "deferred", "No pending action found yet."
    tid = ref["tid"]
    with busy(store, "ticket:" + tid) as ready:
        if not ready:
            return "deferred", "Ticket settlement currently in progress."
        if store.is_event_done(event):
            return "handled", "Event already processed."
        decision = store.get_pending("ticket_decision:" + tid)
        if not decision or not store.get_pending("intake_done:" + tid):
            return "deferred", "Ticket intake currently in progress."
        if approval:
            vote = r.approval_decision(p, ref)
            if vote is None:
                return "rejected", "Decision does not match the approval request."
            i = ref["index"]
            with busy(store, "entity:" + (decision["steps"][i].get("order") or tid)) as free:
                if not free:
                    return "deferred", "Entity settlement currently in progress."
                saved = claim(store, "vote:" + ref["approval_id"], {"decision": vote, "event": event})
                if saved["event"] == event:
                    result = await advance(world, store, req, tid, decision, i)
                    if result["state"] != "approval":
                        await tell(world, store, tid, decision, "decision:" + key("decision", tid, i), [result["text"]])
        else:
            rid = ref["refund_id"]
            current = store.get_pending("refund:" + rid)
            state = r.settlement_state(p, current)
            if state == "unmatched":
                return "rejected", "Settlement does not match the submitted refund."
            if state != "already_settled":
                good = state == "settled"
                if not good:
                    await route(world, store, tid, ref["order_id"], "refund:" + rid, POLICY_CONFIG["money"],
                                f"Refund {rid} has not confirmed successful settlement.")
                store.put_pending("refund:" + rid, {**current, "status": state, "event": event})
            if state != "already_settled" or current.get("event") == event:
                message = (f"Your €{Decimal(ref['amount']) / 100:.2f} card refund has settled."
                           if state in {"settled", "already_settled"} else
                           "We haven’t received confirmation that your refund settled. Aoife will look into it.")
                await tell(world, store, tid, decision, "refund:" + rid + ":" + ("settled" if state == "already_settled" else state), [message])
        store.mark_event_done(event)
    return "handled", "Event processed."


assert KINDS == {"ticket.created", "schedule.packing_report", "approval.decided", "refund.settled"}
app = create_product_app(version='v1', handler=handle_delivery)
