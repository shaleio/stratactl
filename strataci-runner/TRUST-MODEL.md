# StrataCI trust model

StrataCI is the execution plane `stratactl bootstrap` creates in your AWS account: a CodeBuild runner, a bucket and
tables for state, and the roles that run OpenTofu for StrataBI and its modules. It is a **template**. It exists so a
team can install StrataBI without building a pipeline first, and it is meant to be replaced by your own CI/CD. Your
pipeline may also manage StrataBI's RBAC (role definitions as code).

Two pipelines, two trust models:

- **The main pipeline** installs the platform and the modules an operator chooses. Its deploy role can do almost
  anything a module might need. That is deliberate, and it has a consequence: **whoever decides what a main deploy
  runs holds that role's power.**
- **The sandbox pipeline** (off by default) deploys modules still under development, so it runs developer code. Its
  defaults keep that code away from the platform: the **sandbox guard rails** below. Whatever replaces StrataCI must
  keep them (invariants 1 to 5). For production, run sandboxes in a separate development account (recommendation 6).

Names below use the default prefixes `strataci` (variable `name_prefix`) and `stratabi` (StrataBI's `name_prefix`,
the bootstrap's `sandbox_platform_prefix`). The roles are defined in `stratactl/src/strata/bootstrap/infra/main.tf`
and `sandbox.tf`; every sandbox policy document is in `bootstrap/infra/modules/sandbox_policies`.
`strataci-runner/infra/` is a copy of the main pipeline.

## The roles

| Role / policy | Created | What it may do |
|---|---|---|
| `strataci-runner-role` | always | The CodeBuild runner itself: StrataCI's bucket and tables, its logs, and assuming the deploy role. |
| `strataci-deploy-role` | always | Broad on `*`: `s3:*`, `dynamodb:*`, `lambda:*`, `iam:*`, `logs:*`, `kms:*`, `ec2:*`, `ecs:*` and more. Narrowed per run by a session policy (below). Denied: IAM users, access keys and identity providers, `sts:AssumeRole*`, and changes to StrataCI's own roles and operator policy. |
| `strataci-operator` | always | Attach to the engineers who run `stratactl`: start runner builds, read their logs, read and write StrataCI's registries and bucket. |
| `strataci-sandbox-runner-role` | `sandbox_modules_enabled = true` (default false) | Reads `sandbox/config.json`, staged bundles and its package under `sandbox/` (not any sandbox's state); writes nothing in S3; the sandbox registry and jobs; its log group; assumes the sandbox deploy role, with session tags; reads its own build's definition. Carries the Deny list, which leaves it the sandbox registry and jobs tables. |
| `strataci-sandbox-deploy-role` | with sandboxes | Writes only inside **one** sandbox's namespace, named through the session tags the runner sets (below). Its trust policy accepts only the sandbox runner, and only with those tags. KMS: decrypt only through S3; encrypt, and grants, only through Lambda (a function's environment variables). Attaches to its roles only its own namespace's policies or AWS managed ones. Carries the Deny list. |
| `strataci-sandbox-boundary` | with sandboxes | The ceiling for every role a sandbox module creates (module code): its own namespace, the tile contract, secrets tagged for it, `kms:Decrypt` through Secrets Manager only, account data reads (a setting), and the Deny list. |
| `strataci-sandbox-guardrails-data`, `-control` | with sandboxes | The Deny list, on the sandbox deploy and runner roles. |
| `strataci-sandbox-launcher` | with sandboxes | For what launches sandboxes (StrataForge's gateway): stage a bundle, start and watch sandbox builds with the job spec only, read the registry. |

## The main pipeline: why its deploy role is broad

A module's OpenTofu creates whatever the module needs: functions, their roles, tables, buckets, queues, schedules.
StrataCI cannot know that list ahead of time, so the deploy role holds the union and each run is narrowed instead:

- **The session policy comes from the module.** The runner assumes the deploy role with a session policy built from
  the bundle's `required_permissions` (`stratabi-module.json`). Effective rights are the role's intersected with that
  policy. A module whose entries are all structured (`service` / `actions` / `resources`) gets exactly what it
  declares, plus its own state object and the state lock. A module that declares service names as strings (the simple
  form), or declares nothing, gets the **whole** deploy role. Nothing checks who published such a bundle: installing
  it is trusting it with that role.
- **The guards check shape, not policy content.** The plan guard refuses destroying protected resources and Lambda
  functions named outside the deployment; the Facies guard refuses resources outside a module's namespace. Neither
  reads the IAM policies a module writes.
- **Module code runs in the build.** OpenTofu providers, data sources and provisioners execute during plan and
  apply, inside the CodeBuild container, with the deploy session and the build's own environment. A session policy
  limits what the deploy credentials can do; it is not a sandbox for code.

None of this is a defect in a pipeline whose builds only ever run bundles you trust. It becomes one the moment
someone you would not make an account administrator can choose what a main build runs.

## Sandbox guard rails

A sandbox module is a developer's code, deployed by `strataforge sandbox deploy` through StrataCI's sandbox pipeline
and torn down when it expires. The sandbox pipeline does not trust it with anything outside its own namespace.

### The invariants (1 to 5): what any replacement CI must keep

**1. Namespace.** Every resource a sandbox deploy creates is

- named `<platform prefix>-<namespace>…` where the namespace is `sbx_<form of the sandbox id>` (for example
  `stratabi-sbx_sales_demo_facies_1794859200_a1b2-hello`; S3 buckets use the hyphen form `stratabi-sbx-…`). The
  module id in StrataBI's registry is the namespace itself, so StrataBI calls the functions as it calls any module's;
- placed: IAM roles and managed policies under the path `/strataci-sandbox/`, every role with the sandbox
  permissions boundary and a trust policy for `lambda.amazonaws.com` only;
- tagged `strata:sandbox = <sandbox id>`, `strata:sandbox-ns = <namespace>`, `strata:sandbox-nsh = <hyphen form>`.

The runner **injects** these (an OpenTofu override sets `local.module_id`, each role's and policy's path and
boundary, and the default provider's `default_tags`; variables such as `name_prefix` and `permissions_boundary`)
and **refuses** a plan that reaches outside: a name outside the namespace, a role elsewhere or without the
boundary, a trust policy for anyone but Lambda, a resource without the tags, IAM users, keys, identity providers,
function URLs, a provisioner, or a module-registry row that lists anything but the sandbox's own functions or is not
marked as the owner's sandbox (checked again after apply: StrataBI calls the functions a row lists, with its own
role). `runner/sandbox_guard.py`.

**2. A deploy role scoped to the namespace.** The runner assumes `strataci-sandbox-deploy-role` with three session
tags (the sandbox id, the namespace, its hyphen form); the trust policy refuses a session without them or with a
namespace outside `sbx_*`. The role's permissions name resources through those tags
(`${aws:PrincipalTag/strata:sandbox-ns}`), so a session reaches one sandbox:

- Lambda, logs, DynamoDB, S3 (sandbox buckets, and the namespace's keys in StrataBI's system bucket), SQS, SNS,
  Kinesis and EventBridge rules: writes only on names in the namespace; its own registry row only
  (`dynamodb:LeadingKeys`); its own state object and lock.
- IAM: create, tag, put-boundary and delete roles and policies only under `/strataci-sandbox/` and in the
  namespace, roles only with the boundary; `iam:PassRole` only for those roles, only to `lambda.amazonaws.com`
  (StrataForge's templates use roles only for their functions; EventBridge, SQS and Kinesis reach a function
  through its own permission or role); new roles, functions and policies carry this sandbox's tags, which are
  never changed or removed.
- No `CreatePolicyVersion` / `DeletePolicy*` outside the path, so the boundary cannot be rewritten; no secrets,
  no role chaining, no CodeBuild, no public function URLs or `*` invoke permissions.

And the **Deny list** (the guardrails policies, on the deploy and runner roles) keeps the platform's critical
pieces out of reach whatever the allows say: StrataBI's RBAC tables (`<prefix>_roles`, `<prefix>_user_roles`),
source registry, external blocks, knowledge rules, tile status and dashboards tables; the module registry except
`sbx_*` rows; `system/*` (run-time settings, module settings), dashboards, themes and external blocks in the
system bucket; every Lambda function and every IAM role outside the sandbox namespace and path (core's functions
and roles, the RBAC resolver, the status writer, StrataLake's and StrataAPI's admin functions, StrataCI's and
StrataForge's roles); invoking any function but the sandbox's own and the status writer; every policy outside the
path, the boundary and the guardrails policies by name; IAM users, keys, identity providers; Organizations,
account, CloudFormation, CodeBuild changes; CloudTrail and Config changes; secret and key management; and
StrataCI's own registries, settings (`config/*`, `sandbox/config.json`, `bootstrap/*`), staged bundles, cached
artifacts, logs, schedules and alert topic.

**3. A session policy on every deploy.** The runner always adds a session policy built from the manifest
(`runner/sandbox_session.py`): the declared services, on resources whose ARN carries the namespace (declared
resources are not used); a simple-form manifest gets those services within the namespace, an empty one gets
nothing but its own state. Services outside lambda, iam, logs, s3, dynamodb, sqs, sns, kinesis and events are not
granted. Code never runs as the bare deploy role.

**4. A boundary for module code.** `strataci-sandbox-boundary`, on every role a sandbox creates:

- its own namespace (found through the role's own tags) instead of `*`; the tile contract (write a result under
  `runtime/results/`, invoke the status writer);
- secrets only where the secret grants the sandbox access: an administrator tags the secret
  `strata:sandbox = <sandbox id>`. The next step is the resource-policy pattern in StrataAPI's
  `docs/module-secrets.md` (a policy on each secret naming the roles bound to it), which closes what a tag alone
  cannot;
- `kms:Decrypt` only through Secrets Manager (`kms:ViaService`; the bootstrap's `sandbox_kms_via_services` adds
  others, e.g. `s3` for objects encrypted with a customer managed key);
- reads of the account's data (S3 objects, Athena queries and their results, Glue, OpenSearch, Redshift Data API),
  as the query, cache and OpenSearch templates need; `sandbox_module_data_reads = false` removes them;
- the same Deny list, and no IAM, role chaining, CodeBuild, CloudFormation, CloudTrail or Config at all.

**5. Runner hygiene.**

- No credentials in any file. OpenTofu gets the deploy session in its environment and nothing else from the
  build: no runner credentials, no container-credential endpoint, no job spec; the state backend uses the same
  session, which reaches only `sandbox/<deployment>/<sandbox id>/terraform.tfstate` and its lock.
- Only allow-listed providers (hashicorp aws, archive, null, random, time, local, tls), checked after `init` and
  before anything is planned; no provisioners; no override files of the bundle's own (StrataForge's
  `facies_override.tf` aside).
- Only the platform writes `sandbox/config.json` (the bootstrap; the runner, deploy and sandbox roles are denied
  it). The runner takes the deploy role, boundary and platform prefix from it, never from the build environment,
  and refuses a pipeline whose config predates the guard rails.
- Builds start only through the launcher: StrataForge's gateway starts them for a developer whose sign-in was
  verified (`alb_oidc` or `jwt`) and whom StrataBI's RBAC grants `stratadev:sandbox_modules` (or `*`), or whom
  the install-time list names; with RBAC off and no list, nobody. The reaper's schedule starts the reap only.
- A sandbox build accepts no environment override beyond the job spec: `STRATA_ACTION` (`sandbox_install` or
  `sandbox_destroy`), `STRATA_MODULE`, `STRATA_JOB_ID`, `STRATA_SANDBOX_OWNER`, `STRATA_ARTIFACT_S3` (exactly
  `sandbox/bundles/<id>/module.zip`), `STRATA_ARTIFACT_SHA256`, `STRATA_SANDBOX_TTL_HOURS`; the schedule may set
  `STRATA_ACTION=sandbox_reap` only. The launcher and schedule policies refuse anything else in IAM (environment
  names and values, and any buildspec, source, image, environment type, compute, privileged mode, certificate,
  registry credential, service role, artifacts, encryption key or log location override), and the runner compares
  its own build with the project (environment, image, role, buildspec and source) before it deploys anything.
  CodeBuild's install phase (OpenTofu and the runner's package) runs before that check, so the IAM limits on who
  may start sandbox builds, and with what, are the control: grant `codebuild:StartBuild` on the sandbox project to
  nobody else. Detection (7) reports a sandbox build started with a buildspec, source, image or role override.

What stays open, by design or for later: a sandbox's code can read the account's data when data reads are on (as a
Builder's Athena tiles can); a sandbox can still read and write what other sandboxes own if someone holds the runner
role's own credentials (the trust policy requires a `sbx_` namespace tag, which bounds it to sandboxes); module code
with internet access can send out what it reads; and secrets granted by tag rest on who may tag them.

### Recommendation 6: a separate account

For production, put sandbox modules in a **separate development account** with its own StrataBI and its own
StrataCI, and keep `sandbox_modules_enabled = false` in the production account. Same-account sandboxes are for
evaluation: the guard rails keep sandbox code away from the platform, but data, quotas and costs are still shared.

If you use AWS Organizations and must run sandboxes beside other workloads, an SCP can enforce the same Deny list
account-wide for the sandbox principals (roles under `/strataci-sandbox/`, the sandbox deploy role and the sandbox
runner role), so it holds even if someone edits the roles' own policies:
`examples/sandbox-guardrails-scp.example.json` (three policies, to fit the 5,120-character SCP limit; for this
account the bootstrap's output `sandbox_scp_examples` gives the same with real names). It is an example: review it,
and note that it uses `NotResource`, which SCPs accept since AWS Organizations moved to the full IAM policy
language (check your organization's; the deploy and runner roles carry these statements anyway).

### Detection 7 (optional)

- `sandbox_detection_enabled = true`: EventBridge rules on CloudTrail management events that publish to the SNS
  topic `<prefix>-sandbox-alerts` (subscribe an address with `sandbox_alert_email`) when a sandbox principal makes
  an IAM write outside the sandbox path or namespace, or writes a Lambda function, DynamoDB table or S3 bucket
  outside the namespace (writes to other services outside the namespace are reported only when refused), on every
  refused attempt, and when anyone starts a sandbox build with a buildspec, source, image or role override. Needs a trail that records management events; IAM's events reach EventBridge in `us-east-1`
  only. Object and item writes are data events: add the system bucket and StrataBI's tables to your trail's data
  events to see those too. Cost: the rules are free (AWS service events on the default bus), SNS e-mail is free up
  to 1,000 notifications a month, the trail's first copy of management events is free; expect $0 a month.
- `sandbox_config_rule_enabled = true`: an AWS Config rule (a Guard custom policy, no Lambda) that every IAM role
  under `/strataci-sandbox/` carries the sandbox boundary. Needs a Config recorder that records IAM roles (the
  bootstrap does not create one). Cost: $0.003 per configuration item recorded and $0.001 per rule evaluation;
  with a recorder limited to IAM roles, cents a month.

### Upgrading: sandboxes deployed before the guard rails

Sandboxes deployed before the guard rails live outside the sandbox namespace (no `sbx_`, roles at `/`), and the new
sandbox deploy role cannot change them. They must be removed and redeployed into the namespace:

1. **Before** updating the bootstrap, list the live sandboxes and destroy them with the current pipeline:
   `strataforge sandbox list` / `strataforge sandbox destroy <id>` for each developer, or wait until the reaper has
   destroyed every expired one. An administrator can list them all:
   `aws dynamodb scan --table-name strataci_sandbox_modules --projection-expression "sandbox_id,#s,#o,expires_at" --expression-attribute-names '{"#s":"status","#o":"owner"}'`.
   The sandbox pipeline installs the newest stratactl unless `sandbox_strata_pkg` pins one: to destroy with the
   old runner after a new stratactl is out, set `sandbox_strata_pkg` to the old version first.
2. Update StrataCI with the new stratactl: `stratactl bootstrap --run` (review the plan: the sandbox deploy, runner
   and schedule roles' policies, the boundary and the launcher policy change; two guardrails policies are added).
   A runner from this version refuses to run on a sandbox pipeline whose `sandbox/config.json` predates the guard
   rails and says so.
3. Update StrataForge (its gateway grants sandboxes only to signed, RBAC-authorized developers; its CLI builds the
   `sbx_` namespace). With RBAC off, list the developers who may deploy sandboxes in StrataForge's install-time
   `sandbox_modules` list, or turn RBAC on and grant `stratadev:sandbox_modules`.
4. Developers redeploy as **new** sandboxes: `strataforge sandbox deploy <project>` (without `--into`).
5. A sandbox the new pipeline meets from before the guard rails is refused (deploy) or recorded as `legacy` with an
   explanation (destroy, reaper), and the reaper leaves it. An administrator removes what such a sandbox left: its
   Lambda functions, IAM roles and log groups named `<prefix>-<old namespace>-…`, its registry row
   (`module_id = <old namespace>`) in `<prefix>_module_registry`, its objects under `analyst/modules/<old namespace>/`
   in the system bucket, and its state object (the registry row's `state_key`). Delete them by name with your own
   credentials; do **not** run the sandbox's OpenTofu with administrator credentials (it is the developer's code).

## Who must be trusted

Treat each of these as equivalent to the main deploy role, which is close to administrator of the account:

- Anyone who can start a main StrataCI build with inputs of their choosing: the `strataci-operator` policy,
  `codebuild:StartBuild` on the runner project, `stratactl install` / `update` / `dev install`.
- Anyone who can write to StrataCI's bucket: it holds the bundles the runner installs, the sandbox configuration,
  and, when `strata_pkg` points there, the CLI package the runner installs and runs.
- Whoever authors or publishes the bundles you install on the main pipeline: review a third-party module's
  `required_permissions` before installing it (strings or an empty list mean the full role). A bundle StrataHQ delivers
  is installed only with a valid StrataHQ signature; set `require_signature` to refuse every bundle without one.
- Anyone who can change the sandbox pipeline itself (the bootstrap, the roles' policies, the CodeBuild project) or
  attach the sandbox launcher policy to something other than StrataForge's gateway.
- If your CI/CD manages StrataBI RBAC as code: whoever can merge to that branch, change that workflow, or run it
  decides who sees what in StrataBI. Protect it as you protect the admin console.

A developer who may deploy sandboxes is not in this list: the guard rails bound what their code can reach to
their sandbox, the account's data (if data reads are on) and the tile contract.

## What to restrict

1. **Run sandboxes in a separate development account** for production (recommendation 6); keep
   `sandbox_modules_enabled = false` beside production platforms.
2. **Decide who may deploy sandboxes** in StrataBI's RBAC (`stratadev:sandbox_modules`) or StrataForge's list, and
   use verified sign-in.
3. **Scope who can steer a main build:** the operator policy and `codebuild:StartBuild` only for account
   administrators of the workload; write access to StrataCI's bucket only for the runner role and those operators;
   CloudTrail data events on that bucket.
4. **Require structured `required_permissions`** for main-pipeline bundles that are not signed by a publisher you
   trust with the deploy role, and read them before installing.
5. **Watch:** turn on the sandbox detection (7), and alert on `CreatePolicyVersion` / `SetDefaultPolicyVersion` for
   any policy used as a permissions boundary.
6. **One StrataBI per account** (or per workload account) keeps "administrator of the account" the blast radius you
   accepted for the main pipeline.

## Secrets a module is bound to

A module should read the secrets it is bound to and nothing else, and neither the deploy role nor another module
should read them. Tag-conditioned IAM on the module's own role is not enough on its own: the module's author writes
that role's policy, and a role that simply holds `secretsmanager:GetSecretValue` on `*` ignores the tags (a sandbox
role cannot: its boundary allows only secrets tagged for its sandbox). Put the grant on the secret instead:

- one secret per credential, encrypted with a customer managed KMS key whose policy allows `kms:Decrypt` only
  through Secrets Manager (`kms:ViaService`) and only for those secrets (`kms:EncryptionContext:SecretARN`);
- a **resource policy on each secret** that denies `GetSecretValue` to every principal except the roles bound to
  it, pinned by role unique id (`aws:userid`) so a role re-created under the same name does not inherit access, and
  that lets only the binding service (not the deploy role) change the secret's tags, policy or value;
- the binding is an administrator's act after the install, resolved from the deployed functions' roles, never from
  what the module declares;
- the deploy role carries an explicit Deny on reading secret values and on changing secrets' policies and tags;
- every role a module creates carries a boundary that forbids changing who may read (secret policies, tags, key
  policies and grants).

## Replacing StrataCI with your own CI/CD

Your pipeline (GitHub Actions with OIDC, GitLab, Jenkins, CodePipeline) can run the same OpenTofu for StrataBI core
and its modules; the `stratabi-byo-cicd-example` repository shows one. Keep what StrataCI does for you:

- **Per-module least privilege:** derive each module's deploy permissions from its `required_permissions`, and fail
  a deploy that declares more than you approved. `stratactl plan-guard plan.json --manifest stratabi-module.json`
  runs the runner's plan and namespace checks on your plan.
- **A permissions boundary on every role a module creates**, which the pipeline's own role cannot edit or detach.
- **StrataBI's control tables and other modules' secrets out of reach** of both module roles and the deploy role.
- **Bundle integrity:** check the SHA-256 and the signature of what you install.
- **Who may run the pipeline** is who may deploy: tie the OIDC trust to the repository and a protected branch or
  environment, and require review for changes to workflows and to RBAC definitions.
- **If your pipeline deploys developer modules (sandboxes), keep invariants 1 to 5:** the namespace, path and tags
  injected and checked; a deploy identity scoped to one sandbox's namespace with the Deny list; a session policy
  from the manifest on every run; the sandbox boundary on every role; no credentials in files, allow-listed
  providers, no provisioners, configuration only the platform writes, runs started only for signed, authorized
  developers with a fixed job spec. The policy documents in `bootstrap/infra/modules/sandbox_policies` and the
  checks in `runner/sandbox_guard.py` are a starting point; `stratactl plan-guard plan.json --manifest
  stratabi-module.json --sandbox-boundary-arn <boundary>` runs the sandbox runner's plan check on yours.
