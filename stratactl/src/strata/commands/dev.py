"""`stratactl dev ...` — StrataBI SDK lifecycle (no StrataHQ contract).

Thin, coherent surface over the shared install path. StrataBI SDK never
contacts StrataHQ: `dev install` fetches the SDK's GitHub release, or the URL or S3
object you name (see commands/platform.run_dev).

    stratactl dev install [--source <url|s3://…|customer_s3>] [--to <version>]
    stratactl dev status
    stratactl dev outputs
    stratactl dev logs <job_id>
    stratactl dev uninstall [--yes]
    stratactl dev configure-local [--out .env]   # write non-secret local config
"""

from __future__ import annotations

import argparse

from strata.aws import session as aws_session
from strata.commands import _common, logs as _logs, platform
from strata.errors import StrataError
from strata.registry import installs

DEV_MODULE = platform.DEV_MODULE  # "stratabi_dev"

# Non-secret STRATABI_* keys that a local `stratabi-dev` runtime needs. Values come
# from the install record's recorded tofu outputs. AWS *secrets* are never written.
_LOCAL_KEYS = [
    "STRATABI_SYSTEM_BUCKET", "STRATABI_DASHBOARD_PREFIX", "STRATABI_MODULE_PREFIX",
    "STRATABI_THEME_PREFIX", "STRATABI_RESULT_PREFIX", "STRATABI_ATHENA_OUTPUT",
    "STRATABI_CATALOG_DATABASE",
]


def _record(settings):
    sess = aws_session.make_session(settings)
    return sess, installs.get(sess, settings.customer.install_table, DEV_MODULE)


def run(settings, args) -> int:
    action = getattr(args, "dev_action", None)

    if action == "install":
        return platform.run_dev(settings, args)

    if action == "uninstall":
        return _common.launch(settings, action="uninstall", module_spec=DEV_MODULE,
                              version="installed", cli_source="customer_s3",
                              assume_yes=getattr(args, "yes", False),
                              delete_data=getattr(args, "delete_data", False),
                              leave_modules=getattr(args, "leave_modules", False))

    if action == "demo":
        return _demo(settings, args)

    if action == "logs":
        return _logs.run(settings, args)

    if action in ("status", "outputs"):
        _, rec = _record(settings)
        if not rec or rec.get("status") == installs.REMOVED:
            print("StrataBI SDK is not installed in this account.")
            return 0
        if action == "status":
            print(f"module   : {DEV_MODULE}")
            print(f"version  : {rec.get('version', '-')}")
            print(f"status   : {rec.get('status', '-')}")
            print(f"delivery : {rec.get('delivery', '-')}")
            print(f"last job : {rec.get('last_job', '-')}")
            return 0
        outputs = rec.get("outputs") or {}
        if not outputs:
            print("(no tofu outputs recorded for this install)")
            return 0
        for k in sorted(outputs):
            print(f"{k} = {outputs[k]}")
        return 0

    if action == "configure-local":
        _, rec = _record(settings)
        if not rec or rec.get("status") == installs.REMOVED:
            raise StrataError("StrataBI SDK is not installed; run `stratactl dev install` first.")
        outputs = rec.get("outputs") or {}

        def _val(v):
            # `tofu output -json` wraps each output as {"value":..,"type":..,"sensitive":..};
            # the runner stores it verbatim. Unwrap to the bare value.
            return v.get("value") if isinstance(v, dict) else v

        # Write both AWS_REGION and AWS_DEFAULT_REGION: older botocore (e.g. the one in
        # some conda envs) only resolves a client's region from AWS_DEFAULT_REGION, so
        # AWS_REGION alone passes `--check` but the app still raises NoRegionError.
        lines = [f"AWS_REGION={settings.region}", f"AWS_DEFAULT_REGION={settings.region}"]
        if settings.profile:
            lines.append(f"AWS_PROFILE={settings.profile}")
        # The data-plane tofu emits a ready-made STRATABI_* block as `env_file_preview`
        # (non-secret: bucket/prefixes/ARNs/table names). Prefer it — it is the canonical,
        # complete set the runtime needs. Fall back to mapping the individual _LOCAL_KEYS
        # for older bundles that don't publish the preview.
        preview = str(_val(outputs.get("env_file_preview")) or "").strip()
        if preview:
            lines.append(preview)
        else:
            for k in _LOCAL_KEYS:
                if k in outputs:
                    lines.append(f"{k}={_val(outputs[k])}")
        # ASCII-only header: this file is sourced by shells and read in PowerShell 5.1,
        # which renders a UTF-8 em dash as mojibake (e.g. "â€”"). Keep it to plain ASCII.
        body = "# StrataBI SDK - non-secret local config (written by `stratactl dev " \
               "configure-local`).\n# AWS credentials are NOT written here; use your " \
               "profile / provider chain.\n" + "\n".join(lines) + "\n"
        out = getattr(args, "out", None) or ".env"
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(body)
        n = sum(1 for ln in body.splitlines() if "=" in ln and not ln.lstrip().startswith("#"))
        print(f"wrote {n} settings to {out} (no secrets).")
        return 0

    raise StrataError(f"unknown dev action: {action}")


def _demo(settings, args) -> int:
    """ForgeWorks AWS demo lifecycle. Delegates to the `stratabi` CLI (the StrataBI
    SDK, which owns the demo logic) so StrataCTL does not import the SGCL-licensed
    StrataBI SDK."""
    import shutil
    import subprocess
    if not shutil.which("stratabi"):
        raise StrataError(
            "ForgeWorks demo requires the StrataBI SDK. Install it:\n"
            "    pipx install stratabi\n"
            "then: stratactl dev demo install")
    sub = {"install": "install", "remove": "remove", "status": "status"}[args.demo_action]
    cmd = ["stratabi", "demo", "aws", sub]
    if getattr(args, "profile", None) or settings.profile:
        cmd += ["--profile", args.profile or settings.profile]
    region = getattr(args, "region", None) or settings.region
    if region:
        cmd += ["--region", region]
    if getattr(args, "yes", False):
        cmd += ["--yes"]
    return subprocess.run(cmd).returncode


def add_parser(sub: "argparse._SubParsersAction") -> None:
    dev = sub.add_parser("dev", help="StrataBI SDK lifecycle (no StrataHQ contract).")
    dsub = dev.add_subparsers(dest="dev_action", required=True)

    demo = dsub.add_parser("demo", help="ForgeWorks AWS demo (Athena) lifecycle.")
    demo_sub = demo.add_subparsers(dest="demo_action", required=True)
    for _act in ("install", "remove", "status"):
        _dp = demo_sub.add_parser(_act)
        # SUPPRESS so an omitted local flag doesn't clobber a hoisted global
        # --profile/--region (see cli._hoist_global_flags).
        _dp.add_argument("--profile", default=argparse.SUPPRESS)
        _dp.add_argument("--region", default=argparse.SUPPRESS)
        _dp.add_argument("--yes", action="store_true")

    di = dsub.add_parser("install", help="Deploy the Dev data plane (HQ-free).")
    di.add_argument("--to", dest="version", default="latest")
    di.add_argument("--source", default=argparse.SUPPRESS,      # so `stratactl --source customer_s3 dev install` holds
                    help="Where the bundle comes from. Default: the SDK's GitHub release. Or an https:// URL, an "
                         "s3:// URI, or 'customer_s3' (your StrataCI bucket).")
    di.add_argument("--yes", action="store_true")
    di.add_argument("--reconfigure", action="store_true",
                    help="Take the settings strata.yaml sets; stored settings it does not set stay. Shows a changed "
                         "network and asks first.")
    di.add_argument("--allow-replace", dest="allow_replace", action="store_true",
                    help="Let the plan destroy/replace protected infrastructure (tables, the bucket...).")

    dsub.add_parser("status", help="Show the installed Dev module status.")
    dsub.add_parser("outputs", help="Print recorded tofu outputs for the Dev install.")

    dl = dsub.add_parser("logs", help="Show/tail logs for a Dev job.")
    dl.add_argument("job_id")

    du = dsub.add_parser("uninstall", help="Remove the StrataBI SDK's data plane.")
    _common.add_uninstall_flags(du)

    dc = dsub.add_parser("configure-local",
                         help="Write non-secret local config (.env) for the stratabi-dev app.")
    dc.add_argument("--out", default=".env", help="Output path (default: .env).")
