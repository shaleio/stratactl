"""The session policy for a sandbox deploy (layer 3 of the sandbox guard rails).

The runner always assumes the sandbox deploy role with a session policy built here, and with the
sandbox's id and namespace as session tags; it never runs code as the bare deploy role. The policy
grants the services the manifest declares, each on this sandbox's namespace only:

  * simple form (`"required_permissions": ["lambda", "iam"]`): every action of each named service,
    on the namespace (every ARN that carries it);
  * structured form (`{"service", "actions", "resources"}`): the declared actions, on the namespace
    (declared resources are not used: the namespace is the runner's to decide, not the bundle's);
  * empty: nothing beyond the sandbox's own state object and its lock.

Services outside SERVICES are not granted (the sandbox deploy role has none of them either). The
deploy role itself is narrower again (IAM conditions, the Deny list), and the effective rights are
the intersection: this policy cannot widen anything.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from strata import sandbox
from strata.artifacts.manifest import Manifest

SESSION_POLICY_MAX = 2048  # sts:AssumeRole Policy, plaintext characters

# The services a sandbox deploy may use (the sandbox deploy role has no others). The session
# policy grants them on resources whose ARN carries this sandbox's namespace, plus, per service,
# what is shared but row- or condition-scoped by the deploy role: the module registry (its own row
# only) and event-source mappings (to its own functions only).
SERVICES = ("lambda", "iam", "logs", "s3", "dynamodb", "sqs", "sns", "kinesis", "events")
SHARED = {
    "lambda": ["arn:{pt}:lambda:*:*:event-source-mapping:*"],
    "dynamodb": ["arn:{pt}:dynamodb:*:*:table/{p}_module_registry"],
}
# The runner puts tags on everything a sandbox creates (provider default_tags), so a service the
# manifest declares also gets the actions that tagging takes.
TAGGING: dict[str, list[str]] = {
    "lambda": ["lambda:TagResource", "lambda:ListTags"],
    "iam": ["iam:TagRole", "iam:TagPolicy", "iam:ListRoleTags", "iam:ListPolicyTags"],
    "logs": ["logs:TagResource", "logs:TagLogGroup", "logs:ListTagsForResource", "logs:ListTagsLogGroup"],
    "s3": ["s3:PutObjectTagging", "s3:GetObjectTagging", "s3:PutBucketTagging", "s3:GetBucketTagging"],
    "dynamodb": ["dynamodb:TagResource", "dynamodb:ListTagsOfResource"],
    "sqs": ["sqs:TagQueue", "sqs:ListQueueTags"],
    "sns": ["sns:TagResource", "sns:ListTagsForResource"],
    "kinesis": ["kinesis:AddTagsToStream", "kinesis:TagResource", "kinesis:ListTagsForStream"],
    "events": ["events:TagResource", "events:ListTagsForResource"],
}
# Reads OpenTofu makes while planning whatever the module declares (the role allows the same).
READS = ["iam:Get*", "iam:List*", "lambda:List*", "lambda:GetEventSourceMapping", "lambda:GetAccountSettings",
         "logs:DescribeLogGroups", "ec2:Describe*", "ssm:GetParameter*"]


@dataclass(frozen=True)
class Scope:
    sandbox_id: str
    namespace: str
    platform_prefix: str
    state_bucket: str
    lock_table: str
    state_key: str
    iam_path: str = sandbox.IAM_PATH
    partition: str = "aws"  # aws, aws-cn, aws-us-gov: from the bootstrap's sandbox config

    def resources(self, services) -> list[str]:
        """Every ARN that carries the namespace (each service's names derive from it; S3 buckets
        carry its hyphen form), then the shared, row- or condition-scoped resources."""
        pt = self.partition
        out = [f"arn:{pt}:*:*:*:*{self.namespace}*", f"arn:{pt}:*:*:*:*{sandbox.hyphen_namespace(self.namespace)}*"]
        for svc in services:
            out += [r.format(p=self.platform_prefix, pt=pt) for r in SHARED.get(svc, [])]
        return out


def _declared(m: Manifest) -> tuple[dict[str, list[str]], list[str]]:
    """{service: actions} the manifest declares, and what was left out (with why)."""
    out: dict[str, list[str]] = {}
    dropped: list[str] = []
    for entry in m.required_permissions or []:
        if isinstance(entry, str):
            svc = entry.strip().lower()
            if svc in SERVICES:
                out[svc] = [f"{svc}:*"]
            else:
                dropped.append(svc)
        elif isinstance(entry, dict):
            for action in entry.get("actions") or []:
                svc = str(action).split(":", 1)[0].lower()
                if svc not in SERVICES:
                    dropped.append(str(action))
                    continue
                acts = out.setdefault(svc, [])
                if f"{svc}:*" not in acts and action not in acts:
                    acts.append(str(action))
    return out, sorted(set(dropped))


def build(m: Manifest, scope: Scope) -> tuple[dict[str, Any], list[str]]:
    """(the session policy, the services or actions it left out)."""
    statements: list[dict[str, Any]] = [
        {"Sid": "State", "Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
         "Resource": f"arn:{scope.partition}:s3:::{scope.state_bucket}/{scope.state_key}"},
        {"Sid": "StateList", "Effect": "Allow", "Action": "s3:ListBucket", "Resource": f"arn:{scope.partition}:s3:::{scope.state_bucket}"},
        {"Sid": "StateLock", "Effect": "Allow",
         "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:DescribeTable"],
         "Resource": f"arn:{scope.partition}:dynamodb:*:*:table/{scope.lock_table}"},
        {"Sid": "StateKms", "Effect": "Allow", "Action": ["kms:Decrypt", "kms:GenerateDataKey"], "Resource": "*",
         "Condition": {"StringLike": {"kms:ViaService": "s3.*.amazonaws.com"}}},
    ]
    declared, dropped = _declared(m)
    if declared:
        statements.append({"Sid": "Reads", "Effect": "Allow", "Action": READS, "Resource": "*"})
        acts: list[str] = []
        for svc, actions in declared.items():
            acts += actions if actions == [f"{svc}:*"] else actions + [a for a in TAGGING[svc] if a not in actions]
        statements.append({"Sid": "InTheNamespace", "Effect": "Allow", "Action": acts, "Resource": scope.resources(declared)})
        if "lambda" in declared:  # Lambda encrypts a function's environment as the caller
            statements.append({"Sid": "FunctionEnvKms", "Effect": "Allow", "Action": ["kms:Encrypt", "kms:CreateGrant"], "Resource": "*",
                               "Condition": {"StringLike": {"kms:ViaService": "lambda.*.amazonaws.com"}}})
    return {"Version": "2012-10-17", "Statement": statements}, dropped


def policy_json(m: Manifest, scope: Scope) -> str:
    return json.dumps(build(m, scope)[0], separators=(",", ":"))
