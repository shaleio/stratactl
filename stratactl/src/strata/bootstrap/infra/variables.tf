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
  description = "Create the sandbox pipeline (a second CodeBuild project with a narrower, permissions-boundary-enforcing deploy role, a sandbox registry and an hourly reaper). Off: nothing is created and no sandbox can be deployed."
  default     = false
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
  description = "The strata package the sandbox pipeline installs, when it must differ from strata_pkg (e.g. a pre-release wheel). An s3:// wheel must sit under the bucket's sandbox/ prefix, the only place the sandbox runner can read — and never be the main runner's package, since sandbox builds can write there. Empty: strata_pkg."
  default     = ""

  validation {
    condition     = var.sandbox_strata_pkg == "" || !startswith(var.sandbox_strata_pkg, "s3://") || strcontains(var.sandbox_strata_pkg, "/sandbox/")
    error_message = "An s3:// sandbox_strata_pkg must be under the StrataCI bucket's sandbox/ prefix."
  }
}

variable "sandbox_reap_schedule" {
  type        = string
  description = "When the reaper looks for expired sandboxes (EventBridge schedule expression)."
  default     = "rate(1 hour)"
}
