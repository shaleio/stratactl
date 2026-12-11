# `tofu test` here (offline: the sandbox policy module has no provider). The Python tests evaluate
# every case against these documents; this checks the module's own contract.

run "defaults" {
  command = apply

  assert {
    condition     = length(output.policies.boundary_policy) <= 6144 && alltrue([for p in output.policies.guardrails_policies : length(p) <= 6144])
    error_message = "a managed policy is over IAM's 6,144-character limit"
  }
  assert {
    condition     = alltrue([for p in output.policies.scp_examples : length(p) <= 5120])
    error_message = "an example SCP is over the 5,120-character limit"
  }
  assert {
    condition     = output.policies.namespace_prefix == "stratabi-sbx_" && output.policies.iam_path == "/strataci-sandbox/"
    error_message = "namespace prefix or IAM path changed"
  }
  assert {
    condition     = !strcontains(output.policies.deploy_policy, "\"iam:CreatePolicyVersion\"],\"Effect\":\"Allow\",\"Resource\":\"*\"")
    error_message = "the deploy role may not write policy versions on *"
  }
  assert {
    condition     = strcontains(output.policies.deploy_trust_policy, "sbx_*") && strcontains(output.policies.deploy_trust_policy, "sts:TagSession")
    error_message = "the deploy role must require the sandbox session tags"
  }
  assert {
    condition     = contains([for s in jsondecode(output.policies.boundary_policy).Statement : s.Sid], "DataReads")
    error_message = "data reads are on by default"
  }
  assert {
    condition = alltrue([for s in jsondecode(output.policies.boundary_policy).Statement :
    s.Effect == "Deny" || s.Resource != "*" || contains(["SecretsTaggedForThisSandbox", "KmsOnlyThroughListedServices", "TelemetryNetworkingModels", "DataReads"], s.Sid)])
    error_message = "the boundary allows something new on *"
  }
  assert {
    condition     = output.policies.launcher_overrides == ["STRATA_ACTION", "STRATA_MODULE", "STRATA_JOB_ID", "STRATA_SANDBOX_OWNER", "STRATA_ARTIFACT_S3", "STRATA_ARTIFACT_SHA256", "STRATA_SANDBOX_TTL_HOURS"]
    error_message = "the launcher allow-list changed (keep strata.sandbox.LAUNCHER_OVERRIDES and StrataForge's gateway in step)"
  }
}

run "no_data_reads_and_kms_through_s3_too" {
  command = apply

  variables {
    module_data_reads = false
    kms_via_services  = ["secretsmanager", "s3"]
  }

  assert {
    condition     = !contains([for s in jsondecode(output.policies.boundary_policy).Statement : s.Sid], "DataReads")
    error_message = "module_data_reads = false must drop the data reads"
  }
  assert {
    condition     = strcontains(output.policies.boundary_policy, "s3.us-east-1.amazonaws.com") && strcontains(output.policies.boundary_policy, "secretsmanager.us-east-1.amazonaws.com")
    error_message = "kms_via_services not rendered"
  }
}
