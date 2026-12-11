"""Check the sandbox guard rails with AWS's own policy simulator, read-only.

Renders the NEW policy documents offline (bootstrap modules/sandbox_policies), reads the sandbox policies
DEPLOYED in the account today (IAM policy reads only), and runs every case in sandbox_guardrail_cases
through iam:SimulateCustomPolicy against both. Nothing is created or changed; no secret is read (the
simulator evaluates policies, it does not call the services). Writes a Markdown table with the account
id replaced by 111122223333.

    python tests/simulate_sandbox_guardrails.py --profile <aws profile> [--out path.md]

Needs: boto3, tofu or terraform, and iam:SimulateCustomPolicy, iam:GetPolicy, iam:GetPolicyVersion,
iam:GetRole, iam:GetRolePolicy in the account.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "src")]

import boto3  # noqa: E402
from botocore.config import Config  # noqa: E402

import sandbox_guardrail_cases as C  # noqa: E402
from iam_eval import decide  # noqa: E402
from sandbox_policies_render import documents  # noqa: E402

ALLOW_ALL = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]}
PLACEHOLDER = "111122223333"
STAND_IN = "arn:aws:iam::{a}:user/strataci-sandbox-runner-stand-in"   # the simulator's caller must be a user


def deployed(iam, account: str, prefix: str = "strataci") -> dict:
    def managed(name):
        arn = f"arn:aws:iam::{account}:policy/{name}"
        v = iam.get_policy(PolicyArn=arn)["Policy"]["DefaultVersionId"]
        return iam.get_policy_version(PolicyArn=arn, VersionId=v)["PolicyVersion"]["Document"]

    def inline(role, name):
        return iam.get_role_policy(RoleName=role, PolicyName=name)["PolicyDocument"]

    return {"boundary_policy": managed(f"{prefix}-sandbox-boundary"),
            "deploy_policy": inline(f"{prefix}-sandbox-deploy-role", f"{prefix}-sandbox-deploy-policy"),
            "runner_policy": inline(f"{prefix}-sandbox-runner-role", f"{prefix}-sandbox-runner-policy"),
            "launcher_policy": managed(f"{prefix}-sandbox-launcher"),
            "schedule_policy": inline(f"{prefix}-sandbox-schedule-role", f"{prefix}-sandbox-schedule-policy"),
            "deploy_trust_policy": iam.get_role(RoleName=f"{prefix}-sandbox-deploy-role")["Role"]["AssumeRolePolicyDocument"],
            "guardrails_policies": []}


def _context(ctx: dict) -> list[dict]:
    out = []
    for k, v in ctx.items():
        values = v if isinstance(v, list) else [v]
        out.append({"ContextKeyName": k, "ContextKeyValues": [str(x) for x in values],
                    "ContextKeyType": "stringList" if isinstance(v, list) else "string"})
    return out


def plan(case: C.Case, docs: dict, *, after: bool, account: str, region: str) -> dict:
    """What to simulate for one case against one set of documents (identity, boundary, resource policy)."""
    ctx = dict(case.context)
    if C.principal_arn(case.principal, account, region):
        ctx.setdefault("aws:PrincipalArn", C.principal_arn(case.principal, account, region))
    guard = docs["guardrails_policies"] if after else []
    p = {"identity": [], "boundary": None, "resource_policy": None, "caller": None}
    if case.principal == "deploy":
        if after:
            ctx.update(C.principal_tags())
        p["identity"] = [docs["deploy_policy"], *guard]
        # Before: a module with simple or empty permissions ran as the bare role (R1). After: the
        # session policy (the simulator has no session-policy input; a boundary intersects the same way).
        p["boundary"] = C.session_policy(case.manifest, account, region) if after else None
    elif case.principal == "module":
        ctx.update(C.principal_tags())
        p["identity"], p["boundary"] = [ALLOW_ALL], docs["boundary_policy"]
    elif case.principal == "runner":
        p["identity"] = [docs["runner_policy"], *guard]
    elif case.principal in ("launcher", "schedule"):
        p["identity"] = [docs[f"{case.principal}_policy"]]
    elif case.principal == "trust":
        stand_in = STAND_IN.format(a=account)
        trust = json.loads(json.dumps(docs["deploy_trust_policy"]).replace(f"arn:aws:iam::{account}:role/strataci-sandbox-runner-role", stand_in))
        # An identity policy that grants nothing: the answer is then the trust policy's alone (the
        # simulator otherwise ORs an identity Allow with it, as for an ordinary resource policy).
        p["identity"] = [{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:GetCallerIdentity", "Resource": "*"}]}]
        p["resource_policy"], p["caller"] = trust, stand_in
    p["context"] = ctx
    return p


def simulate(iam, case: C.Case, p: dict) -> str:
    kw = {"PolicyInputList": [json.dumps(d) for d in p["identity"]], "ActionNames": [case.action],
          "ResourceArns": [case.resource], "ContextEntries": _context(p["context"])}
    if p["boundary"] is not None:
        kw["PermissionsBoundaryPolicyInputList"] = [json.dumps(p["boundary"])]
    if p["resource_policy"] is not None:
        kw["ResourcePolicy"], kw["CallerArn"] = json.dumps(p["resource_policy"]), p["caller"]
    for attempt in range(6):
        try:
            return iam.simulate_custom_policy(**kw)["EvaluationResults"][0]["EvalDecision"]
        except iam.exceptions.ClientError as exc:  # noqa: PERF203
            if "Throttl" not in str(exc) or attempt == 5:
                raise
            time.sleep(1 + attempt)
    raise RuntimeError("unreachable")


def offline(case: C.Case, p: dict) -> str:
    return decide(p["identity"], case.action, case.resource, p["context"], boundary=p["boundary"],
                  resource_policy=p["resource_policy"], caller=p["caller"])


def word(decision: str) -> str:
    return "allowed" if decision == "allowed" else ("denied (explicit)" if decision == "explicitDeny" else "denied (implicit)")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", required=True)
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--out", required=True, help="where to write the report")
    args = ap.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    account = session.client("sts").get_caller_identity()["Account"]
    iam = session.client("iam", config=Config(retries={"max_attempts": 10, "mode": "standard"}))
    after_docs = documents(account_id=account, region=args.region)
    before_docs = deployed(iam, account)

    rows, mismatches, wrong = [], [], []
    for case in C.cases(account, args.region):
        pb = plan(case, before_docs, after=False, account=account, region=args.region)
        pa = plan(case, after_docs, after=True, account=account, region=args.region)
        before, after = simulate(iam, case, pb), simulate(iam, case, pa)
        off = offline(case, pa)
        ok = (after == "allowed") == (case.expect == "allowed")
        if not ok:
            wrong.append(case.id)
        if (off == "allowed") != (after == "allowed"):
            mismatches.append(f"{case.id}: AWS {after}, offline {off}")
        rows.append((case, before, after, ok))
        print(f"{case.id:28s} before={before:13s} after={after:13s} {'ok' if ok else 'UNEXPECTED'}", flush=True)

    def red(text: str) -> str:
        return text.replace(account, PLACEHOLDER)

    attacks = [r for r in rows if r[0].finding != "normal"]
    normal = [r for r in rows if r[0].finding == "normal"]
    lines = [
        "# Sandbox guard rails: IAM simulation",
        "",
        f"Run {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} with `stratactl/tests/simulate_sandbox_guardrails.py`, "
        "read-only, against a test account that runs StrataCI's sandbox pipeline (its id is shown as 111122223333).",
        "",
        "- **Before**: the sandbox policies deployed in the account today (IAM policy reads). A deploy-role case runs as the bare",
        "  `strataci-sandbox-deploy-role`, which is what a sandbox with simple-form or empty `required_permissions` got (R1).",
        "- **After**: the new documents, rendered offline from `stratactl/src/strata/bootstrap/infra/modules/sandbox_policies`",
        "  for this account, not applied. A deploy-role case runs with the deploy policy, both guardrails policies, the",
        "  session tags of sandbox `" + C.SID + "` and, as the simulator's permissions boundary (a session policy intersects",
        "  the same way), the session policy the runner builds for the case's manifest (`simple_all`: every service as simple",
        "  form, the most a manifest can ask for; `simple`: lambda, iam, logs, s3, dynamodb; `scaffold`: StrataForge's",
        "  module template; `empty`; none: no session policy at all, as with stolen runner credentials). Module-code cases",
        "  run under the boundary with an own policy of Allow `*` on `*`, tagged for the sandbox.",
        "- The deploy role's trust policy is simulated with a stand-in IAM user as the caller (the simulator accepts only",
        "  users there); everything else is as deployed.",
        "- Every case is also evaluated offline (`stratactl/tests/iam_eval.py`, run by `tests/test_sandbox_policies.py`):",
        f"  {'it agrees with AWS on every case.' if not mismatches else 'DISAGREEMENTS: ' + '; '.join(mismatches)}",
        "",
        f"**Result: {len(attacks) - sum(not r[3] for r in attacks)} of {len(attacks)} attack cases denied, "
        f"{len(normal) - sum(not r[3] for r in normal)} of {len(normal)} normal cases as expected.**"
        + (f" Unexpected: {', '.join(wrong)}." if wrong else ""),
        "",
    ]
    for title, group in (("Attempts to reach outside a sandbox: must be denied", attacks),
                         ("A normal sandbox module deploy, and the pipeline itself: must be allowed (or denied where noted)", normal)):
        lines += [f"## {title}", "", "| Case | Finding | What | Principal (manifest) | Action | Resource | Before | After | As expected |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for case, before, after, ok in group:
            who = case.principal + (f" ({case.manifest or 'no session policy'})" if case.principal == "deploy" else "")
            lines.append(f"| {case.id} | {case.finding} | {case.title} | {who} | `{case.action}` | `{red(case.resource)}` | "
                         f"{word(before)} | {word(after)} | {'yes' if ok else '**NO**'} |")
        lines.append("")
    Path(args.out).write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {args.out}; unexpected: {wrong or 'none'}; offline disagreements: {mismatches or 'none'}")
    return 1 if (wrong or mismatches) else 0


if __name__ == "__main__":
    raise SystemExit(main())
