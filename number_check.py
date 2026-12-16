"""Checks a lead's phone number against every other case and contact.

The same person can be a lead on one case and a signed client, or opted out,
on another. Only open cases matter for signing; opting out always counts.
"""
from rules import classify, side_statuses, us_number


def _opted_out(contact, phone):
    return contact.get("preventAutoContact") or any(
        p.get("preventAutoContact") and us_number(p.get("phoneNumber")) == phone
        for p in contact.get("phones") or [])


def number_conflicts(client, lead, config):
    """Return the reasons this number must not be called (empty if none)."""
    matches = client.phone_matches(lead["phone"])
    # Rows without a caseID are contacts that are not on any case.
    case_ids = {m["caseID"] for m in matches if m.get("caseID")}
    if lead["case_id"] not in case_ids:
        return ["phone number search did not return this case"]
    others = sorted(case_ids - {lead["case_id"]}, reverse=True)
    if len(others) > config["max_other_cases_per_number"]:
        return [f"phone number is shared with {len(others)} other cases"]

    reasons = []
    for case_id in others:
        case = client.case(case_id)
        if case is None:
            reasons.append(f"phone number is on case {case_id}, which we cannot read")
            continue
        kind, _ = classify(case, config)
        if kind == "client":
            reasons.append(f"phone number is on signed client case {case_id}")
        status = side_statuses(case).get("Dialer Status", "")
        blocks = config["other_case_blocks"]["closed" if kind == "closed" else "open"]
        if status in blocks:
            reasons.append(f"phone number is on case {case_id}, marked {status}")

    contact_ids = {m["uniqueContactId"] for m in matches if m.get("uniqueContactId")}
    for contact_id in sorted(contact_ids - {lead["contact_id"]}):
        if _opted_out(client.contact(contact_id), lead["phone"]):
            reasons.append(f"phone number is opted out on contact {contact_id}")
    return reasons
