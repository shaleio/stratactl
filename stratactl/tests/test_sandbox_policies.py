"""The sandbox guard-rail policy documents (bootstrap modules/sandbox_policies), rendered offline and checked:
sizes within IAM's limits, the shape of each layer, and every case in sandbox_guardrail_cases (each attack
denied, a normal sandbox deploy allowed) through tests/iam_eval.py.
Needs tofu or terraform on PATH (no provider, no network); skipped otherwise.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import unittest

import sandbox_guardrail_cases as C
from iam_eval import decide
from sandbox_policies_render import documents, tofu_bin
from strata import sandbox

ALLOW_ALL = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]}
WRITE_VERB = re.compile(r":(Put|Delete|Update|Create|Attach|Detach|Tag|Untag|Pass|Set|Add|Remove|Invoke|Publish|Start|\*)", re.I)


def evaluate(case: C.Case, docs: dict) -> str:
    ctx = dict(case.context)
    if C.principal_arn(case.principal):
        ctx.setdefault("aws:PrincipalArn", C.principal_arn(case.principal))
    guardrails = docs["guardrails_policies"]
    if case.principal == "deploy":
        ctx.update(C.principal_tags())
        return decide([docs["deploy_policy"], *guardrails], case.action, case.resource, ctx, session=C.session_policy(case.manifest))
    if case.principal == "module":
        ctx.update(C.principal_tags())
        return decide([ALLOW_ALL], case.action, case.resource, ctx, boundary=docs["boundary_policy"])
    if case.principal == "runner":
        return decide([docs["runner_policy"], *guardrails], case.action, case.resource, ctx)
    if case.principal == "launcher":
        return decide([docs["launcher_policy"]], case.action, case.resource, ctx)
    if case.principal == "schedule":
        return decide([docs["schedule_policy"]], case.action, case.resource, ctx)
    if case.principal == "trust":
        return decide([docs["runner_policy"], *guardrails], case.action, case.resource, ctx,
                      resource_policy=docs["deploy_trust_policy"], caller=C.arns()["runner_role"])
    raise ValueError(case.principal)


def _statements(doc: dict) -> list[dict]:
    return doc["Statement"]


def _actions(st: dict) -> list[str]:
    a = st.get("Action", [])
    return a if isinstance(a, list) else [a]


@unittest.skipUnless(tofu_bin(), "needs tofu or terraform")
class PolicyDocumentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = documents()
        cls.raw = cls.docs["_raw"]

    def test_every_attack_case_is_denied_and_a_normal_deploy_is_allowed(self):
        wrong = []
        for case in C.cases():
            got = evaluate(case, self.docs)
            ok = (got == "allowed") if case.expect == "allowed" else (got != "allowed")
            if not ok:
                wrong.append(f"{case.id} ({case.title}): expected {case.expect}, got {got}")
        self.assertEqual(wrong, [], "\n".join(wrong))
        self.assertGreaterEqual(sum(c.expect == "denied" for c in C.cases()), 40)

    def test_sizes_fit_iam(self):
        self.assertLessEqual(len(self.raw["boundary_policy"]), 6144)                  # managed policy
        for p in self.raw["guardrails_policies"]:
            self.assertLessEqual(len(p), 6144)
        self.assertLessEqual(len(self.raw["launcher_policy"]), 6144)
        self.assertLessEqual(len(self.raw["deploy_policy"]) + len(self.raw["runner_policy"]), 10240 * 2)
        self.assertLessEqual(len(self.raw["deploy_policy"]), 10240)                    # inline, per role
        self.assertLessEqual(len(self.raw["schedule_policy"]), 10240)
        for p in self.raw["scp_examples"]:
            self.assertLessEqual(len(p), 5120)                                         # SCP
        for name in ("simple_all", "scaffold"):
            self.assertLessEqual(len(json.dumps(C.session_policy(name), separators=(",", ":"))), 2048, name)

    def test_the_boundary_scopes_module_code_to_its_namespace(self):
        allows = [s for s in _statements(self.docs["boundary_policy"]) if s["Effect"] == "Allow"]
        on_everything = {s["Sid"]: s for s in allows if s["Resource"] == "*"}
        self.assertEqual(set(on_everything), {"SecretsTaggedForThisSandbox", "KmsOnlyThroughListedServices",
                                              "TelemetryNetworkingModels", "DataReads"})
        for sid in ("SecretsTaggedForThisSandbox", "KmsOnlyThroughListedServices"):
            self.assertIn("Condition", on_everything[sid])
        self.assertEqual(on_everything["KmsOnlyThroughListedServices"]["Condition"],
                         {"StringLike": {"kms:ViaService": ["secretsmanager.us-east-1.amazonaws.com"]}})
        reads = set(_actions(on_everything["DataReads"]))
        self.assertFalse({a for a in reads if a.startswith(("s3:Put", "s3:Delete", "dynamodb:", "lambda:", "iam:", "secretsmanager:"))})
        own = next(s for s in allows if s["Sid"] == "OwnResources")
        for r in own["Resource"]:
            self.assertRegex(r, r"\$\{aws:PrincipalTag/strata:sandbox-nsh?\}")
        denies = {s["Sid"] for s in _statements(self.docs["boundary_policy"]) if s["Effect"] == "Deny"}
        self.assertTrue({"NeverFromASandbox", "PlatformAndStrataCITables", "PlatformSettingsContentAndStrataCI",
                         "InvokeOnlyTheNamespaceAndTheStatusWriter"} <= denies)
        invoke = next(s for s in _statements(self.docs["boundary_policy"]) if s["Sid"] == "InvokeOnlyTheNamespaceAndTheStatusWriter")
        self.assertIn("arn:aws:lambda:us-east-1:111122223333:function:stratabi-status-writer", invoke["NotResource"])

    def test_data_reads_and_kms_services_are_settings(self):
        off = documents(data_reads=False, kms_via=("secretsmanager", "s3"))
        sids = {s["Sid"] for s in _statements(off["boundary_policy"])}
        self.assertNotIn("DataReads", sids)
        self.assertNotIn("AthenaResults", sids)
        kms = next(s for s in _statements(off["boundary_policy"]) if s["Sid"] == "KmsOnlyThroughListedServices")
        self.assertEqual(kms["Condition"]["StringLike"]["kms:ViaService"],
                         ["secretsmanager.us-east-1.amazonaws.com", "s3.us-east-1.amazonaws.com"])

    def test_the_deploy_role_writes_only_through_its_session_tags(self):
        for st in _statements(self.docs["deploy_policy"]):
            if st["Effect"] != "Allow" or not any(WRITE_VERB.search(a) for a in _actions(st)):
                continue
            text = json.dumps(st)
            # KMS through S3 or Lambda happens only inside a call the role may make (its own state
            # object; creating or updating its own namespace's functions), which names the tags.
            scoped = "${aws:PrincipalTag/strata:sandbox" in text or st["Sid"] in (
                "EncryptedObjectsThroughS3", "FunctionEnvironmentsThroughLambda", "TagEventSourceMappings")
            self.assertTrue(scoped, f"{st['Sid']} writes without naming the sandbox's session tags")
        passrole = next(s for s in _statements(self.docs["deploy_policy"]) if "iam:PassRole" in _actions(s) and s["Effect"] == "Allow")
        self.assertEqual(passrole["Condition"], {"StringEquals": {"iam:PassedToService": "lambda.amazonaws.com"}})
        self.assertIn("role/strataci-sandbox/", passrole["Resource"])
        trust = self.docs["deploy_trust_policy"]["Statement"][0]
        self.assertEqual(trust["Principal"], {"AWS": "arn:aws:iam::111122223333:role/strataci-sandbox-runner-role"})
        self.assertEqual(trust["Condition"]["StringLike"]["aws:RequestTag/strata:sandbox-ns"], "sbx_*")

    def test_the_deny_list_names_the_platforms_critical_pieces(self):
        text = json.dumps(self.docs["guardrails_policies"])
        for piece in ("table/stratabi_roles*", "table/stratabi_user_roles*", "table/stratabi_source_registry*",
                      "table/stratabi_module_registry*", "stratabi-system-111122223333/system/*",
                      "policy/strataci-sandbox-boundary", "role/strataci-sandbox/*", "strataci_install_registry",
                      "sandbox/config.json", "sandbox/bundles/*", "function:stratabi-status-writer"):
            self.assertIn(piece, text, piece)
        roles = next(s for p in self.docs["guardrails_policies"] for s in p["Statement"] if s["Sid"] == "RolesOnlyOnTheSandboxPath")
        self.assertTrue({"iam:PassRole", "iam:DeleteRole", "iam:PutRolePermissionsBoundary"} <= set(roles["Action"]))
        self.assertEqual(roles["NotResource"], ["arn:aws:iam::111122223333:role/strataci-sandbox/*"])

    def test_the_published_scp_example_is_the_rendered_one(self):
        """strataci-runner/examples/sandbox-guardrails-scp.example.json is what the bootstrap renders for the
        placeholder account: regenerate it when the Deny list changes (it went stale after R6/R7)."""
        example = Path(__file__).resolve().parents[2] / "strataci-runner" / "examples" / "sandbox-guardrails-scp.example.json"
        self.assertEqual(json.loads(example.read_text(encoding="utf-8"))["policies"], self.docs["scp_examples"])

    def test_the_example_scps_carry_the_whole_deny_list_for_sandbox_principals_only(self):
        guard = [s["Sid"] for p in self.docs["guardrails_policies"] for s in p["Statement"]]
        scp = [s for p in self.docs["scp_examples"] for s in p["Statement"]]
        self.assertEqual([s["Sid"] for s in scp], guard)
        for s in scp:
            self.assertEqual(s["Effect"], "Deny")
            self.assertIn("role/strataci-sandbox/*", json.dumps(s["Condition"]["ArnLike"]["aws:PrincipalArn"]))

    def test_builds_start_with_the_job_spec_only(self):
        self.assertEqual(tuple(self.raw["launcher_overrides"]), sandbox.LAUNCHER_OVERRIDES)
        launcher = _statements(self.docs["launcher_policy"])
        names = next(s for s in launcher if s["Sid"] == "OnlyTheJobSpecOverrides")
        self.assertEqual(tuple(names["Condition"]["ForAnyValue:StringNotEquals"]["codebuild:environment.environmentVariables.name"]),
                         sandbox.LAUNCHER_OVERRIDES)
        nulls = {k for s in launcher for k in (s.get("Condition") or {}).get("Null", {})}
        self.assertTrue({"codebuild:source.buildspec", "codebuild:environment.image", "codebuild:serviceRole"} <= nulls)
        schedule = _statements(self.docs["schedule_policy"])
        only = next(s for s in schedule if s["Sid"] == "OnlyTheActionOverride")
        self.assertEqual(only["Condition"]["ForAnyValue:StringNotEquals"]["codebuild:environment.environmentVariables.name"],
                         list(sandbox.SCHEDULE_OVERRIDES))

    def test_detection_patterns_and_config_rule(self):
        pats = self.docs["detection_patterns"]
        self.assertEqual(set(pats), {"iam_outside_the_namespace", "platform_writes", "sandbox_build_overrides"})
        builds = pats["sandbox_build_overrides"]["detail"]
        self.assertIn("strataci-sandbox", builds["requestParameters"]["projectName"])
        self.assertIn({"requestParameters": {"buildspecOverride": [{"exists": True}]}}, builds["$or"])
        self.assertIn({"errorCode": [{"exists": True}]}, pats["iam_outside_the_namespace"]["detail"]["$or"])
        self.assertIn('configuration.path == "/strataci-sandbox/"', self.raw["config_guard_rule"])
        self.assertIn("policy/strataci-sandbox-boundary", self.raw["config_guard_rule"])


if __name__ == "__main__":
    unittest.main()
