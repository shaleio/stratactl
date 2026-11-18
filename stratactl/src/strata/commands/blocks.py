"""`stratactl blocks` — external HTML blocks (reusable visualizations for StrataBI's raw_html block).

    stratactl blocks validate <dir>
    stratactl blocks publish  <dir> --bucket B --table T [--module-id M] [--module-version V]
    stratactl blocks list     --table T [--module-id M]
    stratactl blocks disable  --table T --module-id M [--block B] [--version V]
    stratactl blocks enable   --table T --module-id M [--block B] [--version V]
    stratactl blocks remove   --table T --bucket B --module-id M [--block B] [--version V] [--yes]

`<dir>` is a bundle directory (holding `blocks/<block>/block.json`) or one block directory.

A normal `stratactl install` already validates and publishes the blocks a bundle ships; these
commands are the same steps for a pipeline of your own, and for looking at / retiring what is
installed. `validate` is offline. The others act on your own bucket and registry table with your
own credentials — `--bucket` is the StrataBI system bucket and `--table` the deployment's
`<name_prefix>_external_blocks`. See strata.blocks.
"""

from __future__ import annotations

import json
from pathlib import Path

from strata import blocks
from strata.aws import session as aws_session
from strata.errors import ConfigError, ManifestError


def add_parser(sub) -> None:
    bp = sub.add_parser("blocks", help="Validate, publish and manage external HTML blocks.")
    bsub = bp.add_subparsers(dest="blocks_command", required=True)

    vp = bsub.add_parser("validate", help="Check block packages (offline).")
    vp.add_argument("dir", help="A bundle directory (with blocks/) or one block directory.")

    pp = bsub.add_parser("publish", help="Publish block packages to your deployment (S3 + registry).")
    pp.add_argument("dir", help="A bundle directory (with blocks/) or one block directory.")
    pp.add_argument("--bucket", required=True, help="The StrataBI system bucket.")
    pp.add_argument("--table", required=True, help="The external block registry table.")
    pp.add_argument("--module-id", dest="module_id",
                    help="The installed module that owns the blocks (default: from stratabi-module.json in <dir>).")
    pp.add_argument("--module-version", dest="module_version", default="", help="Recorded on the registry row.")

    lp = bsub.add_parser("list", help="List installed block versions.")
    lp.add_argument("--table", required=True)
    lp.add_argument("--module-id", dest="module_id", help="Only this module's blocks.")
    lp.add_argument("--json", action="store_true", help="Print the registry rows as JSON.")

    for name, text in (("disable", "Stop block versions rendering (files are kept)."),
                       ("enable", "Make disabled block versions render again."),
                       ("remove", "Disable, then delete block versions and their files.")):
        sp = bsub.add_parser(name, help=text)
        sp.add_argument("--table", required=True)
        sp.add_argument("--module-id", dest="module_id", required=True)
        sp.add_argument("--block", help="Only this block (default: every block of the module).")
        sp.add_argument("--version", help="Only this version.")
        if name == "remove":
            sp.add_argument("--bucket", required=True, help="The StrataBI system bucket.")
            sp.add_argument("--yes", action="store_true", help="Don't ask before deleting.")


def _packages(directory: str) -> tuple[list, Path]:
    root = Path(directory).expanduser()
    if not root.is_dir():
        raise ConfigError(f"not a directory: {root}")
    if (root / blocks.MANIFEST).is_file():
        return [blocks.load(root)], root.parent.parent      # <bundle>/blocks/<block>
    packages = blocks.load_bundle(root)
    if not packages:
        raise ConfigError(f"no blocks found: expected {root / blocks.BLOCKS_DIR}/<block>/{blocks.MANIFEST}")
    return packages, root


def _bundle_identity(bundle_dir: Path) -> tuple[str | None, dict | None, str]:
    """(module id, facies block, module version) from the bundle's manifest, if there is one."""
    path = bundle_dir / "stratabi-module.json"
    if not path.is_file():
        return None, None, ""
    from strata.artifacts import manifest as manifest_

    m = manifest_.load_and_validate(path)
    return m.module_id, m.facies, m.version


def _table(settings, name: str):
    sess = aws_session.make_session(settings)
    return sess, sess.resource("dynamodb").Table(name)


def _print_rows(rows: list) -> None:
    if not rows:
        print("no external blocks installed.")
        return
    rows = sorted(rows, key=lambda r: (r.get("module_id", ""), r.get("block_version", "")))
    w_mod = max(len(str(r.get("module_id", ""))) for r in rows)
    w_blk = max(len(str(r.get("block_id", ""))) for r in rows)
    print(f"{'MODULE'.ljust(w_mod)}  {'BLOCK'.ljust(w_blk)}  {'VERSION':9}  {'STATUS':9}  FILES  LOCATION")
    for r in rows:
        print(f"{str(r.get('module_id', '')).ljust(w_mod)}  {str(r.get('block_id', '')).ljust(w_blk)}  "
              f"{str(r.get('version', '-')):9}  {str(r.get('status', '-')):9}  "
              f"{len(r.get('files') or []):5}  s3://{r.get('s3_bucket')}/{r.get('s3_prefix')}")


def run(settings, args) -> int:
    action = args.blocks_command

    if action == "validate":
        packages, _ = _packages(args.dir)
        for p in packages:
            third = ", ".join(f"{t['name']} {t['version']} ({t['license']})" for t in p.manifest.get("third_party") or [])
            print(f"ok  {p.block} {p.version}  contract {p.manifest['contract']}  {len(p.files)} files  "
                  f"{sum(f['size'] for f in p.files)} bytes  {p.content_digest}")
            print(f"    third-party: {third or 'none declared'}")
        return 0

    if action == "publish":
        packages, bundle_dir = _packages(args.dir)
        manifest_module, facies, manifest_version = _bundle_identity(bundle_dir)
        module_id = args.module_id or manifest_module
        if not module_id:
            raise ConfigError("--module-id is required (no stratabi-module.json next to the blocks to read it from)")
        if args.module_id and manifest_module and args.module_id != manifest_module:
            facies = None           # publishing under another install: its lineage is not this bundle's
        owner = blocks.owner_id(module_id, facies)
        sess, table = _table(settings, args.table)
        clashes = blocks.conflicts(table, packages, owner)
        if clashes:
            raise ManifestError("\n".join(clashes))
        blocks.publish_bundle(
            sess, packages, module_id=owner,
            outputs={blocks.OUTPUT_BUCKET: args.bucket, blocks.OUTPUT_TABLE: args.table},
            module_version=args.module_version or manifest_version, facies=facies,
            installed_by=aws_session.caller_arn(sess) or "")
        return 0

    if action == "list":
        _, table = _table(settings, args.table)
        if args.module_id:
            rows = blocks.installed(table, args.module_id)
        else:
            rows, kwargs = [], {}
            while True:
                page = table.scan(**kwargs)
                rows.extend(page.get("Items", []))
                if not page.get("LastEvaluatedKey"):
                    break
                kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        if args.json:
            print(json.dumps(rows, indent=2, default=str))
        else:
            _print_rows(rows)
        return 0

    sess, table = _table(settings, args.table)
    if action in ("disable", "enable"):
        status = blocks.DISABLED if action == "disable" else blocks.ACTIVE
        rows = blocks.set_status(table, args.module_id, status, block=args.block, version=args.version)
        print(f"{len(rows)} block version(s) now {status}.")
        return 0

    if action == "remove":
        targets = [r for r in blocks.installed(table, args.module_id)
                   if (not args.block or r.get("block_id") == args.block)
                   and (not args.version or r.get("version") == args.version)]
        if not targets:
            print("nothing to remove.")
            return 0
        _print_rows(targets)
        if not args.yes:
            try:
                answer = input("Delete these versions and their files? Dashboards that use them will "
                               "show an error. [y/N] ").strip().lower()
            except EOFError:
                answer = ""
            if answer not in ("y", "yes"):
                print("nothing removed.")
                return 1
        rows = blocks.remove(sess.client("s3"), table, args.bucket, args.module_id,
                             block=args.block, version=args.version)
        print(f"removed {len(rows)} block version(s).")
        return 0

    raise ConfigError(f"unknown blocks command '{action}'")
