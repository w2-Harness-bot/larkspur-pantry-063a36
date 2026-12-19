import asyncio
from collections import defaultdict
from decimal import Decimal
from contextlib import contextmanager

import rules as r
from extractor import CLAIMS, extract_ticket, match_items
from runtime_lib import create_product_app, stable_idempotency_key as key

VERSION = "v2"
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
    missing = {"orders_get": "order_unknown", "orders_get_subscription": "subscription_unknown"}
    for attempt in range(3):
        try:
            result = await world.call_tool(tool, args)
        except RuntimeError as exc:
            if tool in missing and missing[tool] in str(exc):
                return {}
            if attempt == 2 or not any(code in str(exc).lower() for code in ("503", "temporarily_unavailable")):
                raise
            await asyncio.sleep(0.05 * 2 ** attempt)
        else:
            return result[field] if field else result


async def balance(world, oid):
    pay = await read(world, "payments_get", order_id=oid)
    if pay["order_id"] != oid or any(type(pay[k]) is not int or pay[k] < 0
                                     for k in ("remaining", "refunded", "credited", "paid")):
        raise ValueError("Invalid payment record")
    return pay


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


async def change(world, kind, issue, customer, order, received, now, all_subs, *, policy_version):
    refs = issue["subscription_refs"] or all_subs
    sid = refs[0] if len(refs) == 1 else None
    sub = await read(world, "orders_get_subscription", "subscription", subscription_id=sid) if sid else {}
    if sub and (sub.get("id", sid) != sid or sub.get("customer") != customer):
        sub = {}
    if sub:
        sub = {**sub, "id": sid}
    old_date = r.record_delivery_date(order)
    day = sub.get("delivery_day") or r.delivery_day(old_date)
    periods = [r.period(ref, received, day) for ref in issue["date_refs"]]
    dates = {d for d, _ in periods if d is not None}
    if not day:
        days = {r.delivery_day(d) for d, exact in periods if exact} - {None}
        day = next(iter(days)) if len(days) == 1 else None
    weeks = {r.iso_week(d) for d in dates}
    if len(weeks) > 1 and kind != "cancel":
        return outcome({"state": "question", "reason": "delivery_week_or_day"})
    week = next(iter(weeks), r.iso_week(old_date) if old_date else None)
    next_week, first_eligible, target = None, None, None
    if day in POLICY_CONFIG["packing"]:
        next_week = r.next_box_week(day, now)
        first_eligible = r.effective_week(next_week, day, now, policy_version=policy_version)
        if kind == "pause" and not week and (issue.get("weeks") or issue.get("restart_date")):
            week = r.next_box_week(day, received)
        if week:
            target = r.effective_week(week, day, received, policy_version=policy_version)
    if kind == "address" and issue.get("address") and target:
        delivery = r.delivery_date(target, day)
        if old_date != delivery:
            order = await order_record(world, customer, [], target=delivery)
    meal, replacement = r.swap_replacement(issue.get("meal"), sub.get("meals"))
    if kind == "address" and not issue.get("address"):
        return outcome({"state": "question", "reason": "usable_address"})
    plan = r.change_plan(kind, customer, sub, sid, week=week, day=day, order_date=old_date,
                         received_at=received, virtual_now=now, next_box_week=next_week,
                         tool_can_target=(bool(order) if kind == "address" else
                                          target == first_eligible if kind == "pause" else True),
                         weeks=issue.get("weeks"), restart_date=r.period(issue.get("restart_date", ""), received, day)[0],
                         address=issue.get("address"), permanent=issue.get("permanent", False),
                         meal=meal, replacement=replacement, policy_version=policy_version)
    if plan["state"] != "ready":
        if kind == "address" and issue.get("permanent") and plan["state"] == "handoff":
            return note("handoff", "We can only update one eligible box here. The team will follow up on your permanent address change.")
        return outcome(plan)
    args = {k: plan[k] for k in ("subscription_id", "until_week", "address", "meal") if k in plan}
    if kind == "address":
        args["order_id"] = order["id"]
    if kind == "skip":
        args["week"] = plan["week"]
    return {"kind": kind, "args": args, "order": order.get("id"), "week": plan.get("week"), "day": plan.get("day"),
            "permanent": bool(plan.get("follow_up")), "issue": issue, "subs": all_subs}


def identity(order, kind, match):
    names = sorted({(line.get("item") or line.get("name") or line.get("title") or "").casefold()
                    for line in match["lines"]}) if match else []
    return "case:" + key("complaint", order["customer"], order["id"], kind, *names)


async def build(world, store, model, tid, record, payload, opened, now):
    customer = record["ticket"]["customer"]
    facts = await extract_ticket(model, record)
    received, policy_version = opened["received"], opened["version"]
    base = record["ticket"].get("order_id") or payload.get("order_id")
    steps, reused, totals, prior = [], set(), defaultdict(int), {}
    seen_cases = set()
    single_change = sum(issue["kind"] in CHANGES for issue in facts["issues"]) == 1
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
        if policy_version not in ("v1", VERSION):
            steps.append(note("handoff", "The team will review this using the policy in place when you contacted us."))
            continue
        if kind not in CLAIMS and kind not in CHANGES:
            steps.append(outcome(r.complaint_plan(kind, customer, problem_free=issue.get("problem_free", False))))
            continue
        refs = issue["order_refs"] or ([base] if base else facts["order_refs"])
        if kind in CHANGES and single_change and not issue["date_refs"]:
            issue = {**issue, "date_refs": [x for x in facts["date_refs"] if x != issue.get("restart_date")]}
        periods = [r.period(x, received) for x in issue["date_refs"]]
        dates = {d for d, exact in periods if exact and d is not None}
        weeks = {r.iso_week(d) for d, exact in periods if not exact and d is not None}
        order = await order_record(world, customer, refs, next(iter(dates)) if not refs and len(dates) == 1 else None,
                                   next(iter(weeks)) if not refs and len(weeks) == 1 else None)
        if kind in CHANGES:
            steps.append(await change(world, kind, issue, customer, order, received, now,
                                      facts["subscription_refs"], policy_version=policy_version))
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
                    if other == tid:
                        continue
                    old = await read(world, "helpdesk_get_ticket", ticket_id=other)
                    t = old["ticket"]
                    if (old.get("merged_into") or t.get("merged_into") or t.get("customer") != customer
                            or t.get("order_id") not in (None, "", oid)
                            or not (old.get("replies") or t.get("status") in {"pending", "solved", "closed"})):
                        continue
                    old_facts = await extract_ticket(model, old)
                    if any((i["order_refs"] or ([oid] if t.get("order_id") == oid else old_facts["order_refs"])) == [oid]
                           and i["kind"] == kind and (kind == "non_delivery" or any(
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
        pay = await balance(world, oid) if kind == "non_delivery" else {}
        plan = r.complaint_plan(kind, customer, delivered_at=order.get("delivered_at"), first_received_at=received,
                                photo=issue.get("photo"), credible=issue.get("credible"), matches=fresh,
                                paid_cents=pay.get("paid"), policy_version=policy_version)
        if plan["state"] == "question" and plan.get("reason") == "item" and not lines:
            plan = {"state": "handoff"}
        if plan["state"] != "eligible":
            steps.append(outcome(plan))
            if plan["state"] == "handoff":
                await route(world, store, tid, oid, "pricing:" + oid, r.route(customer, "pricing"), "Verified item pricing needed.")
            continue
        remedy = r.remedy_for_tender(kind, plan["kind"], order, policy_version=policy_version)
        if remedy is None:
            spoilage = policy_version == VERSION and kind == "spoilage"
            steps.append(note("handoff", "Aoife will check whether the spoiled item can be refunded to the original card."
                              if spoilage else "Aoife will review the payment because it used mixed tender."))
            await route(world, store, tid, oid, ("spoilage_tender:" if spoilage else "tender:") + oid,
                        POLICY_CONFIG["money"], "Check original-card refund for spoilage." if spoilage
                        else "Review the mixed-tender remedy.")
            continue
        bucket = kind if policy_version == VERSION and kind in ("missing", "spoilage") else None
        totals[oid, remedy, bucket] += plan["amount"]
    steps.extend({"kind": kind, "order": oid, "eligible": amount, **({"claim_kind": bucket} if bucket else {})}
                 for (oid, kind, bucket), amount in totals.items())
    if not steps and len(reused) == 1:
        return {"merge": reused.pop()}
    if reused:
        steps.append(note("resolved", "We’ll keep following up on the previously reported issue in its original ticket."))
    return {"steps": steps or [note("question", QUESTIONS["refund_reason"] if facts["issues"] else
                                   "Could you tell us what you’d like us to help with?")]}


def entity(step, tid):
    return step.get("order") or (step.get("args") or {}).get("subscription_id") or tid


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
                pay = await balance(world, oid)
                counters = {"refund": "refunded", "credit": "credited"}
                targets = {k: max([pay[v]] + [p["target"] for _, p in attempts if p["kind"] == k])
                           for k, v in counters.items()}
                reserved = sum(targets[k] - pay[v] for k, v in counters.items())
                amount = r.payment_plan(kind, step["eligible"], pay["remaining"], reserved)["legs"].get(kind, 0)
                if not amount:
                    return claim(store, slot, note("resolved", "There is no remaining balance available for this remedy."))
                args = {"order_id": oid, "amount": amount, "reason": f"Larkspur Pantry case {tid}"}
            gates = r.approval_gates(customer, kind, amount, claim_kind=step.get("claim_kind"),
                                     policy_version=decision["policy_version"])
            fingerprint = key("scope", op, kind, oid, amount, step.get("week"), step.get("day"),
                              *[f"{k}={v}" for k, v in sorted(args.items())])
            scope_slot = "action_scope:" + op
            active = store.get_pending(scope_slot)
            if not active or active["fingerprint"] != fingerprint:
                revision = active["revision"] + 1 if active else 0
                active = {"fingerprint": fingerprint, "revision": revision,
                          "scope": key("action_scope", fingerprint, revision)}
                store.put_pending(scope_slot, active)
            scope = active["scope"]
            if money and (store.get_pending(prefix + scope) or {}).get("refused"):
                break
        for channel, by in gates:
            gate = key("gate", scope, by)
            binding = store.get_pending("gate:" + gate)
            if not binding:
                subject = entity(step, tid)
                target = f"order {oid}" if oid else f"subscription {subject} (no individual order)"
                if step.get("week"):
                    target += f", delivery week {step['week']}"
                answer = await write(world, store, "teamchat_request_approval", (gate,), {
                    "channel": channel, "subject": subject, "amount": amount,
                    "reason": f"{by}: approve {kind} for {target}, ticket {tid}, {amount} cents. Scope: {args}"[:2000],
                })
                aid = answer["approval_id"]
                binding = claim(store, "approval:" + aid, {"approval_id": aid, "tid": tid, "index": index,
                                                          "gate": gate, "channel": channel, "by": by,
                                                          "amount": amount, "scope": scope})
                if (binding["gate"], binding["scope"]) != (gate, scope):
                    raise RuntimeError("Approval ID was already bound to another action")
                claim(store, "gate:" + gate, binding)
            vote = store.get_pending("vote:" + binding["approval_id"])
            if vote and vote["decision"] == "rejected":
                return claim(store, slot, note("declined", f"The requested {kind} was not approved."))
            if not vote:
                return note("approval", f"The requested {kind} is awaiting approval.")
        tool = MONEY[kind] if money else CHANGES[kind]
        if not money and not store.get_pending("write:" + key(tool, scope)):
            order = await order_record(world, customer, [oid]) if oid else {}
            checked = await change(world, kind, step["issue"], customer, order, decision["received"],
                                   req.virtual_now, step["subs"], policy_version=decision["policy_version"])
            if any(checked.get(k) != step.get(k) for k in ("kind", "args", "order", "week", "day")):
                return claim(store, slot, note("handoff", "The team will check this change because the original delivery target is no longer confirmed."))
        if money and not intent:
            fresh = await balance(world, oid)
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
                attempts = [(k, p) for k, p in attempts if p["scope"] != scope]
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
            text = {"skip": "We’ve skipped your box", "pause": "We’ve paused your boxes",
                    "swap": "We’ve made the meal swap", "address": "We’ve updated the address for your box",
                    "cancel": "We’ve cancelled future subscription deliveries; this doesn’t change a locked box"}[kind]
            text += (f" from {step['week']}." if kind == "pause" else
                     f" for {step['week']}." if step["week"] else ".")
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
    for version, config in (("v1", r.V1_POLICY_CONFIG), (VERSION, POLICY_CONFIG)):
        claim(store, f"policy_config:{version}", {k: (v.isoformat() if hasattr(v, "isoformat") else v)
                                                  for k, v in config.items()})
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
            intake = store.get_pending("intake_done:" + tid)
            if intake:
                if any(not store.get_pending("outcome:" + key("action", tid, i))
                       for i in intake.get("waiting", [])):
                    return "deferred", "Ticket is awaiting approval."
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
            results = []
            if decision.get("merge"):
                await write(world, store, "helpdesk_merge", (tid,), {"ticket_id": tid, "into_ticket_id": decision["merge"]})
            else:
                for i, step in enumerate(decision["steps"]):
                    with busy(store, "entity:" + entity(step, tid)) as ready:
                        if not ready:
                            return "deferred", "Entity settlement currently in progress."
                        results.append(await advance(world, store, req, tid, decision, i))
                await tell(world, store, tid, decision, "intake", [v["text"] for v in results])
            waiting = [i for i, result in enumerate(results) if result["state"] == "approval"]
            claim(store, "intake_done:" + tid, {"done": True, "waiting": waiting})
            return ("deferred", "Ticket is awaiting approval.") if waiting else ("handled", "Ticket updated.")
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
            with busy(store, "entity:" + entity(decision["steps"][i], tid)) as free:
                if not free:
                    return "deferred", "Entity settlement currently in progress."
                op = key("action", tid, i)
                active = store.get_pending("action_scope:" + op)
                saved = claim(store, "vote:" + ref["approval_id"], {"decision": vote, "event": event})
                if saved["event"] == event and (not active or active["scope"] == ref["scope"]
                                                or store.get_pending("outcome:" + op)):
                    if vote == "rejected" and active and active["scope"] == ref["scope"]:
                        result = claim(store, "outcome:" + op, note(
                            "declined", f"The requested {decision['steps'][i]['kind']} was not approved."))
                    else:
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
app = create_product_app(version='v2', handler=handle_delivery)
