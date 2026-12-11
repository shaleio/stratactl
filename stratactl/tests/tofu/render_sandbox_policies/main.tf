# Renders the sandbox policy documents offline (no provider, no AWS): tests/test_sandbox_policies.py
# and the IAM simulation run `tofu apply` here and read `tofu output -json`.
variable "account_id" {
  type    = string
  default = "111122223333"
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "kms_via_services" {
  type    = list(string)
  default = ["secretsmanager"]
}

variable "module_data_reads" {
  type    = bool
  default = true
}

module "p" {
  source                     = "../../../src/strata/bootstrap/infra/modules/sandbox_policies"
  name_prefix                = "strataci"
  platform_prefix            = "stratabi"
  account_id                 = var.account_id
  region                     = var.region
  strataci_bucket            = "strataci-${var.account_id}-${var.region}"
  lock_table_arn             = "arn:aws:dynamodb:${var.region}:${var.account_id}:table/strataci_tf_locks"
  install_registry_table_arn = "arn:aws:dynamodb:${var.region}:${var.account_id}:table/strataci_install_registry"
  jobs_table_arn             = "arn:aws:dynamodb:${var.region}:${var.account_id}:table/strataci_jobs"
  sandbox_table_arn          = "arn:aws:dynamodb:${var.region}:${var.account_id}:table/strataci_sandbox_modules"
  runner_role_arn            = "arn:aws:iam::${var.account_id}:role/strataci-sandbox-runner-role"
  sandbox_project_arn        = "arn:aws:codebuild:${var.region}:${var.account_id}:project/strataci-sandbox"
  sandbox_log_group_arn      = "arn:aws:logs:${var.region}:${var.account_id}:log-group:/strataci/sandbox"
  kms_via_services           = var.kms_via_services
  module_data_reads          = var.module_data_reads
}

output "policies" {
  value = module.p
}
