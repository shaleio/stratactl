# ============================================================================
# Sandbox detection (layer 7, optional): tells someone when a sandbox principal reaches outside its
# namespace. The guard rails already refuse it; this is the record that it was tried.
#   * sandbox_detection_enabled: EventBridge rules on CloudTrail management events (an IAM write, or a
#     write naming a Lambda function, DynamoDB table or S3 bucket outside the sandbox namespace, by the
#     sandbox deploy role, runner role or a sandbox module's role; every refused attempt; and a sandbox
#     build started with a buildspec, source, image or role override) -> SNS topic <prefix>-sandbox-alerts.
#     Needs a trail recording management events. IAM's events reach EventBridge in us-east-1 only.
#     Object writes (S3) and item writes (DynamoDB) are data events: add them to your trail for the
#     system bucket and core's tables if you want those too.
#   * sandbox_config_rule_enabled: an AWS Config rule that every role under /strataci-sandbox/ carries
#     the sandbox boundary (needs a recorder that records IAM roles).
# Costs are in the variables' descriptions (variables.tf).
# ============================================================================

locals {
  sbx_detect = var.sandbox_modules_enabled && var.sandbox_detection_enabled ? 1 : 0
  sbx_config = var.sandbox_modules_enabled && var.sandbox_config_rule_enabled ? 1 : 0
}

resource "aws_sns_topic" "sandbox_alerts" {
  count = local.sbx_detect
  name  = "${var.name_prefix}-sandbox-alerts"
}

resource "aws_cloudwatch_event_rule" "sandbox_alert" {
  for_each      = local.sbx_detect == 1 ? module.sandbox_policies[0].detection_patterns : {}
  name          = "${var.name_prefix}-sandbox-alert-${replace(each.key, "_", "-")}"
  description   = "StrataCI sandbox guard rails: ${replace(each.key, "_", " ")} by a sandbox principal."
  event_pattern = each.value
}

resource "aws_cloudwatch_event_target" "sandbox_alert" {
  for_each = local.sbx_detect == 1 ? module.sandbox_policies[0].detection_patterns : {}
  rule     = aws_cloudwatch_event_rule.sandbox_alert[each.key].name
  arn      = aws_sns_topic.sandbox_alerts[0].arn
}

resource "aws_sns_topic_policy" "sandbox_alerts" {
  count = local.sbx_detect
  arn   = aws_sns_topic.sandbox_alerts[0].arn
  policy = jsonencode({
    Version = "2012-10-17",
    Statement = [{
      Sid       = "OnlyTheSandboxAlertRules", Effect = "Allow", Principal = { Service = "events.amazonaws.com" },
      Action    = "sns:Publish", Resource = aws_sns_topic.sandbox_alerts[0].arn,
      Condition = { ArnEquals = { "aws:SourceArn" = [for r in aws_cloudwatch_event_rule.sandbox_alert : r.arn] } }
    }]
  })
}

resource "aws_sns_topic_subscription" "sandbox_alert_email" {
  count     = local.sbx_detect == 1 && var.sandbox_alert_email != "" ? 1 : 0
  topic_arn = aws_sns_topic.sandbox_alerts[0].arn
  protocol  = "email"
  endpoint  = var.sandbox_alert_email
}

resource "aws_config_config_rule" "sandbox_boundary" {
  count       = local.sbx_config
  name        = "${var.name_prefix}-sandbox-roles-carry-the-boundary"
  description = "Every IAM role under /strataci-sandbox/ carries ${var.name_prefix}-sandbox-boundary as its permissions boundary."

  source {
    owner = "CUSTOM_POLICY"
    source_detail {
      message_type = "ConfigurationItemChangeNotification"
    }
    source_detail {
      message_type = "OversizedConfigurationItemChangeNotification"
    }
    custom_policy_details {
      policy_runtime = "guard-2.x.x"
      policy_text    = module.sandbox_policies[0].config_guard_rule
    }
  }

  scope {
    compliance_resource_types = ["AWS::IAM::Role"]
  }
}
