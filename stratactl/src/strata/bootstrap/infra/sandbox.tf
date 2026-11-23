# ============================================================================
# Sandbox modules (strata.sandbox) — created only when sandbox_modules_enabled.
#
# A sandbox is a temporary Facies of a module under development: deployed and destroyed only by
# THIS pipeline, owned by one user, torn down when it expires. Its fences, all enforced by AWS:
#   * its own CodeBuild project and runner role: the sandbox/ prefix of the StrataCI bucket, the
#     sandbox registry, its own log group — none of the permanent installs' state or registry;
#   * a narrower deploy role: module services only (no networking, containers, identity or
#     account services), every IAM role it creates MUST carry the sandbox permissions boundary,
#     and it can only change roles that carry it;
#   * the boundary itself: what code running in a sandbox can ever do (no IAM, no role chaining,
#     nothing of StrataCI's);
#   * an hourly reaper on the same project; the limits it reads come from sandbox/config.json,
#     which only this configuration writes (a launcher can override build environment variables,
#     not that object).
# Administrators turn the capability off by setting sandbox_modules_enabled = false (or by
# detaching the launcher policy from StrataDev); StrataDev has its own switch too.
# ============================================================================

locals {
  sbx             = var.sandbox_modules_enabled ? 1 : 0
  sandbox_table   = "${var.name_prefix}_sandbox_modules"
  sandbox_project = "${var.name_prefix}-sandbox"
  sandbox_logs    = "/${var.name_prefix}/sandbox"
  sandbox_prefix  = "${aws_s3_bucket.strataci.arn}/sandbox"
  strataci_owned = [
    aws_s3_bucket.strataci.arn, "${aws_s3_bucket.strataci.arn}/*",
    aws_dynamodb_table.install_registry.arn, aws_dynamodb_table.jobs.arn, aws_dynamodb_table.tf_locks.arn,
  ]
}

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

# What the sandbox runner trusts: written here, readable by the runner, not writable by launchers.
resource "aws_s3_object" "sandbox_config" {
  count        = local.sbx
  bucket       = aws_s3_bucket.strataci.id
  key          = "sandbox/config.json"
  content_type = "application/json"
  content = jsonencode({
    project       = local.sandbox_project
    table         = local.sandbox_table
    max_ttl_hours = var.sandbox_max_ttl_hours
    boundary_arn  = aws_iam_policy.sandbox_boundary[0].arn
  })
}

# ----------------------------------------------------------------------------
# The permissions boundary every role a sandbox creates must carry.
# ----------------------------------------------------------------------------
resource "aws_iam_policy" "sandbox_boundary" {
  count       = local.sbx
  name        = "${var.name_prefix}-sandbox-boundary"
  description = "Permissions boundary for IAM roles created by StrataCI sandbox modules."

  policy = jsonencode({
    Version = "2012-10-17",
    Statement = [
      {
        Sid    = "WhatModuleCodeUses",
        Effect = "Allow",
        Action = [
          "s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket", "s3:GetBucketLocation",
          "dynamodb:*", "sqs:*", "sns:Publish", "events:PutEvents", "states:StartExecution", "states:DescribeExecution",
          "athena:*", "glue:Get*", "glue:BatchGet*", "lambda:InvokeFunction",
          "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
          "cloudwatch:PutMetricData", "xray:PutTraceSegments", "xray:PutTelemetryRecords",
          "ssm:GetParameter", "ssm:GetParameters", "secretsmanager:GetSecretValue",
          "kms:Decrypt", "kms:GenerateDataKey", "bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream", "bedrock:Converse",
          "ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces", "ec2:DeleteNetworkInterface",
          # Data-plane access for StrataForge's module templates (2026-11): Kinesis (stream), OpenSearch
          # (opensearch: query an existing domain or Serverless collection) and the Redshift Data API
          # (the Redshift connector). Each module's own role policy still scopes the resources.
          "kinesis:PutRecord", "kinesis:PutRecords", "kinesis:GetRecords", "kinesis:GetShardIterator",
          "kinesis:DescribeStream", "kinesis:DescribeStreamSummary", "kinesis:ListShards", "kinesis:SubscribeToShard",
          "es:ESHttpGet", "es:ESHttpPost", "es:ESHttpPut", "es:ESHttpHead", "aoss:APIAccessAll",
          "redshift-data:ExecuteStatement", "redshift-data:BatchExecuteStatement", "redshift-data:DescribeStatement",
          "redshift-data:GetStatementResult", "redshift-data:CancelStatement",
          "redshift-serverless:GetCredentials", "redshift:GetClusterCredentialsWithIAM",
        ],
        Resource = "*"
      },
      {
        Sid      = "NeverFromASandbox",
        Effect   = "Deny",
        Action   = ["iam:*", "organizations:*", "account:*", "sts:AssumeRole", "codebuild:*", "cloudformation:*"],
        Resource = "*"
      },
      {
        Sid      = "NotStrataCIsOwn",
        Effect   = "Deny",
        Action   = ["s3:*", "dynamodb:*"],
        Resource = local.strataci_owned
      }
    ]
  })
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
  count = local.sbx
  name  = "${var.name_prefix}-sandbox-runner-policy"
  role  = aws_iam_role.sandbox_runner[0].id
  policy = jsonencode({
    Version = "2012-10-17",
    Statement = [
      {
        Sid      = "SandboxStateBundlesAndConfig",
        Effect   = "Allow",
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
        Resource = "${local.sandbox_prefix}/*"
      },
      {
        Sid       = "ListOnlyTheSandboxPrefix",
        Effect    = "Allow",
        Action    = ["s3:ListBucket"],
        Resource  = aws_s3_bucket.strataci.arn,
        Condition = { StringLike = { "s3:prefix" = ["sandbox/*"] } }
      },
      {
        Sid    = "SandboxRegistryAndJobs",
        Effect = "Allow",
        Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:Scan"],
        Resource = [aws_dynamodb_table.sandbox[0].arn, "${aws_dynamodb_table.sandbox[0].arn}/index/*",
        aws_dynamodb_table.jobs.arn]
      },
      {
        # The sandbox state backend runs with this role (the deploy role is denied StrataCI's own
        # resources): locks on sandbox state keys only, never the main pipeline's.
        Sid       = "SandboxStateLocksOnly",
        Effect    = "Allow",
        Action    = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"],
        Resource  = aws_dynamodb_table.tf_locks.arn,
        Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["${aws_s3_bucket.strataci.bucket}/sandbox/*"] } }
      },
      {
        Sid      = "SandboxLogs",
        Effect   = "Allow",
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:CreateLogGroup"],
        Resource = [aws_cloudwatch_log_group.sandbox[0].arn, "${aws_cloudwatch_log_group.sandbox[0].arn}:*"]
      },
      {
        Sid      = "AssumeTheSandboxDeployRoleOnly",
        Effect   = "Allow",
        Action   = ["sts:AssumeRole"],
        Resource = aws_iam_role.sandbox_deploy[0].arn
      }
    ]
  })
}

resource "aws_iam_role" "sandbox_deploy" {
  count = local.sbx
  name  = "${var.name_prefix}-sandbox-deploy-role"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17",
    Statement = [{ Effect = "Allow", Principal = { AWS = aws_iam_role.sandbox_runner[0].arn }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "sandbox_deploy" {
  count = local.sbx
  name  = "${var.name_prefix}-sandbox-deploy-policy"
  role  = aws_iam_role.sandbox_deploy[0].id
  policy = jsonencode({
    Version = "2012-10-17",
    Statement = [
      {
        # What module OpenTofu creates for Lambda-backed tiles and pages. No networking, containers,
        # load balancers, identity pools or account services: a module that needs those is not a
        # sandbox candidate (install it as a Facies through the main pipeline instead).
        Sid    = "ModuleServices",
        Effect = "Allow",
        Action = [
          "lambda:*", "logs:*", "s3:*", "dynamodb:*", "sqs:*", "sns:*", "events:*", "scheduler:*", "states:*", "kinesis:*",
          "athena:*", "glue:*", "apigateway:*", "cloudwatch:*", "xray:*",
          "ssm:GetParameter*", "ssm:PutParameter", "ssm:DeleteParameter*", "ssm:AddTagsToResource", "ssm:ListTagsForResource",
          "ssm:DescribeParameters", "kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey*", "kms:DescribeKey", "ec2:Describe*",
          "iam:GetRole", "iam:GetRolePolicy", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies",
          "iam:ListInstanceProfilesForRole", "iam:GetPolicy", "iam:GetPolicyVersion", "iam:ListPolicyVersions",
          "iam:CreatePolicy", "iam:CreatePolicyVersion", "iam:DeletePolicy", "iam:DeletePolicyVersion",
          "iam:TagRole", "iam:UntagRole", "iam:TagPolicy", "iam:UntagPolicy", "iam:DeleteRole",
          "sts:GetCallerIdentity",
        ],
        Resource = "*"
      },
      {
        # Roles exist only with the boundary on them...
        Sid       = "RolesOnlyWithTheBoundary",
        Effect    = "Allow",
        Action    = ["iam:CreateRole", "iam:PutRolePermissionsBoundary", "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:AttachRolePolicy", "iam:DetachRolePolicy"],
        Resource  = "*",
        Condition = { StringEquals = { "iam:PermissionsBoundary" = aws_iam_policy.sandbox_boundary[0].arn } }
      },
      {
        # ...and can be handed only to the services module code runs on.
        Sid       = "PassRolesToModuleServices",
        Effect    = "Allow",
        Action    = ["iam:PassRole"],
        Resource  = "*",
        Condition = { StringEquals = { "iam:PassedToService" = ["lambda.amazonaws.com", "states.amazonaws.com", "events.amazonaws.com", "scheduler.amazonaws.com", "apigateway.amazonaws.com"] } }
      },
      {
        Sid    = "TheBoundaryStays",
        Effect = "Deny",
        Action = ["iam:DeleteRolePermissionsBoundary", "iam:CreateUser", "iam:CreateAccessKey", "iam:CreateLoginProfile",
          "iam:CreateOpenIDConnectProvider", "iam:CreateSAMLProvider", "iam:UpdateAssumeRolePolicy",
          "sts:AssumeRoleWithSAML", "sts:AssumeRoleWithWebIdentity", "sts:GetFederationToken",
        "organizations:*", "account:*", "codebuild:*", "cloudformation:*"],
        Resource = "*"
      },
      {
        Sid      = "NotStrataCIsOwn",
        Effect   = "Deny",
        Action   = ["s3:*", "dynamodb:*"],
        Resource = local.strataci_owned
      }
    ]
  })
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
  policy = jsonencode({
    Version   = "2012-10-17",
    Statement = [{ Effect = "Allow", Action = ["codebuild:StartBuild"], Resource = aws_codebuild_project.sandbox[0].arn }]
  })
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
# What a launcher (StrataDev's gateway) may do: stage a bundle, start and watch sandbox jobs, read
# the registry. It cannot write state, config or the registry, and cannot touch the main runner.
# ----------------------------------------------------------------------------
resource "aws_iam_policy" "sandbox_launcher" {
  count       = local.sbx
  name        = "${var.name_prefix}-sandbox-launcher"
  description = "Launch and watch StrataCI sandbox jobs (attach to StrataDev's gateway task role)."
  policy = jsonencode({
    Version = "2012-10-17",
    Statement = [
      {
        Sid      = "StartAndWatchSandboxJobs",
        Effect   = "Allow",
        Action   = ["codebuild:StartBuild", "codebuild:BatchGetBuilds"],
        Resource = aws_codebuild_project.sandbox[0].arn
      },
      {
        Sid      = "ReadSandboxLogs",
        Effect   = "Allow",
        Action   = ["logs:GetLogEvents", "logs:FilterLogEvents", "logs:DescribeLogStreams"],
        Resource = [aws_cloudwatch_log_group.sandbox[0].arn, "${aws_cloudwatch_log_group.sandbox[0].arn}:*"]
      },
      {
        Sid      = "StageBundles",
        Effect   = "Allow",
        Action   = ["s3:PutObject", "s3:GetObject"],
        Resource = "${local.sandbox_prefix}/bundles/*"
      },
      {
        Sid      = "ReadTheRegistry",
        Effect   = "Allow",
        Action   = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"],
        Resource = [aws_dynamodb_table.sandbox[0].arn, "${aws_dynamodb_table.sandbox[0].arn}/index/*"]
      },
      {
        Sid      = "RecordJobs",
        Effect   = "Allow",
        Action   = ["dynamodb:PutItem", "dynamodb:GetItem"],
        Resource = aws_dynamodb_table.jobs.arn
      }
    ]
  })
}
