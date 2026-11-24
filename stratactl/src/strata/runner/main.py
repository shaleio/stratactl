"""StrataCI runner — runs INSIDE the ephemeral CodeBuild container.

Reads a job spec from the environment, fetches + verifies the artifact, runs
OpenTofu against the customer's S3 backend, and records status/outputs. Uses the
runner's own (CodeBuild service-role) credentials — no profile.

    python -m strata.runner
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import boto3

from strata.artifacts import bundle, manifest as manifest_
from strata.registry import installs, jobs
from strata.runner import sensitive


def _env(name: str, default: str | None = None, required: bool = False) -> str | None:
    val = os.environ.get(name, default)
    if required and not val:
        print(f"runner: missing required env {name}", file=sys.stderr)
        sys.exit(2)
    return val


def _tofu(args: list[str], cwd: Path, env: dict | None = None) -> None:
    print(f"+ tofu {' '.join(args)}", flush=True)
    proc = subprocess.run(["tofu", *args], cwd=str(cwd), env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"tofu {args[0]} failed (exit {proc.returncode})")


def _declared_vars(tofu_dir: Path) -> set[str]:
    declared: set[str] = set()
    for tf in tofu_dir.glob("*.tf"):
        declared |= set(re.findall(r'(?m)^\s*variable\s+"([^"]+)"',
                                   tf.read_text(encoding="utf-8", errors="replace")))
    return declared


def _apply_env_tfvars(s3, bucket: str, env_name: str, tofu_dir: Path) -> None:
    """Write the environment's tfvars (config/env/<env>.auto.tfvars.json) as the last-loaded
    tfvars file, filtered to the variables this module declares."""
    from strata.install import envstore

    try:
        env_cfg = envstore.load(s3, bucket, env_name)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"could not read environment config {envstore.key(env_name)}: {exc}") from exc
    if not env_cfg:
        print(f"runner: no environment config at {envstore.key(env_name)}", flush=True)
        return
    declared = _declared_vars(tofu_dir)
    kept = {k: v for k, v in env_cfg.items() if not declared or k in declared}
    (tofu_dir / "zzz-env.auto.tfvars.json").write_text(json.dumps(kept, indent=2), encoding="utf-8")

    cust_path = tofu_dir / "zz-customer.auto.tfvars.json"
    overridden = []
    if cust_path.is_file():
        try:
            cust = json.loads(cust_path.read_text(encoding="utf-8"))
            overridden = sorted(k for k in kept if k in cust and cust[k] != kept[k])
        except Exception:  # noqa: BLE001
            pass
    msg = f"runner: applied environment config {envstore.key(env_name)} ({', '.join(sorted(kept)) or 'no matching keys'})"
    if overridden:
        msg += f"; environment wins over module tfvars for: {', '.join(overridden)}"
    print(msg, flush=True)


def _guard_plan(tofu_dir: Path, env: dict | None) -> None:
    """Refuse to apply a plan that destroys/replaces protected infrastructure unless the
    operator passed --allow-replace (STRATA_ALLOW_REPLACE=1)."""
    from strata.runner import planguard

    out = subprocess.run(["tofu", "show", "-json", "plan.bin"], cwd=str(tofu_dir), env=env,
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"plan guard: tofu show -json failed (exit {out.returncode})")
    allow = os.environ.get("STRATA_ALLOW_REPLACE", "").lower() in ("1", "true", "yes", "on")
    plan = json.loads(out.stdout)
    hits = planguard.check(plan, allow_replace=allow)
    if hits:
        print("runner: plan guard: --allow-replace given; proceeding with:\n"
              + planguard.format_report(hits), flush=True)
    else:
        print("runner: plan guard: no protected resources destroyed or replaced", flush=True)
    # Functions outside the deployment (<name_prefix>-*): StrataBI would not call them; refused unless allowed.
    foreign = os.environ.get("STRATA_ALLOW_FOREIGN_FUNCTIONS", "").lower() in ("1", "true", "yes", "on")
    fhits = planguard.check_functions(plan, allow_foreign=foreign)
    if fhits:
        print("runner: plan guard: --allow-foreign-functions given; proceeding with functions outside the deployment:\n"
              + planguard.format_functions(fhits), flush=True)
    else:
        print(f"runner: plan guard: every Lambda function is named {planguard.name_prefix_of(plan)}-…", flush=True)


def _guard_facies(tofu_dir: Path, env: dict | None, block: dict) -> None:
    """Refuse to apply a Facies plan that creates, changes or destroys anything not named for
    that Facies. There is no override flag: a deliberate shared reference is declared in the
    bundle manifest (facies.shared_resources), where it is reviewed with the bundle."""
    from strata import facies as facies_

    out = subprocess.run(["tofu", "show", "-json", "plan.bin"], cwd=str(tofu_dir), env=env,
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"facies guard: tofu show -json failed (exit {out.returncode})")
    facies_.check_plan(json.loads(out.stdout), block)
    shared = block.get("shared_resources") or []
    print("runner: facies guard: every planned change is inside the Facies boundary"
          + (f" (declared shared: {', '.join(shared)})" if shared else ""), flush=True)


def _scoped_deploy_env(session, m, region: str, state_bucket: str, lock_table: str) -> dict | None:
    """Decision A: assume the deploy role with a session policy derived from the
    module manifest, so tofu runs with module-scoped least privilege. Returns an
    env dict (for the tofu subprocess) or None to use the runner's own creds."""
    role_arn = os.environ.get("STRATA_DEPLOY_ROLE_ARN")
    if not role_arn:
        print("runner: STRATA_DEPLOY_ROLE_ARN unset — running tofu with runner credentials (unscoped).", flush=True)
        return None

    from strata.runner import permissions

    assume_kwargs = {
        "RoleArn": role_arn,
        "RoleSessionName": f"strataci-{m.module_id[:48]}",
        "DurationSeconds": 3600,
    }
    if m.permissions_are_scoped:
        # Third-party / structured: narrow the broad deploy role to exactly what the
        # module declared, via an inline session policy.
        if permissions.policy_too_large(m, state_bucket=state_bucket, lock_table=lock_table):
            raise RuntimeError("module session policy exceeds the inline limit; "
                               "split required_permissions into managed policies (v2).")
        assume_kwargs["Policy"] = permissions.policy_json(
            m, state_bucket=state_bucket, lock_table=lock_table)
        note = f"module-scoped session policy ({len(m.required_permissions)} declared grant(s))"
    else:
        # Simple form = Shaleio-internal / first-party per the manifest contract. Its
        # broad service:* grants don't fit an inline session policy, and scoping a
        # trusted, signed first-party bundle adds little — assume the FULL deploy role.
        note = "full deploy role (first-party simple permissions — no session-policy narrowing)"

    creds = session.client("sts").assume_role(**assume_kwargs)["Credentials"]

    env = dict(os.environ)
    env["AWS_ACCESS_KEY_ID"] = creds["AccessKeyId"]
    env["AWS_SECRET_ACCESS_KEY"] = creds["SecretAccessKey"]
    env["AWS_SESSION_TOKEN"] = creds["SessionToken"]
    env["AWS_DEFAULT_REGION"] = region
    print(f"runner: assumed deploy role — {note}.", flush=True)
    return env


def _deploy_session(session, deploy_env: dict | None, region: str):
    """A boto3 session with the same (module-scoped) credentials tofu ran with, so anything the
    runner does for the module beyond tofu is held to the module's declared permissions too."""
    if not deploy_env:
        return session
    return boto3.Session(
        aws_access_key_id=deploy_env["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=deploy_env["AWS_SECRET_ACCESS_KEY"],
        aws_session_token=deploy_env["AWS_SESSION_TOKEN"],
        region_name=region,
    )


def _precheck_blocks(tofu_dir: Path, env: dict | None, session, packages: list, owner: str) -> None:
    """Before apply: the bundle must say where its external blocks go, and none of them may be
    a changed copy of a version that is already installed. Stops the job while nothing has been
    changed. (The conflict check needs the two outputs to be known at plan time; when they are
    not, publishing still enforces it after apply.)"""
    from strata import blocks as blocks_

    out = subprocess.run(["tofu", "show", "-json", "plan.bin"], cwd=str(tofu_dir), env=env,
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"blocks: tofu show -json failed (exit {out.returncode})")
    planned = (json.loads(out.stdout).get("planned_values") or {}).get("outputs") or {}
    missing = [k for k in (blocks_.OUTPUT_BUCKET, blocks_.OUTPUT_TABLE) if k not in planned]
    if missing:
        blocks_.require_target({})          # raises with the explanation
    bucket, table_name = blocks_.target_from_outputs(planned)
    if not (bucket and table_name):
        print("runner: blocks: target not known until apply — version conflicts are checked when publishing",
              flush=True)
        return
    clashes = blocks_.conflicts(session.resource("dynamodb").Table(table_name), packages, owner)
    if clashes:
        raise RuntimeError("external block version conflict:\n  " + "\n  ".join(clashes))
    print(f"runner: blocks: {len(packages)} block(s) can be published to s3://{bucket}/"
          f"{blocks_.PREFIX}/{owner}/ (registry {table_name})", flush=True)


def _retire_blocks(tofu_dir: Path, env: dict | None, session, owner: str):
    """Uninstall, step 1: stop the module's external blocks resolving before anything is
    destroyed. Returns what `_remove_blocks` needs afterwards, or None when the module has no
    blocks. Never fails the uninstall — destroy must always be possible."""
    from strata import blocks as blocks_

    try:
        raw = subprocess.check_output(["tofu", "output", "-json"], cwd=str(tofu_dir), env=env)
        bucket, table_name = blocks_.target_from_outputs(json.loads(raw or b"{}"))
        if not (bucket and table_name):
            return None
        table = session.resource("dynamodb").Table(table_name)
        rows = blocks_.set_status(table, owner, blocks_.DISABLED)
        if not rows:
            return None
        print(f"runner: blocks: disabled {len(rows)} installed block version(s) of {owner}", flush=True)
        return bucket, table
    except Exception as exc:  # noqa: BLE001
        print(f"runner: WARNING - could not disable external blocks of {owner}: {exc}", flush=True)
        return None


def _remove_blocks(session, owner: str, target) -> None:
    """Uninstall, step 2 (after destroy): delete the disabled versions' files and rows."""
    from strata import blocks as blocks_

    if not target:
        return
    bucket, table = target
    try:
        rows = blocks_.remove(session.client("s3"), table, bucket, owner)
        print(f"runner: blocks: removed {len(rows)} block version(s) and their files from "
              f"s3://{bucket}/{blocks_.PREFIX}/{owner}/", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"runner: WARNING - external blocks of {owner} are disabled but could not be removed "
              f"({exc}). Finish with: stratactl blocks remove --module-id {owner} --bucket {bucket} "
              f"--table {table.name}", flush=True)


def _output(outputs: dict, key: str):
    """Unwrap a `tofu output -json` entry ({"value": ...}) to its scalar, or None."""
    v = (outputs or {}).get(key)
    if isinstance(v, dict):
        v = v.get("value")
    return v if isinstance(v, str) and v else None


def _latest_stopped_reason(ecs, cluster: str, service: str):
    try:
        ids = ecs.list_tasks(cluster=cluster, serviceName=service,
                             desiredStatus="STOPPED").get("taskArns", [])
        if not ids:
            return None
        tasks = ecs.describe_tasks(cluster=cluster, tasks=ids[:1]).get("tasks", [])
        if not tasks:
            return None
        t = tasks[0]
        parts = [t.get("stoppedReason")]
        for c in t.get("containers", []):
            if c.get("reason"):
                parts.append(f"{c.get('name')}: {c['reason']}")
        return "; ".join(p for p in parts if p) or None
    except Exception:
        return None


def _wait_for_service(session, outputs: dict) -> None:
    """Post-install health gate (E13). When the module exposes an ECS service, wait for it
    to reach steady state and print the URL; if it can't start, raise with the stopped-task
    reason so the job fails instead of reporting success over a dead service. No-op for
    modules without an ECS service."""
    cluster = _output(outputs, "ecs_cluster")
    service = _output(outputs, "ecs_service")
    if not (cluster and service):
        return
    url = _output(outputs, "service_url") or ""
    ecs = session.client("ecs")
    print(f"runner: waiting for ECS service {service} to stabilize…", flush=True)
    try:
        ecs.get_waiter("services_stable").wait(
            cluster=cluster, services=[service],
            WaiterConfig={"Delay": 15, "MaxAttempts": 40},  # ~10 minutes
        )
    except Exception as exc:  # noqa: BLE001 — WaiterError or a client error
        reason = _latest_stopped_reason(ecs, cluster, service)
        raise RuntimeError(
            f"ECS service {service} did not reach steady state ({type(exc).__name__}). "
            f"Latest stopped-task reason: {reason or 'unknown'}"
        )
    print(f"runner: StrataBI is live at {url}" if url else "runner: ECS service is stable.",
          flush=True)


def check_expected_module(manifest_module_id: str, expected: str | None) -> None:
    """A job that names the one module it may deploy (STRATA_EXPECT_MODULE, set by `stratactl dev
    install`) refuses a bundle that is anything else - so a --source pointing at another module's
    bundle is not deployed and recorded as the Developer Edition data plane."""
    if expected and manifest_module_id != expected:
        raise RuntimeError(f"this job installs '{expected}', but the bundle is '{manifest_module_id}'. "
                           "Nothing was deployed. Point --source at a bundle of that module.")


def check_binding(m, account: str, digest_hex: str, binding: str | None, public_key: str | None,
                  action: str) -> bool:
    """StrataHQ's account binding of the bundle (entitlement `binding`). With the binding key
    pinned: a binding that is present must be for THIS account, this bundle and this
    manifest; and a bundle StrataHQ published as licensed (manifest `"license": "stratahq"`) must
    carry one - so a licensed bundle copied to another account is refused instead of installing.
    Teardown never needs one (destroy is always permitted). Returns True when a binding verified."""
    if action not in ("install", "update") or not public_key:
        return False
    if binding:
        bundle.verify_binding(account, m.module_id, m.version, digest_hex, binding, public_key)
        return True
    if m.licensed:
        raise RuntimeError(
            f"{m.module_id} {m.version} is licensed through StrataHQ and carries no binding to account "
            f"{account}, so it is not installed here. Install it with --source stratahq from this "
            "account (StrataHQ binds it to the account that is entitled to it).")
    return False


def main() -> int:
    action = _env("STRATA_ACTION", required=True)
    # The sandbox pipeline (strata.sandbox) has its own project and its own actions; neither runs
    # the other's. sandbox_runner refuses a non-sandbox action on the sandbox project, and a
    # sandbox action anywhere else.
    if action.startswith("sandbox_") or os.environ.get("STRATA_SANDBOX_PIPELINE") == "1":
        from strata.runner import sandbox_runner
        return sandbox_runner.run(action)
    module_id = _env("STRATA_MODULE", required=True)
    version = _env("STRATA_VERSION", "latest")
    region = _env("STRATA_REGION", "us-east-1")
    job_id = _env("STRATA_JOB_ID", required=True)

    state_bucket = _env("STRATA_STATE_BUCKET", required=True)
    lock_table = _env("STRATA_LOCK_TABLE", "strataci_tf_locks")
    install_table = _env("STRATA_INSTALL_TABLE", "strataci_install_registry")
    jobs_table = _env("STRATA_JOBS_TABLE", "strataci_jobs")

    artifact_url = _env("STRATA_ARTIFACT_URL")
    artifact_s3 = _env("STRATA_ARTIFACT_S3")
    sha256 = _env("STRATA_ARTIFACT_SHA256")

    session = boto3.Session(region_name=region)
    s3 = session.client("s3")

    # #2 account self-check: the runner verifies the account it is actually running
    # in against the licensed/entitled account passed by the CLI. A copied job spec
    # replayed into a different account is refused here. (The cryptographic version —
    # comparing against a signed, account-bound token — is the runtime boot-time
    # check tracked in OPEN_QUESTIONS; this is the cheap consistency gate.)
    real_account = session.client("sts").get_caller_identity()["Account"]
    entitled_account = _env("STRATA_CUSTOMER_ID")
    print(f"runner: account {real_account}", flush=True)
    if entitled_account and real_account != entitled_account:
        jobs.set_status(session, jobs_table, job_id, jobs.FAILED, exit_code=2,
                        error="account mismatch: runner is not in the licensed account")
        print(f"runner: REFUSING — running in {real_account} but entitlement is for "
              f"{entitled_account}", file=sys.stderr, flush=True)
        return 2

    jobs.set_status(session, jobs_table, job_id, jobs.RUNNING)
    workroot = Path(tempfile.mkdtemp(prefix="strataci-"))
    try:
        # 1. fetch artifact
        zip_path = workroot / "module.zip"
        if artifact_url:
            bundle.download_url(artifact_url, zip_path)
        elif artifact_s3:
            bundle.download_s3(s3, artifact_s3, zip_path)
        else:
            raise RuntimeError("no artifact source (STRATA_ARTIFACT_URL or STRATA_ARTIFACT_S3)")

        # 2. verify hash + signature, then 3. extract
        actual = bundle.verify_sha256(zip_path, sha256)
        print(f"runner: artifact sha256 {actual}", flush=True)

        signature = os.environ.get("STRATA_ARTIFACT_SIGNATURE")
        pubkey = os.environ.get("STRATA_HQ_PUBKEY")
        require_sig = os.environ.get("STRATA_REQUIRE_SIGNATURE", "").lower() in ("1", "true", "yes", "on")
        if signature and pubkey:
            bundle.verify_signature(actual, signature, pubkey)
            print("runner: bundle signature verified (Decision C)", flush=True)
        elif require_sig:
            raise RuntimeError("signature required but missing signature/public key "
                               "(STRATA_ARTIFACT_SIGNATURE / STRATA_HQ_PUBKEY)")
        else:
            print("runner: WARNING - bundle signature NOT verified (no signature/public "
                  "key configured). The SHA-256 is checked, but integrity is not "
                  "cryptographically guaranteed. Set STRATA_REQUIRE_SIGNATURE=1 and "
                  "configure STRATA_HQ_PUBKEY + signed bundles to enforce signing.",
                  flush=True)

        workdir = bundle.safe_extract(zip_path, workroot / "bundle")

        # 4. validate manifest
        m = manifest_.load_and_validate(workdir / "stratabi-module.json")
        check_expected_module(m.module_id, os.environ.get("STRATA_EXPECT_MODULE"))
        binding = os.environ.get("STRATA_ARTIFACT_BINDING") or None
        if check_binding(m, real_account, actual, binding, os.environ.get("STRATA_HQ_BINDING_PUBKEY"), action):
            print(f"runner: bundle bound to account {real_account} by StrataHQ (verified)", flush=True)
        state_key = os.environ.get("STRATA_STATE_KEY") or m.state_key
        tofu_dir = workdir / "tofu"

        # One live install per state object: a module renamed to a new id (manifest `replaces`)
        # takes over its predecessor's state only after `stratactl rename OLD NEW`.
        from strata import rename as rename_

        if action in ("install", "update"):
            prior = installs.get(session, install_table, m.module_id)
            if prior and prior.get("status") == rename_.RENAMED:
                raise RuntimeError(f"'{m.module_id}' was renamed to '{prior.get('renamed_to')}': install that id instead. "
                                   "Nothing was changed.")
            rename_.check_shared_state(installs.list_all(session, install_table), m.module_id, state_key,
                                       m.raw.get("replaces") if isinstance(m.raw.get("replaces"), list) else None)

        # A Facies is an independently stratified deployment of another module. Its identity,
        # lineage and state location are fixed: check them before any tofu runs.
        existing_install = None
        if m.facies:
            from strata import facies as facies_

            if module_id != m.module_id:
                raise RuntimeError(f"this job is for '{module_id}' but the bundle is the Facies "
                                   f"'{m.module_id}'")
            state_key = m.state_key  # part of the Facies' identity; never overridden
            existing_install = installs.get(session, install_table, m.module_id)
            facies_.check_lineage(existing_install, m.facies)
            facies_.check_state_isolation(installs.list_all(session, install_table), m.module_id, state_key)
            print(f"runner: facies {m.module_id} (origin {m.facies['origin_module_id']}) — "
                  f"isolated state {state_key}", flush=True)

        # External HTML blocks the bundle ships (blocks/*/block.json). Checked here, from the
        # verified bundle and before anything is planned; published after a successful apply.
        from strata import blocks as blocks_

        block_packages = blocks_.load_bundle(workdir) if action in ("install", "update") else []
        block_owner = blocks_.owner_id(m.module_id, m.facies) if block_packages else m.module_id
        if block_packages:
            print("runner: bundle ships external block(s): "
                  + ", ".join(f"{p.block} {p.version}" for p in block_packages), flush=True)

        # surface config/defaults.json to tofu as auto-loaded vars, if present
        defaults = workdir / "config" / "defaults.json"
        if defaults.is_file():
            shutil.copyfile(defaults, tofu_dir / "defaults.auto.tfvars.json")

        # Customer tfvars uploaded by the CLI at install time (best-effort). Written as
        # zz-customer.auto.tfvars.json so tofu auto-loads it AFTER defaults.auto.tfvars.json
        # (lexical order), letting the customer's `strata init` values override the
        # bundle's baked defaults. Persisted in the customer bucket, so destroy reuses it.
        cust_key = f"config/{module_id}.auto.tfvars.json"
        try:
            obj = s3.get_object(Bucket=state_bucket, Key=cust_key)
            raw = obj["Body"].read()
            # Filter to variables this module actually declares. The install schema is
            # shared across editions, so a developer module receives enterprise-only keys
            # (enable_rbac, enable_ai, vpc_id, …) it never declares, which tofu emits as
            # "undeclared variable" warnings. Drop those here. Safety: if we can't find
            # any `variable` declarations (unexpected), write the file unfiltered rather
            # than risk dropping legitimate overrides.
            import re as _re
            declared: set[str] = set()
            for tf in tofu_dir.glob("*.tf"):
                declared |= set(_re.findall(r'(?m)^\s*variable\s+"([^"]+)"', tf.read_text(encoding="utf-8", errors="replace")))
            try:
                cust = json.loads(raw)
            except Exception:
                cust = None
            if declared and isinstance(cust, dict):
                dropped = sorted(k for k in cust if k not in declared)
                kept = {k: v for k, v in cust.items() if k in declared}
                (tofu_dir / "zz-customer.auto.tfvars.json").write_text(
                    json.dumps(kept, indent=2), encoding="utf-8")
                msg = f"runner: applied customer tfvars {cust_key} ({len(kept)} of {len(cust)} keys)"
                if dropped:
                    msg += f"; ignored keys not declared by this module: {', '.join(dropped)}"
                print(msg, flush=True)
            else:
                (tofu_dir / "zz-customer.auto.tfvars.json").write_bytes(raw)
                print(f"runner: applied customer tfvars {cust_key} (unfiltered)", flush=True)
        except Exception:  # noqa: BLE001 — missing key is normal for var-less modules
            print(f"runner: no customer tfvars at {cust_key} (bundle defaults only)", flush=True)

        # Environment config (network + identity, shared by every module in the env). Written
        # as zzz-env.auto.tfvars.json so it loads LAST and its keys win over the module file —
        # an upgrade can't pick up a different VPC/subnets from a stale module tfvars copy.
        env_name = os.environ.get("STRATA_ENV") or "dev"
        _apply_env_tfvars(s3, state_bucket, env_name, tofu_dir)

        # 5. assume the module-scoped deploy role (Decision A), then run tofu

        # CodeBuild is ephemeral by design — local tofu state would vanish with the
        # container, so a re-apply/update/uninstall would start from empty state and
        # collide with the resources the first run created ("already exists"). tofu's
        # S3 backend solves this natively: it pulls remote state from S3 on `init` and
        # pushes on `apply`, with the DynamoDB table as a lock. But the -backend-config
        # flags below are inert unless the config DECLARES a backend. Infra authored for
        # local use (e.g. the dev edition) doesn't, so inject one — but only when the
        # bundle declares none, since two backend blocks is a hard error.
        _tf_src = "".join(p.read_text(encoding="utf-8", errors="ignore")
                          for p in sorted(tofu_dir.glob("*.tf")))
        if not re.search(r'backend\s+"[^"]+"\s*\{', _tf_src):
            (tofu_dir / "zz_strataci_backend.tf").write_text(
                'terraform {\n  backend "s3" {}\n}\n', encoding="utf-8")
            print("runner: injected S3 backend (module declared none) — state will "
                  "persist in the customer bucket", flush=True)

        deploy_env = _scoped_deploy_env(session, m, region, state_bucket, lock_table)

        backend = [
            f"-backend-config=bucket={state_bucket}",
            f"-backend-config=key={state_key}",
            f"-backend-config=region={region}",
            f"-backend-config=dynamodb_table={lock_table}",
            "-backend-config=encrypt=true",
        ]
        # Thread the resolved version into the tofu as runtime_version. Without this it
        # defaults to "latest", so the ECS task-definition image string never changes on an
        # update and the Fargate service never rolls to the newly-built image. Setting it makes
        # the image tag versioned (repo:<version>) → task-def diff → ECS rolls automatically.
        if version and version != "latest":
            if deploy_env is None:
                os.environ["TF_VAR_runtime_version"] = version
            else:
                deploy_env["TF_VAR_runtime_version"] = version

        _tofu(["init", "-input=false", *backend], tofu_dir, env=deploy_env)

        if action in ("install", "update"):
            _tofu(["plan", "-input=false", "-out=plan.bin"], tofu_dir, env=deploy_env)
            _guard_plan(tofu_dir, deploy_env)
            if m.facies:
                _guard_facies(tofu_dir, deploy_env, m.facies)
            blocks_session = _deploy_session(session, deploy_env, region)
            if block_packages:
                _precheck_blocks(tofu_dir, deploy_env, blocks_session, block_packages, block_owner)
            _tofu(["apply", "-input=false", "-auto-approve", "plan.bin"], tofu_dir, env=deploy_env)
            outputs_raw = subprocess.check_output(["tofu", "output", "-json"],
                                                  cwd=str(tofu_dir), env=deploy_env)
            outputs = json.loads(outputs_raw or b"{}")

            # The module is installed; now its block versions: every file to the customer's
            # bucket first, then the registry row that makes the version resolvable.
            if block_packages:
                blocks_.publish_bundle(blocks_session, block_packages, module_id=block_owner,
                                       outputs=outputs, module_version=m.version, facies=m.facies,
                                       installed_by=job_id,
                                       log=lambda line: print(f"runner: {line}", flush=True))

            # Delivery mode (manifest): "local" persists the verified bundle into
            # the customer bucket so update/uninstall/destroy work offline and
            # airgapped; "managed" leaves no tofu behind — teardown re-fetches from
            # HQ (destroy is always permitted there). Either way state stays in the
            # customer's S3 backend.
            bundle_uri = None
            if m.delivery == "local":
                bundle_uri = bundle.cache_to_customer_s3(s3, state_bucket, module_id, version, zip_path)
                print(f"runner: delivery=local — bundle cached to {bundle_uri}", flush=True)
            else:
                print("runner: delivery=managed — bundle not persisted to the customer bucket", flush=True)
            facies_record = None
            if m.facies:
                from strata import facies as facies_
                facies_record = facies_.record(m.facies, existing_install)
            installs.upsert(session, install_table, module_id=module_id, version=version,
                            state_key=state_key, outputs=sensitive.redact_outputs(outputs), job_id=job_id,
                            delivery=m.delivery, bundle_uri=bundle_uri,
                            sha256=actual, signature=signature, facies=facies_record,
                            binding=binding)

            # Post-apply health gate (E13): "apply SUCCEEDED" is not "the app is running".
            # When the module exposes an ECS service, wait for it to stabilize and surface
            # the URL; if it can't start (e.g. a bad/missing image), fail the job with the
            # stopped-task reason instead of reporting success over a dead service.
            # With the deploy credentials tofu used: the runner's own role has no ECS rights,
            # so asking with it failed on the first call and reported a healthy rollout as failed.
            _wait_for_service(_deploy_session(session, deploy_env, region), outputs)

        elif action in ("uninstall", "destroy"):
            if not m.supports_destroy:
                raise RuntimeError(f"module {module_id} does not support destroy")
            blocks_session = _deploy_session(session, deploy_env, region)
            retired = _retire_blocks(tofu_dir, deploy_env, blocks_session,
                                     blocks_.owner_id(m.module_id, m.facies))
            _tofu(["destroy", "-input=false", "-auto-approve"], tofu_dir, env=deploy_env)
            _remove_blocks(blocks_session, blocks_.owner_id(m.module_id, m.facies), retired)
            installs.mark_removed(session, install_table, module_id, job_id=job_id)
        else:
            raise RuntimeError(f"unknown action '{action}'")

        jobs.set_status(session, jobs_table, job_id, jobs.SUCCEEDED, exit_code=0)
        print(f"runner: {action} {module_id}@{version} SUCCEEDED", flush=True)
        return 0

    except Exception as exc:  # noqa: BLE001 — top-level runner boundary
        # Scrub any sensitive value (e.g. the presigned artifact URL) from the error
        # before it reaches the runner log or the jobs table.
        safe = sensitive.redact_text(str(exc))
        jobs.set_status(session, jobs_table, job_id, jobs.FAILED, exit_code=1, error=safe)
        print(f"runner: {action} {module_id} FAILED: {safe}", file=sys.stderr, flush=True)
        return 1
    finally:
        shutil.rmtree(workroot, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
