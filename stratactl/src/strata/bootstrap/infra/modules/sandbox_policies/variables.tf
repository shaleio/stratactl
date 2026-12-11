variable "name_prefix" {
  type        = string
  description = "StrataCI's name prefix (the bootstrap's name_prefix)."
}

variable "platform_prefix" {
  type        = string
  description = "The StrataBI installation's name_prefix. Sandbox resources are named <platform_prefix>-sbx_<sandbox>-…; everything else named <platform_prefix>… is the platform."

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,20}$", var.platform_prefix))
    error_message = "platform_prefix must be lowercase alphanumeric/hyphen, start with a letter, <= 21 chars."
  }
}

variable "account_id" {
  type = string
}

variable "region" {
  type = string
}

variable "partition" {
  type    = string
  default = "aws"
}

variable "strataci_bucket" {
  type        = string
  description = "StrataCI's bucket name (state, bundles, settings)."
}

variable "lock_table_arn" {
  type = string
}

variable "install_registry_table_arn" {
  type = string
}

variable "jobs_table_arn" {
  type = string
}

variable "sandbox_table_arn" {
  type        = string
  description = "The sandbox registry (<prefix>_sandbox_modules)."
}

variable "runner_role_arn" {
  type        = string
  description = "The sandbox runner role (the deploy role's trust policy names it, so it must exist first)."
}

variable "sandbox_project_arn" {
  type = string
}

variable "sandbox_log_group_arn" {
  type = string
}

variable "iam_path" {
  type    = string
  default = "/strataci-sandbox/"

  validation {
    condition     = can(regex("^/[a-z0-9-]+/$", var.iam_path))
    error_message = "iam_path must look like /name/."
  }
}

variable "kms_via_services" {
  type        = list(string)
  default     = ["secretsmanager"]
  description = "Services through which sandbox module code may use kms:Decrypt (kms:ViaService). Secrets Manager only by default."
}

variable "module_data_reads" {
  type        = bool
  default     = true
  description = "Let sandbox module code read data in the account (S3 GetObject, Athena queries, Glue catalog reads, OpenSearch and Redshift Data API reads), as the query, cache and OpenSearch templates do. Writes stay inside the sandbox's namespace."
}
