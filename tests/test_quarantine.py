"""Quarantine against a simulated VM that keeps state, so a step that did not
take effect is visible. Run: python3 -m unittest tests.test_quarantine"""

import contextlib
import io
import json
import logging
import unittest

from tests import test_incident_handler as base  # installs the google.auth stubs

handler = base.handler
CFG = dict(base.CFG, dry_run=False)
FINDING = {"name": "f1", "resourceName": base.VM, "state": "ACTIVE"}


class Cloud:
    """The parts of Compute, Resource Manager and IAM that quarantine touches."""

    def __init__(self, sa="sa@x", status="RUNNING"):
        self.vm, self.sa = {**base.vm({"role": "mgmt"}), "status": status}, sa
        self.vm["serviceAccounts"] = [{"email": sa}] if sa else []
        self.tags, self.sa_disabled, self.snaps, self.ops = [], False, {}, {}
        self.writes, self.fail, self.hang, self.op_error = [], set(), set(), set()
        self.clock, self.slow, self.guest_timeout, self.flaky = None, {}, None, 0
        self.when = {}

    def op(self, what, effect):
        name = f"op-{len(self.ops)}"
        self.ops[name] = {"name": name, "status": "RUNNING"}
        if what in self.op_error:
            self.ops[name].update(status="DONE", error={"errors": [{"code": what}]})
        elif what not in self.hang:
            effect()
            self.ops[name]["status"] = "DONE"
        return {"name": name, "status": "RUNNING"}

    def __call__(self, method, url, **kw):
        what = url.split("?")[0].rsplit("/", 1)[-1].split(":")[-1]
        assert 1 <= kw.get("timeout", 60) <= 60
        if self.guest_timeout and self.clock.now >= self.guest_timeout:
            # The guest never answered the suspend, so Google gives up.
            self.guest_timeout = None
            self.vm["status"] = "RUNNING"
            for op in self.ops.values():
                if op["status"] == "RUNNING":
                    op.update(status="DONE", error="guest timeout")
        if method == "POST":
            self.writes.append(what)
            self.when.setdefault(what, self.clock.now if self.clock else 0)
        for needle, seconds in self.slow.items():
            if needle in url:
                self.clock.now += min(seconds, kw["timeout"])
                raise OSError("read timed out")
        if "/operations/" in url and self.flaky:
            self.flaky -= 1
            raise RuntimeError(f"GET {url} -> 503 unavailable")
        if what in self.fail or f"{method} {what}" in self.fail:
            raise RuntimeError(f"{method} {url} -> 403 denied")
        if what == "tagBindings":
            if method == "GET":
                return {"tagBindings": [{"tagValue": t} for t in self.tags]}
            if "tagBindings" not in self.hang:
                self.tags.append(kw["json"]["tagValue"])
            return {"name": "operations/x"}
        if "/serviceAccounts/" in url:
            assert url.endswith(("/sa@x", "/sa@x:disable")), url
            if method == "POST":
                self.sa_disabled = "disable" not in self.hang
            return {"email": "sa@x", **({"disabled": True} if self.sa_disabled else {})}
        if "/operations/" in url:
            return self.ops[what]
        if "/snapshots/" in url:
            if what not in self.snaps:
                raise RuntimeError(f"GET {url} -> 404 not found")
            return {"status": self.snaps[what]}
        if method == "GET":
            return json.loads(json.dumps(self.vm))
        if what == "suspend" and self.guest_timeout:
            self.guest_timeout += self.clock.now
            self.vm["status"] = "SUSPENDING"
            self.hang.add("suspend")
        if what == "suspend":
            return self.op(what, lambda: self.vm.update(status="SUSPENDED"))
        if what == "stop":
            return self.op(what, lambda: self.vm.update(status="TERMINATED"))
        if what == "setLabels":
            return self.op(what, lambda: self.vm.update(labels=kw["json"]["labels"]))
        if what == "createSnapshot":
            name = kw["json"]["name"]
            if name in self.snaps:
                raise RuntimeError(f"POST {url} -> 409 alreadyExists")
            return self.op(what, lambda: self.snaps.update({name: "READY"}))
        raise AssertionError(f"unexpected call {method} {url}")


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.now += s


class QuarantineOutcome(unittest.TestCase):
    def setUp(self):
        self.saved = handler.call, handler.time
        self.clock = handler.time = Clock()
        self.cap = io.StringIO()
        self.h = logging.StreamHandler(self.cap)
        handler.log.addHandler(self.h)
        handler.log.propagate = False
        self.addCleanup(self.restore)

    def restore(self):
        handler.call, handler.time = self.saved
        handler.log.removeHandler(self.h)
        handler.log.propagate = True

    def run_on(self, cloud, cfg=CFG):
        """(result, retried). The result is the logged one when it is retried."""
        handler.call, cloud.clock = cloud, self.clock
        try:
            return handler.scc(cfg, {"finding": FINDING}), False
        except handler.Incomplete:
            rows = [json.loads(x) for x in self.cap.getvalue().splitlines()]
            return [r for r in rows if r["event"] == "quarantine_incomplete"][-1], True

    def test_contains_before_evidence(self):
        c = Cloud()
        out, retried = self.run_on(c)
        self.assertEqual(c.writes, ["tagBindings", "disable", "setLabels", "suspend", "createSnapshot"])
        self.assertEqual((out["outcome"], retried), ("CONTAINED", False))
        self.assertEqual(out["evidence"], {"disks": "complete", "memory": "kept", "labeled": True})
        self.assertEqual(c.vm["status"], "SUSPENDED")

    def test_suspend_failure_falls_back_to_stop(self):
        for how in ("fail", "op_error"):
            c = Cloud()
            getattr(c, how).add("suspend")
            out, retried = self.run_on(c)
            self.assertEqual((out["outcome"], out["evidence"]["memory"], retried), ("CONTAINED", "lost", False), how)

    def test_snapshot_failure_does_not_block_containment_but_is_retried(self):
        c = Cloud()
        c.fail.add("createSnapshot")
        out, retried = self.run_on(c)
        self.assertEqual((out["outcome"], out["evidence"]["disks"], retried), ("CONTAINED", "incomplete", True))
        self.assertEqual(len(out["evidence"]["missing_snapshots"]), 1)
        c.fail.clear()
        out, retried = self.run_on(c)
        self.assertEqual((out["evidence"]["disks"], retried), ("complete", False))
        self.assertEqual(c.writes.count("suspend"), 1)

    def test_each_unconfirmed_containment_step_is_partial(self):
        for what, check in (("tagBindings", "network"), ("disable", "identity")):
            for how in ("fail", "hang"):
                c = Cloud()
                getattr(c, how).add(f"POST {what}" if how == "fail" else what)
                if what == "disable" and how == "fail":
                    c.fail = {"disable"}
                out, retried = self.run_on(c)
                self.assertEqual((out["outcome"], out["containment"][check]["ok"], retried), ("PARTIAL", False, True), (what, how))
                self.assertTrue(out["containment"][check]["reason"])
                self.assertEqual(c.vm["status"], "SUSPENDED")  # the rest still ran

    def test_operations_that_never_finish_are_not_reported_as_done(self):
        c = Cloud()
        c.hang = {"tagBindings", "disable", "suspend", "stop"}
        out, retried = self.run_on(c)
        self.assertEqual((out["outcome"], retried), ("FAILED", True))
        self.assertLess(self.clock.now, 580)

    def test_unable_to_look_is_not_a_yes(self):
        c = Cloud()
        self.run_on(c)
        c.fail = {"GET tagBindings"}
        out, _ = self.run_on(c)
        self.assertEqual(out["outcome"], "PARTIAL")
        self.assertIn("could not check", out["containment"]["network"]["reason"])

    def test_vm_still_suspending_is_not_stopped(self):
        c = Cloud(status="SUSPENDING")
        out, retried = self.run_on(c)
        self.assertNotIn("stop", c.writes)
        self.assertEqual((out["outcome"], retried), ("PARTIAL", True))

    def test_other_service_account_is_never_disabled(self):
        c = Cloud(sa="shared@x")
        out, retried = self.run_on(c)
        self.assertNotIn("disable", c.writes)
        self.assertEqual((out["outcome"], retried), ("PARTIAL", True))
        self.assertIn("shared@x", out["containment"]["identity"]["reason"])

    def test_detached_account_is_still_disabled(self):
        c = Cloud(sa=None)
        out, _ = self.run_on(c)
        self.assertEqual((out["outcome"], c.sa_disabled), ("CONTAINED", True))
        out, _ = self.run_on(Cloud(sa=None), dict(CFG, quarantine_sa=""))
        self.assertEqual((out["outcome"], out["containment"]["identity"]["ok"]), ("PARTIAL", False))

    def test_slow_suspend_finishes_in_one_run(self):
        """149 seconds is what the hardened image took live."""
        c = Cloud()
        orig = c.op

        def slow(what, effect):
            if what != "suspend":
                return orig(what, effect)
            c.done_at = (self.clock.now + 149, effect)
            c.vm["status"] = "SUSPENDING"
            c.ops["op-s"] = {"name": "op-s", "status": "RUNNING"}
            return dict(c.ops["op-s"])

        def tick(method, url, **kw):
            if getattr(c, "done_at", None) and self.clock.now >= c.done_at[0]:
                c.done_at[1]()
                c.ops["op-s"]["status"], c.done_at = "DONE", None
            return c(method, url, **kw)

        c.op = slow
        handler.call, c.clock = tick, self.clock
        out = handler.scc(CFG, {"finding": FINDING})
        self.assertEqual((out["outcome"], out["evidence"]["memory"], out["evidence"]["disks"]), ("CONTAINED", "kept", "complete"))
        self.assertNotIn("quarantine_step_failed", self.cap.getvalue())  # nothing to page about

    def test_guest_that_ignores_suspend_is_stopped_in_the_same_run(self):
        c = Cloud()
        c.guest_timeout = 180
        out, retried = self.run_on(c)
        self.assertEqual((out["outcome"], out["evidence"]["memory"], retried), ("CONTAINED", "lost", False))
        self.assertEqual((c.writes.count("suspend"), c.writes.count("stop")), (1, 1))
        self.assertLess(self.clock.now, 580)

    def test_run_cut_short_after_suspend_is_finished_by_the_retry(self):
        c = Cloud()
        c.vm["labels"]["quarantine"] = "true"  # labeled, still running: suspend was tried
        out, retried = self.run_on(c)
        self.assertEqual((out["outcome"], out["evidence"]["memory"], retried), ("CONTAINED", "lost", False))
        self.assertNotIn("suspend", c.writes)

    def test_denied_step_names_the_denial_when_the_check_is_denied_too(self):
        c = Cloud()
        real = c.__call__

        def deny(method, url, **kw):
            if "/serviceAccounts/" in url:
                raise RuntimeError("Permission 'iam.serviceAccounts.disable' denied" if method == "POST" else "Permission 'iam.serviceAccounts.get' denied")
            return real(method, url, **kw)

        c.clock, handler.call = self.clock, deny
        with self.assertRaises(handler.Incomplete):
            handler.scc(CFG, {"finding": FINDING})
        row = [json.loads(x) for x in self.cap.getvalue().splitlines()][-1]
        self.assertEqual(row["outcome"], "PARTIAL")
        self.assertIn("serviceAccounts.disable' denied", row["containment"]["identity"]["reason"])

    def test_handler_budget_fits_the_deployed_timeouts(self):
        with open(base.os.path.join(base.os.path.dirname(__file__), "..", "incident", "main.tf")) as f:
            tf = f.read()
        timeout = int(tf.split('timeout         = "')[1].split("s")[0])
        ack = int(tf.split("ack_deadline_seconds       = ")[1].split()[0])
        self.assertLess(handler.ACT_SECONDS, handler.REPORT_SECONDS)
        self.assertLessEqual(handler.REPORT_SECONDS + handler.CALL_SECONDS, timeout)
        self.assertLess(timeout, ack)
        self.assertLessEqual(ack, 600)  # Pub/Sub's maximum

    def test_slow_apis_do_not_delay_the_halt_or_the_report(self):
        c = Cloud()
        c.slow = {"tagBindings": 55, "/serviceAccounts/": 55}
        out, retried = self.run_on(c)
        self.assertLessEqual(c.when["suspend"], 30)
        self.assertLess(self.clock.now, 580)
        self.assertEqual((out["outcome"], c.vm["status"], retried), ("PARTIAL", "SUSPENDED", True))

    def test_everything_slow_still_reports_in_time(self):
        c = Cloud()
        c.slow = {"tagBindings": 55, "/serviceAccounts/": 55, "/operations/": 55, "/snapshots/": 55}
        c.vm["disks"] = [{"source": f"https://x/disks/d{i}"} for i in range(4)]
        out, _ = self.run_on(c)
        self.assertEqual(out["outcome"], "PARTIAL")
        self.assertLess(self.clock.now, 580)

    def test_one_failed_poll_does_not_cost_the_memory(self):
        c = Cloud()
        orig = c.op

        def slow_suspend(what, effect):
            if what == "suspend":
                c.flaky = 2
            return orig(what, effect)

        c.op = slow_suspend
        out, _ = self.run_on(c)
        self.assertEqual(out["evidence"]["memory"], "kept")

    def test_second_occurrence_takes_its_own_snapshot(self):
        c = Cloud()
        for when in ("2026-12-30T01:00:00Z", "2026-12-30T05:00:00Z"):
            handler.call, c.clock = c, self.clock
            handler.scc(CFG, {"finding": {**FINDING, "eventTime": when}})
        self.assertEqual(len(c.snaps), 2)

    def test_disks_with_a_shared_prefix_do_not_share_a_snapshot(self):
        c = Cloud()
        c.vm["disks"] = [{"source": "https://x/disks/" + "d" * 50 + x} for x in "ab"]
        self.run_on(c)
        self.assertEqual(len(c.snaps), 2)

    def test_failed_snapshot_is_taken_again_under_a_new_name(self):
        c = Cloud()
        self.run_on(c)
        (name,) = c.snaps
        c.snaps[name] = "FAILED"
        out, retried = self.run_on(c)
        self.assertEqual((sorted(c.snaps), out["evidence"]["disks"], retried), ([name, name + "-2"], "complete", False))

    def test_dry_run_writes_nothing_in_any_state(self):
        for status in ("RUNNING", "SUSPENDING", "SUSPENDED", "STOPPING", "TERMINATED"):
            c = Cloud(status=status)
            out, _ = self.run_on(c, dict(CFG, dry_run=True))
            self.assertEqual((c.writes, out["outcome"], self.clock.now), ([], "DRY_RUN", 0.0), status)

    def test_repeat_run_changes_nothing(self):
        c = Cloud()
        self.run_on(c)
        c.writes.clear()
        out, retried = self.run_on(c)
        self.assertEqual((out["outcome"], out["evidence"]["memory"], retried), ("CONTAINED", "kept", False))
        self.assertEqual(set(c.writes), {"tagBindings", "disable"})  # both harmless to repeat
        self.assertEqual(len(c.snaps), 1)

    def test_long_disk_names_keep_the_finding_suffix(self):
        c = Cloud()
        c.vm["disks"] = [{"source": "https://x/disks/" + "d" * 63}]
        self.run_on(c)
        (name,) = c.snaps
        self.assertRegex(name, r"^[a-z](?:[-a-z0-9]{0,61}[a-z0-9])$")
        self.assertRegex(name, r"-[0-9a-f]{8}$")

    def test_incomplete_run_answers_500_so_it_is_redelivered(self):
        self.assertTrue(issubclass(handler.Incomplete, RuntimeError))
        self.assertFalse(issubclass(handler.Incomplete, (handler.Skip, ValueError)))

    def test_the_alert_matches_what_the_handler_logs(self):
        """The policy reads log fields by name, so a rename here would silence it."""
        with open(base.os.path.join(base.os.path.dirname(__file__), "..", "observability", "alerts.tf")) as f:
            (line,) = [x for x in f if x.strip().startswith('"quarantine-incomplete"') and "jsonPayload" in x]
        c = Cloud()
        c.fail.add("createSnapshot")
        self.assertTrue(self.run_on(c)[1])
        row = [json.loads(x) for x in self.cap.getvalue().splitlines()][-1]
        self.assertIn(f'jsonPayload.event=\\"{row["event"]}\\"', line)

        class Push(handler.Handler):
            def __init__(self, raw):
                self.path, self.headers, self.rfile = "/scc", {"content-length": str(len(raw))}, io.BytesIO(raw)

            def reply(self, code, body):
                self.code = code

        def down(*a, **k):
            raise RuntimeError("503")

        handler.call = down
        data = base.base64.b64encode(json.dumps({"finding": {**FINDING, "resourceName": "//compute.googleapis.com/projects/p/zones/z/instances/i"}}).encode()).decode()
        saved, handler.config = handler.config, lambda: dict(CFG, app_project="p")
        try:
            push = Push(json.dumps({"message": {"data": data}}).encode())
            push.do_POST()
        finally:
            handler.config = saved
        row = json.loads(self.cap.getvalue().splitlines()[-1])
        self.assertEqual((push.code, row["event"], row["route"]), (500, "failed", "/scc"))
        self.assertIn('jsonPayload.event=\\"failed\\" AND jsonPayload.route=\\"/scc\\"', line)

    def test_terraform_grants_what_the_code_calls(self):
        tf = (base.os.path.join(base.os.path.dirname(__file__), "..", "incident", "main.tf"))
        with contextlib.closing(open(tf)) as f:
            text = f.read()
        for perm in ("compute.instances.suspend", "compute.instances.stop", "compute.snapshots.get", "compute.zoneOperations.get", "compute.instances.listTagBindings", "iam.serviceAccounts.disable", "iam.serviceAccounts.get"):
            self.assertIn(f'"{perm}"', text)
        for perm in ("iam.serviceAccounts.enable", "compute.instances.setServiceAccount"):
            self.assertNotIn(f'"{perm}"', text)


if __name__ == "__main__":
    unittest.main()
