"""Facies: installing a module as an independently stratified deployment.

A *Facies* is a separate deployment of a module — its own identity, resources, OpenTofu state and
lifecycle — whether or not its source differs from the module it came from. Installing a module
the ordinary way is unchanged; nothing here applies unless a bundle declares itself a Facies.

A Facies bundle's `stratabi-module.json` carries::

    "module_id": "stratamail_facies_1794859200_a1b2",          # the logical Facies id
    "state_key": "facies/<deployment>/<facies_id>/terraform.tfstate",
    "facies": {
      "facies_id":          "stratamail_facies_1794859200_a1b2",
      "origin_module_id":   "stratamail",                        # immediate source
      "root_origin_module_id": "stratamail",                     # original module (for display)
      "origin_version":     "1.7.21",
      "parent_facies_id":   "",                                  # set for a Facies of a Facies
      "registry_module_id": "stratamail_facies_1794859200_a1b2", # id used in resource names
      "shared_resources":   []                                   # explicit, reviewed exceptions
    }

What the runner enforces for such a bundle (and `stratactl plan-guard --manifest` enforces the same
for a bring-your-own pipeline, so CI cannot bypass it):

  identity    the id is well-formed, the lineage block names it, and lineage never changes once
              installed — renaming a Facies is a display concern and never touches these.
  state       the state key is the Facies' own and is not used by any other install. A resource
              suffix alone does not isolate state; a separate backend key does.
  boundary    every resource the plan would create, change or destroy is recognisably the Facies'
              own (its name/key carries the Facies namespace). A plan that touches anything else —
              the source module's Lambda, a shared bucket's policy, another module's registry row —
              is refused before apply, unless the manifest lists that address under
              `shared_resources`.

The id grammar and physical-naming functions below are pure and are mirrored by StrataDev
(`stratadev_gateway/facies_ids.py`), which allocates ids; this module is the canonical copy.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from typing import Any, Optional

from strata.errors import ManifestError

MARKER = "_facies_"
# The origin part uses underscores only — the same normalisation stratactl applies to module ids
# (artifacts/source.py), so `stratactl install customer_s3/<facies_id>` round-trips unchanged.
_ID = re.compile(r"^(?P<origin>[a-z0-9][a-z0-9_]{0,39})_facies_(?P<epoch>\d{10})_(?P<token>[a-z0-9]{4})$")
_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"

LIMITS = {"lambda": 64, "iam_role": 64, "iam_policy": 128, "dynamodb": 255, "sqs": 80,
          "log_group": 512, "ecs": 255, "target_group": 32, "load_balancer": 32,
          "s3_bucket": 63, "scheduler_group": 64, "secret": 512}
HYPHEN_ONLY = frozenset({"s3_bucket", "target_group", "load_balancer"})


# --------------------------------------------------------------------------- #
# Identifiers
# --------------------------------------------------------------------------- #
def normalize_origin(module_id: str) -> str:
    origin = re.sub(r"[^a-z0-9]+", "_", str(module_id or "").strip().lower()).strip("_")
    if not origin or origin == "facies":
        raise ValueError("origin module id is required")
    return origin[:40]


def parse(facies_id: str) -> Optional[dict]:
    m = _ID.match(str(facies_id or ""))
    if not m:
        return None
    return {"origin": m.group("origin"), "epoch": int(m.group("epoch")), "token": m.group("token")}


def is_facies_id(value: str) -> bool:
    return parse(value) is not None


def has_marker(value: str) -> bool:
    """True for anything that *claims* to be a Facies, well-formed or not."""
    return "_facies_" in str(value or "") or "-facies-" in str(value or "")


def root_origin(module_or_facies_id: str) -> str:
    p = parse(module_or_facies_id)
    return p["origin"] if p else normalize_origin(module_or_facies_id)


def new_id(origin_module_id: str, epoch: Optional[int] = None, token: Optional[str] = None) -> str:
    origin = root_origin(origin_module_id)
    epoch = int(time.time()) if epoch is None else int(epoch)
    token = token or "".join(secrets.choice(_ALPHABET) for _ in range(4))
    facies_id = f"{origin}{MARKER}{epoch:010d}_{token}"
    if not _ID.match(facies_id):
        raise ValueError(f"could not form a valid facies id from {origin_module_id!r}")
    return facies_id


def state_key(deployment: str, facies_id: str) -> str:
    if not is_facies_id(facies_id):
        raise ValueError(f"not a facies id: {facies_id!r}")
    dep = re.sub(r"[^a-z0-9-]+", "-", deployment.lower()).strip("-") or "default"
    return f"facies/{dep}/{facies_id}/terraform.tfstate"


def _b36(n: int) -> str:
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = _ALPHABET[r] + out
    return out or "0"


def physical(facies_id: str, *, max_len: int = 64, hyphen: bool = False) -> str:
    """The longest recognisable form of the id that fits `max_len` in the allowed character set:
    the literal id, then a compact form (epoch in base 36), then a truncated origin plus a hash.
    A pure function of the logical id, so a Facies always gets the same name."""
    p = parse(facies_id)
    if not p:
        raise ValueError(f"not a facies id: {facies_id!r}")
    sep = "-" if hyphen else "_"
    fix = (lambda s: s.replace("_", "-")) if hyphen else (lambda s: s)

    full = fix(facies_id)
    if len(full) <= max_len:
        return full
    compact = fix(f"{p['origin']}{sep}facies{sep}{_b36(p['epoch'])}{p['token']}")
    if len(compact) <= max_len:
        return compact
    tail = f"{sep}facies{sep}{hashlib.sha256(facies_id.encode()).hexdigest()[:8]}"
    room = max_len - len(tail)
    if room < 1:
        raise ValueError(f"max_len {max_len} is too small for any facies name")
    return fix(p["origin"])[:room].rstrip("-_") + tail


def physical_for(kind: str, facies_id: str, *, prefix: str = "", suffix: str = "") -> str:
    limit = LIMITS.get(kind, 64)
    room = limit - len(prefix) - len(suffix)
    name = f"{prefix}{physical(facies_id, max_len=room, hyphen=kind in HYPHEN_ONLY)}{suffix}"
    return name.lower() if kind == "s3_bucket" else name


def valid_namespace(facies_id: str, candidate: str) -> bool:
    """True when `candidate` is one of the deterministic physical forms of `facies_id`."""
    if not is_facies_id(facies_id) or not candidate or len(candidate) > len(facies_id):
        return False
    try:
        return physical(facies_id, max_len=len(candidate)) == candidate
    except ValueError:
        return False


# A sandbox (strata.sandbox) is namespaced `sbx_<physical form of its id>`: every name it derives
# from its namespace then starts <name_prefix>-sbx_ (or <name_prefix>-sbx- where only hyphens are
# allowed), which StrataCI's sandbox deploy role and boundary can tell apart from the platform's.
SANDBOX_NS = "sbx_"


def sandbox_namespace(facies_id: str, *, max_len: int = 64) -> str:
    """The sandbox namespace of `facies_id` that fits `max_len` (marker included)."""
    return SANDBOX_NS + physical(facies_id, max_len=max_len - len(SANDBOX_NS))


def valid_sandbox_namespace(facies_id: str, candidate: str) -> bool:
    return bool(candidate) and candidate.startswith(SANDBOX_NS) and valid_namespace(facies_id, candidate[len(SANDBOX_NS):])


# --------------------------------------------------------------------------- #
# Manifest + install-time checks
# --------------------------------------------------------------------------- #
def validate_manifest(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Validate the Facies parts of a bundle manifest. Returns the normalised lineage block, or
    None for an ordinary (non-Facies) module. Raises ManifestError on any inconsistency."""
    module_id = str(data.get("module_id") or "")
    block = data.get("facies")
    if block is None and not has_marker(module_id):
        return None
    if not is_facies_id(module_id):
        raise ManifestError(
            f"'{module_id}' carries a facies block or marker but is not a well-formed Facies id "
            "(<origin>_facies_<10-digit epoch>_<4-char token>)")
    if not isinstance(block, dict):
        raise ManifestError(f"'{module_id}' looks like a Facies but the manifest has no 'facies' block "
                            "recording where it came from")
    if block.get("facies_id") != module_id:
        raise ManifestError("facies.facies_id must equal the manifest's module_id")
    origin = str(block.get("origin_module_id") or "").strip()
    if not origin:
        raise ManifestError("facies.origin_module_id is required")
    key = str(data.get("state_key") or "")
    # A sandbox (strata.sandbox) is a Facies deployed only by the sandbox pipeline; its state lives
    # under sandbox/ so it can never collide with, or be mistaken for, a permanent install.
    prefix = "sandbox/" if isinstance(data.get("sandbox"), dict) else "facies/"
    if not (key.startswith(prefix) and key.endswith(f"/{module_id}/terraform.tfstate")):
        raise ManifestError(
            f"a Facies must use its own state key ({prefix}<deployment>/<facies_id>/terraform.tfstate); "
            f"got '{key}'")
    namespace = str(block.get("registry_module_id") or module_id)
    # A sandbox bundle names its namespace sbx_<form of its id>. One built before the sandbox guard
    # rails (a bare form) still parses, so the sandbox runner can say what to do with it.
    ok = valid_namespace(module_id, namespace) or (prefix == "sandbox/" and valid_sandbox_namespace(module_id, namespace))
    if not ok:
        raise ManifestError("facies.registry_module_id is not a form derived from this Facies id")
    shared = block.get("shared_resources") or []
    if not isinstance(shared, list) or not all(isinstance(s, str) and s for s in shared):
        raise ManifestError("facies.shared_resources must be a list of resource addresses")
    parent = str(block.get("parent_facies_id") or "")
    if parent and not is_facies_id(parent):
        raise ManifestError("facies.parent_facies_id is not a Facies id")
    try:
        root = str(block.get("root_origin_module_id") or root_origin(origin))
    except ValueError as exc:
        raise ManifestError(f"facies.origin_module_id is invalid: {exc}") from exc
    return {
        "facies_id": module_id,
        "registry_module_id": namespace,
        "origin_module_id": origin,
        "root_origin_module_id": root,
        "origin_version": str(block.get("origin_version") or ""),
        "parent_facies_id": parent,
        "shared_resources": list(shared),
    }


def check_state_isolation(install_records: list[dict[str, Any]], module_id: str, key: str) -> None:
    """No two installs may share a state object. Raises RuntimeError naming the collision."""
    for rec in install_records:
        other = rec.get("module_id")
        if other and other != module_id and rec.get("state_key") == key:
            raise RuntimeError(
                f"state isolation: '{key}' is already the state of '{other}'. A Facies must never "
                "share state with another install. Nothing was changed.")


def check_lineage(existing: Optional[dict[str, Any]], block: dict[str, Any]) -> None:
    """Lineage is recorded once. An update may change code, never where the Facies came from."""
    recorded = (existing or {}).get("facies")
    if not isinstance(recorded, dict) or not recorded:
        return
    for field in ("facies_id", "origin_module_id", "root_origin_module_id", "parent_facies_id",
                  "registry_module_id"):
        if str(recorded.get(field) or "") != str(block.get(field) or ""):
            raise RuntimeError(
                f"facies lineage is immutable: '{field}' was recorded as "
                f"'{recorded.get(field) or ''}' at install and the bundle now says "
                f"'{block.get(field) or ''}'. Nothing was changed.")


def record(block: dict[str, Any], existing: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """The lineage map stored on the install-registry row (what UIs resolve badges from)."""
    recorded = (existing or {}).get("facies") or {}
    return {
        "facies_id": block["facies_id"],
        "is_facies": True,
        "registry_module_id": block["registry_module_id"],
        "origin_module_id": block["origin_module_id"],
        "root_origin_module_id": block["root_origin_module_id"],
        "origin_version": recorded.get("origin_version") or block.get("origin_version") or "",
        "parent_facies_id": block.get("parent_facies_id") or "",
        "created_at": recorded.get("created_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


# --------------------------------------------------------------------------- #
# Plan boundary
# --------------------------------------------------------------------------- #
# Resources that do not exist in AWS (or carry no nameable identity).
_LOCAL_PREFIXES = ("null_", "terraform_data", "time_", "random_", "archive_", "local_", "tls_", "external")
# Attributes that say *which* thing a resource is. A Facies-owned resource carries the Facies
# namespace in at least one of them.
_IDENTITY_KEYS = (
    "name", "function_name", "role", "role_name", "family", "bucket", "key", "table_name",
    "queue_name", "topic", "path", "log_group_name", "creation_token", "repository", "rule",
    "cluster", "service_name", "group_name", "schedule_group", "domain", "identifier", "alias",
    "policy_name", "user_pool_id", "secret_id", "parameter", "name_prefix", "bucket_prefix",
    "layer_name",   # a Lambda layer version: replaced whenever its zip changes, so it must be attributable
)


def _tokens(block: dict[str, Any]) -> set[str]:
    out = set()
    for value in (block["facies_id"], block["registry_module_id"]):
        out.add(value)
        out.add(value.replace("_", "-"))
    return out


def _identity_values(rtype: str, body: Optional[dict[str, Any]]) -> list[str]:
    if not isinstance(body, dict):
        return []
    if rtype == "aws_s3_object":
        # Objects in a shared bucket are owned by their key; the bucket is the shared container.
        return [body["key"]] if isinstance(body.get("key"), str) else []
    if rtype == "aws_iam_role_policy":
        # An inline policy is named within its role, so the role is its identity (its own name,
        # e.g. "tile-contract", is not). A role created in the same plan is unknown here: the create
        # is allowed and the role is checked as its own resource; a change or destroy needs the
        # role, and it must be the Facies' own.
        role = body.get("role")
        return [role] if isinstance(role, str) and role else []
    if rtype == "aws_dynamodb_table_item":
        # A row in a shared table is owned by its key value.
        try:
            item = json.loads(body.get("item") or "{}")
            hash_key = body.get("hash_key")
            cell = item.get(hash_key) if hash_key else None
            if isinstance(cell, dict):
                return [str(v) for v in cell.values()]
        except (TypeError, ValueError):
            pass
        return []
    return [v for k in _IDENTITY_KEYS if isinstance(v := body.get(k), str) and v]


def plan_violations(plan: dict[str, Any], block: dict[str, Any]) -> list[dict[str, Any]]:
    """Resources the plan would create/change/destroy that are not recognisably the Facies' own."""
    tokens, shared, out = _tokens(block), set(block.get("shared_resources") or []), []
    for rc in plan.get("resource_changes") or []:
        if rc.get("mode", "managed") != "managed":
            continue
        rtype, address = str(rc.get("type") or ""), str(rc.get("address") or "")
        change = rc.get("change") or {}
        actions = [a for a in (change.get("actions") or []) if a not in ("no-op", "read")]
        if not actions or rtype.startswith(_LOCAL_PREFIXES) or address in shared:
            continue
        values = _identity_values(rtype, change.get("after")) + _identity_values(rtype, change.get("before"))
        if not values:
            # Nothing nameable is known at plan time. A create whose identity derives from other
            # (checked) resources is fine; changing or destroying something unattributable is not.
            if "create" in actions and len(actions) == 1:
                continue
            reason = "its identity cannot be determined, and the plan would change or destroy it"
        elif any(tok in v for tok in tokens for v in values):
            continue
        else:
            reason = "it is not named for this Facies"
        out.append({"address": address, "type": rtype, "actions": actions,
                    "identity": sorted(set(values))[:4], "reason": reason})
    return out


def format_violations(hits: list[dict[str, Any]]) -> str:
    return "\n".join(
        f"  - {'/'.join(h['actions']):14s} {h['address']}"
        + (f"  ({', '.join(h['identity'])})" if h["identity"] else "") + f" — {h['reason']}"
        for h in hits)


def check_plan(plan: dict[str, Any], block: dict[str, Any]) -> None:
    """Raise RuntimeError when the plan reaches outside the Facies boundary."""
    hits = plan_violations(plan, block)
    if hits:
        raise RuntimeError(
            f"facies guard: this plan for {block['facies_id']} would touch resources outside the "
            "Facies boundary:\n" + format_violations(hits)
            + "\nNothing was applied. A Facies may only create, change or destroy resources named "
              f"for it (namespace '{block['registry_module_id']}'). Derive the name from the "
              "module's id, or — if sharing an existing resource is intended and reviewed — list "
              "the address under facies.shared_resources in stratabi-module.json.")
