# ADR-0011: Quarantine contains first, then verifies

- **Status:** accepted
- **Date:** 2026-12-30

## Context

The first quarantine runbook tagged the VM, labeled it, took snapshots, stopped
it and detached its service account, in that order, and reported each step as
done once it had been asked for. A review found five faults:

- An operation that never finished, or a tag binding that failed, was still
  reported as done.
- A failed snapshot ended the run, so the VM was never stopped.
- A service account token already copied off the VM keeps working for up to an
  hour after the account is detached
  ([Google](https://cloud.google.com/docs/security/compromised-credentials)).
  Disabling the account rejects existing tokens
  ([Google](https://cloud.google.com/iam/docs/reference/rest/v1/projects.serviceAccounts/disable)).
- A firewall deny does not close connections that are already open, because the
  connection tracking entry wins
  ([Google](https://cloud.google.com/firewall/docs/firewall-policies-rule-details)).
- Stopping the VM loses its memory.

## Decision

Contain first, in three steps that each close what the others leave open:

1. **Tag** the VM, which blocks new connections.
2. **Disable** its service account, which blocks tokens already issued.
3. **Suspend** it, which ends open connections and running processes and keeps
   memory. If suspend fails, stop it and report the memory as lost.

The first two are requested without waiting for them, so a slow API does not
hold up the halt. Then snapshot the disks. Every step runs even if an earlier
one failed.

A guest has three minutes to answer a suspend
([Google](https://cloud.google.com/compute/docs/troubleshooting/troubleshooting-suspend-resume)),
longer than one request can wait. The VM is labeled `quarantine=true` just before
the suspend, and a retry that finds it labeled and still running stops it.

Last, read the state back from the APIs and report on containment only:

| Outcome | Meaning |
| ------- | ------- |
| CONTAINED | The tag is bound, the account is disabled and the VM is halted |
| PARTIAL | Some of those are confirmed |
| FAILED | None are |

Evidence is reported next to it. A check that cannot be made counts as not
confirmed. If the outcome is not CONTAINED, a snapshot is missing or the label
failed, the run is logged as `quarantine_incomplete` and returned as an error, so
Pub/Sub retries it. Every step is safe to repeat.

The new role can disable one account, the management VM's own, and cannot enable
it. It is granted on that account, not on the project. This limits mistakes, not
a compromised handler, which can still edit the project's IAM policy (ADR-0008).

## Alternatives rejected

| Option | Why not |
| ------ | ------- |
| Detach the service account | Does not stop a token already copied off the VM, and needs the VM fully stopped, which loses memory |
| An IAM deny policy on the account | Also blocks active tokens, but needs a permission on the organization to create |
| Snapshot before halting | Leaves the VM running while evidence is collected, and a snapshot failure delays containment |
| Let the handler disable any service account | One forged finding could take down unrelated workloads |

## Consequences

- The service account stays attached, but disabled. Wait at least 60 minutes
  before enabling it, or a stolen token works again.
- Compute Engine keeps a suspended VM for up to 60 days and bills for the stored
  memory, then stops it. Collect the memory before then.
- A VM running as any other account is reported PARTIAL, not CONTAINED, because
  its tokens still work.
- While a run is incomplete it is retried for up to a day, so a VM restored by
  hand in that time is quarantined again. Seek the `incident-scc` subscription to
  now first, and remove the `quarantine` label, or the next quarantine goes
  straight to stop and loses the memory.
- If the guest ignores suspend, the VM keeps running for a few minutes until the
  retry stops it. The tag and the disabled account are already in place.
- `compute/` ignores the account's disabled flag, so an apply there does not turn
  it back on. Re-apply `incident/` after redeploying `compute/`: a new account
  has no grant.
- `lz-ops-quarantine-incomplete` emails ops when a run is incomplete or breaks
  before it can report. It needs `enable_incident_channel` and `ops_alert_email`.
  A guest that ignores suspend trips it on the first run, even if the retry then
  contains the VM. A request Cloud Run cuts off without a log line does not.
- Not proven live: suspend on the hardened image, snapshotting a suspended VM,
  and how long a disabled account takes to refuse a copied token.
  `make test-incident` in live mode checks all three. `make test-quarantine-alert`
  checks the alert and the retry.
- Revisit if quarantine covers more than the management VM. An account shared by
  several machines cannot be disabled without taking all of them down.
