# GCP Landing Zone

An organization built as code to Google's security foundations blueprint: five
governed tiers, org policy and custom constraints at the root, per-environment
base and restricted Shared VPCs behind a VPC Service Controls perimeter,
workforce-federated personas with just-in-time prod access, and a private GKE
plus Cloud SQL paved road that proves the controls hold for a real workload.

![GCP landing zone overview](docs/overview.png)

Policy lives at the organization root, and every project inherits it from the
moment it is created. The workload sits on a restricted Shared VPC inside a VPC
Service Controls perimeter: Google APIs resolve to a private PSC endpoint, and
the only path to the internet is Cloud NGFW's default-deny egress policy with
an FQDN allowlist, then Cloud NAT. The [full diagram](#full-diagram) shows every
folder, project and control.

It is one of three standalone landing zones (AWS, Azure, GCP) built to the same
design: the same tiers, the same `10.x` address plan, the same pipeline, and no
connectivity between them. Canonical design:
`aws-landing-zone/docs/multicloud-networking-design.md`.

**Cost:** under $0.50/month standing. A full deploy, test, and destroy session is
about $2 to $5. Every hourly resource lives in a root that is torn down on its own.

## The problem

A cloud organization decays in a predictable direction. Projects get created
outside any hierarchy, each with a default VPC nobody chose. Service account keys
accumulate. Audit logs exist per project and nowhere centrally, so "who read
that" has no answer. A workload can reach any address on the internet and any
public registry. Spend is discovered monthly.

None of this is caused by bad engineers. It is caused by the defaults being
wrong, and by every correct decision needing to be remade by each person who
creates a project. A landing zone moves those decisions into the hierarchy,
where inheritance enforces them and nobody can skip them.

## How GCP differs from AWS and Azure here

**Org policy constrains configuration, not callers.** An SCP is a deny boundary
evaluated against IAM at request time. Azure Policy evaluates resources and can
deny, audit, or mutate. GCP org policy constrains the shape of the configuration
itself: the API rejects a resource that violates a constraint.

**Exceptions work in the opposite direction.** An SCP deny cannot be un-denied
lower in the tree, so AWS grants exceptions by moving accounts. A GCP child
policy can widen an inherited list constraint. The sandbox folder does exactly
that for `gcp.resourceLocations`, and prod does the reverse, adding a CMEK
requirement nothing else carries.

**IAM inherits down the hierarchy.** A role on a folder applies to every project
beneath it, including projects that do not exist yet. Folder design is a
security decision.

**Inspection is distributed, not centralized.** AWS routes every VPC through an
inspection VPC with Network Firewall. On GCP, Cloud NGFW enforces firewall
policy at every VM NIC in the fabric, so the equivalent control (default-deny
egress with an FQDN allowlist, threat-intel deny) is policy attached to each
VPC, with no appliance to route through, scale, or fail over. Building an
AWS-style hub with NVAs here would reproduce, at cost, what the platform does
natively. The hub in this zone holds only what is genuinely shared: DNS and the
hybrid attachment point.

**Perimeters are a control IAM cannot express.** VPC Service Controls decide
whether a call may cross a boundary, independent of whether the caller has the
permission. A stolen credential still cannot read a bucket in the perimeter from
outside it.

## What the live v1 deploy taught (2026-08-10)

**A new GCP organization is not greenfield.** Google pre-applies a
secure-by-default policy set. Declaring those constraints fails with `409
POLICY_ALREADY_EXISTS`.

**Billing accounts cap linked projects,** and `DELETE_REQUESTED` projects count.

**A resource count must be knowable at plan time.** Hence explicit `vend` and
`attach_shared_vpc` flags instead of counts derived from generated IDs.

**`organizationAdmin` grants almost none of the operational org roles.**
folderAdmin, policyAdmin, xpnAdmin, and logging.configWriter each had to be
added after an apply failed on exactly one resource. `sa-terraform` now carries
the full list, and `securitycenter.admin` replaces the notification role that
proved insufficient.

**`skipDefaultNetworkCreation` governs a project's starting state, not the name
`default`.** Creating a network called `default` later succeeds. Verify the
control by listing a freshly vended project's networks.

v1 deployed 52 resources, proved inheritance, the org sink, and two policy
denials, and was destroyed for under $0.20.

## Status

On 2026-10-06 every root was deployed live, proven, and destroyed in
one session. Live results: `make test` 23 passed, 0 failed, 2 skipped; `make
test-compute` 20/0; `make test-observability` 15/0; `make test-asset-history`
9/0; `make test-incident` 15/0 dry-run and 24/0 live; `make test-secrets` 30/0;
`make test-workload` 15/0 with the failover step skipped; and 22 handler unit
tests. `make destroy` removed all seven roots (380 resources) with every state
empty. Still not proven are Cloud SQL failover through the incident handler
and deleting a backup vault that holds backups. A real secret rotation, open
after that session, was proven on 2026-11-18 (below). Details in
[docs/completion.md](docs/completion.md) and
[docs/compute-baseline.md](docs/compute-baseline.md).

Added and proven live 2026-11-18, in one session: a secret rotator
(`test-rotation` 10/0, rotated 1s after the schedule), a failover write probe
(`test-failover` 7/0, 14.5s client write outage, 0 of 723 acknowledged writes
lost), a Cloud Armor edge (`test-edge` 11/0), edge uptime with self-heal
(`test-self-heal` 8/0, healed 173s after the break and 10s after the alert), event remediation (`test-remediation` 9/0),
an SLO with burn-rate pages on Cloud Run (page opened about 6m45s into a 50%
fault, closed 447s after it was removed), and FinOps cost views over the live
billing export. The session found 11 issues, all fixed or documented; see
[docs/completion.md](docs/completion.md#proof-2026-11-18). ADRs 0006 to 0009
record the decisions.

Changed 2026-12-30: VM quarantine now contains before it collects evidence,
disables the VM's service account, suspends the VM to keep its memory, and reads
the state back to report CONTAINED, PARTIAL or FAILED
([ADR-0011](docs/adr/0011-quarantine-contains-first-and-verifies.md)). Proven
live the same day and destroyed: a VM contained with its memory kept, a copied
token refused, and a deliberately broken run that reported PARTIAL, opened its
alert and recovered. The longer waits added afterwards have local tests only.

Also 2026-12-30: each handler action has a level and a cooldown. The web
self-heal runs alone up to three times an hour, a node pool resize or Cloud SQL
failover waits for `make approve ID=...`, and security actions stay automatic
([ADR-0012](docs/adr/0012-action-levels-and-approvals.md)). A failing orders-api
release opens an incident, and the handler asks to move traffic back to the last
healthy release ([ADR-0013](docs/adr/0013-release-rollback.md)). With
`one_email_per_incident`, one email per incident lists the suspects and replaces
the email per alert. Local tests only.

Added 2026-12-29: incident triage, a second Cloud Run service in `incident/`
that groups related ops alerts into one incident and lists recent changes as
suspects ([ADR-0010](docs/adr/0010-incident-triage-as-a-separate-service.md)).
It is covered by local tests with stubbed APIs, with the replay and race tests
also run against the Firestore emulator. It is off by default and has not been
deployed or proven live.

## Full diagram

![GCP landing zone full architecture](docs/architecture.png)

Inheritance first, then the network, then the paved road, detection and compute
baseline. Read it top to bottom.

## Layout

| Root | What | Cost posture |
|---|---|---|
| `bootstrap/` | Seed project, state bucket, `sa-terraform`, GitHub WIF (`sa-gha-plan` and the gated `sa-gha-apply`), the billing export dataset and FinOps views. Runs as you, once | Pennies |
| `terraform/` | Governance: folders, project factory, org policy, custom constraints, workforce federation, PAM, org sinks, CMEK, SCC, budgets, org-admin and CIS alerts | Nearly free |
| `network/` | Base + restricted Shared VPCs, Cloud NAT, hierarchical + network firewall policy, PSC + private DNS, hub, VPC-SC, probe VM | Hourly |
| `image/` | Golden image supply: Artifact Registry remote repos over the Ubuntu archive, a bake VPC with no internet route, the bake identity, `compute.imageUser` for consuming projects | Pennies |
| `workload/` | Paved road in `app-prod`: private GKE, Cloud SQL HA + DR replica, Secret Manager, Artifact Registry, Binary Authorization, backup vault | Hourly |
| `compute/` | One hardened e2-micro management VM in `app-prod` (golden image, IAP + OS Login, no external IP) and a weekly OS Config patch deployment | Hourly |
| `observability/` | Metrics scope, ops alert policies, the edge uptime check and its self-heal alert, handler-event alerts (budget threshold, remediation applied, quarantine incomplete), optional alert routing to triage | About $0 |
| `incident/` | Private Cloud Run handler: SCC quarantine, ops runbooks (GKE resize, Cloud SQL failover, edge self-heal), event remediation from the asset feed, budget notifications. Optional triage service that groups ops alerts and lists recent changes | About $0 |
| `rotation/` | Secret rotator on Cloud Run inside the perimeter (Direct VPC egress), pushed `SECRET_ROTATE` from the secret's topic | About $0 |
| `edge/` | Reserved global address and Cloud Armor policy (WAF, per-IP throttle). The GKE Ingress in `workload/k8s/40-edge.yaml` builds the load balancer | Hourly while the LB exists |
| `slo/` | orders-api on Cloud Run, a request-based 99% SLO, fast and slow multi-window burn-rate pages | About $0 |
| `ci-proof/` | The root CI applies: a custom-mode VPC, one subnet, a deny-all ingress rule in the seed project. Proves the gated WIF path end to end | Free |

`packer/` bakes the image the probe and management VMs boot from, with the
same pinned `cis_baseline` role (azure-vm-hardening `v2.0.1`) the Azure and AWS
zones use.

Each root after bootstrap except `ci-proof/` applies as `sa-terraform` through
impersonation and reads the root beneath it from remote state. `ci-proof/`
applies only from CI, as `sa-gha-apply`.

## What gets built

**Hierarchy (five tiers, same as AWS OUs and Azure MGs).** `core` (logging,
net-hub), `workloads` (dev, test, prod), `sandbox`. Every project goes through
`modules/project-factory`, so none exists without a folder, billing, data-access
audit logs, and the default network suppressed.

**Org policy at the root.** Ten boolean constraints (no default network, OS
Login, Shielded VM, no serial port, no guest attributes or nested
virtualization, Shared VPC lien protection, no public or authorized-network
Cloud SQL, public access prevention), no VM external IPs, and US-only
locations. Prod adds `gcp.restrictNonCmekServices`; sandbox widens locations to
the EU.

Six constraints Google pre-applies to new orgs (SA key creation and upload,
uniform bucket access, and three others) are **deliberately not managed**. v1
imported them, which made Terraform their owner, and `terraform destroy` then
deleted them. `make test` asserts they are still enforced instead.

**Custom constraints.** CEL rules, enforced at the org: GKE clusters must use
private nodes and carry a `cost_center` label, and Cloud SQL instances must not
have a public IP. Spend that cannot be allocated is rejected at creation. This
is GCP's tag enforcement, and it is stronger than a report. Cloud SQL does not
expose its labels to custom constraints, so the SQL `cost_center` label is
held one step earlier, by the conftest rule in `policy/gcp_lz.rego`.

**Identity.** Workforce Identity Federation to an external OIDC IdP, seven
personas bound to IdP groups at folder scope, no standing prod write, and two
Privileged Access Manager entitlements (`prod-write`, `org-admin`) that grant
roles for one hour after a security approval. Break-glass is the org's original
admin, and every call it makes raises an alert. See
[docs/access-model.md](docs/access-model.md).

**Network.** Per environment `/16`, split into a restricted `/17` (GKE nodes
10.3.0.0/20, services 10.3.32.0/19, pods 10.3.64.0/18, PSA 10.3.16.0/20) and a
base `/17`. The default internet route is deleted on every VPC and re-added only
for Cloud NAT. The org hierarchical policy denies internet ingress except IAP
SSH and health checks, and drops known-malicious IPs both ways. Each VPC's
network policy denies all egress except its own range, the PSC endpoint, and an
FQDN allowlist. Google APIs resolve to a PSC endpoint through private zones: the
`all-apis` bundle on base, `vpc-sc` on restricted. Environments are not peered
to each other or to the hub.

**VPC Service Controls.** The restricted host and its app project sit in one
perimeter that restricts Storage, BigQuery, Cloud SQL, Secret Manager, KMS, and
Pub/Sub. `sa-terraform` is admitted by an ingress rule, the org sinks by an
egress rule, and you are not, which is what `make test` proves.

**Logging and detection.** Two org sinks with `include_children`: a CMEK
BigQuery dataset for long-form audit queries, and a Log Analytics bucket that
the alert metrics count against (org IAM, org policy, VPC-SC, firewall policy,
break-glass use, and CIS 2.4 to 2.11). SCC findings stream to Pub/Sub once
Security Command Center is activated for the org; activation itself is a
one-time console step with no API, so the stream is gated by
`enable_scc_notifications` and was off in the recorded deploy.
Budgets on the billing account and, separately, the sandbox.

**Paved road.** A private zonal GKE cluster (DNS endpoint for operators, no IP
allowlist, no bastion), Dataplane V2 NetworkPolicy, Workload Identity with
direct principal bindings (no GSA, no key), KMS envelope encryption of etcd,
CMEK node disks, and Binary Authorization requiring a KMS-signed attestation.
Images come only from an Artifact Registry virtual repo over org images and a
Docker Hub pull-through cache. Cloud SQL for PostgreSQL 17 is regional HA,
private IP, TLS-only, CMEK, with PITR and a cross-region replica in us-east1.
Only the GKE nodes' service account reaches the PSA range on 5432; NetworkPolicy
narrows that to `tier=app` pods.

## State backend

`bootstrap/` creates the bucket every other root stores state in. The bucket
belongs to this landing zone alone, sits in the seed project outside the
hierarchy it manages, and is hardened in code (`bootstrap/main.tf`).
Bootstrap's own state is local on purpose (gitignored), because it creates the
bucket.

| Control | How it is met here |
|---|---|
| Destruction protection | `force_destroy = var.force_destroy_state`, default `false`, so a destroy fails while state objects exist. `prevent_destroy` is deliberately absent: bootstrap is torn down at the end of every session, and `prevent_destroy` would block that. Final teardown sets `force_destroy_state = true` explicitly. |
| Versioning and recovery | Object versioning on, with a lifecycle rule that keeps the 20 newest noncurrent versions. GCS's default 7-day soft delete also applies, because the bucket does not override it. |
| Encryption | Google-managed keys. A CMEK on the state bucket is an option, but the key ring would outlive every session (key rings cannot be deleted), so it is documented, not built. |
| Access and transport | Uniform bucket-level access and enforced public access prevention. GCS only serves TLS, so there is no plaintext path to block. Operator-applied roots reach the bucket by impersonating `sa-terraform`, not with user credentials. The CI identities hold IAM conditions: `sa-gha-plan` reads every state but writes only `.tflock` objects, and `sa-gha-apply` reads and writes only the `landing-zone/ci-proof/` prefix. Access logs land in a separate `-tfstate-logs` bucket with 90-day retention. |
| State locking | Native GCS locking in the `gcs` backend. No separate lock table. |

## Deploy

Requires an org and an open billing account. Bootstrap runs as you and needs
`organizationAdmin`, `billing.admin`, and `projectCreator`; it grants everything
else to `sa-terraform`.

```bash
cp bootstrap/terraform.tfvars.example bootstrap/terraform.tfvars   # org, billing, operators
cp terraform/terraform.tfvars.example terraform/terraform.tfvars   # vend set, alert email
cp network/terraform.tfvars.example network/terraform.tfvars       # operators
cp image/terraform.tfvars.example image/terraform.tfvars           # operators (Packer runs as you)
cp compute/terraform.tfvars.example compute/terraform.tfvars       # operators

make bootstrap        # seed, state, sa-terraform, WIF; writes backend.hcl + lz.auto.tfvars
make deploy           # governance (nearly free)
make deploy-image     # mirror + bake network (pennies)
make build-image      # Packer bake, about 15 minutes; the probe VM needs the image
make deploy-network   # hourly
make deploy-workload  # hourly
make deploy-compute   # hourly
```

**Project cap.** A self-serve billing account caps linked projects, and deleted
projects count for 30 days. The full design vends 11 plus the seed. The `vend`
flags in `terraform.tfvars` pick a reduced set (seed, logging, images,
net-prod-r, app-prod) that still exercises the workload and compute roots; the
example file shows both.

## Test

```bash
make test            # governance + network
make test-workload   # paved road (includes a Cloud SQL failover; SKIP_FAILOVER=1 to skip)
make test-compute    # compute baseline
make test-observability   # forced ops alert, end to end
make test-asset-history   # IAM change in the CAI feed and BigQuery export
make test-incident        # handler decision (dry-run) and quarantine (live)
make test-secrets         # no secret in state, rotation notification, stale-secret alert
make test-handler         # handler unit tests, no credentials
make test-rotator         # rotator unit tests, no credentials
make test-rotation        # a real scheduled rotation, end to end
make test-failover        # Cloud SQL HA failover under a write probe
make test-edge            # Cloud Armor in front of private GKE
make test-self-heal       # edge scaled to zero, uptime alert, handler heals it
make test-remediation     # open firewall rule and standing editor, both reverted
make test-slo             # 50% fault on orders-api opens the fast-burn page
make test-rollback        # bad orders-api release: one incident, approved rollback, recovery
make finops-report        # cost views, label coverage, anomalies, idle resources
```

Every check prints PASS, FAIL, or SKIP, and a denial passes only if the error
names the expected control, so a denial for some other reason is not a false
pass.

| Check | Proves |
|---|---|
| Google default constraints still enforced | Destroy did not delete what it did not create |
| SA key creation, out-of-region bucket, VM external IP | Org policy denials, each naming its constraint |
| Bucket without CMEK: rejected in prod, accepted in dev | Placement alone changes governance |
| Sandbox resolves EU locations, prod does not | Child policy widening, inheritance |
| Freshly vended project has zero networks | Factory + `skipDefaultNetworkCreation` |
| Custom constraints enforced; workforce pool and PAM entitlement exist | Identity and label controls are live |
| Org sink delivering | Audit trail from every project |
| Probe: github.com reachable, example.com denied | FQDN allowlist, default-deny egress |
| Probe: `storage.googleapis.com` resolves to 10.x | PSC + private DNS |
| You are denied reading storage in the perimeter; sa-terraform is admitted | VPC Service Controls |
| Unsigned image rejected; signed digest admitted | Binary Authorization |
| Job reads its secret through WI and connects over TLS | Workload Identity, Secret Manager, private Cloud SQL |
| Unlabelled pod and the probe VM cannot reach 5432 | NetworkPolicy and firewall-policy segmentation |
| Private IP only, CMEK, HA, PITR, replica running | Data tier |
| Failover changes zone, keeps the IP | HA, with the time printed as measured RTO |
| Stock Debian VM rejected; golden project and GKE image projects trusted | `compute.trustedImageProjects` |
| Management VM boots the golden family, no external IP, shielded, OS Login + OS Config | Compute baseline shape |
| Pinned `check-hardening.sh` passes on the live VM over IAP | The role's hardening survives image and boot |
| apt reads the mirror; `archive.ubuntu.com` unreachable | The mirror is the only package path |
| OS Config patch job SUCCEEDED | Patching works through the restricted PSC path |
| COS and Ubuntu GKE node pools RUNNING | The allowlist does not strand GKE |
| IAM grant found in the Asset Inventory feed and BigQuery export, then reverted | Config history |
| Forced egress denials open an ops alert in about 3 minutes | Observability |
| Sample SCC finding quarantines the management VM, then it is restored (2026-10-06, and in the ADR-0011 order on 2026-12-30); GKE pool resized 2 to 3 and back | Incident handler (live mode) |
| No secret value in any of 7 state objects; `SECRET_ROTATE` published; stale-secret alert opens | Secrets lifecycle |

Added 2026-11-18, proven live the same day:

| Check | Result |
|---|---|
| Scheduled `SECRET_ROTATE` makes the rotator set a new Cloud SQL password, add a version and disable the old ones; db-check connects with it; decoy events are skipped | 10/0. Rotated 1s after the scheduled time in 0.8s; version 1 disabled; new password in none of 11 state objects |
| Write probe through a Cloud SQL HA failover | 7/0. Zone c to f, operation 36s, client write outage 14.5s (50 failed attempts), 0 of 723 acknowledged writes lost |
| 200 through the anycast IP; WAF probes; per-IP burst; denials logged | 11/0. SQLi, XSS, traversal 403; benign 200; 180 requests at 60/min gave 59 200 and 121 429; each denial logged with its rule |
| Web scaled to 0, uptime alert opens, handler scales it back | 8/0. Edge down 12s after the break; uptime alert 163s; handler scaled app/web 0 to 2 and the edge served 200 at 173s, with no human action |
| A 0.0.0.0/0 firewall rule and a standing human editor | 9/0. Rule disabled 22s after creation; editor removed 15s after the grant; viewer left alone; remediation page opened |
| 50% fault on orders-api, then removed | Slow-burn ticket opened 4m41s in, fast-burn page 6m44s in (5m burn about 49x, 1h about 39x); page closed 447s after the fault was removed |
| FinOps views over the billing export | Views built on the live export; September chargeback showed 6.4% of spend carrying a cost_center label; no idle-resource recommendations |

## Cost

| | |
|---|---|
| Governance, standing | KMS key versions, a small BigQuery dataset: pennies |
| Network, while up | PSC endpoints, NAT (billed per VM using it), NGFW per GB, probe e2-micro: about $0.10 to $0.15/hr |
| Workload, while up | Cloud SQL HA on 1 vCPU (about $0.13/hr), DR replica (about $0.07/hr), two e2-standard-2 nodes (about $0.20/hr). The zonal GKE management fee is covered by the free tier: about $0.40 to $0.50/hr |
| Image, while up | Remote repo cache storage and a few image GB: pennies. The bake VM (e2-small) exists for about 15 minutes |
| Compute, while up | e2-micro management VM: about $0.01/hr |
| Edge, while up | Global forwarding rule and Cloud Armor policy with 5 rules, prorated: about $0.03/hr |
| Rotation, incident, SLO | Cloud Run scaled to zero, requests in the free tier: about $0 |
| Full session (about 3.5 hours) | About $2 to $5 |
| After destroy | Under $0.50/mo (key rings cannot be deleted; empty ones are free) |

## Destroy

```bash
make destroy   # compute, workload, network, image, governance, then verify-teardown.sh
terraform -chdir=bootstrap destroy   # last, with force_destroy_state = true
```

`scripts/verify-teardown.sh` checks both Terraform state and the live org: no
VMs, routers, forwarding rules, VPN tunnels, disks, images, snapshots, clusters,
SQL instances, or Artifact Registry repositories in any landing zone project, and Google's default constraints still present. A
LoadBalancer Service's forwarding rule or a PVC's disk is never in Terraform
state, and this is what catches it.

GCP teardown traps, all hit for real in v1 or designed around here:

- **Importing a policy makes you its owner, and destroy then deletes it.** v1
  imported Google's pre-applied constraints and destroy removed them, leaving
  the org less protected than before. Restore with
  `gcloud resource-manager org-policies enable-enforce <constraint> --organization=<org>`.
  This build never imports them.
- **Org policies are deleted, not reverted.** Destroy returns the org to Google's
  defaults, not to some previous state.
- **Folders must be empty,** including of projects in `DELETE_REQUESTED`.
- **KMS key rings cannot be deleted, ever.** Destroy drops them from state;
  deleting the project takes them with it.
- **Deleted projects linger 30 days** with IDs never reusable. They still show in
  `gcloud projects list`. Check lifecycle state and billing, not absence.
- **Org sinks are org-level.** A partial destroy can leave a sink writing to a
  dataset that no longer exists, silently.
- **A backup vault with backups in it cannot be deleted** until its enforced
  retention passes. The Cloud SQL association is off by default for that reason
  (`associate_sql_with_vault`).
- **The PSA peering outlives Cloud SQL by a few minutes.** `deletion_policy =
  ABANDON` lets the network root finish.

## Pipeline

`.github/workflows/guardrails.yml` runs the shared
[platform-guardrails](https://github.com/jordann6/platform-guardrails) static
gates on every root (gitleaks over full history, fmt, validate, lock files,
tflint, Checkov, Trivy), this repo's own conftest rules with a fixture that must
fail, and shellcheck.

Credentialed CI runs on Workload Identity Federation, with no service account
key anywhere:

- **Pool pinned by immutable IDs.** The provider's attribute condition checks
  the repository name and its numeric `repository_id` and
  `repository_owner_id`. A name can be freed by a rename and claimed by someone
  else; the IDs cannot. The AWS and Azure zones each failed a first run on a
  name-based OIDC subject, so this one pins IDs from the start.
- **Two CI identities.** `sa-gha-plan` is read-only at the org and reachable
  from any run in this repo. `sa-gha-apply` is reachable only from a job bound
  to the `prod-apply` or `destroy` GitHub environment (required reviewer,
  main-only), because its binding matches the token's environment claim. It
  holds networking roles in the seed project and the `ci-proof` state prefix,
  nothing else.
- **`sa-terraform` is out of CI's reach.** It holds `organizationAdmin` and
  could rewrite the trust above, so governance, network, workload, and compute
  stay operator-applied through impersonation. CI applies `ci-proof/` only.
- **Workflows.** `apply.yml` (plan as `sa-gha-plan`, reviewer gate, apply the
  saved plan as `sa-gha-apply`), `destroy.yml` (gated destroy plus a check that
  nothing hourly survived), and `ttl-guard.yml` (hourly at :37, read-only, over
  network, workload, compute, and ci-proof). Each pins platform-guardrails
  by SHA and passes the same SHA as `guardrails_ref`. `apply.yml` is on `v1.14.1`,
  which also checks the saved plan against the plan policy and stops before
  approval on a finding. The other two are on `v1.8.1`.

Proven live 2026-10-26, all on federated identities with no key:

| Run | What it showed |
|---|---|
| [40352702747](https://github.com/jordann6/gcp-landing-zone/actions/runs/40352702747) | Gated apply: plan as `sa-gha-plan` (3 to add), paused for the reviewer, applied the saved plan as `sa-gha-apply` |
| [40353260826](https://github.com/jordann6/gcp-landing-zone/actions/runs/40353260826) | Gated destroy: 3 destroyed, post-destroy check found nothing hourly in state |
| [40355355475](https://github.com/jordann6/gcp-landing-zone/actions/runs/40355355475) | TTL guard: network, workload, compute, ci-proof read as `sa-gha-plan`, all clean |

**What broke first:** the first apply
([40352531264](https://github.com/jordann6/gcp-landing-zone/actions/runs/40352531264))
failed at init with a 403 on `storage.objects.create` for
`landing-zone/ci-proof/default.tfstate`. The GCS backend writes an empty state
object the first time a root is initialized, and `sa-gha-plan` may now write
only `.tflock` objects. That is the condition working, not a bug in it. A new
CI root gets its state object seeded once by the operator:

```bash
terraform -chdir=ci-proof init \
  -backend-config=impersonate_service_account=sa-terraform@<seed>.iam.gserviceaccount.com
```

Repo variables `GCP_WIF_PROVIDER`, `GCP_PLAN_SA`, and `GCP_APPLY_SA` come from
the bootstrap outputs. The roots the TTL guard reads name the state bucket in
their backend block, so a fresh `make bootstrap` (new seed suffix) means
updating that bucket name in `ci-proof/`, `network/`, `workload/`, and
`compute/`.

## What changes at production scale

- **Regional GKE control plane** and at least two node pools; the free tier
  covers only a zonal one.
- **SCC Premium or Enterprise** for scored CIS compliance.
- **A locked log bucket** and `delete_contents_on_destroy = false`.
- **Cloud SQL client certificates** through the Auth Proxy or connectors, and
  IAM database authentication instead of a password.
- **Two alternating database users** for rotation, if a workload's connection
  pools reconnect in bulk ([ADR-0006](docs/adr/0006-secret-rotator-inside-the-perimeter.md)).
- **TLS at the edge** with a managed certificate on a real domain, and an IAM
  deny policy against standing primitive roles alongside the remediation
  ([ADR-0007](docs/adr/0007-edge-through-gke-ingress-and-cloud-armor.md),
  [ADR-0008](docs/adr/0008-event-remediation-and-self-heal-in-the-handler.md)).
- **An exception workflow** for org policy, since hardcoded overrides are where
  landing zones erode.
- **Interconnect** in place of the HA VPN placeholder.

See [docs/cis-mapping.md](docs/cis-mapping.md),
[docs/access-model.md](docs/access-model.md), and
[docs/accelerator-vs-bespoke.md](docs/accelerator-vs-bespoke.md).
