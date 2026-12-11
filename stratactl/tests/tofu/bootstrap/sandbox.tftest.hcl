# `tofu test` for the bootstrap's sandbox pipeline, with a mocked AWS provider (no account, no calls).
# Run from a copy of the bootstrap infra with this file under tests/ (the provider must be installed:
# `tofu init -backend=false`), e.g. tests/test_bootstrap_tofu.py does that when STRATACTL_TOFU_TESTS=1.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111122223333", arn = "arn:aws:iam::111122223333:user/test", user_id = "AIDATEST" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws", dns_suffix = "amazonaws.com" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111122223333:role/mock" }
  }
  mock_resource "aws_iam_policy" {
    defaults = { arn = "arn:aws:iam::111122223333:policy/mock" }
  }
  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::mock-bucket" }
  }
  mock_resource "aws_dynamodb_table" {
    defaults = { arn = "arn:aws:dynamodb:us-east-1:111122223333:table/mock" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:111122223333:log-group:/mock" }
  }
  mock_resource "aws_codebuild_project" {
    defaults = { arn = "arn:aws:codebuild:us-east-1:111122223333:project/mock" }
  }
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:111122223333:mock" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-east-1:111122223333:rule/mock" }
  }
}

run "sandboxes_off_create_nothing" {
  command = plan

  assert {
    condition     = length(aws_iam_role.sandbox_deploy) == 0 && length(module.sandbox_policies) == 0 && length(aws_sns_topic.sandbox_alerts) == 0
    error_message = "sandboxes are off by default"
  }
}

run "sandboxes_on_with_guard_rails" {
  # apply, against the mock provider: the sandbox config holds ARNs the mocks give only at apply
  command = apply

  variables {
    sandbox_modules_enabled = true
  }

  assert {
    condition     = length(aws_iam_policy.sandbox_guardrails) == 2 && length(aws_iam_role_policy_attachment.sandbox_deploy_guardrails) == 2 && length(aws_iam_role_policy_attachment.sandbox_runner_guardrails) == 2
    error_message = "the Deny list must be on both the deploy and the runner role"
  }
  assert {
    condition     = jsondecode(aws_s3_object.sandbox_config[0].content).guardrails == 1 && jsondecode(aws_s3_object.sandbox_config[0].content).platform_prefix == "stratabi"
    error_message = "sandbox/config.json must carry the guard-rails fields"
  }
  assert {
    condition     = length(aws_cloudwatch_event_rule.sandbox_alert) == 0 && length(aws_config_config_rule.sandbox_boundary) == 0
    error_message = "detection is off unless asked for"
  }
}

run "detection_on" {
  command = plan

  variables {
    sandbox_modules_enabled     = true
    sandbox_detection_enabled   = true
    sandbox_config_rule_enabled = true
    sandbox_alert_email         = "alerts@example.com"
  }

  assert {
    condition     = length(aws_cloudwatch_event_rule.sandbox_alert) == 3 && length(aws_sns_topic.sandbox_alerts) == 1 && length(aws_sns_topic_subscription.sandbox_alert_email) == 1
    error_message = "three alert rules, a topic and the e-mail subscription"
  }
  assert {
    condition     = aws_config_config_rule.sandbox_boundary[0].source[0].owner == "CUSTOM_POLICY"
    error_message = "the Config rule is a Guard custom policy"
  }
}

run "the_runner_package_is_not_where_the_gateway_stages_bundles" {
  command = plan

  variables {
    sandbox_modules_enabled = true
    sandbox_strata_pkg      = "s3://strataci-111122223333-us-east-1/sandbox/bundles/stratactl-1.9.1-py3-none-any.whl"
  }

  expect_failures = [var.sandbox_strata_pkg]
}

run "a_runner_package_elsewhere_under_sandbox_is_fine" {
  command = plan

  variables {
    sandbox_modules_enabled = true
    sandbox_strata_pkg      = "s3://strataci-111122223333-us-east-1/sandbox/runner/stratactl-1.9.1-py3-none-any.whl"
  }

  assert {
    condition     = length(aws_codebuild_project.sandbox) == 1
    error_message = "the sandbox pipeline plans with a runner wheel under sandbox/runner/"
  }
}
