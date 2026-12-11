"""Plan guard: refuse an apply that would destroy or replace load-bearing infrastructure.

Reads ``tofu show -json <planfile>`` output. Any resource of a protected type whose planned
actions include ``delete`` (a destroy, or a replace = delete+create) blocks the apply unless
explicitly allowed. Used by the StrataCI runner before every install/update apply, and by
``stratactl plan-guard`` for bring-your-own CI/CD pipelines.

Normal upgrade churn is NOT protected: task definitions, Lambda code, image builds
(null_resource), IAM policies, S3 objects and table items replace freely.
"""

from __future__ import annotations

import json
from typing import Any

PROTECTED_TYPES = frozenset({
    # networking / ingress
    "aws_vpc", "aws_subnet", "aws_security_group", "aws_route_table", "aws_internet_gateway",
    "aws_nat_gateway", "aws_eip",
    "aws_lb", "aws_lb_listener", "aws_lb_target_group",
    # compute surface users hit
    "aws_ecs_cluster", "aws_ecs_service",
    # data + identity
    "aws_s3_bucket", "aws_dynamodb_table", "aws_glue_catalog_database", "aws_kms_key",
    "aws_cognito_user_pool", "aws_ecr_repository", "aws_efs_file_system", "aws_db_instance",
})


def destructive_changes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Protected resources the plan would delete or replace."""
    hits = []
    for rc in plan.get("resource_changes") or []:
        if rc.get("mode", "managed") != "managed" or rc.get("type") not in PROTECTED_TYPES:
            continue
        actions = (rc.get("change") or {}).get("actions") or []
        if "delete" not in actions:
            continue
        hits.append({
            "address": rc.get("address"),
            "type": rc.get("type"),
            "action": "replace" if "create" in actions else "destroy",
            "reasons": [".".join(str(p) for p in path) for path in
                        (rc.get("change") or {}).get("replace_paths") or []],
        })
    return hits


def format_report(hits: list[dict[str, Any]]) -> str:
    lines = []
    for h in hits:
        why = f"  (forced by: {', '.join(h['reasons'])})" if h["reasons"] else ""
        lines.append(f"  - {h['action']:7s} {h['address']}{why}")
    return "\n".join(lines)


def check(plan: dict[str, Any], *, allow_replace: bool = False) -> list[dict[str, Any]]:
    """Raise RuntimeError when the plan is destructive and not allowed; return the hits."""
    hits = destructive_changes(plan)
    if hits and not allow_replace:
        raise RuntimeError(
            "plan guard: this plan would destroy or replace protected infrastructure:\n"
            + format_report(hits)
            + "\nNothing was applied. If this is intended, re-run with --allow-replace. If not, "
              "check the environment config (`stratactl env show`) — a changed vpc_id/subnet "
              "is the usual cause."
        )
    return hits


def check_file(path: str, *, allow_replace: bool = False) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        return check(json.load(f), allow_replace=allow_replace)


# ---------------------------------------------------------------------------
# Lambda functions outside the deployment
# ---------------------------------------------------------------------------
# StrataBI invokes only its deployment's functions, <name_prefix>-* (its task role's policy and a check in the app
# before every invoke): a module tile reaches a function through the module registry, and the registry is not a way to
# reach anything else. Every module template names its functions <name_prefix>-<module_id>-<function>. A plan that
# creates or changes a function named otherwise is refused here, so a module cannot ship one by accident.

def name_prefix_of(plan: dict[str, Any], default: str = "stratabi") -> str:
    """The deployment's name_prefix as the plan's root variables give it, else the default."""
    value = ((plan.get("variables") or {}).get("name_prefix") or {}).get("value")
    return value if isinstance(value, str) and value else default


def foreign_functions(plan: dict[str, Any], *, name_prefix: str | None = None) -> list[dict[str, Any]]:
    """Lambda functions the plan would create or change whose name is not <name_prefix>-…, or not known at plan time."""
    prefix = f"{name_prefix or name_prefix_of(plan)}-"
    hits = []
    for rc in plan.get("resource_changes") or []:
        if rc.get("mode", "managed") != "managed" or rc.get("type") != "aws_lambda_function":
            continue
        change = rc.get("change") or {}
        if not any(a in ("create", "update") for a in change.get("actions") or []):
            continue
        name = (change.get("after") or {}).get("function_name")
        if isinstance(name, str) and name.startswith(prefix):
            continue
        unknown = not isinstance(name, str) or bool((change.get("after_unknown") or {}).get("function_name"))
        hits.append({"address": rc.get("address"), "name": name if isinstance(name, str) else None,
                     "reason": "its name is not known at plan time" if unknown else f"it is not named {prefix}…"})
    return hits


def format_functions(hits: list[dict[str, Any]]) -> str:
    return "\n".join(f"  - {h['address']}" + (f" ({h['name']})" if h["name"] else "") + f": {h['reason']}" for h in hits)


def check_functions(plan: dict[str, Any], *, allow_foreign: bool = False,
                    name_prefix: str | None = None) -> list[dict[str, Any]]:
    """Raise RuntimeError when the plan would create or change a function outside the deployment; return the hits."""
    hits = foreign_functions(plan, name_prefix=name_prefix)
    if hits and not allow_foreign:
        prefix = name_prefix or name_prefix_of(plan)
        raise RuntimeError(
            f"plan guard: StrataBI calls only this deployment's functions ({prefix}-*), and this plan would create "
            "or change Lambda functions outside it:\n" + format_functions(hits)
            + f"\nNothing was applied. Name every function {prefix}-<module_id>-<function> (the module templates do). "
              "To deploy them anyway, set STRATA_ALLOW_FOREIGN_FUNCTIONS=1 on the StrataCI runner, or pass "
              "--allow-foreign-functions to `stratactl env plan-guard`: StrataBI will still not call them unless "
              "an operator lists them in its extra_invoke_functions."
        )
    return hits
