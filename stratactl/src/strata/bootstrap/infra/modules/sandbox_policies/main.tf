# ============================================================================
# StrataCI sandbox policies: every IAM document the sandbox pipeline uses, in one place.
#
# Pure: no resources and no provider, so the documents render offline (`tofu apply` on a root that
# only calls this module), which the stratactl tests and the IAM simulation rely on.
#
# The model (TRUST-MODEL.md, "Sandbox guard rails"):
#   1 namespace   a sandbox's resources are named <platform>-<ns>…, where <ns> = sbx_<sandbox>; its
#                 roles and policies live under the IAM path /strataci-sandbox/; they carry the tags
#                 strata:sandbox = <sandbox id>, strata:sandbox-ns = <ns>, strata:sandbox-nsh = <ns, hyphens>.
#   2 deploy role every write is limited to ONE sandbox's namespace: the runner assumes it with those
#                 three values as session tags (the trust policy requires them), and the allows below
#                 name resources through ${aws:PrincipalTag/…}. An explicit Deny list (the guardrails
#                 policy) keeps the platform's critical pieces out of reach whatever the allows say.
#   3 session     the runner adds a session policy built from the manifest (runner/sandbox_session.py).
#   4 boundary    module code: its own namespace, the tile contract, secrets tagged for its sandbox,
#                 kms:Decrypt only through the listed services, and the same Deny list.
#   5 runner      the runner role reads sandbox/ and writes nothing in S3; only the launcher's and
#                 the reaper's allow-listed environment overrides reach a build.
# ============================================================================

locals {
  pt   = var.partition
  a    = var.account_id
  r    = var.region
  p    = var.platform_prefix
  c    = var.name_prefix
  path = var.iam_path
  sb   = var.strataci_bucket

  # IAM policy variables, resolved per session from the session tags (deploy role) or the role's
  # own tags (module code). A missing tag matches nothing, so an untagged session reaches nothing.
  id  = "$${aws:PrincipalTag/strata:sandbox}"
  ns  = "$${aws:PrincipalTag/strata:sandbox-ns}"
  nsh = "$${aws:PrincipalTag/strata:sandbox-nsh}"

  boundary_name = "${local.c}-sandbox-boundary"
  boundary_arn  = "arn:${local.pt}:iam::${local.a}:policy/${local.boundary_name}"
  # The Deny list is two managed policies (each must stay under 6,144 characters).
  guardrails_names = ["${local.c}-sandbox-guardrails-data", "${local.c}-sandbox-guardrails-control"]
  guardrails_arns  = [for n in local.guardrails_names : "arn:${local.pt}:iam::${local.a}:policy/${n}"]
  deploy_role_arn  = "arn:${local.pt}:iam::${local.a}:role/${local.c}-sandbox-deploy-role"
  runner_role_arn  = "arn:${local.pt}:iam::${local.a}:role/${local.c}-sandbox-runner-role"

  # ---- this sandbox (per session) ------------------------------------------------------------
  fn_ns      = "arn:${local.pt}:lambda:${local.r}:${local.a}:function:${local.p}-${local.ns}*"
  layer_ns   = "arn:${local.pt}:lambda:${local.r}:${local.a}:layer:${local.p}-${local.ns}*"
  role_ns    = "arn:${local.pt}:iam::${local.a}:role${local.path}${local.p}-${local.ns}*"
  policy_ns  = "arn:${local.pt}:iam::${local.a}:policy${local.path}${local.p}-${local.ns}*"
  logs_ns    = "arn:${local.pt}:logs:${local.r}:${local.a}:log-group:/aws/lambda/${local.p}-${local.ns}*"
  bucket_ns  = "arn:${local.pt}:s3:::${local.p}-${local.nsh}*"
  sys        = "arn:${local.pt}:s3:::${local.p}-system-${local.a}"
  sys_ns     = "${local.sys}/*/${local.ns}/*"
  tables_ns  = ["arn:${local.pt}:dynamodb:${local.r}:${local.a}:table/${local.p}-${local.ns}*", "arn:${local.pt}:dynamodb:${local.r}:${local.a}:table/${local.p}_${local.ns}*"]
  registry   = "arn:${local.pt}:dynamodb:${local.r}:${local.a}:table/${local.p}_module_registry"
  queues_etc = ["arn:${local.pt}:sqs:${local.r}:${local.a}:${local.p}-${local.ns}*", "arn:${local.pt}:sns:${local.r}:${local.a}:${local.p}-${local.ns}*", "arn:${local.pt}:kinesis:${local.r}:${local.a}:stream/${local.p}-${local.ns}*", "arn:${local.pt}:events:${local.r}:${local.a}:rule/${local.p}-${local.ns}*"]
  state      = "arn:${local.pt}:s3:::${local.sb}/sandbox/*/${local.id}/terraform.tfstate"
  status_fn  = "arn:${local.pt}:lambda:${local.r}:${local.a}:function:${local.p}-status-writer"

  # ---- every sandbox (the carve-outs in the Deny list) -----------------------------------------
  fn_any      = ["arn:${local.pt}:lambda:*:${local.a}:function:${local.p}-sbx_*", "arn:${local.pt}:lambda:*:${local.a}:layer:${local.p}-sbx_*"]
  role_path   = "arn:${local.pt}:iam::${local.a}:role${local.path}*"
  policy_path = "arn:${local.pt}:iam::${local.a}:policy${local.path}*"
  bucket_any  = "arn:${local.pt}:s3:::${local.p}-sbx-*"

  sandbox_tag_keys = ["strata:sandbox", "strata:sandbox-ns", "strata:sandbox-nsh"]

  # ============================================================================================
  # The Deny list (layer 2, the boundary in layer 4, and the example SCP in layer 6).
  # ============================================================================================
  platform_tables = [for t in ["_roles", "_user_roles", "_source_registry", "_external_blocks", "_knowledge_", "_tile_status", "-dashboard-"] :
  "arn:${local.pt}:dynamodb:*:${local.a}:table/${local.p}${t}*"]
  strataci_tables = flatten([for t in [var.install_registry_table_arn, var.jobs_table_arn, var.sandbox_table_arn] : [t, "${t}/*"]])
  # The sandbox runner keeps StrataCI's job records and sandbox registry (its own allow): the deny
  # list names them apart, with the runner left out. The install registry is no sandbox's.
  strataci_install_tables = [var.install_registry_table_arn, "${var.install_registry_table_arn}/*"]
  strataci_runner_tables  = flatten([for t in [var.jobs_table_arn, var.sandbox_table_arn] : [t, "${t}/*"]])

  lambda_function_writes = [
    "lambda:CreateFunction", "lambda:DeleteFunction", "lambda:UpdateFunctionCode", "lambda:UpdateFunctionConfiguration",
    "lambda:PublishVersion", "lambda:CreateAlias", "lambda:UpdateAlias", "lambda:DeleteAlias", "lambda:AddPermission",
    "lambda:RemovePermission", "lambda:Put*", "lambda:DeleteFunctionConcurrency", "lambda:DeleteFunctionEventInvokeConfig",
    "lambda:UpdateFunctionEventInvokeConfig", "lambda:DeleteProvisionedConcurrencyConfig", "lambda:DeleteFunctionCodeSigningConfig",
    "lambda:PublishLayerVersion", "lambda:DeleteLayerVersion", "lambda:AddLayerVersionPermission", "lambda:RemoveLayerVersionPermission",
    "lambda:CreateFunctionUrlConfig", "lambda:UpdateFunctionUrlConfig", "lambda:DeleteFunctionUrlConfig",
  ]
  role_writes = [
    "iam:CreateRole", "iam:DeleteRole", "iam:UpdateRole", "iam:UpdateRoleDescription", "iam:UpdateAssumeRolePolicy",
    "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:AttachRolePolicy", "iam:DetachRolePolicy",
    "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary", "iam:TagRole", "iam:UntagRole", "iam:PassRole",
  ]
  policy_writes = [
    "iam:CreatePolicy", "iam:CreatePolicyVersion", "iam:SetDefaultPolicyVersion", "iam:DeletePolicy",
    "iam:DeletePolicyVersion", "iam:TagPolicy", "iam:UntagPolicy",
  ]
  object_writes = ["s3:PutObject*", "s3:DeleteObject*", "s3:RestoreObject", "s3:ReplicateObject", "s3:PutReplicationConfiguration"]
  table_level = [
    "dynamodb:CreateTable", "dynamodb:DeleteTable", "dynamodb:UpdateTable", "dynamodb:*Resource*", "dynamodb:*Backup*",
    "dynamodb:Restore*", "dynamodb:*Export*", "dynamodb:ImportTable", "dynamodb:UpdateTimeToLive", "dynamodb:PartiQL*",
    "dynamodb:*KinesisStreamingDestination", "dynamodb:*Replica*", "dynamodb:*GlobalTable*",
  ]

  deny_list = [
    {
      # Who may do what in StrataBI (RBAC), which sources and blocks exist, knowledge rules, tile
      # status, dashboards; and StrataCI's install registry. Nothing a sandbox writes or reads.
      Sid      = "PlatformControlTables", Effect = "Deny", Action = ["dynamodb:*"],
      Resource = concat(local.platform_tables, local.strataci_install_tables)
    },
    {
      # StrataCI's job records and sandbox registry: the runner reads its sandbox and records its
      # job there; the deploy role, module code and every other sandbox principal are denied.
      Sid       = "StrataCIJobsAndSandboxesAreTheRunners", Effect = "Deny", Action = ["dynamodb:*"],
      Resource  = local.strataci_runner_tables,
      Condition = { ArnNotLike = { "aws:PrincipalArn" = [local.runner_role_arn] } }
    },
    {
      # The module registry is how StrataBI finds a module's functions: a sandbox writes its own
      # row (keyed by its namespace, sbx_…) and nothing else. The runner checks the row's content.
      Sid       = "ModuleRegistrySandboxRowsOnly", Effect = "Deny", Action = ["dynamodb:*"],
      Resource  = ["${local.registry}*"],
      Condition = { "ForAnyValue:StringNotLike" = { "dynamodb:LeadingKeys" = ["sbx_*"] } }
    },
    {
      Sid       = "StateLocksForSandboxStateOnly", Effect = "Deny", Action = ["dynamodb:*"],
      Resource  = [var.lock_table_arn],
      Condition = { "ForAnyValue:StringNotLike" = { "dynamodb:LeadingKeys" = ["${local.sb}/sandbox/*"] } }
    },
    {
      Sid      = "SharedTablesStay", Effect = "Deny", Action = local.table_level,
      Resource = ["${local.registry}*", var.lock_table_arn]
    },
    {
      # Core's run-time settings (system/admin/runtime-settings.json can switch RBAC off) and module
      # settings, dashboards and themes, published external blocks; StrataCI's settings, sandbox
      # config, staged bundles, cached artifacts and its own bootstrap state.
      Sid = "PlatformSettingsAndContent", Effect = "Deny", Action = local.object_writes,
      Resource = [
        "${local.sys}/system/*", "${local.sys}/analyst/dashboards/*", "${local.sys}/analyst/themes/*", "${local.sys}/external-blocks/*",
        "arn:${local.pt}:s3:::${local.sb}/sandbox/config.json", "arn:${local.pt}:s3:::${local.sb}/sandbox/bundles/*",
        "arn:${local.pt}:s3:::${local.sb}/config/*", "arn:${local.pt}:s3:::${local.sb}/artifacts/*", "arn:${local.pt}:s3:::${local.sb}/bootstrap/*",
      ]
    },
    {
      Sid      = "PlatformSecretsInBuckets", Effect = "Deny", Action = ["s3:GetObject*"],
      Resource = ["${local.sys}/system/admin/*", "arn:${local.pt}:s3:::${local.sb}/config/*", "arn:${local.pt}:s3:::${local.sb}/bootstrap/*"]
    },
    {
      # Object writes land only in sandbox buckets, the system bucket (whose platform keys are
      # denied above) and the sandbox prefix of StrataCI's bucket (state; the bundles and config
      # are denied above).
      Sid         = "ObjectWritesOnlyInTheNamespace", Effect = "Deny", Action = local.object_writes,
      NotResource = [local.bucket_any, "${local.bucket_any}/*", "${local.sys}/*", "arn:${local.pt}:s3:::${local.sb}/sandbox/*"]
    },
    {
      Sid         = "BucketsOnlyInTheNamespace", Effect = "Deny",
      Action      = ["s3:CreateBucket", "s3:DeleteBucket*", "s3:PutBucket*", "s3:Put*Configuration", "s3:PutAccessPointPolicy", "s3:DeleteAccessPoint*"],
      NotResource = [local.bucket_any]
    },
    {
      # Every function outside the sandbox namespace is the platform's or another module's: the
      # RBAC resolver, the status writer, StrataLake's and StrataAPI's admin functions included.
      Sid         = "FunctionsOnlyInTheNamespace", Effect = "Deny", Action = local.lambda_function_writes,
      NotResource = local.fn_any
    },
    {
      Sid         = "InvokeOnlyTheNamespaceAndTheStatusWriter", Effect = "Deny",
      Action      = ["lambda:InvokeFunction", "lambda:InvokeAsync", "lambda:InvokeWithResponseStream"],
      NotResource = concat(local.fn_any, [local.status_fn])
    },
    {
      # Core's task and Lambda roles, StrataCI's roles, StrataForge's gateway and workspace roles,
      # every module's roles: nothing outside /strataci-sandbox/ is created, changed, capped,
      # stripped, deleted or passed.
      Sid         = "RolesOnlyOnTheSandboxPath", Effect = "Deny", Action = local.role_writes,
      NotResource = [local.role_path]
    },
    {
      # The boundary and the guardrails policy sit at "/", so this covers them too.
      Sid         = "PoliciesOnlyOnTheSandboxPath", Effect = "Deny", Action = local.policy_writes,
      NotResource = [local.policy_path]
    },
    {
      Sid      = "TheBoundaryAndTheGuardrailsStay", Effect = "Deny", Action = local.policy_writes,
      Resource = concat([local.boundary_arn], local.guardrails_arns)
    },
    {
      Sid = "NoIdentitiesFederationOrAccountChanges", Effect = "Deny",
      Action = [
        "iam:DeleteRolePermissionsBoundary", "iam:UpdateAssumeRolePolicy", "iam:CreateUser", "iam:CreateAccessKey",
        "iam:CreateLoginProfile", "iam:UpdateLoginProfile", "iam:AttachUserPolicy", "iam:PutUserPolicy", "iam:AddUserToGroup",
        "iam:CreateServiceSpecificCredential", "iam:UploadSSHPublicKey", "iam:UploadSigningCertificate",
        "iam:CreateOpenIDConnectProvider", "iam:UpdateOpenIDConnectProviderThumbprint", "iam:AddClientIDToOpenIDConnectProvider",
        "iam:CreateSAMLProvider", "iam:UpdateSAMLProvider", "iam:UpdateAccountPasswordPolicy", "iam:DeleteAccountPasswordPolicy",
        "sts:AssumeRoleWithSAML", "sts:AssumeRoleWithWebIdentity", "sts:GetFederationToken",
        "organizations:*", "account:*", "cloudformation:*",
        "codebuild:Create*", "codebuild:Update*", "codebuild:Delete*", "codebuild:StartBuild*", "codebuild:RetryBuild*",
        "codebuild:Import*", "codebuild:PutResourcePolicy",
        "cloudtrail:StopLogging", "cloudtrail:DeleteTrail", "cloudtrail:UpdateTrail", "cloudtrail:Put*",
        "config:Stop*", "config:Delete*", "config:Put*",
      ]
      Resource = "*"
    },
    {
      # Who may read a secret, and with which key, is decided outside a sandbox (strataapi
      # docs/module-secrets.md): no secret is created, changed, re-tagged or re-policied here.
      Sid = "SecretsAndKeysAreNotManagedHere", Effect = "Deny",
      Action = [
        "secretsmanager:CreateSecret", "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret*", "secretsmanager:DeleteSecret",
        "secretsmanager:RestoreSecret", "secretsmanager:TagResource", "secretsmanager:UntagResource",
        "secretsmanager:PutResourcePolicy", "secretsmanager:DeleteResourcePolicy", "secretsmanager:*Rotat*", "secretsmanager:*Replica*",
        "kms:PutKeyPolicy", "kms:ScheduleKeyDeletion", "kms:Disable*", "kms:CreateKey", "kms:CreateAlias",
        "kms:UpdateAlias", "kms:DeleteAlias", "kms:TagResource", "kms:UntagResource", "kms:ImportKeyMaterial", "kms:ReplicateKey",
      ]
      Resource = "*"
    },
    {
      # A grant on a key is made only by Lambda, for a function's environment variables.
      Sid       = "GrantsOnlyThroughLambda", Effect = "Deny", Action = ["kms:CreateGrant"], Resource = "*",
      Condition = { StringNotLike = { "kms:ViaService" = "lambda.*.amazonaws.com" } }
    },
    {
      # StrataCI's own logs, the reaper's schedule, the alert topic.
      Sid = "StrataCIsLogsRulesAndTopics", Effect = "Deny",
      Action = [
        "logs:DeleteLogGroup", "logs:DeleteLogStream", "logs:PutRetentionPolicy", "logs:DeleteRetentionPolicy",
        "logs:*SubscriptionFilter", "logs:*KmsKey", "logs:*DataProtectionPolicy", "logs:Untag*",
        "events:PutRule", "events:DeleteRule", "events:DisableRule", "events:PutTargets", "events:RemoveTargets",
        "sns:DeleteTopic", "sns:SetTopicAttributes", "sns:AddPermission", "sns:RemovePermission", "sns:Subscribe", "sns:Unsubscribe",
      ]
      Resource = [
        "arn:${local.pt}:logs:*:${local.a}:log-group:/${local.c}/*",
        "arn:${local.pt}:events:*:${local.a}:rule/${local.c}-*",
        "arn:${local.pt}:sns:*:${local.a}:${local.c}-*",
      ]
    },
  ]

  # ============================================================================================
  # Layer 2: the sandbox deploy role.
  # ============================================================================================
  deploy_allows = [
    {
      Sid = "ReadsForPlanning", Effect = "Allow",
      Action = [
        "sts:GetCallerIdentity", "iam:GetRole", "iam:GetRolePolicy", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies",
        "iam:ListInstanceProfilesForRole", "iam:ListRoleTags", "iam:GetPolicy", "iam:GetPolicyVersion", "iam:ListPolicyVersions",
        "iam:ListPolicyTags", "lambda:ListFunctions", "lambda:ListLayers", "lambda:ListLayerVersions", "lambda:ListEventSourceMappings",
        "lambda:GetEventSourceMapping", "lambda:GetAccountSettings", "logs:DescribeLogGroups", "ec2:DescribeSecurityGroups",
        "ec2:DescribeSubnets", "ec2:DescribeVpcs", "ec2:DescribeNetworkInterfaces",
      ]
      Resource = "*"
    },
    {
      Sid      = "PublicParameters", Effect = "Allow", Action = ["ssm:GetParameter", "ssm:GetParameters"],
      Resource = "arn:${local.pt}:ssm:${local.r}::parameter/aws/service/*"
    },
    { Sid = "FunctionsAndLayersInTheNamespace", Effect = "Allow", Action = ["lambda:*"], Resource = [local.fn_ns, local.layer_ns] },
    {
      Sid       = "EventSourceMappingsForTheNamespace", Effect = "Allow",
      Action    = ["lambda:CreateEventSourceMapping", "lambda:UpdateEventSourceMapping", "lambda:DeleteEventSourceMapping"],
      Resource  = "*",
      Condition = { ArnLike = { "lambda:FunctionArn" = local.fn_ns } }
    },
    {
      Sid      = "TagEventSourceMappings", Effect = "Allow", Action = ["lambda:TagResource", "lambda:UntagResource", "lambda:ListTags"],
      Resource = "arn:${local.pt}:lambda:${local.r}:${local.a}:event-source-mapping:*"
    },
    {
      # Roles exist only on the sandbox path, only with the sandbox boundary...
      Sid       = "RolesWithTheBoundary", Effect = "Allow",
      Action    = ["iam:CreateRole", "iam:PutRolePermissionsBoundary", "iam:PutRolePolicy", "iam:DeleteRolePolicy"],
      Resource  = local.role_ns,
      Condition = { StringEquals = { "iam:PermissionsBoundary" = local.boundary_arn } }
    },
    {
      Sid      = "ManagedPoliciesOnRoles", Effect = "Allow", Action = ["iam:AttachRolePolicy", "iam:DetachRolePolicy"],
      Resource = local.role_ns,
      Condition = {
        StringEquals = { "iam:PermissionsBoundary" = local.boundary_arn }
        ArnLike      = { "iam:PolicyARN" = ["arn:${local.pt}:iam::aws:policy/*", local.policy_ns] }
      }
    },
    { Sid = "RoleLifecycle", Effect = "Allow", Action = ["iam:DeleteRole", "iam:TagRole", "iam:UntagRole", "iam:UpdateRoleDescription"], Resource = local.role_ns },
    { Sid = "PoliciesOnTheSandboxPath", Effect = "Allow", Action = local.policy_writes, Resource = local.policy_ns },
    {
      # ...and are handed only to Lambda: the templates' functions are the only consumers of a role
      # (EventBridge rules, SQS and Kinesis reach a function through its own permission or role).
      Sid       = "PassSandboxRolesToLambdaOnly", Effect = "Allow", Action = ["iam:PassRole"], Resource = local.role_ns,
      Condition = { StringEquals = { "iam:PassedToService" = "lambda.amazonaws.com" } }
    },
    { Sid = "LogsInTheNamespace", Effect = "Allow", Action = ["logs:*"], Resource = local.logs_ns },
    { Sid = "BucketsInTheNamespace", Effect = "Allow", Action = ["s3:*"], Resource = local.bucket_ns },
    {
      Sid      = "SystemBucketKeysInTheNamespace", Effect = "Allow",
      Action   = ["s3:GetObject", "s3:GetObjectTagging", "s3:GetObjectAcl", "s3:PutObject", "s3:PutObjectTagging", "s3:DeleteObject", "s3:DeleteObjectTagging"],
      Resource = local.sys_ns
    },
    { Sid = "TablesInTheNamespace", Effect = "Allow", Action = ["dynamodb:*"], Resource = local.tables_ns },
    {
      Sid       = "ThisSandboxsRegistryRow", Effect = "Allow",
      Action    = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:ConditionCheckItem", "dynamodb:DescribeTable"],
      Resource  = local.registry,
      Condition = { "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = [local.ns] } }
    },
    { Sid = "QueuesTopicsStreamsRulesInTheNamespace", Effect = "Allow", Action = ["sqs:*", "sns:*", "kinesis:*", "events:*"], Resource = local.queues_etc },
    # The sandbox's own OpenTofu state (sandbox/<deployment>/<sandbox id>/terraform.tfstate) and its locks.
    { Sid = "ThisSandboxsState", Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], Resource = local.state },
    {
      Sid       = "ListTheSandboxPrefix", Effect = "Allow", Action = ["s3:ListBucket"], Resource = "arn:${local.pt}:s3:::${local.sb}",
      Condition = { StringLike = { "s3:prefix" = ["sandbox/*"] } }
    },
    {
      Sid       = "ThisSandboxsLocks", Effect = "Allow",
      Action    = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:DescribeTable"],
      Resource  = var.lock_table_arn,
      Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["${local.sb}/sandbox/*/${local.id}/terraform.tfstate*"] } }
    },
    {
      Sid       = "EncryptedObjectsThroughS3", Effect = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"], Resource = "*",
      Condition = { StringLike = { "kms:ViaService" = "s3.${local.r}.amazonaws.com" } }
    },
    {
      # Lambda encrypts a function's environment variables (with its own AWS managed key unless the
      # module names another), and grants the function their use, as the caller: CreateFunction and
      # UpdateFunctionConfiguration need both.
      Sid       = "FunctionEnvironmentsThroughLambda", Effect = "Allow", Action = ["kms:Encrypt", "kms:CreateGrant"], Resource = "*",
      Condition = { StringLike = { "kms:ViaService" = "lambda.${local.r}.amazonaws.com" } }
    },
  ]

  deploy_denies = [
    {
      Sid      = "NoSecretsRoleChainsOrBuilds", Effect = "Deny",
      Action   = ["secretsmanager:*", "sts:AssumeRole", "codebuild:*", "ssm:PutParameter", "ssm:DeleteParameter*", "ssm:GetParameter*History"],
      Resource = "*"
    },
    {
      # Decrypting stays S3's alone: not through Lambda, whose functions' environments are others' too.
      Sid       = "KmsOnlyThroughS3", Effect = "Deny", Action = ["kms:Decrypt", "kms:GenerateDataKey*", "kms:ReEncrypt*"], Resource = "*",
      Condition = { StringNotLike = { "kms:ViaService" = "s3.*.amazonaws.com" } }
    },
    {
      Sid       = "EncryptOnlyThroughS3OrLambda", Effect = "Deny", Action = ["kms:Encrypt"], Resource = "*",
      Condition = { StringNotLike = { "kms:ViaService" = ["s3.*.amazonaws.com", "lambda.*.amazonaws.com"] } }
    },
    {
      # What makes a role or function a sandbox's is carried with it from the start, and never moved.
      Sid       = "CreatedWithThisSandboxsTag", Effect = "Deny", Action = ["lambda:CreateFunction", "iam:CreateRole", "iam:CreatePolicy"], Resource = "*",
      Condition = { StringNotEquals = { "aws:RequestTag/strata:sandbox" = local.id } }
    },
    {
      Sid       = "RolesCreatedWithThisSandboxsNamespace", Effect = "Deny", Action = ["iam:CreateRole"], Resource = "*",
      Condition = { StringNotEquals = { "aws:RequestTag/strata:sandbox-ns" = local.ns } }
    },
    {
      Sid       = "RolesCreatedWithThisSandboxsBucketNamespace", Effect = "Deny", Action = ["iam:CreateRole"], Resource = "*",
      Condition = { StringNotEquals = { "aws:RequestTag/strata:sandbox-nsh" = local.nsh } }
    },
    {
      # Creating with tags is tagging too (CreateRole checks iam:TagRole), so a sandbox tag may be
      # set only to this session's own value (OnlyThisSandboxs…Tag below), and never removed.
      Sid       = "SandboxTagsAreNeverRemoved", Effect = "Deny",
      Action    = ["iam:UntagRole", "iam:UntagPolicy", "lambda:UntagResource"], Resource = "*",
      Condition = { "ForAnyValue:StringEquals" = { "aws:TagKeys" = local.sandbox_tag_keys } }
    },
  ]
  sandbox_tag_values = { "strata:sandbox" = local.id, "strata:sandbox-ns" = local.ns, "strata:sandbox-nsh" = local.nsh }
  deploy_tag_denies = [for k, v in local.sandbox_tag_values : {
    Sid       = "OnlyThisSandboxs${replace(title(replace(k, "/[:-]/", " ")), " ", "")}Tag", Effect = "Deny",
    Action    = ["iam:TagRole", "iam:TagPolicy", "lambda:TagResource"], Resource = "*",
    Condition = { "ForAnyValue:StringEquals" = { "aws:TagKeys" = [k] }, StringNotEquals = { "aws:RequestTag/${k}" = v } }
  }]
  deploy_denies_tail = [
    { Sid = "NoPublicFunctionUrls", Effect = "Deny", Action = ["lambda:CreateFunctionUrlConfig", "lambda:UpdateFunctionUrlConfig"], Resource = "*" },
    {
      Sid       = "NoPublicInvokePermissions", Effect = "Deny", Action = ["lambda:AddPermission"], Resource = "*",
      Condition = { StringEquals = { "lambda:Principal" = "*" } }
    },
  ]

  # ============================================================================================
  # Layer 4: the permissions boundary on every role a sandbox creates (module code).
  # ============================================================================================
  boundary_allows = concat([
    {
      # The sandbox's own resources, found through the role's own tags (set when it was created).
      Sid = "OwnResources", Effect = "Allow",
      Action = [
        "s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket", "s3:GetBucketLocation", "s3:AbortMultipartUpload",
        "dynamodb:*", "sqs:*", "sns:Publish", "kinesis:*", "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
        "lambda:InvokeFunction",
      ]
      Resource = concat([local.bucket_ns, local.sys_ns, local.logs_ns, local.fn_ns], local.tables_ns, local.queues_etc)
    },
    {
      # The tile contract: write this run's result, report status to the status writer.
      Sid      = "TileContract", Effect = "Allow", Action = ["s3:PutObject", "lambda:InvokeFunction"],
      Resource = ["${local.sys}/runtime/results/*", local.status_fn]
    },
    {
      # Only secrets an administrator tagged for this sandbox (strata:sandbox = <sandbox id>). A
      # resource policy on each secret is the next step (strataapi docs/module-secrets.md).
      Sid      = "SecretsTaggedForThisSandbox", Effect = "Allow", Action = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
      Resource = "*", Condition = { StringEquals = { "aws:ResourceTag/strata:sandbox" = local.id } }
    },
    {
      Sid       = "KmsOnlyThroughListedServices", Effect = "Allow", Action = ["kms:Decrypt"], Resource = "*",
      Condition = { StringLike = { "kms:ViaService" = [for s in var.kms_via_services : "${s}.${local.r}.amazonaws.com"] } }
    },
    {
      Sid = "TelemetryNetworkingModels", Effect = "Allow",
      Action = [
        "cloudwatch:PutMetricData", "xray:PutTraceSegments", "xray:PutTelemetryRecords", "ec2:CreateNetworkInterface",
        "ec2:DescribeNetworkInterfaces", "ec2:DeleteNetworkInterface", "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses",
        "bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream", "bedrock:Converse", "bedrock:ConverseStream",
      ]
      Resource = "*"
    },
    {
      Sid      = "PublicParameters", Effect = "Allow", Action = ["ssm:GetParameter", "ssm:GetParameters"],
      Resource = "arn:${local.pt}:ssm:${local.r}::parameter/aws/service/*"
    },
    ], var.module_data_reads ? [
    {
      # Reading the account's data, as the query, cache and OpenSearch templates do.
      Sid = "DataReads", Effect = "Allow",
      Action = [
        "s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation", "athena:StartQueryExecution", "athena:GetQueryExecution",
        "athena:GetQueryResults", "athena:StopQueryExecution", "athena:GetWorkGroup", "athena:ListWorkGroups", "glue:GetDatabase*",
        "glue:GetTable*", "glue:GetPartition*", "glue:BatchGetPartition", "es:ESHttpGet", "es:ESHttpHead", "es:ESHttpPost",
        "aoss:APIAccessAll", "redshift-data:ExecuteStatement", "redshift-data:BatchExecuteStatement", "redshift-data:DescribeStatement",
        "redshift-data:GetStatementResult", "redshift-data:CancelStatement", "redshift-serverless:GetCredentials", "redshift:GetClusterCredentialsWithIAM",
      ]
      Resource = "*"
    },
    {
      Sid      = "AthenaResults", Effect = "Allow", Action = ["s3:PutObject", "s3:GetObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"],
      Resource = "${local.sys}/athena/*"
    },
  ] : [])

  boundary_denies = [
    {
      Sid = "NeverFromASandbox", Effect = "Deny",
      Action = [
        "iam:*", "organizations:*", "account:*", "sts:AssumeRole", "sts:AssumeRoleWithSAML", "sts:AssumeRoleWithWebIdentity",
        "sts:GetFederationToken", "codebuild:*", "cloudformation:*", "cloudtrail:*", "config:*",
        "secretsmanager:CreateSecret", "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret*", "secretsmanager:DeleteSecret",
        "secretsmanager:TagResource", "secretsmanager:UntagResource", "secretsmanager:*ResourcePolicy",
        "kms:PutKeyPolicy", "kms:CreateGrant", "kms:ScheduleKeyDeletion", "kms:Disable*",
      ]
      Resource = "*"
    },
    {
      Sid      = "PlatformAndStrataCITables", Effect = "Deny", Action = ["dynamodb:*"],
      Resource = concat(local.platform_tables, ["${local.registry}*", var.lock_table_arn], local.strataci_tables)
    },
    {
      Sid = "PlatformSettingsContentAndStrataCI", Effect = "Deny", Action = ["s3:*"],
      Resource = [
        "${local.sys}/system/*", "${local.sys}/analyst/dashboards/*", "${local.sys}/analyst/themes/*", "${local.sys}/external-blocks/*",
        "arn:${local.pt}:s3:::${local.sb}", "arn:${local.pt}:s3:::${local.sb}/*",
      ]
    },
    {
      Sid         = "InvokeOnlyTheNamespaceAndTheStatusWriter", Effect = "Deny",
      Action      = ["lambda:InvokeFunction", "lambda:InvokeAsync", "lambda:InvokeWithResponseStream"],
      NotResource = concat(local.fn_any, [local.status_fn])
    },
  ]

  # ============================================================================================
  # Layer 5: the sandbox runner, the launcher (StrataForge's gateway) and the reaper's schedule.
  # ============================================================================================
  runner_statements = [
    # sandbox/config.json, staged bundles, a sandbox_strata_pkg wheel: not the sandboxes' state,
    # which each deploy session reads and writes for itself.
    { Sid = "ReadTheSandboxPrefix", Effect = "Allow", Action = ["s3:GetObject"], Resource = "arn:${local.pt}:s3:::${local.sb}/sandbox/*" },
    { Sid = "NotTheSandboxesState", Effect = "Deny", Action = ["s3:*"], Resource = "arn:${local.pt}:s3:::${local.sb}/sandbox/*/*/terraform.tfstate" },
    {
      Sid       = "ListTheSandboxPrefix", Effect = "Allow", Action = ["s3:ListBucket"], Resource = "arn:${local.pt}:s3:::${local.sb}",
      Condition = { StringLike = { "s3:prefix" = ["sandbox/*"] } }
    },
    {
      # The runner writes nothing in S3: state goes through the deploy session (its own key only),
      # and sandbox/config.json is the platform's (the bootstrap's) alone.
      Sid      = "WritesNothingInTheBucket", Effect = "Deny", Action = local.object_writes,
      Resource = "arn:${local.pt}:s3:::${local.sb}/*"
    },
    {
      Sid      = "SandboxRegistryAndJobs", Effect = "Allow",
      Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:Scan"],
      Resource = [var.sandbox_table_arn, "${var.sandbox_table_arn}/index/*", var.jobs_table_arn]
    },
    {
      Sid      = "SandboxLogs", Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:CreateLogGroup"],
      Resource = [var.sandbox_log_group_arn, "${var.sandbox_log_group_arn}:*"]
    },
    { Sid = "AssumeTheSandboxDeployRoleWithTags", Effect = "Allow", Action = ["sts:AssumeRole", "sts:TagSession"], Resource = local.deploy_role_arn },
    {
      # The runner compares what its build was started with to the project (no overrides beyond the allow-list).
      Sid      = "WhatThisBuildWasStartedWith", Effect = "Allow", Action = ["codebuild:BatchGetBuilds", "codebuild:BatchGetProjects"],
      Resource = var.sandbox_project_arn
    },
  ]

  # The launcher may set these, and only these, when it starts a sandbox build (the gateway sets
  # exactly these: stratadev gateway/stratadev_gateway/sandboxes.py). The reaper's schedule sets
  # STRATA_ACTION=sandbox_reap only. Mirrored in strata.sandbox.LAUNCHER_OVERRIDES.
  launcher_overrides = ["STRATA_ACTION", "STRATA_MODULE", "STRATA_JOB_ID", "STRATA_SANDBOX_OWNER", "STRATA_ARTIFACT_S3", "STRATA_ARTIFACT_SHA256", "STRATA_SANDBOX_TTL_HOURS"]
  # A StartBuild that sets any of these replaces what the build runs, where, or as whom.
  start_build_overrides = [
    "codebuild:source.buildspec", "codebuild:source.location", "codebuild:source.auth.resource", "codebuild:secondarySources",
    "codebuild:environment.image", "codebuild:environment.type", "codebuild:environment.computeType", "codebuild:environment.privilegedMode",
    "codebuild:environment.certificate", "codebuild:environment.registryCredential", "codebuild:environment.imagePullCredentialsType",
    "codebuild:environment.fleet.fleetArn", "codebuild:serviceRole", "codebuild:artifacts.location", "codebuild:encryptionKey",
    "codebuild:logsConfig.s3Logs.location",
  ]

  start_build_guards = concat([
    for k in local.start_build_overrides : {
      Sid    = "NoOverride${join("", [for w in split(".", replace(replace(k, "codebuild:", ""), "/[^A-Za-z.]/", "")) : title(w)])}", Effect = "Deny",
      Action = ["codebuild:StartBuild"], Resource = var.sandbox_project_arn, Condition = { Null = { (k) = "false" } }
    }], [
    {
      Sid      = "NoOtherWaysToRunTheProject", Effect = "Deny",
      Action   = ["codebuild:StartBuildBatch", "codebuild:RetryBuild", "codebuild:RetryBuildBatch", "codebuild:UpdateProject", "codebuild:DeleteProject", "codebuild:*Webhook", "codebuild:PutResourcePolicy"],
      Resource = var.sandbox_project_arn
    },
  ])

  launcher_statements = concat([
    { Sid = "StartAndWatchSandboxJobs", Effect = "Allow", Action = ["codebuild:StartBuild", "codebuild:BatchGetBuilds"], Resource = var.sandbox_project_arn },
    {
      Sid       = "OnlyTheJobSpecOverrides", Effect = "Deny", Action = ["codebuild:StartBuild"], Resource = var.sandbox_project_arn,
      Condition = { "ForAnyValue:StringNotEquals" = { "codebuild:environment.environmentVariables.name" = local.launcher_overrides } }
    },
    {
      Sid       = "OnlyInstallAndDestroy", Effect = "Deny", Action = ["codebuild:StartBuild"], Resource = var.sandbox_project_arn,
      Condition = { StringNotEquals = { "codebuild:environment.environmentVariables/STRATA_ACTION.value" = ["sandbox_install", "sandbox_destroy"] } }
    },
    {
      Sid      = "ReadSandboxLogs", Effect = "Allow", Action = ["logs:GetLogEvents", "logs:FilterLogEvents", "logs:DescribeLogStreams"],
      Resource = [var.sandbox_log_group_arn, "${var.sandbox_log_group_arn}:*"]
    },
    { Sid = "StageBundles", Effect = "Allow", Action = ["s3:PutObject", "s3:GetObject"], Resource = "arn:${local.pt}:s3:::${local.sb}/sandbox/bundles/*" },
    {
      Sid      = "ReadTheRegistry", Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"],
      Resource = [var.sandbox_table_arn, "${var.sandbox_table_arn}/index/*"]
    },
    { Sid = "RecordJobs", Effect = "Allow", Action = ["dynamodb:PutItem", "dynamodb:GetItem"], Resource = var.jobs_table_arn },
  ], local.start_build_guards)

  schedule_statements = concat([
    { Sid = "StartTheReaper", Effect = "Allow", Action = ["codebuild:StartBuild"], Resource = var.sandbox_project_arn },
    {
      Sid       = "OnlyTheActionOverride", Effect = "Deny", Action = ["codebuild:StartBuild"], Resource = var.sandbox_project_arn,
      Condition = { "ForAnyValue:StringNotEquals" = { "codebuild:environment.environmentVariables.name" = ["STRATA_ACTION"] } }
    },
    {
      Sid       = "OnlyReap", Effect = "Deny", Action = ["codebuild:StartBuild"], Resource = var.sandbox_project_arn,
      Condition = { StringNotEquals = { "codebuild:environment.environmentVariables/STRATA_ACTION.value" = "sandbox_reap" } }
    },
  ], local.start_build_guards)

  # ============================================================================================
  # Layer 6 (example, not applied): the Deny list as service control policies, for the sandbox
  # principals only. Split to fit the 5,120-character SCP limit.
  # ============================================================================================
  sandbox_principals = { ArnLike = { "aws:PrincipalArn" = [local.role_path, local.deploy_role_arn, local.runner_role_arn] } }
  scp_statements     = [for s in local.deny_list : merge(s, { Condition = merge(try(s.Condition, {}), local.sandbox_principals) })]
  scp_groups         = [slice(local.scp_statements, 0, 6), slice(local.scp_statements, 6, 12), slice(local.scp_statements, 12, length(local.scp_statements))]
  # Data (tables, buckets) and control (functions, IAM, identities, secrets, StrataCI's own).
  deny_list_data    = slice(local.deny_list, 0, 9)
  deny_list_control = slice(local.deny_list, 9, length(local.deny_list))

  # ============================================================================================
  # Layer 7: detection (EventBridge patterns on CloudTrail management events; a Config Guard rule).
  # ============================================================================================
  sandbox_issuers = [{ wildcard = "${local.role_path}" }, local.deploy_role_arn, local.runner_role_arn]
  write_prefixes  = [for w in ["Create", "Delete", "Put", "Attach", "Detach", "Update", "Tag", "Untag", "Set", "Add", "Remove", "Upload"] : { prefix = w }]
  detection_patterns = {
    iam_outside_the_namespace = {
      source        = ["aws.iam"]
      "detail-type" = ["AWS API Call via CloudTrail"]
      detail = {
        eventSource  = ["iam.amazonaws.com"]
        eventName    = local.write_prefixes
        userIdentity = { sessionContext = { sessionIssuer = { arn = local.sandbox_issuers } } }
        "$or" = [
          { errorCode = [{ exists = true }] },
          { requestParameters = { roleName = [{ "anything-but" = { prefix = "${local.p}-sbx_" } }] } },
          { requestParameters = { policyArn = [{ "anything-but" = { prefix = local.policy_path } }] } },
        ]
      }
    }
    sandbox_build_overrides = {
      # The launcher and the schedule cannot set these (IAM); a StartBuild that does came from
      # someone else with StartBuild on the sandbox project.
      source        = ["aws.codebuild"]
      "detail-type" = ["AWS API Call via CloudTrail"]
      detail = {
        eventSource       = ["codebuild.amazonaws.com"]
        eventName         = ["StartBuild", "StartBuildBatch", "RetryBuild"]
        requestParameters = { projectName = [element(split("/", var.sandbox_project_arn), 1), var.sandbox_project_arn] }
        "$or" = [
          { eventName = ["StartBuildBatch", "RetryBuild"] },
          { requestParameters = { buildspecOverride = [{ exists = true }] } },
          { requestParameters = { sourceLocationOverride = [{ exists = true }] } },
          { requestParameters = { sourceTypeOverride = [{ exists = true }] } },
          { requestParameters = { secondarySourcesOverride = [{ exists = true }] } },
          { requestParameters = { imageOverride = [{ exists = true }] } },
          { requestParameters = { serviceRoleOverride = [{ exists = true }] } },
          { requestParameters = { privilegedModeOverride = [{ exists = true }] } },
        ]
      }
    }
    platform_writes = {
      source        = ["aws.lambda", "aws.dynamodb", "aws.s3", "aws.events", "aws.logs", "aws.sns", "aws.sqs", "aws.kinesis", "aws.secretsmanager", "aws.kms", "aws.codebuild", "aws.cloudtrail", "aws.config"]
      "detail-type" = ["AWS API Call via CloudTrail"]
      detail = {
        readOnly     = [false]
        userIdentity = { sessionContext = { sessionIssuer = { arn = local.sandbox_issuers } } }
        "$or" = [
          { errorCode = [{ exists = true }] },
          { requestParameters = { functionName = [{ "anything-but" = { prefix = "${local.p}-sbx_" } }] } },
          { requestParameters = { tableName = [{ "anything-but" = { prefix = "${local.p}-sbx_" } }] } },
          { requestParameters = { bucketName = [{ "anything-but" = { prefix = "${local.p}-sbx-" } }] } },
        ]
      }
    }
  }
}
