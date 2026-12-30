variable "seed_project_id" {
  description = "Seed project (bootstrap output). Quota project for every call."
  type        = string
}

variable "terraform_service_account" {
  description = "sa-terraform email (bootstrap output). This root applies as it."
  type        = string
}

variable "state_bucket" {
  description = "State bucket (bootstrap output), read for the other roots' outputs."
  type        = string
}

variable "env" {
  description = "Environment whose app project and restricted host project are monitored."
  type        = string
  default     = "prod"
}

variable "region" {
  type    = string
  default = "us-central1"
}

variable "ops_alert_email" {
  description = "Email for operational alerts (GKE, Cloud SQL, NAT, firewall, management VM). Separate from the security channel in terraform/monitoring.tf. Empty skips the channel and the policies have no recipient."
  type        = string
  default     = ""
}

variable "mgmt_vm_name" {
  description = "Management VM the uptime and patch alerts watch (compute output). Set enable_mgmt_vm_alerts=false when compute is not deployed."
  type        = string
  default     = "prod-mgmt"
}

variable "enable_mgmt_vm_alerts" {
  description = "Alert on management VM uptime and OS Config failures. The VM is hourly, so turn this off when compute is down or the uptime alert fires on purpose."
  type        = bool
  default     = true
}

variable "enable_scc_alerts" {
  description = "Alert when a finding reaches the SCC Pub/Sub topic. Needs enable_scc_notifications in terraform/, and SCC org activation, which is console-only (no CLI or API path exists), so this defaults off."
  type        = bool
  default     = false
}

variable "egress_deny_threshold" {
  description = "Denied egress connections per 5 minutes that count as a spike."
  type        = number
  default     = 20
}

variable "enable_incident_channel" {
  description = "Also publish the GKE node-not-ready and Cloud SQL down alerts to the incident handler's topic. Needs the incident root deployed first (its ops-alerts topic and Monitoring's publish grant)."
  type        = bool
  default     = false
}

variable "enable_edge_uptime" {
  description = "Uptime check on the edge's anycast IP and the lz-ops-edge-uptime alert (routed to the incident handler's web self-heal when enable_incident_channel is also true). Needs edge/ deployed and the Ingress serving."
  type        = bool
  default     = false
}

variable "enable_triage_routing" {
  description = "Publish the GKE, Cloud SQL, NAT, firewall, management VM and edge alerts, not only the three with a runbook, to the incident topic so incident-triage can group them. Needs enable_incident_channel here and enable_triage in incident/. Does nothing on its own."
  type        = bool
  default     = false
}

variable "enable_orders_alert" {
  description = "The lz-ops-orders-api-errors alert (routed to the incident handler's release rollback when enable_incident_channel is also true). Needs slo/ deployed."
  type        = bool
  default     = false
}

variable "orders_error_percent" {
  description = "Share of orders-api requests failing with 5xx over 5 minutes that opens the alert."
  type        = number
  default     = 5
}

variable "orders_min_requests" {
  description = "Requests in those 5 minutes below which the share means nothing."
  type        = number
  default     = 50
}

variable "one_email_per_incident" {
  description = "Email once per incident, with the likely first service and the recent changes, instead of once per alert. A new email follows only when it gets more severe or a critical alert opens on another service. Needs enable_incident_channel and enable_triage_routing here, and enable_triage in incident/. lz-ops-triage-stalled and lz-ops-triage-gap email if triage stops working."
  type        = bool
  default     = false

  validation {
    condition     = !var.one_email_per_incident || (var.enable_incident_channel && var.enable_triage_routing && var.ops_alert_email != "")
    error_message = "one_email_per_incident needs enable_incident_channel, enable_triage_routing and ops_alert_email. Without them the alerts would reach nobody."
  }
}
