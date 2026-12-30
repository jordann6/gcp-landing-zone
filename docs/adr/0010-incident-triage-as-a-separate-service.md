# ADR-0010: Incident triage as a separate read-only service

- **Status:** accepted
- **Date:** 2026-12-29

## Context

One fault can open several ops alerts, each arriving on its own, and the first
question each time is what changed just before. Answering both means grouping
alerts and reading audit logs, and audit log entries carry text that whoever
made the change can influence.

The incident handler holds `resourcemanager.projects.setIamPolicy` and Cloud
SQL failover ([ADR-0008](0008-event-remediation-and-self-heal-in-the-handler.md)).
Whatever parses that text should hold neither. A fix must also not wait on, or
fail because of, the code that explains the fault.

## Decision

Add a second private Cloud Run service, `incident-triage`, from the same image
as `incident-handler`, with its own identity `sa-incident-triage` and its own
push subscription on the `ops-alerts` topic. It groups related alerts into one
incident in Firestore and lists recent changes from Admin Activity audit logs
as "suspects", never "cause". It cannot change infrastructure. `handler.py` is
unchanged, so a triage failure cannot block a fix.

ADR-0008 rejected a separate remediation service because it would duplicate
the handler. Here the separate identity is the reason for the service. The
process that parses untrusted log text must not hold `setIamPolicy` or
failover permissions.

**Dependencies.** In the map edge depends on web, and web on the GKE nodes. web does not
reach Cloud SQL. It is a stock nginx image, its pods carry no `tier: app`
label, and the namespace's default-deny NetworkPolicy gives them no path to the
database. Cloud SQL and orders-api are each their own group. The likely first
service to fail is chosen from this map, not from arrival order, because the
alerts wait different lengths of time before opening (edge 60s, SQL instance
down 180s, node not ready 300s).

**Grouping.** An alert joins an incident if it is related in the map and
started within 5 minutes of the incident's other alerts, capped at 30 minutes
end to end. Start times are compared, not arrival times, and an alert that falls
between two incidents merges them, so delivery order matters only at the cap. A Firestore transaction makes duplicate and simultaneous
deliveries safe. An alert from an unmapped policy gets its own incident. Every
alert is recorded, and a more severe one
notifies again. Severity counts open alerts only, so a new critical alert still
notifies after an earlier critical one has closed.

**Suspects.** The lookup runs from 45 minutes before the first alert to the newest
one, marks changes made after the first alert, and returns at most 5 entries, and the window searched is always shown. If the lookup fails,
the incident says so and the alert still goes through. Log sinks deliver with
some lag, so a very recent change can be missing. The view holds Admin Activity
only, so changes Google makes itself (System Event logs) do not appear.

**Perimeter.** The service, the Firestore database and the `org-audit` log
bucket are all in the logging project, outside the perimeter, and neither
Logging nor Firestore is in `restricted_services`, so no ingress rule is
needed. This comes from the docs and the code and is not proven live.

## Alternatives rejected

| Option | Why not |
| ------ | ------- |
| A route in the existing handler | The simplest option, but it shares the identity that acts |
| The handler calls a lookup service directly | An internal-only Cloud Run service is not reachable from another Cloud Run service without routing through a VPC, and it puts triage in the path of the fix |
| The handler impersonates a read-only account for the lookup | The acting process still parses the text and can use both identities |
| `roles/logging.viewer` on the organization or on each project | Opens every log there, Data Access included. The service reads one Admin Activity view on the central `org-audit` bucket. That view still spans the organization, and the service narrows its query to this environment's projects |

## Consequences

- A second service, identity and subscription to deploy and tear down. It is
  off by default (`enable_triage` in `incident/`, `enable_triage_routing` in
  `observability/`).
- With `one_email_per_incident` in `observability/`, a log-match alert emails each
  incident when it opens, with the likely first service and the top three
  suspects. It emails again only if the incident gets more severe or a critical
  alert opens on another service, often the real cause: a node alert opens minutes
  after the edge alert. So an edge outage caused by a node is two emails. Other
  later alerts are only in the log, even if they change the likely first service.
  These emails do not say when an incident ends. The per-alert emails for the grouped policies stop. Off
  by default, and not proven live.
- Triage is then the only path to a person for those alerts. `lz-ops-triage-stalled`
  emails when an alert has waited more than 2 minutes for it, which with metric
  lag means 3 to 6 minutes, and repeats hourly. `lz-ops-triage-gap` emails when it
  skips a message it cannot read or loses its subscription. Not covered: Monitoring
  failing to publish, and a log entry or its alert policy failing after triage has
  accepted the message.
- An alert that Monitoring reopens stays in its incident. If that had recovered,
  it counts as a new episode and is emailed again, and the search for changes runs
  up to the reopening. The Pub/Sub publish time puts opens and closes in order.
- Google allows 2 new log-match alerts a minute and 20 emails a day per policy, and
  drops the rest. Critical and warning incidents have a policy each, and
  `lz-ops-incident-emails`, which has no such limit, says when some may be missing.
- The service writes incident records, so its identity is read-only toward
  infrastructure, not strictly read-only.
- If a worker dies between claiming a notice and writing it, that notice waits
  for the lease (90 seconds) and the Pub/Sub retry. The existing emails do not.
- The Firestore free quota covers one database per project (50,000 reads,
  20,000 writes and 20,000 deletes per day, 1 GiB). TTL deletes are not free,
  so records are not expired automatically and go with the session teardown.
- The orders-api SLO alerts are in the map but not wired to the topic. Their
  policies are in the app project, inside the perimeter, and publishing to the
  topic from there is unverified.
- Revisit when the dependency map stops matching the workload, for example if
  web starts calling the database, or when incidents need to outlive a session.
