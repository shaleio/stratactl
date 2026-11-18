"""Sandbox modules: a temporary Facies for testing a module against a live StrataBI.

A *sandbox* is a Facies (strata.facies: its own id, namespaced resources, its own state, the plan
boundary guard) that also has an owner and an expiry, and is deployed and destroyed ONLY by the
StrataCI sandbox pipeline (the `<prefix>-sandbox` CodeBuild project, created when an administrator
sets `sandbox_modules_enabled`). It exists so a developer — or their IDE agent — can deploy the
Lambdas of a module under development into the account, call them from the running StrataBI
(previews), and have them torn down automatically: no Docker, no StrataBI redeploy.

A sandbox bundle's `stratabi-module.json` is a Facies manifest plus::

    "state_key": "sandbox/<deployment>/<facies_id>/terraform.tfstate",
    "sandbox": {"owner": "<user id>", "ttl_hours": 8}

What the sandbox pipeline enforces, on top of the Facies rules:
  pipeline    sandbox actions run only on the sandbox project (STRATA_SANDBOX_PIPELINE=1), and that
              project runs nothing else;
  owner       the bundle's owner is the one the launcher (StrataDev's gateway) named for the job;
  lifetime    the expiry is set here, from the job's TTL capped by the administrator's maximum —
              never taken from the bundle; the hourly `sandbox_reap` job destroys expired sandboxes
              through the same pipeline;
  blast       roles the sandbox creates must carry the sandbox permissions boundary (enforced by
              IAM on the sandbox deploy role, passed to the module as `permissions_boundary`).

The registry (`<prefix>_sandbox_modules`, PK sandbox_id) records every sandbox: owner, origin,
status, state key, bundle location, job ids, created / expires, and its outputs (sensitive values
masked).
"""

from __future__ import annotations

import re
import time
from typing import Any, Optional

from strata.errors import ManifestError

DEFAULT_TTL_HOURS = 8
DEFAULT_MAX_TTL_HOURS = 24
ACTIONS = ("sandbox_install", "sandbox_destroy", "sandbox_reap")

# statuses
DEPLOYING = "deploying"
READY = "ready"
FAILED = "failed"
DESTROYING = "destroying"
DESTROYED = "destroyed"
LIVE = {DEPLOYING, READY, FAILED, DESTROYING}   # may still own resources: the reaper looks at these

_OWNER = re.compile(r"^[A-Za-z0-9@._+\-:|]{1,128}$")


def state_key(deployment: str, facies_id: str) -> str:
    from strata import facies as facies_

    if not facies_.is_facies_id(facies_id):
        raise ValueError(f"not a facies id: {facies_id!r}")
    dep = re.sub(r"[^a-z0-9-]+", "-", deployment.lower()).strip("-") or "default"
    return f"sandbox/{dep}/{facies_id}/terraform.tfstate"


def bundle_key(facies_id: str) -> str:
    return f"sandbox/bundles/{facies_id}/module.zip"


def is_sandbox_state_key(key: str, facies_id: str) -> bool:
    return key.startswith("sandbox/") and key.endswith(f"/{facies_id}/terraform.tfstate")


def validate_manifest(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The sandbox block of a bundle manifest, normalised; None for anything that is not a sandbox."""
    block = data.get("sandbox")
    if block is None:
        return None
    if not isinstance(block, dict):
        raise ManifestError("'sandbox' must be an object")
    if not data.get("facies"):
        raise ManifestError("a sandbox is a Facies: the manifest needs a 'facies' block (stratadev sandbox deploy writes it)")
    owner = str(block.get("owner") or "")
    if not _OWNER.match(owner):
        raise ManifestError("sandbox.owner is required (the user the sandbox belongs to)")
    ttl = block.get("ttl_hours", DEFAULT_TTL_HOURS)
    if not isinstance(ttl, (int, float)) or ttl <= 0:
        raise ManifestError("sandbox.ttl_hours must be a positive number")
    return {"owner": owner, "ttl_hours": float(ttl)}


def check_job(block: dict[str, Any], *, owner: Optional[str], ttl_hours: Optional[str], max_ttl_hours: Optional[str]) -> float:
    """The launcher's job spec against the bundle. Returns the TTL (hours) to record."""
    if not owner:
        raise RuntimeError("sandbox job has no owner (STRATA_SANDBOX_OWNER); only the sandbox launcher starts these")
    if owner != block["owner"]:
        raise RuntimeError(f"sandbox owner mismatch: the job is for '{owner}' but the bundle names '{block['owner']}'. "
                           "Nothing was changed.")
    ttl = float(ttl_hours) if ttl_hours else block["ttl_hours"]
    cap = float(max_ttl_hours) if max_ttl_hours else DEFAULT_MAX_TTL_HOURS
    if ttl <= 0:
        raise RuntimeError("sandbox TTL must be positive")
    return min(ttl, cap)


def expires_at(ttl_hours: float, now: Optional[float] = None) -> int:
    return int((now if now is not None else time.time()) + ttl_hours * 3600)


def due(rows: list[dict[str, Any]], now: Optional[float] = None) -> list[dict[str, Any]]:
    """Sandboxes the reaper must destroy: still holding resources and past their expiry."""
    t = now if now is not None else time.time()
    out = []
    for r in rows:
        try:
            exp = int(r.get("expires_at") or 0)
        except (TypeError, ValueError):
            exp = 0
        if r.get("status") in LIVE and exp and exp <= t:
            out.append(r)
    return sorted(out, key=lambda r: int(r.get("expires_at") or 0))


# --------------------------------------------------------------------------- registry
def _table(session, table_name: str):
    return session.resource("dynamodb").Table(table_name)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def record(session, table_name: str, sandbox_id: str, **fields: Any) -> None:
    """Create or update a sandbox row (only the fields given change)."""
    fields = {k: v for k, v in fields.items() if v is not None}
    fields["updated_at"] = _now_iso()
    names = {f"#k{i}": k for i, k in enumerate(fields)}
    values = {f":v{i}": v for i, v in enumerate(fields.values())}
    expr = "SET " + ", ".join(f"#k{i} = :v{i}" for i in range(len(fields)))
    _table(session, table_name).update_item(Key={"sandbox_id": sandbox_id}, UpdateExpression=expr,
                                            ExpressionAttributeNames=names, ExpressionAttributeValues=values)


def get(session, table_name: str, sandbox_id: str) -> Optional[dict[str, Any]]:
    return _table(session, table_name).get_item(Key={"sandbox_id": sandbox_id}).get("Item")


def list_all(session, table_name: str) -> list[dict[str, Any]]:
    table, items, start = _table(session, table_name), [], None
    while True:
        kwargs = {"ExclusiveStartKey": start} if start else {}
        page = table.scan(**kwargs)
        items += page.get("Items", [])
        start = page.get("LastEvaluatedKey")
        if not start:
            return items
