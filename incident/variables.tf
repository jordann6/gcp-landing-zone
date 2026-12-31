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
  description = "Environment whose app project the handler acts on."
  type        = string
  default     = "prod"
}

variable "region" {
  type    = string
  default = "us-central1"
}

variable "image" {
  description = "Handler image by digest (written to image.auto.tfvars by scripts/build-incident.sh). Empty means the repository exists but no service is deployed yet."
  type        = string
  default     = ""
}

variable "dry_run" {
  description = "When true the handler decides and logs but changes nothing. Flip to false only to prove the live path, then back."
  type        = bool
  default     = true
}

variable "gke_node_pool" {
  type    = string
  default = "pool-default"
}

variable "gke_max_nodes" {
  description = "Ceiling for the node-pool resize runbook."
  type        = number
  default     = 3
}

variable "quarantine_label" {
  description = "key=value a VM must carry to be quarantine-eligible. The management VM is labeled role=mgmt in compute/."
  type        = string
  default     = "role=mgmt"
}

variable "sql_failover_live" {
  description = "Let the Cloud SQL runbook really fail the primary over. Separate from dry_run because a failover is an outage; it stays a dry run unless this is true."
  type        = bool
  default     = false
}

variable "secret_max_age_days" {
  description = "A secret whose newest enabled version is older than this is reported by the daily age check."
  type        = number
  default     = 90
}

variable "web_min_replicas" {
  description = "Floor the edge self-heal scales the web Deployment back to."
  type        = number
  default     = 2
}

variable "enable_triage" {
  description = "Deploy incident-triage: groups ops alerts into incidents in Firestore and lists recent changes from the audit log. Needs firestore.googleapis.com on the seed (bootstrap) and an image that contains triage.py. Turn on enable_triage_routing in observability/ to send it more than the three runbook alerts."
  type        = bool
  default     = false
}

variable "triage_lookback_minutes" {
  description = "How far before an alert's start time triage looks for changes."
  type        = number
  default     = 45

  validation {
    condition     = var.triage_lookback_minutes >= 30 && var.triage_lookback_minutes <= 60
    error_message = "triage_lookback_minutes must be between 30 and 60."
  }
}

variable "enable_summary" {
  description = "Let incident-triage ask Gemini on Vertex AI for a short summary in each incident email. Advice only, and the email goes out without it if the model fails. Needs enable_triage."
  type        = bool
  default     = false

  validation {
    condition     = !var.enable_summary || var.enable_triage
    error_message = "enable_summary needs enable_triage."
  }
}

variable "summary_model" {
  description = "Gemini model for the summary, by its stable ID. It must be offered on the US multi-region endpoint."
  type        = string
  default     = "gemini-3.8-flash"

  validation {
    condition     = can(regex("^gemini-[a-z0-9.-]+$", var.summary_model))
    error_message = "summary_model must be a Gemini model ID, such as gemini-3.8-flash."
  }
}

variable "approvers" {
  description = "Who may approve a handler action with make approve, as IAM members (user:you@example.com). Empty means nobody can, so every action that needs approval expires."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for m in var.approvers : startswith(m, "user:") || startswith(m, "group:")])
    error_message = "approvers must be people: user: or group: members, never a service account."
  }
}
