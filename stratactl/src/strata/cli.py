"""StrataCTL entry point. `stratactl <command> ...`

Resolves configuration once (strata.config.provider) and dispatches to the
command modules. No tofu runs locally on the normal path — the work happens in
the ephemeral CodeBuild runner inside the target account.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from strata import __version__
from strata.config.provider import load_settings
from strata.errors import StrataError


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="stratactl", description="StrataBI module installer/orchestrator.")
    p.add_argument("--version", action="version", version=f"stratactl {__version__}")

    # Global overrides (highest-precedence config layer).
    p.add_argument("--profile", help="AWS profile for the target account.")
    p.add_argument("--region", help="Target-account AWS region.")
    p.add_argument("--source", choices=["stratahq", "customer_s3"], help="Artifact source.")
    p.add_argument("--hq-endpoint", dest="hq_endpoint", help="Override StrataHQ entitlement endpoint.")
    p.add_argument("--hq-bucket", dest="hq_bucket", help="Override StrataHQ artifact bucket.")
    p.add_argument("--hq-token", dest="hq_token", help="StrataHQ license token.")

    sub = p.add_subparsers(dest="command", required=True)

    # Bootstrap StrataCI into the customer account, and the StrataBI SDK
    # lifecycle group. Imported lazily-safe: these only build argparse here.
    from strata.commands import bootstrap as _bootstrap, dev as _dev
    _bootstrap.add_parser(sub)
    _dev.add_parser(sub)

    sp = sub.add_parser("install", help="Install a module.")
    sp.add_argument("module", help="Module id (or 'source/module', an s3:// URI, or a path to a module you built: a directory or .zip).")
    sp.add_argument("--env", default="dev", help="Target environment label (maps to profile/conventions).")
    sp.add_argument("--to", dest="version", default="latest", help="Module version (default: latest).")
    sp.add_argument("--yes", action="store_true", help="Skip confirmation; auto-approve apply.")
    sp.add_argument("--reconfigure", action="store_true",
                    help="Take the settings strata.yaml sets; stored settings it does not set stay. Shows a changed "
                         "network and asks first.")
    sp.add_argument("--allow-replace", dest="allow_replace", action="store_true",
                    help="Let the plan destroy/replace protected infrastructure (VPC-bound SGs, ALB, ECS, tables...).")

    sp = sub.add_parser("update", help="Update a module to a new version (reuses the stored config).")
    sp.add_argument("module")
    sp.add_argument("--env", default="dev")
    sp.add_argument("--to", dest="version", default="latest")
    sp.add_argument("--yes", action="store_true")
    sp.add_argument("--reconfigure", action="store_true",
                    help="Take the settings strata.yaml sets; stored settings it does not set stay. Shows a changed "
                         "network and asks first.")
    sp.add_argument("--allow-replace", dest="allow_replace", action="store_true",
                    help="Let the plan destroy/replace protected infrastructure (VPC-bound SGs, ALB, ECS, tables...).")

    sp = sub.add_parser("uninstall", help="Uninstall a module. Stops, with a list, before it would delete data.")
    sp.add_argument("module")
    sp.add_argument("--env", default="dev")
    from strata.commands._common import add_uninstall_flags
    add_uninstall_flags(sp)

    sp = sub.add_parser("install-stratabi", help="Install the StrataBI Platform (licensed).")
    sp.add_argument("--env", default="dev")
    sp.add_argument("--to", dest="version", default="latest")
    sp.add_argument("--yes", action="store_true")
    sp.add_argument("--reconfigure", action="store_true",
                    help="Take the settings strata.yaml sets; stored settings it does not set stay. Shows a changed "
                         "network and asks first.")
    sp.add_argument("--allow-replace", dest="allow_replace", action="store_true",
                    help="Let the plan destroy/replace protected infrastructure (VPC-bound SGs, ALB, ECS, tables...).")

    sp = sub.add_parser("install-stratabi-dev", help="Install the StrataBI SDK (no StrataHQ contract).")
    sp.add_argument("--env", default="dev")
    sp.add_argument("--to", dest="version", default="latest")
    sp.add_argument("--source", default=argparse.SUPPRESS,
                    help="Where the bundle comes from. Default: the SDK's GitHub release. Or an https:// URL, an "
                         "s3:// URI, or 'customer_s3' (your StrataCI bucket). StrataHQ is never contacted.")
    sp.add_argument("--yes", action="store_true")
    sp.add_argument("--reconfigure", action="store_true",
                    help="Take the settings strata.yaml sets; stored settings it does not set stay. Shows a changed "
                         "network and asks first.")
    sp.add_argument("--allow-replace", dest="allow_replace", action="store_true",
                    help="Let the plan destroy/replace protected infrastructure (VPC-bound SGs, ALB, ECS, tables...).")

    from strata.commands import envcmd as _envcmd
    _envcmd.add_parser(sub)
    _envcmd.add_planguard_parser(sub)

    from strata.commands import blocks as _blocks
    _blocks.add_parser(sub)

    sub.add_parser("list", help="List installed modules.")

    from strata.commands import rename as _rename
    _rename.add_parser(sub)

    sp = sub.add_parser("logs", help="Show/tail logs for a job.")
    sp.add_argument("job_id")

    ip = sub.add_parser("init", help="Installation wizard: collect config + generate Terraform vars.")
    ip.add_argument("what", nargs="?", default="stratabi", choices=["stratabi", "module"],
                    help="'stratabi' (default) or 'module'.")
    ip.add_argument("module_id", nargs="?", help="Module id when initializing a module.")
    ip.add_argument("--name", help="Installation name (Terraform name_prefix).")
    ip.add_argument("--config", help="Path to the installation config (default: ./strata.yaml).")
    ip.add_argument("--out", help="Directory to write generated tfvars (default: ./infra if present).")
    ip.add_argument("--schema", help="Explicit module install-schema JSON (module init).")
    ip.add_argument("--version",
                    help="Module init: ask the settings of this version in StrataHQ. Default: an install.schema.json in "
                         "this folder, else the latest version in StrataHQ.")
    ip.add_argument("--update", action="store_true", help="Re-prompt for all values, not just missing ones.")
    ip.add_argument("--non-interactive", dest="non_interactive", action="store_true",
                    help="Don't prompt; use saved config + defaults (fails if a required value is missing).")
    ip.add_argument("--show-config", dest="show_config", action="store_true",
                    help="Print the resolved StrataCTL settings instead of running the wizard.")

    sp = sub.add_parser("fetch-runtime", help="Fetch the account-entitled StrataBI runtime artifact for an image build.")
    sp.add_argument("--version", default="latest")
    sp.add_argument("--dir", help="Output dir (docker build context); default from config.")

    # BYO CI/CD: resolve entitlement metadata / fetch the verified bundle WITHOUT CodeBuild.
    ent = sub.add_parser("entitlement", help="Resolve licensed artifact metadata (no CodeBuild / StrataCI).")
    esub = ent.add_subparsers(dest="ent_action", required=True)
    er = esub.add_parser("resolve", help="Resolve entitlement metadata to a JSON file (for your own pipeline).")
    er.add_argument("--module", default="stratabi", help="Module id (default: stratabi).")
    er.add_argument("--version", default="latest", help="Version (default: latest).")
    er.add_argument("--output", required=True,
                    help="File to write the metadata JSON. Contains a short-lived presigned URL; written 0600.")

    fb = sub.add_parser("fetch-bundle", help="Download + verify the licensed platform bundle (no CodeBuild / StrataCI).")
    fb.add_argument("--module", default="stratabi", help="Module id (default: stratabi).")
    fb.add_argument("--version", default="latest", help="Version (default: latest).")
    fb.add_argument("--output", required=True, help="Path to write the verified module.zip.")
    fb.add_argument("--metadata", help="Optional path to write a verification receipt (no presigned URL).")

    # dashboards: git <-> S3 sync for git-registered StrataBI dashboards
    dboards = sub.add_parser("dashboards", help="Sync git-registered dashboards with S3 (StrataBI Platform).")
    dsub = dboards.add_subparsers(dest="dash_action", required=True)
    dpull = dsub.add_parser("pull", help="Download the git-registered dashboards into the local dir.")
    dsub.add_parser("list", help="List the git-registered dashboards.")
    ddiff = dsub.add_parser("diff", help="Show which local dashboards differ from S3.")
    dpush = dsub.add_parser("push", help="Upload local dashboards to S3 (overwrite in place).")
    dpush.add_argument("files", nargs="*", help="Dashboard JSON files (default: all in the manifest).")
    dpush.add_argument("--new", action="store_true", help="Mint a fresh artifact instead of overwriting.")
    dpush.add_argument("--git-registered", action="store_true", help="Register the artifact in the git table.")
    dpush.add_argument("--pinned", action="store_true", help="Also pin the dashboard.")
    dpush.add_argument("--force", action="store_true", help="Overwrite even if S3 changed since pull.")
    for _sp in (dpull, ddiff, dpush):
        _sp.add_argument("--dir", help="Local dashboards directory (default from config).")

    return p


def _overrides(args: argparse.Namespace) -> dict[str, Any]:
    """Map CLI flags into the canonical config-override shape (layer 1)."""
    o: dict[str, Any] = {"hq": {}}
    if args.profile:
        o["profile"] = args.profile
    if args.region:
        o["region"] = args.region
    if args.source:
        o["source"] = args.source
    if args.hq_endpoint:
        o["hq"]["endpoint"] = args.hq_endpoint
    if args.hq_bucket:
        o["hq"]["artifact_bucket"] = args.hq_bucket
    if args.hq_token:
        o["hq"]["token"] = args.hq_token
    if not o["hq"]:
        o.pop("hq")
    return o


_HOISTABLE = {"--profile", "--region"}


def _hoist_global_flags(argv: list[str]) -> list[str]:
    """Let global flags appear after the subcommand too: normalize
    `stratactl bootstrap --profile X --region Y` into
    `stratactl --profile X --region Y bootstrap`. Only the unambiguous global-only
    flags (--profile/--region) are moved; everything else keeps its position. This
    removes the #1 first-run footgun (the one AI-written commands hit as well)."""
    front: list[str] = []
    rest: list[str] = []
    i, n = 0, len(argv)
    while i < n:
        tok = argv[i]
        if tok.split("=", 1)[0] in _HOISTABLE:
            front.append(tok)
            if "=" not in tok and i + 1 < n and not argv[i + 1].startswith("-"):
                front.append(argv[i + 1]); i += 2
            else:
                i += 1
        else:
            rest.append(tok); i += 1
    return front + rest


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    args = _build_parser().parse_args(_hoist_global_flags(argv))
    try:
        settings = load_settings(_overrides(args))
        # Import lazily so a bad command doesn't pull in boto3-heavy paths.
        from strata import commands

        dispatch = {
            "bootstrap": lambda: commands.bootstrap.run(settings, args),
            "dev": lambda: commands.dev.run(settings, args),
            "install": lambda: commands.install.run(settings, args),
            "install-stratabi": lambda: commands.platform.run_platform(settings, args),
            "install-stratabi-dev": lambda: commands.platform.run_dev(settings, args),
            "update": lambda: commands.update.run(settings, args),
            "uninstall": lambda: commands.uninstall.run(settings, args),
            "list": lambda: commands.list.run(settings, args),
            "rename": lambda: commands.rename.run(settings, args),
            "logs": lambda: commands.logs.run(settings, args),
            "init": lambda: commands.init.run(settings, args),
            "dashboards": lambda: commands.dashboards.run(settings, args),
            "fetch-runtime": lambda: commands.fetch_runtime.run(settings, args),
            "entitlement": lambda: commands.entitlement.run(settings, args),
            "fetch-bundle": lambda: commands.fetch_bundle.run(settings, args),
            "env": lambda: commands.envcmd.run(settings, args),
            "plan-guard": lambda: commands.envcmd.run_planguard(settings, args),
            "blocks": lambda: commands.blocks.run(settings, args),
        }
        rc = int(dispatch[args.command]() or 0)
        # Not after machine-readable output: `blocks list --json` must stay valid JSON.
        if rc == 0 and not getattr(args, "json", False):
            print("done 🐒🔨")   # Shaleio / MonkeyHammer
        return rc
    except StrataError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\naborted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
