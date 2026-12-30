# Operational alert policies, all in the logging project (the scoping project),
# all to one ops channel that is separate from the security channel.

resource "google_monitoring_notification_channel" "ops" {
  count = var.ops_alert_email == "" ? 0 : 1

  project      = local.logging_project
  display_name = "Landing zone ops alerts"
  type         = "email"

  labels = {
    email_address = var.ops_alert_email
  }

  depends_on = [google_monitoring_monitored_project.scope]
}

# ---- incident runbook channel -----------------------------------------------
#
# Three policies also publish to the ops-alerts topic, whose push subscription
# (incident/) runs the remediation. Off by default: the topic and handler only
# exist while the incident root is deployed, and it is destroyed after this one.
#
# With enable_triage_routing also on, the other lz-ops policies publish there
# too, so incident-triage can group them. The handler receives them as well and
# skips any policy it has no runbook for, so this adds no action.
#
# The policies in handler_log_policies never publish. They count the handler's
# own log lines, so routing them back to a service that logs what it receives
# leaves one loose log filter between an alert and a loop. They also report the
# platform's own activity, not a service failing. Email still carries them. The
# SCC finding policy (security.tf) stays out too: it is a security signal, and
# findings already reach the handler on their own route.

locals {
  incident_policies    = ["gke-node-not-ready", "sql-instance-down", "edge-uptime"]
  handler_log_policies = ["budget-threshold", "quarantine-incomplete", "remediation-applied", "stale-secret"]

  # Shown in the email subject, so a VM that may not be contained stands out from
  # routine change notices. Policies not listed here carry no severity.
  severities = { "quarantine-incomplete" = "CRITICAL" }

  # Empty unless both switches are on.
  triage_channels = var.enable_triage_routing ? google_monitoring_notification_channel.incident[*].id : []

  # Email for the policies that reach incident-triage. With one email per incident
  # on, triage sends it (triage.tf), and these only publish.
  routed_email = var.one_email_per_incident ? [] : google_monitoring_notification_channel.ops[*].id
}

resource "google_monitoring_notification_channel" "incident" {
  count = var.enable_incident_channel ? 1 : 0

  project      = local.logging_project
  display_name = "Landing zone incident runbooks"
  type         = "pubsub"

  labels = {
    topic = data.terraform_remote_state.incident[0].outputs.ops_topic
  }

  depends_on = [google_monitoring_monitored_project.scope]
}

# Monitoring publishes as its own notification service agent, which only exists
# once a Pub/Sub channel has been created, so the grant follows the channel.
resource "google_pubsub_topic_iam_member" "monitoring_publishes" {
  count = var.enable_incident_channel ? 1 : 0

  project = local.logging_project
  topic   = split("/", data.terraform_remote_state.incident[0].outputs.ops_topic)[3]
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:service-${local.gov.logging_project_number}@gcp-sa-monitoring-notification.iam.gserviceaccount.com"

  depends_on = [google_monitoring_notification_channel.incident]
}

# ---- log-based metrics -------------------------------------------------------
#
# User-defined counters in the project that owns the logs. The metrics scope
# makes them readable from the logging project.

resource "google_logging_metric" "ngfw_egress_deny" {
  project = local.host.project_id
  name    = "lz-ngfw-egress-deny"
  filter  = <<-EOT
    logName="projects/${local.host.project_id}/logs/compute.googleapis.com%2Ffirewall"
    AND jsonPayload.disposition="DENIED"
    AND jsonPayload.rule_details.direction="EGRESS"
  EOT

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }
}

resource "google_logging_metric" "sql_failover" {
  project = local.app.project_id
  name    = "lz-sql-failover"
  filter  = <<-EOT
    resource.type="cloudsql_database"
    AND protoPayload.methodName:"failover"
  EOT

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }
}

resource "google_logging_metric" "patch_failure" {
  count = var.enable_mgmt_vm_alerts ? 1 : 0

  project = local.app.project_id
  name    = "lz-osconfig-failure"
  filter  = <<-EOT
    logName:"osconfig.googleapis.com"
    AND severity>=ERROR
  EOT

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }
}

# The incident handler's daily age check logs stale_secret per old secret. Only
# exists while the incident root is deployed.
resource "google_logging_metric" "stale_secret" {
  count = var.enable_incident_channel ? 1 : 0

  project = local.logging_project
  name    = "lz-stale-secret"
  filter  = <<-EOT
    resource.type="cloud_run_revision"
    AND resource.labels.service_name="incident-handler"
    AND jsonPayload.event="stale_secret"
  EOT

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }
}

# ---- threshold policies ------------------------------------------------------

locals {
  # filter is the metric selector. aligner and period shape the series. A policy
  # fires when threshold is crossed for duration.
  threshold_alerts = merge(
    {
      "gke-node-not-ready" = {
        description = "A GKE node reports Ready=False or Unknown for 5 minutes."
        filter      = "metric.type=\"kubernetes.io/node/status_condition\" AND resource.type=\"k8s_node\" AND metric.labels.condition=\"Ready\" AND metric.labels.status!=\"True\""
        aligner     = "ALIGN_COUNT_TRUE"
        period      = "60s"
        comparison  = "COMPARISON_GT"
        threshold   = 0
        duration    = "300s"
      }
      "gke-container-restarts" = {
        description = "A container restarted more than 3 times in 10 minutes (crash loop)."
        filter      = "metric.type=\"kubernetes.io/container/restart_count\" AND resource.type=\"k8s_container\""
        aligner     = "ALIGN_DELTA"
        period      = "600s"
        comparison  = "COMPARISON_GT"
        threshold   = 3
        duration    = "0s"
      }
      "sql-cpu-high" = {
        description = "Cloud SQL CPU above 80% for 10 minutes."
        filter      = "metric.type=\"cloudsql.googleapis.com/database/cpu/utilization\" AND resource.type=\"cloudsql_database\""
        aligner     = "ALIGN_MEAN"
        period      = "60s"
        comparison  = "COMPARISON_GT"
        threshold   = 0.8
        duration    = "600s"
      }
      "sql-disk-high" = {
        description = "Cloud SQL disk above 85% full."
        filter      = "metric.type=\"cloudsql.googleapis.com/database/disk/utilization\" AND resource.type=\"cloudsql_database\""
        aligner     = "ALIGN_MEAN"
        period      = "60s"
        comparison  = "COMPARISON_GT"
        threshold   = 0.85
        duration    = "300s"
      }
      "sql-replication-lag" = {
        description = "Cloud SQL replica more than 60 seconds behind. Silent while the cross-region replica is off."
        filter      = "metric.type=\"cloudsql.googleapis.com/database/replication/replica_lag\" AND resource.type=\"cloudsql_database\""
        aligner     = "ALIGN_MEAN"
        period      = "60s"
        comparison  = "COMPARISON_GT"
        threshold   = 60
        duration    = "300s"
      }
      "sql-instance-down" = {
        description = "The Cloud SQL primary reports not up for 3 minutes. Triggers the failover runbook (incident/) when enabled."
        filter      = "metric.type=\"cloudsql.googleapis.com/database/up\" AND resource.type=\"cloudsql_database\""
        aligner     = "ALIGN_MEAN"
        period      = "60s"
        comparison  = "COMPARISON_LT"
        threshold   = 1
        duration    = "180s"
      }
      "sql-failover" = {
        description = "A Cloud SQL failover operation ran."
        filter      = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.sql_failover.name}\" AND resource.type=\"cloudsql_database\""
        aligner     = "ALIGN_SUM"
        period      = "60s"
        comparison  = "COMPARISON_GT"
        threshold   = 0
        duration    = "0s"
      }
      "nat-port-exhaustion" = {
        description = "Cloud NAT dropped packets for lack of ports or addresses."
        filter      = "metric.type=\"router.googleapis.com/nat/dropped_sent_packets_count\" AND resource.type=\"nat_gateway\" AND metric.labels.reason=\"OUT_OF_RESOURCES\""
        aligner     = "ALIGN_SUM"
        period      = "60s"
        comparison  = "COMPARISON_GT"
        threshold   = 0
        duration    = "0s"
      }
      "nat-allocation-failed" = {
        description = "Cloud NAT could not allocate a port for a connection."
        filter      = "metric.type=\"router.googleapis.com/nat/nat_allocation_failed\" AND resource.type=\"nat_gateway\""
        aligner     = "ALIGN_COUNT_TRUE"
        period      = "60s"
        comparison  = "COMPARISON_GT"
        threshold   = 0
        duration    = "0s"
      }
      "ngfw-egress-deny-spike" = {
        description = "More than ${var.egress_deny_threshold} denied egress connections in 5 minutes on the restricted host project."
        filter      = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.ngfw_egress_deny.name}\" AND resource.type=\"gce_subnetwork\""
        aligner     = "ALIGN_SUM"
        period      = "300s"
        comparison  = "COMPARISON_GT"
        threshold   = var.egress_deny_threshold
        duration    = "0s"
      }
    },
    var.enable_incident_channel ? {
      "budget-threshold" = {
        description = "A billing budget crossed an actual or forecast threshold (incident/ /budget route)."
        filter      = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.handler_event["budget-threshold"].name}\" AND resource.type=\"cloud_run_revision\""
        aligner     = "ALIGN_SUM"
        period      = "300s"
        comparison  = "COMPARISON_GT"
        threshold   = 0
        duration    = "0s"
      }
      "quarantine-incomplete" = {
        description = "A VM quarantine did not finish: containment is PARTIAL or FAILED, evidence is missing, or the run errored. It is retried for up to a day. Read jsonPayload.containment in the handler's quarantine_incomplete log entry (incident/ /scc route, ADR-0011)."
        filter      = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.handler_event["quarantine-incomplete"].name}\" AND resource.type=\"cloud_run_revision\""
        aligner     = "ALIGN_SUM"
        period      = "60s"
        comparison  = "COMPARISON_GT"
        threshold   = 0
        duration    = "0s"
      }
      "remediation-applied" = {
        description = "Event remediation changed a firewall rule or an IAM policy (incident/ /asset route, live mode)."
        filter      = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.handler_event["remediation-applied"].name}\" AND resource.type=\"cloud_run_revision\""
        aligner     = "ALIGN_SUM"
        period      = "60s"
        comparison  = "COMPARISON_GT"
        threshold   = 0
        duration    = "0s"
      }
      "stale-secret" = {
        description = "A secret's newest enabled version is older than the limit (daily age check in incident/)."
        filter      = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.stale_secret[0].name}\" AND resource.type=\"cloud_run_revision\""
        aligner     = "ALIGN_SUM"
        period      = "300s"
        comparison  = "COMPARISON_GT"
        threshold   = 0
        duration    = "0s"
      }
    } : {},
    var.enable_mgmt_vm_alerts ? {
      "mgmt-vm-patch-failure" = {
        description = "OS Config logged an error on the management VM (patch job or agent failure)."
        filter      = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.patch_failure[0].name}\" AND resource.type=\"gce_instance\""
        aligner     = "ALIGN_SUM"
        period      = "300s"
        comparison  = "COMPARISON_GT"
        threshold   = 0
        duration    = "0s"
      }
    } : {},
  )
}

# Handler events beyond the stale-secret check, one counter each.
resource "google_logging_metric" "handler_event" {
  for_each = var.enable_incident_channel ? {
    "budget-threshold" = "jsonPayload.event=\"budget_threshold\""
    # The second half catches a run that broke before it could report.
    "quarantine-incomplete" = "(jsonPayload.event=\"quarantine_incomplete\" OR (jsonPayload.event=\"failed\" AND jsonPayload.route=\"/scc\"))"
    "remediation-applied"   = "jsonPayload.event=\"handled\" AND jsonPayload.action=~\"^remediate_\" AND jsonPayload.dry_run=false"
  } : {}

  project = local.logging_project
  name    = "lz-${each.key}"
  filter  = <<-EOT
    resource.type="cloud_run_revision"
    AND resource.labels.service_name="incident-handler"
    AND ${each.value}
  EOT

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }
}

resource "google_monitoring_alert_policy" "threshold" {
  for_each = local.threshold_alerts

  project      = local.logging_project
  display_name = "lz-ops-${each.key}"
  combiner     = "OR"
  severity     = lookup(local.severities, each.key, null)

  conditions {
    display_name = each.value.description

    condition_threshold {
      filter          = each.value.filter
      comparison      = each.value.comparison
      threshold_value = each.value.threshold
      duration        = each.value.duration

      aggregations {
        alignment_period   = each.value.period
        per_series_aligner = each.value.aligner
      }

      trigger {
        count = 1
      }
    }
  }

  notification_channels = concat(
    contains(local.handler_log_policies, each.key) ? google_monitoring_notification_channel.ops[*].id : local.routed_email,
    contains(local.incident_policies, each.key) ? google_monitoring_notification_channel.incident[*].id : (
      contains(local.handler_log_policies, each.key) ? [] : local.triage_channels
    ),
  )

  documentation {
    content   = each.value.description
    mime_type = "text/markdown"
  }

  depends_on = [google_monitoring_monitored_project.scope]
}

# ---- a person is needed -------------------------------------------------------
#
# These match the log entry itself instead of counting it, so the email carries
# the request ID and does not wait for a new log-based metric to become usable.
# Each distinct set of labels notifies separately, up to 20 a day per policy, so
# labels hold short fixed text, resource names and counts. Error text and anything
# from the alert stays in the log entry.
#
# Email only. Like handler_log_policies, they must not publish to the topic the
# handler reads.

resource "google_monitoring_alert_policy" "person_needed" {
  for_each = var.enable_incident_channel ? {
    "approval-needed" = {
      severity = "WARNING"
      labels   = ["request", "what", "reason", "expires"]
      content  = <<-EOT
        The handler wants to: $${log.extracted_label.what}

        Why it asks: $${log.extracted_label.reason}. Expires: $${log.extracted_label.expires}

        To allow it, from the repository: `make approve ID=$${log.extracted_label.request}`

        Do nothing to refuse. The request is cancelled if the alert clears.
      EOT
    }
    "action-blocked" = {
      severity = "ERROR"
      labels   = ["action", "reason"]
      content  = <<-EOT
        An action did not run, or its result is unknown: $${log.extracted_label.action}

        $${log.extracted_label.reason}

        An approved change that started is never retried, so check the resource by
        hand. The cause is jsonPayload.detail in the handler's action_blocked log entry.
      EOT
    }
  } : {}

  project      = local.logging_project
  display_name = "lz-ops-${each.key}"
  combiner     = "OR"
  severity     = each.value.severity

  conditions {
    display_name = each.key

    condition_matched_log {
      filter           = <<-EOT
        resource.type="cloud_run_revision"
        AND resource.labels.service_name="incident-handler"
        AND jsonPayload.event="${replace(each.key, "-", "_")}"
      EOT
      label_extractors = { for l in each.value.labels : l => "EXTRACT(jsonPayload.${l})" }
    }
  }

  alert_strategy {
    auto_close = "1800s"

    notification_rate_limit {
      period = "300s"
    }
  }

  notification_channels = google_monitoring_notification_channel.ops[*].id

  documentation {
    content   = each.value.content
    mime_type = "text/markdown"
  }

  depends_on = [google_monitoring_monitored_project.scope]
}

# ---- management VM uptime ----------------------------------------------------

resource "google_monitoring_alert_policy" "mgmt_uptime" {
  for_each = var.enable_mgmt_vm_alerts ? { "mgmt-vm-down" = var.mgmt_vm_name } : {}

  project      = local.logging_project
  display_name = "lz-ops-${each.key}"
  combiner     = "OR"

  conditions {
    display_name = "No uptime reported by ${each.value} for 10 minutes."

    condition_absent {
      filter   = "metric.type=\"compute.googleapis.com/instance/uptime\" AND resource.type=\"gce_instance\" AND metadata.system_labels.name=\"${each.value}\""
      duration = "600s"

      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_RATE"
      }
    }
  }

  notification_channels = concat(
    local.routed_email,
    local.triage_channels,
  )

  documentation {
    content   = "The management VM stopped reporting uptime. Expected during a teardown, which is why this policy is destroyed first."
    mime_type = "text/markdown"
  }

  depends_on = [google_monitoring_monitored_project.scope]
}
