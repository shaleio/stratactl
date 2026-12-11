# Security — StrataCTL and StrataCI (`stratactl`)

This file records the security posture of StrataCTL and its StrataCI execution plane as built: what
they are allowed to do, who may use them, where data can go, the choices we made and why, and what
to check and configure yourself. It is for your own due diligence; where the code does not settle a
point it says **not determined**. It describes StrataCTL 1.9.2 as of 2026-12-11 (section 14). Who
must be trusted, and what any replacement pipeline must keep, is set out in
`strataci-runner/TRUST-MODEL.md`.

## 1. What it is, and its trust boundaries

StrataCTL (`stratactl` on PyPI, Apache-2.0) is the command-line installer for StrataBI and its
modules. StrataCI is the execution plane StrataCTL stands up inside your AWS account with
`stratactl bootstrap`: an S3 bucket, DynamoDB tables, a CodeBuild project that acts as an ephemeral
runner, and the IAM roles and policies that tie them together. One Python package (`strata`)
provides both the CLI on your machine and the runner program inside CodeBuild. StrataCTL is not a
StrataBI module: it has no `module.json` and no `module_type`, and it runs nothing inside StrataBI.

Everything runs in your AWS account under your own identity. Shaleio holds no credentials in the
account and runs no part of this plane.

| Component | Defined in | Runs as |
|---|---|---|
| `stratactl` CLI | `stratactl/src/strata/` | Your AWS credentials (profile, environment or provider chain) |
| StrataCI bucket `<prefix>-<account>-<region>` | `bootstrap/infra/main.tf` | Holds bundles, OpenTofu state, settings |
| Tables `<prefix>_install_registry`, `<prefix>_jobs`, `<prefix>_tf_locks` | `main.tf` | What is installed, job records, state locks |
| CodeBuild project `<prefix>-runner` (the runner) | `main.tf`, `bootstrap/infra/buildspec.yml` | `<prefix>-runner-role`, then `<prefix>-deploy-role` |
| Sandbox pipeline (off by default) | `bootstrap/infra/sandbox.tf`; every policy document in `bootstrap/infra/modules/sandbox_policies/`; optional alerts in `bootstrap/infra/sandbox_detection.tf` | `<prefix>-sandbox-runner-role`, then `<prefix>-sandbox-deploy-role` in a session tagged for one sandbox |
| `strataci-runner/` | standalone copy of the main pipeline's infra, plus an optional prebaked runner image | as above |
| `build_template/` | a reference pipeline for building the StrataBI runtime image yourself; not part of the product | `<name_prefix>-image-build-role` |

`<prefix>` is the `name_prefix` variable (default `strataci`). Paths above are relative to
`stratactl/src/strata/` unless they start at the repository root.

Boundaries and what is trusted at each crossing:

| Crossing | What happens | What is trusted |
|---|---|---|
| You to StrataCTL | The CLI acts with your AWS identity | Your IAM permissions bound what it can do |
| StrataCTL to StrataHQ (licensed installs, `fetch-bundle`, `entitlement resolve`, `fetch-runtime`) | An HTTPS `POST /entitlement`, SigV4-signed with your credentials, with your license token in a header | StrataHQ's answer (presigned URL, SHA-256, signature, account binding), checked by the runner as described in section 6 |
| StrataCTL to GitHub (`stratactl dev install`) | Reads the StrataBI SDK's release manifest over HTTPS: which version, which zip, its SHA-256 (`artifacts/sdk_release.py`) | The `shaleio/stratabi-dev` repository (section 11f) |
| StrataCTL to the runner | `codebuild:StartBuild` with the job specification as build environment overrides | The runner acts on whatever job specification the build was started with |
| Runner to the bundle | Download from StrataHQ's presigned URL, the StrataBI SDK's GitHub release, your S3 bucket, or an `https://` URL you give | The bundle, once the checks for its source pass: StrataHQ's signature for what StrataHQ delivers, the SHA-256 wherever one is known (section 6) |
| Runner to the deploy role | `sts:AssumeRole`, with a session policy derived from the bundle's declared permissions (section 2) | The bundle's OpenTofu, within the deploy session's permissions and the plan checks |
| Runner to the StrataCI bucket and tables | Reads stored module settings and the environment configuration, which become OpenTofu variables | Their contents: anyone who can write the bucket can change what a later install applies |
| Runner to StrataBI | Publishes a bundle's external blocks to the StrataBI system bucket and its external block registry table | The block packages, after validation |
| StrataForge to the sandbox pipeline (when enabled) | StrataForge's gateway (StrataDev in the launcher policy's description) starts sandbox builds with the launcher policy, which IAM limits to `sandbox_install` or `sandbox_destroy` and the job-spec variables (section 2) | The job specification (which staged bundle, its owner, its lifetime), within the checks in section 6. Who may reach the gateway is StrataForge's decision (section 3) |
| EventBridge to the sandbox pipeline | An hourly rule starts the reaper; IAM accepts only `STRATA_ACTION=sandbox_reap` | Nothing beyond that action |
| Sandbox deploy to StrataBI (when enabled) | A sandbox's OpenTofu writes its own row in StrataBI's module registry and keys under its namespace in StrataBI's system bucket; StrataBI calls the functions the row lists, with its own role (`runner/sandbox_guard.py`) | The row, once the runner has checked it names only the sandbox's own functions and owner, in the plan and again after `apply` (section 6) |
| StrataCTL to StrataBI directly | `dashboards`, `blocks` and `env` call S3, DynamoDB and EC2 with your credentials | Your IAM permissions; StrataBI's own sign-in and RBAC are not involved |

Only `bootstrap` runs OpenTofu on your machine. `install`, `update`, `uninstall`, `install-stratabi`,
`install-stratabi-dev` and `dev install` / `dev uninstall` run OpenTofu in the runner. The other
commands (`entitlement`, `fetch-bundle`, `fetch-runtime`, `init`, `env`, `plan-guard`, `blocks`,
`dashboards`, `list`, `logs`, `rename`, `dev status|outputs|logs|configure-local`) run locally and
call AWS or StrataHQ directly. `dev demo` runs the separately installed StrataBI SDK CLI
(`stratabi demo aws …`).

## 2. Identities and permissions

Every role and policy below is created by the bootstrap OpenTofu in
`stratactl/src/strata/bootstrap/infra/` (`main.tf`; `sandbox.tf`, with every sandbox policy document
in `modules/sandbox_policies/`, only when `sandbox_modules_enabled = true`, default `false`;
`sandbox_detection.tf` only when that and its own switches are on). `strataci-runner/infra/` creates
the same main-pipeline resources without the sandbox pipeline. None of the main pipeline's roles
carries a permissions boundary.

### Main pipeline

| Identity | Trusted principal | What it may do | Why |
|---|---|---|---|
| `<prefix>-runner-role` | `codebuild.amazonaws.com` | S3 get, put, delete, list on the StrataCI bucket; DynamoDB get, put, update, delete, query, scan on the three StrataCI tables; write its own log group; `sts:AssumeRole` on `<prefix>-deploy-role` only | Fetch and cache bundles, run the state backend, record jobs and installs. It holds no deploy permissions of its own |
| `<prefix>-deploy-role` | `<prefix>-runner-role` only | Allow `<service>:*` on `*` for S3, DynamoDB, Lambda, IAM, CloudWatch Logs, Athena, Glue, SQS, EventBridge, EventBridge Scheduler, CloudWatch, SSM, Step Functions, API Gateway, ECR, KMS, EC2, ECS, Elastic Load Balancing, SES, SageMaker, Cognito user pools and identity pools, Application Auto Scaling, GuardDuty, Inspector, Security Hub, STS, EFS, Cloud Map and Route 53 | Broad by design: it must be a superset of everything any module or the StrataBI platform declares (comment in `main.tf`) |
| | | Deny (`NeverNeededByModules`): creating IAM users, access keys, login profiles, user policies and group membership, service-specific credentials, SSH keys and signing certificates; changing the account password policy; creating or changing OIDC and SAML identity providers; `sts:AssumeRole`, `sts:AssumeRoleWithSAML`, `sts:AssumeRoleWithWebIdentity`, `sts:GetFederationToken` | No module needs these, and each would turn "can install a module" into "owns the account" (comment in `main.tf`) |
| | | Deny (`StrataCIIsNotAModule`): changing, re-trusting, tagging, re-bounding or deleting the deploy and runner roles, and changing or deleting the operator policy | A module's OpenTofu cannot widen or remove what runs it |
| `<prefix>-operator` (managed policy you attach to people) | whoever you attach it to | `codebuild:StartBuild` and `BatchGetBuilds` on the runner project; read the runner log group; DynamoDB get, put, update, query, scan on the install registry and jobs tables; S3 get, put, list on the whole StrataCI bucket (bundles, settings and OpenTofu state); `sts:GetCallerIdentity` | How a person drives StrataCTL against the account |

Treat the deploy role as administrator-equivalent in the account (design choice 11a). It is not
denied StrataCI's own bucket and tables (the sandbox deploy role reaches only its own sandbox's state
object and lock there). The operator policy does not cover everything the CLI can call: the network
preflight uses `ec2:DescribeVpcs` and `ec2:DescribeSubnets` (it warns and skips without them), the
settings layer reads SSM parameters under `/strataci/hq/` (optional), and `dashboards` and `blocks`
need access to StrataBI's system bucket and tables. Running `bootstrap` needs permission to create
every resource in `main.tf` (and `sandbox.tf` and `sandbox_detection.tf` when enabled), including
IAM roles and policies; `bootstrap --destroy` needs permission to delete them, to read StrataCI's
tables and to delete every object version in its bucket.

### How a deploy's permissions are derived

The runner reads `required_permissions` from the bundle's `stratabi-module.json`
(`stratactl/src/strata/runner/permissions.py`, `runner/main.py`):

- **Structured form** (every entry has `service`, `actions` and optionally `resources`, which defaults
  to `["*"]`): the runner assumes the deploy role with an inline session policy derived from the
  bundle's declared permissions, plus what the OpenTofu state backend needs: the module's own state
  object in the StrataCI bucket (read, write, delete), listing that bucket, and the lock table. The
  effective permissions are the deploy role's permissions intersected with that session policy, and the
  deploy role's deny statements still apply. A session policy longer than the inline limit the runner
  enforces (2,048 characters) stops the job before OpenTofu runs.
- **Simple form, or nothing declared** (a list of service names such as `["s3", "dynamodb"]`, any
  entry that is a service name, or an empty list): the runner assumes the deploy role without a
  session policy, so the deploy runs with the deploy role's full permissions. Nothing verifies who
  published such a bundle, so installing it is trusting it with that role (comments in
  `runner/main.py` and `artifacts/manifest.py`).

Deploy sessions last one hour and are named `strataci-<module_id>`. The runner uses the same
session for the work it does for that module after `apply` (publishing external blocks, waiting for
an ECS service to stabilise). An uninstall also assumes the deploy role in sessions named
`strataci-uninstall`, each with a session policy for one thing only: looking into or clearing one
store, or deleting the module's own block files and block registry rows (`runner/main.py`,
`runner/teardown.py`). Sandbox deploys never take this path: they always get a session policy
scoped to the sandbox's namespace (below; comment in `runner/main.py`).

### Sandbox pipeline (only when `sandbox_modules_enabled = true`)

Sandbox module code is a developer's code, so the sandbox pipeline holds it to the sandbox guard
rails (comments in `sandbox.tf` and `modules/sandbox_policies/main.tf`). Names below use
`<platform>`, the bootstrap's `sandbox_platform_prefix` (default `stratabi`): the `name_prefix` of
the StrataBI installation sandboxes plug into. A sandbox's namespace is `sbx_<form of its id>`
(`facies.py`); everything it creates is named `<platform>-<namespace>…` (S3 buckets use the hyphen
form `<platform>-sbx-…`), its IAM roles and policies sit under the path `/strataci-sandbox/`, and all
of it carries the tags `strata:sandbox` (the sandbox id), `strata:sandbox-ns` (the namespace) and
`strata:sandbox-nsh` (its hyphen form).

| Identity | Trusted principal | What it may do | Why |
|---|---|---|---|
| `<prefix>-sandbox-runner-role` | `codebuild.amazonaws.com` | S3 get on objects under the bucket's `sandbox/` prefix (the sandbox config, staged bundles, a package wheel), but no S3 action on any sandbox's state; list limited to that prefix; no object write anywhere in the bucket; DynamoDB get, put, update, delete, query, scan on the sandbox registry, its index and the jobs table; its own log group; `sts:AssumeRole` and `sts:TagSession` on the sandbox deploy role only; `codebuild:BatchGetBuilds` and `BatchGetProjects` on the sandbox project. Carries the Deny list | Read the job's inputs, record sandboxes and jobs, and compare its build with the project. State goes through each deploy session, not the runner |
| `<prefix>-sandbox-deploy-role` | `<prefix>-sandbox-runner-role` only, for `sts:AssumeRole` and `sts:TagSession`, and only with the session tags `strata:sandbox` (present), `strata:sandbox-ns` (`sbx_*`) and `strata:sandbox-nsh` (`sbx-*`) | Writes only on names in the namespace the session's tags give (`${aws:PrincipalTag/…}`): Lambda functions and layers, and event-source mappings to those functions; log groups `/aws/lambda/<platform>-<namespace>…`; S3 buckets in the hyphen form, and keys `*/<namespace>/*` in StrataBI's system bucket; DynamoDB tables; SQS, SNS, Kinesis and EventBridge rules; its own row (leading key = namespace) in StrataBI's module registry; its own state object `sandbox/*/<sandbox id>/terraform.tfstate` and its lock; KMS decrypt and data keys through S3 only, and `kms:Encrypt` and `kms:CreateGrant` through Lambda (Lambda encrypts a function's environment variables, and grants the function their use, as the caller). Reads for planning on `*` (IAM, Lambda and log reads, EC2 describe calls for security groups, subnets, VPCs and network interfaces, `sts:GetCallerIdentity`) and AWS public SSM parameters | Everything a sandbox module creates, for one sandbox per session; a missing tag matches nothing |
| | | IAM: create roles, put their boundary and inline policies only under `/strataci-sandbox/<platform>-<namespace>…` and only with the sandbox boundary; attach and detach only AWS managed policies or the sandbox's own namespace's policies, to those roles; delete, tag, untag and update the description of those roles; create, version, tag and delete policies only under `/strataci-sandbox/` in the namespace; `iam:PassRole` of those roles only to `lambda.amazonaws.com` | A sandbox's roles sit on the sandbox path with the boundary and are handed only to its functions |
| | | Deny: Secrets Manager, `sts:AssumeRole`, CodeBuild, SSM parameter writes, deletes and history reads; KMS decrypt, data keys and re-encryption except through S3, and encryption except through S3 or Lambda; creating a function, role or policy without this session's `strata:sandbox` tag, or a role without its namespace tags; removing a sandbox tag, or setting one to another sandbox's value; function URLs; invoke permissions for the principal `*` | A session cannot step outside its sandbox, re-label what it creates, or make a function public |
| `<prefix>-sandbox-guardrails-data` and `<prefix>-sandbox-guardrails-control` (managed policies: the Deny list) | attached to the sandbox runner and deploy roles | Deny: every DynamoDB action on StrataBI's RBAC tables (`<platform>_roles`, `<platform>_user_roles`), source registry, external blocks, knowledge, tile status and dashboard tables, and on StrataCI's install registry; on StrataCI's jobs table and sandbox registry for every sandbox principal but the runner (`StrataCIJobsAndSandboxesAreTheRunners`, a condition on `aws:PrincipalArn`); on the module registry except rows keyed `sbx_*`; on the lock table except sandbox state keys; table-level changes to the module registry and the lock table. Object writes to the system bucket's `system/`, `analyst/dashboards/`, `analyst/themes/` and `external-blocks/`, and to StrataCI's `config/`, `artifacts/`, `bootstrap/`, `sandbox/config.json` and `sandbox/bundles/`; reads of the system bucket's `system/admin/` and StrataCI's `config/` and `bootstrap/`; object writes anywhere but sandbox buckets, the system bucket and StrataCI's `sandbox/` prefix; creating, configuring or deleting buckets outside `<platform>-sbx-…` | StrataBI's control tables, run-time settings and content, and StrataCI's own records, settings and bundles, stay out of reach whatever the allows say |
| | | Deny: changing any Lambda function or layer outside `<platform>-sbx_…`; invoking any function but those and `<platform>-status-writer`; creating, changing, tagging, deleting or passing any role outside `/strataci-sandbox/`; writing any policy outside that path, and the boundary and the guardrails policies by name; removing a boundary; changing a trust policy; IAM users, access keys, login profiles, user policies and group membership, service-specific credentials, SSH keys, signing certificates, OIDC and SAML providers, the password policy; `sts:AssumeRoleWithSAML`, `sts:AssumeRoleWithWebIdentity`, `sts:GetFederationToken`; Organizations, Account, CloudFormation; creating, changing, deleting, starting or retrying CodeBuild projects and builds; stopping, deleting or changing CloudTrail trails and AWS Config; creating, changing, tagging, rotating, replicating, restoring or deleting secrets and their resource policies; KMS key policies, deletion, disabling, creation, aliases, tags, imported key material and replication; KMS grants except through Lambda; deleting or changing StrataCI's log groups (`/<prefix>/…`), EventBridge rules and SNS topics (`<prefix>-…`) | StrataBI's, StrataCI's, StrataForge's and other modules' functions and roles, and the account's identity, audit and secret controls (comments in `sandbox_policies/main.tf`) |
| `<prefix>-sandbox-boundary` (managed policy used as a permissions boundary) | not a role | Allows, on the role's own namespace (found through the role's own sandbox tags): S3 objects in its buckets and its system-bucket keys, DynamoDB, SQS, SNS publish, Kinesis, its log groups, invoking its functions; the tile contract (put objects under the system bucket's `runtime/results/`, invoke `<platform>-status-writer`); Secrets Manager reads only of secrets tagged `strata:sandbox = <its sandbox id>`; `kms:Decrypt` only through the services in `sandbox_kms_via_services` (default Secrets Manager); metrics, X-Ray, network interfaces and Bedrock model invocation; AWS public SSM parameters; with `sandbox_module_data_reads` (default `true`), S3 object reads and listing, Athena queries and their results under the system bucket's `athena/`, Glue catalog reads, OpenSearch HTTP GET, HEAD and POST, OpenSearch Serverless data access, the Redshift Data API and Redshift IAM credentials on `*` | Caps every role a sandbox deploy creates (module code). The runner sets it on the module's roles, passes its ARN to the module as the `permissions_boundary` variable, and refuses a plan with a role that lacks it |
| | | Deny: IAM, Organizations, Account, role chaining and federation, CodeBuild, CloudFormation, CloudTrail, Config; secret and key management; DynamoDB on StrataBI's control tables, the module registry, the lock table and StrataCI's tables; every S3 action on the system bucket's `system/`, `analyst/dashboards/`, `analyst/themes/`, `external-blocks/` and on the whole StrataCI bucket; invoking any function but sandbox functions and the status writer | Module code reaches its own namespace, the tile contract and, with data reads on, the account's data |
| `<prefix>-sandbox-schedule-role` | `events.amazonaws.com` | `codebuild:StartBuild` on the sandbox project, only with `STRATA_ACTION=sandbox_reap` and no other override | The hourly reaper |
| `<prefix>-sandbox-launcher` (managed policy for StrataForge's gateway task role) | whoever you attach it to | Start and watch builds on the sandbox project, only for `STRATA_ACTION` `sandbox_install` or `sandbox_destroy` and only with the job-spec variables (`STRATA_ACTION`, `STRATA_MODULE`, `STRATA_JOB_ID`, `STRATA_SANDBOX_OWNER`, `STRATA_ARTIFACT_S3`, `STRATA_ARTIFACT_SHA256`, `STRATA_SANDBOX_TTL_HOURS`); no buildspec, source, image, environment type, compute type, privileged mode, certificate, registry or image-pull credential, fleet, service role, artifacts location, encryption key or S3 log location override; no batch builds, retries, project changes or deletion, webhooks or resource policies on the project (the schedule role has the same limits); read sandbox logs; S3 get and put under `sandbox/bundles/`; read the sandbox registry; put and get on the jobs table | Stage a sandbox bundle and start, watch and destroy sandboxes, and nothing else |

The permissions boundary caps only the roles a sandbox deploy creates. The sandbox deploy role itself
is limited by its own policy, which names resources through the session's tags, by the Deny list and
by the session policy below. The Deny list leaves the runner the sandbox registry and the jobs
table, which it needs to record sandboxes and jobs; the deploy role, module code and every other
sandbox principal are denied them (`StrataCIJobsAndSandboxesAreTheRunners`). The tests and the IAM
simulation in this repository (`tests/sandbox_guardrail_cases.py`) include the runner's registry and
job writes.

**Sandbox deploy sessions** (`runner/sandbox_session.py`, `runner/sandbox_runner.py`). The runner always
assumes the sandbox deploy role with the three session tags and an inline session policy; it never runs
OpenTofu as the bare role. The session policy grants the sandbox's own state object, the lock table and
KMS through S3, plus `kms:Encrypt` and `kms:CreateGrant` through Lambda when Lambda is declared. For
each declared service among Lambda, IAM, CloudWatch Logs, S3, DynamoDB, SQS, SNS, Kinesis and
EventBridge it adds the declared actions (all of the service's actions in the simple form) and the
tagging actions the runner's default tags need, on resources whose ARN contains the namespace, plus the
module registry for DynamoDB and event-source mappings for Lambda; and planning reads on `*`. Declared
resources are not used; other services are not granted and the runner logs them; an empty list grants
only the state. A session policy longer than 2,048 characters stops the job before OpenTofu runs.
Sessions last one hour and are named `sbx-<sandbox id>`. The effective permissions are the deploy
role's, less the Deny list, intersected with the session policy.

### `build_template/` (only if you apply it)

`<name_prefix>-image-build-role`, trusted by `codebuild.amazonaws.com`: write its log group,
`ecr:GetAuthorizationToken` on `*` (the action takes no resource), push and pull on its own ECR
repository, `s3:GetObject` on the one runtime wheel object.

### Wildcards and resource policies

`Resource: "*"` appears on the deploy role (it must be able to create any resource a module
declares). The sandbox deploy role uses it only for reads made while planning, for event-source
mapping changes conditioned on the function being in the namespace, for KMS conditioned on S3 (and, for
`kms:Encrypt` and `kms:CreateGrant`, on Lambda), and
in Deny statements; its writes name resources through the session's tags. The sandbox boundary uses
it for secrets (conditioned on the sandbox tag), for `kms:Decrypt` (conditioned on the calling
service), for metrics, X-Ray, network interfaces and Bedrock, for the account data reads when
`sandbox_module_data_reads` is on, and in Deny statements. The sandbox session policy uses it for
planning reads, for KMS through S3 and for `kms:Encrypt` and `kms:CreateGrant` through Lambda (`runner/sandbox_session.py`). The runner roles'
`sts:AssumeRole` names one role each. The trust policies of the runner roles name the CodeBuild
service with no source-ARN condition; the sandbox deploy role's trust policy names the sandbox runner
role and requires the sandbox session tags. The bootstrap creates no bucket policy (the bucket has a
full public-access block) and no function or queue policy. Its only resource-based policy, created
with `sandbox_detection_enabled`, lets EventBridge publish to the sandbox alert topic from the
sandbox alert rules only (`sandbox_detection.tf`).

## 3. Authentication and authorization

**People.** StrataCTL has no users or sign-in of its own. It authenticates to AWS as you (`--profile`,
`AWS_PROFILE`, environment credentials or the default provider chain); with `--profile`, `bootstrap`
passes the profile to OpenTofu and drops inherited static keys so OpenTofu targets the account the
CLI validated. What you can do is what your IAM identity can do: the operator policy for the
runner, plus any other grants you hold.

**StrataHQ.** A licensed install passes two checks at StrataHQ: the SigV4 signature proves which AWS
account is calling, and the license token must be active for that account. StrataHQ keeps only a
SHA-256 of the token. Denials return HTTP 403 without detail. (Website: Entitlements & token
security.)

**Runner checks before anything is applied** (`runner/main.py`):

- Account self-check: the runner compares the account it runs in (`sts:GetCallerIdentity`) with the
  account the CLI resolved (`STRATA_CUSTOMER_ID`) and refuses a mismatch.
- Account binding: with StrataHQ's binding public key pinned (`[hq] binding_public_key` or
  `STRATA_HQ_BINDING_PUBKEY`), the runner verifies StrataHQ's signed statement that this bundle
  (module, version, SHA-256) was issued to this account, and refuses a bundle StrataHQ published as
  licensed (`"license": "stratahq"`) that carries no binding for the account. Nothing is checked
  until the key is pinned (the packaged default is empty). Teardown never needs a binding.
- `stratactl dev install` names the only module it may deploy (`stratabi_dev`); the runner refuses
  any other bundle.

**Confirmations.** An Official Module install or update shows a delivery notice and asks you to
confirm (or takes `--yes` / `STRATA_ASSUME_YES=1`); with no terminal and no `--yes` it refuses.
`bootstrap --run` asks before `apply` unless `--yes`. `bootstrap --destroy` requires typing the
account id; `--yes` does not replace that. `uninstall --delete-data` requires typing the module's
name, or `--yes`; `uninstall` without `--delete-data` asks nothing, because it stops before it would
delete data (section 6). Changing a stored environment configuration needs `--reconfigure`, shows
the diff and asks.

**Sandboxes.** The bootstrap's policies let two principals start builds on the sandbox project: the
launcher policy, meant for StrataForge's gateway, which may start only `sandbox_install` and
`sandbox_destroy` with only the job-spec variables, and the reaper's schedule role, which may start
only `sandbox_reap` (`modules/sandbox_policies/main.tf`). An identity you grant
`codebuild:StartBuild` on the project some other way is not held to those IAM limits; the runner
then compares its build's environment variables, image, environment type, compute type, privileged
mode, service role, buildspec and source with the project's and refuses any difference outside the
allow-list (`runner/sandbox_runner.py`). Which developers may use the launcher is decided by StrataForge's
gateway, whose code is not in this repository: `strataci-runner/TRUST-MODEL.md` describes it as
starting builds only for a developer whose sign-in was verified and whom StrataBI's RBAC grants
`stratadev:sandbox_modules` (or whom StrataForge's install-time list names). That check is **not
determined** from this repository. The launcher names the sandbox's owner for each job
(`STRATA_SANDBOX_OWNER`); the runner refuses an install job without one, a bundle naming another
owner, and a deploy over a sandbox recorded for another owner, and, when a destroy job names an
owner, refuses to destroy another owner's sandbox (`sandbox.py`, `runner/sandbox_runner.py`).
Ownership is asserted by the launcher, not proven by IAM. What IAM does bound is the deploy: each
deploy session is tagged for one sandbox and can write only that sandbox's namespace (section 2).

**StrataBI RBAC.** StrataCTL does not pass through StrataBI's sign-in or RBAC. `dashboards push` and
`blocks publish|disable|enable|remove` write StrataBI's system bucket and tables directly with your
credentials, so IAM is the control for them. When you install the platform, the installer sets
StrataBI's RBAC install variables (`enable_rbac`, `rbac_bootstrap_admin`). StrataCTL does not use
the platform identity handoff.

**Administrators.** Whoever holds the operator policy can install, update and uninstall anything the
deploy role can create (section 11a). Whoever holds the sandbox launcher policy can stage any bundle
and deploy it as a sandbox under any owner name, within the guard rails, and can destroy any sandbox
(a destroy job that names no owner is not checked against one). Bootstrapping and destroying
StrataCI need credentials able to create and delete its IAM roles. Who must be trusted as much as the
main deploy role, and what to restrict, is set out in `strataci-runner/TRUST-MODEL.md` ("Who must be
trusted", "What to restrict").

## 4. Data: what it handles, where it stays, where it can go

StrataCTL does not query or move your analytical data. What it handles:

| Data | Where it is kept |
|---|---|
| Module and platform bundles | StrataCI bucket, `artifacts/<module_id>/<version>/module.zip`, for `local` delivery (the default); not kept for `managed` delivery |
| Environment configuration (name prefix, region, VPC, subnets) | `config/env/<env>.auto.tfvars.json` in the StrataCI bucket |
| Module settings (your installer answers) | `config/<module_id>.auto.tfvars.json` in the StrataCI bucket |
| OpenTofu state of every install | The StrataCI bucket, at the bundle's state key; StrataCI's own state at `bootstrap/terraform.tfstate`. State holds every attribute of the resources a module created, including values marked sensitive |
| Install record: module, version, state key, status (`INSTALLED`, `REMOVING`, `REMOVE_FAILED`, `REMOVED`, `RENAMED`), delivery mode, bundle location, SHA-256, signature, binding, last job, Facies lineage, and the module's OpenTofu outputs with sensitive values masked | The install registry table |
| Job record: action, module, version, status, start and end times, build id, log location, exit code, error text | The jobs table |
| Runner logs | CloudWatch Logs (section 9) |
| Local files | Bootstrap working directory under the platform's user state directory (`stratactl/bootstrap/<account>-<region>`, via `platformdirs`), holding the bootstrap OpenTofu, plan and local state; settings in `./.stratactl.toml` or `~/.stratactl/config.toml`; the installation config `strata.yaml` and generated variable files; `.env` from `dev configure-local` (bucket, prefix and table names, region, profile; no AWS keys); files you name for `entitlement resolve`, `fetch-bundle`, `fetch-runtime`; dashboard JSON from `dashboards pull` |

**At rest.** The bucket uses SSE-KMS with the AWS managed key and bucket keys, versioning, a full
public-access block and `prevent_destroy` (only `bootstrap --destroy` lifts it, with a file it removes
again); OpenTofu's S3 backend is configured with `encrypt=true`. The bootstrap sets no bucket policy and
no lifecycle rules, so versions and cached bundles are kept until you remove them. The tables use
DynamoDB's default encryption; the install registry has point-in-time recovery. The log groups use
CloudWatch Logs' default encryption.

**Network.** The CodeBuild projects have no VPC configuration, so they run in CodeBuild's default
network with outbound internet access. Outbound destinations:

| From | To | Why |
|---|---|---|
| CLI | StrataHQ's entitlement endpoint over HTTPS (`[hq] endpoint`, by default `https://hq.shaleio.com/v1`) | Licensed installs, `fetch-bundle`, `entitlement resolve`, `fetch-runtime` |
| CLI | Amazon S3 presigned URLs returned by StrataHQ | `fetch-bundle`, `fetch-runtime`, and reading a module's questions |
| CLI | `github.com` and the download host it redirects to, over HTTPS | The StrataBI SDK's release manifest, for `stratactl dev install` without `--source` |
| CLI | AWS endpoints in your region (`sts`, `s3`, `dynamodb`, `codebuild`, `logs`, `ssm`, `ec2`) | Normal operation |
| CLI | A discovery URL, only if you set `[hq] discovery_url` or `STRATA_DISCOVERY_URL` (empty by default) | Locating StrataHQ |
| Runner | AWS endpoints in your region, for example `sts.<region>.amazonaws.com`, `s3.<region>.amazonaws.com`, `dynamodb.<region>.amazonaws.com`, `logs.<region>.amazonaws.com` | Its work and OpenTofu's |
| Runner | The bundle's source: StrataHQ's presigned S3 URL, the StrataBI SDK's GitHub release, your S3 bucket, or an `https://` URL you give (`http://` is refused, and so is a redirect to it) | The bundle |
| Runner, unless the image is prebaked or `STRATA_PKG` is an S3 wheel | `pypi.org`, `files.pythonhosted.org` | Installing `stratactl` and `cryptography` |
| Runner, unless the image is prebaked | `github.com` (OpenTofu releases) | Installing OpenTofu |
| Runner | `registry.opentofu.org` and the provider download locations it returns, unless providers are mirrored | `tofu init` |
| Runner | Whatever the bundle's own OpenTofu reaches (for example the StrataBI platform's in-account image build) | The module's install |

**What leaves your account.** To Shaleio, only entitlement requests: your AWS account id, the
module, version and action, and for Official Modules a delivery-notice block (notice version, terms
URL, when it was shown, how it was confirmed, CLI version), with your license token. StrataCTL never
sends AWS credentials (StrataHQ receives a SigV4 signature) and never sends state, settings, logs or
data. `stratactl dev install` reads the StrataBI SDK's release manifest from GitHub (or uses the URL or
bucket you give) and makes no StrataHQ request; GitHub sees an anonymous download, from your machine and
from the runner.

## 5. Secrets

| Secret | Where it lives | Who can read it | Notes |
|---|---|---|---|
| StrataHQ license token | `STRATA_HQ_TOKEN`, `[hq] token` in your config file, SSM parameter `/strataci/hq/token` (read with decryption, so a SecureString works), or `--hq-token` | Whoever can read that location | Never in the packaged defaults. Sent only to StrataHQ, in the `X-Strata-Token` header. Not passed to the runner. Rotation or revocation through Shaleio; revoking stops future installs, not running deployments |
| Presigned artifact URL | Returned by StrataHQ; valid for StrataHQ's presign lifetime (15 minutes by default) | In-account principals who can read the build's details (`codebuild:BatchGetBuilds`, which the operator policy grants) | Passed to the runner as a plaintext CodeBuild environment override (CodeBuild has no per-variable redaction for these). Never printed; scrubbed from error text before it reaches the runner log or the jobs table (`runner/sensitive.py`). `entitlement resolve` writes it only to the file you name, mode 0600 |
| AWS credentials | Your profile or provider chain; the runner's CodeBuild role | Not stored by StrataCTL | Deploy-session credentials (one hour) are handed to the OpenTofu process inside the build |
| Values a module marks `sensitive` | OpenTofu state in the StrataCI bucket | Anyone who can read the bucket: the runner role, the operator policy, the deploy role | Masked in the install registry, the sandbox registry and `dev outputs` |
| Installer fields marked `secret` | Hidden as you type them, then saved with your other answers in the installation config and module settings (locally and in the StrataCI bucket) | Readers of those files and the bucket | Keep credentials out of installer fields where a module offers a Secrets Manager alternative |
| StrataHQ signing and binding public keys | The signing key ships in `config/defaults.toml`; your config or environment can replace it, and holds the binding key | Anyone | Public by nature |

StrataCTL reads SSM parameters only; it does not read Secrets Manager. For the platform's
third-party OIDC sign-in, the installer never collects the client secret: you supply `alb_oidc`
from your own pipeline (`TF_VAR_alb_oidc`). The install registry, jobs table and runner logs are not
places for secrets: sensitive outputs are masked and sensitive environment values scrubbed.

## 6. Input handling and validation

StrataCTL runs no SQL and renders no Markdown or HTML. Its untrusted inputs are bundles, StrataHQ's
answers, the build's job specification, settings stored in the StrataCI bucket, installer answers,
block packages and OpenTofu plans.

- **Bundle integrity** (`artifacts/bundle.py`). Before extracting a bundle, the runner verifies its
  SHA-256 when one is known (from StrataHQ, the StrataBI SDK's release, the CLI for a module you built,
  or the install record) and, when required, its signature: an ECDSA P-256 signature from StrataHQ's
  KMS signing key over the SHA-256, checked offline against StrataHQ's public key, which releases carry
  (`[hq] public_key` or `STRATA_HQ_PUBKEY` replaces it). A signature is always required for a bundle
  StrataHQ delivers: without one, or without a key to check it with, nothing is installed. It is
  required for every bundle when `require_signature` is set (`[hq] require_signature` or
  `STRATA_REQUIRE_SIGNATURE=1`). `STRATA_ALLOW_UNSIGNED=1` lifts the requirement. When signatures are
  not required, the runner verifies one if both a signature and a key are present and otherwise logs a
  warning that says so. Bundles are downloaded over https only, redirects included.
- **Bundles without a StrataHQ signature**: modules you build, the StrataBI SDK's, and any bundle
  installed from a URL or from your own bucket (`--source customer_s3` or `s3://...`), a StrataHQ
  bundle you stored there included. The runner does not treat them as signed releases, and a
  deployment that requires signatures refuses them. For a StrataHQ bundle you install from your
  bucket, check the signature with `fetch-bundle` before you store it.
- **Uninstalling** uses your own copy of what was installed. It needs no signature unless
  `require_signature` is set, and checks one that was recorded. A bundle not kept in your account
  (`managed` delivery) is fetched from StrataHQ again and must be signed.
- **`fetch-bundle`** writes the bundle only after verification. It refuses, and deletes the
  download, when the signature is missing or cannot be verified. With `STRATA_ALLOW_UNSIGNED=1` and no
  signature it says it verified the SHA-256 only. `fetch-runtime` does the same.
- **Extraction** (`bundle.safe_extract`): path checks, a 256 MB download cap, a 2 GiB unpacked cap
  and a 5,000-entry cap.
- **Manifest** (`artifacts/manifest.py`): required fields, `entrypoint` must be `tofu`, the state
  key's form (it names the one state object the module's session may reach, so it takes no IAM
  wildcard or variable), `delivery` is `local` or `managed`, and each permission entry's shape.
- **One owner per state object**: a module renamed with `stratactl rename` takes over its
  predecessor's state; two live installs sharing one state object are refused.
- **Facies guard** (`facies.py`): for a bundle that declares itself a Facies (a separate,
  independently deployed copy of a module), its identity, lineage
  and state isolation are checked, and a plan that creates, changes or destroys anything outside
  the Facies' namespace is refused unless the manifest lists it under `facies.shared_resources`.
  There is no override flag.
- **Data check** (`runner/teardown.py`), before every uninstall: the removal is planned first, and if it
  would delete data the job lists it and stops with nothing changed, unless you pass `--delete-data`.
  The bundle's `prevent_destroy` settings are lifted in the runner's copy to make that plan, so this
  check is what protects the data. These count: a protected resource; a table with rows that do not
  expire by themselves; a file system, a database, sign-in users, an encryption key; a data catalog with
  tables the module did not make; a bucket, an image store or an Athena workgroup's history, unless
  empty or marked as disposable by the bundle; and whatever could not be read. Other kinds of resource
  are listed only when something protects them: log groups, Secrets Manager secrets (a deleted secret
  can be restored during its recovery window), queues, streams and search domains are not. With
  `--delete-data` the runner switches off a table's deletion protection and empties buckets, image
  stores and workgroups, each with a session limited to that one resource, and only where the module's
  declared permissions include deleting it. Other deletion protection (a database, a load balancer) it
  leaves to you. An uninstall that stops part way is recorded as `REMOVE_FAILED`, and running it again
  carries on. The job is started under a name that runners from before this check refuse, so none of
  them deletes without looking. Sandboxes have no such check: a sandbox goes with its data when it is
  destroyed or expires.
- **Order of removal**: `uninstall` refuses to remove StrataBI while modules that run on it are
  installed. With the StrataBI Platform and the StrataBI SDK in one account it names the modules that
  stay instead, because it cannot tell which of the two they run on. `bootstrap --destroy`
  (`commands/bootstrap.py`) plans first and refuses while anything StrataCI manages is left: a module or
  sandbox on record, a state object in its bucket that still lists resources (an unfinished install), or
  a job that is running. `--leave-modules` overrides both. After the typed account id it deletes every
  object version in StrataCI's bucket and applies exactly that plan.
- **Plan guard** (`runner/planguard.py`), before every install and update `apply`: refuses a plan
  that destroys or replaces protected resources (VPC, subnets, security groups, route tables,
  gateways, Elastic IPs, load balancers, listeners, target groups, ECS clusters and services, S3
  buckets, DynamoDB tables, Glue databases, KMS keys, Cognito user pools, ECR repositories, EFS file
  systems, RDS instances) unless you pass `--allow-replace`; and refuses a plan that creates or
  changes a Lambda function not named `<name_prefix>-…` (StrataBI invokes only its deployment's
  functions). The install commands have no switch to relax the function check. `stratactl
  plan-guard plan.json [--manifest stratabi-module.json]` runs the same checks for your own
  pipeline.
- **External block packages** (`blocks.py`; `stratactl blocks validate` offline), checked from the
  verified bundle before anything is planned: the block contract, an entry document that loads only
  the scripts and styles the manifest declares and nothing from the network, an allow-list of file
  types, a `third_party` inventory with a shipped licence notice for bundled libraries, a valid
  options schema that the example matches, and size caps (2 MB per file, 5 MB per package, 200
  files). Installed block versions are kept when a module updates.
- **Environment and settings**: an `install` refuses to change the stored environment or a module's
  stored settings unless you pass `--reconfigure`; `update` never re-reads `strata.yaml`; the network
  values are checked against the account (VPC and subnets exist, free IP addresses) before
  launching. The runner filters stored settings to the variables the module declares.
- **A module's questions** (`install/modules.py`): when `strata.yaml` has answers for a module, and for `init module`,
  the CLI downloads the module's bundle to a temporary folder, checks it as the runner does (SHA-256, and the signature
  for a bundle from StrataHQ), reads its `install.schema.json` or `module.json` without unpacking anything, and deletes it.
- **Installer answers** (`install/validators.py`): region, VPC and subnet ids, CIDR, name prefix,
  ECR image, domain and ACM certificate ARN formats. YAML is read with `yaml.safe_load`.
- **Sandbox jobs** (`runner/sandbox_runner.py`, `sandbox.py`): sandbox actions run only on the
  sandbox project (`STRATA_SANDBOX_PIPELINE=1` and a CodeBuild build id of that project); the main
  runner hands them to the sandbox runner, which refuses them anywhere else. What the runner trusts
  (the deploy role, the boundary, the platform prefix, the IAM path, the maximum lifetime) comes from
  `sandbox/config.json`, read from S3 rather than from the build environment. The bootstrap writes
  it; the launcher, the sandbox runner and every sandbox role are denied writing it (holders of the
  operator policy and the main pipeline's roles can write the whole bucket). A runner refuses a
  pipeline whose config predates the guard rails, and a build started with overrides outside the
  allow-list (section 3): environment, image, role, buildspec, source or secondary sources. That
  check runs after CodeBuild's install phase (OpenTofu and the runner's package), so the IAM limits
  on who may start sandbox builds are the control; grant `codebuild:StartBuild` on the sandbox
  project to nobody but the launcher and the schedule. The bundle must be exactly `sandbox/bundles/<sandbox id>/module.zip`,
  match the job's SHA-256 when one is given (no signature is checked: sandbox bundles are the
  developer's), carry `facies` and `sandbox` blocks for the job's sandbox id, name the job's owner
  and use a namespace `sbx_<form of its id>`: a bundle built before the guard rails is refused. The
  lifetime is the job's request capped by the maximum.
- **Sandbox guard** (`runner/sandbox_guard.py`), on every sandbox install (and, for the bundle and
  provider checks, every destroy): no OpenTofu override files of the bundle's own (StrataForge's
  `facies_override.tf` aside), no provisioners, and, after `init`, only the providers
  `hashicorp/aws`, `archive`, `null`, `random`, `time`, `local` and `tls` from the OpenTofu or
  Terraform registry. The runner writes its own override: `local.module_id` set to the namespace,
  each IAM role's and policy's path (`/strataci-sandbox/`), each role's permissions boundary, and
  the aws provider's default tags. It runs the plan guard and the Facies guard, then refuses a plan
  that creates, changes or destroys anything not named in the namespace; a role or policy off the
  sandbox path; a role without the boundary or with a trust policy for anything but
  `lambda.amazonaws.com`; a policy attachment other than an AWS managed policy or one on the sandbox
  path; a resource without the sandbox's tags; IAM users, groups, access keys, login profiles,
  identity providers, instance profiles, service-linked roles or function URLs; provisioners; or a
  module-registry row whose module id is not the namespace, that lists functions outside it, or
  that is not marked as the owner's sandbox. After `apply` it reads that row again from state and,
  if it reaches outside, deletes it and fails the job. OpenTofu's whole environment is the deploy
  session and a few process variables: no credential file in the module's folder, no
  container-credential endpoint, EC2 metadata disabled, nothing else from the build. `stratactl
  plan-guard plan.json --manifest stratabi-module.json --sandbox-boundary-arn <arn>` runs the same
  plan check for your own pipeline (`commands/envcmd.py`).

## 7. Frames and content security

StrataCTL serves no web pages or frames. It installs external block packages into StrataBI and
validates them (section 6); how StrataBI renders them in a frame is described in the StrataBI core
SECURITY.md.

## 8. Dependencies and supply chain

- **Python dependencies**: `stratactl/pyproject.toml` declares boto3, PyYAML, platformdirs, jsonschema
  and `cryptography`, all as minimum versions (the `runner` extra names `cryptography` again, for
  installs that ask for it). No lock file ships, so pip resolves current releases when you install
  StrataCTL and each time the runner installs it. StrataCTL itself is pure Python; `cryptography`
  contains native code.
- **The runner's package**: the CLI tells each build it starts to install `stratactl==<the CLI's
  version>` (override with `STRATA_RUNNER_PKG`, for example an `s3://` wheel). Builds that do not
  pass it use the project's `strata_pkg` setting, whose default is `stratactl` without a version.
  Sandbox builds cannot be given a package: the launcher and schedule policies refuse a `STRATA_PKG`
  override, so every sandbox build installs the sandbox project's `sandbox_strata_pkg`, or
  `strata_pkg` when that is empty, unpinned by default; an `s3://` wheel for it must sit under the
  bucket's `sandbox/` prefix (`bootstrap/infra/variables.tf`). The buildspec installs the package
  before the runner starts, so IAM's refusal, not the runner's own build check, keeps another
  package out of a sandbox build. If the image already has the package, nothing is installed.
- **OpenTofu**: the runner installs `tofu_version` (default 1.13.9) unless the image has it, and
  refuses a download whose SHA-256 does not match `tofu_sha256`, OpenTofu's published checksum.
  The prebaked image's `Dockerfile` does the same.
- **Provider locks**: `stratactl/src/strata/bootstrap/infra/.terraform.lock.hcl`,
  `strataci-runner/infra/.terraform.lock.hcl` and `build_template/.terraform.lock.hcl` pin the AWS
  provider with hashes. Module bundles bring their own OpenTofu and provider constraints.
- **Images**: the runner uses the AWS-managed CodeBuild image
  `aws/codebuild/amazonlinux-x86_64-standard:5.0` by default (`runner_image`), or a prebaked image
  you build from `strataci-runner/image/Dockerfile` (base `python:3.12-slim`, by tag). The main
  runner project runs in privileged mode, which the platform's in-account image build needs; the
  sandbox project does not. `build_template/` uses CodeBuild's `amazonlinux2-x86_64-standard:5.0`
  and a public base image (`python:3.11-slim` by default, `base_image`); its ECR repository scans on
  push, has mutable tags and `force_delete`.
- **Module bundles**: Shaleio's module publications are published to StrataHQ by a tag-triggered
  workflow. StrataHQ signs each bundle's SHA-256 with an asymmetric KMS key (ECC NIST P-256) and
  signs account bindings with a separate KMS key, the only key its entitlement function may sign
  with, so the internet-facing entitlement path cannot produce a release signature. StrataCTL carries
  the public half of the signing key; you pin the public half of the binding key. The runner verifies
  offline (section 6).
- **The StrataBI SDK's data-plane bundle** comes from its public GitHub release, with the SHA-256 that
  release names and no StrataHQ signature (section 11f).
- **StrataCTL releases**: `.github/workflows/release.yml` runs on a `v*` tag (where it checks that the tag
  is the package's version) or manually. It runs the tests, checks that StrataHQ's signing key is packaged
  and usable, builds the wheel and sdist, checks them with `twine check` and installs the wheel in a
  clean virtual environment as a smoke test. If a step fails nothing is published. A `publish-pypi` job
  then publishes to PyPI with PyPI Trusted Publishing (GitHub OIDC, no stored API token) in the `pypi`
  GitHub environment. Actions are referenced by version tag. Whether that environment requires a
  reviewer is a repository setting and is **not determined** from the repository. StrataCTL is not a
  StrataHQ bundle and is not signed by StrataHQ.
- **Scanning**: Shaleio scans each release's dependency sets against public advisory databases
  (OSV.dev) before publishing; customers can request scanner reports or an SBOM for a release at
  the contact address. Scan with your own tools as well: your SCA tool on the installed package and
  on each bundle, and Amazon Inspector on any runner image you build. The source is public; you can
  review exactly what runs.

## 9. Logging and audit

- **Runner logs**: CloudWatch log group `/<prefix>/runner`, 30-day retention; sandbox builds log to
  `/<prefix>/sandbox`, 14-day retention. They hold the runner's progress lines, the OpenTofu commands
  and the plan and apply output; for an uninstall, the list of the data it would delete, or deletes, in
  place of the plan. OpenTofu shows values marked sensitive as redacted; the presigned URL and the
  license token are never printed and are scrubbed from error text. `stratactl logs <job_id>` replays a
  job's stream. The sandbox runner also logs each deploy session's namespace and granted services, any
  declared permission it did not grant, and each guard's result (`runner/sandbox_runner.py`).
- **Records**: the jobs table records each job's action, module, version, status, times, build id, log
  location, exit code and error (for an uninstall that stopped, the names of what it would have
  deleted); it has no TTL. The install registry records the current state of each install (section 4)
  and has point-in-time recovery. The sandbox registry records owner, origin, namespace, status, state
  key, bundle location, SHA-256, job id, creation and expiry, outputs (masked) and errors; a destroyed
  sandbox's row is set to expire (DynamoDB TTL) 30 days after destroy. A sandbox deployed before the
  guard rails is recorded as `legacy` when a destroy or the reaper meets it, and is left for an
  administrator to remove (`sandbox.py`).
- **Who did it**: the jobs table does not record who started a job. CloudTrail management events do:
  `StartBuild` by the operator's identity, `AssumeRole` of the deploy role with session name
  `strataci-<module_id>` (and `strataci-uninstall`, section 2), and the management API calls OpenTofu
  and the runner make in those sessions (S3 object and DynamoDB item calls appear only with CloudTrail
  data events enabled). Sandbox deploy sessions are named `sbx-<sandbox id>` and tagged with the sandbox
  id and namespace, and what a sandbox creates carries the same tags; the owner in the sandbox registry
  is the one the launcher named. The bucket's versioning keeps the history of state, settings and
  environment changes.
- **Out of a sandbox's reach**: the Deny list stops the sandbox runner and deploy roles from deleting
  or changing StrataCI's log groups (`/<prefix>/…`), EventBridge rules and SNS topics
  (`<prefix>-…`), and from stopping, deleting or changing CloudTrail trails and AWS Config; the
  sandbox boundary denies module code CloudTrail and Config entirely (`sandbox_policies/main.tf`).
- **Sandbox detection (optional, off by default)** (`bootstrap/infra/sandbox_detection.tf`):
  `sandbox_detection_enabled` creates EventBridge rules on CloudTrail management events that publish to
  the SNS topic `<prefix>-sandbox-alerts` (optionally subscribing `sandbox_alert_email`) when a sandbox
  principal (the sandbox runner or deploy role, or a role under `/strataci-sandbox/`) makes an IAM write
  naming a role outside the namespace or a policy outside the sandbox path, a write naming a function,
  table or bucket outside the namespace, or any write that returns an error (a refused one included);
  and when anyone starts a sandbox build with a buildspec, source, image, role or privileged-mode
  override, or as a batch build or a retry. Writes to other services outside the namespace are reported
  only when refused. It needs a trail recording management events; IAM's events reach EventBridge in
  `us-east-1` only, and S3 object and DynamoDB item writes are data events that the rules see only if
  your trail records them. `sandbox_config_rule_enabled` creates an AWS Config rule that every role
  under `/strataci-sandbox/` carries the sandbox boundary; it needs a recorder that records IAM roles.
- **Not logged**: secrets and the presigned URL (above); StrataCTL logs no data values because it
  handles none.
- **StrataHQ side**: for Official Modules, StrataHQ writes a delivery record stamped with your
  verified account (website: Module delivery records).

## 10. Cost and abuse controls

- Everything is on demand: DynamoDB `PAY_PER_REQUEST`, CodeBuild per build (`runner_compute_type`,
  default `BUILD_GENERAL1_SMALL`), S3 and log storage.
- The CodeBuild projects set no build timeout, so the AWS provider default applies (60 minutes),
  and no concurrent build limit. `uninstall --delete-data` starts its build with a 240-minute limit,
  because emptying a large bucket takes long. Deploy sessions last one hour.
- Caps: 256 MB bundle download, 2 GiB unpacked, 5,000 entries; block packages as in section 6.
- Sandboxes: off by default; lifetime is the job's or the bundle's TTL (8 hours by default), capped
  by `sandbox_max_ttl_hours` (default 24, allowed 1 to 168); the reaper runs on
  `sandbox_reap_schedule` (default hourly) and destroys expired sandboxes.
- **Not bounded**: how many builds a holder of the operator or launcher policy starts, how many
  sandboxes one owner keeps (the code sets no per-owner limit), how much a module's OpenTofu creates
  (bounded only by the deploy role and the session policy; for a sandbox, by its namespace), what a
  sandbox's module code spends through what its boundary allows on `*` (Bedrock model invocation,
  and Athena queries when `sandbox_module_data_reads` is on), and storage growth from bucket
  versions and cached bundles. Controls: AWS Budgets, a CodeBuild concurrent build limit on the
  projects, S3 lifecycle rules for noncurrent versions, and restricting the operator and launcher
  policies.

## 11. Design choices and why

**a. StrataCI is a template, meant to be replaced.** StrataCI is a starting point, not a fixed part
of the product. Its main deploy role, `<prefix>-deploy-role`, is broad by design: it must be able to
create everything any module declares, including IAM roles, functions and tables, and you may also
want a CI workflow to manage StrataBI's RBAC. Treat it as administrator-equivalent in the account. A
main build's job specification, including the package the runner installs, is supplied as
environment overrides when the build starts, so whoever may start a build on the main runner project
decides what the runner does with its roles; restrict who holds the operator policy accordingly.
The sandbox deploy role is not broad: it writes only in the namespace of the one sandbox its session
is tagged for, under the Deny list and a session policy from the manifest, and a sandbox build
accepts only the job-spec overrides (sections 2 and 6). Who must be trusted, and the invariants any
replacement must keep for sandboxes, are in `strataci-runner/TRUST-MODEL.md`. When your controls
call for it, replace StrataCI with your own CI/CD, with its own review, policy checks and approvals:
`stratactl fetch-bundle` and `stratactl plan-guard` exist for that ("Bring your own CI/CD" on the
website).

**b. The approved pipeline is where a module is approved for production.** Modules move from
sandbox to non-production to production as signed packages through StrataCI and StrataCTL, or your
own CI/CD. Installing a module is the trust decision: StrataBI acts on an installed module's run
status reports without re-checking them. For you: install only modules you have reviewed, and keep
sandbox and example modules out of production accounts.

**c. The runner is split from the deploy role.** The runner role holds no deploy permissions; it
assumes the deploy role with a session policy derived from the bundle's declared permissions. Why
(comments in `main.tf`): the role every build runs with holds no broad deploy permissions, and each
deploy is narrowed to what its bundle declares. For you: read each bundle's `required_permissions`.
A main-pipeline bundle in the simple form, or one that declares nothing, runs with the full deploy
role, and nothing checks who published it: installing it is trusting it with that role (comment in
`runner/main.py`). Sandbox deploys never run this way.

**d. `bootstrap` is a dry run by default.** It validates and prints what it would do; it runs OpenTofu
only with `--run` and applies only with `--run` and `--yes` or a typed confirmation. Why: it creates IAM
roles in your account and should never apply silently. `bootstrap --destroy` is not a dry run: it plans
the removal, checks it (section 6) and goes ahead once you type the account id.

**e. Delivery modes `local` and `managed`.** `local` (the default, and always the platform's) caches
the verified bundle in your bucket so uninstall works with no outbound contact, including in
air-gapped accounts; `managed` keeps nothing and re-fetches at teardown. Why: offline teardown
versus no footprint. Teardown is always permitted, even for a lapsed or retired entitlement.

**f. The StrataBI SDK never contacts StrataHQ.** `stratactl dev install` takes its bundle from the SDK's
public GitHub release, with no entitlement (`artifacts/sdk_release.py`). Why: the StrataBI SDK is
source-available and needs no StrataHQ contract. The zip must match the SHA-256 in the release's
manifest, which the runner checks before unpacking; the address is built from the version, never taken
from the manifest. For you: the bundle carries no StrataHQ signature, so you trust the
`shaleio/stratabi-dev` repository and HTTPS, as you do for the packages themselves.
`STRATA_REQUIRE_SIGNATURE=1` refuses it, wherever it comes from. To decide for yourself, build it from a
reviewed checkout, put it in your StrataCI bucket (the only one the runner can read) and install it with
`--source s3://...`; where signatures are required, set `STRATA_ALLOW_UNSIGNED=1` for that one command.
If `[defaults] source` (or `STRATA_SOURCE`) is `customer_s3`, `dev install` reads your bucket and GitHub
is not contacted.

**g. The presigned URL is a plaintext build variable.** Why (comment in `runner/launcher.py`): it is
short-lived, single-object, read-only and confined to your account. For you: if that exposure is
not acceptable, run installs in your own CI/CD.

**h. One environment configuration per account, and it wins.** Network and identity values are
stored once per environment and loaded last. Why: an upgrade cannot pick up a different VPC or
subnets from a stale local file, which would replace load balancers and security groups. The plan
guard refuses such replacements unless you pass `--allow-replace`.

**i. Sandboxes are opt-in, temporary and held to guard rails.** The pipeline does not exist unless
an administrator sets `sandbox_modules_enabled`; sandboxes expire and are reaped. Sandbox code is a
developer's, so the pipeline trusts it with nothing outside its own namespace: the runner injects
and checks the namespace, IAM path, boundary and tags; the deploy role reaches one sandbox's
namespace through session tags, under a Deny list of the platform's critical pieces; every deploy
has a session policy; module code runs under the boundary; and the runner keeps credentials out of
files and accepts only the job spec (comments in `sandbox.tf`, `runner/sandbox_runner.py`). What the
runner trusts comes from an S3 object the bootstrap writes and no launcher or sandbox role can, not
from build variables. Why: developers can test a module's functions against a live StrataBI without a
platform redeploy, and without being trusted with the account. What stays open: with data reads on,
sandbox code can read the account's data; secrets granted by tag rest on who may tag them; and
whoever holds the sandbox runner role's own credentials can assume the deploy role for any `sbx_`
namespace (the trust policy checks only the tags' form). For you: same-account sandboxes are for
evaluation; for production, enable them in a separate development account with its own StrataBI
(`bootstrap/infra/variables.tf`; `strataci-runner/TRUST-MODEL.md`, recommendation 6).

**j. You can own the image build.** `build_template/` and `stratactl fetch-runtime` let you build and
scan the StrataBI runtime image in your own pipeline and give the installer its URI, so no
privileged in-account image build runs for it. Why: many teams' controls centre on image provenance.

**k. StrataCI's own state is backed up to its bucket.** Why: `bootstrap --destroy` can run from any
machine.

**l. `uninstall` looks for data first, and stops when it finds any.** Why: `tofu destroy` alone deletes
whatever it can, or stops half way at the first protected resource. For you: nothing holding data goes
without `--delete-data`; what that deletes cannot be restored by StrataCTL, so keep the copies you need
first. Holders of the operator policy can use it (11a).

## 12. Customer hardening checklist

- [ ] Attach `<prefix>-operator` only to the few people or pipelines who deploy, behind MFA, and
      treat it as administrator-equivalent (11a).
- [ ] Pin StrataHQ's binding key (`[hq] binding_public_key` / `STRATA_HQ_BINDING_PUBKEY`), obtained from
      Shaleio through your normal secure channel, and compare the packaged signing key with the one Shaleio
      gives you. Set `require_signature = true` to hold bundles you build to it as well.
- [ ] Never set `STRATA_ALLOW_UNSIGNED` in shared or automated environments.
- [ ] Keep the license token in SSM (`/strataci/hq/token`, SecureString) or your secret store; do not
      pass `--hq-token` on a command line or commit it in `.stratactl.toml`.
- [ ] Read each bundle's `required_permissions` before installing; require the structured form for
      anything not published by a publisher you trust with the deploy role (service names or an
      empty list mean the full role).
- [ ] Limit `iam:PassRole` on the runner roles, and `codebuild:StartBuild` and
      `codebuild:UpdateProject` on the runner projects, to the identities that need them.
- [ ] Restrict read access to the StrataCI bucket: it holds OpenTofu state, including sensitive
      values. Add a bucket policy denying non-TLS requests, and a customer-managed KMS key, if your
      standards require them.
- [ ] Pin the runner's package (`strata_pkg`, `sandbox_strata_pkg`) to an exact version or an S3
      wheel you reviewed, or use a prebaked image; keep `tofu_sha256` matched to `tofu_version`.
      Keep an `s3://` sandbox wheel outside `sandbox/bundles/`, which the launcher policy may write.
- [ ] If you restrict egress, run the runner projects in a VPC and allow only the destinations in
      section 4, or mirror PyPI and the OpenTofu registry.
- [ ] Leave `sandbox_modules_enabled = false` in production accounts; for production, run sandboxes
      in a separate development account with its own StrataBI and StrataCI. Where enabled, attach
      the launcher policy only to StrataForge's gateway role, decide in StrataBI's RBAC
      (`stratadev:sandbox_modules`) or StrataForge's list who may deploy sandboxes, and keep
      `sandbox_max_ttl_hours` low.
- [ ] Where sandboxes are enabled, set `sandbox_platform_prefix` to the `name_prefix` of the StrataBI
      installation they plug into (default `stratabi`): the namespace and the Deny list are built
      from it. Set `sandbox_module_data_reads = false` if sandbox code should not read the
      account's data, and keep `sandbox_kms_via_services` to what modules need.
- [ ] Where sandboxes are enabled, turn on `sandbox_detection_enabled` (with a trail recording
      management events) and `sandbox_config_rule_enabled` (with a Config recorder for IAM roles);
      under AWS Organizations, review the example SCP (output `sandbox_scp_examples`,
      `strataci-runner/examples/sandbox-guardrails-scp.example.json`).
- [ ] Tag a secret `strata:sandbox = <sandbox id>` only to give that sandbox's code the secret, and
      limit who may tag secrets.
- [ ] Before updating a sandbox pipeline from before the guard rails, destroy its live sandboxes;
      remove any left as `legacy` by name with your own credentials, not by running their OpenTofu
      with administrator credentials (`strataci-runner/TRUST-MODEL.md`, "Upgrading").
- [ ] Retain CloudTrail management events, enable data events on the StrataCI bucket (reads and
      writes of state and settings), and alarm on `AssumeRole` of `<prefix>-deploy-role` outside
      your release windows.
- [ ] Raise the runner log groups' retention (30 and 14 days) if your audit period is longer.
- [ ] Set a concurrent build limit on the runner projects and an AWS Budgets alarm on the account.
- [ ] Decide retention for noncurrent object versions and cached bundles in the StrataCI bucket.
- [ ] Use `--allow-replace` only after reading the plan it allows.
- [ ] Run `uninstall` without `--delete-data` first and read the list; keep `--delete-data`, `--yes` and
      `--leave-modules` out of shared scripts.
- [ ] Install bundles without a StrataHQ signature only from the StrataBI SDK's GitHub release, your
      StrataCI bucket or an `https://` location you control.
- [ ] Keep `strata.yaml`, `.stratactl.toml` and the files from `entitlement resolve` and
      `fetch-bundle --metadata` out of version control when they hold a token or a secret answer.
- [ ] If you deploy through your own CI/CD, keep `fetch-bundle`'s verification and `plan-guard` in
      the pipeline, and apply under a role scoped to the module's declared permissions; if it
      deploys sandbox modules, keep the sandbox invariants in `strataci-runner/TRUST-MODEL.md`.

## 13. Reporting a vulnerability

Email **info@shaleio.com** with details and steps to reproduce. Please do not open a public issue
for a security report. We aim to acknowledge within a few business days. There is no paid
bug-bounty program. Shaleio also provides security assessments of the StrataBI runtime and of
modules on request, and a customer summary of our security findings register, scanner reports or
an SBOM for a specific release, at the same address.

## 14. Version and date

This file describes StrataCTL and StrataCI 1.9.2 as of 2026-12-11 (the version comes from
`stratactl/src/strata/__init__.py`, which `stratactl/pyproject.toml` reads). The sandbox guard rails
are part of it since 1.9.1. A sandbox pipeline an earlier version created gets them when you run
`stratactl bootstrap --run` with this one; until then this version's runner refuses every sandbox
job on it (`strataci-runner/TRUST-MODEL.md`, "Upgrading"). Check the version you install
(`stratactl --version`) against this one; a later version updates this file.
StrataCTL is not a StrataBI module and declares no StrataBI core version or module schema; it
validates external block packages written for block contract 1. Security fixes are released as new
versions from `main`; older tags receive no back-ports.
