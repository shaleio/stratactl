"""`stratactl rename OLD NEW` — give an installed module its new id (see strata.rename)."""

from __future__ import annotations

from strata import rename as rename_
from strata.aws import session as aws_session


def run(settings, args) -> int:
    sess = aws_session.make_session(settings)
    bucket = settings.resolved_bucket(aws_session.account_id(sess))
    out = rename_.apply(sess, settings.customer.install_table, bucket, args.old, args.new, dry_run=args.dry_run)
    verb = "would rename" if out["dry_run"] else "renamed"
    print(f"{verb} {out['old']} -> {out['new']} (version {out['version']}, state {out['state_key']})")
    print(f"  stored settings: {out['settings'] or 'none stored'}")
    if not out["dry_run"]:
        print(f"  next: stratactl update <source>/{out['new']} --to <version>   (same state, same AWS resources)")
    return 0


def add_parser(sub) -> None:
    sp = sub.add_parser("rename", help="Give an installed module its new module id (same state and resources).")
    sp.add_argument("old", help="The installed module's current id, e.g. stratadev.")
    sp.add_argument("new", help="Its new id, e.g. strataforge.")
    sp.add_argument("--dry-run", action="store_true", help="Show what would change; change nothing.")
