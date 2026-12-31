# One email per incident instead of one per alert (var.one_email_per_incident).
#
#   alert policies --> ops-alerts topic --> incident-triage --> log entry --> email
#
# The per-alert emails stop, so triage becomes the only way a person hears about
# those alerts. Three policies watch it from outside:
#
#   triage-stalled   alerts wait in Pub/Sub, whatever is wrong with the service
#   triage-gap       it could not read a message, or its subscription was deleted
#                    (then there is nothing left for triage-stalled to measure)
#   incident-emails  more emails were due than Google sends for one policy

locals {
  one_email = var.one_email_per_incident ? { on = true } : {}

  # A policy each, because Google allows 2 new log-match alerts a minute and 20
  # emails a day per policy: warnings must not use up what critical ones need.
  incident_levels = var.one_email_per_incident ? { critical = "=", warning = "!=" } : {}

  # incident_updated is left out: it adds nothing a person must act on.
  incident_emails = <<-EOT
    resource.type="cloud_run_revision"
    AND resource.labels.service_name="incident-triage"
    AND jsonPayload.event=("incident_opened" OR "incident_escalated" OR "incident_spread")
  EOT
}

resource "google_monitoring_alert_policy" "incident" {
  for_each = local.incident_levels

  project      = local.logging_project
  display_name = "lz-ops-incident-${each.key}"
  combiner     = "OR"
  severity     = upper(each.key)

  conditions {
    display_name = "incident"

    condition_matched_log {
      filter = "${trimspace(local.incident_emails)} AND jsonPayload.email.level${each.value}\"critical\""
      label_extractors = {
        for l in ["incident", "level", "sent", "first", "alerts", "searched", "suspect_1", "suspect_2", "suspect_3", "ai"] :
        l => "EXTRACT(jsonPayload.email.${l})"
      }
    }
  }

  alert_strategy {
    auto_close = "1800s"

    notification_rate_limit {
      period = "300s"
    }
  }

  notification_channels = google_monitoring_notification_channel.ops[*].id

  # Backticks, because who and what come from audit logs: inside them Markdown
  # makes no links or formatting. A mail app may still link a bare address.
  documentation {
    subject   = "[$${log.extracted_label.level}] $${log.extracted_label.first}: incident $${log.extracted_label.incident}"
    mime_type = "text/markdown"
    content   = <<-EOT
      Likely first service to fail: `$${log.extracted_label.first}`

      Alerts so far: `$${log.extracted_label.alerts}`

      AI summary (Gemini, can be wrong, nothing acts on it): `$${log.extracted_label.ai}`

      Recent changes (suspects, not a cause):

      1. `$${log.extracted_label.suspect_1}`
      2. `$${log.extracted_label.suspect_2}`
      3. `$${log.extracted_label.suspect_3}`

      `$${log.extracted_label.searched}`

      Alert sent `$${log.extracted_label.sent}`. Later alerts join this incident without another email, unless it gets more severe or a critical alert opens on another service.
    EOT
  }

  lifecycle {
    precondition {
      condition     = try(data.terraform_remote_state.incident[0].outputs.triage.ops_sub, null) != null
      error_message = "one_email_per_incident needs incident-triage deployed: apply incident/ with -var enable_triage=true first. Without it these alerts would reach nobody."
    }
  }

  depends_on = [google_monitoring_monitored_project.scope]
}

resource "google_monitoring_alert_policy" "triage_stalled" {
  for_each = local.one_email

  project      = local.logging_project
  display_name = "lz-ops-triage-stalled"
  combiner     = "OR"
  severity     = "CRITICAL"

  conditions {
    display_name = "An alert has waited more than 2 minutes for incident-triage."

    condition_threshold {
      filter          = "metric.type=\"pubsub.googleapis.com/subscription/oldest_unacked_message_age_by_region\" AND resource.type=\"pubsub_subscription\" AND resource.label.subscription_id=\"incident-triage\""
      comparison      = "COMPARISON_GT"
      threshold_value = 120
      duration        = "0s"

      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }

  alert_strategy {
    auto_close = "1800s"

    # One stuck message keeps this open, so say it again: others may be waiting.
    notification_channel_strategy {
      notification_channel_names = google_monitoring_notification_channel.ops[*].id
      renotify_interval          = "3600s"
    }
  }

  notification_channels = google_monitoring_notification_channel.ops[*].id

  documentation {
    content   = "Alerts are not reaching incident-triage, and one_email_per_incident is on, so nobody is told about them. Look at the open alerts in the logging project, then the triage_failed entries in the incident-triage log. To get an email per alert again, apply observability/ with -var one_email_per_incident=false."
    mime_type = "text/markdown"
  }

  depends_on = [google_monitoring_monitored_project.scope]
}

resource "google_monitoring_alert_policy" "triage_gap" {
  for_each = local.one_email

  project      = local.logging_project
  display_name = "lz-ops-triage-gap"
  combiner     = "OR"
  severity     = "CRITICAL"

  conditions {
    display_name = "incident-triage could not read a message, or lost its subscription"

    condition_matched_log {
      filter = <<-EOT
        (resource.type="cloud_run_revision" AND resource.labels.service_name="incident-triage" AND jsonPayload.event="skipped")
        OR (log_id("cloudaudit.googleapis.com/activity") AND protoPayload.methodName="google.pubsub.v1.Subscriber.DeleteSubscription" AND protoPayload.resourceName:"/subscriptions/incident-triage")
      EOT
    }
  }

  alert_strategy {
    auto_close = "1800s"

    notification_rate_limit {
      period = "3600s"
    }
  }

  notification_channels = google_monitoring_notification_channel.ops[*].id

  documentation {
    content   = "An alert may have reached nobody. Either incident-triage skipped a message it could not read, or its subscription was deleted, which happens when incident/ is applied without -var enable_triage=true. Look at the open alerts in the logging project. If triage is gone, apply incident/ with it, or observability/ with -var one_email_per_incident=false."
    mime_type = "text/markdown"
  }

  depends_on = [google_monitoring_monitored_project.scope]
}

resource "google_logging_metric" "incident_emails" {
  for_each = local.one_email

  project     = local.logging_project
  name        = "lz-incident-emails"
  description = "Incident emails due, by level."
  filter      = local.incident_emails

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"

    labels {
      key        = "level"
      value_type = "STRING"
    }
  }

  label_extractors = {
    level = "EXTRACT(jsonPayload.email.level)"
  }
}

resource "google_monitoring_alert_policy" "incident_emails" {
  for_each = local.one_email

  project      = local.logging_project
  display_name = "lz-ops-incident-emails"
  combiner     = "OR"
  severity     = "CRITICAL"

  # Google's limits for one policy, with some room under the daily one.
  dynamic "conditions" {
    for_each = { "2 in a minute" = { period = "60s", over = 2 }, "15 in a day" = { period = "86400s", over = 15 } }

    content {
      display_name = "More than ${conditions.key} incident emails due."

      condition_threshold {
        filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.incident_emails["on"].name}\" AND resource.type=\"cloud_run_revision\""
        comparison      = "COMPARISON_GT"
        threshold_value = conditions.value.over
        duration        = "0s"

        aggregations {
          alignment_period     = conditions.value.period
          per_series_aligner   = "ALIGN_DELTA"
          cross_series_reducer = "REDUCE_SUM"
          group_by_fields      = ["metric.label.level"]
        }
      }
    }
  }

  alert_strategy {
    auto_close = "1800s"
  }

  notification_channels = google_monitoring_notification_channel.ops[*].id

  documentation {
    content   = "Some incident emails may be missing: Google sends at most 2 new ones a minute and 20 a day for each level. Read the incident_opened, incident_escalated and incident_spread entries in the incident-triage log for the full list."
    mime_type = "text/markdown"
  }

  depends_on = [google_monitoring_monitored_project.scope]
}
