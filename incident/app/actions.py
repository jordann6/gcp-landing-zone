"""Action levels: may this action run now, does it need a person, or neither.

The rules are in actions.yaml. The state is in a Firestore database of its own,
which incident-triage cannot reach: triage reads text an attacker can write, so
it must not be able to touch an approval.

  incidents/{hash}   one Monitoring incident: what was done about it, closed or not
  actions/{name}     when the action last ran, and its open approval request
  requests/{id}      the exact change a person is asked to approve
  decisions/{id}     written by that person with their own login, never by this code

Every decision is one transaction, so two deliveries cannot both act.
"""

import datetime
import hashlib
import re

import yaml

LEVELS = ("auto", "approve", "suggest")
HOUR = 3600
# Longer than the service timeout (580s). A request cut off there may still be
# finishing, but the change itself is sent right after the claim.
LEASE_SECONDS = 600
ID_RE = re.compile(r"[a-z]{2,20}-[0-9a-f]{8}")


class Busy(Exception):
    """Another delivery is working on this. Retry later."""


class Refused(Exception):
    """The request cannot run. Final, so it is acknowledged."""


def load(path):
    with open(path) as f:
        return check(yaml.safe_load(f))


def check(doc):
    for name, r in doc["actions"].items():
        if r.get("level") not in LEVELS:
            raise ValueError(f"{name}: unknown level {r.get('level')!r}")
        if r.get("security"):
            if r["level"] != "auto" or r.keys() - {"level", "security"}:
                raise ValueError(f"{name}: a security action is auto, with no limits")
        elif r["level"] != "suggest" and not r.get("gap_minutes", 0) > 0:
            raise ValueError(f"{name}: needs gap_minutes")
        elif r["level"] == "auto" and not r.get("max_per_hour", 0) > 0:
            raise ValueError(f"{name}: an auto action needs max_per_hour")
    if not doc["approval_minutes"] > 0:
        raise ValueError("approval_minutes must be positive")
    return doc


def iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def incident_path(incident):
    return "incidents/" + hashlib.sha256(incident.encode()).hexdigest()[:32]


class Gate:
    def __init__(self, db, rules, now):
        self.db, self.rules, self.now = db, rules, now

    # ---- an alert opens or closes ------------------------------------------------

    def decide(self, action, incident, what, new_id, opened=0, why="", published=None):
        """What to do about one alert: {"decision": run | wait | duplicate |
        closed | cooldown, ...}. "run" is a claim, so finish() must follow.
        `published` is when the message was sent, not when it arrived."""
        rule, now = self.rules["actions"][action], self.now
        sent = now if published is None else published

        def fn(t):
            inc_path, act_path = incident_path(incident), f"actions/{action}"
            inc = {"id": incident, "state": "new", "closed": False, "closed_at": 0, "since": 0, **(t.get(inc_path) or {})}
            if inc["closed"]:
                if sent <= inc["closed_at"]:
                    return {"decision": "closed"}
                # Sent after the close: Monitoring reopened it under the same id.
                inc = {**inc, "closed": False, "state": "new", "since": now}
            inc["open_at"] = sent
            if inc["state"] == "done":
                return {"decision": "duplicate"}
            if inc["state"] == "acting" and inc["until"] > now:
                raise Busy(f"{action} is already running for this alert")
            if inc["state"] == "waiting":
                req = self.request(t, inc["request"])
                if req and req["state"] == "pending" and req["expires"] > now:
                    return {"decision": "wait", "request": req}
                if req and req["state"] not in ("pending", "expired", "void"):
                    return {"decision": "duplicate"}
                # Nothing came of that request and the alert is back: ask again.

            act = self.action(t, action)
            wait = self.gap_left(action, act["history"], {incident: inc["since"]})
            if wait > 0:
                return {"decision": "cooldown", "seconds": wait}

            recent = [h for h in act["history"] if h["at"] > now - HOUR]
            if rule["level"] == "auto" and len(recent) < rule["max_per_hour"]:
                t.set(act_path, {**act, "history": self.add(act, incident)})
                t.set(inc_path, {**inc, "state": "acting", "until": now + LEASE_SECONDS})
                return {"decision": "run"}

            old = self.request(t, act["pending"])
            minutes = self.rules["approval_minutes"] * 60
            if old and old["state"] == "pending" and old["expires"] > now and old["what"] == what:
                req = {**old, "incidents": sorted({*old["incidents"], incident})}
                if old["expires"] - now < minutes / 2:
                    # Too little time left for an alert that has only just opened.
                    req = {**req, "expires": now + minutes, "notified": False}
                t.set(f"requests/{req['id']}", req)
                t.set(inc_path, {**inc, "state": "waiting", "request": req["id"]})
            else:
                reason = f"tried {len(recent)} times in the last hour" if rule["level"] == "auto" else "always needs approval"
                reason += f". {why}" if why else ""
                t.set(inc_path, inc)  # ask() reads it back, and must not see it closed
                req = self.ask(t, act, old, action, what, reason, {incident}, new_id, opened)
            return {"decision": "wait", "request": req}

        return self.db.transact(fn)

    def ask(self, t, act, old, action, what, reason, incidents, new_id, opened):
        """Write a new request. It takes over the alerts of the one it replaces,
        so none of them is left waiting on an answer that cannot come. `opened`
        is when the alert opened, for a plan that depends on what came before it."""
        if old and old["state"] in ("pending", "expired", "void"):
            incidents = incidents | set(old["incidents"])
            state = "expired" if old["expires"] <= self.now else "void"
            t.set(f"requests/{old['id']}", {**old, "state": state, "incidents": [], "result": f"replaced. New request: {new_id}"})
        req = {
            "id": new_id,
            "action": action,
            "what": what,
            "reason": reason,
            "state": "pending",
            "result": "",
            "incidents": sorted(incidents),
            "opened": opened,
            "created": self.now,
            "expires": self.now + self.rules["approval_minutes"] * 60,
            "notified": False,
        }
        t.set(f"requests/{new_id}", req)
        t.set(f"actions/{action}", {**act, "pending": new_id})
        for i in incidents:
            t.set(incident_path(i), {"id": i, "closed": False, **(t.get(incident_path(i)) or {}), "state": "waiting", "request": new_id})
        return req

    def renew(self, request_id, what, reason, new_id):
        """Ask again for a request that expired or no longer fits."""

        def fn(t):
            old = self.request(t, request_id)
            act = self.action(t, old["action"])
            if not old["incidents"]:
                return "things changed, and no alert is waiting on this request"
            if old["state"] not in ("pending", "expired") or act["pending"] != request_id:
                return f"request is already {old['state']}: {old['result']}"
            return self.ask(t, act, old, old["action"], what, reason, set(), new_id, old["opened"])

        return self.answer(fn)

    # ---- documents -----------------------------------------------------------------
    #
    # An approver can create documents, so the shape of one is checked, not assumed.

    @staticmethod
    def request(t, request_id):
        """The request, or None when it is missing or malformed."""
        if not isinstance(request_id, str) or not ID_RE.fullmatch(request_id):
            return None
        r = {"result": "", "reason": "", "started": 0, "opened": 0, "notified": False, **(t.get(f"requests/{request_id}") or {})}
        text = all(isinstance(r.get(k), str) for k in ("id", "action", "what", "state", "result", "reason"))
        times = all(type(r.get(k)) is int for k in ("expires", "started", "opened"))
        alerts = isinstance(r.get("incidents"), list) and all(isinstance(i, str) for i in r["incidents"])
        return r if text and times and alerts and r["id"] == request_id else None

    @staticmethod
    def action(t, name):
        d = t.get(f"actions/{name}") or {}
        runs = d.get("history") if isinstance(d.get("history"), list) else []
        runs = [h for h in runs if isinstance(h, dict) and type(h.get("at")) is int and isinstance(h.get("incident"), str)]
        return {"history": runs, "pending": d.get("pending") if isinstance(d.get("pending"), str) else ""}

    def answer(self, fn):
        """Run fn in a transaction. A string from it is a refusal."""
        got = self.db.transact(fn)
        if isinstance(got, str):
            raise Refused(got)
        return got

    def seen(self, incident, published):
        """Was this alert already dealt with, asked about, or closed?"""
        inc = self.db.transact(lambda t: t.get(incident_path(incident))) or {}
        if inc.get("closed"):
            return published <= inc.get("closed_at", 0)
        return inc.get("state") in ("waiting", "acting", "done")

    def finish(self, incident, ok):
        """After "run". A failure leaves the alert open to a retry."""

        def fn(t):
            path = incident_path(incident)
            t.set(path, {**t.get(path), "state": "done" if ok else "failed"})

        self.db.transact(fn)

    def notified(self, request_id):
        """Set only after the notice is logged, so a crash repeats it instead of losing it."""

        def fn(t):
            path = f"requests/{request_id}"
            t.set(path, {**t.get(path), "notified": True})

        self.db.transact(fn)

    def close(self, incident, published=None):
        """The alert cleared. Returns the request this cancelled, if any. Also
        recorded for an unknown alert: its open message may still be on the way."""

        def fn(t):
            path = incident_path(incident)
            inc = {"id": incident, "state": "new", "open_at": 0, **(t.get(path) or {})}
            sent = self.now if published is None else published
            if sent < inc["open_at"]:
                return None  # an old close, overtaken by the alert opening again
            t.set(path, {**inc, "closed": True, "closed_at": sent})
            req = self.request(t, inc.get("request")) if inc["state"] == "waiting" else None
            if not req or req["state"] not in ("pending", "expired"):
                return None
            left = [i for i in req["incidents"] if i != incident]
            if left:
                t.set(f"requests/{req['id']}", {**req, "incidents": left})
                return None
            t.set(f"requests/{req['id']}", {**req, "incidents": [], "state": "void", "result": "the alert closed first"})
            return req["id"]

        return self.db.transact(fn)

    # ---- a person approves -------------------------------------------------------

    def approved(self, request_id):
        """The request, if a person approved exactly it and it can still run. Also
        returned, for the caller to look at, when it is expired or unknown."""

        def fn(t):
            path = f"requests/{request_id}"
            req = self.request(t, request_id)
            if not req:
                return "no such request, or it is malformed"
            if req["state"] == "running":
                if req["started"] + LEASE_SECONDS > self.now:
                    raise Busy(f"{request_id} is already running")
                req = {**req, "state": "unknown", "result": "the worker stopped before reporting a result"}
                t.set(path, req)
                return req
            if req["state"] == "pending" and req["expires"] <= self.now:
                req = {**req, "state": "expired", "result": "not approved in time"}
                t.set(path, req)
            if req["state"] == "expired" and req["incidents"]:
                return req
            if req["state"] != "pending":
                return f"request is already {req['state']}: {req['result']}"
            said = t.get(f"decisions/{request_id}")
            if not said:
                return "nobody has approved this request"
            if said.get("answer") != "approve" or said.get("what") != req["what"]:
                return "the approval does not match the request"
            return req

        return self.answer(fn)

    def claim(self, request_id):
        """Take an approved request. From here it never runs again, whatever happens."""

        def fn(t):
            req = self.request(t, request_id)
            if req["state"] != "pending":
                return f"request is already {req['state']}: {req['result']}"
            if req["expires"] <= self.now:
                return "request expired"
            act = self.action(t, req["action"])
            # Failed tries for these same alerts are why it asked. They do not
            # hold it back. A run for another alert does, and the request stays.
            wait = self.gap_left(req["action"], act["history"], {i: (t.get(incident_path(i)) or {}).get("since", 0) for i in req["incidents"]})
            if wait > 0:
                return f"{req['action']} ran too recently. Approve again in {wait}s"
            t.set(f"requests/{request_id}", {**req, "state": "running", "started": self.now})
            t.set(f"actions/{req['action']}", {**act, "history": self.add(act, request_id), "pending": ""})
            return req

        self.answer(fn)

    def settle(self, request_id, state, result):
        """Record the outcome. A second delivery that finds the work already done
        must not write over the first one's answer, so void needs a request that
        never started, and any other outcome needs one that did."""

        def fn(t):
            path = f"requests/{request_id}"
            req = self.request(t, request_id)
            if req["state"] == ("pending" if state == "void" else "running"):
                t.set(path, {**req, "state": state, "result": result[:500]})

        self.db.transact(fn)

    # ---- limits --------------------------------------------------------------------

    def gap_left(self, action, history, own):
        """Seconds until the action may run. Tries for the alerts in `own` are
        skipped: a retry is not a second run. They still count per hour. `own`
        maps each alert to when it last reopened, as a run before that does count."""
        last = max((h["at"] for h in history if h["incident"] not in own or h["at"] < own[h["incident"]]), default=0)
        return max(0, last + self.rules["actions"][action]["gap_minutes"] * 60 - self.now)

    def add(self, act, incident):
        """Keep what any limit can still need: an hour, or the longest gap."""
        keep = max(HOUR, *(r.get("gap_minutes", 0) * 60 for r in self.rules["actions"].values()))
        return [h for h in act["history"] if h["at"] > self.now - keep] + [{"at": self.now, "incident": incident}]
