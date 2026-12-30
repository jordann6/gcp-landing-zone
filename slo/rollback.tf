# What the incident handler may do to orders-api: move its traffic to an earlier
# release (incident/app/handler.py, release_rollback), after a person approves.
#
# Off by default: the handler's account exists only while incident/ is deployed.
#
# Cloud Run has no permission for traffic alone. services.update plus actAs on
# the runtime account is also enough to deploy an image to this one service, as
# an account that holds no grants. ADR-0013 records that.

locals {
  rollback = var.enable_rollback && local.deploy ? { rollback = true } : {}
  handler  = "serviceAccount:sa-incident@${local.gov.logging_project_id}.iam.gserviceaccount.com"
}

resource "google_project_iam_custom_role" "rollback" {
  for_each = local.rollback

  project     = local.project
  role_id     = "lzIncidentRollback"
  title       = "Incident: roll back a release"
  description = "Read a Cloud Run service and change it. Bound on orders-api only."
  permissions = [
    "run.services.get",
    "run.services.update",
  ]
}

resource "google_cloud_run_v2_service_iam_member" "rollback" {
  for_each = local.rollback

  project  = local.project
  location = var.region
  name     = google_cloud_run_v2_service.orders[0].name
  role     = google_project_iam_custom_role.rollback[each.key].name
  member   = local.handler
}

resource "google_service_account_iam_member" "rollback" {
  for_each = local.rollback

  service_account_id = google_service_account.orders.name
  role               = "roles/iam.serviceAccountUser"
  member             = local.handler
}

# Read-only, on the project: which releases exist, and how each one did.
resource "google_project_iam_custom_role" "release_history" {
  for_each = local.rollback

  project     = local.project
  role_id     = "lzIncidentReleaseHistory"
  title       = "Incident: release history"
  description = "List Cloud Run revisions and read request metrics."
  permissions = [
    "monitoring.timeSeries.list",
    "run.revisions.get",
    "run.revisions.list",
  ]
}

resource "google_project_iam_member" "release_history" {
  for_each = local.rollback

  project = local.project
  role    = google_project_iam_custom_role.release_history[each.key].name
  member  = local.handler
}
