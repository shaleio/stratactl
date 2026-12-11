# ============================================================================
# Sandbox modules (strata.sandbox) — created only when sandbox_modules_enabled.
#
# A sandbox is a temporary Facies of a module under development: deployed and destroyed only by
# THIS pipeline, owned by one user, torn down when it expires. Sandbox module code is developer
# code, so the pipeline keeps it away from the platform (TRUST-MODEL.md, "Sandbox guard rails"):
#   1 namespace   every resource is named <platform prefix>-sbx_<sandbox>…, roles and policies live
#                 under the IAM path /strataci-sandbox/, and all carry the tag strata:sandbox = <id>;
#                 the runner injects these and refuses a plan that reaches outside;
#   2 deploy role writes only inside ONE sandbox's namespace (session tags the trust policy
#                 requires), plus an explicit Deny list of the platform's critical pieces;
#   3 session     the runner always adds a session policy built from the manifest;
#   4 boundary    module code: its own namespace, the tile contract, secrets tagged for it,
#                 kms:Decrypt only through Secrets Manager, and the same Deny list;
#   5 runner      no credentials in files, its own state key only, sandbox/config.json written by
#                 this configuration alone, StartBuild with allow-listed overrides only;
#   7 detection   optional alerts (sandbox_detection.tf).
# For production, run sandboxes in a separate development account (layer 6): same-account
# sandboxes are for evaluation. Every policy document is in modules/sandbox_policies.
# Administrators turn the capability off by setting sandbox_modules_enabled = false (or by
# detaching the launcher policy from StrataForge); StrataForge has its own switch too.
# ============================================================================

locals {
  sbx              = var.sandbox_modules_enabled ? 1 : 0
  sandbox_table    = "${var.name_prefix}_sandbox_modules"
  sandbox_project  = "${var.name_prefix}-sandbox"
  sandbox_logs     = "/${var.name_prefix}/sandbox"
  sandbox_iam_path = "/strataci-sandbox/"
  # Bump when sandbox/config.json gains something the runner must have: a runner refuses a
  # pipeline whose config is older than it needs (stratactl strata.sandbox.GUARDRAILS).
  sandbox_guardrails = 1
}

# Every IAM document of the sandbox pipeline (pure: renders offline for tests and simulation).
module "sandbox_policies" {
  count                      = local.sbx
  source                     = "./modules/sandbox_policies"
  name_prefix                = var.name_prefix
  platform_prefix            = var.sandbox_platform_prefix
  account_id                 = local.account
  region                     = var.region
  partition                  = data.aws_partition.current.partition
  strataci_bucket            = aws_s3_bucket.strataci.bucket
  lock_table_arn             = aws_dynamodb_table.tf_locks.arn
  install_registry_table_arn = aws_dynamodb_table.install_registry.arn
  jobs_table_arn             = aws_dynamodb_table.jobs.arn
  sandbox_table_arn          = aws_dynamodb_table.sandbox[0].arn
  runner_role_arn            = aws_iam_role.sandbox_runner[0].arn
  sandbox_project_arn        = "arn:${data.aws_partition.current.partition}:codebuild:${var.region}:${local.account}:project/${local.sandbox_project}"
  sandbox_log_group_arn      = aws_cloudwatch_log_group.sandbox[0].arn
  iam_path                   = local.sandbox_iam_path
  kms_via_services           = var.sandbox_kms_via_services
  module_data_reads          = var.sandbox_module_data_reads
}

data "aws_partition" "current" {}

resource "aws_dynamodb_table" "sandbox" {
  count        = local.sbx
  name         = local.sandbox_table
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "sandbox_id"

  attribute {
    name = "sandbox_id"
    type = "S"
  }
  attribute {
    name = "owner"
    type = "S"
  }

  global_secondary_index {
    name            = "owner-index"
    hash_key        = "owner"
    projection_type = "ALL"
  }

  # Destroyed sandboxes' rows age out (record_ttl is set 30 days after destroy). Teardown never
  # relies on this: the reaper destroys resources explicitly.
  ttl {
    attribute_name = "record_ttl"
    enabled        = true
  }
}

resource "aws_cloudwatch_log_group" "sandbox" {
  count             = local.sbx
  name              = local.sandbox_logs
  retention_in_days = 14
}

# What the sandbox runner trusts: written here only. The runner role, the deploy role, every
# sandbox role and the launcher are denied writing it (guardrails policy, runner policy).
resource "aws_s3_object" "sandbox_config" {
  count        = local.sbx
  bucket       = aws_s3_bucket.strataci.id
  key          = "sandbox/config.json"
  content_type = "application/json"
  content = jsonencode({
    project         = local.sandbox_project
    table           = local.sandbox_table
    max_ttl_hours   = var.sandbox_max_ttl_hours
    boundary_arn    = aws_iam_policy.sandbox_boundary[0].arn
    guardrails      = local.sandbox_guardrails
    deploy_role_arn = aws_iam_role.sandbox_deploy[0].arn
    platform_prefix = var.sandbox_platform_prefix
    iam_path        = local.sandbox_iam_path
    account_id      = local.account
    region          = var.region
    partition       = data.aws_partition.current.partition
  })
}

# ----------------------------------------------------------------------------
# The permissions boundary every role a sandbox creates must carry.
# ----------------------------------------------------------------------------
resource "aws_iam_policy" "sandbox_boundary" {
  count       = local.sbx
  name        = module.sandbox_policies[0].boundary_name
  description = "Permissions boundary for IAM roles created by StrataCI sandbox modules."
  policy      = module.sandbox_policies[0].boundary_policy

  lifecycle {
    precondition {
      condition     = length(module.sandbox_policies[0].boundary_policy) <= 6144
      error_message = "The sandbox boundary is over IAM's 6,144-character limit for a managed policy (a long sandbox_platform_prefix or region?)."
    }
  }
}

# The Deny list (the platform's critical pieces and StrataCI's own resources), on the deploy and
# runner roles. The same statements are the example SCP (output sandbox_scp_examples).
resource "aws_iam_policy" "sandbox_guardrails" {
  count       = local.sbx * 2
  name        = module.sandbox_policies[0].guardrails_names[count.index]
  description = "What StrataCI's sandbox pipeline may never touch (${count.index == 0 ? "data" : "control"})."
  policy      = module.sandbox_policies[0].guardrails_policies[count.index]

  lifecycle {
    precondition {
      condition     = length(module.sandbox_policies[0].guardrails_policies[count.index]) <= 6144
      error_message = "A sandbox guardrails policy is over IAM's 6,144-character limit for a managed policy."
    }
  }
}

# ----------------------------------------------------------------------------
# Sandbox runner (CodeBuild) and the sandbox deploy role it assumes.
# ----------------------------------------------------------------------------
resource "aws_iam_role" "sandbox_runner" {
  count = local.sbx
  name  = "${var.name_prefix}-sandbox-runner-role"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17",
    Statement = [{ Effect = "Allow", Principal = { Service = "codebuild.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "sandbox_runner" {
  count  = local.sbx
  name   = "${var.name_prefix}-sandbox-runner-policy"
  role   = aws_iam_role.sandbox_runner[0].id
  policy = module.sandbox_policies[0].runner_policy
}

resource "aws_iam_role_policy_attachment" "sandbox_runner_guardrails" {
  count      = local.sbx * 2
  role       = aws_iam_role.sandbox_runner[0].name
  policy_arn = aws_iam_policy.sandbox_guardrails[count.index].arn
}

# Assumed only by the sandbox runner, and only with the sandbox's id and namespace as session tags:
# its allows name resources through those tags, so a session reaches one sandbox's namespace.
resource "aws_iam_role" "sandbox_deploy" {
  count              = local.sbx
  name               = "${var.name_prefix}-sandbox-deploy-role"
  assume_role_policy = module.sandbox_policies[0].deploy_trust_policy
}

resource "aws_iam_role_policy" "sandbox_deploy" {
  count  = local.sbx
  name   = "${var.name_prefix}-sandbox-deploy-policy"
  role   = aws_iam_role.sandbox_deploy[0].id
  policy = module.sandbox_policies[0].deploy_policy
}

resource "aws_iam_role_policy_attachment" "sandbox_deploy_guardrails" {
  count      = local.sbx * 2
  role       = aws_iam_role.sandbox_deploy[0].name
  policy_arn = aws_iam_policy.sandbox_guardrails[count.index].arn
}

resource "aws_codebuild_project" "sandbox" {
  count        = local.sbx
  name         = local.sandbox_project
  description  = "StrataCI sandbox pipeline: deploys, destroys and reaps temporary sandbox modules. Runs nothing else."
  service_role = aws_iam_role.sandbox_runner[0].arn

  artifacts {
    type = "NO_ARTIFACTS"
  }

  environment {
    type            = "LINUX_CONTAINER"
    image           = var.runner_image
    compute_type    = var.runner_compute_type
    privileged_mode = false # sandboxes build no images

    environment_variable {
      name  = "STRATA_SANDBOX_PIPELINE"
      value = "1"
    }
    # The runner takes the deploy role from sandbox/config.json; this is for older runners only.
    environment_variable {
      name  = "STRATA_DEPLOY_ROLE_ARN"
      value = aws_iam_role.sandbox_deploy[0].arn
    }
    environment_variable {
      name  = "STRATA_SANDBOX_TABLE"
      value = local.sandbox_table
    }
    environment_variable {
      name  = "STRATA_STATE_BUCKET"
      value = aws_s3_bucket.strataci.bucket
    }
    environment_variable {
      name  = "STRATA_LOCK_TABLE"
      value = local.lock_table
    }
    environment_variable {
      name  = "STRATA_JOBS_TABLE"
      value = local.jobs_table
    }
    environment_variable {
      name  = "STRATA_REGION"
      value = var.region
    }
    environment_variable {
      name  = "TOFU_VERSION"
      value = var.tofu_version
    }
    environment_variable {
      name  = "TOFU_SHA256"
      value = var.tofu_sha256
    }
    environment_variable {
      name  = "STRATA_PKG"
      value = var.sandbox_strata_pkg != "" ? var.sandbox_strata_pkg : var.strata_pkg
    }
  }

  source {
    type      = "NO_SOURCE"
    buildspec = file("${path.module}/buildspec.yml")
  }

  logs_config {
    cloudwatch_logs {
      group_name = aws_cloudwatch_log_group.sandbox[0].name
    }
  }
}

# ----------------------------------------------------------------------------
# The reaper: the same project, on a schedule, with STRATA_ACTION=sandbox_reap.
# ----------------------------------------------------------------------------
resource "aws_iam_role" "sandbox_schedule" {
  count = local.sbx
  name  = "${var.name_prefix}-sandbox-schedule-role"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17",
    Statement = [{ Effect = "Allow", Principal = { Service = "events.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "sandbox_schedule" {
  count = local.sbx
  name  = "${var.name_prefix}-sandbox-schedule-policy"
  role  = aws_iam_role.sandbox_schedule[0].id
  # StartBuild with STRATA_ACTION=sandbox_reap and nothing else.
  policy = module.sandbox_policies[0].schedule_policy
}

resource "aws_cloudwatch_event_rule" "sandbox_reap" {
  count               = local.sbx
  name                = "${var.name_prefix}-sandbox-reap"
  description         = "Destroy expired StrataCI sandbox modules."
  schedule_expression = var.sandbox_reap_schedule
}

resource "aws_cloudwatch_event_target" "sandbox_reap" {
  count    = local.sbx
  rule     = aws_cloudwatch_event_rule.sandbox_reap[0].name
  arn      = aws_codebuild_project.sandbox[0].arn
  role_arn = aws_iam_role.sandbox_schedule[0].arn
  input = jsonencode({
    environmentVariablesOverride = [{ name = "STRATA_ACTION", value = "sandbox_reap", type = "PLAINTEXT" }]
  })
}

# ----------------------------------------------------------------------------
# What a launcher (StrataForge's gateway) may do: stage a bundle, start and watch sandbox jobs, read
# the registry. It cannot write state, config or the registry, cannot touch the main runner, and a
# build it starts carries only the job spec (STRATA_ACTION install/destroy, STRATA_MODULE,
# STRATA_JOB_ID, STRATA_SANDBOX_OWNER, STRATA_ARTIFACT_S3, STRATA_ARTIFACT_SHA256,
# STRATA_SANDBOX_TTL_HOURS): no other environment override, no buildspec, image, role or
# source override. Who reaches it is StrataForge's to decide (a signed, RBAC-authorized developer).
# ----------------------------------------------------------------------------
resource "aws_iam_policy" "sandbox_launcher" {
  count = local.sbx
  name  = "${var.name_prefix}-sandbox-launcher"
  # A policy's description cannot be changed in place: a new text would replace the policy, which fails while
  # StrataForge's gateway role has it attached. Keep this text (StrataDev is StrataForge's former name).
  description = "Launch and watch StrataCI sandbox jobs (attach to StrataDev's gateway task role)."
  policy      = module.sandbox_policies[0].launcher_policy
}
