"""Incident triage: group related alerts into one incident and list what changed.

A second private Cloud Run service on the same ops-alerts topic as handler.py,
with its own identity. It reads one audit log view and writes incident records
in Firestore. It cannot change infrastructure, and handler.py does not wait for
it, so a failure here never delays a fix (ADR-0010).

  POST /ops  a Cloud Monitoring alert, as a Pub/Sub push.
             1. record the alert and join it to an incident (one transaction)
             2. look up recent changes
             3. save the suspects, decide whether to notify
             4. ask Gemini for a short summary, if an email is due and it is on
             5. write the notice, then mark the alert done

Pub/Sub delivers at least once, in any order, and in parallel. Each alert has
one document, keyed by its Monitoring incident id. The first delivery takes a
lease on it; a duplicate that arrives while the lease is held is refused, so
Pub/Sub retries it later, and one that arrives after the work is done is
acknowledged. If the worker fails it gives the lease back, and if it dies the
lease runs out; either way a retry finishes the job. A notice can therefore
repeat (same notice_id) or come late, but not vanish.

Notices are structured log records: incident_opened, incident_escalated (a more
severe alert joined) and incident_updated (recorded, nobody is paged).
"""

import hashlib
import json
import logging
import os
import threading
import time
from http.server import ThreadingHTTPServer

import google.auth
from google.auth.transport.requests import AuthorizedSession

import changes
import servicemap
import store
import summary
from changes import EMAIL_SUSPECTS, clean, iso, obj
from handler import SCOPES, Handler, Skip, decode

log = logging.getLogger("triage")

# Longer than the service timeout. A worker that somehow outlives it can only
# cause a repeated notice.
LEASE_SECONDS = 90
# Pub/Sub keeps an undelivered alert for a day. Remember incidents a bit longer
# so a late alert still finds the one it belongs to.
BOARD_SECONDS = 25 * 3600
BOARD_MAX = 500
# A Firestore document holds 1 MiB and a log entry about 256 KiB. A full incident
# takes no more alerts (the next one opens another), and a notice lists the
# newest alerts and gives the total.
INCIDENT_MAX = 500
NOTICE_ALERTS = 50
# What one email shows. A label extracted from a log entry holds 1024 characters.
EMAIL_CHARS = 900
# Seconds. The service has 60, counted from the start of the request. The summary
# must be done by 40, is skipped with under 3 left, and gets 5 more to be saved,
# which leaves room to write the notice.
SUMMARY_DONE_BY, SUMMARY_MIN, SUMMARY_SAVE = 40, 3, 5


class Busy(Exception):
    """Another delivery of this alert is being worked on. Retry later."""


def config():
    return {
        "env": os.environ.get("TRIAGE_ENV", ""),
        "project": os.environ.get("FIRESTORE_PROJECT", ""),
        "database": os.environ.get("FIRESTORE_DATABASE", "(default)"),
        "view": os.environ.get("AUDIT_LOG_VIEW", ""),
        "projects": [x for x in os.environ.get("TRIAGE_PROJECTS", "").split(",") if x],
        "lookback_min": int(os.environ.get("LOOKBACK_MINUTES", "45")),
        "window_s": int(os.environ.get("GROUP_WINDOW_SECONDS", "300")),
        "max_s": int(os.environ.get("GROUP_MAX_SECONDS", "1800")),
        "model": os.environ.get("GEMINI_MODEL", ""),  # empty: no summaries
    }


_local = threading.local()


def call(method, url, timeout=10, **kw):
    """One Google API call. Sessions are per thread; the timeout is short so a
    slow lookup cannot use up the request."""
    if not hasattr(_local, "session"):
        creds, _ = google.auth.default(scopes=SCOPES)
        _local.session = AuthorizedSession(creds)
    r = _local.session.request(method, url, timeout=timeout, **kw)
    if r.status_code == 409:  # ABORTED (lost a race) or ALREADY_EXISTS (same thing)
        raise store.Conflict(url)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {url.split('?')[0]} -> {r.status_code} {r.text[:300]}")
    return r.json() if r.text else {}


# ---- the alert ----------------------------------------------------------------


def parse(payload, smap, now, message_id=""):
    inc = obj(obj(payload).get("incident"))
    if not inc:
        raise Skip("the message holds no Monitoring incident")
    # Without an id it cannot be matched to its close, but it is still an alert.
    iid = str(inc.get("incident_id") or f"message-{message_id or 'unknown'}")
    labels = obj(obj(inc.get("resource")).get("labels"))
    policy = clean(inc.get("policy_name")) or "unnamed"
    service, severity = smap.locate(policy, labels)
    try:
        started = float(inc.get("started_at"))
    except (TypeError, ValueError):
        started = now
    if not now - BOARD_SECONDS <= started <= now + 60:
        started = now  # missing or absurd: use the arrival time
    closed = inc.get("state") == "closed"
    return {
        "key": hashlib.sha256(iid.encode("utf-8", "replace")).hexdigest()[:32],
        "id": clean(iid),
        "policy": policy,
        "service": service,
        "severity": severity,
        "started_at": started,
        "summary": clean(inc.get("summary")),
        "state": "closed" if closed else "open",
        # When Monitoring sent it. A reopened alert keeps its id and start time.
        "sent": payload.get("_published") or (now if closed else started),
    }


# ---- step 1: record and group -------------------------------------------------


def joinable(cfg, smap, row, alert):
    """Related, within the window of the incident, and not past its cap.
    Compared by alert start time, so the order of delivery does not matter."""
    t = alert["started_at"]
    return (
        any(smap.related(alert["service"], s) for s in row["services"])
        and row["first_at"] - cfg["window_s"] <= t <= row["last_at"] + cfg["window_s"]
        and max(row["last_at"], t) - min(row["first_at"], t) <= cfg["max_s"]
        and row["count"] < INCIDENT_MAX
    )


def current(incident):
    """The alerts that describe the failure happening now: everything since the
    incident was last fully clear, plus anything still open."""
    return [a for a in incident["alerts"] if a["episode"] == incident["episode"] or a["state"] == "open"]


def open_severity(incident):
    """The worst severity still open, or None."""
    return max((a["severity"] for a in incident["alerts"] if a["state"] == "open"), key=servicemap.rank, default=None)


def refresh(incident, smap):
    """Recompute everything derived from the alert list."""
    alerts, now = incident["alerts"], current(incident)
    started = {}
    for a in now:
        started[a["service"]] = min(a["started_at"], started.get(a["service"], a["started_at"]))
    incident["alerting_services"] = sorted(started)
    incident["services"] = sorted({a["service"] for a in alerts})
    incident["first_at"] = min(a["started_at"] for a in alerts)
    incident["last_at"] = max(a["started_at"] for a in alerts)
    incident["severity"] = open_severity(incident) or max((a["severity"] for a in now), key=servicemap.rank)
    incident["likely_first_service"] = smap.likely_first(started)
    incident["status"] = "open" if open_severity(incident) else "resolved"


def follow(txn, incident_id):
    """The incident, after any merges."""
    incident = txn.get(f"incidents/{incident_id}")
    while incident.get("merged_into"):
        incident = txn.get(f"incidents/{incident['merged_into']}")
    return incident


def merge(txn, cfg, board, matches):
    """An alert can fall between two incidents and belong to both. Fold them into
    the older one, up to the time cap, and leave a pointer in the other."""
    keep, *others = sorted(matches, key=lambda r: r["first_at"])
    incident = follow(txn, keep["id"])
    for row in others:
        first, last = min(keep["first_at"], row["first_at"]), max(keep["last_at"], row["last_at"])
        if last - first > cfg["max_s"] or keep["count"] + row["count"] >= INCIDENT_MAX:
            continue
        gone = follow(txn, row["id"])
        incident["alerts"] += gone["alerts"]
        incident["episode"] = max(incident["episode"], gone["episode"])
        told = [s for s in (incident["notified_severity"], gone["notified_severity"]) if s]
        incident["notified_severity"] = max(told, key=servicemap.rank, default=None)
        incident["told"] = sorted({*incident["told"], *gone["told"]})
        incident["merged"] = [*incident["merged"], gone["id"]]
        txn.set(f"incidents/{gone['id']}", {**gone, "merged_into": incident["id"], "status": "merged"})
        board.remove(row)
        keep.update(first_at=first, last_at=last, count=keep["count"] + row["count"])
    return keep, incident


def record(txn, cfg, smap, alert, now):
    """Returns the incident, or None when this alert is already done."""
    apath = f"alerts/{alert['key']}"
    bpath = f"boards/{cfg['env']}"
    seen = txn.get(apath)
    known = bool(seen and seen.get("incident"))
    # Sent after the last open we know of: it closed and opened again, even if
    # that close has not arrived yet, or a later one already has.
    again = known and alert["sent"] > seen["sent"]
    if known and seen.get("done") and not again:
        return None
    if seen and seen.get("lease_until", 0) > now:
        raise Busy(f"alert {alert['id']} is being processed")
    lease = {"lease_until": now + LEASE_SECONDS}
    if again:
        return reopen(txn, smap, alert, seen, lease)
    if known:  # a worker died part way: resume
        txn.set(apath, {**seen, **lease})
        return follow(txn, seen["incident"])

    # The close can overtake the open. Keep the alert, already closed.
    alert = {**alert, "state": "closed" if seen and alert["sent"] <= seen["closed_at"] else "open"}
    # Every alert in the environment reads and writes the one board document, so
    # two simultaneous alerts cannot both decide to open an incident.
    board = [r for r in (txn.get(bpath) or {}).get("rows", []) if r["last_at"] > now - BOARD_SECONDS]
    matches = [r for r in board if joinable(cfg, smap, r, alert)]
    entry = {k: alert[k] for k in ("id", "key", "policy", "service", "severity", "started_at", "summary", "state")}
    if matches:
        row, incident = merge(txn, cfg, board, matches)
        if not open_severity(incident):
            incident["episode"] += 1  # it had recovered and broke again
        incident["alerts"].append({**entry, "episode": incident["episode"]})
    else:
        name = alert["service"].split(":")[0]
        incident = {
            "id": f"{cfg['env']}-{name}-{alert['key'][:10]}",
            "env": cfg["env"],
            "opened_at": now,
            "alerts": [{**entry, "episode": 0}],
            "episode": 0,
            "merged": [],
            "changes": None,
            "notified_severity": None,
            "told": [],
        }
        row = {"id": incident["id"]}
        board.append(row)
    refresh(incident, smap)
    row.update({k: incident[k] for k in ("services", "first_at", "last_at")}, count=len(incident["alerts"]))
    board = sorted(board, key=lambda r: r["last_at"])[-BOARD_MAX:]
    txn.set(bpath, {"rows": board})
    txn.set(f"incidents/{incident['id']}", incident)
    txn.set(apath, {**alert, **lease, "incident": incident["id"], "done": False, "notice": None})
    return incident


def reopen(txn, smap, alert, seen, lease):
    """The same alert is failing again. It stays in its incident. If that had
    recovered, this is a new episode, and people hear about it again."""
    incident = follow(txn, seen["incident"])
    if not open_severity(incident):
        incident["episode"] += 1
    state = "closed" if alert["sent"] <= seen.get("closed_at", 0) else "open"
    for a in incident["alerts"]:
        if a["key"] == alert["key"]:
            a.update(state=state, episode=incident["episode"], reopened_at=alert["sent"])
    refresh(incident, smap)
    txn.set(f"incidents/{incident['id']}", incident)
    txn.set(f"alerts/{alert['key']}", {**seen, **lease, "state": state, "sent": alert["sent"], "done": False, "notice": None, "summary_saved": None})
    return incident


def close(txn, smap, alert):
    """Mark the alert closed. The incident resolves when all of them are."""
    apath = f"alerts/{alert['key']}"
    seen = txn.get(apath)
    known = bool(seen and seen.get("incident"))
    if known and alert["sent"] < seen["sent"]:
        return {"action": "late_close", "alert": alert["id"]}  # it has reopened since
    closed_at = max(alert["sent"], (seen or {}).get("closed_at", 0))
    if not known:
        txn.set(apath, {**(seen or alert), "state": "closed", "closed_at": closed_at})
        return {"action": "closed_before_open", **{k: alert[k] for k in ("id", "policy", "service", "severity", "summary")}}
    incident = follow(txn, seen["incident"])
    for a in incident["alerts"]:
        if a["key"] == alert["key"]:
            a["state"] = "closed"
    refresh(incident, smap)
    lower_notified(incident)
    txn.set(apath, {**seen, "state": "closed", "closed_at": closed_at})
    txn.set(f"incidents/{incident['id']}", incident)
    return {"action": "alert_closed", "alert": alert["id"], "incident": incident["id"], "status": incident["status"]}


# ---- step 3: suspects and the decision to notify ------------------------------


def lower_notified(incident):
    """People were told about a severity. Once the alerts at that level close,
    the next one at that level is news again."""
    now, told = open_severity(incident), incident["notified_severity"]
    if not now:
        incident["notified_severity"], incident["told"] = None, []
    elif told and servicemap.rank(now) < servicemap.rank(told):
        incident["notified_severity"] = now


def keep_best(old, found):
    """Lookups for one incident can finish out of order. A slower one that knew
    fewer alerts must not replace a better one, and a failure must not erase a
    good list from the same outage."""
    if not old or old["status"] != "ok" or old["episode"] < found["episode"]:
        return found
    if found["status"] != "ok":
        return {**old, "last_error": found["error"], "last_error_at": found["looked_up_at"]}
    return found if (found["episode"], found["alerts_known"]) >= (old["episode"], old["alerts_known"]) else {k: v for k, v in old.items() if not k.startswith("last_error")}


def settle(txn, alert, incident_id, found):
    apath = f"alerts/{alert['key']}"
    seen, incident = txn.get(apath), follow(txn, incident_id)
    incident["changes"] = keep_best(incident["changes"], found)
    if not seen.get("notice"):
        told = incident["notified_severity"]
        if told is None:
            seen["notice"] = "incident_opened"
        elif servicemap.rank(incident["severity"]) > servicemap.rank(told):
            seen["notice"] = "incident_escalated"
        elif alert["severity"] == "critical" and alert["service"] not in incident["told"]:
            # Often the cause: a node alert opens minutes after the edge alert.
            seen["notice"] = "incident_spread"
        else:
            seen["notice"] = "incident_updated"
        if seen["notice"] != "incident_updated":
            incident["told"] = sorted({*incident["told"], *(a["service"] for a in current(incident) if a["severity"] == "critical")})
        if told is None or servicemap.rank(incident["severity"]) > servicemap.rank(told):
            incident["notified_severity"] = incident["severity"]
        lower_notified(incident)
    txn.set(apath, seen)
    txn.set(f"incidents/{incident['id']}", incident)
    return seen["notice"], incident, seen.get("summary_saved")


def email(incident, alert, listed, said, ai):
    """The notice as short flat strings, because an alert policy can only extract
    single fields. The text is already reduced to plain characters (changes.clean),
    without the brackets and backticks a Markdown link or code span needs."""

    def cut(text):
        return text if len(text) <= EMAIL_CHARS else text[: EMAIL_CHARS - 3] + "..."

    names = sorted({f"{a['policy']} ({a['state']})" for a in listed})
    out = {
        "incident": incident["id"],
        "level": incident["severity"],
        # Google sends equal labels once. This tells a reopened alert's email apart.
        "sent": iso(alert["sent"]),
        "first": incident["likely_first_service"],
        "alerts": cut(f"{len(incident['alerts'])}: {', '.join(names)}"),
        "searched": cut(said),
        "ai": cut(summary.line(ai)),
    }
    found = incident["changes"]["suspects"]
    for i in range(EMAIL_SUSPECTS):
        s = found[i] if i < len(found) else None
        order = "after the first alert" if s and s["after_first_alert"] else f"{s['minutes_before_next_alert']} min before the next alert" if s else ""
        out[f"suspect_{i + 1}"] = (
            cut(f"{s['at']}, {order}: {s['method']} on {s['resource']} by {s['who']}" + (" (failed)" if s["failed"] else "") + f". {s['link']}")
            if s
            else "none"
        )
    return out


def notice(kind, incident, alert, ai):
    ch = incident["changes"]
    w = ch["window"]
    if ch["status"] == "ok":
        n, total = len(ch["suspects"]), ch["changes_found"]
        said = f"{n} of {total} change(s) listed as suspects, {w['from']} to {w['to']}" if n else f"no changes found from {w['from']} to {w['to']}"
    else:
        said = f"change lookup FAILED for {w['from']} to {w['to']}, so suspects are unknown"
    if ch.get("last_error"):
        said += "; the latest lookup failed and these come from an earlier one"
    if ch.get("truncated"):
        said += "; the search did not cover the whole window, so older changes may be missing"
    listed = sorted(incident["alerts"], key=lambda a: a["started_at"])[-NOTICE_ALERTS:]
    return {
        "event": kind,
        # Cloud Run reads the log level from this field, not from Python's.
        "severity": "WARNING" if kind == "incident_updated" else "ERROR",
        "notice_id": f"{incident['id']}/{alert['key'][:10]}",
        "message": f"{incident['id']} ({incident['severity']}): {len(incident['alerts'])} alert(s), likely first service to fail: {incident['likely_first_service']}; {said}",
        "incident": incident["id"],
        "env": incident["env"],
        "incident_severity": incident["severity"],
        "status": incident["status"],
        "likely_first_service": incident["likely_first_service"],
        "alerting_services": incident["alerting_services"],
        "merged": incident["merged"],
        "alert_count": len(incident["alerts"]),
        "alerts": [{**{k: a[k] for k in ("id", "policy", "service", "severity", "state", "summary")}, "started_at": iso(a["started_at"])} for a in listed],
        "changes": ch,
        "ai": ai,
        "email": email(incident, alert, listed, said, ai),
    }


def ops(cfg, payload, smap, db, api=call, now=None, message_id=""):
    began = time.monotonic()
    now = time.time() if now is None else now
    alert = parse(payload, smap, now, message_id)
    if alert["state"] == "closed":
        out = db.transact(lambda t: close(t, smap, alert))
        # Normally the open follows. If it never does, this line is the record.
        early = out["action"] == "closed_before_open"
        log.warning(json.dumps({**out, "event": out["action"], "severity": "WARNING" if early else "INFO", **({"alert_severity": alert["severity"]} if early else {})}))
        return out

    incident = db.transact(lambda t: record(t, cfg, smap, alert, now))
    if incident is None:
        return {"action": "duplicate", "alert": alert["id"]}
    try:
        return work(cfg, smap, db, api, now, alert, incident, began)
    except Exception:
        release(db, alert, now + LEASE_SECONDS)
        raise


def release(db, alert, lease_until):
    """Give the lease back so the retry need not wait for it. Best effort, and
    only our own lease: a later worker may hold the alert by now."""

    def undo(t):
        path = f"alerts/{alert['key']}"
        seen = t.get(path)
        if seen and seen.get("lease_until") == lease_until:
            t.set(path, {**seen, "lease_until": 0})

    try:
        db.transact(undo)
    except Exception:  # noqa: BLE001 (the lease runs out by itself)
        pass


def explain(cfg, db, api, alert, incident, saved, began):
    """The summary. Never raises and never runs past its share of the request,
    because the email is written after it. A retry repeats the saved words, since
    Google drops a repeated email only if every field is equal, but only while
    the facts are the same (summary.basis)."""
    model = cfg.get("model")
    if not model:
        return {"status": "off"}
    try:
        basis = summary.basis(incident)
        if saved and saved["basis"] == basis:
            return saved["ai"]
        left = SUMMARY_DONE_BY - (time.monotonic() - began)
        if left < SUMMARY_MIN:
            return {"status": "failed", "error": "no time left for it", "model": model, "ms": 0}
        ai = summary.summarize(api, cfg["project"], model, incident, min(left, summary.TIMEOUT))
    except Exception as e:  # noqa: BLE001 (the email must go out whatever broke)
        return {"status": "failed", "error": clean(str(e), 200) or type(e).__name__, "model": model, "ms": 0}

    def keep(t):
        path = f"alerts/{alert['key']}"
        t.set(path, {**t.get(path), "summary_saved": {"basis": basis, "ai": ai}})

    try:
        summary.within(SUMMARY_SAVE, lambda: db.transact(keep))
    except Exception as e:  # noqa: BLE001 (unsaved, a retry would only ask again)
        log.warning(json.dumps({"event": "summary_not_saved", "severity": "WARNING", "incident": incident["id"], "error": clean(str(e), 200)}))
    return ai


def work(cfg, smap, db, api, now, alert, incident, began):
    incident_id, active = incident["id"], current(incident)
    found = changes.lookup(api, cfg["view"], cfg["projects"], smap, incident["alerting_services"], [a.get("reopened_at", a["started_at"]) for a in active], cfg["lookback_min"], now)
    found.update(episode=incident["episode"], alerts_known=len(incident["alerts"]))
    kind, incident, saved = db.transact(lambda t: settle(t, alert, incident_id, found))
    ai = explain(cfg, db, api, alert, incident, saved, began) if kind != "incident_updated" else {"status": "off"}
    out = notice(kind, incident, alert, ai)
    (log.warning if kind == "incident_updated" else log.error)(json.dumps(out))

    def finish(t):
        path = f"alerts/{alert['key']}"
        seen = t.get(path)
        # Only our own lease: a later worker may be handling a reopened alert.
        if seen.get("lease_until") == now + LEASE_SECONDS:
            t.set(path, {**seen, "done": True, "lease_until": 0})

    db.transact(finish)
    return {"action": kind, "alert": alert["id"], "incident": incident["id"]}


# ---- HTTP ---------------------------------------------------------------------


class TriageHandler(Handler):
    smap = None
    db = None

    def do_POST(self):  # noqa: N802
        if self.path != "/ops":
            return self.reply(404, {"error": "no such route"})
        payload, mid = None, ""
        try:
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("content-length", "0"))) or b"{}")
                payload = decode(body)
                mid = clean(str(body["message"].get("messageId", "")))
            except ValueError as e:
                raise Skip(f"bad json: {e}")
            self.reply(200, ops(config(), payload, self.smap, self.db, message_id=mid))
        except Skip as e:
            log.warning(json.dumps({"event": "skipped", "severity": "WARNING", "route": self.path, "reason": clean(str(e), 300)}))
            self.reply(200, {"skipped": clean(str(e), 300)})
        except Busy as e:
            self.reply(503, {"retry": str(e)})
        except Exception as e:  # noqa: BLE001 (retried by Pub/Sub, the alert is not lost)
            log.error(json.dumps({"event": "triage_failed", "severity": "ERROR", "route": self.path, "message_id": mid, "policy": clean(obj(obj(payload).get("incident")).get("policy_name")), "error": clean(str(e), 300)}))
            self.reply(500, {"error": "triage failed"})


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = config()
    if not cfg["env"] or not cfg["project"]:
        raise SystemExit("TRIAGE_ENV and FIRESTORE_PROJECT are required")
    TriageHandler.smap = servicemap.load()
    TriageHandler.db = store.Store(call, cfg["project"], cfg["database"])
    ThreadingHTTPServer(("", int(os.environ.get("PORT", "8080"))), TriageHandler).serve_forever()
