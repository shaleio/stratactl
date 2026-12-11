"""The sandbox namespace guard (layers 1 and 5 of the sandbox guard rails), run by the sandbox runner.

Layer 1, namespace. Everything a sandbox deploy creates is

  named      <platform prefix>-<namespace>…, where the namespace is sbx_<form of the sandbox id>
             (S3 buckets: the same with hyphens);
  placed     roles and managed policies under the IAM path /strataci-sandbox/, every role with the
             sandbox permissions boundary and a trust policy for Lambda only;
  tagged     strata:sandbox = <sandbox id>, strata:sandbox-ns = <namespace>, strata:sandbox-nsh.

The runner injects these (`inject`: the module's `local.module_id`, the path and boundary of each role
and policy, the provider's default tags) and refuses a plan that reaches outside (`check_plan`),
before anything is applied. IAM enforces the same independently (the deploy role, the boundary).

Layer 5, hygiene. OpenTofu runs with the deploy session in its environment and nothing else
(`tofu_env`): no credential file in the module's folder, no container-credential endpoint, no build
environment. Only providers on an allow-list run (`check_providers`), and no provisioners
(`check_no_provisioners`): both would run arbitrary code with that session.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from strata import facies as facies_
from strata import sandbox

OVERRIDE_FILE = "zzzzzzzz_strataci_sandbox_override.tf"
PROVIDER_FILE = "zzzzzzzz_strataci_sandbox_provider.tf"
# StrataForge's re-namespacing file: the one override a sandbox bundle may ship (the runner's own
# override, written after it, decides the namespace either way).
ALLOWED_BUNDLE_OVERRIDES = {"facies_override.tf"}

# Providers a sandbox module may use. Not on the list: anything that reaches the network or runs
# commands while planning (http, external, dns, …) and every third-party provider.
ALLOWED_PROVIDERS = {"hashicorp/aws", "hashicorp/archive", "hashicorp/null", "hashicorp/random", "hashicorp/time",
                     "hashicorp/local", "hashicorp/tls"}
REGISTRY_HOSTS = {"registry.opentofu.org", "registry.terraform.io"}
# Who a sandbox role may trust: the services module code runs on (templates: Lambda only).
ROLE_TRUSTED_SERVICES = {"lambda.amazonaws.com"}
# Never in a sandbox, whatever they are called.
FORBIDDEN_TYPES = {
    "aws_iam_user", "aws_iam_user_policy", "aws_iam_user_policy_attachment", "aws_iam_access_key", "aws_iam_user_login_profile",
    "aws_iam_group", "aws_iam_group_policy", "aws_iam_group_policy_attachment", "aws_iam_group_membership",
    "aws_iam_user_group_membership", "aws_iam_openid_connect_provider", "aws_iam_saml_provider", "aws_iam_service_linked_role",
    "aws_iam_policy_attachment", "aws_lambda_function_url", "aws_iam_instance_profile",
}
# What OpenTofu inherits from the build: enough to run, nothing that identifies or authenticates.
_PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TMP", "TEMP", "USER", "SSL_CERT_FILE", "SSL_CERT_DIR",
             "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy", "TF_PLUGIN_CACHE_DIR")


@dataclass(frozen=True)
class Context:
    sandbox_id: str
    namespace: str
    platform_prefix: str
    boundary_arn: str
    owner: str
    iam_path: str = sandbox.IAM_PATH
    account_id: Optional[str] = None
    region: Optional[str] = None
    extra: dict = field(default_factory=dict)

    @property
    def hyphen(self) -> str:
        return sandbox.hyphen_namespace(self.namespace)

    @property
    def tags(self) -> dict[str, str]:
        return {t["Key"]: t["Value"] for t in sandbox.session_tags(self.sandbox_id, self.namespace)}

    @property
    def name_prefix(self) -> str:
        """Every name in the namespace starts with this (functions, roles, tables, log streams …)."""
        return f"{self.platform_prefix}-{self.namespace}"


def context(cfg: dict, m, owner: str) -> Context:
    """The namespace of a sandbox bundle, checked: a bundle from before the guard rails is refused."""
    ns = str((m.facies or {}).get("registry_module_id") or "")
    if not sandbox.is_guarded_namespace(ns):
        raise LegacySandbox(sandbox.legacy_message(m.module_id, ns, cfg["platform_prefix"], destroying=False))
    if not facies_.valid_sandbox_namespace(m.module_id, ns):
        raise RuntimeError(f"the bundle's namespace '{ns}' is not derived from its id {m.module_id}. Nothing was changed.")
    return Context(sandbox_id=m.module_id, namespace=ns, platform_prefix=cfg["platform_prefix"],
                   boundary_arn=cfg["boundary"], owner=owner, iam_path=cfg.get("iam_path") or sandbox.IAM_PATH,
                   account_id=cfg.get("account_id") or None, region=cfg.get("region") or None)


class LegacySandbox(RuntimeError):
    """A sandbox bundle built before the guard rails (outside the sandbox namespace)."""


# --------------------------------------------------------------------------- HCL scanning
def _base_files(tofu_dir: Path) -> list[Path]:
    return [p for p in sorted(tofu_dir.glob("*.tf")) if not _is_override(p.name) and p.name != PROVIDER_FILE]


def _is_override(name: str) -> bool:
    stem = name[:-len(".tf.json")] if name.endswith(".tf.json") else name[:-len(".tf")] if name.endswith(".tf") else None
    return stem is not None and (stem == "override" or stem.endswith("_override"))


def _blocks(text: str, header: re.Pattern) -> list[tuple[re.Match, str]]:
    """(header match, body) for each block whose header matches (braces counted, strings skipped)."""
    out = []
    for m in header.finditer(text):
        depth, i, in_str = 1, m.end(), False
        while i < len(text) and depth:
            ch = text[i]
            if in_str:
                if ch == "\\":
                    i += 1
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            i += 1
        out.append((m, text[m.end():i - 1]))
    return out


_LOCALS = re.compile(r'(?m)^\s*locals\s*\{')
_MODULE_ID = re.compile(r'(?m)^\s*module_id\s*=')
_IAM = re.compile(r'(?m)^\s*resource\s+"(aws_iam_role|aws_iam_policy)"\s+"([^"]+)"\s*\{')
_PROVIDER_AWS = re.compile(r'(?m)^\s*provider\s+"aws"\s*\{')
_ALIAS = re.compile(r'(?m)^\s*alias\s*=')
_PROVISIONER = re.compile(r'(?m)^\s*provisioner\s+"[^"]+"')


def check_bundle(tofu_dir: Path) -> None:
    """Before anything runs: no override files of the bundle's own (they could re-name, re-path or
    un-tag what the runner injects), and no provisioners anywhere in its OpenTofu."""
    foreign = sorted(p.name for p in tofu_dir.iterdir() if p.is_file() and _is_override(p.name)
                     and p.name not in ALLOWED_BUNDLE_OVERRIDES)
    if foreign:
        raise RuntimeError("sandbox guard: the bundle ships OpenTofu override files (" + ", ".join(foreign) + "). A sandbox's "
                           "names, IAM path, boundary and tags are set by the sandbox pipeline; remove them. Nothing was changed.")
    check_no_provisioners(tofu_dir)


def check_no_provisioners(tofu_dir: Path) -> None:
    hits = sorted({p.relative_to(tofu_dir).as_posix() for p in tofu_dir.rglob("*.tf")
                   if _PROVISIONER.search(p.read_text(encoding="utf-8", errors="replace"))})
    if hits:
        raise RuntimeError("sandbox guard: provisioners (local-exec, remote-exec, file) are not allowed in a sandbox: they "
                           "run commands with the deploy session, outside the plan checks. Found in: " + ", ".join(hits)
                           + ". Nothing was changed.")


def inject(tofu_dir: Path, ctx: Context) -> list[str]:
    """Write the runner's override (namespace, IAM path and boundary, default tags). Returns notes."""
    text = {p.name: p.read_text(encoding="utf-8", errors="replace") for p in _base_files(tofu_dir)}
    notes, parts = [], ["# Written by the StrataCI sandbox runner for this deploy: the sandbox's namespace, IAM path,",
                        "# permissions boundary and tags. OpenTofu merges it over the module's own definitions.", ""]
    q = json.dumps
    if any(_MODULE_ID.search(body) for t in text.values() for _, body in _blocks(t, _LOCALS)):
        parts += ["locals {", f"  module_id = {q(ctx.namespace)}", "}", ""]
    else:
        notes.append("the module has no local.module_id: every name must still be in the namespace "
                     f"({ctx.name_prefix}…), and the plan is checked for it")
    for t in text.values():
        for m, _ in _blocks(t, _IAM):
            rtype, name = m.group(1), m.group(2)
            parts += [f'resource "{rtype}" {q(name)} {{', f"  path = {q(ctx.iam_path)}"]
            if rtype == "aws_iam_role":
                parts.append(f"  permissions_boundary = {q(ctx.boundary_arn)}")
            parts += ["}", ""]
    tags = ["  default_tags {", "    tags = {", *[f"      {q(k)} = {q(v)}" for k, v in ctx.tags.items()], "    }", "  }"]
    unaliased = any(not _ALIAS.search(body) for t in text.values() for _, body in _blocks(t, _PROVIDER_AWS))
    if unaliased:
        parts += ['provider "aws" {', *tags, "}", ""]
    else:
        (tofu_dir / PROVIDER_FILE).write_text("\n".join(["# Written by the StrataCI sandbox runner.", 'provider "aws" {', *tags,
                                                          "}", ""]), encoding="utf-8")
    (tofu_dir / OVERRIDE_FILE).write_text("\n".join(parts), encoding="utf-8")
    return notes


# --------------------------------------------------------------------------- providers (after init)
_LOCK_PROVIDER = re.compile(r'(?m)^\s*provider\s+"([^"]+)"')


def providers_in_use(tofu_dir: Path) -> set[str]:
    found: set[str] = set()
    lock = tofu_dir / ".terraform.lock.hcl"
    if lock.is_file():
        found |= set(_LOCK_PROVIDER.findall(lock.read_text(encoding="utf-8", errors="replace")))
    root = tofu_dir / ".terraform" / "providers"
    if root.is_dir():
        for host in root.iterdir():
            for ns in (host.iterdir() if host.is_dir() else []):
                for typ in (ns.iterdir() if ns.is_dir() else []):
                    found.add(f"{host.name}/{ns.name}/{typ.name}")
    return found


def check_providers(tofu_dir: Path) -> None:
    bad = sorted(p for p in providers_in_use(tofu_dir)
                 if p.split("/", 1)[0] not in REGISTRY_HOSTS or p.split("/", 1)[-1] not in ALLOWED_PROVIDERS)
    if bad:
        raise RuntimeError("sandbox guard: a sandbox may use only these providers: " + ", ".join(sorted(ALLOWED_PROVIDERS))
                           + f". This one needs: {', '.join(bad)} (they would run with the deploy session while planning). "
                             "Nothing was planned or applied.")


# --------------------------------------------------------------------------- environment (layer 5)
def tofu_env(creds: dict, region: str) -> dict[str, str]:
    """OpenTofu's whole environment: the deploy session and what a process needs to run. The build's
    environment (job spec, container-credential endpoint, anything a launcher set) stays out."""
    env = {k: os.environ[k] for k in _PASS_ENV if os.environ.get(k)}
    env.update({
        "AWS_ACCESS_KEY_ID": creds["AccessKeyId"], "AWS_SECRET_ACCESS_KEY": creds["SecretAccessKey"],
        "AWS_SESSION_TOKEN": creds["SessionToken"], "AWS_REGION": region, "AWS_DEFAULT_REGION": region,
        "AWS_EC2_METADATA_DISABLED": "true", "TF_IN_AUTOMATION": "1", "TF_INPUT": "0",
    })
    return env


# --------------------------------------------------------------------------- the plan
def _tokens(ctx: Context) -> set[str]:
    return {ctx.namespace, ctx.hyphen}


def _principal_services(policy: Any) -> Optional[set[str]]:
    """The services a trust policy trusts, or None when it trusts anything but services."""
    try:
        doc = json.loads(policy) if isinstance(policy, str) else policy
        statements = doc.get("Statement") or []
        statements = statements if isinstance(statements, list) else [statements]
    except (TypeError, ValueError, AttributeError):
        return None
    out: set[str] = set()
    for st in statements:
        if st.get("Effect") != "Allow":
            continue
        principal = st.get("Principal")
        if not isinstance(principal, dict) or set(principal) - {"Service"}:
            return None
        svc = principal.get("Service")
        out |= set(svc if isinstance(svc, list) else [svc])
    return out


def _identity(rtype: str, body: Any) -> list[str]:
    """What names a resource: the Facies guard's attributes."""
    return facies_._identity_values(rtype, body)


def registry_problems(item_json: str, ctx: Context) -> list[str]:
    """A module-registry row written by a sandbox must describe only that sandbox: StrataBI calls the
    functions it lists (with its own role), so a row naming a platform function would make StrataBI
    call it for the sandbox's tiles."""
    try:
        item = json.loads(item_json)
    except (TypeError, ValueError):
        return ["the registry row is not JSON"]

    def s(attr: str) -> Optional[str]:
        cell = item.get(attr)
        return cell.get("S") if isinstance(cell, dict) else None

    def strings(attr: str) -> list[str]:
        cell = item.get(attr)
        return [x.get("S", "") for x in (cell.get("L") or [])] if isinstance(cell, dict) else []

    out = []
    if s("module_id") != ctx.namespace:
        out.append(f"its module_id is '{s('module_id')}', not the sandbox's namespace '{ctx.namespace}'")
    for name in strings("lambda_function_names"):
        if not name.startswith(ctx.name_prefix):
            out.append(f"it lists the function '{name}', outside the namespace ({ctx.name_prefix}…)")
    for arn in strings("lambda_arns"):
        m = re.match(r"^arn:aws[a-z-]*:lambda:([a-z0-9-]+):(\d{12}):function:([A-Za-z0-9_-]+)$", arn)
        if not m or not m.group(3).startswith(ctx.name_prefix) \
                or (ctx.region and m.group(1) != ctx.region) or (ctx.account_id and m.group(2) != ctx.account_id):
            out.append(f"it lists the function ARN '{arn}', not one of this sandbox's functions")
    key = s("module_s3_key")
    if key is not None and f"/{ctx.namespace}/" not in f"/{key}":
        out.append(f"its module_s3_key '{key}' is outside the namespace")
    sb = item.get("sandbox")
    owner = ((sb or {}).get("M") or {}).get("owner", {}).get("S") if isinstance(sb, dict) else None
    if owner != ctx.owner:
        out.append("it is not marked as this owner's sandbox (sandbox.owner), so StrataBI would show it to others")
    return out


def _is_registry_item(rtype: str, values: dict) -> bool:
    return rtype == "aws_dynamodb_table_item" and str(values.get("table_name") or "").endswith("_module_registry")


def plan_violations(plan: dict[str, Any], ctx: Context) -> list[dict[str, Any]]:
    tokens, out = _tokens(ctx), []

    def hit(rc, reason, identity=()):
        out.append({"address": rc.get("address"), "type": rc.get("type"),
                    "actions": [a for a in (rc.get("change") or {}).get("actions") or [] if a not in ("no-op", "read")],
                    "identity": sorted(set(identity))[:4], "reason": reason})

    for rc in plan.get("resource_changes") or []:
        if rc.get("mode", "managed") != "managed":
            continue
        rtype = str(rc.get("type") or "")
        change = rc.get("change") or {}
        actions = [a for a in change.get("actions") or [] if a not in ("no-op", "read")]
        if not actions:
            continue
        if rtype in FORBIDDEN_TYPES:
            hit(rc, "this resource type is never part of a sandbox")
            continue
        if rtype.startswith(facies_._LOCAL_PREFIXES):
            continue
        after = change.get("after") if isinstance(change.get("after"), dict) else {}
        unknown = change.get("after_unknown") if isinstance(change.get("after_unknown"), dict) else {}
        values = _identity(rtype, after) + _identity(rtype, change.get("before"))
        if not values:
            if actions != ["create"]:
                hit(rc, "its identity cannot be determined, and the plan would change or destroy it")
        elif not any(tok in v for tok in tokens for v in values):
            hit(rc, f"it is not named in the sandbox's namespace ({ctx.name_prefix}…)", values)
        if not ({"create", "update"} & set(actions)):
            continue
        if rtype in ("aws_iam_role", "aws_iam_policy") and not unknown.get("path") and after.get("path") != ctx.iam_path:
            hit(rc, f"its IAM path is '{after.get('path')}', not {ctx.iam_path}")
        if rtype == "aws_iam_role":
            if not unknown.get("permissions_boundary") and after.get("permissions_boundary") != ctx.boundary_arn:
                hit(rc, "it does not carry the sandbox permissions boundary")
            services = None if unknown.get("assume_role_policy") else _principal_services(after.get("assume_role_policy"))
            if services is None or not services or services - ROLE_TRUSTED_SERVICES:
                hit(rc, "its trust policy must name only " + ", ".join(sorted(ROLE_TRUSTED_SERVICES))
                    + " (and be known when planning)")
        if rtype == "aws_iam_role_policy_attachment" and not unknown.get("policy_arn"):
            arn = str(after.get("policy_arn") or "")
            if not (re.match(r"^arn:aws[a-z-]*:iam::aws:policy/", arn) or f":policy{ctx.iam_path}" in arn):
                hit(rc, f"it attaches '{arn}': only AWS managed policies and policies under {ctx.iam_path}")
        tags = after.get("tags_all")
        if isinstance(tags, dict) and unknown.get("tags_all") is not True:
            wrong = {k: tags.get(k) for k, v in ctx.tags.items() if tags.get(k) != v and not (unknown.get("tags_all") or {}).get(k)}
            if wrong:
                hit(rc, "it does not carry the sandbox's tags (" + ", ".join(f"{k}={v!r}" for k, v in wrong.items())
                    + "): use the default (unaliased) aws provider")
        if _is_registry_item(rtype, after) and isinstance(after.get("item"), str) and not unknown.get("item"):
            for p in registry_problems(after["item"], ctx):
                hit(rc, f"module registry row: {p}")
    return out


def provisioner_violations(plan: dict[str, Any]) -> list[str]:
    out: list[str] = []

    def walk(module: dict, prefix: str) -> None:
        for res in module.get("resources") or []:
            if res.get("provisioners"):
                out.append(prefix + str(res.get("address")))
        for name, call in (module.get("module_calls") or {}).items():
            walk((call or {}).get("module") or {}, f"{prefix}module.{name}.")

    walk(((plan.get("configuration") or {}).get("root_module")) or {}, "")
    return out


def check_plan(plan: dict[str, Any], ctx: Context) -> None:
    hits = plan_violations(plan, ctx)
    provs = provisioner_violations(plan)
    if not (hits or provs):
        return
    lines = [f"  - {'/'.join(h['actions']):14s} {h['address']}"
             + (f"  ({', '.join(h['identity'])})" if h["identity"] else "") + f" — {h['reason']}" for h in hits]
    lines += [f"  - {a} — provisioners are not allowed in a sandbox" for a in provs]
    raise RuntimeError(
        f"sandbox guard: this plan for {ctx.sandbox_id} reaches outside the sandbox's namespace:\n" + "\n".join(lines)
        + f"\nNothing was applied. A sandbox creates, changes and destroys only resources named {ctx.name_prefix}… "
          f"(S3 buckets {ctx.platform_prefix}-{ctx.hyphen}…), roles and policies under {ctx.iam_path} (roles with the "
          f"sandbox boundary, trusted by Lambda only), all tagged {sandbox.TAG_ID}={ctx.sandbox_id}. Derive every name from "
          "local.module_id and use the default aws provider: the sandbox pipeline sets both.")


def state_registry_items(state: dict[str, Any]) -> list[tuple[str, dict]]:
    """Module-registry rows in `tofu show -json` state output: [(address, values)]."""
    out: list[tuple[str, dict]] = []

    def walk(module: dict) -> None:
        for res in module.get("resources") or []:
            vals = res.get("values") or {}
            if res.get("mode", "managed") == "managed" and _is_registry_item(str(res.get("type")), vals):
                out.append((str(res.get("address")), vals))
        for child in module.get("child_modules") or []:
            walk(child)

    walk(((state.get("values") or {}).get("root_module")) or {})
    return out
