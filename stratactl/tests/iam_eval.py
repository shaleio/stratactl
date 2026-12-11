"""A small offline IAM policy evaluator for the sandbox guard-rail tests.

It covers what the sandbox policies use: Action/NotAction, Resource/NotResource with * and ? wildcards,
policy variables (${aws:PrincipalTag/…} and the like, resolved from the request context), and the
condition operators String*/Arn* (with ForAnyValue:/ForAllValues: and …IfExists), Null and Bool.
Semantics follow AWS's documented evaluation logic; `tests/simulate_sandbox_guardrails.py` checks the
same cases against AWS's own simulator (iam:SimulateCustomPolicy).

    decide(identity=[...], action=..., resource=..., context={...}, boundary=..., session=...)
      -> "allowed" | "explicitDeny" | "implicitDeny"
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

_VAR = re.compile(r"\$\{([^}]+)\}")
_MISSING = "\x00missing\x00"


def _wild(pattern: str, value: str, *, ignore_case: bool) -> bool:
    rx = "^" + "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern) + "$"
    return re.match(rx, value, re.S | (re.I if ignore_case else 0)) is not None


def _ctx(context: dict) -> dict[str, list[str]]:
    return {k.lower(): ([str(x) for x in v] if isinstance(v, (list, tuple)) else [str(v)]) for k, v in (context or {}).items()}


def _subst(text: str, ctx: dict[str, list[str]]) -> str:
    def repl(m: re.Match) -> str:
        vals = ctx.get(m.group(1).lower())
        return vals[0] if vals else _MISSING
    return _VAR.sub(repl, text)


def _as_list(v: Any) -> list:
    return v if isinstance(v, list) else [v]


def _match_one(base: str, pattern: str, value: str) -> bool:
    if base in ("StringEquals", "ArnEquals"):
        return pattern == value
    if base in ("StringLike", "ArnLike"):
        return _wild(pattern, value, ignore_case=False)
    if base == "StringEqualsIgnoreCase":
        return pattern.lower() == value.lower()
    if base == "Bool":
        return pattern.lower() == value.lower()
    raise NotImplementedError(base)


_NEGATED = {"StringNotEquals": "StringEquals", "StringNotLike": "StringLike", "ArnNotEquals": "ArnEquals",
            "ArnNotLike": "ArnLike", "StringNotEqualsIgnoreCase": "StringEqualsIgnoreCase"}


def _condition(op: str, key: str, expected: Any, ctx: dict[str, list[str]]) -> bool:
    values = ctx.get(key.lower())
    if op == "Null":
        want_absent = str(_as_list(expected)[0]).lower() == "true"
        return (values is None) == want_absent
    set_op = None
    if op.startswith(("ForAnyValue:", "ForAllValues:")):
        set_op, op = op.split(":", 1)
    if_exists = op.endswith("IfExists")
    if if_exists:
        op = op[:-len("IfExists")]
    negated = op in _NEGATED
    base = _NEGATED.get(op, op)
    patterns = [_subst(str(p), ctx) for p in _as_list(expected)]

    def matches(v: str) -> bool:
        hit = any(_match_one(base, p, v) for p in patterns)
        return not hit if negated else hit

    if values is None:
        if set_op == "ForAnyValue":
            return False
        if set_op == "ForAllValues":
            return True
        return True if (if_exists or negated) else False
    if set_op == "ForAnyValue":
        return any(matches(v) for v in values)
    if set_op == "ForAllValues":
        return all(matches(v) for v in values)
    return matches(values[0]) if len(values) == 1 else any(matches(v) for v in values)


def _statement_applies(st: dict, action: str, resource: str, ctx: dict[str, list[str]]) -> bool:
    if "Action" in st:
        if not any(_wild(a, action, ignore_case=True) for a in _as_list(st["Action"])):
            return False
    elif "NotAction" in st:
        if any(_wild(a, action, ignore_case=True) for a in _as_list(st["NotAction"])):
            return False
    if "Resource" in st:
        if not any(_wild(_subst(r, ctx), resource, ignore_case=False) for r in _as_list(st["Resource"])):
            return False
    elif "NotResource" in st:
        if any(_wild(_subst(r, ctx), resource, ignore_case=False) for r in _as_list(st["NotResource"])):
            return False
    for op, kv in (st.get("Condition") or {}).items():
        for key, expected in kv.items():
            if not _condition(op, key, expected, ctx):
                return False
    return True


def _statements(policies: Iterable[dict]) -> list[dict]:
    out = []
    for p in policies:
        sts = p.get("Statement") or []
        out += sts if isinstance(sts, list) else [sts]
    return out


def _principal_matches(st: dict, caller: Optional[str]) -> bool:
    principal = st.get("Principal")
    if principal is None:
        return True
    if principal == "*":
        return True
    aws = _as_list(principal.get("AWS", [])) if isinstance(principal, dict) else []
    return bool(caller) and any(a == caller or a == "*" for a in aws)


def decide(identity: list[dict], action: str, resource: str, context: Optional[dict] = None, *,
           boundary: Optional[dict] = None, session: Optional[dict] = None,
           resource_policy: Optional[dict] = None, caller: Optional[str] = None) -> str:
    ctx = _ctx(context or {})
    layers = [identity] + ([[boundary]] if boundary else []) + ([[session]] if session else [])
    every = _statements([p for layer in layers for p in layer])
    rp = [s for s in _statements([resource_policy]) if _principal_matches(s, caller)] if resource_policy else []
    if any(s.get("Effect") == "Deny" and _statement_applies(s, action, resource, ctx) for s in every + rp):
        return "explicitDeny"
    allowed = [any(s.get("Effect") == "Allow" and _statement_applies(s, action, resource, ctx) for s in _statements(layer))
               for layer in layers]
    if resource_policy is not None:
        # A role's trust policy must allow the caller, whatever the caller's own policies say; one that
        # names the caller (same account) needs no identity allow besides.
        trusted = any(s.get("Effect") == "Allow" and _statement_applies(s, action, resource, ctx) for s in rp)
        return "allowed" if trusted else "implicitDeny"
    return "allowed" if all(allowed) else "implicitDeny"
