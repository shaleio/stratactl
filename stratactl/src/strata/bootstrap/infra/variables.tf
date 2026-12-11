variable "region" {
  type        = string
  description = "AWS region for the StrataCI execution plane."
  default     = "us-east-1"
}

variable "name_prefix" {
  type        = string
  description = "Prefix for StrataCI resource names."
  default     = "strataci"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,20}$", var.name_prefix))
    error_message = "name_prefix must be lowercase alphanumeric/hyphen, start with a letter, <= 21 chars."
  }
}

variable "bucket_name" {
  type        = string
  description = "Override the StrataCI bucket name. Empty => strataci-<account_id>-<region>."
  default     = ""
}

variable "runner_image" {
  type        = string
  description = "CodeBuild container image for the runner. Use a standard AWS image (installs tofu+strata via buildspec) or your prebaked ECR image."
  default     = "aws/codebuild/amazonlinux-x86_64-standard:5.0"
}

variable "runner_compute_type" {
  type        = string
  description = "CodeBuild compute size for the runner."
  default     = "BUILD_GENERAL1_SMALL"
}

variable "strata_pkg" {
  type        = string
  description = "How the runner installs the strata package when not prebaked: an s3:// wheel URI or a pip requirement. Empty only if the image already has it. Defaults to the PyPI dist (import package `strata`); the CLI also sends this per-build (STRATA_RUNNER_PKG) so it tracks the launching version."
  default     = "stratactl"
}

variable "tofu_version" {
  type        = string
  description = "OpenTofu version the runner installs when not prebaked. Change tofu_sha256 with it."
  default     = "1.13.9"
}

variable "tofu_sha256" {
  type        = string
  description = "SHA-256 of tofu_<tofu_version>_linux_amd64.zip as OpenTofu publishes it (tofu_<v>_SHA256SUMS). The runner refuses a download that does not match."
  default     = "bc44eb6b06446ba83bd4072114891987f590f66cca712737a7f1147c50c539ce"

  validation {
    condition     = can(regex("^[0-9a-f]{64}$", var.tofu_sha256))
    error_message = "tofu_sha256 must be a 64-character hex SHA-256."
  }
}

# ---------------------------------------------------------------------------
# Sandbox modules (strata.sandbox): temporary module deployments for development, deployed and
# torn down only by their own pipeline. Off unless an administrator turns them on.
# ---------------------------------------------------------------------------
variable "sandbox_modules_enabled" {
  type        = bool
  description = "Create the sandbox pipeline (a second CodeBuild project with a namespace-scoped, permissions-boundary-enforcing deploy role, a sandbox registry and an hourly reaper). Sandbox modules are developer code: for production, turn this on in a separate development account (with its own StrataBI), not beside the production platform; same-account sandboxes are for evaluation (TRUST-MODEL.md). Off: nothing is created and no sandbox can be deployed."
  default     = false
}

variable "sandbox_platform_prefix" {
  type        = string
  description = "The name_prefix of the StrataBI installation sandboxes plug into. Sandbox resources are named <this>-sbx_<sandbox>…; everything else named <this>… (core's tables, settings, functions, roles) is denied to the sandbox pipeline."
  default     = "stratabi"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,20}$", var.sandbox_platform_prefix))
    error_message = "sandbox_platform_prefix must be lowercase alphanumeric/hyphen, start with a letter, <= 21 chars."
  }
}

variable "sandbox_kms_via_services" {
  type        = list(string)
  description = "Services through which sandbox module code may use kms:Decrypt (kms:ViaService). Default: Secrets Manager only. Add \"s3\" if modules read objects encrypted with a customer managed key."
  default     = ["secretsmanager"]

  validation {
    condition     = alltrue([for s in var.sandbox_kms_via_services : can(regex("^[a-z0-9-]+$", s))])
    error_message = "List service names only (e.g. secretsmanager, s3)."
  }
}

variable "sandbox_module_data_reads" {
  type        = bool
  description = "Let sandbox module code read the account's data: S3 GetObject, Athena queries (and their results under the system bucket's athena/), Glue catalog reads, OpenSearch and Redshift Data API calls, as StrataForge's query, cache and OpenSearch templates do. Off: a sandbox reads only its own namespace. Writes are always limited to the sandbox's namespace and the tile contract."
  default     = true
}

variable "sandbox_max_ttl_hours" {
  type        = number
  description = "Longest a sandbox may live before the reaper destroys it (a launcher's request is capped to this)."
  default     = 24

  validation {
    condition     = var.sandbox_max_ttl_hours >= 1 && var.sandbox_max_ttl_hours <= 168
    error_message = "sandbox_max_ttl_hours must be between 1 and 168."
  }
}

variable "sandbox_strata_pkg" {
  type        = string
  description = "The strata package the sandbox pipeline installs, when it must differ from strata_pkg (e.g. a pre-release wheel). An s3:// wheel must sit under the bucket's sandbox/ prefix, the only place the sandbox runner can read (it writes nothing there; a sandbox deploy writes only its own state key), and not under sandbox/bundles/, where StrataForge's gateway stages bundles (the launcher policy may write there, so a wheel there could be replaced and run as the sandbox runner). Keep it apart from the main runner's package all the same. Empty: strata_pkg."
  default     = ""

  validation {
    condition     = var.sandbox_strata_pkg == "" || !startswith(var.sandbox_strata_pkg, "s3://") || (strcontains(var.sandbox_strata_pkg, "/sandbox/") && !strcontains(var.sandbox_strata_pkg, "/sandbox/bundles/"))
    error_message = "An s3:// sandbox_strata_pkg must be under the StrataCI bucket's sandbox/ prefix, and not under sandbox/bundles/ (StrataForge's gateway writes there)."
  }
}

variable "sandbox_reap_schedule" {
  type        = string
  description = "When the reaper looks for expired sandboxes (EventBridge schedule expression)."
  default     = "rate(1 hour)"
}

# ---------------------------------------------------------------------------
# Sandbox detection (optional): alerts when a sandbox principal reaches outside its namespace.
# ---------------------------------------------------------------------------
variable "sandbox_detection_enabled" {
  type        = bool
  description = "Create EventBridge rules on CloudTrail management events (any IAM write, or any write to a platform resource, by a sandbox role outside the sandbox namespace, and any refused attempt) and an SNS topic <prefix>-sandbox-alerts they publish to. Needs a CloudTrail trail recording management events; IAM events reach EventBridge in us-east-1 only. Cost: EventBridge rules on AWS service events are free; SNS email beyond 1,000 notifications a month is $2 per 100,000; the trail's first copy of management events is free (S3 storage only). Expect $0 a month."
  default     = false
}

variable "sandbox_alert_email" {
  type        = string
  description = "Optional e-mail address subscribed to the sandbox alert topic (AWS sends a confirmation mail). Empty: subscribe your own endpoint to the topic."
  default     = ""
}

variable "sandbox_config_rule_enabled" {
  type        = bool
  description = "Create an AWS Config rule (Guard custom policy, no Lambda) that every IAM role under /strataci-sandbox/ carries the sandbox boundary. Needs an AWS Config recorder that records IAM roles (not created here). Cost: $0.003 per configuration item recorded plus $0.001 per rule evaluation; with a recorder limited to IAM roles, cents a month."
  default     = false
}
