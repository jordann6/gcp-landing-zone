# ADR-0013: Rolling back a Cloud Run release

- **Status:** accepted
- **Date:** 2026-12-30

## Context

orders-api pages on burn rate, but only by email. Those policies live in the
app project, inside the VPC-SC perimeter ([ADR-0009](0009-slo-and-finops-placement.md)),
and a policy can only use channels in its own project. Pub/Sub is a restricted
service, so whether Monitoring may publish from there to the `ops-alerts` topic
outside is unverified. ADR-0012 already gives a rollback its level: approve.

## Decision

**Alert.** Add `lz-ops-orders-api-errors` in the logging project, on the same
metric read through the metrics scope, publishing the way the GKE and Cloud SQL
alerts do. It opens when more than 5% of requests fail over 5 minutes, with at
least 50 requests. The SLO pages stay.

**Action.** `release_rollback` moves all traffic to an earlier release. It is
offered only when all of this holds:

- one release has all the traffic, and was created in the hour before the alert
  opened
- that release itself failed more than 5% of at least 20 requests in the last 10
  minutes. The alert opens late and counts all releases together, so the one
  serving may already be the fix
- an earlier release is Ready and answered at least 100 requests since the day
  before, at least 99% of them with a 2xx

The release that carried the traffic just before is tried first, then the newest.
Otherwise `action_blocked` says which condition failed. The request names both
releases and shows their failure counts. An approval is void if either release
changes, or if the current one stops failing.

**Afterwards.** Cloud Run pins traffic, so new releases get none until
`make resume-orders`. The approval result says so, and Terraform ignores the
traffic block so an apply cannot undo a rollback.

## Alternatives rejected

| Option | Why not |
| ------ | ------- |
| Send the SLO alerts to the topic | Needs a perimeter exception for a path nobody has proven |
| Redeploy the previous image | Builds a new release during an incident. Moving traffic is faster and changes less |
| Go back to the release just before | It may be bad too. The metrics say which one worked |
| Use the suspects from incident-triage | They come from log text. What acts must not read it (ADR-0010) |
| Roll back without asking | A release can carry a change that is unsafe to undo, and only a person knows |

## Consequences

- Cloud Run has no permission for traffic alone. The handler holds
  `run.services.update` on this service and may act as its runtime account, so a
  compromised handler could deploy to orders-api. That account has no grants.
- Creation time stands in for when a release took traffic. One that was deployed
  dark and switched on later than an hour counts as old and is not rolled back.
- A rollback does not undo a schema or data change. orders-api has none.
- Slow requests and wrong answers with a 200 do not open this alert, and a
  release that gave wrong answers with a 200 counts as healthy. Neither do requests
  Cloud Run refuses because every instance is busy: the metric leaves them out.
- Not proven live: the alert reaching the handler, the move itself, and what
  `Ready` says on a release that no longer serves. Google's list for deploying a
  revision also names `artifactregistry.repositories.downloadArtifacts` and
  `run.operations.get`. Moving traffic creates no revision, so neither is granted;
  if one is needed, the approved rollback fails with a 403 and says so. Run
  `make test-rollback` before relying on any of it.
- Revisit when a second service needs it, or when releases ship gradually, since
  split traffic is refused.
