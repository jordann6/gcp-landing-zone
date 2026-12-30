# ADR-0012: Action levels, cooldowns and approvals

- **Status:** accepted
- **Date:** 2026-12-30

## Context

The handler had one switch, dry run. With it off, a node pool resize ran
unasked, and only the web self-heal had a cooldown. Pub/Sub delivers at least
once, so a repeated node alert could add a node each time, up to the cap. One
person operates this zone, by email and a terminal.

## Decision

`incident/app/actions.yaml` gives every action a level (`auto`, `approve` or
`suggest`) and limits. An action missing from it is only suggested.

| Action | Level | Least gap |
| ------ | ----- | --------- |
| Restart or scale web | auto, then approval after 3 runs in an hour | 10 min |
| Resize the node pool | approve | 30 min |
| Cloud SQL failover | approve | 60 min |
| Roll back a release ([ADR-0013](0013-release-rollback.md)) | approve | 30 min |
| Quarantine, open firewall, standing owner or editor | auto, no limits | none |

**Asking.** The handler plans the change from the live state, records it as a
request that lasts 30 minutes, and logs it. A log-match alert emails the ID.
Alerts for the same change join one request, which is cancelled when all of
them have closed. An alert that joins late extends it and sends a new email.

**Approving.** `make approve ID=...` shows the request and writes a decision to
Firestore under the person's own login. The handler then plans again. If the
plan differs from the approved one, the approval is void and a new request goes
out. `make approve` on an expired request does the same. The request names the
Cloud SQL zones for this reason: Cloud SQL also fails over by itself, and a late
approval would otherwise send it back.

**Running once.** Claims are Firestore transactions. An approved change is never
retried, because after a timeout nobody knows whether it happened. It is
reported as failed or unknown instead.

**Failing.** If the database does not answer, web, GKE and SQL actions do not
run and an alert says so. Security actions never use the database. Dry run
overrides everything.

## Alternatives rejected

| Option | Why not |
| ------ | ------- |
| Approve by publishing to a topic | The simplest, but Pub/Sub does not log publishes, so nothing would record who approved. The topic now only wakes the handler |
| A link in the email | Needs a public endpoint with a login. The service is internal-only, and mail scanners open links |
| The triage database | Triage reads text an attacker can write. Its identity must not be able to touch an approval |
| Cooldowns as labels on the resources | No transactions, so simultaneous deliveries could both act, and there is nowhere to keep a request |
| Approval for security actions too | Waiting helps an attacker, and quarantine can be undone |

## Consequences

- A second Firestore database. Only the first one created in a project is free,
  so one of the two bills. A session uses a few dozen operations, well under one
  cent.
- IAM cannot separate collections. The handler could write a decision itself,
  but it already holds the permissions a decision unlocks. Approval guards
  against a wrong action, not against a compromised handler. An approver could
  write a request of their own; it still has to match the live plan and the gap.
- Anyone who can impersonate `sa-terraform` can also write a decision. The audit
  log then names the service account. `scripts/approve.sh` refuses to run that way,
  and needs read access to the Terraform state.
- Nobody is told when a request expires. The alert stays open and the email gives
  the time.
- If the database fails just after a successful web heal, a redelivery can heal
  again after the 10 minute gap.
- "Still open" means that no close message has arrived. An approval sent within
  seconds of the alert clearing can still run.
- An alert skipped by a cooldown is not picked up again when the gap ends. For an
  action that needs approval, `action_blocked` says so.
- Monitoring can reopen an alert under the same ID. The Pub/Sub publish time tells
  a reopened alert from an old message that arrived late.
- An alert more than 30 minutes old is not acted on, and that is reported.
- Log-match alerts send at most 20 emails a day per policy.
- Not proven live: the ID in the email, the name in the audit log, and the
  approver role.
- Revisit when more than one person approves, or when a change needs two.
