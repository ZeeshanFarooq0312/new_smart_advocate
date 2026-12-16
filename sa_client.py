"""Read-only SmartAdvocate client. It has no method that can change data.

The only POSTs are the login and the changed-cases search, which is a read.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request


def _iso(moment):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))


class SAError(Exception):
    """Temporary or unexpected failure; the next poll may succeed."""


class SAFatal(Exception):
    """Retrying will not help (bad token, monthly quota used up)."""


class LoginRefused(SAFatal):
    """The access token was refused. Trying again and again can lock the account."""


class QuotaUsed(SAFatal):
    """The monthly request limit is used up."""


class RateLimited(SAError):
    def __init__(self, wait):
        super().__init__(f"rate limited, retry in {wait}s")
        self.wait = wait


class SmartAdvocate:
    def __init__(self, base_url, pat, on_request=lambda: None):
        self.base = base_url.rstrip("/")
        self.pat = pat
        self.on_request = on_request
        self.token = None
        self.token_expires = 0

    def open_cases_with_status(self, status_id):
        query = urllib.parse.urlencode(
            {"SearchType": "CASESTATUS", "Criteria": status_id, "Top": 0})
        rows = self._read("GET", f"/Search/caselookup?{query}")
        # An unexpected reply must not look like "no leads".
        if not isinstance(rows, list):
            raise SAError("case search did not return a list")
        return {row["caseID"] for row in rows}

    def changed_cases(self, start, end, page_size=100):
        """Yield cases, with contact details, changed between two Unix times."""
        page = 0
        while True:
            rows = self._read("POST", "/case/byDatePaged?AddContactInfo=true", {
                "modifiedFromDateTime": _iso(start), "modifiedToDateTime": _iso(end),
                "pageRequest": {"currentPage": page, "pageSize": page_size}})
            if not isinstance(rows, list):
                raise SAError("changed-cases search did not return a list")
            yield from rows
            if len(rows) < page_size:
                return
            page += 1

    def case(self, case_id):
        """Full case with contact details, or None if missing or not visible."""
        return self._read("GET", f"/case/{int(case_id)}?AddContactInfo=true")

    def phone_matches(self, phone):
        """Every open or closed case, and every contact, with this +1 number."""
        query = urllib.parse.urlencode(
            {"SearchType": "PHONE", "Criteria": phone.removeprefix("+1"), "Top": 2})
        rows = self._read("GET", f"/Search/caselookup?{query}")
        if not isinstance(rows, list):
            raise SAError("phone search did not return a list")
        return rows

    def contact(self, contact_id):
        contact = self._read("GET", f"/contact/fullInfo/{int(contact_id)}")
        if isinstance(contact, list) and len(contact) == 1:
            contact = contact[0]
        if not isinstance(contact, dict):
            raise SAError(f"contact {contact_id} could not be read")
        return contact

    def use_pat(self, pat):
        self.pat, self.token = pat, None

    def check_login(self):
        """Raise if the server cannot be reached or refuses the token."""
        self._login()

    def _login(self):
        """Trade the long-lived access token (PAT) for a login token of about 2 hours.

        _read calls this 5 minutes before the login token expires, and after a 401.
        """
        self.token = None
        status, _, body = self._send(
            "POST", "/Users/authenticate/pat", {"Token": self.pat})
        if status == 400:
            message = body.get("message") if isinstance(body, dict) else None
            raise LoginRefused(f"login refused: {message or 'no reason given'}")
        if status != 200 or not isinstance(body, dict) or not body.get("token"):
            raise SAError(f"login failed with HTTP {status}")
        self.token = body["token"]
        self.token_expires = time.monotonic() + body.get("expiresIn", 3600) - 300

    def _read(self, method, path, payload=None):
        logged_in_again = False
        for attempt in range(3):
            try:
                if not self.token or time.monotonic() >= self.token_expires:
                    self._login()
                status, _, body = self._send(method, path, payload)
            except RateLimited:
                raise
            except SAError:
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)
                continue
            if status == 200:
                return body
            if status == 204:
                return None
            if status == 401 and not logged_in_again:
                self.token, logged_in_again = None, True
                continue
            if status >= 500 and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise SAError(f"HTTP {status} from {path.split('?')[0]}")
        raise SAError(f"no usable answer from {path.split('?')[0]}")

    def _send(self, method, path, payload=None):
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(
            self.base + path, method=method, headers=headers,
            data=json.dumps(payload).encode() if payload else None)
        self.on_request()
        try:
            with urllib.request.urlopen(request, timeout=45) as reply:
                status, reply_headers, raw = reply.status, reply.headers, reply.read()
        except urllib.error.HTTPError as error:
            status, reply_headers, raw = error.code, error.headers, error.read()
        except OSError as error:
            raise SAError(f"connection problem: {error}") from None
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            if status == 200:
                raise SAError("server sent an unreadable reply") from None
            body = None
        if status == 429:
            if isinstance(body, dict) and body.get("error") == "monthly_request_limit_reached":
                raise QuotaUsed("monthly SmartAdvocate request limit reached")
            wait = reply_headers.get("Retry-After", "")
            raise RateLimited(int(wait) if wait.isdigit() else 60)
        return status, reply_headers, body
