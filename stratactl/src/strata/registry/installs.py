"""Install registry (DynamoDB `strataci_install_registry`). PK = module_id.

Tracks what is installed in this account: version, status, tofu state_key, and
the last tofu outputs. Uninstall reads this to find the state to destroy.
"""

from __future__ import annotations

import time
from typing import Any, Optional

from strata.errors import RegistryError

INSTALLED = "INSTALLED"
REMOVED = "REMOVED"
REMOVING = "REMOVING"            # an uninstall has started to delete things
REMOVE_FAILED = "REMOVE_FAILED"  # it stopped part way: run the uninstall again
LIVE = (INSTALLED, REMOVING, REMOVE_FAILED)   # still owns resources, and a state object


def _table(session, table_name: str):
    return session.resource("dynamodb").Table(table_name)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def upsert(session, table_name: str, *, module_id: str, version: str, state_key: str,
           status: str = INSTALLED, outputs: Optional[dict] = None,
           job_id: Optional[str] = None, previous_version: Optional[str] = None,
           delivery: str = "local", bundle_uri: Optional[str] = None,
           sha256: Optional[str] = None, signature: Optional[str] = None,
           facies: Optional[dict] = None, binding: Optional[str] = None) -> None:
    item: dict[str, Any] = {
        "module_id": module_id,
        "version": version,
        "state_key": state_key,
        "status": status,
        "updated_at": _now(),
        "outputs": outputs or {},
        # Delivery mode + where the tofu bundle lives, so uninstall/destroy can
        # find the source: local => bundle_uri in the customer bucket (offline
        # teardown); managed => re-fetch from HQ. sha256/signature let the local
        # teardown re-verify the cached bundle offline.
        "delivery": delivery,
    }
    if bundle_uri:
        item["bundle_uri"] = bundle_uri
    if sha256:
        item["sha256"] = sha256
    if signature:
        item["signature"] = signature
    if binding:
        # StrataHQ's statement that this bundle was issued to this account; lets a later
        # reinstall of the same version from the cached bundle prove it again, offline.
        item["binding"] = binding
    if job_id:
        item["last_job"] = job_id
    if previous_version:
        item["previous_version"] = previous_version
    if facies:
        # Deployment lineage for a Facies (strata.facies.record). Written here, by the installer
        # in the customer account — never taken from a display name — so UIs can show where an
        # independently deployed copy came from regardless of what it is called.
        item["facies"] = facies
    try:
        _table(session, table_name).put_item(Item=item)
    except Exception as exc:
        raise RegistryError(f"could not write install record for {module_id}: {exc}") from exc


def get(session, table_name: str, module_id: str) -> Optional[dict[str, Any]]:
    try:
        return _table(session, table_name).get_item(Key={"module_id": module_id}).get("Item")
    except Exception as exc:
        raise RegistryError(f"could not read install record {module_id}: {exc}") from exc


def list_all(session, table_name: str) -> list[dict[str, Any]]:
    try:
        table, items, start = _table(session, table_name), [], None
        while True:
            page = table.scan(**({"ExclusiveStartKey": start} if start else {}))
            items += page.get("Items", [])
            start = page.get("LastEvaluatedKey")
            if not start:
                return items
    except Exception as exc:
        raise RegistryError(f"could not list installs: {exc}") from exc


def mark_removed(session, table_name: str, module_id: str, job_id: Optional[str] = None) -> None:
    set_status(session, table_name, module_id, REMOVED, job_id=job_id)


def set_status(session, table_name: str, module_id: str, status: str, job_id: Optional[str] = None) -> None:
    expr = "SET #s = :s, updated_at = :u"
    vals: dict[str, Any] = {":s": status, ":u": _now()}
    if job_id:
        expr += ", last_job = :j"
        vals[":j"] = job_id
    try:
        _table(session, table_name).update_item(
            Key={"module_id": module_id},
            UpdateExpression=expr,
            ExpressionAttributeValues=vals,
            ExpressionAttributeNames={"#s": "status"},
        )
    except Exception as exc:
        raise RegistryError(f"could not mark {module_id} {status}: {exc}") from exc
