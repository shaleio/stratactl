"""`stratactl bootstrap` — stand StrataCI up inside a customer's AWS account.

This is the one command that runs OpenTofu *locally* (everything else runs in the
ephemeral CodeBuild runner). It:

  1. validates AWS credentials and shows account / profile / region;
  2. validates that OpenTofu (or Terraform) is available;
  3. extracts the version-matched, packaged bootstrap infra into a stable per-
     account working directory (platform-appropriate paths via platformdirs);
  4. runs `tofu init` + `tofu plan`;
  5. requires explicit confirmation (or --yes) before `tofu apply`.

SAFETY: by default this command is a DRY RUN — it validates and prints the plan it
*would* run and stops. It only shells out to tofu when --run is passed, and only
applies when --run AND (--yes or an interactive "yes"). It never applies silently.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

from strata import bootstrap as _bootstrap_pkg
from strata.aws import session as aws_session
from strata.errors import StrataError

try:
    from platformdirs import user_state_dir
except Exception:  # pragma: no cover - platformdirs is a declared dependency
    user_state_dir = None  # type: ignore


def _tofu_bin() -> str | None:
    for exe in ("tofu", "terraform"):
        if shutil.which(exe):
            return exe
    return None


def _tofu_env(settings) -> dict:
    """Environment for the tofu subprocess so it targets the SAME account the CLI
    validated. The CLI's --profile only drives boto3; tofu reads AWS creds from its
    own environment, so without this it silently falls back to the default provider
    chain — deploying StrataCI into the wrong account while the CLI prints the right
    one. When a profile is given we also drop any static keys inherited from the
    environment, since those take precedence over AWS_PROFILE."""
    env = dict(os.environ)
    if settings.profile:
        env["AWS_PROFILE"] = settings.profile
        for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
            env.pop(k, None)
    if settings.region:
        env["AWS_REGION"] = settings.region
        env["AWS_DEFAULT_REGION"] = settings.region
    return env


def _working_dir(account: str, region: str) -> Path:
    base = (Path(user_state_dir("stratactl")) if user_state_dir
            else Path.home() / ".local" / "state" / "stratactl")
    return base / "bootstrap" / f"{account}-{region}"


def _extract_infra(dest: Path) -> list[str]:
    """Copy the packaged, immutable bootstrap infra into the working dir: the root files and the
    local modules it calls (modules/, e.g. the sandbox policies)."""
    dest.mkdir(parents=True, exist_ok=True)
    root = _bootstrap_pkg.bootstrap_infra_root()
    written = []

    def copy(src, out: Path, rel: str) -> None:
        for p in src.iterdir():
            if p.is_file():
                out.mkdir(parents=True, exist_ok=True)
                (out / p.name).write_bytes(p.read_bytes())
                written.append(f"{rel}{p.name}")
            elif p.is_dir() and p.name != "__pycache__":
                copy(p, out / p.name, f"{rel}{p.name}/")

    for p in root.iterdir():
        if p.is_file():
            (dest / p.name).write_bytes(p.read_bytes())
            written.append(p.name)
        elif p.is_dir() and p.name == "modules":
            copy(p, dest / "modules", "modules/")
    return sorted(written)


def run(settings, args) -> int:
    # 1) Credentials + identity.
    sess = aws_session.make_session(settings)
    try:
        ident = sess.client("sts").get_caller_identity()
    except Exception as exc:  # noqa: BLE001
        raise StrataError(
            f"could not validate AWS credentials: {exc}\n"
            "  fix: configure an AWS profile (--profile) or export credentials."
        ) from exc
    account = ident["Account"]
    region = settings.region
    print("StrataCI bootstrap")
    print(f"  account : {account}")
    print(f"  arn     : {ident.get('Arn', '?')}")
    print(f"  profile : {settings.profile or '(default provider chain)'}")
    print(f"  region  : {region}")

    # 2) OpenTofu / Terraform availability.
    tofu = _tofu_bin()
    print(f"  tofu    : {tofu or 'NOT FOUND — install OpenTofu 1.6+ or Terraform 1.6+'}")

    # 3) Extract version-matched infra into a stable working dir.
    wd = _working_dir(account, region)
    written = _extract_infra(wd)
    (wd / _OVERRIDE_FILE).unlink(missing_ok=True)   # an earlier version left it here, with the protection off
    print(f"  workdir : {wd}")
    print(f"  infra   : {', '.join(written)}")

    if getattr(args, "destroy", False):
        return _destroy(settings, sess, account, region, tofu, wd,
                        leave_modules=getattr(args, "leave_modules", False))

    # 4/5) Plan / apply — gated. Default is a dry run.
    if not getattr(args, "run", False):
        print("\nDry run (default). Nothing was applied. To proceed:")
        print(f"  stratactl bootstrap --profile {settings.profile or '<profile>'} "
              f"--region {region} --run           # init + plan")
        print(f"  stratactl bootstrap --profile {settings.profile or '<profile>'} "
              f"--region {region} --run --yes     # init + plan + apply")
        return 0

    if not tofu:
        raise StrataError("OpenTofu/Terraform not found on PATH; cannot --run.")

    tenv = _tofu_env(settings)
    subprocess.run([tofu, "init", "-input=false"], cwd=wd, check=True, env=tenv)
    subprocess.run([tofu, "plan", "-input=false", "-out=tfplan"], cwd=wd, check=True, env=tenv)

    if not getattr(args, "yes", False):
        resp = input("\nApply this StrataCI bootstrap plan? [y/N] ").strip().lower()
        if resp not in ("y", "yes"):
            print("aborted — plan saved, nothing applied.")
            return 0

    subprocess.run([tofu, "apply", "-input=false", "tfplan"], cwd=wd, check=True, env=tenv)

    # Durability: StrataCI is applied with LOCAL state (you can't sit an S3 backend in
    # the very bucket you're about to destroy). Copy the state into the created bucket so
    # any machine can pull it back for `stratactl bootstrap destroy` later — even if this
    # local workdir is gone. Non-fatal: local state still works if this fails.
    try:
        bucket = subprocess.check_output(
            [tofu, "output", "-raw", "bucket"], cwd=wd, env=tenv, text=True).strip()
        state_file = wd / "terraform.tfstate"
        if bucket and state_file.is_file():
            sess.client("s3").put_object(
                Bucket=bucket, Key="bootstrap/terraform.tfstate",
                Body=state_file.read_bytes(), ContentType="application/json")
            print(f"  bootstrap state backed up → s3://{bucket}/bootstrap/terraform.tfstate")
    except Exception as exc:  # noqa: BLE001
        print(f"  (warning: could not back up bootstrap state to S3: {exc})")

    print("\nStrataCI bootstrap applied. Next:\n"
          "  StrataBI Platform (licensed):  stratactl init, then stratactl install-stratabi\n"
          "  StrataBI SDK (free):           stratactl dev install")
    # NOTE (follow-up): upload the installed CLI/runner wheel to the created bucket
    # and validate the CodeBuild runner. Tracked in PUBLISH_READINESS.md.
    return 0


_OWN_STATE = "bootstrap/terraform.tfstate"
_OVERRIDE_FILE = "zz_destroy_override.tf"
_DESTROY_OVERRIDE = '''\
# Teardown-only override (see stratactl bootstrap --destroy). Disables prevent_destroy on the
# protected resources. Affects only this local teardown workdir; the packaged source infra keeps
# its safety. The bucket is emptied by the command itself: a destroy goes by the force_destroy
# recorded in the state, so setting it here would have no effect.
resource "aws_s3_bucket" "strataci" {
  lifecycle { prevent_destroy = false }
}
resource "aws_dynamodb_table" "install_registry" {
  lifecycle { prevent_destroy = false }
}
resource "aws_dynamodb_table" "jobs" {
  lifecycle { prevent_destroy = false }
}
resource "aws_dynamodb_table" "tf_locks" {
  lifecycle { prevent_destroy = false }
}
'''


def _quiet(cmd: list[str], wd: Path, env: dict, what: str) -> str:
    """Run a tofu command whose output matters only when it fails."""
    out = subprocess.run(cmd, cwd=wd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         encoding="utf-8", errors="replace")
    if out.returncode != 0:
        raise StrataError(f"{what} failed; nothing was removed.\n{(out.stderr or out.stdout).strip()[-3000:]}")
    return out.stdout


def _planned(plan: dict, rtype: str, name: str) -> str | None:
    """The real name of a resource the destroy plan would delete, or None when it is already gone."""
    for rc in plan.get("resource_changes") or []:
        change = rc.get("change") or {}
        if rc.get("type") == rtype and rc.get("name") == name and "delete" in (change.get("actions") or []):
            return (change.get("before") or {}).get("bucket" if rtype == "aws_s3_bucket" else "name")
    return None


def _still_deployed(sess, plan: dict, bucket: str | None) -> list[str]:
    """What StrataCI still manages: the modules and sandboxes on record, and anything else whose state in its
    bucket lists resources (an install that failed half way is on no record) or is in use right now. Nothing
    could uninstall these once the bucket is gone."""
    from strata import sandbox
    from strata.registry import installs
    left, known = [], {_OWN_STATE}
    table = _planned(plan, "aws_dynamodb_table", "install_registry")
    for r in installs.list_all(sess, table) if table else []:
        if r.get("status") in installs.LIVE:
            left.append(str(r["module_id"]))
            known.add(str(r.get("state_key")))
    table = _planned(plan, "aws_dynamodb_table", "sandbox")
    for r in sandbox.list_all(sess, table) if table else []:
        if r.get("status") in sandbox.LIVE | {sandbox.LEGACY}:
            left.append(f"sandbox {r['sandbox_id']}")
            known.add(str(r.get("state_key")))
    if bucket:
        s3 = sess.client("s3")
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            for o in page.get("Contents") or []:
                if not o["Key"].endswith(".tfstate") or o["Key"] in known:
                    continue
                state = json.loads(s3.get_object(Bucket=bucket, Key=o["Key"])["Body"].read() or b"{}")
                if any(r.get("mode") == "managed" and r.get("instances") for r in state.get("resources") or []):
                    left.append(f"an unfinished install ({o['Key']})")
    table = _planned(plan, "aws_dynamodb_table", "tf_locks")
    if table:   # a lock held by a running job has an Info attribute; the other rows are checksums
        for page in sess.client("dynamodb").get_paginator("scan").paginate(
                TableName=table, FilterExpression="attribute_exists(Info)"):
            left += [f"a job that is running ({i['LockID']['S']})" for i in page.get("Items") or []]
    return sorted(left)


def _destroy(settings, sess, account, region, tofu, wd, *, leave_modules: bool = False) -> int:
    """Tear StrataCI down. Pull the durable state from S3 into the local workdir, plan the removal, refuse
    while anything StrataCI manages is still there, then empty its bucket and apply that plan LOCALLY (the
    state is local by then, so the bucket that held it can go)."""
    from strata.runner.teardown import empty_bucket

    if not tofu:
        raise StrataError("OpenTofu/Terraform not found on PATH; cannot destroy.")
    bucket = settings.resolved_bucket(account)   # strataci-<account>-<region>
    state_file = wd / "terraform.tfstate"

    # Pull the state `bootstrap` uploaded after install (durable, machine-independent).
    try:
        obj = sess.client("s3").get_object(Bucket=bucket, Key=_OWN_STATE)
        state_file.write_bytes(obj["Body"].read())
        print(f"  pulled state ← s3://{bucket}/{_OWN_STATE}")
    except Exception as exc:  # noqa: BLE001
        # Only a copy that is not there makes the local one the latest; one that could not be read does not.
        code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
        if code not in ("NoSuchKey", "NoSuchBucket", "404"):
            raise StrataError(f"could not read StrataCI's state (s3://{bucket}/{_OWN_STATE}): {exc}\n"
                              "Nothing was removed.") from exc
        if not state_file.is_file():
            raise StrataError(
                f"no StrataCI state found (s3://{bucket}/bootstrap/terraform.tfstate, "
                f"nor a local copy in {wd}). Can't destroy from state — remove the "
                "resources by hand, or re-run bootstrap first to regenerate state."
            ) from None
        print("  (S3 state copy not found; using the local workdir state)")

    (wd / _OVERRIDE_FILE).write_text(_DESTROY_OVERRIDE, encoding="utf-8")
    try:
        tenv = _tofu_env(settings)
        print("  planning the removal…")
        _quiet([tofu, "init", "-input=false", "-no-color"], wd, tenv, "tofu init")
        _quiet([tofu, "plan", "-destroy", "-input=false", "-no-color", "-out=destroy.tfplan"], wd, tenv,
               "planning the removal")
        plan = json.loads(_quiet([tofu, "show", "-json", "destroy.tfplan"], wd, tenv, "reading the plan"))

        planned = _planned(plan, "aws_s3_bucket", "strataci")
        if planned and planned != bucket:
            raise StrataError(f"the state in s3://{bucket} is of another bucket, {planned}. Nothing was removed. Check "
                              "the bucket in your StrataCTL config.")
        left = _still_deployed(sess, plan, planned)
        if left and not leave_modules:
            raise StrataError(
                f"StrataCI still manages {', '.join(left)}. Nothing was removed. Its bucket holds the state of "
                "what it installed, so these could not be uninstalled afterwards. Uninstall them first "
                "(`stratactl list`, `stratactl uninstall <module>`); finish an unfinished install first, by running it "
                "again.\n"
                "Add --leave-modules only if they are to stay behind, to be removed by hand.")

        print(f"\n‼  This DESTROYS StrataCI in account {account} ({region}), for good: "
              f"{f'the {planned} bucket with every bundle, setting and state file in it, ' if planned else ''}"
              "its DynamoDB tables, the CodeBuild runner, and IAM roles.")
        if left:
            print(f"   Staying behind, with nothing to uninstall them: {', '.join(left)}.")
        try:
            typed = input("   Type the account id to confirm: ").strip()
        except EOFError:
            typed = ""
        if typed != account:
            print("   mismatch — aborted. Nothing was removed.")
            return 1

        if planned:
            print(f"  emptied {planned}: {empty_bucket(sess.client('s3'), planned, lambda s: print('  ' + s))} "
                  "file versions deleted")
        done = subprocess.run([tofu, "apply", "-input=false", "destroy.tfplan"], cwd=wd, env=tenv)
        if done.returncode != 0:
            raise StrataError(
                "StrataCI was removed only in part: OpenTofu's error is above. Run the same command again on this "
                f"machine, where the state is kept ({wd}).")
    finally:
        for name in (_OVERRIDE_FILE, "destroy.tfplan"):
            (wd / name).unlink(missing_ok=True)
    print("\nStrataCI destroyed. The account is clean (aside from anything outside StrataBI).")
    return 0


def add_parser(sub: "argparse._SubParsersAction") -> None:
    sp = sub.add_parser("bootstrap", help="Stand StrataCI up inside a customer AWS account.")
    sp.add_argument("--run", action="store_true",
                    help="Actually run tofu init+plan (default: dry run).")
    sp.add_argument("--yes", action="store_true",
                    help="With --run, apply without an interactive confirmation.")
    sp.add_argument("--destroy", action="store_true",
                    help="Remove StrataCI. Refuses while anything it installed is still there.")
    sp.add_argument("--leave-modules", dest="leave_modules", action="store_true",
                    help="With --destroy: go ahead although installed modules would be left with nothing to uninstall them.")
