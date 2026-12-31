# Incident triage: group ops alerts and list recent changes. Read-only.
#
#   Ops alert   ops-alerts ---push---> /ops   one incident per service and
#                                             environment in Firestore, with the
#                                             recent changes from the audit log
#
# A second private service from the same image as the handler, with its own
# identity. The handler can change infrastructure and reads no logs. This one
# reads one log view and writes incident records, and holds no role on any
# workload, network or host project. Audit log text is written by whoever made
# the change, so the identity that reads it must not be one that can act on it.
#
# Off by default (var.enable_triage). The service and its subscription also need
# the image, the same two-step deploy as the handler.
#
# Perimeter: no change in network/. The service runs in the logging project,
# outside the VPC-SC perimeter, and so do the log bucket and the database.
# logging.googleapis.com and firestore.googleapis.com are not in
# restricted_services, so no ingress rule is needed. Restricting either API
# later would not block this path either, unless the logging project itself
# moved inside a perimeter.

locals {
  triage        = var.enable_triage ? { triage = true } : {}
  triage_deploy = var.enable_triage && local.deploy ? { triage = true } : {}
  summary       = var.enable_triage && var.enable_summary ? { summary = true } : {}

  # The bucket is terraform/logging.tf's google_logging_project_bucket_config.org.
  # That root has no output for it, so its fixed ID is repeated here.
  audit_bucket       = "org-audit"
  audit_view         = "incident-admin-activity"
  firestore_database = "(default)"
}

# firestore.googleapis.com is also on the seed's list (bootstrap), like every
# other API this root calls.
resource "google_project_service" "triage" {
  for_each = var.enable_triage ? toset([
    "firestore.googleapis.com",
    "logging.googleapis.com",
  ]) : toset([])

  project            = local.logging_project
  service            = each.value
  disable_on_destroy = false
}

resource "google_service_account" "triage" {
  for_each = local.triage

  project      = local.logging_project
  account_id   = "sa-incident-triage"
  display_name = "Incident triage (runtime, cannot act on infrastructure)"
  depends_on   = [google_project_service.logging]
}

# ---- what it may read: one view of the audit log ------------------------------
#
# The org-audit bucket holds every project's audit logs, Data Access included.
# The view exposes Admin Activity only, which is where releases, applies and
# config edits are recorded. Who read which secret stays out of reach. The
# bucket is fed by an organization sink, so this covers every project in the
# organization, not only this environment; the service filters by project.

resource "google_logging_log_view" "admin_activity" {
  for_each = local.triage

  parent      = "projects/${local.logging_project}"
  location    = var.region
  bucket      = local.audit_bucket
  name        = local.audit_view
  description = "Admin Activity audit logs only. Read by incident-triage."
  filter      = "LOG_ID(\"cloudaudit.googleapis.com/activity\")"

  depends_on = [google_project_service.triage]
}

# On the view's own IAM policy, never the project: at project level this role
# opens every view in every bucket. It is the only log role this identity has.
resource "google_logging_log_view_iam_member" "triage" {
  for_each = local.triage

  parent   = google_logging_log_view.admin_activity[each.key].parent
  location = google_logging_log_view.admin_activity[each.key].location
  bucket   = google_logging_log_view.admin_activity[each.key].bucket
  name     = google_logging_log_view.admin_activity[each.key].name
  role     = "roles/logging.viewAccessor"
  member   = google_service_account.triage[each.key].member
}

# ---- what it may write: incident records --------------------------------------
#
# The free quota (1 GiB, 50,000 reads and 20,000 writes a day) covers one
# database per project, the first one created. The handler's own database
# (actions.tf) usually is, so this one may bill per operation. TTL deletes are billed
# from the first one, so there is no TTL policy: the records go when the
# database does, at the end of the session. Point-in-time recovery and backups
# are off for the same reason.
#
# After a destroy the ID "(default)" cannot be reused for about 5 minutes, so an
# immediate re-apply fails until then.

resource "google_firestore_database" "incidents" {
  for_each = local.triage

  project     = local.logging_project
  name        = local.firestore_database
  location_id = var.region
  type        = "FIRESTORE_NATIVE"

  # Session teardown has to be able to remove it.
  delete_protection_state = "DELETE_PROTECTION_DISABLED"
  deletion_policy         = "DELETE"

  depends_on = [google_project_service.triage]
}

# roles/datastore.user also deletes documents and manages indexes. This does
# neither, so the service cannot erase an alert it recorded. databases.get is
# what beginTransaction and rollback check, and commit checks create and update.
# The service reads documents by name and never queries, so it cannot list.
resource "google_project_iam_custom_role" "triage_store" {
  for_each = local.triage

  project     = local.logging_project
  role_id     = "lzIncidentTriageStore"
  title       = "Incident triage: read and write incident records"
  description = "Read, create and update Firestore documents in transactions. No delete."
  permissions = [
    "datastore.databases.get",
    "datastore.entities.create",
    "datastore.entities.get",
    "datastore.entities.update",
  ]
}

resource "google_project_iam_member" "triage_store" {
  for_each = local.triage

  project = local.logging_project
  role    = google_project_iam_custom_role.triage_store[each.key].name
  member  = google_service_account.triage[each.key].member

  condition {
    title       = "incident-database-only"
    description = "Only the database that holds incident records."
    expression  = "resource.name == \"projects/${local.logging_project}/databases/${local.firestore_database}\""
  }
}

# ---- what it may ask: Gemini, for the email summary ---------------------------
#
# One permission, to send a prompt. No tuning, no stored prompts, no endpoints to
# manage. The handler's identity does not get it (ADR-0014).

resource "google_project_service" "summary" {
  for_each = local.summary

  project            = local.logging_project
  service            = "aiplatform.googleapis.com"
  disable_on_destroy = false
}

resource "google_project_iam_custom_role" "summary" {
  for_each = local.summary

  project     = local.logging_project
  role_id     = "lzIncidentSummary"
  title       = "Incident triage: ask Gemini"
  description = "Send a prompt to a model on Vertex AI. Nothing else."
  permissions = ["aiplatform.endpoints.predict"]
}

resource "google_project_iam_member" "summary" {
  for_each = local.summary

  project = local.logging_project
  role    = google_project_iam_custom_role.summary[each.key].name
  member  = google_service_account.triage["triage"].member
}

# ---- the service --------------------------------------------------------------

resource "google_cloud_run_v2_service" "triage" {
  for_each = local.triage_deploy

  project             = local.logging_project
  name                = "incident-triage"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_INTERNAL_ONLY"
  deletion_protection = false

  template {
    service_account = google_service_account.triage[each.key].email
    timeout         = "60s"

    # More than one instance is safe here, unlike the handler: grouping runs in
    # Firestore transactions, so two alerts arriving together still join one
    # incident.
    scaling {
      min_instance_count = 0
      max_instance_count = 3
    }

    containers {
      image   = var.image
      command = ["python"]
      args    = ["triage.py"]

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }

      env {
        name  = "TRIAGE_ENV"
        value = var.env
      }
      env {
        name  = "FIRESTORE_PROJECT"
        value = local.logging_project
      }
      env {
        name  = "FIRESTORE_DATABASE"
        value = google_firestore_database.incidents[each.key].name
      }
      env {
        name  = "AUDIT_LOG_VIEW"
        value = "projects/${local.logging_project}/locations/${var.region}/buckets/${local.audit_bucket}/views/${local.audit_view}"
      }
      # The app project and its Shared VPC hosts, IDs only. The view spans the
      # organization, so the lookup narrows itself to these.
      env {
        name  = "TRIAGE_PROJECTS"
        value = join(",", [for p in values(local.remediate) : p.project_id])
      }
      env {
        name  = "LOOKBACK_MINUTES"
        value = tostring(var.triage_lookback_minutes)
      }
      # Alerts this close together join one incident, and an incident stops
      # taking new alerts once it is this old.
      env {
        name  = "GROUP_WINDOW_SECONDS"
        value = "300"
      }
      env {
        name  = "GROUP_MAX_SECONDS"
        value = "1800"
      }
      # Empty turns summaries off.
      env {
        name  = "GEMINI_MODEL"
        value = var.enable_summary ? var.summary_model : ""
      }
    }
  }

  depends_on = [
    google_logging_log_view_iam_member.triage,
    google_project_iam_member.triage_store,
    google_project_iam_member.summary,
    google_project_service.summary,
  ]
}

# The same push identity as the handler, granted on this service only.
resource "google_cloud_run_v2_service_iam_member" "triage_invoker" {
  for_each = local.triage_deploy

  project  = local.logging_project
  location = var.region
  name     = google_cloud_run_v2_service.triage[each.key].name
  role     = "roles/run.invoker"
  member   = google_service_account.invoker.member
}

# A second subscription on the same topic, so each alert reaches both services
# and a failure in one does not hold up the other.
resource "google_pubsub_subscription" "triage" {
  for_each = local.triage_deploy

  project = local.logging_project
  name    = "incident-triage"
  topic   = google_pubsub_topic.ops_alerts.id

  ack_deadline_seconds       = 60
  message_retention_duration = "86400s"

  expiration_policy {
    ttl = ""
  }

  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "300s"
  }

  push_config {
    push_endpoint = "${google_cloud_run_v2_service.triage[each.key].uri}/ops"

    oidc_token {
      service_account_email = google_service_account.invoker.email
      audience              = google_cloud_run_v2_service.triage[each.key].uri
    }
  }

  depends_on = [
    google_cloud_run_v2_service_iam_member.triage_invoker,
    google_service_account_iam_member.pubsub_signs_push,
  ]
}
