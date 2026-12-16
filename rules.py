"""Decides whether a SmartAdvocate case may be dialed, and which number to use."""
import re
from datetime import datetime, timezone


def _text(value):
    if isinstance(value, dict):
        value = value.get("description")
    return str(value or "").strip()


def us_number(raw):
    """Return +1XXXXXXXXXX, or None if this is not a valid US number."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    return "+1" + digits if re.fullmatch(r"[2-9]\d\d[2-9]\d{6}", digits) else None


def pick_phone(phones, config):
    allowed = {name.lower() for name in config["allowed_phone_types"]}
    choices = []
    for phone in phones:
        number, kind = us_number(phone.get("phoneNumber")), _text(phone.get("phoneType"))
        if not number or phone.get("preventAutoContact"):
            continue
        untyped_ok = (not kind and phone.get("primary")
                      and config["allow_primary_phone_without_type"])
        if kind.lower() in allowed or untyped_ok:
            # Primary number first, then mobiles, then the rest.
            rank = (not phone.get("primary"), "cell" not in kind.lower())
            choices.append((rank, number, kind or "(no type)"))
    return min(choices)[1:] if choices else (None, None)


def _utc(value):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return ""
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def side_statuses(case):
    """Open side statuses as {type name: status name}; the API gives no type ID here."""
    return {_text(s.get("statusTypeName")): _text(s.get("statusName"))
            for s in case.get("secondStatuses") or []}


def classify(case, config):
    """Return (kind, why): kind is lead, client, closed or review.

    SmartAdvocate has no lead flag. A lead is an open case with no retained
    (signing) date whose main status is listed in lead_statuses.
    """
    status = _text(case.get("caseStatus")) or "empty"
    if case.get("caseClosedDate"):
        return "closed", "case is closed"
    if case.get("retainedDate"):
        return "client", f"signed client (status: {status})"
    if str(case.get("caseStatusID")) in config["lead_statuses"]:
        return "lead", ""
    return "review", f"not signed, but status is not a lead status: {status}"


def evaluate(case, config):
    """Return (lead, reasons). An empty reasons list means ready to dial."""
    side = side_statuses(case)
    people = [p for p in case.get("plaintiffs") or [] if not p.get("markedAsRemoved")]
    person = next((p for p in people if p.get("primaryContact")), None) \
        or next((p for p in people if p.get("primary")), None) \
        or (people[0] if people else {})
    contact = person.get("contact") or {}
    phone, phone_type = pick_phone(contact.get("phones") or [], config)
    addresses = contact.get("addresses") or []
    address = next((a for a in addresses if a.get("primary")),
                   addresses[0] if addresses else {})
    campaign = side.get("Dialer Campaign", "")
    attempts = side.get("Dialer Attempts", "")
    contact_type = _text(contact.get("contactType"))

    lead = {
        "case_id": case["caseID"],
        "case_number": case.get("caseNumber", ""),
        "case_group": case.get("caseGroup", ""),
        "case_status": case.get("caseStatus", ""),
        "opened_at": _utc(case.get("caseOpenedDate")),
        "contact_id": contact.get("contactId"),
        "contact_name": person.get("name", ""),
        "contact_type": contact_type,
        "phone": phone,
        "phone_type": phone_type,
        "zip": _text(address.get("zip")),
        "state_code": _text(address.get("state")),
        "campaign": campaign,
        "line_of_business": config["line_of_business"].get(case.get("caseGroup"), ""),
        "dialer_status": side.get("Dialer Status", ""),
        # Missing or "DA - Remove" means the counter was reset.
        "attempts": int(attempts) if attempts.isdigit() else 0,
    }

    reasons = []
    kind, why = classify(case, config)
    if kind != "lead":
        reasons.append(why)
    if not lead["case_number"]:
        reasons.append("no case number (intake may be unfinished)")
    # Dialer Status never makes a case a lead; it can only block a call.
    if lead["dialer_status"] in config["blocked_dialer_statuses"]:
        reasons.append(f"dialer status is {lead['dialer_status']}")
    if not contact:
        reasons.append("no client contact")
    else:
        allowed = {(t["category"], t["type"].lower())
                   for t in config["allowed_contact_types"]}
        if (contact.get("contactCtg"), contact_type.lower()) not in allowed:
            kind = {1: "person", 2: "organization"}.get(contact.get("contactCtg"), "unknown")
            reasons.append(f"contact type is {contact_type or 'empty'} ({kind})")
        if contact.get("preventAutoContact"):
            reasons.append("contact is marked No Auto-Communication")
        if contact.get("active") is False:
            reasons.append("contact is inactive")
        if contact.get("dateOfDeath") or person.get("dateOfDeath"):
            reasons.append("contact is deceased")
        blocked = config["blocked_contact_subcategories"].get(
            str(contact.get("contactSubCtgID")))
        if blocked:
            reasons.append(f"contact sub-category is {blocked}")
        if not phone:
            reasons.append("no dialable phone")
    if not lead["line_of_business"]:
        reasons.append(f"no line of business for case group: {lead['case_group'] or 'empty'}")
    return lead, reasons
