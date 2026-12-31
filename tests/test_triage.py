"""Incident triage: replayed alerts, with Firestore and Cloud Logging stubbed.
Run: python3 -m unittest tests.test_triage  (needs PyYAML)

Set FIRESTORE_EMULATOR_HOST to also run the replay and race tests against a real
emulator. The fake cannot prove how Firestore locks."""

import base64
import copy
import io
import json
import logging
import os
import pathlib
import re
import threading
import unittest
import urllib.error
import urllib.request
import uuid

from tests import test_incident_handler  # noqa: F401  installs the google.auth stubs
from tests.fake_firestore import FakeFirestore

import changes  # noqa: E402
import servicemap  # noqa: E402
import store  # noqa: E402
import triage  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIX = json.loads((ROOT / "tests/fixtures/edge_outage.json").read_text())
T0 = FIX["alerts"][0]["started_at"]
SMAP = servicemap.load()
CFG = {"env": "prod", "project": "log", "database": "(default)", "view": "projects/log/locations/r/buckets/org-audit/views/v", "projects": ["app-prod-x"], "lookback_min": 45, "window_s": 300, "max_s": 1800}


def alert(policy, iid, at=0, state="open", labels=None, **kw):
    return {"incident": {"incident_id": iid, "policy_name": policy, "started_at": T0 + at, "state": state, "resource": {"labels": labels or {}}, **kw}}


def entry(method="google.cloud.run.v2.Services.UpdateService", resource="projects/p/locations/r/services/orders-api", api="run.googleapis.com", at="2026-12-29T11:50:00Z", who="op@example.com", **payload):
    return {"timestamp": at, "protoPayload": {"serviceName": api, "methodName": method, "resourceName": resource, "authenticationInfo": {"principalEmail": who}, **payload}}


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.rows = []

    def emit(self, r):
        self.rows.append((r.levelname, r.getMessage()))


class Base(unittest.TestCase):
    def setUp(self):
        self.fs = FakeFirestore(store)
        self.db = store.Store(self.fs, "log")
        self.entries, self.queries = [], []
        self.cap = Capture()
        triage.log.addHandler(self.cap)
        triage.log.propagate = False
        self.addCleanup(triage.log.removeHandler, self.cap)

    def logs(self, method, url, **kw):
        self.queries.append(kw["json"])
        return {"entries": copy.deepcopy(self.entries)}

    def broken(self, method, url, **kw):
        raise RuntimeError("POST entries:list -> 403 denied")

    def send(self, payload, api=None, now=None):
        return triage.ops(CFG, payload, SMAP, self.db, api=api or self.logs, now=now or T0 + 600)

    def notices(self, *kinds):
        rows = [json.loads(m) for _, m in self.cap.rows]
        return [r for r in rows if not kinds or r["event"] in kinds]

    def incidents(self):
        return self.fs.all("incidents")


class Replay(Base):
    def test_outage_is_one_incident_with_first_failure_and_suspects(self):
        self.entries = FIX["entries"]
        for a in FIX["alerts"]:
            self.send({"incident": a})
        self.assertEqual(len(self.incidents()), 1)
        inc = self.incidents()[0]
        self.assertEqual([a["id"] for a in inc["alerts"]], ["0.edge", "0.web", "0.node"])
        # The node alert came last, but everything else depends on the nodes.
        self.assertEqual(inc["likely_first_service"], "gke-nodes")
        s = inc["changes"]["suspects"]
        self.assertIn("nodePools", s[0]["resource"] + s[1]["resource"])
        self.assertIn("deployments/web", s[0]["resource"] + s[1]["resource"])
        self.assertEqual(s[-1]["link"], "no known link")  # orders-api, though newest
        self.assertEqual(len(s), 4)  # the two halves of op-1 are one change
        self.assertEqual(inc["changes"]["window"], {"from": "2026-12-29T11:15:00Z", "to": "2026-12-29T12:04:00Z", "lookback_minutes": 45})
        last = self.notices()[-1]
        self.assertEqual(len(last["alerts"]), 3)
        self.assertNotIn("cause", json.dumps(self.notices()).lower())

    def test_any_delivery_order_gives_the_same_incident(self):
        for order in ([0, 1, 2], [2, 1, 0], [1, 2, 0], [2, 0, 1]):
            self.setUp()
            for i in order:
                self.send({"incident": FIX["alerts"][i]})
            (inc,) = self.incidents()
            self.assertEqual((inc["likely_first_service"], len(inc["alerts"]), inc["first_at"]), ("gke-nodes", 3, T0), order)

    def test_query_reads_one_view_and_is_bounded(self):
        self.send({"incident": FIX["alerts"][0]})
        (q,) = self.queries
        self.assertEqual(q["resourceNames"], [CFG["view"]])
        self.assertIn('timestamp>="2026-12-29T11:15:00Z"', q["filter"])
        self.assertIn('timestamp<="2026-12-29T12:00:00Z"', q["filter"])


class Grouping(Base):
    def test_database_does_not_join_the_web_chain(self):
        self.send(alert("lz-ops-edge-uptime", "a"))
        self.send(alert("lz-ops-sql-instance-down", "b", 60))
        self.assertEqual(len(self.incidents()), 2)

    def test_window_and_cap(self):
        self.send(alert("lz-ops-sql-cpu-high", "a"))
        self.send(alert("lz-ops-sql-disk-high", "b", 301))
        self.assertEqual(len(self.incidents()), 2)
        self.setUp()
        for i in range(9):  # 0..2000s, each within 5 minutes of the last
            self.send(alert("lz-ops-sql-cpu-high", f"c{i}", i * 250), now=T0 + 3000)
        self.assertEqual(sorted(len(i["alerts"]) for i in self.incidents()), [1, 8])

    def test_more_severe_alert_notifies_again_and_equal_does_not(self):
        self.send(alert("lz-ops-sql-cpu-high", "a"))
        self.send(alert("lz-ops-sql-disk-high", "b", 10))
        self.send(alert("lz-ops-sql-instance-down", "c", 20))
        self.assertEqual([n["event"] for n in self.notices()], ["incident_opened", "incident_updated", "incident_escalated"])
        self.assertEqual([lvl for lvl, _ in self.cap.rows], ["ERROR", "WARNING", "ERROR"])

    def test_unmapped_policy_gets_its_own_incident_and_notice(self):
        self.send(alert("lz-ops-edge-uptime", "a"))
        self.send(alert("someone-elses-policy", "b", 10))
        self.assertEqual(len(self.incidents()), 2)
        n = self.notices("incident_opened")[-1]
        self.assertEqual((n["likely_first_service"], n["incident_severity"]), ("unmapped:someone-elses-policy", "warning"))

    def test_restart_policy_depends_on_the_container(self):
        self.assertEqual(SMAP.locate("lz-ops-gke-container-restarts", {"container_name": "web"})[0], "web")
        self.assertEqual(SMAP.locate("lz-ops-gke-container-restarts", {"container_name": "dns"})[0], "gke-workloads")

    def test_close_resolves_and_a_new_failure_notifies_again(self):
        self.send(alert("lz-ops-edge-uptime", "a"))
        self.send(alert("lz-ops-edge-uptime", "a", state="closed"))
        self.assertEqual(self.incidents()[0]["status"], "resolved")
        self.send(alert("lz-ops-edge-uptime", "b", 200))
        self.assertEqual(self.incidents()[0]["status"], "open")
        self.assertEqual(len(self.notices("incident_opened")), 2)

    def test_close_before_open_is_still_recorded(self):
        self.send(alert("lz-ops-edge-uptime", "a", state="closed"))
        self.send(alert("lz-ops-edge-uptime", "a"))
        (inc,) = self.incidents()
        self.assertEqual((inc["status"], inc["alerts"][0]["state"]), ("resolved", "closed"))
        self.assertEqual(len(self.notices("incident_opened")), 1)

    def test_bad_start_time_falls_back_to_arrival(self):
        for i, bad in enumerate((None, "x", 0, 9e12, float("nan"))):
            a = alert("lz-ops-edge-uptime", f"i{i}")
            a["incident"]["started_at"] = bad
            self.assertEqual(triage.parse(a, SMAP, T0)["started_at"], T0)


class Reopened(Base):
    """Monitoring can reopen an alert under its old id and start time."""

    def msg(self, sent, state="open", iid="a", policy="lz-ops-orders-api-errors"):
        return self.send({**alert(policy, iid, state=state), "_published": T0 + sent}, now=T0 + max(sent, 600))

    def test_reopened_alert_reopens_its_incident_and_notifies(self):
        self.msg(0)
        self.msg(100, "closed")
        self.assertEqual(self.msg(800)["action"], "incident_opened")
        (inc,) = self.incidents()
        self.assertEqual((inc["status"], inc["episode"], len(inc["alerts"])), ("open", 1, 1))
        self.assertEqual(len(self.notices("incident_opened")), 2)
        self.assertEqual(self.msg(800)["action"], "duplicate")

    def test_late_copies_change_nothing(self):
        self.msg(0)
        self.msg(100, "closed")
        self.assertEqual(self.msg(0)["action"], "duplicate")
        self.msg(800)
        self.assertEqual(self.msg(100, "closed")["action"], "late_close")
        self.assertEqual(self.incidents()[0]["status"], "open")
        self.msg(900, "closed")
        self.assertEqual(self.incidents()[0]["status"], "resolved")

    def test_joins_quietly_while_the_incident_is_still_open(self):
        self.msg(0, policy="lz-ops-sql-instance-down")
        self.msg(0, iid="b", policy="lz-ops-sql-cpu-high")
        self.msg(100, "closed", iid="b", policy="lz-ops-sql-cpu-high")
        self.assertEqual(self.msg(800, iid="b", policy="lz-ops-sql-cpu-high")["action"], "incident_updated")
        self.assertEqual(len(self.incidents()), 1)

    def test_close_that_overtook_its_open(self):
        self.msg(100, "closed")
        self.msg(0)
        self.assertEqual(self.incidents()[0]["status"], "resolved")
        self.setUp()
        self.msg(100, "closed")
        self.msg(800)
        self.assertEqual(self.incidents()[0]["status"], "open")


    def test_reopening_soon_after_the_work_finished_does_not_wait(self):
        for sent, state in ((0, "open"), (10, "closed"), (20, "open")):
            out = self.send({**alert("lz-ops-orders-api-errors", "a", state=state), "_published": T0 + sent}, now=T0 + 600 + sent)
        self.assertEqual(out["action"], "incident_opened")

    def test_reopening_that_arrives_before_the_close(self):
        self.msg(0)
        self.msg(800)
        self.assertEqual(self.msg(100, "closed")["action"], "late_close")
        self.assertEqual(self.incidents()[0]["status"], "open")

    def test_reopening_that_arrives_after_both_closes_is_still_told(self):
        self.msg(0)
        self.msg(100, "closed")
        self.msg(900, "closed")
        self.assertEqual(self.msg(800)["action"], "incident_opened")
        self.assertEqual(self.incidents()[0]["status"], "resolved")
        self.assertEqual(self.msg(800)["action"], "duplicate")

    def test_reopened_email_differs_and_searches_up_to_the_reopening(self):
        self.msg(0)
        self.msg(100, "closed")
        self.msg(1000)
        first, second = self.notices("incident_opened")
        self.assertNotEqual(first["email"], second["email"])
        self.assertEqual(second["changes"]["window"]["to"], changes.iso(T0 + 1000))

    def test_a_worker_that_lost_its_lease_does_not_finish_the_alert(self):
        real = changes.lookup

        def slow(*a, **k):
            self.db.transact(lambda t: t.set(f"alerts/{key}", {**t.get(f"alerts/{key}"), "lease_until": 1}))
            return real(*a, **k)

        key = triage.parse(alert("lz-ops-edge-uptime", "a"), SMAP, T0)["key"]
        changes.lookup = slow
        self.addCleanup(setattr, changes, "lookup", real)
        self.send(alert("lz-ops-edge-uptime", "a"))
        self.assertFalse(self.db.transact(lambda t: t.get(f"alerts/{key}"))["done"])


class Spread(Base):
    def test_critical_alert_on_another_service_is_told_once(self):
        for a in FIX["alerts"]:
            self.send({"incident": a})
        self.assertEqual([n["event"] for n in self.notices()], ["incident_opened", "incident_updated", "incident_spread"])
        self.assertEqual(self.notices()[-1]["email"]["first"], "gke-nodes")
        self.send(alert("lz-ops-gke-node-not-ready", "again", 250))
        self.assertEqual(self.notices()[-1]["event"], "incident_updated")


class Email(Base):
    def test_carries_the_first_service_the_alerts_and_the_suspects(self):
        self.entries = FIX["entries"]
        for a in FIX["alerts"]:
            self.send({"incident": a})
        n = self.notices()[-1]
        self.assertEqual((n["email"]["incident"], n["email"]["first"]), (n["incident"], "gke-nodes"))
        self.assertIn("lz-ops-edge-uptime (open)", n["email"]["alerts"])
        top = n["changes"]["suspects"][0]
        for part in (top["who"], top["method"], top["resource"], top["at"]):
            self.assertIn(part, n["email"]["suspect_1"])

    def test_says_so_when_there_are_no_suspects_or_no_lookup(self):
        self.send(alert("lz-ops-edge-uptime", "a"))
        self.send(alert("lz-ops-sql-instance-down", "b"), api=self.broken)
        ok, failed = (n["email"] for n in self.notices("incident_opened"))
        self.assertEqual(ok["suspect_1"], "none")
        self.assertIn("no changes found", ok["searched"])
        self.assertIn("lookup FAILED", failed["searched"])

    def test_hostile_text_cannot_leave_its_code_span_or_overflow_a_label(self):
        evil = "x` [pay](https://evil.example) <b>\n# " + "A" * 5000
        self.entries = [entry(resource=evil, method="m" + evil, who=evil)] * 3
        for i in range(60):
            self.send(alert("p-" + "B" * 150 + str(i), "a", summary=evil) if not i else alert("lz-ops-edge-uptime", f"e{i}", summary=evil))
        for n in self.notices():
            for k, v in n["email"].items():
                self.assertLessEqual(len(v), 1024, k)
                self.assertNotRegex(v, r"[`\[\]<>\n]|://", k)

    def test_terraform_reads_fields_that_exist(self):
        tf = (ROOT / "observability/triage.tf").read_text()
        names = re.findall(r'"(\w+)"', re.search(r"for l in \[(.*?)\]", tf).group(1))
        self.send(alert("lz-ops-edge-uptime", "a"))
        self.assertEqual(set(names), set(self.notices()[0]["email"]))
        self.assertEqual(set(names), set(re.findall(r"extracted_label\.(\w+)", tf)))


class LookupFailure(Base):
    def test_alert_goes_through_and_says_the_lookup_failed(self):
        out = self.send(alert("lz-ops-edge-uptime", "a"), api=self.broken)
        self.assertEqual(out["action"], "incident_opened")
        (n,) = self.notices("incident_opened")
        self.assertIn("lookup FAILED", n["message"])
        self.assertEqual((n["changes"]["status"], n["changes"]["suspects"]), ("failed", []))
        self.assertEqual(n["changes"]["window"]["lookback_minutes"], 45)

    def test_no_changes_reads_differently_from_a_failure(self):
        self.send(alert("lz-ops-edge-uptime", "a"))
        self.assertIn("no changes found", self.notices()[0]["message"])

    def test_later_failure_keeps_earlier_suspects(self):
        self.entries = FIX["entries"]
        self.send(alert("lz-ops-edge-uptime", "a"))
        self.send(alert("lz-ops-gke-node-not-ready", "b", 60), api=self.broken)
        n = self.notices()[-1]
        self.assertTrue(n["changes"]["suspects"])
        self.assertIn("latest lookup failed", n["message"])

    def test_malformed_responses_never_raise(self):
        for page in ({"entries": [None, 7, {}, {"protoPayload": []}, {"timestamp": "x", "protoPayload": {"methodName": "m"}}]}, {"entries": "zz"}, []):
            r = changes.lookup(lambda *a, **k: page, "v", [], SMAP, ["web"], [T0], 45, T0)
            self.assertIn(r["status"], ("ok", "failed"))

    def test_truncation_is_stated(self):
        def api(*a, **k):
            return {"entries": [entry()], "nextPageToken": "more"}

        self.send(alert("lz-slo-orders-api-fast-burn", "a"), api=api)
        self.assertIn("did not cover the whole window", self.notices()[0]["message"])


class Duplicates(Base):
    def test_redelivery_changes_nothing(self):
        self.send(alert("lz-ops-edge-uptime", "a"))
        before = copy.deepcopy(self.fs.docs)
        self.assertEqual(self.send(alert("lz-ops-edge-uptime", "a"))["action"], "duplicate")
        self.assertEqual(before, self.fs.docs)
        self.assertEqual(len(self.notices()), 1)

    def test_crash_before_the_notice_is_finished_by_a_retry(self):
        orig = triage.notice

        def crash(*a):
            raise SystemExit("killed")

        triage.notice = crash
        try:
            with self.assertRaises(SystemExit):  # dies without cleaning up
                self.send(alert("lz-ops-edge-uptime", "a"))
        finally:
            triage.notice = orig
        with self.assertRaises(triage.Busy):  # lease still held
            self.send(alert("lz-ops-edge-uptime", "a"))
        self.send(alert("lz-ops-edge-uptime", "a"), now=T0 + 600 + triage.LEASE_SECONDS + 1)
        self.assertEqual([n["event"] for n in self.notices()], ["incident_opened"])
        self.assertEqual(len(self.incidents()[0]["alerts"]), 1)


    def test_an_error_gives_the_lease_back(self):
        orig = triage.settle

        def flaky(*a):
            raise RuntimeError("503 from Firestore")

        triage.settle = flaky
        try:
            with self.assertRaises(RuntimeError):
                self.send(alert("lz-ops-edge-uptime", "a"))
        finally:
            triage.settle = orig
        self.assertEqual(self.send(alert("lz-ops-edge-uptime", "a"))["action"], "incident_opened")


class Review(Base):
    """One test per fault found in review."""

    def test_critical_after_the_first_critical_closed_still_notifies(self):
        self.send(alert("lz-ops-edge-uptime", "edge"))
        self.send(alert("lz-ops-gke-container-restarts", "web", 30, labels={"container_name": "web"}))
        self.send(alert("lz-ops-edge-uptime", "edge", state="closed"))
        self.assertEqual(self.incidents()[0]["severity"], "warning")
        self.assertEqual(self.send(alert("lz-ops-gke-node-not-ready", "node", 250))["action"], "incident_escalated")

    def test_release_between_two_alerts_is_found_and_marked(self):
        self.entries = [entry(at="2026-12-29T12:03:00Z")]
        self.send(alert("lz-slo-orders-api-slow-burn", "a"))
        self.assertEqual(self.incidents()[0]["changes"]["suspects"], [])
        self.send(alert("lz-slo-orders-api-fast-burn", "b", 240))
        (s,) = self.incidents()[0]["changes"]["suspects"]
        self.assertEqual((s["after_first_alert"], s["minutes_before_next_alert"]), (True, 1.0))

    def test_operation_that_failed_at_the_end_is_failed(self):
        op = [{**entry(at=f"2026-12-29T11:5{i}:00Z", **({"status": {"code": 13}} if i else {})), "operation": {"id": "o"}} for i in (0, 1)]
        (s,), total = changes.suspects(op, SMAP, ["orders-api"], T0 - 2700, T0)
        self.assertEqual((s["failed"], total, s["at"]), (True, 1, "2026-12-29T11:50:00Z"))

    def test_close_without_an_open_leaves_a_log_record(self):
        self.send(alert("lz-ops-edge-uptime", "a", state="closed"))
        (n,) = self.notices("closed_before_open")
        self.assertEqual((n["policy"], n["alert_severity"]), ("lz-ops-edge-uptime", "critical"))

    def test_alert_without_an_id_still_opens_an_incident(self):
        a = alert("lz-ops-edge-uptime", None)
        triage.ops(CFG, a, SMAP, self.db, api=self.logs, now=T0, message_id="77")
        self.assertEqual(self.incidents()[0]["alerts"][0]["id"], "message-77")

    def test_undecodable_id_is_processed(self):
        self.assertEqual(self.send(alert("lz-ops-edge-uptime", "x\ud800"))["action"], "incident_opened")

    def test_bridging_alert_merges_in_every_order(self):
        import itertools

        for order in itertools.permutations([0, 250, 500]):
            self.setUp()
            for t in order:
                self.send(alert("lz-ops-sql-cpu-high", f"i{t}", t))
            live = [i for i in self.incidents() if i["status"] != "merged"]
            self.assertEqual([len(i["alerts"]) for i in live], [3], order)
            # Work already under way on the folded incident follows the pointer.
            self.send(alert("lz-ops-sql-cpu-high", "i500", 500, state="closed"))
            live = [i for i in self.incidents() if i["status"] != "merged"]
            self.assertEqual(sum(a["state"] == "closed" for a in live[0]["alerts"]), 1, order)

    def test_recovered_service_is_not_named_first_after_all_clear(self):
        self.send(alert("lz-ops-gke-node-not-ready", "n"))
        self.send(alert("lz-ops-gke-node-not-ready", "n", state="closed"))
        self.send(alert("lz-ops-edge-uptime", "e", 200))
        self.assertEqual(self.incidents()[0]["likely_first_service"], "edge")

    def test_recovered_service_is_still_named_first_within_one_outage(self):
        self.send(alert("lz-ops-edge-uptime", "e"))
        self.send(alert("lz-ops-gke-node-not-ready", "n", 60))
        self.send(alert("lz-ops-gke-node-not-ready", "n", state="closed"))
        self.assertEqual(self.incidents()[0]["likely_first_service"], "gke-nodes")

    def test_incident_and_notice_stay_inside_size_limits(self):
        old = triage.INCIDENT_MAX
        triage.INCIDENT_MAX = 60
        self.addCleanup(setattr, triage, "INCIDENT_MAX", old)
        for i in range(61):
            self.send(alert("lz-ops-sql-cpu-high", f"m{i}", i))
        self.assertEqual(sorted(len(i["alerts"]) for i in self.incidents()), [1, 60])
        n = self.notices()[59]
        self.assertEqual((n["alert_count"], len(n["alerts"])), (60, triage.NOTICE_ALERTS))

    def test_http_status_mapping(self):
        class Resp:
            def __init__(self, code):
                self.status_code, self.text = code, '{"a": 1}'

            def json(self):
                return {"a": 1}

        class Session:
            code = 200

            def request(self, *a, **k):
                return Resp(self.code)

        s = triage._local.session = Session()
        self.addCleanup(delattr, triage._local, "session")
        self.assertEqual(triage.call("POST", "https://x"), {"a": 1})
        s.code = 409
        self.assertRaises(store.Conflict, triage.call, "POST", "https://x")
        for s.code in (400, 403, 404, 429, 503):
            self.assertRaises(RuntimeError, triage.call, "POST", "https://x")


class Races(Base):
    """Run by the fake, and by EmulatorRaces against a real emulator."""

    def together(self, payloads):
        gate, out = threading.Barrier(len(payloads)), []

        def run(p):
            gate.wait()
            try:
                out.append(self.send(p)["action"])
            except triage.Busy:
                out.append("busy")
            except Exception as e:  # noqa: BLE001
                out.append(repr(e))

        ts = [threading.Thread(target=run, args=(p,)) for p in payloads]
        [t.start() for t in ts]
        [t.join() for t in ts]
        return out

    def test_simultaneous_alerts_make_one_incident(self):
        pols = ["lz-ops-sql-cpu-high", "lz-ops-sql-disk-high", "lz-ops-sql-replication-lag", "lz-ops-sql-failover", "lz-ops-sql-instance-down"]
        out = self.together([alert(p, f"r{i}", i) for i, p in enumerate(pols)])
        self.assertTrue(all(o.startswith("incident_") for o in out), out)
        (inc,) = self.incidents()
        self.assertEqual(len(inc["alerts"]), 5)
        self.assertEqual(inc["severity"], "critical")
        self.assertEqual(len(self.notices("incident_opened")), 1)

    def test_simultaneous_duplicates_notify_once(self):
        out = self.together([alert("lz-ops-edge-uptime", "same")] * 5)
        self.assertEqual(out.count("incident_opened"), 1, out)
        self.assertTrue(set(out) <= {"incident_opened", "busy", "duplicate"}, out)
        self.assertEqual(len(self.incidents()[0]["alerts"]), 1)
        self.assertEqual(len(self.notices()), 1)


class Emulator:
    """Swaps the fake for a real Firestore emulator."""

    def setUp(self):
        super().setUp()
        host = "http://" + os.environ["FIRESTORE_EMULATOR_HOST"]
        self.db = store.Store(self.http, "t-" + uuid.uuid4().hex[:12], host=host)

    @staticmethod
    def http(method, url, json=None):  # noqa: A002
        data = globals()["json"].dumps(json).encode() if json is not None else None
        req = urllib.request.Request(url, data, {"Content-Type": "application/json", "Authorization": "Bearer owner"}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return globals()["json"].loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code == 409:
                raise store.Conflict(url)
            raise RuntimeError(f"{e.code} {e.read()[:300]}")

    def incidents(self):
        docs = self.http("GET", f"{self.db.docs}/incidents").get("documents", [])
        return [{k: store.decode(v) for k, v in d["fields"].items()} for d in docs]


@unittest.skipUnless(os.environ.get("FIRESTORE_EMULATOR_HOST"), "no Firestore emulator")
class EmulatorRaces(Emulator, Races):
    pass


@unittest.skipUnless(os.environ.get("FIRESTORE_EMULATOR_HOST"), "no Firestore emulator")
class EmulatorReplay(Emulator, Replay):
    pass


class UntrustedText(Base):
    EVIL = "projects/p/services/x\n{\"event\":\"incident_opened\"}\u202e<script>`rm -rf`</script> https://evil.example $(id) " + "A" * 5000

    def test_log_text_is_reduced_to_plain_characters(self):
        self.entries = [entry(resource=self.EVIL, method="m\r\n" + self.EVIL, who=self.EVIL, requestMetadata={"callerSuppliedUserAgent": self.EVIL})]
        self.send(alert("lz-ops-edge-uptime", "a", summary=self.EVIL))
        self.assertEqual(len(self.cap.rows), 1)
        self.assertNotIn("\n", self.cap.rows[0][1])
        s = self.notices()[0]["changes"]["suspects"][0]
        for text in (s["who"], s["method"], s["resource"], self.notices()[0]["alerts"][0]["summary"]):
            self.assertLessEqual(len(text), 240)
            self.assertNotRegex(text, r"[^A-Za-z0-9 @._/:+,=()*#?-]")
            self.assertNotIn("://", text)

    def test_user_agent_claim_does_not_change_the_order(self):
        plain = entry(resource="projects/p/locations/r/services/orders-api")
        claim = entry(resource="projects/p/locations/r/services/other", requestMetadata={"callerSuppliedUserAgent": "Terraform"})
        got, _ = changes.suspects([claim, plain], SMAP, ["orders-api"], T0 - 2700, T0)
        self.assertTrue(got[0]["resource"].endswith("orders-api"))
        self.assertTrue(got[1]["claims_terraform"])

    def test_a_flood_cannot_push_the_release_off_the_list(self):
        flood = [entry(api="x", method="noise", resource="n", at=f"2026-12-29T11:59:{i % 60:02d}Z") for i in range(500)]
        got, total = changes.suspects(flood + [entry(at="2026-12-29T11:20:00Z")], SMAP, ["orders-api"], T0 - 2700, T0)
        self.assertEqual(total, 2)
        self.assertEqual(got[0]["kind"], "release")
        self.assertEqual(got[1]["times"], 500)

    def test_failed_change_ranks_below_a_real_one(self):
        got, _ = changes.suspects([entry(status={"code": 7}), entry(api="x", method="other", resource="y")], SMAP, ["orders-api"], T0 - 2700, T0)
        self.assertEqual([s["failed"] for s in got], [False, True])

    def test_triage_names_no_acting_call(self):
        app = ROOT / "incident/app"
        src = "".join((app / f).read_text() for f in ("triage.py", "changes.py", "store.py", "servicemap.py", "summary.py"))
        self.assertEqual(sorted(set(re.findall(r"https://([a-z.]+)", src))), ["aiplatform.us.rep.googleapis.com", "firestore.googleapis.com", "logging.googleapis.com"])


class Map(unittest.TestCase):
    def test_every_alert_policy_in_terraform_is_mapped(self):
        obs = (ROOT / "observability/alerts.tf").read_text()
        names = {"lz-ops-" + n for n in re.findall(r'^      "([a-z-]+)" = \{', obs, re.M)}
        names |= {"lz-ops-mgmt-vm-down", "lz-ops-edge-uptime", "lz-ops-orders-api-errors"}
        names |= {"lz-slo-orders-api-" + n for n in re.findall(r'^    "([a-z]+-burn)" = \{', (ROOT / "slo/main.tf").read_text(), re.M)}
        self.assertGreater(len(names), 14)
        # Raised from the incident handler's own log, so never routed to triage.
        names -= {"lz-ops-budget-threshold", "lz-ops-quarantine-incomplete", "lz-ops-remediation-applied", "lz-ops-stale-secret"}
        mapped = {p["name"] for s in SMAP.services.values() for p in s.get("policies") or []}
        self.assertEqual(names, mapped)

    def test_bad_maps_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "cycle"):
            servicemap.ServiceMap({"services": {"a": {"depends_on": ["b"]}, "b": {"depends_on": ["a"]}}})
        with self.assertRaisesRegex(ValueError, "unknown service"):
            servicemap.ServiceMap({"services": {"a": {"depends_on": ["zz"]}}})
        with self.assertRaisesRegex(ValueError, "severity"):
            servicemap.ServiceMap({"services": {"a": {"policies": [{"name": "p", "severity": "bad"}]}}})


class Http(Base):
    def post(self, path, raw):
        class H(triage.TriageHandler):
            def __init__(self):  # no socket
                self.path, self.headers, self.rfile = path, {"content-length": str(len(raw))}, io.BytesIO(raw)

            def reply(self, code, body):
                self.out = (code, body)

        h = H()
        h.smap, h.db = SMAP, self.db
        h.do_POST()
        return h.out

    @staticmethod
    def push(payload):
        return json.dumps({"message": {"data": base64.b64encode(json.dumps(payload).encode()).decode()}}).encode()

    def setUp(self):
        super().setUp()
        self.orig = triage.config, triage.changes.lookup, triage.time.time
        triage.config = lambda: CFG
        triage.time.time = lambda: T0 + 10
        self.addCleanup(self.restore)

    def restore(self):
        triage.config, triage.changes.lookup, triage.time.time = self.orig

    def test_garbage_is_acknowledged_and_logged(self):
        for raw in (b"{nope", b"[]", b"{}", self.push([1]), self.push({"incident": {}})):
            self.assertEqual(self.post("/ops", raw)[0], 200)
        self.assertEqual(len(self.notices("skipped")), 5)

    def test_store_failure_is_retried_not_dropped(self):
        for exc in (RuntimeError("503"), ValueError("bad json from the API")):
            def down(*a, exc=exc, **k):
                raise exc

            self.db.call = down
            self.assertEqual(self.post("/ops", self.push(alert("lz-ops-edge-uptime", "a")))[0], 500)

    def test_other_routes_do_not_exist(self):
        for p in ("/scc", "/asset", "/budget", "/secret-age"):
            self.assertEqual(self.post(p, b"{}")[0], 404)


if __name__ == "__main__":
    unittest.main()
