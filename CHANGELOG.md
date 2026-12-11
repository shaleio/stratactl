# Changelog — StrataCTL

All notable changes to StrataCTL. Format loosely follows Keep a Changelog;
versions follow the package version in `pyproject.toml`.

## [1.9.2] — 2026-12-11

### Fixed
- **StrataHQ's address is built in again** (`https://hq.shaleio.com/v1`). 1.9.1 left it out, so installing a licensed module stopped
  with "No StrataHQ endpoint" until `STRATA_HQ_ENDPOINT` was set. Your license token is all you need to set. An address you
  set yourself still wins.

## [1.9.1] — 2026-12-11

### StrataBI SDK
- **`stratactl dev install` fetches the SDK's data plane itself**, from the latest GitHub release of
  `shaleio/stratabi-dev`, and the runner checks it against the release's SHA-256. Nothing has to be put in your bucket
  first. `--to <version>` picks a version (1.9.10 or later); running it again updates.
- **Changed:** without `--source` it looked in your StrataCI bucket. That is now `--source customer_s3` (or
  `STRATA_SOURCE=customer_s3`, or `source = "customer_s3"` under `[defaults]` in your config file).
- `install` and `update stratabi_dev` name that command instead of asking StrataHQ for a license.

### Uninstall
- **`uninstall` looks first.** It plans the whole removal and, if that would delete data, lists it and stops with
  nothing changed: tables, buckets, images, file systems, databases, sign-in users, encryption keys, data catalogs and
  query history. `--delete-data` deletes it for good, after you type the module's name (`--yes` skips the question).
  What cannot be read counts as holding data.
- It works for every published version of StrataBI, the StrataBI SDK and the modules. Before this, `uninstall stratabi`
  and `dev uninstall` were refused by the protection on their own tables, and modules with a protected table stopped
  half way, with their functions gone.
- A store is emptied only if the module's own permissions let it delete that store. A module that declares its
  permissions by action reaches only its own state object in StrataCI's bucket.
- **Changed:** a bundle's `state_key` may hold only letters, digits and `. _ / -`.
- StrataBI is not removed while modules that run on it are installed, and `bootstrap --destroy` not while StrataCI
  still manages anything, an unfinished install included: its bucket holds the state they are uninstalled with.
  `--leave-modules` overrides both. With the Platform and the SDK in one account, `uninstall` names the modules that
  stay instead: it cannot tell which of the two they run on.
- `bootstrap --destroy` plans the removal, empties its bucket and finishes; a failure is a message, not a traceback.
  The file that lifts the protection for this is deleted afterwards, and so is one an earlier version left behind.
- A module's external block files are deleted with it (the runner had no right to list them).
- `list` shows `REMOVE_FAILED` for an uninstall that stopped part way, and how to finish it.
- A prebaked runner image with an earlier StrataCTL refuses the new uninstall job: rebuild the image.
- **Changed:** scripts that uninstall a module holding data need `--delete-data --yes`.

### Messages
- When a job fails, the reason it recorded is printed even if the live log lost those lines, and `stratactl logs` ends
  with it. Long logs are shown to the end.
- A bundle's address is printed without its query string, which for a signed link is a credential.
- StrataHQ's refusal names its three causes, a missing license among them.
- `bootstrap` ends with the next step for the Platform and for the SDK.
- The wizard suggests the AI dashboard builder off: it needs Amazon Bedrock model access first.

### Product names
- The licensed product is the **StrataBI Platform** and the free, source-available runtime the **StrataBI SDK**,
  everywhere: pages, messages, documents and licenses. Nothing else changes: package names, module ids, commands and
  settings are the same, but one:
- **Changed:** `installation.edition` in `strata.yaml` takes `platform` or `sdk` (default `platform`). Anything but
  `sdk` is the Platform, so change `developer` to `sdk` in an existing file.
- The module delivery notice names the Standard Order Terms v1.3 (the same terms with the new names).

### Security — sandbox guard rails (StrataCI sandbox pipeline)
Sandbox modules are developer code; the sandbox pipeline keeps them away from the platform by default
(`strataci-runner/TRUST-MODEL.md`, "Sandbox guard rails"; every policy in `bootstrap/infra/modules/sandbox_policies`):
- **Namespace.** Every sandbox resource is named `<platform prefix>-sbx_<sandbox>…` (S3: `-sbx-`), roles and policies
  live under `/strataci-sandbox/` with the boundary and a Lambda-only trust, and everything is tagged
  `strata:sandbox`. The runner injects the namespace, path, boundary and default tags and refuses a plan that reaches
  outside, including a module-registry row naming anything but the sandbox's own functions (checked again after
  apply) (`runner/sandbox_guard.py`). `stratactl plan-guard --sandbox-boundary-arn` runs the same check for your CI.
- **Deploy role scoped to one sandbox.** The runner assumes it with session tags (the trust policy requires them);
  its writes name resources through them. `iam:CreatePolicyVersion` / `DeletePolicy*` only under the sandbox path;
  `PassRole` only for sandbox roles, only to Lambda. A Deny list (`<prefix>-sandbox-guardrails-data` / `-control`,
  on the deploy and runner roles) covers StrataBI's RBAC tables, registries, run-time settings, every function and
  role outside the namespace (core's, StrataLake's and StrataAPI's admin functions, StrataCI's and StrataForge's
  roles), the boundary itself and StrataCI's own resources.
- **A session policy on every sandbox deploy**, built from the manifest and scoped to the namespace: simple form gets
  its services in the namespace, an empty manifest nothing but its own state (`runner/sandbox_session.py`).
- **Boundary.** Module code gets its own namespace, the tile contract, secrets tagged `strata:sandbox = <id>` only,
  `kms:Decrypt` through Secrets Manager only (`sandbox_kms_via_services`), account data reads as a setting
  (`sandbox_module_data_reads`, default on), and the same Deny list.
- **Runner hygiene.** No credentials in the module's folder: OpenTofu gets the deploy session in its environment and
  nothing else (no runner credentials, no container-credential endpoint); the state backend uses that session, which
  reaches only its own state key and lock; allow-listed providers, no provisioners, no bundle override files; the
  runner role reads `sandbox/` but no sandbox's state and writes nothing in S3; only the bootstrap writes
  `sandbox/config.json`, from which the runner takes the deploy role and boundary. The launcher and reaper policies
  refuse any StartBuild override beyond the job spec (environment names and values, buildspec, image, role, source …),
  and the runner compares its own build with the project.
- **Optional detection**: `sandbox_detection_enabled` (EventBridge on CloudTrail management events -> SNS
  `<prefix>-sandbox-alerts`, `sandbox_alert_email`) and `sandbox_config_rule_enabled` (Config Guard rule: every
  sandbox role carries the boundary). Example SCP: `strataci-runner/examples/sandbox-guardrails-scp.example.json`,
  output `sandbox_scp_examples`.
- **Upgrading:** sandboxes deployed before this live outside the namespace. Destroy them before updating the
  bootstrap; a runner from this version refuses an older sandbox pipeline, refuses old sandbox bundles with what to
  do, and records old sandboxes it meets as `legacy` for an administrator (TRUST-MODEL.md, "Upgrading"). The sandbox
  pipeline installs the newest StrataCTL unless `sandbox_strata_pkg` names a version: while old sandboxes are still
  running, set it to the version you have. An `s3://` wheel there may not sit under `sandbox/bundles/`.
- Fixed: the Facies guard refused replacing a Lambda layer version (its name was not read).

### A module's settings
- **A module's questions come from its own bundle**, at the version you install, so `strata.yaml` works for modules from
  StrataHQ: `stratactl init module <id>` asks them (`--version` picks a version), and `install` and
  `update --reconfigure` read your answers with them. Before, StrataCTL looked only for an `install.schema.json` in the
  current folder, and without one it skipped the answers.
- **`--reconfigure` takes what `strata.yaml` sets, and nothing else changes.** A stored setting it does not set stays
  and is named in the output. Before, those went back to the installer's defaults, settings no installer asks about
  (such as StrataBI's identity handoff) included.
- An answer that cannot be used stops the command with nothing changed: a name the version does not ask about, a value
  of the wrong kind (the message names the setting, never the value), or `--reconfigure` in a folder without answers for
  the module. For StrataBI, a setting its installer does not ask about stops `--reconfigure` and is named at an install.
- A bare `on` or `off` in `strata.yaml` is the word, for a setting whose choices are `on` and `off`: YAML reads it as
  true or false. A quoted `'no'` or `'false'` is false for a yes/no setting.
- A module you install from its folder takes its `install.schema.json` along in the bundle.

### Fixed — `install` no longer replaces stored module settings with the questionnaire's defaults
- With settings already stored for the module (`config/<module_id>.auto.tfvars.json`), `stratactl install` and
  `install-stratabi` / `install-stratabi-dev` keep every stored value that `strata.yaml` does not set, and add
  defaults only for keys not stored yet (named in the output). Before, an install from a folder without answers
  silently replaced the stored file with the schema's defaults.
- A value `strata.yaml` sets differently, a blank answer included, stops the install with the key names (never the
  values) unless you pass `--reconfigure`.

### Security: every StrataHQ bundle must carry a valid signature
- StrataHQ's signing key is packaged, and a bundle or runtime wheel from StrataHQ is installed or kept only when its
  signature verifies. Without a signature, or without a key to check it with, nothing is installed.
  `STRATA_ALLOW_UNSIGNED=1` lifts this, as before.
- Uninstalling a bundle you built, or one installed before signatures were recorded, needs no signature (unless you
  set `require_signature`).
- The `cryptography` package is installed with StrataCTL: `fetch-bundle` and `fetch-runtime` check signatures on your
  machine.
- Bundles are fetched over https only: an `http://` address, or a redirect to one, is refused.
- Release job: failing tests stop a release, and so does a missing signing key.

### Changed: no StrataHQ location in the packaged defaults
- `config/defaults.toml` carries no StrataHQ endpoint or artifact bucket. Installing a licensed module needs the
  endpoint from your onboarding: `STRATA_HQ_ENDPOINT`, `[hq] endpoint` in your config file, or the SSM parameter
  `/strataci/hq/endpoint`. Without one, stratactl stops and names the three places.
- `stratactl dev` and modules you built are unchanged. The bucket was only ever displayed (`stratactl init`).

## [1.9.0] — 2026-12-04

### Install a module you built: `stratactl install ./my-module` (or `./bundle.zip`), and `update`
- Builds the bundle from the module's directory (or takes your zip): an allow-list of files (the installer
  manifest, `module.json`, `llm_context.txt`, `README.md`, `tofu/`, `blocks/`, `sample/`, `config/`), never
  Terraform state, tfvars, `.env`, keys or `strata.yaml`; symlinks refused; a reproducible zip (same files,
  same SHA-256). Uploads it to your own artifact location and runs the normal install, with no StrataHQ call.
- Says what it is: "built by you ... unsigned, sha256 ...". A deployment that requires signed bundles refuses
  it unless `STRATA_ALLOW_UNSIGNED=1`; a manifest that claims a StrataHQ licence is refused; a different bundle
  already stored for the same version needs confirmation; a module with `scripts/build.sh` and no `tofu/pkg`
  stops with a hint to build first. `install.schema.json` is read from the module directory.

### Blocks: embedded-app packages and the params bridge (StrataBI module schema 1.6.0)
- `block.json` may say `"kind": "app"`: the front end of an `html_app` module, published, hash-checked and
  size-limited exactly like a block. Any other `kind` is refused (default `"block"`).
- A block may ask for the page's inputs with `"bridge": ["params"]`; anything else under `bridge` is refused,
  and an app package may not carry it (StrataBI gives an app the whole bridge).
- A bundle whose `module.json` is an `html_app` must ship the package its `app.entry` names (`<block>/<file>`,
  with that entry and `"kind": "app"`), no other app package, and operations that name its own `lambdas[]`.
  Checked whenever a bundle's blocks are loaded (install, update, `stratactl blocks`).

## [1.8.0] — 2026-11-29

The same code as 1.7.9, released on the shared sprint clock (Sprint 8 runs 2026-11-16 to 2026-11-29;
`Major.Sprint.Patch`). 1.7.9 was cut the same day with a middle number from the previous sprint.

## [1.7.9] — 2026-11-29

### Module installs show a delivery notice, not an order-terms acceptance
- The Official Module Order Terms v1.0 are superseded: Official Modules are licensed under the StrataBI
  Commercial License Agreement, and Section 12 (Official Modules) of the Standard Order Terms v1.2, or a
  negotiated Order Form that incorporates it, says which modules an order includes and for how long. A module
  install or update now shows a **delivery notice** naming those documents and linking
  `https://shaleio.com/legal/StrataBI_Standard_Order_Terms_v1.2.html`, then asks `Proceed with <module>@<version>?
  [y/N]` (`--yes`, or `STRATA_ASSUME_YES=1`; the older `STRATA_ACCEPT_ORDER_FORM=1` still works). Declining
  extracts nothing.
- StrataHQ receives a `delivery_notice` block (`notice_version`, `terms_url`, `shown_at`, `confirmed_by`,
  `cli_version`) in place of `order_acceptance`; the v1.0 terms text (`legal/order_form.md`) and its hash are no
  longer shipped.
- `fetch-bundle` and `entitlement resolve` send `action: fetch` and print the notice (to stderr) for an Official
  Module, so StrataHQ records the fetch as a delivery. A StrataHQ older than this release ignores both fields.

### Network preflight: free IPs per subnet and zone
- `stratactl env validate` (and the network preflight before a module install or update) now also reads
  `AvailableIpAddressCount` from `DescribeSubnets` and checks it per availability zone against the peak of a
  rolling deployment: `--tasks` (desired count, default 1) x `--max-percent` (default 200) plus `--extra-ips`
  (workspace tasks, endpoint ENIs, EFS mount targets), in `--task-subnets public|private`, keeping 8 free addresses
  in each load-balancer subnet. A zone that cannot take its share fails, with the numbers used; less than 2x headroom,
  or task subnets in a single zone, is a warning. Still read-only (`DescribeVpcs`, `DescribeSubnets`); without
  `ec2:Describe*` it warns and skips, as before. Subnet CIDRs cannot be resized in place: the remedy is a new, larger
  subnet in the short zone.

### Plan guard: Lambda functions outside the deployment
- StrataBI calls only its deployment's functions (`<name_prefix>-*`: its task role and a check in the app), so the
  plan guard now refuses a plan that creates or changes a Lambda function named otherwise, or whose name is not known
  at plan time (`planguard.check_functions`). The runner applies it to every install and update; `stratactl
  plan-guard` does the same for bring-your-own CI (`--name-prefix`, default the plan's `name_prefix` variable or
  `stratabi`). `--allow-foreign-functions` (runner: `STRATA_ALLOW_FOREIGN_FUNCTIONS=1`) reports instead of failing;
  `--allow-replace` does not relax it.

### `stratactl rename OLD NEW` and one owner per state
- **`stratactl rename OLD NEW [--dry-run]`**: gives an installed module a new id without touching its
  deployment — the install record moves in one DynamoDB transaction (new record INSTALLED with
  `renamed_from`; old record RENAMED with `renamed_to`) and the stored settings
  (`config/<id>.auto.tfvars.json`) are copied. The module keeps its `state_key` and names the old id in
  `replaces` (stratabi-module.json). First use: StrataForge, `stratadev` -> `strataforge`.
- **The runner refuses a deploy whose state object belongs to another installed module** (previously
  checked for Facies only), with the rename command as the hint when the bundle `replaces` that module;
  using a renamed id points to its new name.

- **Session policies number repeated statement ids.** A module may declare one service twice (e.g.
  logs: create on its own log groups, describe on `*`); the ids were both `Logs`.
- **Fixed: the Facies guard judged inline role policies by their own name.** An `aws_iam_role_policy` is named within
  its role, so the role is its identity: the scaffold's `tile-contract` policy was refused while its (namespaced) role
  was new. Now: create with a role not yet known is allowed (the role is checked itself); otherwise the role must be
  the Facies' own.
- **Fixed: sandbox installs could not read their own state.** The sandbox deploy role is denied
  StrataCI's own bucket and tables (by design), but OpenTofu's state backend ran with it, so
  `tofu init` got 403 on the sandbox state key. The backend now uses the sandbox runner's
  credentials (explicit backend config in the ephemeral build), which own `sandbox/` only; the
  runner's lock-table rights are narrowed to `sandbox/` lock keys. Found in the sandbox go-live.
- **Fixed: the post-install health gate reported healthy rollouts as failed.** It asked ECS with
  the runner's own role, which has no ECS rights, so the waiter failed on its first call
  (`did not reach steady state (WaiterError)`, reason unknown) while the service rolled out fine.
  It now asks with the deploy credentials the install ran with. Found in the sandbox go-live.
- **`sandbox_strata_pkg`** (bootstrap): the package the sandbox pipeline installs, when it must differ from
  `strata_pkg` — e.g. a pre-release wheel under the bucket's `sandbox/` prefix (the only place the sandbox runner can
  read). Keep it apart from the main runner's package.
- **Runner OpenTofu 1.8.5 → 1.13.9, verified.** The runner (bootstrap and sandbox CodeBuild projects, the prebaked
  image) checks the download against OpenTofu's published SHA-256 (`tofu_sha256`, set with `tofu_version`) and refuses
  one that does not match. Every module's `required_version` is `>=`, so nothing else changes.
- **Sandbox modules** (`strata.sandbox`, `runner/sandbox_runner.py`, bootstrap `sandbox.tf`): a
  second, opt-in CodeBuild pipeline (`sandbox_modules_enabled`, default off) that deploys and
  destroys temporary sandboxes — Facies with an owner and an expiry — under their own state prefix
  (`sandbox/`), a sandbox registry, and an hourly reaper. Its deploy role creates IAM roles only
  with the sandbox permissions boundary and changes only those; limits come from a config object
  only the bootstrap writes; the ordinary runner refuses sandbox actions and the sandbox project
  runs nothing else. `sandbox_launcher_policy_arn` is what a launcher (StrataDev) gets.

- **Signed bundles by default once StrataHQ's key is pinned.** With `public_key` set (packaged
  defaults, local config, SSM or `STRATA_HQ_PUBKEY`), every StrataHQ bundle must carry a valid
  signature: the CLI refuses an unsigned entitlement before launching, and the runner refuses one
  that does not verify. `require_signature` extends it to customer-built bundles;
  `STRATA_ALLOW_UNSIGNED=1` is the explicit escape hatch. `defaults.toml` has the slot for the key.
- **StrataCI deploy role: explicit denies** for what no module needs — IAM users and access keys,
  account password policy, IAM identity providers, assuming other roles — and for any change to
  StrataCI's own roles and operator policy. Re-run `stratactl bootstrap` to apply.

- **StrataBI installer: sign-in at the load balancer.** With HTTPS on, `stratactl init` asks
  *Sign users in at the load balancer?* — `none`, `cognito` (the platform's own pool; SAML / OIDC
  providers federate into it) or `oidc` (a third-party provider, set up by hand from the operator's
  pipeline — the wizard never collects its client secret).
- **Sensitive tofu outputs are never stored or shown.** The value of an output the module marks `sensitive` (a token,
  a client secret) is masked before the install record is written, and so in `stratactl dev outputs`. Everything the
  CLI reads back (bucket and table names, the `.env` preview) is unchanged.
- **`stratactl dev install` deploys only the StrataBI SDK.** It now names the module the
  runner may deploy (`STRATA_EXPECT_MODULE=stratabi_dev`) and the runner refuses any other bundle,
  so a `--source` pointing at another module's bundle is no longer deployed and recorded as the
  dev data plane.
- **`stratactl dashboards` is for StrataBI Platform deployments.** Git-registered dashboards
  (dashboards-as-code) are a Platform feature: the command no longer picks its bucket and
  registry table up from a StrataBI SDK install, and refuses a StrataBI SDK data plane
  (it points to `stratabi dashboards push` instead). It reads the bucket, git registry and pinned
  tables from this account's StrataBI Platform install (StrataBI 1.8+ records them); explicit
  `[dashboards]` / `STRATA_DASH_*` settings still win.
- **Account-bound bundles.** StrataHQ now signs, with every entitlement, that the bundle (sha256,
  module, version) was issued to the requesting AWS account (`binding`). With StrataHQ's binding
  key pinned (`[hq] binding_public_key`, or `STRATA_HQ_BINDING_PUBKEY`), the runner checks it
  against the account it actually runs in, and refuses a StrataHQ-licensed bundle (manifest
  `"license": "stratahq"`, stamped at publish) that carries no binding for that account, so a
  licensed bundle copied into another account no longer installs. A reinstall from the cached
  bundle reuses the binding recorded with the install; teardown never needs one. Nothing changes
  until the key is pinned (`defaults.toml` has the slot, empty).
- README: the quickstart is the customer one (`bootstrap` → `init` → `install`); StrataHQ's own
  stand-up is not part of this repository. The signing-key slot and the sign-in question no longer
  point at internal StrataHQ / StrataBI material.

Facies — installing a module as an independently stratified deployment — and the StrataCI
permissions a hosted-application module (StrataDev) needs. Ordinary module installs are unchanged:
none of this applies unless a bundle declares itself a Facies.

> `strata.__version__` is deliberately not bumped here. The runner installs
> `stratactl==<the launching CLI's version>` from PyPI, so the version must only change together
> with a published release.

### Added
- **Facies bundles** (`strata/facies.py`). A bundle whose `stratabi-module.json` has a `facies`
  block and a `<origin>_facies_<epoch>_<token>` module id is installed as its own deployment:
  - **Identity + lineage**: the id must be well-formed and the block must name it and its
    `origin_module_id`. Lineage is recorded on the install-registry row (`facies` map) at first
    install and is immutable afterwards — an update that claims a different origin is refused.
  - **State isolation**: the state key must be the Facies' own
    (`facies/<deployment>/<facies_id>/terraform.tfstate`); the runner refuses a key any other
    install uses, and ignores `STRATA_STATE_KEY` for a Facies.
  - **Plan boundary**: before apply, the runner checks `tofu show -json` and refuses a plan that
    creates, changes or destroys anything not named for the Facies — the source module's
    resources, another module's registry row or S3 object, a shared bucket's configuration.
    There is no override flag; an intended shared reference is declared, per address, under
    `facies.shared_resources` in the manifest.
- **`stratactl plan-guard --manifest stratabi-module.json`** applies the same Facies boundary in a
  bring-your-own pipeline. `--allow-replace` does not relax it.
- **`stratactl list`** marks Facies installs: `[Facies] [<origin>]`.
- **External HTML blocks** (`strata/blocks.py`). A bundle may ship reusable HTML/JavaScript
  visualizations for StrataBI's `raw_html` block as `blocks/<block>/block.json` + files. Nothing
  changes for bundles without a `blocks/` directory.
  - **Install / update**: the runner validates every block from the verified bundle before
    planning; requires the module's OpenTofu to declare where they go (outputs
    `stratabi_system_bucket`, `external_block_registry_table`); refuses, before apply, a changed
    copy of a version that is already installed; and after a successful apply publishes each
    block — every file to `s3://<bucket>/external-blocks/<module_id>/<block>/<version>/`
    (uploaded with a SHA-256 S3 verifies), then the registry row. A version is never
    overwritten; old versions stay.
  - **Uninstall**: the module's block versions are disabled before `tofu destroy` and their
    files and rows removed after it. A failure here never blocks the destroy.
  - **Validation** is strict and offline: scripts and styles only from files the manifest
    declares (nothing from the network), third-party libraries named with version, license and a
    notice file shipped in the package, the example checked against the options schema, an
    allow-list of file types, no links or dotfiles, size limits.
  - **`stratactl blocks validate | publish | list | disable | enable | remove`** — the same
    steps for a pipeline of your own, and for looking after what is installed. `blocks list
    --json` prints the registry rows and nothing else (no closing "done" line), so it can be piped.
  - A Facies publishes under its own id, with its lineage on the row.
- **StrataCI deploy role** gains `elasticfilesystem:*`, `servicediscovery:*` and `route53:*`
  (workspace file systems and the private DNS name StrataDev's workspace tasks use to reach their
  gateway). Existing accounts: re-run `stratactl bootstrap` to pick it up.

### Fixed
- **Bundle extraction containment.** `safe_extract` tests real path containment, rejects symlink and other special
  entries, and caps the declared uncompressed size, on every install, not just Facies.

## [1.7.8] — 2026-11-14

Upgrade safety: an update can no longer pick up a different network from the operator's
working directory, and no apply can silently replace load-bearing infrastructure.

### Added
- **Environment config** — `s3://<strataci-bucket>/config/env/<env>.auto.tfvars.json` holds
  the account's network + identity values (`name_prefix`, `region`, `vpc_id`,
  `public_subnet_ids`, `enable_private_subnets`, `private_subnet_ids`) once per `--env`. The
  runner loads it last (`zzz-env.auto.tfvars.json`), so every module shares it and it wins
  over module tfvars. Seeded by the first install.
- **`stratactl env show | set | import | validate | export`.** `import` reads the values from
  the deployed platform's tofu state (the migration path for pre-1.7.8 installs); `export`
  writes the file for a BYO CI/CD pipeline.
- **Network preflight** before every install/update: VPC and subnets exist, subnets are in
  the VPC, public subnets span ≥2 AZs (warns and skips without `ec2:Describe*`).
- **Plan guard** — the runner runs `tofu show -json` on the plan and refuses to apply when
  protected resources (VPC-bound security groups, ALB/listeners/target groups, ECS
  cluster/service, S3 buckets, DynamoDB tables, Glue catalog, KMS, ECR, Cognito, …) would be
  destroyed or replaced. `--allow-replace` opts in. Also available standalone for BYO
  pipelines: `stratactl plan-guard plan.json`.

### Changed
- **`update` reuses the stored configuration** and no longer re-reads `./strata.yaml`.
  `--reconfigure` re-reads it, shows the diff, validates the network, and asks before writing.
  `install` refuses to change an existing environment's network without `--reconfigure`.
- `update` on a pre-1.7.8 install whose stored tfvars carry network values stops and asks
  for `stratactl env import` first.

### Fixed
- The failed-install hint printed `stratactl update-stratabi`; it now prints the real command.

## [1.7.7] — 2026-11-14

### Fixed
- **`stratactl bootstrap` now creates a privileged runner.** The infra packaged in the CLI
  (`strata/bootstrap/infra`) still had `privileged_mode = false`; the 1.7.1 fix only landed in
  the repo copy (`strataci-runner/infra`), which `bootstrap` does not apply. Without it the
  platform module's in-account image build (Docker in CodeBuild) cannot run, so
  `install-stratabi` / `update stratabi` never produce a new image.

> Existing accounts: `pipx upgrade stratactl` then re-run `stratactl bootstrap` to flip the
> runner to privileged (an in-place CodeBuild project update; state and tables are kept).

## [1.7.6] — 2026-11-14

Platform image-roll + deploy-role fixes.

### Fixed
- **Runner threads the resolved version into tofu** (`runner/main.py`): sets
  `TF_VAR_runtime_version` from the entitled version so the platform image tag becomes
  `repo:<version>` (not the constant `latest`). Previously the ECS task-definition image
  string never changed on an update, so Fargate never rolled to the newly-built image and
  `image_build` didn't even re-trigger. Now an update rebuilds + rolls on its own.
- **StrataCI deploy role widened** (`bootstrap/infra` + `strataci-runner/infra`): added
  `scheduler:*`, `ses:*`, `sagemaker:*` to the broad base role so modules that create
  EventBridge Scheduler / SES / SageMaker resources (StrataNotebook, StrataMail) can deploy.
  The base role is the ceiling the session policy narrows, so these must be present in the base.

> NOTE: the CodeBuild runner pip-installs `stratactl` from PyPI (pinned via `STRATA_PKG`),
> so these fixes only take effect once 1.7.6 is published to PyPI and the operator upgrades
> their local CLI (`pipx upgrade stratactl`) and re-runs `stratactl bootstrap` (to pick up the
> deploy-role policy — or keep the one-off `strataci-extra-services` inline policy until then).

## [1.7.1] — 2026-11-09

Platform install fixes from the first customer-style install (E-series).

### Fixed
- **Version is read dynamically** from `strata.__version__` (pyproject was hardcoded, so
  builds shipped the wrong version even after a bump).
- **Runner CodeBuild is now `privileged_mode = true`** so the platform install can build
  the StrataBI image in-account and push it to the customer ECR (E12).
- **Post-install health gate (E13):** after apply, the runner waits for the ECS service to
  reach steady state and prints the URL; if it can't start it fails with the stopped-task
  reason instead of reporting SUCCEEDED over a dead service.
- **`init` no longer requires a container image URL (E2):** `stratabi_image` is now an
  optional override; by default the platform module builds and pushes the image for you.

### Added (install UX)
- **`init` network preflight (E1):** discovers the account's VPC + subnets, pre-fills them,
  and offers to create a default VPC if there's none (ALB needs >=2 AZs).
- **Inbound defaults to the caller's /32 (E4)** instead of `0.0.0.0/0`.
- **Ctrl-C during the wizard saves your answers (E3)** so a re-run resumes.
- **A failed install prints next steps (E11):** safe re-run, `stratactl logs <job_id>`,
  and the common causes.

### Note
- The runner `privileged_mode` change is in `strataci-runner/infra`; re-run
  `stratactl bootstrap` in the customer account to apply it.

## [1.7.0] — 2026-11-07

Fixes from the StrataBI SDK new-user install test.

### Fixed
- **Runner pins the `strata` package to the launching CLI's version** by default
  (`STRATA_PKG=stratactl==<local version>`) instead of installing the latest from PyPI,
  so the CodeBuild runner can't silently drift from the operator's CLI. Override still
  available via `STRATA_RUNNER_PKG`.
- **Customer tfvars are filtered to the variables each module declares** before being
  written next to a module's OpenTofu. The shared install schema emitted Platform-only
  keys (`enable_rbac`, `enable_ai`, `vpc_id`, …) that a developer module doesn't declare,
  producing "undeclared variable" warnings; those keys are now dropped (and logged).
- **`dev configure-local` writes an ASCII-only `.env` header.** The em dash rendered as
  mojibake (`â€”`) in Windows PowerShell 5.1.

### Changed
- The runner prints a prominent **warning** when a bundle's signature is not verified
  (no signature/public key configured), and points at `STRATA_REQUIRE_SIGNATURE=1` to
  enforce signing. The SHA-256 is still always checked.

## [1.0.4] — 2026-08-01

### Added
- **`bootstrap --destroy`**: full StrataCI teardown — pulls the durable state from S3
  and `tofu destroy`s **locally** (a teardown-only override disables `prevent_destroy`
  and force-empties the bucket so it completes). With `dev uninstall`, this is the
  complete "remove everything." Guarded by an account-id confirmation.
- **Durable bootstrap state**: after `bootstrap` applies, the local StrataCI tofu
  state is copied to `s3://<strataci-bucket>/bootstrap/terraform.tfstate` so teardown
  isn't tied to the machine that ran the install (groundwork for `bootstrap destroy`).
- **Forgiving argument order**: `--profile`/`--region` now work *after* the
  subcommand too (`stratactl bootstrap --profile X --region Y`), not just before.
  This was the "bootstrap command was wrong in docs" footgun and the one AI-written
  commands hit. argv is normalized before parsing.

## [1.0.3] — 2026-08-01

### Fixed
- **Python 3.13 / 3.14 compatibility**: `strata.bootstrap` no longer imports
  `importlib.abc.Traversable` at runtime (removed in 3.13). It's now a type-only
  import, so `bootstrap` and every command import cleanly on 3.13. (`requires-python`
  is `>=3.11`, so 3.13 must work.)

## [1.0.2] — 2026-07-29

### Added
- **`stratactl dashboards`** made usable end-to-end: a generic, bucket-only `push`
  (validate against the packaged dashboard schema → flat-upload to
  `analyst/dashboards/<name>.json`), plus the git-sync flow (`--new`/`list`/`pull`/
  `diff`) for version-controlled dashboards. The git-registry table is only required
  for the git-sync actions, so the plain funnel works without it.
- Bundled `dashboard.schema.json` as package data and enabled schema validation on
  push (auto-detects the 2020-12 draft). Added `jsonschema` dependency.

### Fixed
- **Zero-config dashboards**: resolve the system bucket + git-registry table from the
  recorded `dev install` tofu outputs, so `dashboards` needs no manual `[dashboards]`
  config or `.env`.
- `dashboards push`: no longer crashes writing a manifest into a non-existent local
  dir — the manifest is only persisted for a real git working dir or a git-flow op.
- **`dev configure-local`**: unwrap `tofu output -json` `{value,…}` wrappers (the
  generated `.env` was a stringified dict), and write `AWS_DEFAULT_REGION` as well as
  `AWS_REGION` so older botocore resolves a client region (fixes app `NoRegionError`).

## [1.0.1] — 2026-07-26

### Fixed
- **Bootstrap**: the runner buildspec is now inlined into the packaged infra
  (`bootstrap/infra/buildspec.yml`, referenced via `${path.module}/buildspec.yml`) so
  `tofu` no longer fails on an out-of-module `file()` path.
- **Bootstrap**: pass `AWS_PROFILE`/`AWS_REGION` into the `tofu` subprocess, so StrataCI
  is created in the account the CLI validated instead of silently falling back to the
  default provider chain.
- **Runner**: install the `strata` package on a standard CodeBuild image via a per-build
  `STRATA_PKG` (defaults to the `stratactl` PyPI dist; override with `STRATA_RUNNER_PKG`);
  fixed the inconsistent empty `strata_pkg` default that broke installs on a standard image.
- **Runner**: inject an `s3` backend when a module bundle declares none, so tofu state
  persists in the customer bucket across the ephemeral CodeBuild runner (fixes "already
  exists" errors on re-apply / update / uninstall).
- **`dev configure-local`**: writes the data plane's `env_file_preview` block, so the
  generated `.env` carries the full `STRATABI_*` settings (previously only region/profile).

### Changed
- `bootstrap_infra_files()` also lists `.yml`/`.yaml` packaged assets.
- Synced `strata.__version__` (was stale at `0.1.0`) to the release version.

## [1.0.0] — 2026-07-26

### Added
- `stratactl bootstrap` — stand StrataCI up in a customer AWS account (validates
  creds/tofu, extracts version-matched packaged infra into a `platformdirs` working
  dir; **dry-run by default**, applies only with `--run --yes`/confirmation).
- `stratactl dev` group — `install` (HQ-free), `status`, `outputs`, `logs`,
  `uninstall`, `configure-local` (writes non-secret `.env`, never AWS keys).
- Public-URL artifact source (`KIND_PUBLIC`): install the StrataBI SDK from a
  public GitHub release with **no StrataHQ contact**.
- Packaged StrataCI bootstrap infrastructure as immutable package data
  (`strata/bootstrap/infra/`).
- Release CI scaffold; `dev` extra (pytest/build/twine); `platformdirs` dependency.

### Changed
- Distribution name `strata-cli` → **`stratactl`** (intended PyPI name).
- Richer `pyproject` metadata + broadened package-data.

### Housekeeping
- Added root `.gitignore`; stopped tracking bytecode/egg-info (index only).
