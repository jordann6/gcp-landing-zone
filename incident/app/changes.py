"""What changed before an alert. Read-only: one query on one audit log view.

Returns suspects, never a cause. Every string taken from a log entry is
untrusted: whoever made the change chose the resource name and sent the user
agent. Text is reduced to a plain character set and shortened before it goes
anywhere, and it only ever affects the order of this list. Nothing here, and
nothing that reads this list, picks an action.
"""

import datetime
import re

MAX_SUSPECTS = 5
# What one email shows, and so all that the summary may cite.
EMAIL_SUSPECTS = 3
PAGE_SIZE = 500
MAX_PAGES = 3
UTC = datetime.timezone.utc

RELEASE = re.compile(
    r"Services\.(CreateService|ReplaceService|UpdateService)$"
    r"|\.(deployments|statefulsets|daemonsets)\.(create|update|patch)$"
)
LINKS = {3: "touches an alerting service", 2: "touches a dependency", 1: "shared control", 0: "no known link"}


def clean(value, limit=160):
    """Printable ASCII identifiers only. Newlines, control and bidi characters,
    markup and link schemes do not survive."""
    if not isinstance(value, str):
        return ""
    text = re.sub(r"[^A-Za-z0-9 @._/:+,=()*#-]", "?", value[: limit * 4])
    text = re.sub(r"\s+", " ", re.sub(r":/{2,}", ":", text)).strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


def iso(ts):
    return datetime.datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value):
    # Audit log timestamps carry nanoseconds, which fromisoformat rejects.
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z$", value if isinstance(value, str) else "")
    if not m:
        return None
    try:
        base = datetime.datetime.fromisoformat(m[1]).replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None
    return base + float((m[2] or ".0")[:7])


def build_filter(start, end, projects):
    parts = [
        f'timestamp>="{iso(start)}"',
        f'timestamp<="{iso(end)}"',
        'logName:"cloudaudit.googleapis.com%2Factivity"',
        # Kubernetes controllers write constantly and are never a release.
        'NOT protoPayload.authenticationInfo.principalEmail:"system:"',
    ]
    if projects:
        ids = " OR ".join(f'"{p}"' for p in projects)
        # Keep folder and organization changes, which carry no project label.
        parts.append(f"(resource.labels.project_id=({ids}) OR NOT resource.labels.project_id:*)")
    return " AND ".join(parts)


def obj(value):
    return value if isinstance(value, dict) else {}


def to_change(entry):
    """One audit log entry as a plain record, or None if it is not usable."""
    entry = obj(entry)
    p = obj(entry.get("protoPayload"))
    at = parse_time(entry.get("timestamp"))
    if at is None or not p.get("methodName"):
        return None
    agent = obj(p.get("requestMetadata")).get("callerSuppliedUserAgent")
    method = clean(p.get("methodName"))
    return {
        "at": at,
        "who": clean(obj(p.get("authenticationInfo")).get("principalEmail")) or "unknown",
        "api": clean(p.get("serviceName")),
        "method": method,
        "resource": clean(p.get("resourceName"), 240),
        "kind": "release" if RELEASE.search(method) else "config",
        # The caller sets its own user agent, so this is a claim, not a fact.
        # It is shown and never ranked on.
        "claims_terraform": isinstance(agent, str) and "terraform" in agent.lower(),
        "failed": bool(obj(p.get("status")).get("code")),
        "operation": clean(obj(entry.get("operation")).get("id")),
    }


def collapse(changes):
    """One row per change. A long operation logs its start and its end, and a
    loop can write the same change hundreds of times; neither may push other
    suspects off the list. An operation keeps its start time and fails if any of
    its entries failed. Repeats keep the latest time."""
    ops, single, rows = {}, [], {}
    for c in sorted(changes, key=lambda c: c["at"]):
        first = ops.setdefault((c["api"], c["operation"]), c) if c["operation"] else c
        if first is c:
            single.append(c)
        else:
            first["failed"] = first["failed"] or c["failed"]
    for c in single:
        key = (c["who"], c["method"], c["resource"], c["failed"])
        prev = rows.get(key)
        rows[key] = {**c, "times": prev["times"] + 1 if prev else 1}
    return list(rows.values())


def suspects(entries, smap, services, start, end, alerts=None):
    """alerts: start times of the alerts in the incident. A change is judged by
    how soon the next alert followed it."""
    alerts = sorted(alerts or [end])
    changes = [c for c in map(to_change, entries) if c and start <= c["at"] <= end]
    out = []
    for c in collapse(changes):
        link = smap.relevance(c["api"], c["resource"], services)
        gap = next((a for a in alerts if a >= c["at"]), end) - c["at"]
        recency = 1 - gap / max(end - start, 1)  # 1 is right before an alert
        # Relevance leads, then a release over other edits, then recency. An
        # attempt that failed changed nothing, so it sinks below real changes.
        score = 10 * link + (3 if c["kind"] == "release" else 0) + 5 * recency - (40 if c["failed"] else 0)
        out.append((score, c["at"], {
            "at": iso(c["at"]),
            "minutes_before_next_alert": round(gap / 60, 1),
            # True: it cannot explain the first alert, only a later one.
            "after_first_alert": c["at"] > alerts[0],
            "who": c["who"],
            "kind": c["kind"],
            "method": c["method"],
            "resource": c["resource"],
            "link": LINKS[link],
            "claims_terraform": c["claims_terraform"],
            "failed": c["failed"],
            "times": c["times"],
        }))
    out.sort(key=lambda x: (-x[0], -x[1]))
    return [s for _, _, s in out[:MAX_SUSPECTS]], len(out)


def lookup(call, view, projects, smap, services, alerts, minutes, now):
    """From `minutes` before the first alert up to the newest one. Never raises:
    a failed lookup is a result that says so."""
    end = min(max(alerts), now)
    start = min(*alerts, now) - 60 * minutes
    result = {"window": {"from": iso(start), "to": iso(end), "lookback_minutes": minutes}, "looked_up_at": iso(now), "ranked_for": sorted(services), "suspects": []}
    try:
        if not view:
            raise RuntimeError("AUDIT_LOG_VIEW is not configured")
        entries, token = [], None
        for _ in range(MAX_PAGES):
            body = {"resourceNames": [view], "filter": build_filter(start, end, projects), "orderBy": "timestamp desc", "pageSize": PAGE_SIZE}
            if token:
                body["pageToken"] = token
            page = call("POST", "https://logging.googleapis.com/v2/entries:list", json=body)
            entries += page.get("entries") or []
            token = page.get("nextPageToken")
            if not token:
                break
        found, total = suspects(entries, smap, services, start, end, alerts)
        # A page token left over means part of the window went unread.
        return {**result, "status": "ok", "suspects": found, "changes_found": total, "truncated": bool(token)}
    except Exception as e:  # noqa: BLE001 (the alert must go through whatever broke)
        return {**result, "status": "failed", "error": clean(str(e), 200) or type(e).__name__}
