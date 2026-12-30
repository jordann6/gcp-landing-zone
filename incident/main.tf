# Incident wiring: findings and alerts to a private, authenticated handler.
#
#   SCC finding   scc-findings topic ---push---> /scc  quarantine the mgmt VM
#   Ops alert     Monitoring channel -> ops-alerts ---push---> /ops
#                                                      GKE node pool resize,
#                                                      Cloud SQL failover,
#                                                      edge web self-heal,
#                                                      orders-api rollback
#                                                      (levels and approvals:
#                                                      actions.tf)
#   Asset change  org asset feed -> asset-changes ---push---> /asset
#                                                      disable a 0.0.0.0/0
#                                                      firewall rule, strip a
#                                                      standing human owner
#   Budget        billing budgets -> budget-alerts ---push---> /budget
#                                                      threshold -> page
#
# An optional second service, incident-triage (triage.tf), reads the same ops
# alerts under its own identity. Everything below describes the handler.
#
# Private by construction. Ingress is INTERNAL_ONLY (Pub/Sub push is an allowed
# internal source), the only invoker is the push identity, and nothing holds
# allUsers or allAuthenticatedUsers. The service runs in the logging project,
# next to the topics, outside the VPC-SC perimeter. Compute, GKE and Cloud Run
# are not restricted services, so quarantine and resize cross freely; Cloud SQL
# is, so network/ admits sa-incident to sqladmin (enable_incident_access).
#
# Destructive actions default to dry-run (var.dry_run). No third-party secret is
# needed, so there is no Secret Manager shell here: the record of what ran is
# the handler's structured log plus the existing ops email on the same alerts.

locals {
  gov = data.terraform_remote_state.governance.outputs
  net = data.terraform_remote_state.network.outputs

  logging_project = local.gov.logging_project_id
  logging_number  = local.gov.logging_project_number
  app             = local.gov.app_projects["app-${var.env}"]
  app_project     = local.app.project_id
  tag_value       = local.net.quarantine_tags[local.app.host]

  # image.auto.tfvars outlives a teardown, and the next session has a new logging
  # project. An image from anywhere but this repository counts as not built yet.
  repository = "${var.region}-docker.pkg.dev/${local.logging_project}/${google_artifact_registry_repository.incident.repository_id}"
  deploy     = startswith(var.image, "${local.repository}/")

  # Empty while workload/ is not deployed: the handler then skips the GKE, Cloud
  # SQL and web runbooks. Quarantine does not need any of it.
  gke_cluster  = try(data.terraform_remote_state.workload.outputs.cluster.name, "")
  gke_location = try(data.terraform_remote_state.workload.outputs.cluster.location, "")
  sql_instance = try(data.terraform_remote_state.workload.outputs.sql.primary, "")

  # The identity quarantine may disable. Empty while compute/ is not deployed, and
  # the grant goes when the account does, so re-apply this root after compute/.
  vm_sa = try(data.terraform_remote_state.compute.outputs.management_vm.service_account, "")

  # Event remediation acts in this environment's app project and its Shared VPC
  # hosts (where the VPC firewall rules live), nowhere else.
  remediate = merge(
    { app = { project_id = local.app_project, number = local.app.number } },
    { for k, h in local.gov.host_projects : k => { project_id = h.project_id, number = h.number } if h.env == var.env },
  )
}

# Every API this root touches is also enabled on the seed (bootstrap), which is
# the quota project for each call.
resource "google_project_service" "logging" {
  for_each = toset([
    "artifactregistry.googleapis.com",
    "cloudscheduler.googleapis.com",
    "iam.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    # Calls the handler makes bill to its own project, so the API it calls in the
    # app project must be enabled here too. Seen live for sqladmin; the rest are
    # enabled ahead of the remediation and self-heal routes for the same reason.
    "cloudresourcemanager.googleapis.com",
    "compute.googleapis.com",
    "container.googleapis.com",
    "firestore.googleapis.com",
    "monitoring.googleapis.com",
    "sqladmin.googleapis.com",
  ])

  project            = local.logging_project
  service            = each.value
  disable_on_destroy = false
}

# ---- image repository ---------------------------------------------------------

resource "google_artifact_registry_repository" "incident" {
  # checkov:skip=CKV_GCP_84: the repository holds one small image built from
  # this repo. The telemetry key is not granted to Artifact Registry.
  project       = local.logging_project
  location      = var.region
  repository_id = "incident"
  format        = "DOCKER"
  description   = "Incident handler image (incident/app)."

  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 5
    }
  }

  depends_on = [google_project_service.logging]
}

# ---- identities ---------------------------------------------------------------

resource "google_service_account" "incident" {
  project      = local.logging_project
  account_id   = "sa-incident"
  display_name = "Incident handler (runtime)"
  depends_on   = [google_project_service.logging]
}

# Pub/Sub signs its push with this identity. It can invoke the handler, and
# incident-triage when that is deployed, and do nothing else.
resource "google_service_account" "invoker" {
  project      = local.logging_project
  account_id   = "sa-incident-invoker"
  display_name = "Incident handler (Pub/Sub push identity)"
  depends_on   = [google_project_service.logging]
}

resource "google_service_account_iam_member" "pubsub_signs_push" {
  service_account_id = google_service_account.invoker.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:service-${local.logging_number}@gcp-sa-pubsub.iam.gserviceaccount.com"
}

# ---- what the handler may do, in the app project ------------------------------
#
# Three custom roles, one per runbook, so a reader can see each action's whole
# permission surface. They are project-scoped: the handler's label and name
# guards decide which instance, the role decides nothing outside the app project.

resource "google_project_iam_custom_role" "quarantine" {
  project     = local.app_project
  role_id     = "lzIncidentQuarantine"
  title       = "Incident: quarantine a VM"
  description = "Tag, suspend or stop, label and snapshot a VM."
  permissions = [
    "compute.disks.createSnapshot",
    "compute.disks.get",
    "compute.disks.setLabels",
    "compute.instances.createTagBinding",
    "compute.instances.get",
    "compute.instances.listTagBindings",
    "compute.instances.setLabels",
    "compute.instances.stop",
    "compute.instances.suspend",
    "compute.snapshots.create",
    "compute.snapshots.get",
    "compute.snapshots.setLabels",
    "compute.zoneOperations.get",
  ]
}

resource "google_project_iam_custom_role" "gke_resize" {
  project     = local.app_project
  role_id     = "lzIncidentGkeResize"
  title       = "Incident: resize a GKE node pool"
  description = "Read a node pool and set its size."
  permissions = [
    "compute.instanceGroupManagers.get",
    "container.clusters.get",
    "container.clusters.update",
    "container.operations.get",
  ]
}

resource "google_project_iam_custom_role" "sql_failover" {
  project     = local.app_project
  role_id     = "lzIncidentSqlFailover"
  title       = "Incident: fail over Cloud SQL"
  description = "Read an instance and fail it over."
  permissions = [
    "cloudsql.instances.failover",
    "cloudsql.instances.get",
  ]
}

resource "google_project_iam_custom_role" "secret_age" {
  project     = local.app_project
  role_id     = "lzIncidentSecretAge"
  title       = "Incident: read secret version metadata"
  description = "List secrets and their versions (names, state, create time). No value access."
  permissions = [
    "secretmanager.secrets.list",
    "secretmanager.versions.list",
  ]
}

resource "google_project_iam_custom_role" "web_heal" {
  project     = local.app_project
  role_id     = "lzIncidentWebHeal"
  title       = "Incident: heal the edge web Deployment"
  description = "Read the cluster endpoint and scale or restart one Deployment through IAM-authorized Kubernetes API calls."
  # clusters.connect is what the DNS endpoint checks before a request reaches
  # the API server; without it every call is a front-end 403 (seen live
  # 2026-11-18). The deployment permissions are then checked by GKE's IAM
  # authorizer.
  permissions = [
    "container.clusters.connect",
    "container.clusters.get",
    "container.deployments.get",
    "container.deployments.update",
  ]
}

# Disabling the VM's service account blocks tokens already copied off it, which
# detaching the account does not. Granted on that one account, never on the
# project, and without the permission to enable it again: that is left to a
# person. (The remediate role below can edit this project's IAM policy, so this
# limits mistakes, not a compromised handler. ADR-0008 covers that trade-off.)
resource "google_project_iam_custom_role" "disable_vm_sa" {
  project     = local.app_project
  role_id     = "lzIncidentDisableVmSa"
  title       = "Incident: disable the quarantined VM's service account"
  description = "Read and disable one service account. No enable, no keys, no tokens."
  permissions = [
    "iam.serviceAccounts.disable",
    "iam.serviceAccounts.get",
  ]
}

resource "google_service_account_iam_member" "disable_vm_sa" {
  for_each = local.vm_sa == "" ? {} : { vm = local.vm_sa }

  service_account_id = "projects/${local.app_project}/serviceAccounts/${each.value}"
  role               = google_project_iam_custom_role.disable_vm_sa.name
  member             = google_service_account.incident.member
}

# Event remediation, one custom role per project in scope. setIamPolicy is the
# sharpest permission the handler holds: with it the handler could grant
# itself anything in these projects. The code only ever removes primitive-role
# human members, the mutating step is dry-run by default, and ADR-0008 records
# the trade-off against an IAM deny policy.
resource "google_project_iam_custom_role" "remediate" {
  for_each = local.remediate

  project     = each.value.project_id
  role_id     = "lzIncidentRemediate"
  title       = "Incident: event remediation"
  description = "Disable an open VPC firewall rule; remove a standing human owner or editor."
  permissions = [
    "compute.firewalls.get",
    "compute.firewalls.update",
    "compute.globalOperations.get",
    "compute.networks.updatePolicy",
    "resourcemanager.projects.getIamPolicy",
    "resourcemanager.projects.setIamPolicy",
  ]
}

resource "google_project_iam_member" "remediate" {
  for_each = local.remediate

  project = each.value.project_id
  role    = google_project_iam_custom_role.remediate[each.key].name
  member  = google_service_account.incident.member
}

resource "google_project_iam_member" "incident" {
  for_each = {
    secret_age   = google_project_iam_custom_role.secret_age.name
    quarantine   = google_project_iam_custom_role.quarantine.name
    gke_resize   = google_project_iam_custom_role.gke_resize.name
    sql_failover = google_project_iam_custom_role.sql_failover.name
    web_heal     = google_project_iam_custom_role.web_heal.name
  }

  project = local.app_project
  role    = each.value
  member  = google_service_account.incident.member
}

# Binding the quarantine tag needs tagUser on that one tag value, and the
# create-binding permission on the instance (the custom role above).
resource "google_tags_tag_value_iam_member" "incident" {
  tag_value = local.tag_value
  role      = "roles/resourcemanager.tagUser"
  member    = google_service_account.incident.member
}

# ---- topics -------------------------------------------------------------------

data "google_kms_crypto_key" "telemetry" {
  name     = "telemetry"
  key_ring = "projects/${local.logging_project}/locations/${var.region}/keyRings/telemetry"
}

resource "google_pubsub_topic" "ops_alerts" {
  project      = local.logging_project
  name         = "ops-alerts"
  kms_key_name = data.google_kms_crypto_key.telemetry.id
}

# The grant that lets Monitoring publish to this topic lives in observability/,
# after the channel that creates Monitoring's notification service agent.

# ---- the service --------------------------------------------------------------

check "image_is_from_this_repository" {
  assert {
    condition     = var.image == "" || local.deploy
    error_message = "The image is not from this session's repository, so no service is deployed. Run make build-incident, then make deploy-incident."
  }
}

resource "google_cloud_run_v2_service" "incident" {
  count = local.deploy ? 1 : 0

  project             = local.logging_project
  name                = "incident-handler"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_INTERNAL_ONLY"
  deletion_protection = false

  template {
    service_account = google_service_account.incident.email
    timeout         = "580s" # under the ack deadline below; app/handler.py budgets against it

    # One instance at a time: a quarantine must not race itself on redelivery.
    scaling {
      min_instance_count = 0
      max_instance_count = 1
    }

    containers {
      image = var.image

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }

      env {
        name  = "DRY_RUN"
        value = tostring(var.dry_run)
      }
      env {
        name  = "APP_PROJECT_ID"
        value = local.app_project
      }
      env {
        name  = "APP_PROJECT_NUMBER"
        value = tostring(local.app.number)
      }
      env {
        name  = "QUARANTINE_LABEL"
        value = var.quarantine_label
      }
      env {
        name  = "QUARANTINE_TAG_VALUE"
        value = local.tag_value
      }
      env {
        name  = "QUARANTINE_SERVICE_ACCOUNT"
        value = local.vm_sa
      }
      env {
        name  = "GKE_CLUSTER"
        value = local.gke_cluster
      }
      env {
        name  = "GKE_LOCATION"
        value = local.gke_location
      }
      env {
        name  = "GKE_NODE_POOL"
        value = var.gke_node_pool
      }
      env {
        name  = "GKE_MAX_NODES"
        value = tostring(var.gke_max_nodes)
      }
      env {
        name  = "SECRET_MAX_AGE_DAYS"
        value = tostring(var.secret_max_age_days)
      }
      env {
        name  = "SQL_FAILOVER_LIVE"
        value = tostring(var.sql_failover_live)
      }
      env {
        name  = "SQL_INSTANCE"
        value = local.sql_instance
      }
      env {
        name  = "REMEDIATE_PROJECTS"
        value = join(",", flatten([for p in values(local.remediate) : [p.project_id, tostring(p.number)]]))
      }
      env {
        name  = "WEB_MIN_REPLICAS"
        value = tostring(var.web_min_replicas)
      }
      # The grants for this one are in slo/, next to the service.
      env {
        name  = "RELEASE_SERVICE"
        value = "orders-api"
      }
      env {
        name  = "RELEASE_LOCATION"
        value = var.region
      }
      env {
        name  = "ACTIONS_PROJECT"
        value = local.logging_project
      }
      env {
        name  = "ACTIONS_DATABASE"
        value = google_firestore_database.actions.name
      }
    }
  }

  depends_on = [
    google_project_iam_member.action_store,
    google_project_iam_member.incident,
    google_project_iam_member.remediate,
    google_service_account_iam_member.disable_vm_sa,
    google_tags_tag_value_iam_member.incident,
  ]
}

# The one invoker. Granted on this service only, never project-wide, never to
# allUsers or allAuthenticatedUsers.
resource "google_cloud_run_v2_service_iam_member" "invoker" {
  count = local.deploy ? 1 : 0

  project  = local.logging_project
  location = var.region
  name     = google_cloud_run_v2_service.incident[0].name
  role     = "roles/run.invoker"
  member   = google_service_account.invoker.member
}

# ---- push subscriptions -------------------------------------------------------

locals {
  routes = {
    scc     = { topic = local.gov.findings_topic, path = "/scc" }
    ops     = { topic = google_pubsub_topic.ops_alerts.id, path = "/ops" }
    asset   = { topic = local.gov.asset_history.topic, path = "/asset" }
    budget  = { topic = local.gov.budget_topic, path = "/budget" }
    approve = { topic = google_pubsub_topic.approvals.id, path = "/approve" }
  }
}

resource "google_pubsub_subscription" "incident" {
  for_each = local.deploy ? local.routes : {}

  project = local.logging_project
  name    = "incident-${each.key}"
  topic   = each.value.topic

  # A quarantine suspends a VM and waits for its snapshots, which can take minutes.
  # 600 is the most Pub/Sub allows, and longer than the service's own timeout, so
  # a message is never redelivered while its first run is still working.
  ack_deadline_seconds       = 600
  message_retention_duration = "86400s"

  expiration_policy {
    ttl = ""
  }

  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "300s"
  }

  push_config {
    push_endpoint = "${google_cloud_run_v2_service.incident[0].uri}${each.value.path}"

    oidc_token {
      service_account_email = google_service_account.invoker.email
      audience              = google_cloud_run_v2_service.incident[0].uri
    }
  }

  depends_on = [
    google_cloud_run_v2_service_iam_member.invoker,
    google_service_account_iam_member.pubsub_signs_push,
  ]
}

# ---- secret age check ---------------------------------------------------------
#
# Daily. The second job exists so the alert can be proved without waiting 90
# days: its body sets the limit to -1, so every secret with a value is "stale".
# Its yearly schedule never fires on its own; make test-secrets runs it.

resource "google_cloud_scheduler_job" "secret_age" {
  for_each = local.deploy ? {
    daily = { schedule = "0 6 * * *", limit = var.secret_max_age_days }
    proof = { schedule = "0 0 1 1 *", limit = -1 }
  } : {}

  project   = local.logging_project
  region    = var.region
  name      = "secret-age-${each.key}"
  schedule  = each.value.schedule
  time_zone = "UTC"

  description = each.key == "proof" ? "Proof run for the stale-secret alert (limit -1). Run by make test-secrets, never on a schedule." : "Flag any secret whose newest enabled version is older than ${var.secret_max_age_days} days."

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.incident[0].uri}/secret-age"
    headers     = { "Content-Type" = "application/json" }
    body        = base64encode(jsonencode({ max_age_days = each.value.limit }))

    oidc_token {
      service_account_email = google_service_account.invoker.email
      audience              = google_cloud_run_v2_service.incident[0].uri
    }
  }

  depends_on = [google_cloud_run_v2_service_iam_member.invoker]
}
