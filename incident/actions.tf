# Action levels and approvals for the handler (app/actions.yaml, ADR-0012).
#
#   alert -> handler -> request in this database -> log entry -> email with an ID
#   make approve ID=... -> decision written by that person -> approvals topic
#                       -> handler reads both, checks the live state, acts once
#
# The person writes the approval into the database under their own login, because
# Firestore writes a Data Access audit log and Pub/Sub does not log a publish.
# The message only tells the handler to go and look.
#
# A database apart from incident-triage's. Triage reads text an attacker can
# write, and its role is conditioned on "(default)", so it cannot reach this one.
# The free quota covers only the first database created in a project, so one of
# the two bills per operation: a few dozen here in a session, far below one cent.
#
# The handler and the approvers hold the same two write permissions, since IAM
# cannot tell collections apart. The handler could therefore write a decision
# itself. It already holds the permissions the decision would unlock, so the
# approval guards against a wrong action, not against a compromised handler. The
# same goes for whoever can impersonate sa-terraform, though the audit log then
# names the service account, which makes it visible.

resource "google_firestore_database" "actions" {
  project     = local.logging_project
  name        = "incident-actions"
  location_id = var.region
  type        = "FIRESTORE_NATIVE"

  # Session teardown has to be able to remove it. The ID cannot be reused for
  # about 5 minutes afterwards, so an immediate re-apply fails until then.
  delete_protection_state = "DELETE_PROTECTION_DISABLED"
  deletion_policy         = "DELETE"

  depends_on = [google_project_service.logging]
}

locals {
  action_database = "resource.name == \"projects/${local.logging_project}/databases/${google_firestore_database.actions.name}\""
}

# No delete, so neither side can erase what was asked or answered.
resource "google_project_iam_custom_role" "action_store" {
  project     = local.logging_project
  role_id     = "lzIncidentActionStore"
  title       = "Incident handler: action records"
  description = "Read, create and update Firestore documents in transactions. No delete."
  permissions = [
    "datastore.databases.get",
    "datastore.entities.create",
    "datastore.entities.get",
    "datastore.entities.update",
  ]
}

resource "google_project_iam_member" "action_store" {
  project = local.logging_project
  role    = google_project_iam_custom_role.action_store.name
  member  = google_service_account.incident.member

  condition {
    title       = "action-database-only"
    description = "Only the database that holds action records."
    expression  = local.action_database
  }
}

# ---- the people who may approve -----------------------------------------------

# No update: an approver cannot change what a request says, only answer it.
resource "google_project_iam_custom_role" "approver" {
  project     = local.logging_project
  role_id     = "lzIncidentApprover"
  title       = "Incident approver"
  description = "Read an action request and create the decision for it."
  permissions = [
    "datastore.entities.create",
    "datastore.entities.get",
  ]
}

resource "google_project_iam_member" "approver" {
  for_each = toset(var.approvers)

  project = local.logging_project
  role    = google_project_iam_custom_role.approver.name
  member  = each.value

  condition {
    title       = "action-database-only"
    description = "Only the database that holds action records."
    expression  = local.action_database
  }
}

# Firestore refuses a person's own credentials without a quota project.
resource "google_project_iam_member" "approver_quota" {
  for_each = toset(var.approvers)

  project = local.logging_project
  role    = "roles/serviceusage.serviceUsageConsumer"
  member  = each.value
}

resource "google_pubsub_topic" "approvals" {
  project      = local.logging_project
  name         = "incident-approvals"
  kms_key_name = data.google_kms_crypto_key.telemetry.id
}

resource "google_pubsub_topic_iam_member" "approver" {
  for_each = toset(var.approvers)

  project = local.logging_project
  topic   = google_pubsub_topic.approvals.name
  role    = "roles/pubsub.publisher"
  member  = each.value
}

check "someone_can_approve" {
  assert {
    condition     = var.dry_run || length(var.approvers) > 0
    error_message = "The handler is live and approvers is empty, so a node resize or failover can be requested but never approved."
  }
}
