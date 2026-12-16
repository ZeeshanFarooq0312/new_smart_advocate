"""Polls SmartAdvocate for leads and keeps a local, ordered dial list.

Each poll reads the cases changed since the last successful poll and keeps the
ones that are leads (see rules.classify). Once a day it also compares the list
with every open case in a lead status, to pick up anything that was missed.

Read-only: nothing is written to SmartAdvocate and nothing is sent to Zoom.

    python poller.py          poll every 60 seconds until Ctrl+C
    python poller.py --once   poll one time
    python poller.py --show   print the saved list without calling the API
    python poller.py --next   find the next lead and check it again, as before a call
    python poller.py --check  test the connection and the access token
    python poller.py --status show if polling is up to date (exit code 1 if not)
    python poller.py --release CASE_ID   give back a lead that is stuck as reserved
"""
import argparse
import json
import logging
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

try:
    import msvcrt
except ImportError:  # not Windows
    msvcrt = None

from number_check import number_conflicts
from rules import classify, evaluate
from sa_client import (LoginRefused, QuotaUsed, RateLimited, SAError, SAFatal,
                       SmartAdvocate)

HERE = Path(__file__).resolve().parent
log = logging.getLogger("poller")

COLUMNS = ("case_id", "case_number", "case_group", "case_status", "opened_at",
           "contact_id", "contact_name", "contact_type", "phone", "phone_type", "zip",
           "state_code", "campaign", "dialer_status", "line_of_business",
           "attempts", "state", "reason", "checked_at")


class Store:
    """state is pending (not looked up yet), ready, held or left (see reason)."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        # Overwrite erased names and phone numbers in the file itself.
        self.db.execute("PRAGMA secure_delete = ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS leads (
                case_id INTEGER PRIMARY KEY, case_number TEXT, case_group TEXT,
                case_status TEXT, opened_at TEXT, contact_id INTEGER, contact_name TEXT,
                contact_type TEXT, phone TEXT, phone_type TEXT, zip TEXT, state_code TEXT,
                campaign TEXT, dialer_status TEXT, line_of_business TEXT,
                attempts INTEGER,
                state TEXT NOT NULL, reason TEXT, checked_at REAL);
            CREATE TABLE IF NOT EXISTS progress (name TEXT PRIMARY KEY, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS reservations (
                case_id INTEGER PRIMARY KEY, phone TEXT UNIQUE,
                status TEXT NOT NULL, reserved_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS requests (
                month TEXT PRIMARY KEY, total INTEGER NOT NULL);
        """)

    def count_request(self):
        with self.db:
            self.db.execute(
                "INSERT INTO requests VALUES (?, 1) "
                "ON CONFLICT(month) DO UPDATE SET total = total + 1",
                (time.strftime("%Y-%m", time.gmtime()),))

    def requests_this_month(self):
        row = self.db.execute("SELECT total FROM requests WHERE month = ?",
                              (time.strftime("%Y-%m", time.gmtime()),)).fetchone()
        return row["total"] if row else 0

    def progress(self, name):
        row = self.db.execute("SELECT at FROM progress WHERE name = ?", (name,)).fetchone()
        return row["at"] if row else None

    def set_progress(self, name, at):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO progress VALUES (?, ?)", (name, at))

    def rows(self):
        return {r["case_id"]: r for r in self.db.execute("SELECT * FROM leads")}

    def save(self, lead, state, reason, now):
        row = {**dict.fromkeys(COLUMNS), **lead, "checked_at": now,
               "state": state, "reason": reason}
        with self.db:
            self.db.execute(
                f"INSERT OR REPLACE INTO leads ({', '.join(COLUMNS)}) "
                f"VALUES ({', '.join(':' + c for c in COLUMNS)})", row)

    def retire(self, case_id, reason, now):
        """Mark a lead as left and erase its personal details."""
        self.save({"case_id": case_id}, "left", reason, now)
        with self.db:
            self.db.execute("UPDATE reservations SET phone = NULL WHERE case_id = ?",
                            (case_id,))

    def reserve(self, case_id, phone, now):
        """Take a ready lead. False if the case or its number is already taken."""
        try:
            with self.db:
                return self.db.execute(
                    "INSERT INTO reservations SELECT case_id, phone, 'reserved', ? "
                    "FROM leads WHERE case_id = ? AND phone = ? AND state = 'ready'",
                    (now, case_id, phone)).rowcount == 1
        except sqlite3.IntegrityError:
            return False

    def mark_sent(self, case_id):
        with self.db:
            self.db.execute("UPDATE reservations SET status = 'sent' WHERE case_id = ?",
                            (case_id,))

    def release(self, case_id):
        with self.db:
            return self.db.execute("DELETE FROM reservations WHERE case_id = ?",
                                   (case_id,)).rowcount == 1

    def reservations(self):
        return self.db.execute(
            "SELECT * FROM reservations ORDER BY reserved_at").fetchall()

    def delete_left(self, before):
        with self.db:
            return self.db.execute("DELETE FROM leads WHERE state = 'left' "
                                   "AND checked_at < ?", (before,)).rowcount

    def hold(self, case_id, reason):
        with self.db:
            self.db.execute("UPDATE leads SET state = 'held', reason = ? "
                            "WHERE case_id = ?", (reason, case_id))

    def mark_pending(self, case_ids):
        with self.db:
            self.db.executemany(
                "INSERT INTO leads (case_id, state) VALUES (?, 'pending') "
                "ON CONFLICT(case_id) DO UPDATE SET state = 'pending'",
                [(i,) for i in case_ids])

    def pending(self, limit):
        return [r["case_id"] for r in self.db.execute(
            "SELECT case_id FROM leads WHERE state = 'pending' "
            "ORDER BY case_id DESC LIMIT ?", (limit,))]

    def counts(self):
        return Counter(r["state"] for r in self.db.execute("SELECT state FROM leads"))

    def dial_list(self):
        """Fewest attempts first, then newest lead. Each number appears once.

        Leads and numbers that are already reserved are left out.
        """
        seen, result = set(), []
        for row in self.db.execute("SELECT * FROM leads WHERE state = 'ready' "
                                   "AND case_id NOT IN (SELECT case_id FROM reservations) "
                                   "AND phone NOT IN (SELECT phone FROM reservations "
                                   "                  WHERE phone IS NOT NULL) "
                                   "ORDER BY attempts, opened_at DESC, case_id"):
            if row["phone"] not in seen:
                seen.add(row["phone"])
                result.append(row)
        return result


def apply_case(case, store, config, now, known):
    """Save one case. Cases that were never leads are ignored."""
    kind, why = classify(case, config)
    if kind in ("client", "closed"):
        if known:
            store.retire(case["caseID"], why, now)
        return
    lead, reasons = evaluate(case, config)
    store.save(lead, "held" if reasons else "ready", "; ".join(reasons), now)


def reconcile(client, store, config):
    """Queue lookups for leads we missed and for rows that may be out of date."""
    current = set()
    for status_id in config["lead_statuses"]:
        current |= client.open_cases_with_status(status_id)
    rows = store.rows()
    # Not in a lead status any more: it may have closed or signed unnoticed.
    # Contact edits do not mark the case as changed, so retry those too.
    outdated = {i for i, r in rows.items()
                if (r["state"] in ("ready", "held") and i not in current)
                or (r["state"] == "held" and ("contact" in r["reason"]
                                              or "phone" in r["reason"]))}
    store.mark_pending((current - rows.keys()) | outdated)


def poll_once(client, store, config, now=None):
    now = time.time() if now is None else now
    last = store.progress("changes")
    start = (now - config["first_run_minutes"] * 60 if last is None
             else last - config["overlap_minutes"] * 60)
    known = {i for i, r in store.rows().items() if r["state"] != "left"}
    changed = 0
    for case in client.changed_cases(start, now):
        changed += 1
        try:
            apply_case(case, store, config, now, case["caseID"] in known)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            # One odd record must not stop every later poll.
            case_id = case.get("caseID") if isinstance(case, dict) else None
            log.error("case %s has unexpected data (%s)", case_id, type(error).__name__)
            if case_id in known:
                store.hold(case_id, "contact data could not be read")
    # Only move on after every page was read, so a failed poll is repeated.
    store.set_progress("changes", now)

    if now - (store.progress("reconcile") or 0) >= config["reconcile_hours"] * 3600:
        reconcile(client, store, config)
        store.set_progress("reconcile", now)
        deleted = store.delete_left(now - config["delete_left_after_days"] * 86400)
        log.info("daily check done, %d old rows deleted", deleted)

    failed = 0
    for case_id in store.pending(config["max_case_lookups_per_poll"]):
        try:
            case = client.case(case_id)
        except RateLimited:
            raise
        except SAError as error:
            failed += 1
            log.warning("case %s will be retried: %s", case_id, error)
            continue
        if case is None:
            store.retire(case_id, "case not visible to this API user", now)
        else:
            apply_case(case, store, config, now, True)

    states = store.counts()
    log.info("changed cases %d | ready %d | held %d | left %d | waiting for lookup %d | "
             "failed %d | requests this month %d", changed, states["ready"], states["held"],
             states["left"], states["pending"], failed, store.requests_this_month())


def confirm_before_call(client, store, config, case_id, now=None):
    """Read the case again and return the fresh lead, or None if it must not be called.

    Also checks the phone number against every other case and contact.

    Always dial the phone number returned here, never one saved earlier. If the
    read fails this raises SAError, and the lead must not be called.
    """
    now = time.time() if now is None else now
    case = client.case(case_id)
    if case is None:
        store.retire(case_id, "case not visible to this API user", now)
    else:
        apply_case(case, store, config, now, True)
    row = store.rows()[case_id]
    if row["state"] == "ready":
        conflicts = number_conflicts(client, row, config)
        if not conflicts:
            return row
        store.hold(case_id, "; ".join(conflicts))
        row = store.rows()[case_id]
    log.info("case %s not called: %s", case_id, row["reason"])
    return None


def next_lead(client, store, config, max_errors=3):
    """Return the first lead on the list that passes a fresh check, or None.

    This does not reserve the lead; use reserve_next_lead before sending it out.
    """
    errors = 0
    for row in store.dial_list():
        try:
            lead = confirm_before_call(client, store, config, row["case_id"])
        except RateLimited:
            raise
        except SAError as error:
            # One broken case must not block the list, but stop if the server is down.
            errors += 1
            log.warning("case %s not called, check failed: %s", row["case_id"], error)
            if errors >= max_errors:
                raise
            continue
        if lead:
            return lead
    return None


def reserve_next_lead(client, store, config):
    """Check and reserve the next lead, so that nothing else can take it.

    Call store.mark_sent once Zoom accepts it and store.release when the call is
    over. A reservation never expires by itself: after a crash we cannot know
    whether Zoom got the lead, and calling twice is worse than calling late.
    """
    while lead := next_lead(client, store, config):
        if store.reserve(lead["case_id"], lead["phone"], time.time()):
            return lead
    return None


def wait_for_new_pat(client, read_pat, seconds=None):
    """Wait, but return at once when a new access token is saved in .env."""
    end = None if seconds is None else time.monotonic() + seconds
    while end is None or time.monotonic() < end:
        time.sleep(30)
        try:
            pat = read_pat()
        except (OSError, KeyError):
            continue  # the file is being edited
        if pat != client.pat:
            log.info("new access token found in .env")
            client.use_pat(pat)
            return


def run(client, store, config, read_pat):
    """Poll until stopped. A refused token never causes fast repeated logins."""
    refused = 0
    while True:
        started, wait = time.monotonic(), 0
        try:
            poll_once(client, store, config)
            refused = 0
        except LoginRefused as error:
            delays = config["login_retry_minutes"]
            minutes = delays[refused] if refused < len(delays) else None
            refused += 1
            log.critical("%s. %s, or as soon as a new token is saved in .env", error,
                         f"Next try in {minutes} minutes" if minutes
                         else "No more tries until the service is restarted")
            wait_for_new_pat(client, read_pat, minutes and minutes * 60)
            continue
        except QuotaUsed as error:
            wait = config["quota_retry_hours"] * 3600
            log.critical("%s, next try in %d hours", error, config["quota_retry_hours"])
        except RateLimited as error:
            wait = error.wait
            log.warning("%s", error)
        except SAError as error:
            log.error("poll failed, saved list kept: %s", error)
        time.sleep(max(wait, config["poll_seconds"] - (time.monotonic() - started), 1))


def describe(r):
    return (f"case {r['case_number']:<12} attempts {r['attempts']:<3} "
            f"{r['line_of_business']:<27} {r['case_status']:<40} ***{r['phone'][-4:]}"
            f"{'' if r['zip'] else '  [no ZIP]'}")


def show(store):
    """Names are left out and phones masked, so the output is safe to share."""
    leads = store.dial_list()
    print(f"READY ({len(leads)})")
    for n, r in enumerate(leads, 1):
        print(f"{n:>3}. {describe(r)}")
    reserved = store.reservations()
    print(f"\nRESERVED ({len(reserved)})")
    for r in reserved:
        since = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["reserved_at"]))
        print(f"     case ID {r['case_id']} {r['status']} since {since}")
    held = Counter(r["reason"] for r in store.rows().values() if r["state"] == "held")
    print(f"\nHELD ({sum(held.values())})")
    for reason, count in held.most_common():
        print(f"{count:>5}  {reason}")


def status(store, now=None):
    """Return (text, is_healthy)."""
    last = store.progress("changes")
    if last is None:
        return "Never polled.", False
    minutes = ((time.time() if now is None else now) - last) / 60
    healthy = minutes <= 10
    states = ", ".join(f"{k} {v}" for k, v in sorted(store.counts().items()))
    return (f"{'OK' if healthy else 'NOT UP TO DATE'}: last good poll {minutes:.0f} "
            f"minutes ago. {states}. Requests this month: {store.requests_this_month()}"), healthy


def only_one_poller(path):
    """Lock a file for as long as this program runs; Windows frees it after a crash."""
    handle = open(path, "a+")
    try:
        if msvcrt:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


def load_env(path):
    # utf-8-sig: Notepad may add a byte-order mark.
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    return dict(line.strip().split("=", 1) for line in lines
                if "=" in line and not line.lstrip().startswith("#"))


def main():
    parser = argparse.ArgumentParser(description="SmartAdvocate lead poller (read-only)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="poll one time")
    mode.add_argument("--show", action="store_true", help="print the saved list")
    mode.add_argument("--next", action="store_true", help="find and recheck the next lead")
    mode.add_argument("--check", action="store_true", help="test connection and token")
    mode.add_argument("--status", action="store_true", help="show if polling is up to date")
    mode.add_argument("--release", type=int, metavar="CASE_ID",
                      help="give back a reserved lead")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.check:
        env = load_env(HERE / ".env")
        try:
            SmartAdvocate(env["SA_BASE_URL"], env["SA_PAT"]).check_login()
        except (SAFatal, SAError) as error:
            print(f"FAILED: {error}")
            return 1
        print("OK: server reached and access token accepted.")
        return 0

    (HERE / "data").mkdir(exist_ok=True)
    store = Store(HERE / "data" / "leads.db")
    if args.show:
        return show(store)
    if args.status:
        text, healthy = status(store)
        print(text)
        return 0 if healthy else 1
    if args.release is not None:
        done = store.release(args.release)
        print("Released." if done else "That case is not reserved.")
        return 0 if done else 1
    config = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    env = load_env(HERE / ".env")
    client = SmartAdvocate(env["SA_BASE_URL"], env["SA_PAT"], store.count_request)
    if not args.next:
        lock = only_one_poller(HERE / "data" / "poller.lock")
        if lock is None:
            log.critical("another poller is already running on this computer")
            return 1
    try:
        if args.once:
            poll_once(client, store, config)
        elif args.next:
            lead = next_lead(client, store, config)
            print(f"OK TO CALL: {describe(lead)}" if lead else "No lead can be called now.")
        else:
            log.info("poller started")
            run(client, store, config, lambda: load_env(HERE / ".env")["SA_PAT"])
    except (SAFatal, SAError) as error:
        log.critical("stopped: %s", error)
        return 1
    except KeyboardInterrupt:
        log.info("stopped")


if __name__ == "__main__":
    sys.exit(main())
