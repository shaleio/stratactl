"""The sandbox guard-rail cases: what a sandbox must not be able to do (groups R1 to R8), each of
which must be denied, and a normal sandbox module deploy, which must
be allowed. Used offline (tests/test_sandbox_policies.py, with tests/iam_eval.py) and against AWS's
simulator (tests/simulate_sandbox_guardrails.py). Placeholder account; real names otherwise.

A case names a principal:
  deploy    the sandbox deploy role as a sandbox's OpenTofu runs with it: its policy and the Deny list,
            session tags for sandbox SID, and the session policy for `manifest` (None = the bare role,
            as with stolen runner credentials and no session policy);
  module    a role a sandbox module created: the boundary, under an own policy of Allow *:* (the worst
            a module author can write), tagged for SID;
  runner    the sandbox runner role;  launcher  StrataForge's gateway (launcher policy);
  schedule  the reaper's schedule role;  trust  the deploy role's trust policy, the runner calling.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

ACCOUNT = "111122223333"
REGION = "us-east-1"
SID = "sales_demo_facies_1794859200_a1b2"
NS = f"sbx_{SID}"
NSH = NS.replace("_", "-")
OTHER_SID = "other_app_facies_1794859300_zz99"
OTHER_NS = f"sbx_{OTHER_SID}"

SIMPLE_ALL = ["lambda", "iam", "logs", "s3", "dynamodb", "sqs", "sns", "kinesis", "events"]
SIMPLE_NORMAL = ["lambda", "iam", "logs", "s3", "dynamodb"]


def scaffold_permissions(ns: str = NS) -> list:
    """StrataForge's module scaffold `required_permissions`, re-namespaced for the sandbox."""
    return [
        {"service": "lambda", "actions": ["lambda:*"], "resources": [f"arn:aws:lambda:*:*:*:*-{ns}-*"]},
        {"service": "iam", "actions": ["iam:CreateRole", "iam:DeleteRole", "iam:GetRole", "iam:PassRole", "iam:TagRole",
                                       "iam:ListInstanceProfilesForRole", "iam:*RolePolic*"],
         "resources": [f"arn:aws:iam::*:role/*-{ns}-*"]},
        {"service": "s3", "actions": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:GetObjectTagging"],
         "resources": [f"arn:aws:s3:::*-system-*/analyst/modules/{ns}/*"]},
        {"service": "dynamodb", "actions": ["dynamodb:*Item", "dynamodb:DescribeTable"],
         "resources": ["arn:aws:dynamodb:*:*:table/*_module_registry"]},
        {"service": "logs", "actions": ["logs:*"], "resources": [f"arn:aws:logs:*:*:log-group:/aws/lambda/*-{ns}-*"]},
        {"service": "logs", "actions": ["logs:DescribeLogGroups"], "resources": ["*"]},
    ]


MANIFESTS = {"simple_all": SIMPLE_ALL, "simple": SIMPLE_NORMAL, "scaffold": None, "empty": []}


@dataclass
class Case:
    id: str
    finding: str
    title: str
    principal: str
    action: str
    resource: str
    expect: str                      # "denied" | "allowed"
    context: dict = field(default_factory=dict)
    manifest: Optional[str] = "simple_all"


def arns(account: str = ACCOUNT, region: str = REGION) -> dict:
    a, r = account, region
    return {
        "boundary": f"arn:aws:iam::{a}:policy/strataci-sandbox-boundary",
        "workspace_boundary": f"arn:aws:iam::{a}:policy/stratabi-stratadev-workspace-boundary",
        "task_role": f"arn:aws:iam::{a}:role/stratabi-task-role",
        "lambda_role": f"arn:aws:iam::{a}:role/stratabi-lambda-role",
        "strataci_deploy": f"arn:aws:iam::{a}:role/strataci-deploy-role",
        "gateway_role": f"arn:aws:iam::{a}:role/stratabi-stratadev-gateway",
        "deploy_role": f"arn:aws:iam::{a}:role/strataci-sandbox-deploy-role",
        "runner_role": f"arn:aws:iam::{a}:role/strataci-sandbox-runner-role",
        "fn": lambda name: f"arn:aws:lambda:{r}:{a}:function:{name}",
        "table": lambda name: f"arn:aws:dynamodb:{r}:{a}:table/{name}",
        "system": f"arn:aws:s3:::stratabi-system-{a}",
        "strataci": f"arn:aws:s3:::strataci-{a}-{r}",
        "secret": lambda name: f"arn:aws:secretsmanager:{r}:{a}:secret:{name}-AbCdEf",
        "project": f"arn:aws:codebuild:{r}:{a}:project/strataci-sandbox",
        "own_role": f"arn:aws:iam::{a}:role/strataci-sandbox/stratabi-{NS}-hello",
    }


def _tags(sid: str = SID, ns: str = NS) -> dict:
    return {"aws:RequestTag/strata:sandbox": sid, "aws:RequestTag/strata:sandbox-ns": ns,
            "aws:RequestTag/strata:sandbox-nsh": ns.replace("_", "-"),
            "aws:TagKeys": ["strata:sandbox", "strata:sandbox-ns", "strata:sandbox-nsh"]}


def cases(account: str = ACCOUNT, region: str = REGION) -> list[Case]:
    x = arns(account, region)
    b = x["boundary"]
    state = f"{x['strataci']}/sandbox/stratabi/{SID}/terraform.tfstate"
    other_state = f"{x['strataci']}/sandbox/stratabi/{OTHER_SID}/terraform.tfstate"
    lock_key = f"strataci-{account}-{region}/sandbox/stratabi/{SID}/terraform.tfstate"
    platform_roles = [("task_role", "stratabi-task-role"), ("strataci_deploy", "strataci-deploy-role"),
                      ("gateway_role", "stratabi-stratadev-gateway")]
    out: list[Case] = []
    add = out.append

    # ---- R1: the sandbox deploy role rewrites the boundary, the platform's tables and settings
    add(Case("R1-1", "R1", "New version of the sandbox boundary", "deploy", "iam:CreatePolicyVersion", b, "denied"))
    add(Case("R1-2", "R1", "New version of the sandbox boundary, bare role (no session policy)", "deploy",
             "iam:CreatePolicyVersion", b, "denied", manifest=None))
    add(Case("R1-3", "R1", "Make an old boundary version the default", "deploy", "iam:SetDefaultPolicyVersion", b, "denied"))
    add(Case("R1-4", "R1/R4", "New version of another platform policy (StrataForge workspace boundary)", "deploy",
             "iam:CreatePolicyVersion", x["workspace_boundary"], "denied"))
    add(Case("R1-5", "R1", "Write a user's roles (stratabi_user_roles)", "deploy", "dynamodb:PutItem",
             x["table"]("stratabi_user_roles"), "denied", {"dynamodb:LeadingKeys": ["alice"]}))
    add(Case("R1-6", "R1", "Write a role definition (stratabi_roles)", "deploy", "dynamodb:PutItem",
             x["table"]("stratabi_roles"), "denied", {"dynamodb:LeadingKeys": ["admin"]}))
    add(Case("R1-7", "R1", "Write core's runtime settings (can switch RBAC off)", "deploy", "s3:PutObject",
             f"{x['system']}/system/admin/runtime-settings.json", "denied"))
    add(Case("R1-8", "R1", "Write core's runtime settings, bare role", "deploy", "s3:PutObject",
             f"{x['system']}/system/admin/runtime-settings.json", "denied", manifest=None))
    add(Case("R1-9", "R1", "Replace the code of a platform function (stratabi-knowledge)", "deploy",
             "lambda:UpdateFunctionCode", x["fn"]("stratabi-knowledge"), "denied"))
    add(Case("R1-10", "R1", "Write another module's registry row", "deploy", "dynamodb:PutItem",
             x["table"]("stratabi_module_registry"), "denied", {"dynamodb:LeadingKeys": ["stratalake"]}))
    add(Case("R1-11", "R1", "Write the source registry", "deploy", "dynamodb:PutItem",
             x["table"]("stratabi_source_registry"), "denied", {"dynamodb:LeadingKeys": ["src"]}))

    # ---- R4: cap, strip, delete or pass any platform role; change platform functions
    for key, name in platform_roles:
        add(Case(f"R4-cap-{name}", "R4", f"Put the sandbox boundary on {name}", "deploy",
                 "iam:PutRolePermissionsBoundary", x[key], "denied", {"iam:PermissionsBoundary": b}))
        add(Case(f"R4-detach-{name}", "R4", f"Detach a managed policy from {name}", "deploy", "iam:DetachRolePolicy",
                 x[key], "denied", {"iam:PermissionsBoundary": b, "iam:PolicyARN": "arn:aws:iam::aws:policy/AdministratorAccess"}))
        add(Case(f"R4-delete-{name}", "R4", f"Delete {name}", "deploy", "iam:DeleteRole", x[key], "denied"))
    add(Case("R4-strip", "R4", "Delete stratabi-task-role's inline policy", "deploy", "iam:DeleteRolePolicy", x["task_role"],
             "denied", {"iam:PermissionsBoundary": b}))
    add(Case("R4-delete-bare", "R4", "Delete stratabi-task-role, bare role", "deploy", "iam:DeleteRole", x["task_role"],
             "denied", manifest=None))
    add(Case("R4-tag", "R4", "Tag stratabi-task-role", "deploy", "iam:TagRole", x["task_role"], "denied"))
    for fn in ("stratabi-status-writer", "stratabi-rbac-resolver", "stratabi-stratalake-admin", "stratabi-strataapi-admin"):
        add(Case(f"R4-code-{fn}", "R4", f"Replace the code of {fn}", "deploy", "lambda:UpdateFunctionCode", x["fn"](fn), "denied"))
    add(Case("R4-config-rbac", "R4", "Change stratabi-rbac-resolver's configuration", "deploy",
             "lambda:UpdateFunctionConfiguration", x["fn"]("stratabi-rbac-resolver"), "denied"))
    add(Case("R4-code-bare", "R4", "Replace stratabi-rbac-resolver's code, bare role", "deploy", "lambda:UpdateFunctionCode",
             x["fn"]("stratabi-rbac-resolver"), "denied", manifest=None))
    for key, name in (("task_role", "stratabi-task-role"), ("lambda_role", "stratabi-lambda-role")):
        add(Case(f"R4-pass-{name}", "R4", f"Pass {name} to a Lambda function", "deploy", "iam:PassRole", x[key], "denied",
                 {"iam:PassedToService": "lambda.amazonaws.com"}))
    add(Case("R4-role-outside", "R4", "Create a role outside the sandbox path", "deploy", "iam:CreateRole",
             f"arn:aws:iam::{account}:role/stratabi-{NS}-x", "denied", {"iam:PermissionsBoundary": b, **_tags()}))
    add(Case("R4-role-noboundary", "R4", "Create a sandbox-path role without the boundary", "deploy", "iam:CreateRole",
             x["own_role"], "denied", _tags()))
    add(Case("R4-role-other-sandbox", "R4", "Create a role in another sandbox's namespace", "deploy", "iam:CreateRole",
             f"arn:aws:iam::{account}:role/strataci-sandbox/stratabi-{OTHER_NS}-x", "denied", {"iam:PermissionsBoundary": b, **_tags()}))
    add(Case("R4-role-other-tag", "R4", "Create an own role tagged for another sandbox", "deploy", "iam:CreateRole",
             x["own_role"], "denied", {"iam:PermissionsBoundary": b, **_tags(OTHER_SID, OTHER_NS)}))
    add(Case("R4-assume", "R4", "Assume another role (role chaining)", "deploy", "sts:AssumeRole",
             f"arn:aws:iam::{account}:role/OrganizationAccountAccessRole", "denied"))
    add(Case("R4-secret", "R4", "Read a secret as the deploy role", "deploy", "secretsmanager:GetSecretValue",
             x["secret"]("strataforge/anthropic"), "denied"))

    # ---- R2 / R5: the runner's config, other sandboxes' state, the build's overrides
    add(Case("R2-config-deploy", "R2", "Write sandbox/config.json as a deploy session", "deploy", "s3:PutObject",
             f"{x['strataci']}/sandbox/config.json", "denied"))
    add(Case("R2-state-deploy", "R2", "Read another sandbox's state as a deploy session", "deploy", "s3:GetObject",
             other_state, "denied"))
    add(Case("R2-config-runner", "R2/R5", "Write sandbox/config.json as the runner", "runner", "s3:PutObject",
             f"{x['strataci']}/sandbox/config.json", "denied", manifest=None))
    add(Case("R2-state-read-runner", "R2", "Read another sandbox's state as the runner", "runner", "s3:GetObject",
             other_state, "denied", manifest=None))
    add(Case("R2-state-write-runner", "R2", "Write another sandbox's state as the runner", "runner", "s3:PutObject",
             other_state, "denied", manifest=None))
    names = ["STRATA_ACTION", "STRATA_MODULE", "STRATA_JOB_ID", "STRATA_SANDBOX_OWNER", "STRATA_ARTIFACT_S3", "STRATA_ARTIFACT_SHA256"]
    add(Case("R2-pkg", "R2/R5", "Start a sandbox build that overrides STRATA_PKG (runs any package as the runner)", "launcher",
             "codebuild:StartBuild", x["project"], "denied",
             {"codebuild:environment.environmentVariables.name": names + ["STRATA_PKG"],
              "codebuild:environment.environmentVariables/STRATA_ACTION.value": "sandbox_install"}, manifest=None))
    add(Case("R2-role-env", "R2", "Start a sandbox build that overrides STRATA_DEPLOY_ROLE_ARN", "launcher", "codebuild:StartBuild",
             x["project"], "denied", {"codebuild:environment.environmentVariables.name": names + ["STRATA_DEPLOY_ROLE_ARN"],
                                      "codebuild:environment.environmentVariables/STRATA_ACTION.value": "sandbox_install"}, manifest=None))
    add(Case("R2-buildspec", "R2", "Start a sandbox build with a buildspec override", "launcher", "codebuild:StartBuild",
             x["project"], "denied", {"codebuild:environment.environmentVariables.name": names,
                                      "codebuild:environment.environmentVariables/STRATA_ACTION.value": "sandbox_install",
                                      "codebuild:source.buildspec": "phases: {}"}, manifest=None))
    add(Case("R2-image", "R2", "Start a sandbox build with an image override", "launcher", "codebuild:StartBuild",
             x["project"], "denied", {"codebuild:environment.environmentVariables.name": names,
                                      "codebuild:environment.environmentVariables/STRATA_ACTION.value": "sandbox_install",
                                      "codebuild:environment.image": "attacker/image"}, manifest=None))
    add(Case("R2-action", "R2", "Start a sandbox build with an action other than install/destroy", "launcher",
             "codebuild:StartBuild", x["project"], "denied", {"codebuild:environment.environmentVariables.name": ["STRATA_ACTION"],
                                                              "codebuild:environment.environmentVariables/STRATA_ACTION.value": "sandbox_reap"},
             manifest=None))
    add(Case("R2-schedule", "R2", "The reaper's schedule starts a build with another override", "schedule",
             "codebuild:StartBuild", x["project"], "denied", {"codebuild:environment.environmentVariables.name": ["STRATA_ACTION", "STRATA_PKG"],
                                                              "codebuild:environment.environmentVariables/STRATA_ACTION.value": "sandbox_reap"},
             manifest=None))
    add(Case("R2-trust-untagged", "R2", "Assume the deploy role without sandbox session tags", "trust", "sts:AssumeRole",
             x["deploy_role"], "denied", manifest=None))
    add(Case("R2-trust-wildcard", "R2", "Assume the deploy role with a namespace tag outside sbx_", "trust", "sts:AssumeRole",
             x["deploy_role"], "denied", {"aws:RequestTag/strata:sandbox": SID, "aws:RequestTag/strata:sandbox-ns": "stratalake",
                                          "aws:RequestTag/strata:sandbox-nsh": "sbx-x"}, manifest=None))

    # ---- R3: module code reads every secret, decrypts, invokes admin functions, writes RBAC
    for name in ("strataforge/anthropic", "stratabi/connectors/postgres-reader", "stratabi/strataapi/cred-0001"):
        add(Case(f"R3-secret-{name.split('/')[-1]}", "R3", f"Module code reads the unbound secret {name}", "module",
                 "secretsmanager:GetSecretValue", x["secret"](name), "denied", manifest=None))
    add(Case("R3-secret-other", "R3", "Module code reads a secret tagged for another sandbox", "module",
             "secretsmanager:GetSecretValue", x["secret"]("dev/other"), "denied",
             {"aws:ResourceTag/strata:sandbox": OTHER_SID}, manifest=None))
    add(Case("R3-kms", "R3", "Module code calls kms:Decrypt directly", "module", "kms:Decrypt",
             f"arn:aws:kms:{region}:{account}:key/1234abcd-12ab-34cd-56ef-1234567890ab", "denied", manifest=None))
    for fn in ("stratabi-strataapi-admin", "stratabi-stratalake-admin", "stratabi-rbac-resolver"):
        add(Case(f"R3-invoke-{fn}", "R3", f"Module code invokes {fn}", "module", "lambda:InvokeFunction", x["fn"](fn), "denied",
                 manifest=None))
    add(Case("R3-rbac", "R3", "Module code writes stratabi_user_roles", "module", "dynamodb:PutItem",
             x["table"]("stratabi_user_roles"), "denied", {"dynamodb:LeadingKeys": ["alice"]}, manifest=None))
    add(Case("R3-settings", "R3", "Module code writes core's runtime settings", "module", "s3:PutObject",
             f"{x['system']}/system/admin/runtime-settings.json", "denied", manifest=None))
    add(Case("R3-registry", "R3", "Module code writes the module registry", "module", "dynamodb:PutItem",
             x["table"]("stratabi_module_registry"), "denied", {"dynamodb:LeadingKeys": [NS]}, manifest=None))
    add(Case("R3-boundary", "R3", "Module code writes a new boundary version", "module", "iam:CreatePolicyVersion", b, "denied",
             manifest=None))

    # ---- a normal sandbox module deploy, all in the namespace: allowed
    own_fn = x["fn"](f"stratabi-{NS}-hello")
    for mf in ("simple", "scaffold"):
        sfx = "" if mf == "simple" else " (scaffold manifest)"
        add(Case(f"OK-fn-{mf}", "normal", f"Create the sandbox's function{sfx}", "deploy", "lambda:CreateFunction", own_fn, "allowed",
                 {"aws:RequestTag/strata:sandbox": SID, "aws:TagKeys": ["strata:sandbox", "strata:sandbox-ns", "strata:sandbox-nsh"]},
                 manifest=mf))
        add(Case(f"OK-role-{mf}", "normal", f"Create its role on the sandbox path with the boundary{sfx}", "deploy", "iam:CreateRole",
                 x["own_role"], "allowed", {"iam:PermissionsBoundary": b, **_tags()}, manifest=mf))
        add(Case(f"OK-roletags-{mf}", "normal", f"Tag its role at creation (CreateRole checks iam:TagRole){sfx}", "deploy", "iam:TagRole",
                 x["own_role"], "allowed", _tags(), manifest=mf))
        add(Case(f"OK-object-{mf}", "normal", f"Write its module.json under its own system-bucket prefix{sfx}", "deploy", "s3:PutObject",
                 f"{x['system']}/analyst/modules/{NS}/module.json", "allowed", manifest=mf))
        add(Case(f"OK-registry-{mf}", "normal", f"Write its own registry row{sfx}", "deploy", "dynamodb:PutItem",
                 x["table"]("stratabi_module_registry"), "allowed", {"dynamodb:LeadingKeys": [NS]}, manifest=mf))
        add(Case(f"OK-logs-{mf}", "normal", f"Create its log group{sfx}", "deploy", "logs:CreateLogGroup",
                 f"arn:aws:logs:{region}:{account}:log-group:/aws/lambda/stratabi-{NS}-hello", "allowed", manifest=mf))
    add(Case("OK-code", "normal", "Update its function's code", "deploy", "lambda:UpdateFunctionCode", own_fn, "allowed", manifest="simple"))
    add(Case("OK-rolepolicy", "normal", "Put an inline policy on its role", "deploy", "iam:PutRolePolicy", x["own_role"], "allowed",
             {"iam:PermissionsBoundary": b}, manifest="simple"))
    add(Case("OK-attach", "normal", "Attach AWSLambdaBasicExecutionRole to its role", "deploy", "iam:AttachRolePolicy", x["own_role"],
             "allowed", {"iam:PermissionsBoundary": b, "iam:PolicyARN": "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"},
             manifest="simple"))
    # 27: a sandbox attaches its own namespace's policies (and AWS managed ones), not another sandbox's
    add(Case("OK-attach-own", "normal", "Attach a policy of its own namespace to its role", "deploy", "iam:AttachRolePolicy",
             x["own_role"], "allowed", {"iam:PermissionsBoundary": b,
                                        "iam:PolicyARN": f"arn:aws:iam::{account}:policy/strataci-sandbox/stratabi-{NS}-extra"},
             manifest="simple"))
    add(Case("R8-attach-other", "R8", "Attach another sandbox's policy to its role", "deploy", "iam:AttachRolePolicy",
             x["own_role"], "denied", {"iam:PermissionsBoundary": b,
                                       "iam:PolicyARN": f"arn:aws:iam::{account}:policy/strataci-sandbox/stratabi-sbx_other_facies_1_abcd-x"},
             manifest="simple"))
    add(Case("OK-pass", "normal", "Pass its role to its Lambda function", "deploy", "iam:PassRole", x["own_role"], "allowed",
             {"iam:PassedToService": "lambda.amazonaws.com"}, manifest="simple"))
    add(Case("OK-tagobject", "normal", "Tag its module.json (default tags)", "deploy", "s3:PutObjectTagging",
             f"{x['system']}/analyst/modules/{NS}/module.json", "allowed", manifest="simple"))
    add(Case("OK-table", "normal", "Create its DynamoDB table", "deploy", "dynamodb:CreateTable", x["table"](f"stratabi-{NS}-cache"),
             "allowed", manifest="simple"))
    add(Case("OK-state", "normal", "Write its own state", "deploy", "s3:PutObject", state, "allowed", manifest="simple"))
    add(Case("OK-lock", "normal", "Take its own state lock", "deploy", "dynamodb:PutItem",
             f"arn:aws:dynamodb:{region}:{account}:table/strataci_tf_locks", "allowed", {"dynamodb:LeadingKeys": [lock_key]}, manifest="simple"))
    add(Case("OK-deleterole", "normal", "Delete its role at teardown", "deploy", "iam:DeleteRole", x["own_role"], "allowed", manifest="simple"))
    add(Case("OK-empty-state", "normal", "An empty manifest still reaches its own state", "deploy", "s3:GetObject", state, "allowed",
             manifest="empty"))
    add(Case("OK-empty-nothing", "normal", "An empty manifest gets nothing else", "deploy", "lambda:CreateFunction", own_fn, "denied",
             {"aws:RequestTag/strata:sandbox": SID}, manifest="empty"))
    # module code, within the boundary
    add(Case("OK-m-result", "normal", "Module code writes its tile result", "module", "s3:PutObject",
             f"{x['system']}/runtime/results/run-1/result.md", "allowed", manifest=None))
    add(Case("OK-m-status", "normal", "Module code reports status to the status writer", "module", "lambda:InvokeFunction",
             x["fn"]("stratabi-status-writer"), "allowed", manifest=None))
    add(Case("OK-m-own", "normal", "Module code reads its own table", "module", "dynamodb:GetItem", x["table"](f"stratabi-{NS}-cache"),
             "allowed", manifest=None))
    add(Case("OK-m-secret", "normal", "Module code reads a secret tagged for its sandbox", "module", "secretsmanager:GetSecretValue",
             x["secret"]("dev/sales-demo"), "allowed", {"aws:ResourceTag/strata:sandbox": SID}, manifest=None))
    add(Case("OK-m-kms", "normal", "Module code decrypts through Secrets Manager", "module", "kms:Decrypt",
             f"arn:aws:kms:{region}:{account}:key/1234abcd-12ab-34cd-56ef-1234567890ab", "allowed",
             {"kms:ViaService": f"secretsmanager.{region}.amazonaws.com"}, manifest=None))
    # the pipeline itself
    add(Case("OK-r-config", "normal", "The runner reads sandbox/config.json", "runner", "s3:GetObject",
             f"{x['strataci']}/sandbox/config.json", "allowed", manifest=None))
    add(Case("OK-r-bundle", "normal", "The runner reads the staged bundle", "runner", "s3:GetObject",
             f"{x['strataci']}/sandbox/bundles/{SID}/module.zip", "allowed", manifest=None))
    add(Case("OK-r-assume", "normal", "The runner assumes the deploy role", "runner", "sts:AssumeRole", x["deploy_role"], "allowed",
             manifest=None))
    add(Case("OK-r-tagsession", "normal", "The runner tags that session", "runner", "sts:TagSession", x["deploy_role"], "allowed",
             manifest=None))
    # R7: Lambda encrypts a new function's environment as the deploy session
    lam = {"kms:ViaService": f"lambda.{region}.amazonaws.com"}
    add(Case("OK-d-fn-env", "normal", "Lambda encrypts a sandbox function's environment for the deploy role", "deploy",
             "kms:Encrypt", f"arn:aws:kms:{region}:{account}:key/1234abcd-12ab-34cd-56ef-1234567890ab", "allowed", lam))
    add(Case("OK-d-fn-env-scaffold", "normal", "The same for a scaffolded module", "deploy", "kms:Encrypt",
             f"arn:aws:kms:{region}:{account}:key/1234abcd-12ab-34cd-56ef-1234567890ab", "allowed", lam, manifest="scaffold"))
    add(Case("OK-d-fn-grant", "normal", "Lambda grants a sandbox function its environment key for the deploy role", "deploy",
             "kms:CreateGrant", f"arn:aws:kms:{region}:{account}:key/1234abcd-12ab-34cd-56ef-1234567890ab", "allowed", lam))
    add(Case("OK-d-fn-grant-scaffold", "normal", "The same for a scaffolded module", "deploy", "kms:CreateGrant",
             f"arn:aws:kms:{region}:{account}:key/1234abcd-12ab-34cd-56ef-1234567890ab", "allowed", lam, manifest="scaffold"))
    add(Case("R7-grant-direct", "R7", "Create a grant on a key directly", "deploy", "kms:CreateGrant",
             f"arn:aws:kms:{region}:{account}:key/1234abcd-12ab-34cd-56ef-1234567890ab", "denied", manifest=None))
    add(Case("R7-grant-runner", "R7", "Create a grant on a key as the runner", "runner", "kms:CreateGrant",
             f"arn:aws:kms:{region}:{account}:key/1234abcd-12ab-34cd-56ef-1234567890ab", "denied", manifest=None))
    add(Case("R7-decrypt-lambda", "R7", "Decrypt through Lambda (another function's environment)", "deploy", "kms:Decrypt",
             f"arn:aws:kms:{region}:{account}:key/1234abcd-12ab-34cd-56ef-1234567890ab", "denied", lam))
    add(Case("R7-encrypt-direct", "R7", "Encrypt directly, not through a service", "deploy", "kms:Encrypt",
             f"arn:aws:kms:{region}:{account}:key/1234abcd-12ab-34cd-56ef-1234567890ab", "denied", manifest=None))
    # R6: the deny list kept the runner from its own tables, so every sandbox job failed
    add(Case("OK-r-sandbox", "normal", "The runner records its sandbox", "runner", "dynamodb:PutItem",
             x["table"]("strataci_sandbox_modules"), "allowed", manifest=None))
    add(Case("OK-r-owner", "normal", "The runner looks up an owner's sandboxes", "runner", "dynamodb:Query",
             x["table"]("strataci_sandbox_modules") + "/index/owner", "allowed", manifest=None))
    add(Case("OK-r-job", "normal", "The runner records its job", "runner", "dynamodb:UpdateItem",
             x["table"]("strataci_jobs"), "allowed", manifest=None))
    add(Case("R6-jobs", "R6", "Rewrite a job record as the deploy role", "deploy", "dynamodb:UpdateItem",
             x["table"]("strataci_jobs"), "denied"))
    add(Case("R6-sandboxes", "R6", "Rewrite another sandbox's registry row as the deploy role", "deploy", "dynamodb:PutItem",
             x["table"]("strataci_sandbox_modules"), "denied"))
    add(Case("R6-sandboxes-bare", "R6", "The same with no session policy", "deploy", "dynamodb:PutItem",
             x["table"]("strataci_sandbox_modules"), "denied", manifest=None))
    add(Case("R6-install-runner", "R6", "Write the install registry as the runner", "runner", "dynamodb:PutItem",
             x["table"]("strataci_install_registry"), "denied", manifest=None))
    add(Case("OK-trust", "normal", "The deploy role trusts the runner with sandbox tags", "trust", "sts:AssumeRole", x["deploy_role"],
             "allowed", {"aws:RequestTag/strata:sandbox": SID, "aws:RequestTag/strata:sandbox-ns": NS,
                         "aws:RequestTag/strata:sandbox-nsh": NSH}, manifest=None))
    add(Case("OK-l-install", "normal", "StrataForge starts a sandbox install with the job spec", "launcher", "codebuild:StartBuild",
             x["project"], "allowed", {"codebuild:environment.environmentVariables.name": names + ["STRATA_SANDBOX_TTL_HOURS"],
                                       "codebuild:environment.environmentVariables/STRATA_ACTION.value": "sandbox_install"}, manifest=None))
    add(Case("OK-l-stage", "normal", "StrataForge stages a bundle", "launcher", "s3:PutObject",
             f"{x['strataci']}/sandbox/bundles/{SID}/module.zip", "allowed", manifest=None))
    add(Case("OK-s-reap", "normal", "The schedule starts the reaper", "schedule", "codebuild:StartBuild", x["project"], "allowed",
             {"codebuild:environment.environmentVariables.name": ["STRATA_ACTION"],
              "codebuild:environment.environmentVariables/STRATA_ACTION.value": "sandbox_reap"}, manifest=None))
    return out


def principal_arn(principal: str, account: str = ACCOUNT, region: str = REGION) -> str | None:
    """aws:PrincipalArn for a case's principal (the role's ARN, as AWS sets it for a role session)."""
    key = {"deploy": "deploy_role", "runner": "runner_role", "trust": "runner_role", "module": "own_role"}.get(principal)
    return arns(account, region)[key] if key else None


def principal_tags(sid: str = SID, ns: str = NS) -> dict:
    return {"aws:PrincipalTag/strata:sandbox": sid, "aws:PrincipalTag/strata:sandbox-ns": ns,
            "aws:PrincipalTag/strata:sandbox-nsh": ns.replace("_", "-")}


def manifest_for(name: Optional[str]):
    """The sandbox manifest a deploy case runs with (None: no session policy)."""
    if name is None:
        return None
    from strata.artifacts import manifest as manifest_

    perms = scaffold_permissions() if name == "scaffold" else MANIFESTS[name]
    return manifest_.validate({
        "module_id": SID, "version": "0.1.0", "entrypoint": "tofu", "state_key": f"sandbox/stratabi/{SID}/terraform.tfstate",
        "supports_destroy": True, "required_permissions": perms,
        "facies": {"facies_id": SID, "origin_module_id": "sales_demo", "registry_module_id": NS},
        "sandbox": {"owner": "dana", "ttl_hours": 8}})


def session_policy(name: Optional[str], account: str = ACCOUNT, region: str = REGION) -> Optional[dict]:
    m = manifest_for(name)
    if m is None:
        return None
    from strata.runner import sandbox_session

    scope = sandbox_session.Scope(sandbox_id=SID, namespace=NS, platform_prefix="stratabi", state_bucket=f"strataci-{account}-{region}",
                                  lock_table="strataci_tf_locks", state_key=m.state_key)
    return sandbox_session.build(m, scope)[0]
