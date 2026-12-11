output "bucket" {
  value = aws_s3_bucket.strataci.bucket
}

output "install_registry_table" {
  value = aws_dynamodb_table.install_registry.name
}

output "jobs_table" {
  value = aws_dynamodb_table.jobs.name
}

output "lock_table" {
  value = aws_dynamodb_table.tf_locks.name
}

output "log_group" {
  value = aws_cloudwatch_log_group.runner.name
}

output "codebuild_project" {
  value = aws_codebuild_project.runner.name
}

output "runner_role_arn" {
  value = aws_iam_role.runner.arn
}

output "deploy_role_arn" {
  description = "Broad role the runner assumes WITH a module-scoped session policy (Decision A)."
  value       = aws_iam_role.deploy.arn
}

output "operator_policy_arn" {
  description = "Attach to the engineer/identity that runs StrataCTL."
  value       = aws_iam_policy.operator.arn
}

# Ready-to-paste local config for StrataCTL (~/.stratactl/config.toml [customer]).
output "stratactl_customer_config" {
  value = <<-EOT
    [customer]
    bucket            = "${aws_s3_bucket.strataci.bucket}"
    install_table     = "${aws_dynamodb_table.install_registry.name}"
    jobs_table        = "${aws_dynamodb_table.jobs.name}"
    lock_table        = "${aws_dynamodb_table.tf_locks.name}"
    log_group         = "${aws_cloudwatch_log_group.runner.name}"
    codebuild_project = "${aws_codebuild_project.runner.name}"
  EOT
}

output "sandbox_modules_enabled" {
  value = var.sandbox_modules_enabled
}

output "sandbox_project" {
  description = "The sandbox pipeline's CodeBuild project (empty when sandboxes are off)."
  value       = var.sandbox_modules_enabled ? aws_codebuild_project.sandbox[0].name : ""
}

output "sandbox_table" {
  value = var.sandbox_modules_enabled ? aws_dynamodb_table.sandbox[0].name : ""
}

output "sandbox_log_group" {
  value = var.sandbox_modules_enabled ? aws_cloudwatch_log_group.sandbox[0].name : ""
}

output "sandbox_boundary_policy_arn" {
  description = "Every IAM role a sandbox creates must carry this permissions boundary (IAM refuses it otherwise)."
  value       = var.sandbox_modules_enabled ? aws_iam_policy.sandbox_boundary[0].arn : ""
}

output "sandbox_launcher_policy_arn" {
  description = "Attach to what launches sandboxes (StrataDev's gateway task role): start/watch sandbox jobs, stage bundles, read the sandbox registry. Nothing else."
  value       = var.sandbox_modules_enabled ? aws_iam_policy.sandbox_launcher[0].arn : ""
}

output "sandbox_guardrails_policy_arns" {
  description = "The Deny list on the sandbox deploy and runner roles (data, control)."
  value       = var.sandbox_modules_enabled ? aws_iam_policy.sandbox_guardrails[*].arn : []
}

output "sandbox_iam_path" {
  description = "Every role and policy a sandbox creates lives under this IAM path."
  value       = var.sandbox_modules_enabled ? local.sandbox_iam_path : ""
}

output "sandbox_namespace_prefix" {
  description = "Every resource a sandbox creates is named with this prefix (then the rest of its namespace)."
  value       = var.sandbox_modules_enabled ? module.sandbox_policies[0].namespace_prefix : ""
}

output "sandbox_launcher_overrides" {
  description = "The only environment variables a launcher may set when it starts a sandbox build."
  value       = var.sandbox_modules_enabled ? module.sandbox_policies[0].launcher_overrides : []
}

output "sandbox_scp_examples" {
  description = "EXAMPLE, not applied: the sandbox Deny list as service control policies for AWS Organizations (attach to the OU of an account that runs sandboxes beside other workloads). Review before use."
  value       = var.sandbox_modules_enabled ? module.sandbox_policies[0].scp_examples : []
}

output "sandbox_alert_topic_arn" {
  value = local.sbx_detect == 1 ? aws_sns_topic.sandbox_alerts[0].arn : ""
}
