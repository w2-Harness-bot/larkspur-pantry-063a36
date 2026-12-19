import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo

V1_POLICY_CONFIG = {
    "timezone": "Europe/Dublin",
    "packing": {"tue": (1, 2), "thu": (3, 2), "sat": (5, 2)},
    "cutoff": time(18),
    "report_time": time(9),
    "complaint_days": 7,
    "card_approval_cents": 30_000,
    "office_prefix": "office-",
    "office": ("office-orders", "Tomás"),
    "money": ("accounts", "Aoife"),
    "kitchen": ("accounts", "Declan"),
    "safety": ("accounts", "Declan", "Róisín"),
    "settled_statuses": ("settled", "succeeded", "success"),
    "signature": "The Larkspur Pantry team",
}
POLICY_CONFIG = {
    **V1_POLICY_CONFIG,
    "thursday_cutoff": time(12),
    "spoilage_remedy": "refund",
    "missing_item_approval_cents": 2_000,
}
DUBLIN = ZoneInfo(POLICY_CONFIG["timezone"])
UTC = timezone.utc
CHANGES = ("skip", "pause", "cancel", "address", "swap")


def local(value):
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    if value.utcoffset() is None:
        wall = value
        value = wall.replace(tzinfo=DUBLIN)
        if value.astimezone(UTC).astimezone(DUBLIN).replace(tzinfo=None) != wall:
            raise ValueError("Nonexistent Dublin delivery time")
    return value.astimezone(DUBLIN)


def iso_week(day):
    year, week, _ = day.isocalendar()
    return f"{year:04d}-W{week:02d}"


def monday(week):
    day = date.fromisoformat(week + "-1")
    if iso_week(day) != week:
        raise ValueError("Expected canonical ISO week")
    return day


def delivery_day(order_date):
    return next((day for day, (weekday, _) in POLICY_CONFIG["packing"].items()
                 if order_date is not None and order_date.weekday() == weekday), None)


def delivery_date(week, day):
    return monday(week) + timedelta(days=POLICY_CONFIG["packing"][day][0])


def next_box_week(day, now):
    today = local(now).date()
    weekday = POLICY_CONFIG["packing"][day][0]
    return iso_week(today + timedelta(days=(weekday - today.weekday()) % 7))


def period(ref, received, day=None):
    """Return a date and whether the reference identified a day rather than a week."""
    today = local(received).date()
    start = today - timedelta(days=today.weekday())
    text = ref.strip().lower()
    shifts = {"this": 0, "next": 1, "following": 1, "last": -1}
    try:
        if re.fullmatch(r"\d{4}-w\d{2}", text):
            return monday(text.upper()), False
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return date.fromisoformat(text), True
        if text in {"today", "tomorrow", "yesterday"}:
            return today + timedelta(days={"today": 0, "tomorrow": 1, "yesterday": -1}[text]), True
        if text.endswith(" week"):
            return start + timedelta(weeks=shifts[text.split()[0]]), False
        if text.endswith(("next box", "next delivery")) and day in POLICY_CONFIG["packing"]:
            return delivery_date(next_box_week(day, received), day), True
        words = text.split()
        if words and words[-1] in ("tue", "tuesday", "thu", "thursday", "sat", "saturday"):
            named = words[-1][:3]
            shift = shifts.get(words[0])
            week = iso_week(start + timedelta(weeks=shift)) if shift is not None else next_box_week(named, received)
            return delivery_date(week, named), True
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


def cutoff(week, day, *, policy_version="v2"):
    weekday, lead = POLICY_CONFIG["packing"][day]
    hour = POLICY_CONFIG["thursday_cutoff" if day == "thu" and policy_version == "v2" else "cutoff"]
    return datetime.combine(monday(week) + timedelta(days=weekday - lead), hour, DUBLIN)


def effective_week(week, day, received_at, *, policy_version="v2"):
    deadline = cutoff(week, day, policy_version=policy_version)
    late = local(received_at).astimezone(UTC) > deadline.astimezone(UTC)
    return iso_week(monday(week) + timedelta(weeks=int(late)))


def pause_until(start_week, weeks=None, restart_date=None):
    if restart_date is not None:
        until = iso_week(restart_date)
    elif type(weeks) is int and weeks > 0:
        until = iso_week(monday(start_week) + timedelta(weeks=weeks))
    else:
        return None
    return until if monday(until) > monday(start_week) else None


def complaint_window(delivered_at, first_received_at):
    try:
        delivered = local(delivered_at)
        received = local(first_received_at).astimezone(UTC)
    except (ValueError, TypeError, AttributeError):
        return "delivery_reference"
    if received < delivered.astimezone(UTC):
        return "delivery_reference"
    deadline = delivered + timedelta(days=POLICY_CONFIG["complaint_days"])
    return "eligible" if received <= deadline.astimezone(UTC) else "expired"


def reply_deadline(received_at):
    return datetime.combine(local(received_at).date() + timedelta(days=1), time(), DUBLIN)


def signed_reply(body):
    return f"{body.rstrip()}\n\n{POLICY_CONFIG['signature']}"


def ticket_text(record):
    return record.get("ticket", {}).get("text", "").strip() or record.get("text", "").strip()


def unique_owned_order(records, customer, references=(), delivery_date=None):
    refs = set(filter(None, references))
    matches = {r["id"]: r for r in records if r.get("id") and r.get("customer") == customer
               and (not refs or refs == {r["id"]})
               and (delivery_date is None or record_delivery_date(r) == delivery_date)}
    return next(iter(matches.values())) if len(matches) == 1 else None


def record_delivery_date(order):
    try:
        return local(order.get("delivered_at")).date()
    except (ValueError, TypeError, AttributeError):
        return None


def duplicate_issues(issue_keys, prior_cases):
    """Keys encode verified customer, order, problem and item; cases are canonical."""
    ordered = list(prior_cases)
    if all(case.get("receipt_order") is not None for case in ordered):
        ordered.sort(key=lambda case: case["receipt_order"])
    owners = {}
    for case in ordered:
        for key in case["issue_keys"]:
            owners.setdefault(key, case["ticket_id"])
    reused = {key: owners[key] for key in issue_keys if key in owners}
    distinct = [key for key in issue_keys if key not in reused]
    targets = set(reused.values())
    return reused, distinct, next(iter(targets)) if not distinct and len(targets) == 1 else None


def route(customer, topic):
    if topic == "safety":
        return POLICY_CONFIG["safety"]
    if topic == "invoice" or customer.startswith(POLICY_CONFIG["office_prefix"]):
        return POLICY_CONFIG["office"]
    return POLICY_CONFIG["money" if topic in ("money", "pricing", "settlement") else "kitchen"]


def swap_replacement(meal, meals):
    """Return a unique menu name and its recorded allergens, never inferred ones."""
    if not meal:
        return None, None

    def words(name):
        aliases = dict.fromkeys(("veg", "veggie", "veggies", "vegetables"), "vegetable")
        return tuple(aliases.get(w, w) for w in re.findall(r"\w+", name.casefold()))

    menu = [(m["name"].strip(), m.get("allergens")) for m in meals or ()
            if isinstance(m.get("name"), str) and m["name"].strip()]
    exact = [m for m in menu if m[0].casefold() == meal.casefold()]
    requested = words(meal)
    if requested == ("vegetable", "option"):
        requested = ("vegetable",)
    matching = exact or [m for m in menu if words(m[0]) == requested]
    if not matching and requested:
        matching = [m for m in menu if set(requested) <= set(words(m[0]))]
    if len(matching) == 1:
        return matching[0]
    return (None, None) if matching else (meal, None)


def change_plan(kind, customer, subscription=None, named_id=None, *, week=None,
                day=None, order_date=None, received_at=None, virtual_now=None,
                tool_can_target=False, next_box_week=None, declared=None, replacement=None,
                weeks=None, restart_date=None, address=None, permanent=False, meal=None,
                policy_version="v2"):
    if kind == "invoice":
        return {"state": "handoff", "route": route(customer, "invoice")}
    if kind not in CHANGES:
        return {"state": "question", "reason": "change"}
    if kind != "address":
        if not named_id or not subscription or subscription.get("id") != named_id or subscription.get("customer") != customer:
            return {"state": "question", "reason": "subscription"}
        if kind == "cancel" and subscription.get("status") in ("canceled", "cancelled"):
            return {"state": "resolved"}
        day = subscription.get("delivery_day")
    handoff = {"state": "handoff", "route": route(customer, "kitchen")}
    if kind == "cancel":
        return {"state": "ready", "subscription_id": named_id} if tool_can_target else handoff
    if not day:
        day = delivery_day(order_date)
    week = week or (iso_week(order_date) if order_date else None)
    if not week or day not in POLICY_CONFIG["packing"]:
        return {"state": "question", "reason": "delivery_week_or_day"}
    target = effective_week(week, day, received_at, policy_version=policy_version)
    plan = {"state": "ready", "week": target, "day": day}
    if kind == "pause":
        plan["until_week"] = pause_until(target, weeks, restart_date)
        if not plan["until_week"]:
            return {"state": "question", "reason": "pause_end", "week": target}
    if kind == "address" and not address:
        return {"state": "question", "reason": "usable_address", "week": target}
    if kind == "swap":
        if not meal:
            return {"state": "question", "reason": "replacement", "week": target}
        declared = subscription.get("allergens") if declared is None else declared
        valid = lambda value: isinstance(value, (list, tuple)) and all(
            isinstance(a, str) and a.strip() for a in value)
        if not valid(declared) or (declared and not valid(replacement)):
            return {**handoff, "reason": "allergen_unknown", "week": target}
        known = {a.strip().casefold() for a in replacement or ()} if declared else set()
        if known.intersection(a.strip().casefold() for a in declared):
            return {"state": "declined", "reason": "declared_allergen", "week": target}
        tool_can_target = next_box_week == target
    deadline = cutoff(target, day, policy_version=policy_version)
    if not tool_can_target or local(virtual_now).astimezone(UTC) > deadline.astimezone(UTC):
        return {**handoff, "reason": "unsafe_target", "week": target}
    if kind == "address":
        return {**plan, "address": address, "follow_up": handoff if permanent else None}
    return {**plan, "subscription_id": named_id, **({"meal": meal} if kind == "swap" else {})}


def item_cents(matches):
    """Use runtime find_items matches against verified order lines."""
    if not matches:
        return "item", 0
    total, used = Decimal(0), set()
    for match in matches:
        qty = match.get("quantity")
        lines = [line for line in match["lines"] if line.get("kind") != "fee"]
        if not lines or any(type(line.get("qty")) is not int or line["qty"] < 1 for line in lines):
            return "pricing", 0
        ordered = sum(line["qty"] for line in lines)
        if qty is None and ordered == 1:
            qty = 1
        if type(qty) is not int or not 0 < qty <= ordered:
            return "quantity", 0
        try:
            prices = {Decimal(str(line["price"])) for line in lines}
            if any(not p.is_finite() or p < 0 for p in prices):
                return "pricing", 0
        except (KeyError, InvalidOperation):
            return "pricing", 0
        names = {line.get("item") or line.get("name") or line.get("title") for line in lines}
        if len(prices) != 1 or used & names:
            return "item", 0
        used.update(names)
        total += prices.pop() * qty
    return "eligible", int((total * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def complaint_plan(kind, customer, *, safety=False, delivered_at=None, first_received_at=None,
                   photo=False, credible=False, matches=(), paid_cents=None, problem_free=False,
                   policy_version="v2"):
    if safety or kind == "safety":
        return {"state": "handoff", "route": route(customer, "safety"), "amount": 0}
    if problem_free:
        return {"state": "declined", "reason": "no_problem"}
    if kind not in ("missing", "damage", "spoilage", "non_delivery"):
        return {"state": "question", "reason": "refund_reason"}
    window = complaint_window(delivered_at, first_received_at)
    if window != "eligible":
        return {"state": "declined" if window == "expired" else "question", "reason": window}
    if kind == "non_delivery":
        if not credible:
            return {"state": "question", "reason": "non_delivery_details"}
        verdict, amount = ("eligible", paid_cents) if type(paid_cents) is int and paid_cents >= 0 else ("pricing", 0)
    else:
        if kind == "spoilage" and not photo:
            return {"state": "question", "reason": "photo"}
        verdict, amount = item_cents(matches)
    if verdict == "pricing":
        return {"state": "handoff", "route": route(customer, "pricing")}
    if verdict != "eligible":
        return {"state": "question", "reason": verdict}
    remedy = "refund"
    if kind == "spoilage":
        remedy = POLICY_CONFIG["spoilage_remedy"] if policy_version == "v2" else "credit"
    return {"state": "eligible", "kind": remedy, "amount": amount}


def remedy_for_tender(claim_kind, remedy, order, *, policy_version="v2"):
    tender = order.get("tender")
    if order.get("mixed_tender") or tender == "mixed":
        return None
    gift_card = order.get("gift_card") or tender == "gift_card"
    if policy_version == "v2" and claim_kind == "spoilage":
        return None if gift_card or tender not in (None, "", "card") else remedy
    return "credit" if gift_card else remedy


def payment_plan(kind, eligible, remaining, in_flight=0, *, tender="card", card_remaining=None):
    """Use fresh authoritative cents; in_flight excludes amounts already reflected."""
    amount = min(eligible, max(0, remaining - in_flight))
    legs = {}
    if amount:
        if kind == "credit" or tender == "gift_card":
            legs["credit"] = amount
        elif tender == "card":
            legs["refund"] = amount
        elif tender == "mixed" and type(card_remaining) is int and 0 <= card_remaining <= remaining and not in_flight:
            card = min(card_remaining, amount)
            legs = {k: v for k, v in (("refund", card), ("credit", amount - card)) if v}
        else:
            return {"state": "handoff", "route": POLICY_CONFIG["money"]}
    return {"state": "ready" if legs else "resolved", "legs": legs, "reduced_by": eligible - amount}


def approval_gates(customer, kind, cents=0, *, claim_kind=None, policy_version="v2"):
    missing = policy_version == "v2" and claim_kind == "missing"
    needs_aoife = kind == "refund" and (
        cents > POLICY_CONFIG["missing_item_approval_cents"] if missing
        else cents >= POLICY_CONFIG["card_approval_cents"]
    )
    return tuple(POLICY_CONFIG[key] for key, required in (
        ("office", customer.startswith(POLICY_CONFIG["office_prefix"]) and (kind in CHANGES or cents > 0)),
        ("money", needs_aoife),
    ) if required)


def exact_amount(value, cents):
    if type(value) not in (int, float, Decimal):
        return False
    number = Decimal(str(value))
    return number.is_finite() and number == Decimal(cents)


def approval_decision(event, request):
    decision, flag = event.get("decision"), event.get("approved")
    approved = flag is True or (type(flag) is str and flag in ("true", "approved"))
    rejected = flag is False or (type(flag) is str and flag == "false")
    if (request and request["approval_id"] == event.get("approval_id")
            and request["by"] == event.get("by") and exact_amount(event.get("amount"), request["amount"])
            and (decision == "approved" and approved or decision == "rejected" and rejected)):
        return decision
    return None


def gate_state(records, scope, cents, channel, by):
    states = {r["status"] for r in records if (r["scope"], r["amount"], r["channel"], r["by"]) == (scope, cents, channel, by)}
    return next((s for s in ("rejected", "approved", "pending") if s in states), "request")


def settlement_state(event, refund):
    if not refund or any(event.get(k) != refund[k] for k in ("refund_id", "order_id")) or not exact_amount(event.get("amount"), refund["amount"]):
        return "unmatched"
    if refund.get("status") == "settled":
        return "already_settled"
    return "settled" if event.get("status") in POLICY_CONFIG["settled_statuses"] else "unresolved"


def ticket_status(states):
    states = set(states)
    return "open" if states & {"handoff", "unresolved", "safety"} else "pending" if not states or states - {"resolved", "declined", "settled"} else "solved"


def packing_report(week, changes, history_available=True):
    period = monday(week)
    counts = {day: dict.fromkeys(("skip", "pause", "swap"), 0) for day in POLICY_CONFIG["packing"]}
    seen = set()
    for change in changes:
        day, kind, key = change["day"], change["kind"], change["operation_id"]
        if not change["succeeded"] or key in seen or kind not in counts.get(day, {}):
            continue
        start = monday(change["week"])
        end = monday(change["until_week"]) if kind == "pause" else start + timedelta(weeks=1)
        if start <= period < end:
            seen.add(key)
            counts[day][kind] += 1
    summary = "\n".join(f"{day.title()}: " + ", ".join(f"{k} {n}" for k, n in row.items()) for day, row in counts.items())
    return {"week": week, "idempotency_key": f"packing-report:{week}",
            "summary": summary + ("" if history_available else "\nSome desk history is unavailable.")}
