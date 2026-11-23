"""Renaming an installed module: a new module id for the same deployment.

A module that changes its id keeps its `state_key` (stratabi-module.json) and names its earlier id
in `replaces`, so the new id manages the very same state — and so the very same AWS resources —
once the install record follows it:

    stratactl rename stratadev strataforge      # once, before the first update under the new id

Two records then exist: the new one (INSTALLED, `renamed_from`) and the old one (RENAMED,
`renamed_to`), written in one DynamoDB transaction so the account is never in between. The stored
install settings (config/<id>.auto.tfvars.json in the StrataCI bucket) are copied to the new id;
the old object is left in place (the bucket is versioned; nothing is lost if this is undone).

The runner refuses two live installs sharing one state object (`check_shared_state`): installing
the new id before renaming stops there, with this command as the way forward.
"""

from __future__ import annotations

import re
import time
from typing import Any, Optional

from strata.errors import StrataError
from strata.registry import installs

_ID = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
RENAMED = "RENAMED"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def plan(old_rec: Optional[dict[str, Any]], new_rec: Optional[dict[str, Any]], old: str, new: str) -> dict[str, Any]:
    """Return the new install record; raise StrataError when the rename cannot happen."""
    for value in (old, new):
        if not _ID.match(value or ""):
            raise StrataError(f"'{value}' is not a module id (lowercase letters, digits, _; 2-64 characters).")
    if old == new:
        raise StrataError("The old and new module ids are the same.")
    if not old_rec:
        raise StrataError(f"{old} is not installed in this account: there is nothing to rename.")
    if old_rec.get("status") == RENAMED:
        raise StrataError(f"{old} was already renamed to {old_rec.get('renamed_to')}.")
    if old_rec.get("status") != installs.INSTALLED:
        raise StrataError(f"{old} is {old_rec.get('status')}, not installed: there is nothing to rename.")
    if old_rec.get("facies"):
        raise StrataError(f"{old} is a Facies; a Facies keeps the identity it was deployed with.")
    if new_rec and new_rec.get("status") not in (installs.REMOVED, None):
        raise StrataError(f"{new} already has an install record ({new_rec.get('status')}); nothing was changed.")
    record = {k: v for k, v in old_rec.items() if k not in ("module_id", "renamed_to")}
    record.update(module_id=new, renamed_from=old, updated_at=_now())
    return record


def check_shared_state(records: list[dict[str, Any]], module_id: str, state_key: str,
                       replaces: Optional[list] = None) -> None:
    """Refuse a deploy whose state object belongs to another live install (one owner per state)."""
    for rec in records:
        other = rec.get("module_id")
        if other and other != module_id and rec.get("state_key") == state_key and rec.get("status") == installs.INSTALLED:
            hint = (f" This module replaces '{other}': run `stratactl rename {other} {module_id}` once, then this again."
                    if other in (replaces or []) else "")
            raise RuntimeError(f"'{state_key}' is the state of the installed module '{other}'.{hint} Nothing was changed.")


def apply(session, table_name: str, bucket: str, old: str, new: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Rename `old` to `new` in the install registry and copy its stored settings."""
    old_rec = installs.get(session, table_name, old)
    new_rec = installs.get(session, table_name, new)
    record = plan(old_rec, new_rec, old, new)
    settings_from, settings_to = f"config/{old}.auto.tfvars.json", f"config/{new}.auto.tfvars.json"
    s3 = session.client("s3")
    has_settings = _exists(s3, bucket, settings_from)
    out = {"old": old, "new": new, "state_key": record.get("state_key"), "version": record.get("version"),
           "settings": f"s3://{bucket}/{settings_to}" if has_settings else None, "dry_run": dry_run}
    if dry_run:
        return out
    if has_settings and not _exists(s3, bucket, settings_to):
        s3.copy_object(Bucket=bucket, Key=settings_to, CopySource={"Bucket": bucket, "Key": settings_from})
    from boto3.dynamodb.types import TypeSerializer

    ser = TypeSerializer()
    item = {k: ser.serialize(v) for k, v in record.items()}
    new_cond = ("attribute_not_exists(module_id)" if new_rec is None else "#s = :removed")
    try:
        session.client("dynamodb").transact_write_items(TransactItems=[
            {"Put": {"TableName": table_name, "Item": item, "ConditionExpression": new_cond,
                     **({"ExpressionAttributeNames": {"#s": "status"},
                         "ExpressionAttributeValues": {":removed": {"S": installs.REMOVED}}} if new_rec is not None else {})}},
            {"Update": {"TableName": table_name, "Key": {"module_id": {"S": old}},
                        "UpdateExpression": "SET #s = :renamed, renamed_to = :new, updated_at = :u",
                        "ConditionExpression": "#s = :installed",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": {":renamed": {"S": RENAMED}, ":new": {"S": new},
                                                      ":u": {"S": _now()}, ":installed": {"S": installs.INSTALLED}}}},
        ])
    except Exception as exc:  # noqa: BLE001
        raise StrataError(f"could not rename {old} to {new} (nothing was changed in the registry): {exc}") from exc
    return out


def _exists(s3, bucket: str, key: str) -> bool:
    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except Exception:  # noqa: BLE001
        return False
