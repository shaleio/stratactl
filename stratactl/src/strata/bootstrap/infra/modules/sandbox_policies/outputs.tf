output "boundary_name" {
  value = local.boundary_name
}

output "boundary_policy" {
  description = "Layer 4: the permissions boundary every role a sandbox creates must carry."
  value       = jsonencode({ Version = "2012-10-17", Statement = concat(local.boundary_allows, local.boundary_denies) })
}

output "guardrails_names" {
  value = local.guardrails_names
}

output "guardrails_policies" {
  description = "The Deny list (the platform's critical pieces, StrataCI's own resources) as two managed policies, attached to the sandbox deploy and runner roles: data, then control."
  value = [
    jsonencode({ Version = "2012-10-17", Statement = local.deny_list_data }),
    jsonencode({ Version = "2012-10-17", Statement = local.deny_list_control }),
  ]
}

output "deploy_policy" {
  description = "Layer 2: the sandbox deploy role's own policy. Every write names one sandbox's namespace through its session tags."
  value       = jsonencode({ Version = "2012-10-17", Statement = concat(local.deploy_allows, local.deploy_denies, local.deploy_tag_denies, local.deploy_denies_tail) })
}

output "deploy_trust_policy" {
  description = "Only the sandbox runner, and only with the sandbox's id and namespace as session tags."
  value = jsonencode({
    Version = "2012-10-17",
    Statement = [{
      Sid    = "OnlyTheSandboxRunnerForOneSandbox", Effect = "Allow", Principal = { AWS = var.runner_role_arn },
      Action = ["sts:AssumeRole", "sts:TagSession"],
      Condition = {
        StringLike = { "aws:RequestTag/strata:sandbox-ns" = "sbx_*", "aws:RequestTag/strata:sandbox-nsh" = "sbx-*" }
        Null       = { "aws:RequestTag/strata:sandbox" = "false" }
      }
    }]
  })
}

output "runner_policy" {
  value = jsonencode({ Version = "2012-10-17", Statement = local.runner_statements })
}

output "launcher_policy" {
  description = "For what launches sandboxes (StrataForge's gateway): stage, start and watch, with the allow-listed overrides only."
  value       = jsonencode({ Version = "2012-10-17", Statement = local.launcher_statements })
}

output "schedule_policy" {
  value = jsonencode({ Version = "2012-10-17", Statement = local.schedule_statements })
}

output "launcher_overrides" {
  description = "The environment variables a launcher may set on a sandbox build."
  value       = local.launcher_overrides
}

output "scp_examples" {
  description = "Layer 6 example (not applied): the Deny list as service control policies for the sandbox principals."
  value       = [for g in local.scp_groups : jsonencode({ Version = "2012-10-17", Statement = g })]
}

output "detection_patterns" {
  description = "Layer 7: EventBridge patterns on CloudTrail management events."
  value       = { for k, v in local.detection_patterns : k => jsonencode(v) }
}

output "config_guard_rule" {
  description = "Layer 7: AWS Config custom policy (Guard): every role under the sandbox path carries the boundary."
  value       = <<-EOT
    rule sandbox_roles_carry_the_sandbox_boundary when configuration.path == "${local.path}" {
      configuration.permissionsBoundary.permissionsBoundaryArn == "${local.boundary_arn}"
    }
  EOT
}

output "iam_path" {
  value = local.path
}

output "namespace_prefix" {
  description = "Every sandbox resource name starts with this, then the rest of the sandbox's namespace."
  value       = "${local.p}-sbx_"
}
