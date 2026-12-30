"""Action levels, cooldowns and approvals, on a fake Firestore and a cloud that
keeps its state, so an action that ran twice is visible.

Run: python3 -m unittest tests.test_actions  (needs PyYAML)
Set FIRESTORE_EMULATOR_HOST to also run the races against a real emulator."""

import base64
import json
import logging
import os
import re
import threading
import unittest
import uuid
from pathlib import Path

from tests import test_incident_handler as base  # installs the google.auth stubs
from tests.fake_firestore import FakeFirestore
from tests.test_triage import Emulator

import actions
import store

handler = base.handler
ROOT = Path(__file__).resolve().parent.parent
NODE, SQL, EDGE = "lz-ops-gke-node-not-ready", "lz-ops-sql-instance-down", "lz-ops-edge-uptime"
ORDERS = "lz-ops-orders-api-errors"
CFG = dict(
    base.CFG, dry_run=False, sql_live=True, web_namespace="app", web_deployment="web", web_min_replicas=2,
    remediate_projects=[], actions_project="log", actions_database="incident-actions",
    release_service="orders-api", release_location="us-central1",
)  # fmt: skip
T0 = 1_800_000_000


class Cloud:
    def __init__(self):
        self.nodes, self.zones, self.replicas, self.writes, self.fail = 1, ["a", "b"], 0, [], set()
        self.lock = threading.Lock()
        # release: [created, ready, requests, errors]
        self.releases = {"r1": [T0 - 90000, True, 5000, 0], "r2": [T0 - 9000, True, 900, 1], "r3": [T0 - 300, True, 400, 200]}
        self.traffic = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}]
        # The last 10 minutes, [requests, errors], and requests just before r3.
        self.recent, self.before = {"r3": [400, 200]}, {"r2": 300}
        self.rolling, self.queries, self.patches = False, [], []

    def __call__(self, method, url, **kw):
        what = url.split("?")[0].rsplit("/", 1)[-1].split(":")[-1]
        with self.lock:
            if what in self.fail:
                raise RuntimeError(f"{what} -> 503")
            if method != "GET":
                self.writes.append(what)
            if what == "setSize":
                self.nodes = kw["json"]["nodeCount"]
            elif what == "failover":
                self.zones.reverse()
            elif what == "pool-default":
                return {"initialNodeCount": 1, "instanceGroupUrls": ["https://x/ig"]}
            elif what == "orders-api":
                if method == "PATCH":
                    self.patches.append(kw)
                    self.traffic = kw["json"]["traffic"]
                    return {"name": "operations/1"}
                newest = max(self.releases, key=lambda n: self.releases[n][0])
                base_ = "projects/p/locations/l/services/orders-api/revisions/"
                status = [{**t, "revision": base_ + t.get("revision", newest)} for t in self.traffic]
                return {"etag": "e1", "reconciling": self.rolling, "latestReadyRevision": base_ + newest, "traffic": self.traffic, "trafficStatuses": status}
            elif what == "revisions":
                rows = [{"name": "x/revisions/" + n, "createTime": actions.iso(c), "conditions": [{"type": "Ready", "state": "CONDITION_SUCCEEDED" if ok else "CONDITION_FAILED"}]} for n, (c, ok, _, _) in self.releases.items()]
                page = int(kw["params"].get("pageToken", 0))  # one release a page
                return {"revisions": rows[page : page + 1], **({"nextPageToken": str(page + 1)} if page + 1 < len(rows) else {})}
            elif what == "timeSeries":
                self.queries.append(kw["params"])
                q = kw["params"]
                if q["interval.endTime"] != actions.iso(handler.time.time()):
                    seen = {n: [v, 0] for n, v in self.before.items()}
                elif int(q["aggregation.alignmentPeriod"][:-1]) <= 600:
                    seen = self.recent
                else:
                    seen = {n: r[2:] for n, r in self.releases.items()}
                rows = [(n, c, v) for n, (total, bad) in seen.items() for c, v in (("2xx", total - bad), ("5xx", bad)) if v]
                return {"timeSeries": [{"resource": {"labels": {"revision_name": n}}, "metric": {"labels": {"response_code_class": c}}, "points": [{"value": {"int64Value": str(v)}}]} for n, c, v in rows]}
            elif what == "ig":
                return {"targetSize": self.nodes}
            elif what == "pg-prod-ab":
                return {"settings": {"availabilityType": "REGIONAL", "settingsVersion": 7}, "gceZone": self.zones[0], "secondaryGceZone": self.zones[1]}
            elif what == "gke-prod":
                return {"controlPlaneEndpointsConfig": {"dnsEndpointConfig": {"endpoint": "k"}}}
            elif what == "web" and method == "GET":
                return {"spec": {"replicas": self.replicas, "template": {}}}
            return {}


class Base(unittest.TestCase):
    def setUp(self):
        self.cloud, self.now, self.logs = Cloud(), T0, []
        self.fake = FakeFirestore(store)
        self.saved = handler.call, handler.db_call, handler.time.time, store.time.sleep
        handler.call, handler.db_call = self.cloud, lambda *a, **k: self.db(*a, **k)
        self.db = self.fake
        handler.time.time = lambda: self.now
        test = self

        class Tap(logging.Handler):
            def emit(self, record):
                test.logs.append(json.loads(record.getMessage()))

        self.tap = Tap()
        handler.log.addHandler(self.tap)
        handler.log.propagate = False

    def tearDown(self):
        handler.call, handler.db_call, handler.time.time, store.time.sleep = self.saved
        handler.log.removeHandler(self.tap)
        handler.log.propagate = True

    def events(self, name):
        return [e for e in self.logs if e.get("event") == name]

    def alert(self, policy, incident, state="open", cfg=CFG, **extra):
        try:
            return handler.ops(cfg, {"incident": {"policy_name": policy, "incident_id": incident, "state": state, "resource": {"labels": {}}, **extra}})
        except handler.Skip as s:
            return {"decision": "skip", "why": str(s)}

    def message(self, policy, incident, state, sent):
        """Through decode(), with a publish time."""
        inc = {"policy_name": policy, "incident_id": incident, "state": state, "started_at": T0}
        data = base64.b64encode(json.dumps({"incident": inc}).encode()).decode()
        try:
            return handler.ops(CFG, handler.decode({"message": {"data": data, "publishTime": actions.iso(sent)[:-1] + ".123456789Z"}}))
        except handler.Skip as s:
            return {"decision": "skip", "why": str(s)}

    def send(self, rid, cfg=CFG):
        try:
            return handler.approve(cfg, {"id": rid})
        except handler.Skip as s:
            return {"decision": "skip", "why": str(s)}

    def read(self, path):
        return store.Store(handler.db_call, "log", "incident-actions").transact(lambda t: t.get(path))

    def write(self, path, doc):
        store.Store(handler.db_call, "log", "incident-actions").transact(lambda t: (t.get(path), t.set(path, doc)))

    def say_yes(self, rid, **over):
        self.write(f"decisions/{rid}", {"answer": "approve", "what": self.read(f"requests/{rid}")["what"], **over})

    def ok(self, rid):
        self.say_yes(rid)
        return self.send(rid)


class Rules(Base):
    def test_the_file_covers_every_action(self):
        self.assertLessEqual(set(handler.OPS_ACTIONS.values()), set(handler.RULES["actions"]))
        self.assertEqual(set(handler.OPS_ACTIONS.values()), set(handler.PLANS))
        got = {n: (r["level"], r.get("gap_minutes")) for n, r in handler.RULES["actions"].items()}
        self.assertEqual(got["gke_resize"], ("approve", 30))
        self.assertEqual(got["sql_failover"], ("approve", 60))
        self.assertEqual(got["release_rollback"], ("approve", 30))
        self.assertEqual(got["web_heal"], ("auto", 10))

    def test_bad_rules_are_rejected(self):
        for rule in (
            {"level": "always"}, {}, {"level": "approve"}, {"level": "auto", "gap_minutes": 5},
            {"level": "approve", "security": True}, {"level": "auto", "security": True, "gap_minutes": 5},
        ):  # fmt: skip
            with self.assertRaises(ValueError, msg=rule):
                actions.check({"approval_minutes": 30, "actions": {"x": rule}})

    def test_a_broken_file_leaves_everything_at_suggest(self):
        saved, actions.load = actions.load, lambda p: 1 / 0
        rules = handler.RULES
        try:
            handler.RULES = handler.load_rules()
            for p in handler.OPS_ACTIONS:
                self.assertEqual(self.alert(p, p)["decision"], "suggest")
        finally:
            actions.load, handler.RULES = saved, rules
        self.assertEqual(self.cloud.writes, [])
        self.assertEqual(len(self.events("action_blocked")), 1)
        self.assertEqual(len(self.events("suggest")), 4)

    def test_the_image_carries_the_file(self):
        self.assertRegex((ROOT / "incident/app/Dockerfile").read_text(), r"COPY .*actions\.yaml")


class Web(Base):
    def test_runs_alone_then_waits_out_the_gap(self):
        self.assertEqual(self.alert(EDGE, "a")["decision"], "ran")
        self.now += 300
        self.assertIn("too recently", self.alert(EDGE, "b")["why"])
        self.now += 301
        self.assertEqual(self.alert(EDGE, "c")["decision"], "ran")
        self.assertEqual(self.cloud.writes, ["web", "web"])

    def test_fourth_run_in_an_hour_needs_a_person(self):
        for i in range(3):
            self.assertEqual(self.alert(EDGE, f"a{i}")["decision"], "ran")
            self.now += 601
        out = self.alert(EDGE, "a3")
        self.assertEqual(out["decision"], "waiting")
        self.assertIn("3 times", self.events("approval_needed")[0]["reason"])
        self.assertEqual(len(self.cloud.writes), 3)
        self.assertEqual(self.ok(out["request"])["decision"], "ran")
        self.assertEqual(len(self.cloud.writes), 4)

    def test_a_failed_run_is_retried_by_the_same_alert(self):
        self.cloud.fail = {"web"}
        with self.assertRaises(RuntimeError):  # reading the Deployment fails: nothing was claimed
            self.alert(EDGE, "a")
        self.cloud.fail = set()
        step, handler.step = handler.step, lambda *a: (_ for _ in ()).throw(RuntimeError("patch -> 503"))
        with self.assertRaises(RuntimeError):
            self.alert(EDGE, "a")
        handler.step = step
        self.assertEqual(self.alert(EDGE, "a")["decision"], "ran")
        self.assertIn("already handled", self.alert(EDGE, "a")["why"])

    def test_a_worker_that_died_is_taken_over_only_after_its_lease(self):
        g = handler.gate(CFG)
        self.assertEqual(g.decide("web_heal", "a", "x", "web-00000000")["decision"], "run")
        with self.assertRaises(actions.Busy):
            self.alert(EDGE, "a")
        self.now += actions.LEASE_SECONDS + 1
        self.assertEqual(self.alert(EDGE, "a")["decision"], "ran")


class Approval(Base):
    def test_node_resize_asks_then_runs_once(self):
        out = self.alert(NODE, "a")
        self.assertEqual((out["decision"], self.cloud.writes), ("waiting", []))
        (note,) = self.events("approval_needed")
        self.assertEqual(note["request"], out["request"])
        self.assertEqual(note["what"], "resize gke-prod/pool-default from 1 to 2 nodes")
        self.assertIn("nobody has approved", self.send(out["request"])["why"])
        self.assertEqual(self.ok(out["request"])["decision"], "ran")
        self.assertEqual(self.cloud.nodes, 2)
        self.assertIn("already started", self.send(out["request"])["why"])
        self.assertEqual(self.read(f"requests/{out['request']}")["state"], "started")
        self.assertEqual(self.cloud.writes, ["setSize"])

    def test_repeat_and_second_alerts_join_one_request(self):
        first = self.alert(NODE, "a")["request"]
        self.assertEqual(self.alert(NODE, "a")["request"], first)
        self.assertEqual(self.alert(NODE, "b")["request"], first)
        self.assertEqual(len(self.events("approval_needed")), 1)
        self.ok(first)
        for i in ("a", "b"):
            self.assertIn("already handled", self.alert(NODE, i)["why"])
        self.assertIn("too recently", self.alert(NODE, "c")["why"])
        self.assertEqual(self.cloud.nodes, 2)

    def test_lost_notice_is_sent_on_the_retry(self):
        real, actions.Gate.notified = actions.Gate.notified, lambda *a: (_ for _ in ()).throw(RuntimeError("down"))
        with self.assertRaises(RuntimeError):
            self.alert(NODE, "a")
        actions.Gate.notified = real
        self.alert(NODE, "a")
        self.alert(NODE, "a")
        self.assertEqual(len(self.events("approval_needed")), 2)

    def test_expired_request_does_not_run(self):
        rid = self.alert(NODE, "a")["request"]
        self.say_yes(rid)
        self.now += 1800
        self.assertIn("expired", self.send(rid)["why"])
        self.assertEqual(self.read(f"requests/{rid}")["state"], "expired")
        self.assertEqual(self.cloud.writes, [])
        self.assertNotEqual(self.alert(NODE, "new")["request"], rid)

    def test_request_is_cancelled_only_when_every_alert_closed(self):
        rid = self.alert(NODE, "a")["request"]
        self.alert(NODE, "b")
        self.alert(NODE, "a", "closed")
        self.assertEqual(self.read(f"requests/{rid}")["state"], "pending")
        self.assertIn("cancelled", self.alert(NODE, "b", "closed")["why"])
        self.assertIn("already void", self.ok(rid)["why"])
        self.assertEqual(self.cloud.writes, [])

    def test_close_that_arrives_first_wins(self):
        self.alert(EDGE, "a", "closed")
        self.assertIn("already closed", self.alert(EDGE, "a")["why"])
        self.assertEqual(self.cloud.writes, [])

    def test_failover_google_already_did_voids_the_approval(self):
        rid = self.alert(SQL, "a")["request"]
        self.say_yes(rid)
        self.cloud.zones.reverse()
        self.assertIn("things changed", self.send(rid)["why"])
        self.assertEqual((self.read(f"requests/{rid}")["state"], self.cloud.writes), ("void", []))

    def test_nothing_left_to_do_voids_the_approval(self):
        rid = self.alert(NODE, "a")["request"]
        self.cloud.nodes = 3
        self.assertIn("at the cap", self.ok(rid)["why"])
        self.assertEqual(self.read(f"requests/{rid}")["state"], "void")

    def test_changed_plan_replaces_the_request(self):
        old = self.alert(NODE, "a")["request"]
        self.cloud.nodes = 2
        new = self.alert(NODE, "b")["request"]
        self.assertNotEqual(old, new)
        self.assertIn("already void", self.ok(old)["why"])
        self.assertEqual(self.ok(new)["decision"], "ran")

    def test_approval_must_match_what_was_asked(self):
        rid = self.alert(SQL, "a")["request"]
        for over in ({"answer": "deny"}, {"what": "something else"}):
            self.say_yes(rid, **over)
            self.assertIn("does not match", self.send(rid)["why"])
        self.assertEqual(self.cloud.writes, [])

    def test_bad_and_unknown_ids(self):
        for bad in (None, 7, "", "gke", "../requests/x", "gke-0000000g", ["gke-00000000"], "gke-00000000\n"):
            self.assertIn("not a request id", self.send(bad)["why"], bad)
        self.assertIn("no such request", self.send("gke-00000000")["why"])

    def test_failed_approved_action_is_never_repeated(self):
        rid = self.alert(SQL, "a")["request"]
        self.cloud.fail = {"failover"}
        self.assertEqual(self.ok(rid)["decision"], "failed")
        self.cloud.fail = set()
        self.assertIn("already failed", self.send(rid)["why"])
        self.assertEqual((self.cloud.writes, len(self.events("action_blocked"))), ([], 1))

    def test_worker_that_died_mid_action_is_reported_not_repeated(self):
        rid = self.alert(SQL, "a")["request"]
        self.say_yes(rid)
        handler.gate(CFG).claim(rid)
        with self.assertRaises(actions.Busy):
            self.send(rid)
        self.now += actions.LEASE_SECONDS + 1
        self.assertIn("unknown", self.send(rid)["why"])
        self.assertIn("never reported", self.events("action_blocked")[0]["reason"])
        self.assertIn("already unknown", self.send(rid)["why"])
        self.assertEqual(self.cloud.writes, [])

    def test_slow_second_delivery_cannot_overwrite_the_result(self):
        rid = self.alert(NODE, "a")["request"]
        self.say_yes(rid)
        g = handler.gate(CFG)
        g.approved(rid)  # the second delivery read it here, before the first one ran
        self.send(rid)
        g.settle(rid, "void", "things changed")
        self.assertEqual(self.read(f"requests/{rid}")["state"], "started")
        with self.assertRaises(actions.Refused):
            g.claim(rid)

    def test_request_nobody_asked_for_still_meets_the_checks(self):
        """An approver can create documents, so they can also make up a request."""
        doc = {"id": "gke-00000000", "action": "quarantine", "what": "x", "state": "pending", "expires": T0 + 99, "incidents": []}
        self.write("requests/gke-00000000", doc)
        self.assertIn("not an action", self.ok("gke-00000000")["why"])
        self.write("requests/gke-00000001", {**doc, "id": "gke-00000001", "action": "gke_resize", "what": "resize to 99"})
        self.assertIn("things changed", self.ok("gke-00000001")["why"])
        self.write("requests/gke-00000002", {**doc, "id": "gke-00000002", "action": "gke_resize", "what": "resize gke-prod/pool-default from 1 to 2 nodes"})
        self.assertEqual(self.ok("gke-00000002")["decision"], "ran")


class Rollback(Base):
    def test_goes_back_to_the_last_healthy_release_after_a_yes(self):
        rid = self.alert(ORDERS, "a", started_at=T0)["request"]
        self.assertEqual(self.events("approval_needed")[0]["what"], "send orders-api traffic from r3 back to r2")
        self.assertEqual(self.cloud.writes, [])
        self.assertRegex(rid, "^release-")
        self.assertEqual(self.ok(rid)["decision"], "ran")
        (sent,) = self.cloud.patches
        self.assertEqual(sent["params"], {"updateMask": "traffic"})
        self.assertEqual(sent["json"], {"etag": "e1", "traffic": [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "r2", "percent": 100}]})
        self.assertIn("make resume-orders", self.read(f"requests/{rid}")["result"])
        self.assertEqual(self.alert(ORDERS, "a", started_at=T0)["decision"], "skip")
        self.assertEqual(self.events("action_blocked"), [])

    def test_tagged_urls_are_kept_without_traffic(self):
        self.cloud.traffic.append({"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "r1", "tag": "old"})
        self.ok(self.alert(ORDERS, "a")["request"])
        self.assertEqual([(t["revision"], t["percent"]) for t in self.cloud.traffic], [("r2", 100), ("r1", 0)])

    def test_skips_a_release_that_was_bad_quiet_or_not_ready(self):
        for bad in ([T0 - 9000, True, 900, 100], [T0 - 9000, True, 99, 0], [T0 - 9000, False, 900, 0]):
            self.cloud.releases["r2"] = bad
            plan = handler.release_rollback({**CFG, "alert_opened": T0}, {})
            self.assertEqual(plan.result["to"], "r1", bad)

    def refused(self, reason, **extra):
        self.logs.clear()
        self.assertIn(reason, self.alert(ORDERS, reason, **{"started_at": T0, **extra})["why"])
        (e,) = self.events("action_blocked")
        self.assertEqual((e["action"], e["reason"]), ("release_rollback", e["reason"].strip()))
        self.assertIn(reason, e["reason"])
        self.assertEqual(self.cloud.writes, [])

    def test_says_why_when_it_cannot_help(self):
        self.refused("after the alert opened", started_at=T0 - 301)
        self.cloud.releases["r3"][0] = T0 - 3601
        self.refused("not recent")
        self.cloud.releases["r3"][0] = T0 - 300
        self.cloud.traffic = [{"revision": "r3", "percent": 90}, {"revision": "r2", "percent": 10}]
        self.refused("split")
        self.cloud.traffic = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}]
        self.cloud.releases = {"r3": self.cloud.releases["r3"]}
        self.refused("no earlier release")

    def test_a_fix_shipped_before_the_alert_opened_is_not_rolled_back(self):
        self.cloud.releases["r4"] = [T0 - 60, True, 300, 0]
        self.cloud.recent["r4"] = [300, 0]
        self.refused("not the one failing")

    def test_a_rollback_someone_did_by_hand_voids_the_request(self):
        self.cloud.releases["r2"][0] = T0 - 1800
        rid = self.alert(ORDERS, "a", started_at=T0)["request"]
        self.cloud.traffic = [{"revision": "r2", "percent": 100}]
        self.cloud.recent["r2"] = [300, 0]
        self.assertIn("not the one failing", self.ok(rid)["why"])
        self.assertEqual((len(self.events("approval_needed")), self.cloud.writes), (1, []))

    def test_too_little_traffic_waits_then_says_so(self):
        self.cloud.recent = {"r3": [19, 19]}
        with self.assertRaisesRegex(RuntimeError, "too new to judge"):
            self.alert(ORDERS, "a")
        self.cloud.releases["r3"][0] = T0 - 601
        self.refused("too little traffic")

    def test_prefers_what_served_last_over_a_newer_abandoned_release(self):
        self.cloud.before = {"r1": 300}
        self.assertEqual(handler.release_rollback({**CFG, "alert_opened": T0}, {}).result["to"], "r1")
        self.cloud.before = {}
        self.assertEqual(handler.release_rollback({**CFG, "alert_opened": T0}, {}).result["to"], "r2")

    def test_the_request_shows_the_evidence(self):
        self.alert(ORDERS, "a")
        self.assertIn("r3 failed 200 of 400 requests in the last 10 minutes; r2 failed 1 of 900", self.events("approval_needed")[0]["reason"])

    def test_a_missing_permission_reaches_a_person_and_stops(self):
        self.cloud.fail = {"orders-api"}
        for at, told in ((60, 0), (400, 1), (1700, 2)):
            self.now = T0 + at
            with self.assertRaises(RuntimeError):
                self.alert(ORDERS, "a", started_at=T0)
            self.assertEqual(len(self.events("action_blocked")), told)
        self.now = T0 + 1801
        self.assertIn("too old", self.alert(ORDERS, "a", started_at=T0)["why"])

    def test_no_fix_is_reported_even_with_the_database_down(self):
        def down(*a, **k):
            raise RuntimeError("firestore -> 503")

        self.cloud.recent = {"r3": [400, 0]}
        self.db = down
        self.assertIn("not the one failing", self.alert(ORDERS, "a")["why"])
        self.assertEqual(len(self.events("action_blocked")), 1)

    def test_second_bad_release_inside_the_gap_reaches_a_person(self):
        self.ok(self.alert(ORDERS, "a", started_at=T0)["request"])
        self.now += 600
        self.cloud.releases["r4"] = [self.now - 300, True, 0, 0]
        self.cloud.recent["r4"] = [300, 300]
        self.cloud.traffic = [{"revision": "r4", "percent": 100}]
        self.assertIn("too recently", self.alert(ORDERS, "b", started_at=self.now)["why"])
        self.assertEqual(self.events("action_blocked")[0]["reason"], "it ran too recently, so nobody was asked")

    def test_dry_run_raises_no_alert(self):
        self.cloud.releases = {"r3": self.cloud.releases["r3"]}
        self.alert(ORDERS, "a", cfg=dict(CFG, dry_run=True))
        self.assertEqual(self.events("action_blocked"), [])

    def test_a_rollout_in_progress_is_retried(self):
        self.cloud.rolling = True
        with self.assertRaisesRegex(RuntimeError, "still rolling out"):
            self.alert(ORDERS, "a")

    def test_a_fix_shipped_while_waiting_is_not_rolled_back(self):
        rid = self.alert(ORDERS, "a", started_at=T0)["request"]
        self.now += 600
        self.cloud.releases["r4"] = [T0 + 500, True, 300, 0]
        self.assertIn("newer release", self.ok(rid)["why"])
        self.assertEqual((self.read(f"requests/{rid}")["state"], self.cloud.writes), ("void", []))

    def test_a_slow_yes_still_counts_age_from_the_alert(self):
        self.cloud.releases["r3"][0] = T0 - 3500
        rid = self.alert(ORDERS, "a", started_at=T0)["request"]
        self.now += 1700
        self.assertEqual(self.ok(rid)["decision"], "ran")

    def test_metrics_query_covers_the_day_before_the_release(self):
        handler.release_rollback({**CFG, "alert_opened": T0}, {})
        self.assertEqual(len(self.cloud.queries), 3)
        q = self.cloud.queries[1]
        self.assertEqual((q["interval.startTime"], q["interval.endTime"]), (actions.iso(T0 - 300 - 86400), actions.iso(T0)))
        self.assertEqual(q["aggregation.alignmentPeriod"], f"{86400 + 300}s")
        self.assertIn('service_name="orders-api"', q["filter"])

    def test_terraform_names_match(self):
        self.assertIn('display_name = "lz-ops-orders-api-errors"', (ROOT / "observability/orders.tf").read_text())
        self.assertRegex((ROOT / "incident/main.tf").read_text(), r'RELEASE_SERVICE"\s+value = "orders-api"')
        self.assertRegex((ROOT / "slo/main.tf").read_text(), r'service += "orders-api"')


class Reopened(Base):
    """Monitoring can reopen an alert under its old id."""

    def test_reopened_alert_is_asked_about_again(self):
        first = self.message(ORDERS, "a", "open", T0)["request"]
        self.message(ORDERS, "a", "closed", T0 + 60)
        self.assertEqual(self.read(f"requests/{first}")["state"], "void")
        self.now += 90
        self.assertNotEqual(self.message(ORDERS, "a", "open", T0 + 90)["request"], first)

    def test_late_copies_change_nothing(self):
        self.message(ORDERS, "a", "closed", T0 + 60)
        self.assertIn("already closed", self.message(ORDERS, "a", "open", T0)["why"])
        rid = self.message(ORDERS, "a", "open", T0 + 90)["request"]
        self.message(ORDERS, "a", "closed", T0 + 60)
        self.assertEqual(self.read(f"requests/{rid}")["state"], "pending")
        self.message(ORDERS, "a", "closed", T0 + 120)
        self.assertEqual(self.read(f"requests/{rid}")["state"], "void")

    def test_a_run_before_the_reopening_still_counts_for_the_gap(self):
        self.assertEqual(self.message(EDGE, "a", "open", T0)["decision"], "ran")
        self.message(EDGE, "a", "closed", T0 + 60)
        self.now += 90
        self.assertIn("too recently", self.message(EDGE, "a", "open", T0 + 90)["why"])
        self.now += 600
        self.assertEqual(self.message(EDGE, "a", "open", T0 + 690)["decision"], "ran")

    def test_no_fix_is_reported_again(self):
        self.cloud.recent = {"r3": [400, 0]}
        self.message(ORDERS, "a", "open", T0)
        self.message(ORDERS, "a", "closed", T0 + 60)
        self.message(ORDERS, "a", "open", T0 + 90)
        self.assertEqual(len(self.events("action_blocked")), 2)


class Asking(Base):
    """A request must not strand the alert behind it."""

    def test_approval_after_failed_tries_runs(self):
        step, handler.step = handler.step, lambda *a: (_ for _ in ()).throw(RuntimeError("patch -> 503"))
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                self.alert(EDGE, "a")
            self.now += 20
        handler.step = step
        rid = self.alert(EDGE, "a")["request"]
        self.assertIn("tried 3 times", self.events("approval_needed")[0]["reason"])
        self.assertEqual(self.ok(rid)["decision"], "ran")

    def test_gap_from_another_alert_leaves_the_request_open(self):
        for i in range(3):
            self.alert(EDGE, f"a{i}")
            self.now += 601
        rid = self.alert(EDGE, "b")["request"]
        doc = self.read("actions/web_heal")
        self.write("actions/web_heal", {**doc, "history": [*doc["history"], {"at": self.now, "incident": "other"}]})
        self.assertIn("Approve again in 600s", self.ok(rid)["why"])
        self.now += 601
        self.assertEqual(self.send(rid)["decision"], "ran")

    def test_late_alert_extends_the_request_and_sends_a_new_email(self):
        rid = self.alert(NODE, "a")["request"]
        self.now += 600
        self.alert(NODE, "b")
        self.assertEqual(len(self.events("approval_needed")), 1)
        self.now += 1140
        self.assertEqual(self.alert(NODE, "c")["request"], rid)
        self.assertEqual(len(self.events("approval_needed")), 2)
        self.assertEqual(self.read(f"requests/{rid}")["expires"], self.now + 1800)

    def test_expired_request_is_asked_again(self):
        old = self.alert(NODE, "a")["request"]
        self.now += 1801
        why = self.send(old)["why"]
        new = self.events("approval_needed")[1]["request"]
        self.assertIn(new, why)
        self.assertIn(new, self.read(f"requests/{old}")["result"])
        self.assertIn(new, self.send(old)["why"])
        self.assertEqual(len(self.events("approval_needed")), 2)
        self.assertEqual(self.cloud.writes, [])
        self.assertEqual(self.ok(new)["decision"], "ran")

    def test_expired_request_with_no_open_alert_stays_dead(self):
        rid = self.alert(NODE, "a")["request"]
        self.now += 1801
        self.alert(NODE, "a", "closed")
        self.assertIn("alert closed", self.send(rid)["why"])
        self.assertEqual(len(self.events("approval_needed")), 1)

    def test_changed_plan_asks_for_the_new_one_and_never_reuses_the_yes(self):
        old = self.alert(NODE, "a")["request"]
        self.cloud.nodes = 2
        self.assertIn("New request", self.ok(old)["why"])
        new = self.events("approval_needed")[1]
        self.assertEqual(new["what"], "resize gke-prod/pool-default from 2 to 3 nodes")
        self.assertIn("nobody has approved", self.send(new["request"])["why"])
        self.assertEqual(self.ok(new["request"])["decision"], "ran")

    def test_replacement_keeps_the_older_alert(self):
        self.alert(NODE, "a")
        self.cloud.nodes = 2
        new = self.alert(NODE, "b")["request"]
        self.alert(NODE, "b", "closed")
        self.assertEqual(self.read(f"requests/{new}")["state"], "pending")
        self.alert(NODE, "a", "closed")
        self.assertEqual(self.read(f"requests/{new}")["state"], "void")

    def test_expiry_is_checked_again_when_the_action_is_claimed(self):
        rid = self.alert(NODE, "a")["request"]
        self.say_yes(rid)
        handler.gate(CFG).approved(rid)
        self.now += 1800
        with self.assertRaisesRegex(actions.Refused, "expired"):
            handler.gate(CFG).claim(rid)


class Malformed(Base):
    GOOD = {"id": "gke-00000000", "action": "gke_resize", "what": "x", "state": "pending", "expires": T0 + 99, "incidents": []}

    def test_bad_request_documents_are_refused(self):
        for over in ({"expires": "soon"}, {"expires": True}, {"action": ["x"]}, {"incidents": "a"}, {"incidents": [1]}, {"what": None}, {"id": "other"}, {"started": "x"}):
            self.write("requests/gke-00000000", {**self.GOOD, **over})
            self.assertIn("malformed", self.send("gke-00000000")["why"], over)

    def test_bad_action_documents_do_not_block_the_action(self):
        for i, doc in enumerate(({}, {"history": "x"}, {"history": [1, {"at": "x", "incident": "a"}], "pending": 7}, {"history": [], "pending": "../x"})):
            self.write("actions/gke_resize", doc)
            self.assertEqual(self.alert(NODE, f"a{i}")["decision"], "waiting", doc)

    def test_message_that_is_not_an_object_is_acknowledged(self):
        for raw in (b"[]", b'"x"', b"7", b"null"):
            with self.assertRaises(handler.Skip):
                handler.decode({"message": {"data": base64.b64encode(raw).decode()}})


class Safety(Base):
    def test_a_failed_login_raises_the_alert_too(self):
        def no_token(*a, **k):
            raise handler.google.auth.exceptions.GoogleAuthError("no token")

        rid = self.alert(NODE, "a")["request"]
        self.db = no_token
        for fn in (lambda: self.alert(NODE, "b"), lambda: self.send(rid)):
            with self.assertRaises(handler.google.auth.exceptions.GoogleAuthError):
                fn()
        self.assertEqual(len(self.events("action_blocked")), 2)

    def test_the_email_never_carries_error_text_or_a_made_up_request(self):
        evil = "[click](https://evil.example)"
        self.write("requests/gke-00000000", {**Malformed.GOOD, "state": "running", "started": 0, "what": evil})
        self.send("gke-00000000")
        rid = self.alert(SQL, "a")["request"]
        self.say_yes(rid)
        self.cloud.fail = {"failover"}
        self.send(rid)
        got = self.events("action_blocked")
        self.assertEqual(len(got), 2)
        for e in got:
            self.assertNotRegex(e["action"] + e["reason"], r"evil|503")
        self.assertEqual(got[0]["detail"], evil)

    def test_dry_run_touches_neither_cloud_nor_database(self):
        def no_db(*a, **k):
            raise AssertionError("dry run used the database")

        self.db = no_db
        for p in handler.OPS_ACTIONS:
            self.assertEqual(self.alert(p, p, cfg=dict(CFG, dry_run=True))["decision"], "dry_run")
            self.alert(p, p, "closed", cfg=dict(CFG, dry_run=True))
        self.assertEqual(self.alert(SQL, "s", cfg=dict(CFG, sql_live=False))["decision"], "dry_run")
        self.assertEqual(self.cloud.writes, [])

    def test_dry_run_does_not_use_up_an_approval(self):
        rid = self.alert(SQL, "a")["request"]
        self.say_yes(rid)
        self.assertIn("dry run", self.send(rid, dict(CFG, sql_live=False))["why"])
        self.assertEqual(self.send(rid)["decision"], "ran")

    def test_database_down_stops_ops_actions_and_says_so(self):
        def down(*a, **k):
            raise RuntimeError("firestore -> 503")

        self.db = down
        for p in handler.OPS_ACTIONS:
            with self.assertRaises(RuntimeError):
                self.alert(p, p)
        self.assertEqual((self.cloud.writes, len(self.events("action_blocked"))), ([], 4))

    def test_security_actions_never_use_the_database(self):
        src = (ROOT / "incident/app/handler.py").read_text()
        body = "".join(re.findall(r"^(?:def|class) (?:quarantine|Quarantine|open_firewall|asset_change|scc|iam_\w+|human\w*)\b.*?(?=^\S)", src, re.M | re.S))
        self.assertIn("quarantine", body)
        self.assertNotRegex(body, r"gate\(|db_call|level_of|RULES")

    def test_no_database_no_id_or_an_old_alert_means_no_action(self):
        self.assertIn("no actions database", self.alert(NODE, "a", cfg=dict(CFG, actions_database=""))["why"])
        self.assertIn("no incident id", self.alert(NODE, None)["why"])
        self.assertIn("too old", self.alert(NODE, "a", started_at=T0 - 1801)["why"])
        self.assertEqual(self.alert(NODE, "a", started_at=T0 - 1700)["decision"], "waiting")
        self.assertEqual(self.cloud.writes, [])

    def test_unreadable_node_count_is_not_guessed(self):
        self.cloud.nodes, self.cloud.fail = 3, {"ig"}
        with self.assertRaises(RuntimeError):
            self.alert(NODE, "a")
        self.assertEqual(self.fake.docs, {})

    def test_a_lost_race_is_retried_and_other_errors_are_not(self):
        s = type("S", (), {"code": 0, "text": "x", "request": lambda s, *a, **k: type("R", (), {"status_code": s.code, "text": "x"})()})()
        real, handler.session, call = handler.session, lambda: s, self.saved[1]
        try:
            s.code = 409
            self.assertRaises(store.Conflict, call, "POST", "https://x")
            for s.code in (400, 403, 404, 429, 503):
                self.assertRaises(RuntimeError, call, "POST", "https://x")
        finally:
            handler.session = real


class Terraform(unittest.TestCase):
    def test_every_email_field_is_in_the_log_entry(self):
        obs = (ROOT / "observability/alerts.tf").read_text()
        src = (ROOT / "incident/app/handler.py").read_text()
        for event, names in re.findall(r'^    "(approval-needed|action-blocked)" = \{.*?labels\s+= \[(.*?)\]', obs, re.M | re.S):
            entry = re.search(r'"event": "%s".*?\}' % event.replace("-", "_"), src, re.S).group()
            for n in re.findall(r'"(\w+)"', names):
                self.assertIn(f'"{n}":', entry)

    def test_database_name_and_route_are_wired(self):
        main = (ROOT / "incident/main.tf").read_text()
        self.assertRegex(main, r'ACTIONS_DATABASE"\s+value = google_firestore_database\.actions\.name')
        self.assertIn('path = "/approve"', main)
        self.assertIn("/approve", handler.ROUTES)


class Races(Base):
    def together(self, fn, items):
        gate, out = threading.Barrier(len(items)), []

        def run(x):
            gate.wait()
            try:
                r = fn(x)
                out.append(r["decision"])
            except actions.Busy:
                out.append("busy")
            except Exception as e:  # noqa: BLE001
                out.append(repr(e))

        ts = [threading.Thread(target=run, args=(x,)) for x in items]
        [t.start() for t in ts]
        [t.join() for t in ts]
        return out

    def test_same_node_alert_at_once_makes_one_request(self):
        out = self.together(lambda i: self.alert(NODE, i), ["a"] * 5)
        self.assertEqual(set(out), {"waiting"}, out)
        self.assertEqual(len({e["request"] for e in self.events("approval_needed")}), 1)

    def test_same_web_alert_at_once_runs_once(self):
        out = self.together(lambda i: self.alert(EDGE, i), ["a"] * 5)
        self.assertEqual((out.count("ran"), self.cloud.writes), (1, ["web"]), out)
        self.assertLessEqual(set(out), {"ran", "busy", "skip"})

    def test_different_web_alerts_at_once_run_once(self):
        out = self.together(lambda i: self.alert(EDGE, i), list("abcde"))
        self.assertEqual((out.count("ran"), self.cloud.writes), (1, ["web"]), out)

    def test_approval_delivered_five_times_at_once_runs_once(self):
        rid = self.alert(SQL, "a")["request"]
        self.say_yes(rid)
        out = self.together(self.send, [rid] * 5)
        self.assertEqual((out.count("ran"), self.cloud.writes), (1, ["failover"]), out)
        self.assertLessEqual(set(out), {"ran", "busy", "skip"})
        self.assertEqual(self.read(f"requests/{rid}")["state"], "started")


@unittest.skipUnless(os.environ.get("FIRESTORE_EMULATOR_HOST"), "no Firestore emulator")
class EmulatorRaces(Races):
    def setUp(self):
        super().setUp()
        host, project = "http://" + os.environ["FIRESTORE_EMULATOR_HOST"], "t-" + uuid.uuid4().hex[:12]
        self.db = lambda m, url, **kw: Emulator.http(m, url.replace("https://firestore.googleapis.com", host).replace("/projects/log/", f"/projects/{project}/").replace("databases/incident-actions", "databases/(default)"), json=self.fix(kw.get("json"), project))

    @staticmethod
    def fix(body, project):
        text = json.dumps(body).replace("projects/log/databases/incident-actions", f"projects/{project}/databases/(default)")
        return json.loads(text)


if __name__ == "__main__":
    unittest.main()
