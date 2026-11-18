"""`stratactl dashboards <pull|push|list|diff>` — git <-> S3 sync for the
git-registered dashboards of a StrataBI Enterprise deployment (dashboards-as-code is an
Enterprise feature). Direct S3/DynamoDB with operator creds (no runner needed). See
strata.dashboards.sync.

The target is this account's StrataBI Enterprise install: its bucket and tables are read from
the install record's outputs (system_bucket, dashboard_git_registry_table,
dashboard_pinned_table). Explicit settings win ([dashboards] bucket / git_registry_table /
pinned_table, or STRATA_DASH_BUCKET / STRATA_DASH_GIT_TABLE). A Developer Edition data plane is
refused: there, dashboard JSON lives in your own repository and `stratabi dashboards push`
uploads it."""

from __future__ import annotations

from pathlib import Path

from strata.aws import session as aws_session
from strata.dashboards import sync
from strata.errors import ConfigError

DEV_EDITION_ADVICE = ("Git-registered dashboards are a StrataBI Enterprise feature. For the Developer "
                      "Edition, keep dashboard JSON in your own repository and upload it with "
                      "`stratabi dashboards push <file>`.")


def _output(record, key: str) -> str:
    value = ((record or {}).get("outputs") or {}).get(key)
    return str((value.get("value") if isinstance(value, dict) else value) or "")


def _dev_edition_bucket(settings) -> str:
    """The system bucket of this account's Developer Edition data plane, or "" when there is none
    (or it cannot be read)."""
    try:
        from strata.commands.dev import _record
        _, rec = _record(settings)
    except Exception:
        return ""
    return _output(rec, "system_bucket")


def _enterprise_record(settings):
    """This account's StrataBI Enterprise install record, or None (not installed, removed, or the
    registry cannot be read)."""
    try:
        from strata.commands.platform import ENTERPRISE_MODULE
        from strata.registry import installs
        rec = installs.get(aws_session.make_session(settings), settings.customer.install_table,
                           ENTERPRISE_MODULE)
    except Exception:
        return None
    return rec if rec and rec.get("status") != installs.REMOVED else None


def _from_enterprise_install(settings, d):
    """Fill whatever is not configured from the Enterprise install's outputs (StrataBI 1.8+)."""
    if d.bucket and d.git_registry_table and d.pinned_table:
        return d
    rec = _enterprise_record(settings)
    if rec:
        d.bucket = d.bucket or _output(rec, "system_bucket")
        d.git_registry_table = d.git_registry_table or _output(rec, "dashboard_git_registry_table")
        d.pinned_table = d.pinned_table or _output(rec, "dashboard_pinned_table")
    return d


def _cfg(settings, *, need_registry: bool):
    d = _from_enterprise_install(settings, settings.dashboards)
    if not d.bucket:
        raise ConfigError("\n".join([
            "No StrataBI Enterprise deployment found for dashboard sync.",
            "  fix: run it against the account where StrataBI Enterprise is installed (1.8+ records",
            "       its bucket and tables), or set its system bucket (STRATA_DASH_BUCKET /",
            "       [dashboards] bucket) and git registry table (STRATA_DASH_GIT_TABLE).",
            f"  {DEV_EDITION_ADVICE}",
        ]))
    if d.bucket == _dev_edition_bucket(settings):
        raise ConfigError(f"{d.bucket} is a StrataBI Developer Edition data plane. {DEV_EDITION_ADVICE}")
    if need_registry and not d.git_registry_table:
        raise ConfigError("\n".join([
            "This action needs the deployment's dashboard git-registry table.",
            "  fix: set STRATA_DASH_GIT_TABLE / [dashboards] git_registry_table "
            "(<name_prefix>-dashboard-git-registry).",
            "  tip: a plain `dashboards push <file>` (no --new/--git-registered) needs only the bucket.",
        ]))
    return d


def run(settings, args) -> int:
    action = args.dash_action
    # Only the git-sync actions need the registry table; a plain push needs just
    # the bucket, so the generic funnel works even without git-registry provisioned.
    need_registry = action in ("list", "pull", "diff") or (
        action == "push" and (getattr(args, "new", False) or getattr(args, "git_registered", False)))
    d = _cfg(settings, need_registry=need_registry)
    sess = aws_session.make_session(settings)
    local_dir = Path(getattr(args, "dir", None) or d.local_dir)
    action = args.dash_action

    if action == "pull":
        written = sync.pull(sess, bucket=d.bucket, registry_table=d.git_registry_table,
                            local_dir=local_dir)
        print(f"pulled {len(written)} dashboard(s) -> {local_dir}/ (commit with git)")
        for slug in written:
            print(f"  {slug}.json")
        return 0

    if action == "push":
        files = [Path(p) for p in (getattr(args, "files", None) or [])]
        pushed = sync.push(
            sess, bucket=d.bucket, registry_table=d.git_registry_table,
            pinned_table=d.pinned_table or None, local_dir=local_dir, files=files,
            new=args.new, git_register=args.git_registered, pinned=args.pinned,
            prefix=d.prefix, force=args.force,
        )
        print(f"pushed {len(pushed)} dashboard(s):")
        for line in pushed:
            print(f"  {line}")
        return 0

    if action == "list":
        refs = sync.scan_registry(sess, d.git_registry_table)
        if not refs:
            print("no git-registered dashboards.")
            return 0
        for r in refs:
            print(f"  {r.slug:30}  {r.s3_key}")
        return 0

    if action == "diff":
        rows = sync.diff(sess, bucket=d.bucket, registry_table=d.git_registry_table,
                         local_dir=local_dir)
        if not rows:
            print("nothing to compare.")
            return 0
        for slug, status in rows:
            print(f"  {status:>14}  {slug}")
        return 0

    return 1
