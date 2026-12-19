"""Extract reported facts, never authorization, prices, or service state.

Order/subscription ownership, date resolution, address eligibility, pricing,
and webhook/report handling belong to the caller. All excerpts are untrusted.
"""
import re

from runtime_lib import BoundedExtractor, find_items, read_problems


KINDS = {
    "safety": "Concrete illness, injury, allergen exposure, or food safety hazard",
    "missing": "One or more items omitted from a box that arrived",
    "damage": "Ordinary physical damage to an item that arrived",
    "spoilage": "Food reported spoiled or off, without an additional safety allegation",
    "non_delivery": "The entire box did not arrive",
    "skip": "Skip one delivery",
    "pause": "Temporarily suspend recurring deliveries",
    "cancel": "Cancel future subscription deliveries",
    "address": "Send a delivery to a different address",
    "swap": "Replace a meal in the box",
    "invoice": "Request an invoice correction",
    "refund": "Request money back without giving a fulfillment reason",
}
PATTERNS = {
    "safety": r"\b(?:food poison(?:ing|ed)?|(?:felt|got|became|made (?:me|us|him|her|them|my \w+)) (?:very )?(?:ill|sick|unwell)|(?:was|were|been) (?:ill|sick|vomiting)|vomit\w*|throwing up|threw up|diarrh[oe]+a|stomach cramps|hospital(?:ised|ized)?|anaphyla\w*|(?:allergic|allergy) reaction|hives|(?:face|lips?|throat) (?:swelled|swollen)|chok\w+|(?:cut|injured|burned) (?:my|me|us|his|her)|foreign (?:object|material|body)|(?:glass|metal|plastic) (?:shards?|fragments?)|(?:piece|bit|shard|fragment)s? of (?:glass|metal|plastic)|(?:glass|metal|plastic|hair|insects?|worms?|maggots?|bugs?|stones?) (?:in|inside) (?:my|our|the|a)|(?:cross[- ]?)?contaminat\w*|undeclared allergen|allergen exposure|(?:raw|undercooked) (?:chicken|poultry|pork)|(?:chicken|poultry|pork) (?:was |is )?(?:raw|undercooked))\b",
    "missing": r"\b(?:missing|omitted|short (?:of|by)|left out|not (?:in|included|packed)|(?:was|were) left off|(?:forgot|forgotten) to (?:pack|include)|no\s+.{1,75}?\s+(?:in|inside|with) (?:my|our|the) (?:box|order|delivery)|(?:did not|didn't|never|haven't|have not) (?:get|receive|received) (?!.*\b(?:box|delivery|order|refund|credit)\b))",
    "damage": r"\b(?:damag(?:e|ed)|crushed|squashed|broken|leak(?:ed|ing|y)|burst|split open|spilled|dented|torn|smashed)\b",
    "spoilage": r"\b(?:spoil(?:ed|t|age)|rotten|rancid|mou?ld(?:y|ed)?|gone off|(?:smell(?:s|ed)?|tast(?:es|ed)) (?:really )?(?:off|sour|bad|rotten)|(?:past|out of) (?:its )?(?:use[- ]by|date)|sour smell)\b",
    "non_delivery": r"\b(?:never (?:arrived|turned up|showed up|came|delivered)|(?:didn't|did not|hasn't|has not) (?:arrive|turn up|show up|come)|(?:never|didn't|did not|haven't|have not) (?:get|receive|got|received) (?:my |our |the |a )?(?:box|order|delivery)|not (?:arrived|received|delivered)|no (?:box|delivery) (?:arrived|came|at all)|(?:still )?waiting for (?:my|our|the) (?:box|delivery)|non[- ]delivery)\b",
    "skip": r"\b(?:skip|miss out|omit)\b",
    "pause": r"\b(?:pause|suspend|put .{0,45} on hold|hold (?:my|our|the) (?:boxes|deliveries|subscription)|take a break|(?:stop|hold off on) .{0,45}(?:for .{1,20} weeks?|until))\b",
    "cancel": r"\b(?:cancel|end|terminate|stop)\b.{0,80}\b(?:subscription|membership|future (?:boxes|deliveries)|recurring (?:boxes|deliveries)|all (?:future )?deliveries)\b|\bcancel\b.{0,30}\bLPS-[\w-]+\b",
    "address": r"\b(?:new (?:delivery )?address|(?:change|update|correct|switch|amend)\b.{0,40}\baddress|(?:send|deliver|ship)\b.{0,100}\b(?:instead|address|to \d)|(?:moved|moving) (?:house|to)|address (?:change|correction))\b",
    "swap": r"\b(?:swap|substitut(?:e|ion)|replace|switch .{1,65} (?:for|to))\b",
    "invoice": r"\b(?:invoice|billing details)\b.{0,65}\b(?:wrong|incorrect|amend|fix|correct|change|update|reissue|error)\w*\b|\b(?:amend|fix|correct|change|update|reissue)\b.{0,65}\b(?:invoice|billing details)\b",
    "refund": r"\b(?:refund\w*|money back|reimburse\w*|compensat\w*|store credit|credit (?:me|my|our))\b",
}
RX = {k: re.compile(p, re.I) for k, p in PATTERNS.items()}
ITEM_KINDS = {"missing", "damage", "spoilage", "safety"}
CLAIMS = ITEM_KINDS | {"non_delivery"}
CHANGES = {"skip", "pause", "cancel", "address", "swap"}
HINTS = {"missing-item": "missing", "damaged-item": "damage", "non-delivery": "non_delivery",
         "spoiled": "spoilage", "cancellation": "cancel", "invoice-correction": "invoice"}
ORDER = r"\b(?:L[A-Z]{0,4}O-[A-Z0-9]+(?:-[A-Z0-9]+)*|ORD(?:ER)?-[A-Z0-9]+(?:-[A-Z0-9]+)*)\b"
SUB = r"\b(?:LPS|SUB)-[A-Z0-9]+(?:-[A-Z0-9]+)*\b"
MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
WHEN = (rf"\b(?:\d{{4}}-W\d{{2}}|\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}[/.]\d{{1,2}}(?:[/.]\d{{2,4}})?"
        rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+{MONTH}(?:\s+\d{{4}})?|{MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?"
        r"|(?:(?:this|next|last|following)\s+)?(?:tue(?:sday)?|thu(?:rsday)?|sat(?:urday)?)"
        r"|(?:this|next|last|following)\s+week|(?:my |our |the )?next (?:box|delivery)|today|tomorrow|yesterday)\b")
NUMBERS = "one two three four five six seven eight nine ten eleven twelve".split()
DURATION = r"\b(?:for\s+)?(\d{1,2}|a|an|" + "|".join(NUMBERS) + r")[- ]+weeks?\b"
PHOTO = r"\b(?:photos?|pictures?|images?)\b"
SUPPLIED = r"\b(?:attach(?:ed|ing)|enclosed|supplied|included|uploaded|sent|provided)\b"
NO_PHOTO = r"\b(?:no|without|don't have|do not have|(?:didn't|haven't|hasn't|never|not)\s+(?:take[n]?|attach(?:ed)?|send|sent|supplied|provided|uploaded))\b"
FINE = r"\b(?:nothing (?:was |is )?wrong|no (?:issues?|problems?)|(?:box|delivery|order|everything) (?:was |is |arrived )?(?:fine|perfect|intact|all there|in good condition))\b"
EIRCODE = r"\b[A-Z]\d[0-9W]\s?[A-Z0-9]{4}\b"
STREET = r"\b(?:street|st|road|rd|avenue|ave|lane|drive|court|crescent|place|terrace|quay|park|grove|way|close|gardens|square|estate)\b"
LIMIT = 24


def hits(pattern, text):
    return list(dict.fromkeys(re.findall(pattern, text, re.I)))[:LIMIT]


def kinds_in(text):
    text = text.replace("’", "'")
    kinds = set()
    for kind, rx in RX.items():
        for m in rx.finditer(text):
            before = text[max(0, m.start() - 45):m.start()]
            if not re.search(r"\b(?:no|not|never|without|don't|do not|wasn't|weren't|isn't|didn't)\s+(?:\w+\s+){0,2}$", before, re.I):
                kinds.add(kind)
                break
    if re.search(r"\b(?:allergic to|allergy to|allergen)\b", text, re.I) and re.search(
            r"\b(?:contained|included|ate|served|packed|expos(?:ed|ure)|found .{1,35} in)\b", text, re.I):
        kinds.add("safety")
    if re.search(r"\b(?:entire|whole) (?:box|order|delivery)\b.{0,25}\bmissing\b|\b(?:box|order|delivery)\s+(?:[A-Z]+-[\w-]+\s+)?(?:is |was )?missing\b(?!\s+\w)|\bno (?:box|delivery)\s*[.!?]*$", text, re.I):
        kinds.add("non_delivery")
    if "non_delivery" in kinds:
        if not re.search(r"\b(?:box|order|delivery|parcel|shipment)\b", text, re.I):
            if re.search(r"\b(?:refund|credit|money|payment)\b", text, re.I):
                kinds.discard("non_delivery")
            elif re.search(r"\b(?:item|meal|lunch|dessert)s?\b", text, re.I):
                kinds.discard("non_delivery")
                kinds.add("missing")
        if "non_delivery" in kinds and not re.search(r"\b(?:item|meal|lunch|dessert)s?\b", text, re.I):
            kinds.discard("missing")
    if "invoice" in kinds and not re.search(r"\b(?:deliver(?:y|ies)?|box|ship)\b", text, re.I):
        kinds.discard("address")
    return kinds


def clauses(text):
    for sentence in re.split(r"(?<=[!?])\s+|(?<=\.)\s+|[;\n]+", text):
        pending = ""
        for part in re.split(r"\s+(?:and|but|also|plus|however)\s+|,\s*", sentence, flags=re.I):
            found = kinds_in(part) - {"refund"}
            if pending and found and not re.match(r"^(?:it|that|which|this)\b|^(?:made|caused)\b", part, re.I):
                yield pending.strip(" ,")
                pending = part
            else:
                start = sentence.find(part, sentence.find(pending) + len(pending)) if pending else -1
                pending = sentence[sentence.find(pending):start + len(part)] if pending and start >= 0 else (f"{pending} {part}" if pending else part)
        if pending.strip(" ,"):
            yield pending.strip(" ,")


def photo_claim(text):
    for part in re.findall(r"[^.!?;\n]+[?]?", text.replace("’", "'")):
        if re.search(PHOTO, part, re.I) and re.search(SUPPLIED, part, re.I) and not re.search(NO_PHOTO, part, re.I):
            if not re.search(r"\b(?:can|could|will|would|shall|if|please)\b", part, re.I) and not part.endswith("?"):
                return True
    return False


def address_value(text):
    street = re.search(r"\b\d+[A-Z]?\s+[^.!?;\n]{1,100}?" + STREET, text, re.I)
    postcode = re.search(EIRCODE, text, re.I)
    label = re.search(r"\b(?:new (?:delivery )?address|(?:delivery )?address|moved to)\s*(?:is\b|to\b|[:,]|\n)\s*([^\n!?;]+)", text, re.I)
    start = street.start() if street else label.start(1) if label else None
    if start is None:
        return None
    value = text[start:postcode.end()] if postcode and postcode.start() >= start else re.split(
        r"[.!?;]|\n\s*\n|(?:,?\s+(?:for (?:my|our|the|next|this)|starting|please|subscription\b))",
        text[start:start + 320], maxsplit=1, flags=re.I)[0]
    value = value.strip(" ,:")
    return value if len(value) <= 320 and (street or postcode) else None


def facts(text, kind):
    result = {"kind": kind, "clause": text, "order_refs": [x.upper() for x in hits(ORDER, text)],
              "subscription_refs": [x.upper() for x in hits(SUB, text)], "date_refs": hits(WHEN, text)}
    if kind == "pause":
        restart = re.search(r"\b(?:until|resum(?:e|es|ing)|restart(?:s|ing)?|start again|back)\b\s*[:,]?\s*(?:(?:on|from|in|is)\s+)?(" + WHEN + ")", text, re.I)
        duration = re.search(DURATION, text, re.I)
        if duration:
            n = duration[1].lower()
            result["weeks"] = (int(n) if n.isdigit() else 1 if n in ("a", "an") else NUMBERS.index(n) + 1) or None
        if restart:
            result["restart_date"] = restart[1]
            result["date_refs"] = [d for d in result["date_refs"] if d != restart[1]]
    if kind == "swap":
        direct = re.search(r"\b(?:swap|switch)\s+to\s+(.+)", text, re.I)
        swap = re.search(r"\b(swap|switch|replace|substitute)\b\s+(.+?)\s+\b(for|with|to)\s*[:,]?\s+(.+)", text, re.I)
        if direct or swap:
            old, meal = ("", direct[1]) if direct else (swap[2], swap[4])
            if not direct and swap[1].lower() == "substitute" and swap[3].lower() == "for":
                old, meal = meal, old
            context = rf"(?:\b(?:on|for|in|from)\s+)?(?:{WHEN}|{SUB}|\bsubscription\b)"
            meal = re.split(context + r"|\b(?:please|instead)\b|[,.!?;()]", meal, maxsplit=1, flags=re.I)[0]
            meal = re.sub(r"^(?:the|a|an)\s+", "", meal.strip(" ,:–-"), flags=re.I)
            if 0 < len(meal) <= 200 and not re.search(r"\bor\b", meal, re.I):
                result.update(meal=meal, original_meal=old.strip()[:200] or None)
    if kind == "address":
        result.update(address=address_value(text), permanent=bool(re.search(
            r"\b(?:permanent(?:ly)?|from now on|going forward|all future|every (?:box|delivery)|subscription address)\b", text, re.I)))
    if kind == "non_delivery":
        result["credible"] = bool(kinds_in(text) & {"non_delivery"} or re.search(r"\b(?:box|order|delivery)\b", text, re.I))
    return result


def match_items(issue, lines):
    """Match only this issue's verbatim excerpt against verified order lines."""
    return find_items(issue["clause"], lines) if issue["kind"] in ITEM_KINDS else []


def quoted_problems(hits, text):
    if not isinstance(hits, list):
        return []
    return [(kind, quote) for hit in hits[:LIMIT] if isinstance(hit, dict)
            for kind, quote in [(hit.get("kind"), hit.get("clause"))]
            if isinstance(kind, str) and kind in KINDS and isinstance(quote, str)
            and 0 < len(quote) <= 2000 and quote.strip() and quote in text]


async def extract_ticket(extractor: BoundedExtractor, record: dict) -> dict:
    ticket = record.get("ticket") or {}
    raw = next((s.strip() for s in (ticket.get("text"), record.get("text"))
                if isinstance(s, str) and s.strip()), "")
    text = re.sub(r"<!--[\s\S]*?(?:-->|$)", "\n", raw)
    hint = str(ticket.get("kind") or "").strip().lower().replace("_", "-")
    hint = HINTS.get(hint, hint)
    issues, fallback, seen = [], [], set()
    for clause in clauses(text):
        found = kinds_in(clause)
        if "safety" in found:
            found -= CLAIMS - {"safety"}
        for kind in KINDS:
            if kind in found and (kind, clause.casefold()) not in seen:
                seen.add((kind, clause.casefold()))
                (fallback if kind == "refund" else issues).append(facts(clause, kind))
    if not issues and text:
        excerpt = text[:12000]
        problems = quoted_problems(await read_problems(extractor, excerpt, KINDS), excerpt)
        if not problems and not fallback and extractor.enabled:
            data = await extractor.extract_json(
                'Return {"problems": [{"kind": "...", "clause": "exact verbatim quote"}]}. '
                "Report only facts and requests present in the text. Allowed kinds: " + str(KINDS), excerpt)
            problems = quoted_problems(data.get("problems"), excerpt) if isinstance(data, dict) else []
        for kind, quote in problems:
            if (kind, quote.casefold()) not in seen:
                seen.add((kind, quote.casefold()))
                issue = facts(quote, kind)
                if kind == "non_delivery":
                    issue["credible"] = True  # Classification of the quoted report, not proof of delivery status.
                (fallback if kind == "refund" else issues).append(issue)
    if not issues and not fallback and hint in CHANGES | {"invoice"}:
        # The category can identify the requested operation, not its operands.
        issues.append(facts(text, hint))
    if not issues and not fallback and re.search(FINE, text, re.I):
        issues.append(facts(text, "refund"))
    changes = [i for i in issues if i["kind"] in CHANGES]
    if len(changes) == 1 and changes[0]["kind"] == "pause" and not changes[0].get("restart_date"):
        # A restart may be supplied in its own sentence.
        restart = facts(text, "pause").get("restart_date")
        if restart:
            changes[0]["restart_date"] = restart
            changes[0]["date_refs"] = [ref for ref in changes[0]["date_refs"] if ref != restart]
    addresses = [i for i in issues if i["kind"] == "address"]
    if len(addresses) == 1 and not addresses[0]["address"]:
        # Keep an address on its own line with the sole address request.
        continued = re.search(r"\baddress\s*(?:[:,]|\bis\b|\bto\b)?[ \t]*\n[ \t]*([^\n]+)", text, re.I)
        if continued:
            addresses[0]["address"] = address_value(continued[1])
    fine = bool(re.search(FINE, text, re.I))
    if not any(i["kind"] in CLAIMS | {"refund"} for i in issues):
        issues.extend(fallback[:1])
    spoilage = [i for i in issues if i["kind"] == "spoilage"]
    for issue in spoilage:
        issue["photo"] = photo_claim(issue["clause"]) or (len(spoilage) == 1 and photo_claim(text))
    for issue in issues:
        if issue["kind"] == "refund":
            issue["problem_free"] = fine
    safety = [i for i in issues if i["kind"] == "safety"]
    return {"issues": (safety + [i for i in issues if i["kind"] != "safety"])[:LIMIT],
            "kind_hint": hint if hint in KINDS else None, "problem_free": fine,
            "has_safety_report": bool(safety), "order_refs": [x.upper() for x in hits(ORDER, text)],
            "subscription_refs": [x.upper() for x in hits(SUB, text)], "date_refs": hits(WHEN, text)}
