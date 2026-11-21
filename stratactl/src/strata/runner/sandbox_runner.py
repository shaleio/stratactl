"""The sandbox pipeline (strata.sandbox): sandbox_install, sandbox_destroy, sandbox_reap.

Runs only on the `<prefix>-sandbox` CodeBuild project, which sets STRATA_SANDBOX_PIPELINE=1 and
runs nothing else; the ordinary runner refuses sandbox actions. Everything that makes an install
safe is the ordinary runner's, reused as is: the bundle's hash, the manifest, the deploy role
assumed with the module's declared permissions, the plan guard, and the Facies boundary guard
(every planned change inside the sandbox's namespace). On top: the owner and expiry, the
permissions boundary passed to the module, its own state prefix, and the sandbox registry.

Job spec (environment, set by the launcher — StrataDev's gateway — or by the hourly schedule):
  STRATA_ACTION        sandbox_install | sandbox_destroy | sandbox_reap
  STRATA_MODULE        the sandbox (Facies) id                   (install / destroy)
  STRATA_JOB_ID        the job id the launcher recorded           (optional)
  STRATA_ARTIFACT_S3   s3://<strataci bucket>/sandbox/bundles/<id>/module.zip   (install)
  STRATA_ARTIFACT_SHA256, STRATA_SANDBOX_OWNER, STRATA_SANDBOX_TTL_HOURS        (install)
Project environment (set by the bootstrap, not by the launcher):
  STRATA_SANDBOX_PIPELINE=1, STRATA_SANDBOX_TABLE, STRATA_SANDBOX_MAX_TTL_HOURS,
  STRATA_SANDBOX_BOUNDARY_ARN, STRATA_DEPLOY_ROLE_ARN (the sandbox deploy role), STRATA_STATE_BUCKET,
  STRATA_LOCK_TABLE, STRATA_JOBS_TABLE, STRATA_REGION
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import boto3

from strata import sandbox
from strata.artifacts import bundle, manifest as manifest_
from strata.registry import jobs
from strata.runner import sensitive


def _say(msg: str) -> None:
    print(f"runner[sandbox]: {msg}", flush=True)


def _cfg() -> dict:
    env = os.environ.get
    return {"region": env("STRATA_REGION", "us-east-1"), "bucket": env("STRATA_STATE_BUCKET", ""),
            "locks": env("STRATA_LOCK_TABLE", "strataci_tf_locks"), "jobs": env("STRATA_JOBS_TABLE", "strataci_jobs"),
            "table": env("STRATA_SANDBOX_TABLE", ""), "boundary": env("STRATA_SANDBOX_BOUNDARY_ARN", ""),
            "max_ttl": env("STRATA_SANDBOX_MAX_TTL_HOURS", str(sandbox.DEFAULT_MAX_TTL_HOURS))}


def _authoritative(session, cfg: dict) -> dict:
    """The limits that matter come from sandbox/config.json, which only the bootstrap writes: a
    launcher can override build environment variables at StartBuild, not that object."""
    try:
        body = session.client("s3").get_object(Bucket=cfg["bucket"], Key="sandbox/config.json")["Body"].read()
        conf = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"the sandbox pipeline's config (s3://{cfg['bucket']}/sandbox/config.json) is unreadable: {exc}") from None
    build = os.environ.get("CODEBUILD_BUILD_ID", "")   # set by CodeBuild; CODEBUILD_* cannot be overridden
    if build and conf.get("project") and not build.startswith(conf["project"] + ":"):
        raise RuntimeError(f"sandbox actions run only on {conf['project']}, not on this build ({build.split(':')[0]})")
    out = dict(cfg)
    out["max_ttl"] = str(conf.get("max_ttl_hours") or sandbox.DEFAULT_MAX_TTL_HOURS)
    out["boundary"] = str(conf.get("boundary_arn") or "")
    out["table"] = str(conf.get("table") or cfg["table"])
    return out


def _job(session, cfg: dict, job_id: str | None, status: str, **kw) -> None:
    if job_id:
        try:
            jobs.set_status(session, cfg["jobs"], job_id, status, **kw)
        except Exception as exc:  # noqa: BLE001 - the sandbox registry is the record that matters
            _say(f"could not update job {job_id}: {exc}")


def _prepare(session, cfg: dict, artifact_s3: str, sha256: str | None, workroot: Path, expect_id: str):
    """Fetch, verify and unpack a sandbox bundle; return (manifest, tofu dir, digest)."""
    zip_path = workroot / "module.zip"
    bundle.download_s3(session.client("s3"), artifact_s3, zip_path)
    digest = bundle.verify_sha256(zip_path, sha256)
    workdir = bundle.safe_extract(zip_path, workroot / "bundle")
    m = manifest_.load_and_validate(workdir / "stratabi-module.json")
    if not (m.facies and m.sandbox):
        raise RuntimeError("not a sandbox bundle (it needs both a 'facies' and a 'sandbox' block)")
    if m.module_id != expect_id:
        raise RuntimeError(f"this job is for '{expect_id}' but the bundle is '{m.module_id}'")
    tofu_dir = workdir / "tofu"
    defaults = workdir / "config" / "defaults.json"
    if defaults.is_file():
        shutil.copyfile(defaults, tofu_dir / "defaults.auto.tfvars.json")
    src = "".join(p.read_text(encoding="utf-8", errors="ignore") for p in sorted(tofu_dir.glob("*.tf")))
    if not re.search(r'backend\s+"[^"]+"\s*\{', src):
        (tofu_dir / "zz_strataci_backend.tf").write_text('terraform {\n  backend "s3" {}\n}\n', encoding="utf-8")
    return m, tofu_dir, digest


def _sandbox_vars(tofu_dir: Path, cfg: dict, owner: str, expires_at: int) -> None:
    """What the sandbox tells its module, for the variables the module declares: the permissions
    boundary its roles must carry, and who owns it / when it expires (for its registry row)."""
    from strata.runner.main import _declared_vars

    declared = _declared_vars(tofu_dir)
    values = {"permissions_boundary": cfg["boundary"] or None, "sandbox_owner": owner, "sandbox_expires_at": expires_at}
    kept = {k: v for k, v in values.items() if k in declared and v is not None}
    if cfg["boundary"] and "permissions_boundary" not in declared:
        _say("the module declares no `permissions_boundary` variable: any IAM role it creates without the sandbox "
             "boundary will be refused by IAM at apply")
    (tofu_dir / "zzzz-sandbox.auto.tfvars.json").write_text(json.dumps(kept, indent=2), encoding="utf-8")


def _backend_credentials(tofu_dir: Path, session) -> Path:
    """The sandbox's state sits in StrataCI's bucket under sandbox/, and the sandbox deploy role is
    denied all of StrataCI's own resources (it may never touch them). So the state backend uses the
    runner's credentials — which own exactly sandbox/ and the sandbox lock keys — while the module's
    resources are created with the deploy role. Explicit backend credentials take precedence over
    the AWS_* environment the providers use. The file lives only in the ephemeral build."""
    c = session.get_credentials().get_frozen_credentials()
    path = tofu_dir / "zz-strataci-state.s3.tfbackend"
    lines = [f'access_key = "{c.access_key}"', f'secret_key = "{c.secret_key}"']
    if c.token:
        lines.append(f'token = "{c.token}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _init(tofu_dir: Path, cfg: dict, state_key: str, env: dict | None, session=None) -> None:
    from strata.runner.main import _tofu

    args = ["init", "-input=false", f"-backend-config=bucket={cfg['bucket']}", f"-backend-config=key={state_key}",
            f"-backend-config=region={cfg['region']}", f"-backend-config=dynamodb_table={cfg['locks']}",
            "-backend-config=encrypt=true", "-backend-config=workspace_key_prefix=sandbox/workspaces"]
    if session is not None:
        args.append(f"-backend-config={_backend_credentials(tofu_dir, session).name}")
    _tofu(args, tofu_dir, env=env)


def install(session, cfg: dict, sandbox_id: str, job_id: str | None) -> int:
    from strata.runner.main import _guard_facies, _guard_plan, _scoped_deploy_env, _tofu

    artifact = os.environ.get("STRATA_ARTIFACT_S3") or ""
    if not artifact.startswith(f"s3://{cfg['bucket']}/sandbox/"):
        raise RuntimeError("a sandbox bundle must come from the StrataCI bucket's sandbox/ prefix")
    workroot = Path(tempfile.mkdtemp(prefix="strataci-sbx-"))
    try:
        m, tofu_dir, digest = _prepare(session, cfg, artifact, os.environ.get("STRATA_ARTIFACT_SHA256"), workroot, sandbox_id)
        ttl = sandbox.check_job(m.sandbox, owner=os.environ.get("STRATA_SANDBOX_OWNER"),
                                ttl_hours=os.environ.get("STRATA_SANDBOX_TTL_HOURS"), max_ttl_hours=cfg["max_ttl"])
        existing = sandbox.get(session, cfg["table"], sandbox_id) or {}
        if existing and existing.get("owner") not in (None, "", m.sandbox["owner"]):
            raise RuntimeError(f"sandbox {sandbox_id} belongs to '{existing.get('owner')}'")
        exp = sandbox.expires_at(ttl)
        sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.DEPLOYING, owner=m.sandbox["owner"],
                       origin_module_id=m.facies["origin_module_id"], root_origin_module_id=m.facies["root_origin_module_id"],
                       version=m.version, state_key=m.state_key, bundle_s3=artifact, sha256=digest, job_id=job_id,
                       created_at=existing.get("created_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                       expires_at=exp, ttl_hours=str(ttl), error="")
        _sandbox_vars(tofu_dir, cfg, m.sandbox["owner"], exp)
        deploy_env = _scoped_deploy_env(session, m, cfg["region"], cfg["bucket"], cfg["locks"])
        _init(tofu_dir, cfg, m.state_key, deploy_env, session)
        _tofu(["plan", "-input=false", "-out=plan.bin"], tofu_dir, env=deploy_env)
        _guard_plan(tofu_dir, deploy_env)
        _guard_facies(tofu_dir, deploy_env, m.facies)
        _tofu(["apply", "-input=false", "-auto-approve", "plan.bin"], tofu_dir, env=deploy_env)
        outputs = json.loads(subprocess.check_output(["tofu", "output", "-json"], cwd=str(tofu_dir), env=deploy_env) or b"{}")
        sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.READY,
                       outputs=sensitive.redact_outputs(outputs), ready_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        _say(f"sandbox {sandbox_id} READY for {m.sandbox['owner']} until {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(exp))}")
        return 0
    except Exception as exc:  # noqa: BLE001
        safe = sensitive.redact_text(str(exc))
        # Whatever was created stays recorded: the reaper (or sandbox_destroy) removes it at expiry.
        try:
            sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.FAILED, error=safe[:1000])
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(safe) from None
    finally:
        shutil.rmtree(workroot, ignore_errors=True)


def _state_exists(session, bucket: str, key: str) -> bool:
    """Whether OpenTofu ever wrote state for this sandbox. Only a definite "no such object" says no:
    any other answer (access, throttling) keeps the normal destroy path."""
    try:
        session.client("s3").head_object(Bucket=bucket, Key=key)
        return True
    except Exception as exc:  # noqa: BLE001
        code = str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", ""))
        return code not in ("404", "NoSuchKey", "NotFound")


def _run_captured(args: list[str], cwd: Path, env: dict | None = None) -> tuple[int, str]:
    """`tofu <args>`, printed as it runs (it is the build log) and kept, so its errors can be read."""
    print(f"+ tofu {' '.join(args)}", flush=True)
    proc = subprocess.Popen(["tofu", *args], cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace")
    kept: list[str] = []
    for line in proc.stdout:
        print(line, end="", flush=True)
        kept.append(line)
        if len(kept) > 4000:
            del kept[:1000]
    return proc.wait(), "".join(kept)


_UNREADABLE_ITEM = re.compile(r"Error: reading DynamoDB Table Item[\s\S]{0,800}?does not match the schema"
                              r"[\s\S]{0,400}?with (aws_dynamodb_table_item\.[^,\s]+),")


def unreadable_items(output: str) -> list[str]:
    """Table items OpenTofu cannot even read, because the key it holds does not match the table's key
    schema. Such an item was never written — the apply that created it failed the same way — yet it
    sits in state and fails every destroy's refresh, so the sandbox could never be torn down (seen
    2026-11-20: a module wrote its registry row with a range key the registry table does not have)."""
    plain = re.sub(r"\x1b\[[0-9;]*m", "", output or "").replace("│", " ")
    return sorted(set(_UNREADABLE_ITEM.findall(plain)))


def _destroy_tofu(tofu_dir: Path, env: dict | None) -> None:
    from strata.runner.main import _tofu

    args = ["destroy", "-input=false", "-auto-approve"]
    code, out = _run_captured(args, tofu_dir, env)
    if code == 0:
        return
    gone = unreadable_items(out)
    if not gone:
        raise RuntimeError(f"tofu destroy failed (exit {code})")
    for address in gone:
        _say(f"{address} cannot be read (its key does not match the table), so it was never written: "
             "removing it from state, then destroying the rest")
        _tofu(["state", "rm", address], tofu_dir, env=env)
    code, _ = _run_captured(args, tofu_dir, env)
    if code != 0:
        raise RuntimeError(f"tofu destroy failed (exit {code})")


def destroy(session, cfg: dict, row: dict) -> None:
    from strata.runner.main import _scoped_deploy_env

    sandbox_id = row["sandbox_id"]
    workroot = Path(tempfile.mkdtemp(prefix="strataci-sbx-"))
    try:
        sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.DESTROYING)
        m, tofu_dir, _ = _prepare(session, cfg, row["bundle_s3"], row.get("sha256"), workroot, sandbox_id)
        if m.state_key != row.get("state_key"):
            raise RuntimeError("the bundle's state key no longer matches the recorded one; nothing was destroyed")
        _sandbox_vars(tofu_dir, cfg, row.get("owner") or m.sandbox["owner"], int(row.get("expires_at") or 0))
        if not _state_exists(session, cfg["bucket"], m.state_key):
            # Never applied (its install failed before OpenTofu wrote any state — e.g. a refused session
            # policy): nothing exists to destroy. Running tofu would only fail the same way, and the
            # sandbox would hold its owner's slot until someone cleaned the registry by hand.
            sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.DESTROYED, note="never deployed: no state",
                           destroyed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), record_ttl=int(time.time()) + 30 * 86400)
            _say(f"sandbox {sandbox_id} had no state (never deployed): recorded as destroyed")
            return
        deploy_env = _scoped_deploy_env(session, m, cfg["region"], cfg["bucket"], cfg["locks"])
        _init(tofu_dir, cfg, m.state_key, deploy_env, session)
        _destroy_tofu(tofu_dir, deploy_env)
        # Keep the row for a while (DynamoDB TTL removes it), so the history stays visible.
        sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.DESTROYED,
                       destroyed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), record_ttl=int(time.time()) + 30 * 86400)
        _say(f"sandbox {sandbox_id} destroyed")
    finally:
        shutil.rmtree(workroot, ignore_errors=True)


def reap(session, cfg: dict) -> int:
    rows = sandbox.due(sandbox.list_all(session, cfg["table"]))
    _say(f"{len(rows)} expired sandbox(es) to tear down")
    failed = 0
    for row in rows:
        try:
            destroy(session, cfg, row)
        except Exception as exc:  # noqa: BLE001 - one stuck sandbox must not keep the others alive
            failed += 1
            safe = sensitive.redact_text(str(exc))
            _say(f"could not destroy {row.get('sandbox_id')}: {safe}")
            try:
                sandbox.record(session, cfg["table"], row["sandbox_id"], status=sandbox.FAILED, error=f"reap: {safe}"[:1000])
            except Exception:  # noqa: BLE001
                pass
    return 1 if failed else 0


def run(action: str) -> int:
    pipeline = os.environ.get("STRATA_SANDBOX_PIPELINE") == "1"
    if action not in sandbox.ACTIONS:
        print(f"runner: REFUSING '{action}' on the sandbox pipeline: it runs sandbox actions only", file=sys.stderr, flush=True)
        return 2
    if not pipeline:
        print(f"runner: REFUSING '{action}': sandbox actions run only on the StrataCI sandbox project", file=sys.stderr, flush=True)
        return 2
    cfg = _cfg()
    if not (cfg["bucket"] and cfg["table"]):
        print("runner: the sandbox project is missing STRATA_STATE_BUCKET / STRATA_SANDBOX_TABLE", file=sys.stderr, flush=True)
        return 2
    session = boto3.Session(region_name=cfg["region"])
    try:
        cfg = _authoritative(session, cfg)
    except RuntimeError as exc:
        print(f"runner: REFUSING {action}: {exc}", file=sys.stderr, flush=True)
        return 2
    if action == "sandbox_reap":
        return reap(session, cfg)
    sandbox_id = os.environ.get("STRATA_MODULE") or ""
    job_id = os.environ.get("STRATA_JOB_ID") or None
    from strata import facies as facies_
    if not facies_.is_facies_id(sandbox_id):
        print(f"runner: '{sandbox_id}' is not a sandbox id", file=sys.stderr, flush=True)
        return 2
    _job(session, cfg, job_id, jobs.RUNNING)
    try:
        if action == "sandbox_install":
            install(session, cfg, sandbox_id, job_id)
        else:
            row = sandbox.get(session, cfg["table"], sandbox_id)
            if not row:
                raise RuntimeError(f"no sandbox {sandbox_id} is recorded")
            owner = os.environ.get("STRATA_SANDBOX_OWNER")
            if owner and row.get("owner") != owner:
                raise RuntimeError(f"sandbox {sandbox_id} belongs to '{row.get('owner')}', not '{owner}'")
            destroy(session, cfg, row)
        _job(session, cfg, job_id, jobs.SUCCEEDED, exit_code=0)
        return 0
    except Exception as exc:  # noqa: BLE001
        safe = sensitive.redact_text(str(exc))
        _job(session, cfg, job_id, jobs.FAILED, exit_code=1, error=safe)
        print(f"runner: {action} {sandbox_id} FAILED: {safe}", file=sys.stderr, flush=True)
        return 1
