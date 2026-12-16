import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import poller
import sa_client
from poller import Store, confirm_before_call, next_lead, poll_once, reserve_next_lead
from number_check import number_conflicts
from rules import classify, evaluate, pick_phone, us_number

CONFIG = json.loads((Path(__file__).parent / "config.json").read_text())


def make_case(case_id=1, attempts="0", number="4015550100", opened="2026-12-01T09:00:00-05:00"):
    return {
        "caseID": case_id, "caseGroup": "Social Security", "caseNumber": f"T{case_id}", "caseOpenedDate": opened,
        "caseStatusID": 45, "caseStatus": "Presign - Intake Sent",
        "secondStatuses": [
            {"statusTypeName": "Dialer Status", "statusName": "To Dial"},
            {"statusTypeName": "Dialer Campaign", "statusName": "SS Review Dialer"},
            {"statusTypeName": "Dialer Attempts", "statusName": attempts}],
        "plaintiffs": [{"name": "Test", "primary": True, "contact": {
            "contactId": 11, "contactCtg": 1, "contactType": "General", "active": True,
            "addresses": [{"primary": True, "zip": "02903", "state": "RI"}],
            "phones": [{"phoneNumber": number, "primary": True,
                        "phoneType": {"id": 1, "description": "Home Primary Phone"}}]}}]}


def phone(number, kind, **extra):
    return {"phoneNumber": number, "phoneType": {"description": kind}, **extra}


class Rules(unittest.TestCase):
    def reasons(self, **contact):
        case = make_case()
        case["plaintiffs"][0]["contact"].update(contact)
        return evaluate(case, CONFIG)[1]

    def test_good_lead(self):
        lead, reasons = evaluate(make_case(attempts="3"), CONFIG)
        self.assertEqual(reasons, [])
        self.assertEqual((lead["phone"], lead["attempts"], lead["zip"]),
                         ("+14015550100", 3, "02903"))

    def test_contact_type(self):
        self.assertEqual(self.reasons(contactType="Doctor"), ["contact type is Doctor (person)"])
        self.assertEqual(self.reasons(contactCtg=2), ["contact type is General (organization)"])
        self.assertEqual(self.reasons(contactType=None), [])
        self.assertEqual(self.reasons(contactType=None, contactCtg=2),
                         ["contact type is empty (organization)"])

    def test_contact_blocks(self):
        self.assertTrue(self.reasons(preventAutoContact=True))
        self.assertTrue(self.reasons(active=False))
        self.assertTrue(self.reasons(dateOfDeath="2026-01-01T00:00:00"))
        self.assertTrue(self.reasons(phones=[]))
        self.assertEqual(self.reasons(contactSubCtgID=4), ["contact sub-category is Deceased"])
        self.assertEqual(self.reasons(contactSubCtgID=0), [])

    def test_case_blocks(self):
        for change in ({"caseClosedDate": "2026-12-01T00:00:00Z"}, {"plaintiffs": []}, {"caseNumber": None},
                       {"caseGroup": "Office"}):
            self.assertTrue(evaluate({**make_case(), **change}, CONFIG)[1])

    def test_dialer_status_only_blocks(self):
        def reasons(*names):
            rows = [{"statusTypeName": "Dialer Status", "statusName": n} for n in names]
            return evaluate({**make_case(), "secondStatuses": rows}, CONFIG)[1]
        self.assertEqual(reasons(), [])
        self.assertEqual(reasons("To Dial"), [])
        self.assertEqual(reasons("Do not Dial"), ["dialer status is Do not Dial"])

    def test_lead_or_client(self):
        signed = {"retainedDate": "2026-12-01T00:00:00Z"}
        for change, kind in (
                ({}, "lead"),
                (signed, "client"),
                ({"caseStatusID": 41, **signed}, "client"),
                ({"caseStatusID": 41}, "review"),
                ({"caseStatusID": 1079}, "review"),
                ({"caseStatusID": None}, "review"),
                ({"caseClosedDate": "2026-12-01T00:00:00Z", **signed}, "closed")):
            case = {**make_case(), **change}
            self.assertEqual(classify(case, CONFIG)[0], kind, change)
            self.assertEqual(evaluate(case, CONFIG)[1] == [], kind == "lead", change)

    def test_reset_attempts(self):
        self.assertEqual(evaluate(make_case(attempts="DA - Remove"), CONFIG)[0]["attempts"], 0)

    def test_numbers(self):
        self.assertEqual(us_number("1 (401) 555-0100"), "+14015550100")
        for bad in ("", None, "5550100", "0115550100", "4011550100"):
            self.assertIsNone(us_number(bad))

    def test_phone_choice(self):
        fax, cell = phone("4015550101", "Work Fax", primary=True), phone("4015550102", "Cell")
        home = phone("4015550103", "Home Primary Phone")
        self.assertEqual(pick_phone([fax, home, cell], CONFIG)[0], "+14015550102")
        self.assertEqual(pick_phone([phone("4015550104", "Relative")], CONFIG), (None, None))
        self.assertEqual(pick_phone([{**cell, "preventAutoContact": True}], CONFIG), (None, None))


class FakeClient:
    def __init__(self, *changed, all_leads=()):
        self.changed = list(changed)
        self.all = {c["caseID"]: c for c in [*changed, *all_leads] if isinstance(c, dict)}
        self.windows, self.lookups = [], []

    def changed_cases(self, start, end):
        self.windows.append((start, end))
        for item in self.changed:
            if isinstance(item, Exception):
                raise item
            yield copy.deepcopy(item)

    def open_cases_with_status(self, status_id):
        return {i for i, c in self.all.items()
                if isinstance(c, Exception) or str(c["caseStatusID"]) == str(status_id)}

    def case(self, case_id):
        self.lookups.append(case_id)
        if isinstance(self.all[case_id], Exception):
            raise self.all[case_id]
        return copy.deepcopy(self.all[case_id])


    def phone_matches(self, phone):
        return [{"caseID": i, "uniqueContactId": p["contact"]["contactId"]}
                for i, c in self.all.items() if isinstance(c, dict)
                for p in c["plaintiffs"]
                if us_number(p["contact"]["phones"][0]["phoneNumber"]) == phone]


DAY = 86400


class Polling(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)

    def poll(self, client, now=DAY):
        poll_once(client, self.store, CONFIG, now=now)

    def order(self):
        return [r["case_id"] for r in self.store.dial_list()]

    def test_order_and_shared_number(self):
        self.poll(FakeClient(
            make_case(1, "2", "4015550101"), make_case(2, "0", "4015550102"),
            make_case(3, "0", "4015550103", "2026-12-05T09:00:00-05:00"),
            make_case(4, "9", "4015550102")))
        self.assertEqual(self.order(), [3, 2, 1])

    def test_lead_that_signs_leaves_the_list(self):
        self.poll(FakeClient(make_case(1)))
        signed = {**make_case(1), "retainedDate": "2026-12-02T00:00:00Z"}
        self.poll(FakeClient(signed), DAY + 60)
        row = dict(self.store.rows()[1])
        kept = {k: v for k, v in row.items() if v is not None}
        self.assertEqual(kept, {
            "case_id": 1, "state": "left", "checked_at": DAY + 60,
            "reason": "signed client (status: Presign - Intake Sent)"})

    def test_left_rows_are_deleted_after_30_days(self):
        self.poll(FakeClient(make_case(1), make_case(2, number="4015550102")))
        closed = {**make_case(1), "caseStatusID": 9, "caseClosedDate": "2026-12-02T00:00:00Z"}
        self.poll(FakeClient(closed), DAY + 60)
        lead = FakeClient(all_leads=[make_case(2, number="4015550102")])
        self.poll(lead, 30 * DAY)
        self.assertIn(1, self.store.rows())
        self.poll(lead, 32 * DAY)
        self.assertEqual(list(self.store.rows()), [2])

    def test_reopened_case_comes_back(self):
        self.poll(FakeClient(make_case(1)))
        self.poll(FakeClient({**make_case(1), "caseClosedDate": "2026-12-02T00:00:00Z"}), DAY + 60)
        self.assertEqual(self.order(), [])
        self.poll(FakeClient(make_case(1)), DAY + 120)
        self.assertEqual(self.order(), [1])

    def test_daily_check_catches_a_held_lead_that_closed_unnoticed(self):
        case = make_case(1)
        case["secondStatuses"][0]["statusName"] = "Do not Dial"
        self.poll(FakeClient(case))
        self.assertEqual(self.store.rows()[1]["state"], "held")
        client = FakeClient(all_leads=[{**case, "caseStatusID": 9,
                                        "caseClosedDate": "2026-12-02T00:00:00Z"}])
        self.poll(client, 2 * DAY)
        self.assertEqual(self.store.rows()[1]["state"], "left")

    def test_unknown_clients_are_not_stored(self):
        self.poll(FakeClient({**make_case(1), "caseStatusID": 41,
                              "retainedDate": "2026-12-02T00:00:00Z"}))
        self.assertEqual(self.store.rows(), {})

    def test_windows_overlap_and_failed_poll_is_repeated(self):
        self.poll(FakeClient(make_case(1)))
        broken = FakeClient(make_case(2), sa_client.SAError("page 2 failed"))
        with self.assertRaises(sa_client.SAError):
            self.poll(broken, DAY + 60)
        client = FakeClient()
        self.poll(client, DAY + 120)
        self.assertEqual(client.windows, [(DAY - 180, DAY + 120)])
        self.assertIn(1, self.order())

    def test_daily_check_finds_missed_leads_once(self):
        client = FakeClient(all_leads=[make_case(1), make_case(2)])
        client.all[2] = sa_client.SAError("boom")
        self.poll(client)
        self.assertEqual(self.order(), [1])
        client.all[2] = make_case(2, number="4015550109")
        self.poll(client, DAY + 60)
        self.assertEqual(sorted(self.order()), [1, 2])
        self.poll(client, DAY + 120)
        self.assertEqual(client.lookups, [2, 1, 2])

    def test_daily_check_retries_contact_problems(self):
        self.poll(FakeClient(make_case(1, number="")))
        self.assertEqual(self.order(), [])
        self.poll(FakeClient(all_leads=[make_case(1)]), 2 * DAY)
        self.assertEqual(self.order(), [1])


class BeforeCall(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.client = FakeClient(make_case(1), make_case(2, "5", "4015550102"))
        poll_once(self.client, self.store, CONFIG, now=DAY)

    def confirm(self):
        return confirm_before_call(self.client, self.store, CONFIG, 1)

    def contact(self):
        return self.client.all[1]["plaintiffs"][0]["contact"]

    def test_unchanged_lead_is_confirmed(self):
        self.assertEqual(self.confirm()["phone"], "+14015550100")

    def test_new_phone_number_is_used(self):
        self.contact()["phones"][0]["phoneNumber"] = "4015550177"
        self.assertEqual(self.confirm()["phone"], "+14015550177")

    def test_opted_out_contact_is_not_called(self):
        self.contact()["preventAutoContact"] = True
        self.assertIsNone(self.confirm())
        self.assertEqual(self.store.rows()[1]["state"], "held")

    def test_signed_closed_or_missing_case_is_not_called(self):
        for change in ({"retainedDate": "2026-12-02T00:00:00Z"},
                       {"caseClosedDate": "2026-12-02T00:00:00Z"}):
            self.client.all[1] = {**make_case(1), **change}
            self.assertIsNone(self.confirm())
            self.assertEqual(self.store.rows()[1]["state"], "left")
        self.client.all[1] = None
        self.assertIsNone(self.confirm())

    def test_number_conflict_is_saved_on_the_lead(self):
        self.client.all[3] = {**make_case(3), "retainedDate": "2026-12-02T00:00:00Z"}
        self.assertIsNone(self.confirm())
        row = self.store.rows()[1]
        self.assertEqual((row["state"], row["reason"]),
                         ("held", "phone number is on signed client case 3"))

    def test_failed_number_search_never_confirms(self):
        self.client.phone_matches = mock.Mock(side_effect=sa_client.SAError("down"))
        with self.assertRaises(sa_client.SAError):
            self.confirm()

    def test_failed_check_never_confirms(self):
        self.client.all[1] = sa_client.SAError("down")
        with self.assertRaises(sa_client.SAError):
            self.confirm()

    def test_next_lead_skips_to_one_that_passes(self):
        self.client.all[1] = {**make_case(1), "retainedDate": "2026-12-02T00:00:00Z"}
        self.assertEqual(next_lead(self.client, self.store, CONFIG)["case_id"], 2)

    def test_next_lead_skips_a_broken_case_but_stops_when_server_is_down(self):
        self.client.all[1] = sa_client.SAError("boom")
        self.assertEqual(next_lead(self.client, self.store, CONFIG)["case_id"], 2)
        self.client.all[2] = sa_client.SAError("boom")
        with self.assertRaises(sa_client.SAError):
            next_lead(self.client, self.store, CONFIG, max_errors=2)


class Reservations(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "leads.db"
        self.store = self.open()
        self.client = FakeClient(make_case(1), make_case(2, "5", "4015550102"))
        poll_once(self.client, self.store, CONFIG, now=DAY)

    def open(self):
        store = Store(self.path)
        self.addCleanup(store.db.close)
        return store

    def take(self, store=None):
        lead = reserve_next_lead(self.client, store or self.store, CONFIG)
        return lead and lead["case_id"]

    def test_each_lead_is_given_once(self):
        self.assertEqual([self.take(), self.take(), self.take()], [1, 2, None])

    def test_second_process_and_restart_cannot_take_it(self):
        self.assertEqual(self.take(), 1)
        self.assertEqual(self.take(self.open()), 2)
        self.assertIsNone(self.take(self.open()))

    def test_race_for_the_same_lead_or_number(self):
        other = self.open()
        self.assertTrue(self.store.reserve(1, "+14015550100", 0))
        self.assertFalse(other.reserve(1, "+14015550100", 0))
        other.save({"case_id": 3, "phone": "+14015550100"}, "ready", "", 0)
        self.assertFalse(other.reserve(3, "+14015550100", 0))

    def test_only_ready_leads_with_the_checked_number(self):
        self.assertFalse(self.store.reserve(1, "+14015559999", 0))
        self.store.hold(1, "x")
        self.assertFalse(self.store.reserve(1, "+14015550100", 0))

    def test_polling_does_not_free_it_but_release_does(self):
        self.take()
        self.store.mark_sent(1)
        poll_once(self.client, self.store, CONFIG, now=DAY + 60)
        self.assertEqual([r["case_id"] for r in self.store.dial_list()], [2])
        self.assertTrue(self.store.release(1))
        self.assertEqual(self.take(), 1)

    def test_signing_erases_the_number_but_keeps_the_reservation(self):
        self.take()
        self.store.retire(1, "signed", 0)
        row = self.store.reservations()[0]
        self.assertEqual((row["case_id"], row["phone"]), (1, None))


class Stop(Exception):
    pass


class Service(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.clock, self.tries = 0, []

    def run_service(self, error, pats, hours):
        client = mock.Mock(pat="old")
        client.use_pat.side_effect = lambda pat: setattr(client, "pat", pat)

        def poll(*_):
            self.tries.append((self.clock, client.pat))
            if client.pat == "old":
                raise error

        def sleep(seconds):
            self.clock += seconds
            if self.clock > hours * 3600:
                raise Stop
        with mock.patch("poller.poll_once", poll), \
                mock.patch("poller.time.sleep", sleep), \
                mock.patch("poller.time.monotonic", lambda: self.clock), \
                self.assertLogs("poller"), self.assertRaises(Stop):
            poller.run(client, self.store, CONFIG, lambda: pats(self.clock))

    def test_refused_token_is_tried_three_times_only(self):
        self.run_service(sa_client.LoginRefused("no"), lambda _: "old", hours=48)
        self.assertEqual([t for t, _ in self.tries], [0, 900, 4500])

    def test_new_token_is_picked_up_without_a_restart(self):
        self.run_service(sa_client.LoginRefused("no"),
                         lambda now: "new" if now >= 36000 else "old", hours=11)
        self.assertEqual(self.tries[3], (36000, "new"))

    def test_used_up_quota_is_retried_slowly(self):
        self.run_service(sa_client.QuotaUsed("limit"), lambda _: "old", hours=13)
        self.assertEqual([t for t, _ in self.tries], [0, 21600, 43200])

    def test_odd_record_does_not_stop_polling(self):
        poll_once(FakeClient(make_case(1)), self.store, CONFIG, now=DAY)
        odd = {**make_case(1), "plaintiffs": ["?"]}
        client = FakeClient(make_case(2, number="4015550102"))
        client.changed.insert(0, odd)
        with self.assertLogs("poller", "ERROR"):
            poll_once(client, self.store, CONFIG, now=DAY + 60)
        self.assertEqual(self.store.rows()[1]["state"], "held")
        self.assertEqual([r["case_id"] for r in self.store.dial_list()], [2])

    def test_status(self):
        self.assertFalse(poller.status(self.store)[1])
        self.store.set_progress("changes", 0)
        self.assertTrue(poller.status(self.store, now=120)[1])
        self.assertFalse(poller.status(self.store, now=1200)[1])

    def test_only_one_poller(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "poller.lock"
            first = poller.only_one_poller(path)
            self.assertIsNone(poller.only_one_poller(path))
            first.close()
            second = poller.only_one_poller(path)
            self.assertIsNotNone(second)
            second.close()


class NumberCheck(unittest.TestCase):
    LEAD = {"case_id": 1, "contact_id": 11, "phone": "+14015550100"}

    def conflicts(self, *others, contact=None, matches=None):
        client = mock.Mock()
        client.phone_matches.return_value = matches or [
            {"caseID": i, "uniqueContactId": 11} for i in range(1, len(others) + 2)]
        client.case.side_effect = others
        client.contact.return_value = contact or {}
        return number_conflicts(client, self.LEAD, CONFIG)

    def other(self, dialer=None, **change):
        rows = [{"statusTypeName": "Dialer Status", "statusName": dialer}] if dialer else []
        return {**make_case(2), "secondStatuses": rows, **change}

    def test_number_on_one_case_only(self):
        self.assertEqual(self.conflicts(), [])

    def test_other_case_signed(self):
        signed = {"retainedDate": "2026-12-01T00:00:00Z"}
        self.assertTrue(self.conflicts(self.other(**signed)))
        # A finished case does not stop the person from being a new lead.
        self.assertEqual(self.conflicts(
            self.other(**signed, caseClosedDate="2026-12-02T00:00:00Z")), [])

    def test_other_case_dialer_status(self):
        closed = {"caseClosedDate": "2026-12-02T00:00:00Z"}
        self.assertTrue(self.conflicts(self.other("Do not Dial")))
        self.assertTrue(self.conflicts(self.other("Do not Dial", **closed)))
        self.assertTrue(self.conflicts(self.other("In the Dialer")))
        self.assertEqual(self.conflicts(self.other("In the Dialer", **closed)), [])

    def test_unreadable_or_shared_number(self):
        self.assertTrue(self.conflicts(None))
        self.assertTrue(self.conflicts(*[self.other()] * 6))
        self.assertTrue(self.conflicts(matches=[{"caseID": 9, "uniqueContactId": 11}]))

    def test_opted_out_on_another_contact_card(self):
        matches = [{"caseID": 1, "uniqueContactId": 11}, {"uniqueContactId": 12}]
        for contact, blocked in (
                ({"preventAutoContact": True}, True),
                ({"phones": [{"phoneNumber": "401-555-0100", "preventAutoContact": True}]}, True),
                ({"phones": [{"phoneNumber": "401-555-0999", "preventAutoContact": True}]}, False)):
            self.assertEqual(bool(self.conflicts(contact=contact, matches=matches)), blocked)


class Client(unittest.TestCase):
    def client(self, *replies):
        client = sa_client.SmartAdvocate("https://example.test", "x")
        client._send = mock.Mock(side_effect=list(replies))
        return client

    LOGIN = (200, {}, {"token": "t", "expiresIn": 7200})

    def test_logs_in_again_after_401(self):
        client = self.client(self.LOGIN, (401, {}, None), self.LOGIN, (200, {}, [{"caseID": 5}]))
        self.assertEqual(client.open_cases_with_status(1235), {5})

    def test_login_is_renewed_before_it_expires(self):
        rows = (200, {}, [{"caseID": 5}])
        client = self.client(self.LOGIN, rows, rows, self.LOGIN, rows)
        with mock.patch("sa_client.time.monotonic", side_effect=lambda: clock):
            clock = 0
            client.open_cases_with_status(45)
            clock = 6800  # still valid
            client.open_cases_with_status(45)
            self.assertEqual(client._send.call_count, 3)
            clock = 6901  # less than 5 minutes left
            client.open_cases_with_status(45)
        self.assertEqual(client._send.call_count, 5)

    def test_reads_every_page(self):
        client = self.client(self.LOGIN, (200, {}, [1, 2]), (200, {}, [3]))
        self.assertEqual(list(client.changed_cases(0, 60, page_size=2)), [1, 2, 3])

    def test_bad_token_is_not_retried(self):
        client = self.client((400, {}, {"message": "no"}))
        with self.assertRaises(sa_client.SAFatal):
            client.case(1)
        self.assertEqual(client._send.call_count, 1)

    def test_empty_search_reply_is_an_error(self):
        with self.assertRaises(sa_client.SAError):
            self.client(self.LOGIN, (204, {}, None)).open_cases_with_status(1235)


if __name__ == "__main__":
    unittest.main()
