# orders-api is failing: the alert the incident system acts on.
#
# slo/ already pages on burn rate, but from the app project, inside the VPC-SC
# perimeter, and a policy there can only use channels there. Whether Monitoring
# may publish from inside to the ops-alerts topic outside is unverified. This
# policy reads the same metric through the metrics scope, like the GKE and Cloud
# SQL alerts, and uses the channel they use. The SLO pages stay as they are.
#
# PromQL, because one condition can then hold the error share and the traffic
# floor, and because such an alert closes by itself within about 10 minutes of the
# errors stopping, without waiting for auto_close.

locals {
  orders_requests = "run_googleapis_com:request_count{monitored_resource=\"cloud_run_revision\", project_id=\"${local.app.project_id}\", service_name=\"orders-api\""
}

resource "google_monitoring_alert_policy" "orders_errors" {
  count = var.enable_orders_alert ? 1 : 0

  project      = local.logging_project
  display_name = "lz-ops-orders-api-errors"
  combiner     = "OR"
  severity     = "CRITICAL"

  conditions {
    display_name = "More than ${var.orders_error_percent}% of orders-api requests failed over 5 minutes."

    condition_prometheus_query_language {
      query = join(" ", [
        "sum(increase(${local.orders_requests}, response_code_class=\"5xx\"}[5m]))",
        "/ sum(increase(${local.orders_requests}}[5m]))",
        "> ${var.orders_error_percent / 100}",
        "and sum(increase(${local.orders_requests}}[5m])) > ${var.orders_min_requests}",
      ])
      duration            = "0s"
      evaluation_interval = "30s"
      # A new project has no request_count yet, and the policy must still apply.
      disable_metric_validation = true
    }
  }

  notification_channels = concat(
    google_monitoring_notification_channel.ops[*].id,
    google_monitoring_notification_channel.incident[*].id,
  )

  documentation {
    content   = "orders-api is failing. If the current release is failing and under an hour old, and an earlier one was healthy, the handler asks for approval to roll back (make approve). Otherwise lz-ops-action-blocked says why it cannot."
    mime_type = "text/markdown"
  }

  depends_on = [google_monitoring_monitored_project.scope]
}
