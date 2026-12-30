output "ops_topic" {
  description = "Topic the Monitoring Pub/Sub channel (observability/) publishes to."
  value       = google_pubsub_topic.ops_alerts.id
}

output "repository" {
  description = "Image repository for scripts/build-incident.sh."
  value       = local.repository
}

output "service_account" {
  value = google_service_account.incident.email
}

output "handler" {
  description = "Deployed service, or null before the image exists."
  value = local.deploy ? {
    name          = google_cloud_run_v2_service.incident[0].name
    uri           = google_cloud_run_v2_service.incident[0].uri
    project       = local.logging_project
    region        = var.region
    dry_run       = var.dry_run
    scc_sub       = google_pubsub_subscription.incident["scc"].name
    ops_sub       = google_pubsub_subscription.incident["ops"].name
    scc_topic     = local.gov.findings_topic
    age_proof_job = google_cloud_scheduler_job.secret_age["proof"].name
  } : null
}

output "quarantine_tag_value" {
  value = local.tag_value
}

output "triage" {
  description = "Deployed triage service, or null when enable_triage is off or the image does not exist yet."
  value = var.enable_triage && local.deploy ? {
    name            = google_cloud_run_v2_service.triage["triage"].name
    uri             = google_cloud_run_v2_service.triage["triage"].uri
    project         = local.logging_project
    region          = var.region
    service_account = google_service_account.triage["triage"].email
    ops_sub         = google_pubsub_subscription.triage["triage"].name
    log_view        = "projects/${local.logging_project}/locations/${var.region}/buckets/${local.audit_bucket}/views/${local.audit_view}"
    database        = google_firestore_database.incidents["triage"].name
  } : null
}

output "actions" {
  description = "Where approvals live, for scripts/approve.sh."
  value = {
    project  = local.logging_project
    database = google_firestore_database.actions.name
    topic    = google_pubsub_topic.approvals.name
  }
}
