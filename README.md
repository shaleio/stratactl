# Strata orchestrator (StrataCTL · StrataCI · StrataHQ)

A free installer/orchestrator layer for StrataBI modules. An engineer runs a
local CLI; the actual work happens in an **ephemeral CodeBuild runner inside the
customer's own AWS account**; Shaleio's control plane only gates licensed
artifacts. No long-lived Shaleio credentials ever enter a customer account.

```
stratactl install iceberg-explorer --source stratahq --env dev
```

## What's in this repo

| Dir | Layer | What it is | Docs |
|---|---|---|---|
| `stratactl/` | **StrataCTL** | Local Python CLI (+ the runner program — one shared `strata` package). | [README](stratactl/README.md) |
| `strataci-runner/` | **StrataCI Runner** | The ephemeral execution surface: CodeBuild `buildspec`/`Dockerfile` + the customer-account Terraform (S3, DynamoDB, IAM, CodeBuild project). | [README](strataci-runner/README.md) |
| `build_template/` | **Image build (reference)** | Optional CodeBuild pipeline that builds the StrataBI runtime image from the entitled wheel and pushes it to your ECR. | [README](build_template/README.md) |

> **StrataHQ** — Shaleio's control plane (artifacts bucket + the DynamoDB entitlement
> gate + entitlement Lambda/API + SSM discovery) — lives in its own internal repo.

### End-to-end standup (StrataBI Platform)

1. **Scaffold the runner** once per account — [`strataci-runner`](strataci-runner/README.md).
2. **Build the runtime image** → ECR — [`build_template`](build_template/README.md).
3. **Configure + deploy** — [`stratactl`](stratactl/README.md): `stratactl init` → `stratactl install-stratabi`.

## Credential boundary (the core idea)

- **Execution plane = customer account, driven by the operator's own credentials.**
  The CLI calls `codebuild:StartBuild` with the engineer's creds; the runner role
  is a customer-account role.
- **Control plane = Shaleio account, request/response only.** StrataHQ answers
  "entitled?" and returns a short-lived, artifact-scoped **presigned URL**. It
  never holds customer credentials and never reaches into customer accounts.

## Install flow

1. `stratactl install <module>` resolves config (5-layer) and the artifact source.
2. `source=customer_s3` → no HQ call. `source=stratahq` → POST `/v1/entitlement`
   (token-gated) → the DynamoDB gate returns allow + presigned URL + sha256.
3. CLI creates a job record and launches the CodeBuild runner with the job spec.
4. Runner: download → **verify sha256 and StrataHQ's signature** → safe-extract → validate manifest →
   `tofu init/plan/apply` against the customer's S3 backend + Dynamo lock. A bundle from StrataHQ without a
   valid signature is refused.
5. Runner caches the verified bundle to customer S3 (so uninstall/update work
   even if HQ is unreachable or the entitlement later lapses), writes outputs +
   updates the registry.
6. CLI streams CloudWatch logs to the terminal until the build is terminal.

A bundle that ships external HTML blocks (`blocks/<block>/block.json`) gets two more steps:
the runner validates them before planning and, after a successful apply, publishes each block
version to the customer's own bucket and block registry — files first, then the registry row.
`stratactl blocks validate <dir>` runs the same checks offline; see `strata/blocks.py`.

`uninstall` plans the whole removal from the cached bundle for the installed version and looks for data in it
(tables, files, images, sign-in users, keys). If there is any, it lists it and stops with nothing changed; `--delete-data`
deletes that data for good, after you type the module's name. StrataBI goes last: it is refused while modules that run
on it are installed, and `bootstrap --destroy` is refused while StrataCI still manages anything.
`update` applies a new version against the same state; `list`/`logs` read the
registries.

## Quickstart

```bash
# 1. StrataCI execution plane (your AWS account) — once per account
stratactl bootstrap --profile <aws-profile> --region <aws-region> --run

# 2. Install
stratactl init                                            # show resolved config + expected resources
stratactl install <module> --source stratahq --env dev    # a licensed module (STRATA_HQ_ENDPOINT and STRATA_HQ_TOKEN set)
stratactl dev install                                     # StrataBI SDK, from its GitHub release (no StrataHQ)
stratactl list
```

Working on StrataCTL itself: `cd stratactl && pip install -e . && python -m pytest`. The tests
need no AWS account and no StrataHQ.

## ForgeWorks AWS demo

Once a StrataBI SDK data plane is installed (`stratactl dev install`), you can stand
up the **ForgeWorks AWS Demo** — synthetic data uploaded to your account and queried
through Athena. StrataCTL delegates to the `stratabi` CLI (which owns the demo),
so the Apache-licensed CLI never imports the SGCL-licensed StrataBI SDK.

```bash
stratactl dev demo install --profile <profile> --region <region>   # confirm; --yes to skip
stratactl dev demo status
stratactl dev demo remove
```

Creates only an isolated demo namespace (`s3://<bucket>/demo/forgeworks/v1/`, Glue
database `stratabi_dev_demo`, the `forgeworks_athena_demo` dashboard); removal deletes
only that namespace. Small AWS charges may apply; no data is sent to Shaleio. Requires
`pipx install stratabi`.

> Quick Demo validates the local StrataBI experience. AWS Demo validates the
> customer-owned Athena data plane.

## Configuration

Everything resolves through `strata.config.provider.load_settings()` in this precedence
(highest first): CLI flag → env (`STRATA_*`) → local file (`./.stratactl.toml`,
`~/.stratactl/config.toml`) → AWS SSM (`/strataci/hq/*`) → packaged defaults
(`stratactl/src/strata/config/defaults.toml`).

No StrataHQ location is packaged. Licensed modules need two values from your Shaleio onboarding:

| Setting | Environment | Local file, `[hq]` | SSM |
|---|---|---|---|
| Entitlement endpoint | `STRATA_HQ_ENDPOINT` | `endpoint` | `/strataci/hq/endpoint` |
| License token | `STRATA_HQ_TOKEN` | `token` | `/strataci/hq/token` |

`stratactl dev` and modules you built (`stratactl install ./my-module`) need neither.

## Versioning

Shaleio versions are **`Major.Sprint.Patch`**, not SemVer. The middle number is the
Shaleio **sprint** the release was cut in — a shared 2-week clock across the whole
ecosystem (Sprint 0 begins 2026-07-27), so it is the same for every Shaleio project
released in that sprint. `PATCH` increments within a sprint; `MAJOR` is a deliberate
milestone. The versions remain valid `MAJOR.MINOR.PATCH` triples, so SemVer tooling
parses them fine — the middle number just carries ecosystem meaning.

## Status

Released on PyPI as `stratactl`. [`CHANGELOG.md`](CHANGELOG.md) lists what each version changes;
[`SECURITY.md`](SECURITY.md) says what StrataCTL and StrataCI may do in your account, what they check, and
what to set yourself.
