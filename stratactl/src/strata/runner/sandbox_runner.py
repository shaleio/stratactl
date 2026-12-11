"""The sandbox pipeline (strata.sandbox): sandbox_install, sandbox_destroy, sandbox_reap.

Runs only on the `<prefix>-sandbox` CodeBuild project, which sets STRATA_SANDBOX_PIPELINE=1 and
runs nothing else; the ordinary runner refuses sandbox actions. A sandbox is developer code, so on
top of the ordinary checks (the bundle's hash, the manifest, the plan guard, the Facies guard) the
sandbox guard rails apply (TRUST-MODEL.md):

  1 namespace   the runner injects the sandbox's namespace, IAM path, boundary and tags, and
                refuses a plan that reaches outside them (sandbox_guard);
  3 session     OpenTofu always runs as the sandbox deploy role with a session policy built from
                the manifest (sandbox_session) and session tags naming this one sandbox — never as
                the bare role;
  5 hygiene     no credentials in any file: OpenTofu gets the deploy session in its environment and
                nothing else from the build; the state backend uses that session (its own state key
                only); allow-listed providers, no provisioners; the build's overrides are checked
                against the allow-list; sandbox/config.json is read, never written.

A bundle from before the guard rails is refused (install) or left to an administrator (destroy).

Job spec (environment, set by the launcher — StrataForge's gateway — or by the hourly schedule;
nothing else may be overridden):
  STRATA_ACTION        sandbox_install | sandbox_destroy | sandbox_reap
  STRATA_MODULE        the sandbox (Facies) id                   (install / destroy)
  STRATA_JOB_ID        the job id the launcher recorded           (optional)
  STRATA_ARTIFACT_S3   s3://<strataci bucket>/sandbox/bundles/<id>/module.zip   (install)
  STRATA_ARTIFACT_SHA256, STRATA_SANDBOX_OWNER, STRATA_SANDBOX_TTL_HOURS        (install)
Project environment (set by the bootstrap): STRATA_SANDBOX_PIPELINE=1, STRATA_SANDBOX_TABLE,
  STRATA_STATE_BUCKET, STRATA_LOCK_TABLE, STRATA_JOBS_TABLE, STRATA_REGION. What the runner trusts
  (deploy role, boundary, platform prefix, limits) comes from sandbox/config.json, which only the
  bootstrap writes.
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
from strata.runner import sandbox_guard as guard
from strata.runner import sandbox_session, sensitive


def _say(msg: str) -> None:
    print(f"runner[sandbox]: {msg}", flush=True)


def _cfg() -> dict:
    env = os.environ.get
    return {"region": env("STRATA_REGION", "us-east-1"), "bucket": env("STRATA_STATE_BUCKET", ""),
            "locks": env("STRATA_LOCK_TABLE", "strataci_tf_locks"), "jobs": env("STRATA_JOBS_TABLE", "strataci_jobs"),
            "table": env("STRATA_SANDBOX_TABLE", ""), "boundary": env("STRATA_SANDBOX_BOUNDARY_ARN", ""),
            "max_ttl": env("STRATA_SANDBOX_MAX_TTL_HOURS", str(sandbox.DEFAULT_MAX_TTL_HOURS))}


def _authoritative(session, cfg: dict) -> dict:
    """What the runner trusts comes from sandbox/config.json, which only the bootstrap writes (the
    runner, the deploy role, every sandbox role and the launcher are denied writing it): the deploy
    role, the boundary, the platform prefix, the limits. A pipeline whose config predates the guard
    rails is refused, with the way to update it."""
    try:
        body = session.client("s3").get_object(Bucket=cfg["bucket"], Key="sandbox/config.json")["Body"].read()
        conf = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"the sandbox pipeline's config (s3://{cfg['bucket']}/sandbox/config.json) is unreadable: {exc}") from None
    build = os.environ.get("CODEBUILD_BUILD_ID", "")   # set by CodeBuild; CODEBUILD_* cannot be overridden
    if build and conf.get("project") and not build.startswith(conf["project"] + ":"):
        raise RuntimeError(f"sandbox actions run only on {conf['project']}, not on this build ({build.split(':')[0]})")
    if int(conf.get("guardrails") or 0) < sandbox.GUARDRAILS:
        raise RuntimeError(
            "this account's StrataCI sandbox pipeline predates the sandbox guard rails (sandbox/config.json has no "
            f"'guardrails' >= {sandbox.GUARDRAILS}). An administrator updates it with this stratactl: `stratactl bootstrap "
            "--run`. Sandboxes deployed before it are then removed as TRUST-MODEL.md (\"Upgrading\") describes. "
            "Nothing was changed.")
    missing = [k for k in ("boundary_arn", "deploy_role_arn", "platform_prefix") if not conf.get(k)]
    if missing:
        raise RuntimeError(f"sandbox/config.json lacks {', '.join(missing)}; re-run `stratactl bootstrap --run`.")
    if str(conf.get("iam_path") or sandbox.IAM_PATH) != sandbox.IAM_PATH:
        raise RuntimeError(f"sandbox/config.json names the IAM path {conf.get('iam_path')}; this runner uses {sandbox.IAM_PATH}.")
    out = dict(cfg)
    out["max_ttl"] = str(conf.get("max_ttl_hours") or sandbox.DEFAULT_MAX_TTL_HOURS)
    out["boundary"] = str(conf["boundary_arn"])
    out["table"] = str(conf.get("table") or cfg["table"])
    out["project"] = str(conf.get("project") or "")
    out["deploy_role_arn"] = str(conf["deploy_role_arn"])
    out["platform_prefix"] = str(conf["platform_prefix"])
    out["iam_path"] = sandbox.IAM_PATH
    out["account_id"] = str(conf.get("account_id") or "")
    out["region"] = str(conf.get("region") or cfg["region"])
    return out


def _partition(cfg: dict) -> str:
    """The AWS partition: the sandbox config's (bootstrap 2026-12-09 and later), else the region's."""
    if cfg.get("partition"):
        return str(cfg["partition"])
    region = str(cfg.get("region") or os.environ.get("AWS_REGION") or "")
    if region.startswith("cn-"):
        return "aws-cn"
    if region.startswith("us-gov-"):
        return "aws-us-gov"
    return "aws"


def _check_build_overrides(session, cfg: dict, action: str) -> None:
    """A sandbox build carries only the job spec: IAM refuses any other StartBuild override from the
    launcher and the reaper's schedule; this catches a build started some other way. Compares the
    build CodeBuild ran with the project's definition."""
    build_id = os.environ.get("CODEBUILD_BUILD_ID", "")
    if not build_id:
        return          # not in CodeBuild (tests, a local run): nothing to compare
    cb = session.client("codebuild")
    try:
        build = cb.batch_get_builds(ids=[build_id])["builds"][0]
        project = cb.batch_get_projects(names=[cfg["project"] or build_id.split(":")[0]])["projects"][0]
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"could not compare this build with its project ({exc}); refusing to run") from None
    allowed = sandbox.SCHEDULE_OVERRIDES if action == "sandbox_reap" else sandbox.LAUNCHER_OVERRIDES
    proj_env = {v["name"]: (v.get("value"), v.get("type", "PLAINTEXT")) for v in (project.get("environment") or {}).get("environmentVariables") or []}
    bad = []
    for v in (build.get("environment") or {}).get("environmentVariables") or []:
        name = v.get("name")
        if name in proj_env:
            if (v.get("value"), v.get("type", "PLAINTEXT")) != proj_env[name]:
                bad.append(name)
        elif name not in allowed:
            bad.append(name)
    for key in ("image", "type", "computeType", "privilegedMode"):
        if (build.get("environment") or {}).get(key) != (project.get("environment") or {}).get(key):
            bad.append(f"environment.{key}")
    if build.get("serviceRole") and project.get("serviceRole") and build["serviceRole"] != project["serviceRole"]:
        bad.append("serviceRole")
    # A buildspec or source override replaces what runs before this check (CodeBuild's install
    # phase): IAM keeps the launcher and the schedule from setting one, and detection reports
    # anyone else who does; refusing here still keeps such a build from deploying.
    for key in ("type", "location", "buildspec"):
        if (build.get("source") or {}).get(key) != (project.get("source") or {}).get(key):
            bad.append(f"source.{key}")
    if build.get("secondarySources") or build.get("secondarySourceVersions"):
        bad.append("secondarySources")
    if bad:
        raise RuntimeError("this sandbox build was started with overrides outside the allow-list ("
                           + ", ".join(sorted(set(bad))) + f"; allowed: {', '.join(allowed)}). Nothing was changed.")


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


def _sandbox_vars(tofu_dir: Path, cfg: dict, owner: str, expires_at: int, ctx: "guard.Context | None" = None) -> None:
    """What the sandbox tells its module, for the variables the module declares: the platform prefix,
    the permissions boundary and IAM path its roles get, who owns it and when it expires (for its
    registry row). Written last, so it wins over the bundle's own defaults."""
    from strata.runner.main import _declared_vars

    declared = _declared_vars(tofu_dir)
    values = {"permissions_boundary": cfg["boundary"] or None, "sandbox_owner": owner, "sandbox_expires_at": expires_at,
              "name_prefix": cfg.get("platform_prefix") or None, "iam_path": cfg.get("iam_path") or None}
    if ctx is not None:
        values.update({"sandbox_id": ctx.sandbox_id, "sandbox_namespace": ctx.namespace})
    kept = {k: v for k, v in values.items() if k in declared and v is not None}
    (tofu_dir / "zzzz-sandbox.auto.tfvars.json").write_text(json.dumps(kept, indent=2), encoding="utf-8")


def _deploy_env(session, cfg: dict, m, ctx: "guard.Context") -> dict:
    """Assume the sandbox deploy role — always with a session policy built from the manifest and the
    sandbox's session tags — and return OpenTofu's whole environment (layer 3, layer 5)."""
    scope = sandbox_session.Scope(sandbox_id=ctx.sandbox_id, namespace=ctx.namespace, platform_prefix=ctx.platform_prefix,
                                  state_bucket=cfg["bucket"], lock_table=cfg["locks"], state_key=m.state_key,
                                  iam_path=ctx.iam_path, partition=_partition(cfg))
    policy, dropped = sandbox_session.build(m, scope)
    text = json.dumps(policy, separators=(",", ":"))
    if len(text) > sandbox_session.SESSION_POLICY_MAX:
        raise RuntimeError(f"the session policy for this sandbox is {len(text)} characters (STS allows "
                           f"{sandbox_session.SESSION_POLICY_MAX}): declare fewer services or actions in required_permissions. "
                           "Nothing was changed.")
    if dropped:
        _say("not granted to a sandbox (the sandbox deploy role has none of these): " + ", ".join(dropped))
    creds = session.client("sts").assume_role(
        RoleArn=cfg["deploy_role_arn"], RoleSessionName=f"sbx-{ctx.sandbox_id}"[:64], DurationSeconds=3600,
        Policy=text, Tags=sandbox.session_tags(ctx.sandbox_id, ctx.namespace))["Credentials"]
    grants = [st["Sid"] for st in policy["Statement"] if st["Sid"] not in ("State", "StateList", "StateLock", "StateKms")]
    _say(f"deploy session for {ctx.sandbox_id}: namespace {ctx.name_prefix}…, "
         + (f"services {', '.join(g for g in grants if g != 'Reads')}" if grants else "nothing beyond its own state (no permissions declared)"))
    return guard.tofu_env(creds, cfg["region"])


def _init(tofu_dir: Path, cfg: dict, state_key: str, env: dict) -> None:
    """The state backend runs with the deploy session in OpenTofu's environment (its own state key and
    lock only, by the session's tags and policy). No credentials are written anywhere: the module's
    code runs in this folder and could read any file in it."""
    from strata.runner.main import _tofu

    args = ["init", "-input=false", f"-backend-config=bucket={cfg['bucket']}", f"-backend-config=key={state_key}",
            f"-backend-config=region={cfg['region']}", f"-backend-config=dynamodb_table={cfg['locks']}",
            "-backend-config=encrypt=true", "-backend-config=workspace_key_prefix=sandbox/workspaces"]
    _tofu(args, tofu_dir, env=env)


def _guard_namespace(tofu_dir: Path, env: dict, ctx: "guard.Context") -> None:
    out = subprocess.run(["tofu", "show", "-json", "plan.bin"], cwd=str(tofu_dir), env=env, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"sandbox guard: tofu show -json failed (exit {out.returncode})")
    guard.check_plan(json.loads(out.stdout), ctx)
    _say(f"sandbox guard: every planned change is in the namespace {ctx.name_prefix}…, under {ctx.iam_path}, tagged")


def _check_applied_registry(tofu_dir: Path, env: dict, ctx: "guard.Context", deploy_env: dict) -> None:
    """After apply: the module-registry row the sandbox wrote names only its own functions (often
    unknown when planning). A row that does not is deleted at once, and the job fails."""
    out = subprocess.run(["tofu", "show", "-json"], cwd=str(tofu_dir), env=env, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"sandbox guard: tofu show -json (state) failed (exit {out.returncode})")
    problems = []
    for address, vals in guard.state_registry_items(json.loads(out.stdout or "{}")):
        found = guard.registry_problems(str(vals.get("item") or ""), ctx)
        if found:
            problems.append(f"{address}: " + "; ".join(found))
            try:
                import boto3

                ddb = boto3.Session(aws_access_key_id=deploy_env["AWS_ACCESS_KEY_ID"], aws_secret_access_key=deploy_env["AWS_SECRET_ACCESS_KEY"],
                                    aws_session_token=deploy_env["AWS_SESSION_TOKEN"], region_name=deploy_env["AWS_REGION"]).client("dynamodb")
                key_attr = str(vals.get("hash_key") or "module_id")
                ddb.delete_item(TableName=str(vals["table_name"]), Key={key_attr: json.loads(vals["item"])[key_attr]})
            except Exception as exc:  # noqa: BLE001
                problems.append(f"(could not delete that row: {exc})")
    if problems:
        raise RuntimeError("sandbox guard: the module registry row reaches outside the sandbox, so StrataBI would call "
                           "functions that are not the sandbox's. The row was removed:\n  " + "\n  ".join(problems))


def install(session, cfg: dict, sandbox_id: str, job_id: str | None) -> int:
    from strata.runner.main import _guard_facies, _guard_plan, _tofu

    artifact = os.environ.get("STRATA_ARTIFACT_S3") or ""
    if artifact != f"s3://{cfg['bucket']}/{sandbox.bundle_key(sandbox_id)}":
        raise RuntimeError(f"a sandbox bundle must come from s3://{cfg['bucket']}/{sandbox.bundle_key(sandbox_id)}")
    workroot = Path(tempfile.mkdtemp(prefix="strataci-sbx-"))
    try:
        m, tofu_dir, digest = _prepare(session, cfg, artifact, os.environ.get("STRATA_ARTIFACT_SHA256"), workroot, sandbox_id)
        ttl = sandbox.check_job(m.sandbox, owner=os.environ.get("STRATA_SANDBOX_OWNER"),
                                ttl_hours=os.environ.get("STRATA_SANDBOX_TTL_HOURS"), max_ttl_hours=cfg["max_ttl"])
        ctx = guard.context(cfg, m, m.sandbox["owner"])          # a pre-guard-rails bundle stops here
        guard.check_bundle(tofu_dir)
        existing = sandbox.get(session, cfg["table"], sandbox_id) or {}
        if existing and existing.get("owner") not in (None, "", m.sandbox["owner"]):
            raise RuntimeError(f"sandbox {sandbox_id} belongs to '{existing.get('owner')}'")
        exp = sandbox.expires_at(ttl)
        sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.DEPLOYING, owner=m.sandbox["owner"],
                       origin_module_id=m.facies["origin_module_id"], root_origin_module_id=m.facies["root_origin_module_id"],
                       version=m.version, state_key=m.state_key, bundle_s3=artifact, sha256=digest, job_id=job_id,
                       namespace=ctx.namespace,
                       created_at=existing.get("created_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                       expires_at=exp, ttl_hours=str(ttl), error="")
        _sandbox_vars(tofu_dir, cfg, m.sandbox["owner"], exp, ctx)
        for note in guard.inject(tofu_dir, ctx):
            _say(f"sandbox guard: {note}")
        deploy_env = _deploy_env(session, cfg, m, ctx)
        _init(tofu_dir, cfg, m.state_key, deploy_env)
        guard.check_providers(tofu_dir)
        _tofu(["plan", "-input=false", "-out=plan.bin"], tofu_dir, env=deploy_env)
        _guard_plan(tofu_dir, deploy_env)
        _guard_facies(tofu_dir, deploy_env, m.facies)
        _guard_namespace(tofu_dir, deploy_env, ctx)
        _tofu(["apply", "-input=false", "-auto-approve", "plan.bin"], tofu_dir, env=deploy_env)
        _check_applied_registry(tofu_dir, deploy_env, ctx, deploy_env)
        outputs = json.loads(subprocess.check_output(["tofu", "output", "-json"], cwd=str(tofu_dir), env=deploy_env) or b"{}")
        sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.READY,
                       outputs=sensitive.redact_outputs(outputs), ready_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        _say(f"sandbox {sandbox_id} READY for {m.sandbox['owner']} until {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(exp))}")
        return 0
    except Exception as exc:  # noqa: BLE001
        safe = sensitive.redact_text(str(exc))
        # Whatever was created stays recorded: the reaper (or sandbox_destroy) removes it at expiry.
        # A bundle from before the guard rails never deployed anything here.
        try:
            if isinstance(exc, guard.LegacySandbox) and not sandbox.get(session, cfg["table"], sandbox_id):
                pass
            else:
                sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.FAILED, error=safe[:1000])
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(safe) from None
    finally:
        shutil.rmtree(workroot, ignore_errors=True)


def _state_exists(session, bucket: str, key: str) -> bool:
    """Whether OpenTofu ever wrote state for this sandbox. The runner may list the sandbox prefix but
    not read any sandbox's state (each deploy session reads its own), so it lists the key. Only a
    definite "not there" says no: any other answer (access, throttling) keeps the normal destroy path."""
    try:
        resp = session.client("s3").list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
        return any(o.get("Key") == key for o in resp.get("Contents") or [])
    except Exception:  # noqa: BLE001
        return True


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
    sandbox_id = row["sandbox_id"]
    workroot = Path(tempfile.mkdtemp(prefix="strataci-sbx-"))
    try:
        sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.DESTROYING)
        m, tofu_dir, _ = _prepare(session, cfg, row["bundle_s3"], row.get("sha256"), workroot, sandbox_id)
        if m.state_key != row.get("state_key"):
            raise RuntimeError("the bundle's state key no longer matches the recorded one; nothing was destroyed")
        owner = row.get("owner") or m.sandbox["owner"]
        if not _state_exists(session, cfg["bucket"], m.state_key):
            # Never applied (its install failed before OpenTofu wrote any state — e.g. a refused session
            # policy): nothing exists to destroy. Running tofu would only fail the same way, and the
            # sandbox would hold its owner's slot until someone cleaned the registry by hand.
            sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.DESTROYED, note="never deployed: no state",
                           destroyed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), record_ttl=int(time.time()) + 30 * 86400)
            _say(f"sandbox {sandbox_id} had no state (never deployed): recorded as destroyed")
            return
        ns = str((m.facies or {}).get("registry_module_id") or "")
        if not sandbox.is_guarded_namespace(ns):
            raise guard.LegacySandbox(sandbox.legacy_message(sandbox_id, ns, cfg["platform_prefix"], destroying=True))
        ctx = guard.context(cfg, m, owner)
        guard.check_bundle(tofu_dir)
        _sandbox_vars(tofu_dir, cfg, owner, int(row.get("expires_at") or 0), ctx)
        guard.inject(tofu_dir, ctx)
        deploy_env = _deploy_env(session, cfg, m, ctx)
        _init(tofu_dir, cfg, m.state_key, deploy_env)
        guard.check_providers(tofu_dir)
        _destroy_tofu(tofu_dir, deploy_env)
        # Keep the row for a while (DynamoDB TTL removes it), so the history stays visible.
        sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.DESTROYED,
                       destroyed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), record_ttl=int(time.time()) + 30 * 86400)
        _say(f"sandbox {sandbox_id} destroyed")
    except guard.LegacySandbox as exc:
        sandbox.record(session, cfg["table"], sandbox_id, status=sandbox.LEGACY, error=str(exc)[:1000])
        raise
    finally:
        shutil.rmtree(workroot, ignore_errors=True)


def reap(session, cfg: dict) -> int:
    rows = sandbox.due(sandbox.list_all(session, cfg["table"]))
    _say(f"{len(rows)} expired sandbox(es) to tear down")
    failed = 0
    for row in rows:
        try:
            destroy(session, cfg, row)
        except guard.LegacySandbox:
            # Recorded as legacy (the reaper no longer picks it up): an administrator removes it.
            _say(f"{row.get('sandbox_id')} predates the sandbox guard rails and is outside the namespace: left for an "
                 "administrator to remove (TRUST-MODEL.md, \"Upgrading\")")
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
        _check_build_overrides(session, cfg, action)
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
