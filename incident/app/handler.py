"""Incident handler: SCC findings and ops alerts, both arriving as Pub/Sub push.

Two routes on one private Cloud Run service:

  POST /scc  a Security Command Center finding. If it names the management VM,
             contain it (secure tag that a deny-all NGFW rule targets, disable
             its service account, suspend it), keep evidence (label, disk
             snapshots), then read the state back and report CONTAINED, PARTIAL
             or FAILED. Anything unfinished returns 5xx and is retried.
  POST /secret-age  Cloud Scheduler, daily: log an ERROR (stale_secret) for each
             secret whose newest enabled version is older than the limit. A
             log-based metric and alert policy (observability/) turn that into
             a notification. Reads version metadata only, never a value.
  POST /ops  a Cloud Monitoring incident. Maps one policy to one action: GKE
             node-not-ready resizes the node pool by one (bounded), Cloud SQL
             primary down fails the instance over, a failing orders-api release
             is rolled back. actions.yaml says which of
             them run alone, which wait for a person, and how often (actions.py).
  POST /approve  {"id": ...}, sent by make approve. Says only "go and look": the
             approval is a record that person wrote in the actions database. The
             handler checks it, reads the live state again, then acts once.

  POST /asset  a Cloud Asset Inventory feed change (event remediation). A VPC
             firewall rule admitting 0.0.0.0/0 is disabled; a standing
             roles/owner or roles/editor binding to a human (no IAM condition,
             so not a PAM grant) is removed from the project.
  POST /budget a Cloud Billing budget notification. Crossing an actual or
             forecast threshold logs budget_threshold (ERROR), which a
             log-based alert turns into a page.

  /ops also maps the edge uptime check: when it fails, web_heal scales the web
  Deployment back to its floor (or restarts it) through the GKE DNS endpoint.

Every mutating step defaults to dry-run (DRY_RUN unset or anything but "false"):
the handler reads, decides, and logs what it WOULD do. Malformed or ineligible
messages are acknowledged (HTTP 200) and logged, never retried, so a bad message
cannot loop. Only a failed API call returns 5xx, which makes Pub/Sub redeliver.

Config comes from environment variables set by Terraform; nothing is read from
the message except which resource the finding or alert names, and that is
checked against the configured target before anything is touched.
"""

import base64
import contextlib
import datetime
import hashlib
import json
import logging
import os
import re
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import google.auth
import google.auth.exceptions
from google.auth.transport.requests import AuthorizedSession

import actions
import store

log = logging.getLogger("incident")

# What a Google API call raises: call()'s own error, a network failure, or a
# token that could not be fetched.
RETRYABLE = (RuntimeError, OSError, google.auth.exceptions.GoogleAuthError)
# A second and third name, for a snapshot that ended as FAILED.
SNAPSHOT_TRIES = ("", "-2", "-3")

SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]

OPS_ACTIONS = {
    "lz-ops-gke-node-not-ready": "gke_resize",
    "lz-ops-sql-instance-down": "sql_failover",
    "lz-ops-edge-uptime": "web_heal",
    "lz-ops-orders-api-errors": "release_rollback",
}

# A rollback is offered only for a release this new when the alert opened, that is
# failing now: over this share of server errors, on enough requests, in this time.
RELEASE_MAX_AGE = 3600
FAILING_SECONDS = 600
FAILING_REQUESTS = 20
FAILING_ERRORS = 0.05
# And only to one that served this many requests in the day before, with this
# share of answers other than 2xx, which is how the SLO counts.
HEALTHY_REQUESTS = 100
HEALTHY_ERRORS = 0.01

# An alert older than this no longer describes the present. It can arrive late,
# because Pub/Sub retries for a day.
MAX_ALERT_AGE = 1800
# How long failed reads are retried before a person hears about it.
PATIENCE = 300

PRIMITIVE_ROLES = ("roles/owner", "roles/editor")
HUMAN_PREFIXES = ("user:", "group:", "domain:")
# Rules the platform itself owns: GKE and the Ingress controller manage these.
MANAGED_FIREWALL_PREFIXES = ("gke-", "k8s-", "k8s1-", "k8s2-")

INSTANCE_RE = re.compile(
    r"^//compute\.googleapis\.com/projects/(?P<project>[^/]+)/zones/(?P<zone>[^/]+)/instances/(?P<name>[^/]+)$"
)


class Skip(Exception):
    """Message is valid but not actionable. Acknowledge it."""


class NoFix(Skip):
    """The problem is real and this action cannot help. A person is told. The
    text goes into an email label, so it is fixed (see blocked)."""


def config():
    return {
        "dry_run": os.environ.get("DRY_RUN", "true").strip().lower() != "false",
        "app_project": os.environ.get("APP_PROJECT_ID", ""),
        "app_project_number": os.environ.get("APP_PROJECT_NUMBER", ""),
        "eligible_label": os.environ.get("QUARANTINE_LABEL", "role=mgmt"),
        "tag_value": os.environ.get("QUARANTINE_TAG_VALUE", ""),
        # The one service account quarantine may disable. A VM running as any
        # other identity is not fully contained, and the result says so.
        "quarantine_sa": os.environ.get("QUARANTINE_SERVICE_ACCOUNT", ""),
        "gke_cluster": os.environ.get("GKE_CLUSTER", ""),
        "gke_location": os.environ.get("GKE_LOCATION", ""),
        "gke_pool": os.environ.get("GKE_NODE_POOL", ""),
        "gke_max_nodes": int(os.environ.get("GKE_MAX_NODES", "3")),
        "sql_instance": os.environ.get("SQL_INSTANCE", ""),
        # A failover is a real outage for the primary, so it has its own switch:
        # it stays a dry run unless this is "true", even when DRY_RUN is "false".
        "secret_max_age_days": int(os.environ.get("SECRET_MAX_AGE_DAYS", "90")),
        "sql_live": os.environ.get("SQL_FAILOVER_LIVE", "false").strip().lower() == "true",
        # Event remediation acts only in these projects (ids or numbers).
        "remediate_projects": [x for x in os.environ.get("REMEDIATE_PROJECTS", "").split(",") if x],
        "web_namespace": os.environ.get("WEB_NAMESPACE", "app"),
        "web_deployment": os.environ.get("WEB_DEPLOYMENT", "web"),
        "web_min_replicas": int(os.environ.get("WEB_MIN_REPLICAS", "2")),
        "release_service": os.environ.get("RELEASE_SERVICE", ""),
        "release_location": os.environ.get("RELEASE_LOCATION", ""),
        "actions_project": os.environ.get("ACTIONS_PROJECT", ""),
        "actions_database": os.environ.get("ACTIONS_DATABASE", ""),
    }


_session = None


def session():
    global _session
    if _session is None:
        creds, _ = google.auth.default(scopes=SCOPES)
        _session = AuthorizedSession(creds)
    return _session


def call(method, url, **kw):
    kw.setdefault("timeout", 60)
    r = session().request(method, url, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {url} -> {r.status_code} {r.text[:300]}")
    return r.json() if r.text else {}


def db_call(method, url, **kw):
    """call() for Firestore: a lost race is its own error, so it is retried."""
    r = session().request(method, url, timeout=10, **kw)
    if r.status_code == 409:  # ABORTED or ALREADY_EXISTS
        raise store.Conflict(url)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {url.split('?')[0]} -> {r.status_code} {r.text[:300]}")
    return r.json() if r.text else {}


def decode(envelope):
    try:
        msg = envelope["message"]
        payload = json.loads(base64.b64decode(msg["data"]).decode())
    except (KeyError, ValueError, TypeError) as e:
        raise Skip(f"unparseable push envelope: {e}")
    if not isinstance(payload, dict):
        raise Skip("message is not a JSON object")
    # When it was sent. It can arrive much later, and out of order.
    payload.pop("_published", None)
    with contextlib.suppress(KeyError, ValueError, TypeError, AttributeError):
        payload["_published"] = when(msg["publishTime"])
    return payload


def step(cfg, what, fn):
    """Run one mutating step, or log that dry-run skipped it."""
    if cfg["dry_run"]:
        log.warning(json.dumps({"event": "dry_run", "would": what}))
        return None
    log.warning(json.dumps({"event": "act", "doing": what}))
    return fn()


# ---- quarantine ---------------------------------------------------------------


def finding_target(finding):
    m = INSTANCE_RE.match(finding.get("resourceName", ""))
    if not m:
        raise Skip(f"finding names no Compute instance: {finding.get('resourceName')!r}")
    return m.groupdict()


def eligible(cfg, inst):
    key, _, val = cfg["eligible_label"].partition("=")
    return (inst.get("labels") or {}).get(key) == val


HALTED = ("SUSPENDED", "TERMINATED")
# Cloud Run ends the request at 580 seconds (incident/main.tf). Work stops at the
# first limit and the final check at the second, so the outcome is always reported.
ACT_SECONDS = 480
REPORT_SECONDS = 560
# Google gives the guest three minutes to answer a suspend, then fails the
# operation. The hardened image has taken two and a half. Waiting past Google's
# limit lets one run see the failure and stop the VM instead.
SUSPEND_SECONDS = 200
CALL_SECONDS = 10
POLL_SECONDS = 3


class Incomplete(RuntimeError):
    """Containment or evidence is unfinished. Fails the push so it is retried."""


class Quarantine:
    """One run against one VM. Every step is safe to repeat, so a retry picks up
    whatever the last run did not finish."""

    def __init__(self, cfg, target, inst, finding):
        self.cfg, self.t, self.inst = cfg, target, inst
        project, zone, name = cfg["app_project"], target["zone"], target["name"]
        self.compute = f"https://compute.googleapis.com/compute/v1/projects/{project}"
        self.vm = f"{self.compute}/zones/{zone}/instances/{name}"
        self.tags = f"https://{zone}-cloudresourcemanager.googleapis.com/v3/tagBindings"
        self.parent = f"//compute.googleapis.com/projects/{cfg['app_project_number']}/zones/{zone}/instances/{inst['id']}"
        attached = next((a["email"] for a in inst.get("serviceAccounts") or []), "")
        # With nothing attached, tokens from before a detach can still be live,
        # so the account this VM is built with is disabled all the same.
        self.sa = attached or cfg.get("quarantine_sa", "")
        self.sa_url = f"https://iam.googleapis.com/v1/projects/{project}/serviceAccounts/{self.sa}"
        # The name ties a snapshot to one disk and one occurrence of the finding.
        # A redelivery finds its own snapshot; a later occurrence takes a new one.
        event = f"{finding.get('name', name)}|{finding.get('eventTime', '')}"
        self.snaps = {}
        for source in (d["source"] for d in inst.get("disks", []) if d.get("source")):
            disk = source.rsplit("/", 1)[-1]
            suffix = hashlib.sha256(f"{event}|{source}".encode("utf-8", "replace")).hexdigest()[:8]
            self.snaps[disk] = f"quarantine-{disk[:36]}-{suffix}"
        self.start = time.monotonic()
        self.steps, self.errors = [], {}

    # -- helpers

    def left(self, limit):
        return self.start + limit - time.monotonic()

    def call(self, method, url, **kw):
        """A short timeout: one slow API must not hold up the halt or the report."""
        return call(method, url, timeout=max(1, min(CALL_SECONDS, self.left(REPORT_SECONDS))), **kw)

    def attempt(self, name, what, fn):
        """Run one step. A failure is recorded and the next step still runs."""
        self.steps.append(name)
        try:
            step(self.cfg, what, fn)
            return True
        except Exception as e:  # noqa: BLE001 (one failed step must not stop the rest)
            self.errors[name] = str(e)[:300]
            log.error(json.dumps({"event": "quarantine_step_failed", "severity": "ERROR", "step": name, "instance": self.t["name"], "error": str(e)[:300]}))
            return False

    def until(self, check, seconds):
        """Poll until check() is true. False when time runs out. A failed poll is
        polled again, and raised only if the last one failed too."""
        end = time.monotonic() + min(seconds, self.left(ACT_SECONDS))
        while True:
            error = None
            try:
                if check():
                    return True
            except RETRYABLE as e:
                error = e
            if time.monotonic() >= end:
                if error:
                    raise error
                return False
            time.sleep(POLL_SECONDS)

    def finish(self, op, seconds):
        """Wait for a Compute operation. Not finishing is an error, not a success."""
        state = {"op": op}

        def done():
            if state["op"].get("status") != "DONE":
                state["op"] = self.call("GET", f"{self.compute}/zones/{self.t['zone']}/operations/{op['name']}")
            return state["op"].get("status") == "DONE"

        if not self.until(done, seconds):
            raise RuntimeError(f"operation {op['name']} did not finish in time")
        if state["op"].get("error"):
            raise RuntimeError(f"operation {op['name']} failed: {state['op']['error']}")

    def status(self):
        return self.call("GET", self.vm).get("status")

    # -- containment

    def tagged(self):
        found = self.call("GET", self.tags, params={"parent": self.parent, "pageSize": 300}).get("tagBindings", [])
        return any(b.get("tagValue") == self.cfg["tag_value"] for b in found)

    def bind_tag(self):
        try:
            self.call("POST", self.tags, json={"parent": self.parent, "tagValue": self.cfg["tag_value"]})
        except RuntimeError as e:
            if "-> 409 " not in str(e):  # already bound
                raise

    def disabled(self):
        return self.call("GET", self.sa_url).get("disabled") is True

    def label(self):
        cur = self.call("GET", self.vm)
        labels = dict(cur.get("labels") or {})
        if labels.get("quarantine") == "true":
            return
        labels["quarantine"] = "true"
        self.finish(self.call("POST", f"{self.vm}/setLabels", json={"labels": labels, "labelFingerprint": cur["labelFingerprint"]}), 10)

    def halt(self):
        """Suspend keeps memory. Stop is the fallback, and loses it.

        One run normally sees a suspend through, or sees it fail and stops the VM.
        If the run is cut short, the quarantine label, written just before the
        first suspend, carries the decision to the retry: a VM that is labeled and
        still running did not suspend, and is stopped."""
        name, now = self.t["name"], self.inst.get("status")
        tried = (self.inst.get("labels") or {}).get("quarantine") == "true"
        if now in HALTED:
            return
        if self.cfg["dry_run"]:
            self.attempt("suspend", f"suspend {name} (keeps memory)", None)
            return
        if now not in ("SUSPENDING", "STOPPING") and not tried:
            if self.attempt("suspend", f"suspend {name} (keeps memory)", lambda: self.finish(self.call("POST", f"{self.vm}/suspend"), SUSPEND_SECONDS)):
                return
        seen = {"status": None}

        def settled():
            seen["status"] = self.status()
            return seen["status"] not in ("SUSPENDING", "STOPPING")

        try:
            if not self.until(settled, 30):
                return  # still on its way down; the retry looks again
        except RETRYABLE:
            pass  # unknown state: asking for a stop is the safe choice
        if seen["status"] not in HALTED:
            self.attempt("stop", f"stop {name} (it did not suspend; memory is lost)", lambda: self.finish(self.call("POST", f"{self.vm}/stop"), 120))

    # -- evidence

    def snapshot_status(self, name):
        try:
            return self.call("GET", f"{self.compute}/global/snapshots/{name}").get("status")
        except RuntimeError as e:
            if "-> 404 " in str(e):
                return None
            raise

    def captured(self, base):
        """A failed snapshot keeps its name, so a retry uses the next one."""
        return any(self.snapshot_status(f"{base}{n}") == "READY" for n in SNAPSHOT_TRIES)

    def snapshot(self, disk, base):
        for n in SNAPSHOT_TRIES:
            name = f"{base}{n}"
            now = self.snapshot_status(name)
            if now == "FAILED":
                continue
            if now is None:
                body = {"name": name, "labels": {"quarantine": "true", "source-instance": self.t["name"]}}
                self.finish(self.call("POST", f"{self.compute}/zones/{self.t['zone']}/disks/{disk}/createSnapshot", json=body), 120)
            if not self.until(lambda: self.snapshot_status(name) == "READY", 60):
                raise RuntimeError(f"snapshot {name} is not ready yet")
            return
        raise RuntimeError(f"every snapshot of {disk} failed")

    # -- the final check: what is true now, whatever the steps said

    def confirm(self, check, reason, failed=None):
        """failed is the step's own error. It explains more than a failed look."""
        try:
            return {"ok": True} if check() else {"ok": False, "reason": reason}
        except Exception as e:  # noqa: BLE001 (not being able to look is not a yes)
            return {"ok": False, "reason": failed or f"could not check: {str(e)[:200]}"}

    def verify(self):
        why, seen = self.errors, {}

        def halted():
            seen["status"] = self.status()
            return seen["status"] in HALTED

        checks = {"halted": self.confirm(halted, why.get("stop", why.get("suspend", "the VM is still running")), why.get("stop", why.get("suspend")))}
        checks["halted"]["status"] = seen.get("status") or "unknown"
        checks["network"] = self.confirm(self.tagged, why.get("tag", "the quarantine tag is not bound"), why.get("tag"))
        if not self.sa:
            checks["identity"] = {"ok": False, "reason": "no service account is attached or configured; earlier tokens may still work"}
        elif self.sa != self.cfg.get("quarantine_sa"):
            checks["identity"] = {"ok": False, "reason": f"{self.sa} is not the account quarantine may disable; its tokens still work"}
        else:
            checks["identity"] = self.confirm(self.disabled, why.get("disable-sa", "the service account is not disabled"), why.get("disable-sa"))
        good = [c["ok"] for c in checks.values()]
        outcome = "CONTAINED" if all(good) else "PARTIAL" if any(good) else "FAILED"

        missing = [s for s in self.snaps.values() if not self.confirm(lambda s=s: self.captured(s), "")["ok"]]
        evidence = {
            "disks": "complete" if not missing else "incomplete",
            "memory": {"SUSPENDED": "kept", "TERMINATED": "lost"}.get(seen.get("status"), "unknown"),
            "labeled": "label" not in why,
        }
        if missing:
            evidence["missing_snapshots"] = missing
        return outcome, checks, evidence

    def run(self):
        cfg, name = self.cfg, self.t["name"]
        # Contain first. Each step closes something the others leave open:
        #   tag      new connections. Ones already open survive a firewall change.
        #   account  tokens already copied off the VM. Detaching it would not.
        #   halt     open connections, and whatever is running.
        # The first two are only requested here. Waiting for them to take effect
        # would delay the halt.
        self.attempt("tag", f"bind secure tag {cfg['tag_value']} to {name} (deny-all firewall rule targets it)", self.bind_tag)
        if self.sa and self.sa == cfg.get("quarantine_sa"):
            self.attempt("disable-sa", f"disable service account {self.sa}", lambda: self.call("POST", f"{self.sa_url}:disable", json={}))
        self.attempt("label", f"label {name} quarantine=true", self.label)
        self.halt()
        # Evidence second. A failure here must not leave the VM running.
        for disk, base in self.snaps.items():
            self.attempt(f"snapshot:{base}", f"snapshot disk {disk} as {base}", lambda d=disk, b=base: self.snapshot(d, b))
        if cfg["dry_run"]:
            return
        for check in [self.tagged] + ([self.disabled] if "disable-sa" in self.steps else []):
            with contextlib.suppress(Exception):  # verify() reports it
                self.until(check, 20)


def quarantine(cfg, finding):
    t = finding_target(finding)
    if t["project"] not in (cfg["app_project"], cfg["app_project_number"]):
        raise Skip(f"instance is in {t['project']}, not the configured app project")
    vm = f"https://compute.googleapis.com/compute/v1/projects/{cfg['app_project']}/zones/{t['zone']}/instances/{t['name']}"
    try:
        inst = call("GET", vm)
    except RuntimeError as e:
        if " 404 " in str(e):
            raise Skip(f"instance {t['name']} does not exist")
        raise
    if not eligible(cfg, inst):
        raise Skip(f"{t['name']} lacks label {cfg['eligible_label']}; not quarantine-eligible")
    if not cfg["tag_value"]:
        raise RuntimeError("QUARANTINE_TAG_VALUE is not configured")

    q = Quarantine(cfg, t, inst, finding)
    q.run()
    out = {"action": "quarantine", "finding": finding.get("name"), "instance": t["name"], "steps": q.steps, "dry_run": cfg["dry_run"]}
    if cfg["dry_run"]:
        return {**out, "outcome": "DRY_RUN"}
    outcome, checks, evidence = q.verify()
    out.update(outcome=outcome, containment=checks, evidence=evidence)
    if outcome != "CONTAINED" or evidence["disks"] != "complete" or not evidence["labeled"]:
        log.error(json.dumps({"event": "quarantine_incomplete", "severity": "ERROR", **out}))
        raise Incomplete(f"{t['name']}: {outcome}, disk evidence {evidence['disks']}")
    return out


# ---- ops remediation ----------------------------------------------------------


class Plan:
    """One change, decided from the live state and not made yet. `what` is what
    a person approves, so it names everything that would make the change wrong
    if it moved in the meantime. `why` is the evidence and `note` is what they
    must know afterwards."""

    def __init__(self, what, run, note="", why="", **result):
        self.what, self.run, self.note, self.why, self.result = what, run, note, why, result


def gke_resize(cfg, labels):
    cluster = labels.get("cluster_name")
    if cluster and cluster != cfg["gke_cluster"]:
        raise Skip(f"alert is for cluster {cluster}, configured {cfg['gke_cluster']}")
    pool = (
        f"projects/{cfg['app_project']}/locations/{cfg['gke_location']}"
        f"/clusters/{cfg['gke_cluster']}/nodePools/{cfg['gke_pool']}"
    )
    cur = call("GET", f"https://container.googleapis.com/v1/{pool}")
    if cur.get("autoscaling", {}).get("enabled"):
        raise Skip("node pool is autoscaled; the autoscaler owns its size")
    # initialNodeCount is the size at creation. When the live size cannot be read
    # this fails and is retried: resizing from the old number could shrink the pool.
    count = int(cur.get("initialNodeCount", 1))
    igs = cur.get("instanceGroupUrls") or []
    if igs:
        ig = call("GET", igs[0])
        count = int(ig.get("targetSize", ig.get("size", count)))
    target = min(count + 1, cfg["gke_max_nodes"])
    if target <= count:
        raise Skip(f"node pool already at the cap ({cfg['gke_max_nodes']})")
    return Plan(
        f"resize {cfg['gke_cluster']}/{cfg['gke_pool']} from {count} to {target} nodes",
        lambda: call("POST", f"https://container.googleapis.com/v1/{pool}:setSize", json={"nodeCount": target}),
        **{"from": count, "to": target},
    )


def sql_failover(cfg, labels):
    inst = labels.get("database_id", "").split(":")[-1]
    if inst and inst != cfg["sql_instance"]:
        raise Skip(f"alert is for {inst}, configured {cfg['sql_instance']}")
    url = f"https://sqladmin.googleapis.com/v1/projects/{cfg['app_project']}/instances/{cfg['sql_instance']}"
    cur = call("GET", url)
    if cur.get("settings", {}).get("availabilityType") != "REGIONAL":
        raise Skip("instance is not highly available; there is nothing to fail over to")
    version = cur["settings"]["settingsVersion"]
    # Cloud SQL also fails over by itself. Naming the zones voids an approval that
    # would otherwise send the database back to the zone it just left.
    zones = f"{cur.get('gceZone', 'unknown zone')} to {cur.get('secondaryGceZone', 'its standby')}"
    return Plan(
        f"fail over {cfg['sql_instance']} from {zones}",
        lambda: call("POST", f"{url}/failover", json={"failoverContext": {"settingsVersion": version}}),
        instance=cfg["sql_instance"],
    )


# ---- self-heal: the edge uptime check -----------------------------------------


def kube(cfg, method, path, **kw):
    """Call the cluster's Kubernetes API through its DNS endpoint, authenticated
    by the handler's own Google identity (GKE authorizes it through IAM)."""
    if "kube_endpoint" not in cfg:
        c = call(
            "GET",
            f"https://container.googleapis.com/v1/projects/{cfg['app_project']}/locations/{cfg['gke_location']}/clusters/{cfg['gke_cluster']}",
        )
        ep = (((c.get("controlPlaneEndpointsConfig") or {}).get("dnsEndpointConfig") or {}).get("endpoint"))
        if not ep:
            raise RuntimeError("cluster has no DNS endpoint")
        cfg["kube_endpoint"] = ep
    return call(method, f"https://{cfg['kube_endpoint']}{path}", **kw)


def web_heal(cfg, labels):
    ns, name = cfg["web_namespace"], cfg["web_deployment"]
    path = f"/apis/apps/v1/namespaces/{ns}/deployments/{name}"
    dep = kube(cfg, "GET", path)
    ann = (dep.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations") or {})
    last = ann.get("lz.heal/at")
    now = datetime.datetime.now(datetime.timezone.utc)
    if last:
        age = (now - datetime.datetime.fromisoformat(last.replace("Z", "+00:00"))).total_seconds()
        # The same gap the actions database enforces, kept on the Deployment too,
        # so losing that database does not lose the limit.
        gap = RULES["actions"].get("web_heal", {}).get("gap_minutes", 10) * 60
        if age < gap:
            raise Skip(f"healed {int(age)}s ago; cooldown {gap}s")
    replicas = int(dep.get("spec", {}).get("replicas", 0))
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    patch = {"spec": {"template": {"metadata": {"annotations": {"lz.heal/at": stamp}}}}}
    if replicas < cfg["web_min_replicas"]:
        what = f"scale {ns}/{name} from {replicas} to {cfg['web_min_replicas']}"
        patch["spec"]["replicas"] = cfg["web_min_replicas"]
    else:
        what = f"rolling restart of {ns}/{name} ({replicas} replicas)"
    return Plan(
        what,
        lambda: kube(cfg, "PATCH", path, data=json.dumps(patch), headers={"Content-Type": "application/merge-patch+json"}),
        did=what,
    )


# ---- roll back a release -------------------------------------------------------


def when(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def pages(url, key, params):
    out, token = [], None
    while True:
        page = call("GET", url, params={**params, **({"pageToken": token} if token else {})})
        out += page.get(key, [])
        token = page.get("nextPageToken")
        if not token:
            return out


def served(cfg, start, end):
    """{revision: [requests, 5xx answers, answers other than 2xx]} between two times."""
    series = pages(
        f"https://monitoring.googleapis.com/v3/projects/{cfg['app_project']}/timeSeries",
        "timeSeries",
        {
            "filter": 'metric.type="run.googleapis.com/request_count" AND resource.type="cloud_run_revision"'
            f' AND resource.labels.service_name="{cfg["release_service"]}"',
            "interval.startTime": actions.iso(start),
            "interval.endTime": actions.iso(end),
            "aggregation.alignmentPeriod": f"{int(end) - int(start)}s",
            "aggregation.perSeriesAligner": "ALIGN_SUM",
            "aggregation.crossSeriesReducer": "REDUCE_SUM",
            "aggregation.groupByFields": ["resource.labels.revision_name", "metric.labels.response_code_class"],
        },
    )
    out = {}
    for s in series:
        n = sum(int(p["value"].get("int64Value", 0)) for p in s.get("points", []))
        row = out.setdefault(s["resource"]["labels"]["revision_name"], [0, 0, 0])
        row[0] += n
        kind = s["metric"]["labels"]["response_code_class"]
        row[1] += n if kind == "5xx" else 0
        row[2] += n if kind != "2xx" else 0
    return out


def release_rollback(cfg, labels):
    """Send all traffic back to the last release that worked. Moves traffic only:
    it never builds or deploys anything."""
    service = cfg["release_service"]
    url = f"https://run.googleapis.com/v2/projects/{cfg['app_project']}/locations/{cfg['release_location']}/services/{service}"
    cur = call("GET", url)
    if cur.get("reconciling"):
        raise RuntimeError(f"{service} is still rolling out; retrying")
    live = [t for t in cur.get("trafficStatuses", []) if t.get("percent")]
    if len(live) != 1:
        raise NoFix("traffic is split between releases")
    bad = (live[0].get("revision") or cur["latestReadyRevision"]).rsplit("/", 1)[-1]

    releases = {r["name"].rsplit("/", 1)[-1]: r for r in pages(f"{url}/revisions", "revisions", {"pageSize": 100})}
    if bad not in releases:
        raise RuntimeError(f"release {bad} is not in the list; retrying")
    since, opened = when(releases[bad]["createTime"]), cfg.get("alert_opened") or time.time()
    if since > opened:
        raise NoFix("a newer release went out after the alert opened")
    if opened - since > RELEASE_MAX_AGE:
        raise NoFix("the current release is not recent, so it is probably not the cause")

    # The alert opens minutes late and counts every release together. The one
    # serving now may already be the fix, so its own errors have to say otherwise.
    now = time.time()
    total, errors, _ = served(cfg, max(since, now - FAILING_SECONDS), now).get(bad, (0, 0, 0))
    if total < FAILING_REQUESTS:
        if now - since < FAILING_SECONDS:
            raise RuntimeError(f"{bad} is too new to judge ({total} requests seen); retrying")
        raise NoFix("the current release has too little traffic to judge")
    if errors / total <= FAILING_ERRORS:
        raise NoFix("the current release is not the one failing")
    why = f"{bad} failed {errors} of {total} requests in the last {FAILING_SECONDS // 60} minutes"

    # First choice is what carried the traffic just before. The newest earlier
    # release may be one that people already moved away from.
    day, before = served(cfg, since - 86400, now), served(cfg, since - FAILING_SECONDS, since)
    earlier = sorted(
        (n for n, r in releases.items() if when(r["createTime"]) < since),
        key=lambda n: (before.get(n, (0,))[0], when(releases[n]["createTime"])),
        reverse=True,
    )
    for good in earlier:
        ready = any(c.get("type") == "Ready" and c.get("state") == "CONDITION_SUCCEEDED" for c in releases[good].get("conditions", []))
        total, _, not_ok = day.get(good, (0, 0, 0))
        if ready and total >= HEALTHY_REQUESTS and not_ok / total <= HEALTHY_ERRORS:
            break
    else:
        raise NoFix("no earlier release is known to be healthy")

    # Tagged URLs are kept. The etag makes a deploy in between fail this call.
    tags = [{**t, "percent": 0} for t in cur.get("traffic", []) if t.get("tag")]
    traffic = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": good, "percent": 100}, *tags]
    return Plan(
        f"send {service} traffic from {bad} back to {good}",
        lambda: call("PATCH", url, params={"updateMask": "traffic"}, json={"traffic": traffic, "etag": cur["etag"]}),
        why=f"{why}; {good} failed {not_ok} of {total} in the last day",
        note=f"New {service} releases get no traffic until make resume-orders",
        **{"from": bad, "to": good},
    )


# ---- event remediation: the asset feed ----------------------------------------


def project_of(name):
    """//compute.googleapis.com/projects/P/... or //cloudresourcemanager.googleapis.com/projects/N."""
    parts = name.split("/")
    return parts[parts.index("projects") + 1] if "projects" in parts else ""


def wait_global_op(project, op):
    name = op.get("name")
    if not name or op.get("status") == "DONE":
        return op
    done = call("POST", f"https://compute.googleapis.com/compute/v1/projects/{project}/global/operations/{name}/wait")
    if done.get("error"):
        raise RuntimeError(f"operation {name} failed: {done['error']}")
    return done


def open_firewall(cfg, asset):
    data = (asset.get("resource") or {}).get("data") or {}
    name = data.get("name", "")
    if name.startswith(MANAGED_FIREWALL_PREFIXES):
        raise Skip(f"firewall {name} is platform-managed")
    if data.get("direction", "INGRESS") != "INGRESS" or data.get("disabled"):
        raise Skip(f"firewall {name} is not an enabled ingress rule")
    if "0.0.0.0/0" not in (data.get("sourceRanges") or []) or not data.get("allowed"):
        raise Skip(f"firewall {name} does not admit 0.0.0.0/0")
    project = project_of(asset.get("name", ""))
    url = f"https://compute.googleapis.com/compute/v1/projects/{project}/global/firewalls/{name}"
    what = f"disable firewall {name} in {project} (ingress from 0.0.0.0/0)"
    step(cfg, what, lambda: wait_global_op(project, call("PATCH", url, json={"disabled": True})))
    return {"action": "remediate_firewall", "project": project, "firewall": name, "dry_run": cfg["dry_run"]}


def standing_admins(policy):
    """(role, member) pairs: a primitive role held by a human with no condition.
    PAM grants always carry an expiry condition, so they never match."""
    out = set()
    for b in (policy or {}).get("bindings", []):
        if b.get("role") in PRIMITIVE_ROLES and not b.get("condition"):
            out |= {(b["role"], m) for m in b.get("members", []) if m.startswith(HUMAN_PREFIXES)}
    return out


def standing_admin(cfg, asset, prior):
    added = standing_admins(asset.get("iamPolicy")) - standing_admins((prior or {}).get("iamPolicy"))
    if not added:
        raise Skip("no new standing owner/editor grant to a human")
    number = project_of(asset.get("name", ""))
    base = f"https://cloudresourcemanager.googleapis.com/v3/projects/{number}"

    def strip():
        # Re-read with the etag so a concurrent change fails the write instead
        # of being overwritten.
        pol = call("POST", f"{base}:getIamPolicy", json={"options": {"requestedPolicyVersion": 3}})
        for b in pol.get("bindings", []):
            if b.get("role") in PRIMITIVE_ROLES and not b.get("condition"):
                b["members"] = [m for m in b.get("members", []) if (b["role"], m) not in added]
        pol["bindings"] = [b for b in pol.get("bindings", []) if b.get("members")]
        return call("POST", f"{base}:setIamPolicy", json={"policy": pol, "updateMask": "bindings,etag"})

    what = "remove " + ", ".join(f"{r} from {m}" for r, m in sorted(added)) + f" on projects/{number}"
    step(cfg, what, strip)
    return {"action": "remediate_iam", "project": number, "removed": sorted(f"{r} {m}" for r, m in added), "dry_run": cfg["dry_run"]}


def asset_change(cfg, payload):
    asset = payload.get("asset") or {}
    if payload.get("deleted"):
        raise Skip("asset deleted")
    project = project_of(asset.get("name", ""))
    if project not in cfg["remediate_projects"]:
        raise Skip(f"project {project or '?'} is not in REMEDIATE_PROJECTS")
    kind = asset.get("assetType", "")
    if kind == "compute.googleapis.com/Firewall":
        return open_firewall(cfg, asset)
    if kind == "cloudresourcemanager.googleapis.com/Project" and asset.get("iamPolicy") is not None:
        return standing_admin(cfg, asset, payload.get("priorAsset"))
    raise Skip(f"no remediation for {kind or 'unknown asset type'}")


# ---- FinOps: budget notifications ---------------------------------------------


def budget(cfg, payload):
    name = payload.get("budgetDisplayName", "?")
    cost, amount = float(payload.get("costAmount", 0)), float(payload.get("budgetAmount", 0) or 0)
    actual = payload.get("alertThresholdExceeded")
    forecast = payload.get("forecastThresholdExceeded")
    record = {
        "budget": name,
        "cost": round(cost, 2),
        "budget_amount": amount,
        "percent": round(100 * cost / amount, 1) if amount else None,
        "currency": payload.get("currencyCode"),
        "interval_start": payload.get("costIntervalStart"),
    }
    if actual is None and forecast is None:
        log.warning(json.dumps({"event": "budget_update", **record}))
        return {"action": "budget", "crossed": None, **record}
    crossed = {"actual": actual, "forecast": forecast}
    log.error(json.dumps({"event": "budget_threshold", "crossed": crossed, **record}))
    return {"action": "budget", "crossed": crossed, **record}


PLANS = {"gke_resize": gke_resize, "sql_failover": sql_failover, "web_heal": web_heal, "release_rollback": release_rollback}
# The setting that is empty while the action's target is not deployed.
NEEDS = {"gke_resize": "gke_cluster", "sql_failover": "sql_instance", "web_heal": "gke_cluster", "release_rollback": "release_service"}


def load_rules():
    """A broken file must not stop quarantine, so it only removes the levels:
    with none, every action below is suggest only."""
    try:
        return actions.load(os.path.join(os.path.dirname(os.path.abspath(__file__)), "actions.yaml"))
    except Exception as e:  # noqa: BLE001 (any broken file, same answer)
        log.error(json.dumps({"event": "action_blocked", "action": "all", "reason": "actions.yaml did not load", "detail": str(e)}))
        return {"approval_minutes": 30, "actions": {}}


RULES = load_rules()


def is_dry(cfg, action):
    """A failover is an outage, so it has a switch of its own as well."""
    return cfg["dry_run"] or (action == "sql_failover" and not cfg["sql_live"])


def level_of(action):
    return RULES["actions"].get(action, {}).get("level", "suggest")


def blocked(action, reason, detail="", incident=None):
    """Something should have been done and was not. Raises an alert. Its email
    shows action and reason, so those hold fixed text and request IDs only: a
    new value counts as a new alert, and detail can hold anyone's words."""
    log.error(json.dumps({"event": "action_blocked", "action": action, "reason": reason, "detail": str(detail)[:500], "incident_id": incident}))


def new_id(action):
    return f"{action.split('_')[0]}-{secrets.token_hex(4)}"


def gate(cfg):
    return actions.Gate(store.Store(db_call, cfg["actions_project"], cfg["actions_database"]), RULES, int(time.time()))


def ops(cfg, payload):
    inc = payload.get("incident") or {}
    policy, incident = inc.get("policy_name", ""), inc.get("incident_id")
    action, state = OPS_ACTIONS.get(policy), inc.get("state")
    if not action:
        raise Skip(f"no remediation mapped to policy {policy!r}")
    if not cfg.get(NEEDS[action]):
        raise Skip(f"{action}: its target is not deployed, so there is nothing to act on")
    level, dry, limited = level_of(action), is_dry(cfg, action), bool(cfg.get("actions_database"))
    sent = payload.get("_published") or time.time()

    if state == "closed" and incident and limited and not dry:
        cancelled = gate(cfg).close(incident, sent)
        raise Skip("incident closed" + (f"; request {cancelled} cancelled" if cancelled else "; nothing was waiting on it"))
    if state != "open":
        raise Skip(f"incident state {state!r}; only open incidents act")

    opened = inc.get("started_at")
    opened = int(opened) if isinstance(opened, (int, float)) else int(sent)
    age, live = time.time() - opened, not dry and level != "suggest"
    if live and age > MAX_ALERT_AGE:
        blocked(action, "the alert was too old to act on", f"{int(age)}s", incident)
        raise Skip("alert too old to act on")
    try:
        plan = PLANS[action]({**cfg, "alert_opened": opened}, (inc.get("resource") or {}).get("labels") or {})
    except NoFix as e:
        # A repeat delivery after the fix ran would otherwise raise a false alarm.
        try:
            repeat = live and limited and incident and gate(cfg).seen(incident, sent)
        except RETRYABLE:
            repeat = False  # told twice is better than not told
        if live and not repeat:
            blocked(action, str(e), incident=incident)
        raise
    except RETRYABLE as e:
        # One failed read is normal. Say so once retries have not helped.
        if live and age > PATIENCE:
            blocked(action, "the live state could not be read, still retrying", e, incident)
        raise
    out = {"action": action, "level": level, **plan.result, "dry_run": dry, "incident_id": incident}
    if dry:
        step({"dry_run": True}, plan.what, plan.run)
        return {**out, "decision": "dry_run"}
    if level == "suggest":
        log.warning(json.dumps({"event": "suggest", "action": action, "would": plan.what, "incident_id": incident}))
        return {**out, "decision": "suggest"}

    if not incident:
        raise Skip("no incident id, so a repeat delivery could not be told apart")
    if not limited:
        blocked(action, "no actions database is configured", incident=incident)
        raise Skip("no actions database, so no limits could be enforced")

    try:
        got = gate(cfg).decide(action, incident, plan.what, new_id(action), opened, plan.why, sent)
    except RETRYABLE as e:
        blocked(action, "the actions database did not answer", e, incident)
        raise
    if got["decision"] == "wait":
        ask(cfg, got["request"], incident)
        return {**out, "decision": "waiting", "request": got["request"]["id"]}
    if got["decision"] == "cooldown" and level == "approve":
        blocked(action, "it ran too recently, so nobody was asked", f"{got['seconds']}s left", incident)
    if got["decision"] != "run":
        why = {"closed": "the alert already closed", "duplicate": "already handled this alert"}
        raise Skip(why.get(got["decision"]) or f"{action} ran too recently, {got['seconds']}s left")
    try:
        step(cfg, plan.what, plan.run)
    except RETRYABLE:
        gate(cfg).finish(incident, ok=False)
        raise
    gate(cfg).finish(incident, ok=True)
    return {**out, "decision": "ran"}


def ask(cfg, req, incident):
    """Log the request once. observability/ turns the entry into an email."""
    if req["notified"]:
        return
    log.error(
        json.dumps(
            {
                "event": "approval_needed",
                "request": req["id"],
                "action": req["action"],
                "what": req["what"],
                "reason": req["reason"],
                "expires": actions.iso(req["expires"]),
                "incident_id": incident,
            }
        )
    )
    gate(cfg).notified(req["id"])


def approve(cfg, payload):
    rid = payload.get("id")
    if not isinstance(rid, str) or not actions.ID_RE.fullmatch(rid):
        raise Skip("not a request id")
    if not cfg.get("actions_database"):
        raise Skip("no actions database is configured")
    try:
        req = gate(cfg).approved(rid)
        action, what = req["action"], req["what"]
        if req["state"] == "unknown":
            blocked(action, f"approved request {rid} started and never reported a result", what)
            raise Skip("result unknown")
        if action not in PLANS or level_of(action) == "suggest":
            raise actions.Refused(f"{action} is not an action this handler runs")
        # Not consumed: turn the switch on inside the time limit and approve again.
        if is_dry(cfg, action):
            raise actions.Refused("the handler is in dry run")
        try:
            plan = PLANS[action]({**cfg, "alert_opened": req["opened"]}, {})
        except Skip as s:
            gate(cfg).settle(rid, "void", f"nothing to do any more: {s}")
            raise actions.Refused(f"nothing to do any more: {s}") from s
        if req["state"] == "expired" or plan.what != what:
            why = "the last request expired" if req["state"] == "expired" else "things changed since the last request"
            fresh = gate(cfg).renew(rid, plan.what, f"{why}. {plan.why}" if plan.why else why, new_id(action))
            ask(cfg, fresh, fresh["incidents"][0])
            raise actions.Refused(f"{why}. New request: {fresh['id']}")
        gate(cfg).claim(rid)
    except actions.Refused as e:
        raise Skip(f"{rid}: {e}") from e
    except RETRYABLE as e:
        blocked(rid.split("-")[0], f"approved request {rid} could not be checked yet, retrying", e)
        raise

    out = {"action": action, "request": rid, **plan.result, "dry_run": False}
    try:
        step(cfg, what, plan.run)
    except RETRYABLE as e:
        # Never retried: after a timeout nobody knows whether it happened.
        blocked(action, f"approved request {rid} failed", e)
        gate(cfg).settle(rid, "failed", str(e))
        return {**out, "decision": "failed"}
    gate(cfg).settle(rid, "started", "Google accepted the change" + (f". {plan.note}" if plan.note else ""))
    return {**out, "decision": "ran"}


def scc(cfg, payload):
    finding = payload.get("finding") or {}
    if finding.get("state") not in (None, "ACTIVE"):
        raise Skip(f"finding state {finding.get('state')!r}")
    return quarantine(cfg, finding)


def secret_age(cfg, payload):
    """payload is the Scheduler body: {"max_age_days": N} overrides the default."""
    limit = int(payload.get("max_age_days", cfg["secret_max_age_days"]))
    base = f"https://secretmanager.googleapis.com/v1/projects/{cfg['app_project']}/secrets"
    names, token = [], None
    while True:
        page = call("GET", base, params={"pageSize": 100, **({"pageToken": token} if token else {})})
        names += [x["name"] for x in page.get("secrets", [])]
        token = page.get("nextPageToken")
        if not token:
            break
    now = datetime.datetime.now(datetime.timezone.utc)
    stale, checked = [], []
    for name in names:
        versions = call("GET", f"https://secretmanager.googleapis.com/v1/{name}/versions", params={"filter": "state:ENABLED", "pageSize": 100}).get("versions", [])
        short = name.rsplit("/", 1)[-1]
        if versions:
            newest = max(datetime.datetime.fromisoformat(v["createTime"].replace("Z", "+00:00")) for v in versions)
            age = (now - newest).days
        else:
            age = None  # an empty shell has no value to be old
        checked.append({"secret": short, "age_days": age})
        if age is not None and age > limit:
            stale.append(short)
            log.error(json.dumps({"event": "stale_secret", "secret": short, "age_days": age, "limit_days": limit}))
    return {"action": "secret_age", "limit_days": limit, "checked": checked, "stale": stale}


# route -> (function, arrives as a Pub/Sub push envelope)
ROUTES = {
    "/scc": (scc, True),
    "/ops": (ops, True),
    "/approve": (approve, True),
    "/secret-age": (secret_age, False),
    "/asset": (asset_change, True),
    "/budget": (budget, True),
}


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802 (http.server API)
        self.reply(200, {"ok": True})

    def do_POST(self):  # noqa: N802
        route = ROUTES.get(self.path)
        if route is None:
            return self.reply(404, {"error": "no such route"})
        try:
            n = int(self.headers.get("content-length", "0"))
            fn, enveloped = route
            payload = None
            body = json.loads(self.rfile.read(n) or b"{}")
            payload = decode(body) if enveloped else body
            result = fn(config(), payload)
            log.warning(json.dumps({"event": "handled", "route": self.path, **result}))
            self.reply(200, result)
        except Skip as s:
            inc = payload.get("incident") if isinstance(payload, dict) else None
            which = {"incident_id": inc.get("incident_id")} if isinstance(inc, dict) else {}
            log.warning(json.dumps({"event": "skipped", "route": self.path, "reason": str(s), **which}))
            self.reply(200, {"skipped": str(s)})
        except ValueError as e:
            log.warning(json.dumps({"event": "skipped", "route": self.path, "reason": f"bad json: {e}"}))
            self.reply(200, {"skipped": "bad json"})
        except Exception as e:  # noqa: BLE001 (any API failure must be retried)
            log.error(json.dumps({"event": "failed", "route": self.path, "error": str(e)}))
            self.reply(500, {"error": str(e)})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("", port), Handler).serve_forever()
