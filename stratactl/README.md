# StrataCTL

The local command-line tool for operators. It installs, updates, and removes
StrataBI modules and the StrataBI Platform in **your** AWS account, fetches the
account-entitled runtime, and version-controls dashboards. It runs on your machine
with your own AWS credentials — it is not a hosted service.

The same `strata` package is also the **runner program** that executes inside the
ephemeral CodeBuild runner (`python -m strata.runner`).

## Install

```bash
python3 -m venv ~/.venvs/strata && source ~/.venvs/strata/bin/activate
pip install -e .            # from this directory; exposes the `stratactl` command
stratactl --help
```

## Configure

`stratactl init` collects a deployment's configuration into `strata.yaml` (the source of truth) and generates the
Terraform variable files — you don't hand-edit `.tfvars`.

```bash
stratactl init                     # interactive; re-run to reuse answers + fill gaps
stratactl init --non-interactive   # config + defaults only (automation)
```

Settings resolve in this precedence (highest first): **CLI flag → env (`STRATA_*`)
→ `./.stratactl.toml` → `~/.stratactl/config.toml` → AWS SSM (`/strataci/hq/*`) →
packaged defaults**. Point it at a customer account by pasting the
`stratactl_customer_config` output from `strataci-runner` into your config, and set
the StrataHQ endpoint and license token from your onboarding (no endpoint is packaged):

```bash
export STRATA_HQ_ENDPOINT=<your StrataHQ endpoint>
export STRATA_HQ_TOKEN=<your license token>
```

AWS credentials come from your normal profile/keys (`--profile`, `AWS_PROFILE`, env).
What you can deploy is governed by your own IAM in the target account.

## Commands

```bash
stratactl init                            # configure a deployment (writes strata.yaml + tfvars)
stratactl fetch-runtime --version 1.0.0   # pull the account-entitled runtime wheel -> ./dist (verified)
stratactl install <module>                # entitlement -> runner -> tofu apply, in your account
stratactl install ./my-module            # a module you built (directory or .zip): unsigned, no StrataHQ
stratactl install-stratabi                # install the StrataBI Platform
stratactl install-stratabi-dev            # install the StrataBI SDK
stratactl update <module> --to <version>
stratactl uninstall <module>              # removes it; lists any data first and stops (--delete-data deletes it)
stratactl list                            # what's installed + delivery mode
stratactl logs <job-id>                   # tail/replay a runner build
stratactl dashboards push <file>          # validate + upload a dashboard (StrataBI Platform)
stratactl dashboards pull|list|diff       # dashboards-as-code: git-sync the registered set (StrataBI Platform)
```

A path installs a module you built yourself: stratactl stages an allow-list of the directory (`stratabi-module.json`, `module.json`,
`llm_context.txt`, `tofu/`, `blocks/`, `sample/`, `config/`; never state, `*.tfvars`, `.env` or keys), zips it reproducibly,
uploads it to `s3://<your bucket>/artifacts/<module_id>/<version>/module.zip` and installs it through the same runner. It
needs no StrataHQ and no entitlement. The bundle is **unsigned and built by you**, and stratactl says so: a deployment that
requires signed bundles refuses it before uploading anything unless `STRATA_ALLOW_UNSIGNED=1`, and a manifest that claims a
StrataHQ licence is refused. Run the module's `scripts/build.sh` first if it has one.

**Stored settings.** The first install stores the module's settings in your StrataCI bucket
(`config/<module_id>.auto.tfvars.json`). After that, `update` reuses them without reading `strata.yaml`, and `install`
keeps them too: the questionnaire's defaults only fill keys that are not stored yet, and if `strata.yaml` sets a stored key
to something else the install stops and names the key. To change settings, put them in `strata.yaml` (a module's under
`module:<module_id>`) and pass `--reconfigure`: it takes what `strata.yaml` sets, and a stored setting it does not set
stays. The module's own bundle says which settings it has, so `stratactl init module <module_id>` asks the right
questions for a module from StrataHQ, and a name the version does not know stops the command.

`--source stratahq` (default) fetches a signed bundle from Shaleio's control plane; without a valid signature it is
not installed. `--source customer_s3` installs from your own bucket (offline / air-gapped) and checks no signature:
check a StrataHQ bundle with `stratactl fetch-bundle` before you put it there.

**Uninstalling.** `uninstall` plans the whole removal first. If that would delete data, it lists it and stops with
nothing changed; `--delete-data` deletes it for good, after you type the module's name (`--yes` skips the question).
StrataBI goes last: it is refused while modules that run on it are installed. `stratactl bootstrap --destroy` removes
StrataCI itself, once nothing it installed is left.

`stratactl dev install` (the free StrataBI SDK) fetches the data-plane bundle from the SDK's latest
[GitHub release](https://github.com/shaleio/stratabi-dev/releases) and checks its SHA-256; run it again to update.
`--to <version>` picks a version, `--source s3://...` or `https://...` another place. StrataHQ is never contacted.

`dashboards` works against a StrataBI Platform deployment: set its system bucket and git
registry table (`[dashboards]` in config, or `STRATA_DASH_BUCKET` / `STRATA_DASH_GIT_TABLE`). A
plain `push <file>` needs only the bucket and validates against the packaged schema; the git-sync
flow (`--new`/`pull`/`diff`) uses the registry for version control. Git-registered dashboards are
a Platform feature: a StrataBI SDK data plane is refused — there, keep dashboard JSON in
your own repository and upload it with `stratabi dashboards push`.

## Sandbox modules

`stratactl bootstrap` can also create a sandbox pipeline (`sandbox_modules_enabled = true`, off by default) that
deploys modules still under development, from StrataForge, and tears them down when they expire. Sandbox code is
the developer's, so the pipeline holds it to the sandbox guard rails: everything named `<prefix>-sbx_<sandbox>…`
under the IAM path `/strataci-sandbox/` with the sandbox boundary and tags, a deploy role scoped to one sandbox's
namespace with a Deny list of the platform's critical pieces, a session policy on every run, and builds started
only for signed, authorized developers. **For production, enable it in a separate development account** (with its
own StrataBI); same-account sandboxes are for evaluation. Settings: `sandbox_platform_prefix`,
`sandbox_module_data_reads`, `sandbox_kms_via_services`, `sandbox_max_ttl_hours`, and the optional detection
(`sandbox_detection_enabled`, `sandbox_alert_email`, `sandbox_config_rule_enabled`). The model, the upgrade steps
for sandboxes deployed before the guard rails, and an example SCP:
[`../strataci-runner/TRUST-MODEL.md`](../strataci-runner/TRUST-MODEL.md).

## End-to-end: deploy StrataBI Platform

```bash
# 0. one-time per account: scaffold the runner  (see ../strataci-runner)
# 1. build the runtime container image          (see ../build_template)  -> ECR image URI
# 2. configure + deploy:
export STRATA_HQ_ENDPOINT=<endpoint>
export STRATA_HQ_TOKEN=<token>
stratactl init            # set stratabi_image=<ECR URI>, vpc_id, subnets, allowed_ip_cidrs
stratactl install-stratabi
stratactl list
```

Your `stratactl init` values ride through to the ephemeral runner automatically (the CLI uploads them; the runner
applies them over the bundle's baked defaults), so the platform deploys with your networking/image without any manual
`.tfvars` on the runner.

## Layout

| Path | What |
|------|------|
| `src/strata/commands/` | CLI subcommands (`init`, `install`, `fetch_runtime`, `dashboards`, …) |
| `src/strata/hq/` | StrataHQ client (SigV4-signed entitlement calls) |
| `src/strata/runner/` | the program that runs inside CodeBuild |
| `src/strata/install/` | the `stratactl init` wizard (schema / prompt / store / tfvars) |
| `src/strata/artifacts/` | bundle download / verify / manifest |
| `tests/` | unit tests (`pytest`) |
