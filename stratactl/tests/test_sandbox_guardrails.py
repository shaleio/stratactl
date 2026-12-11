"""The sandbox runner's guard rails (TRUST-MODEL.md, "Sandbox guard rails"), without AWS or tofu:

  layer 1  the namespace: its grammar, what the runner injects, and the plan it refuses;
  layer 3  the session policy: always built, from the manifest, on the namespace; never the bare role;
  layer 5  hygiene: providers, provisioners, override files, the build's overrides, the bundle's
           location, legacy (pre-guard-rails) bundles told apart.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sandbox_guardrail_cases as C
from strata import facies, sandbox
from strata.artifacts import manifest
from strata.errors import ManifestError
from strata.runner import sandbox_guard as guard
from strata.runner import sandbox_runner, sandbox_session

SID, NS, NSH = C.SID, C.NS, C.NSH
BOUNDARY = "arn:aws:iam::111122223333:policy/strataci-sandbox-boundary"
CFG = {"platform_prefix": "stratabi", "boundary": BOUNDARY, "iam_path": "/strataci-sandbox/", "account_id": "111122223333",
       "region": "us-east-1", "bucket": "strataci-111122223333-us-east-1", "locks": "strataci_tf_locks", "table": "t",
       "deploy_role_arn": "arn:aws:iam::111122223333:role/strataci-sandbox-deploy-role", "max_ttl": "24"}
CTX = guard.Context(sandbox_id=SID, namespace=NS, platform_prefix="stratabi", boundary_arn=BOUNDARY, owner="dana",
                    account_id="111122223333", region="us-east-1")

MAIN_TF = '''terraform {
  backend "s3" {}
}
provider "aws" {
  region = var.aws_region != "" ? var.aws_region : null
}
locals {
  module_id = "sales_demo"
  fns       = { hello = 1 }
}
resource "aws_iam_role" "fn" {
  for_each             = local.fns
  name                 = "${var.name_prefix}-${local.module_id}-${each.key}"
  permissions_boundary = var.permissions_boundary
  assume_role_policy   = jsonencode({ Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }] })
}
resource "aws_iam_policy" "extra" {
  name   = "${var.name_prefix}-${local.module_id}-extra"
  policy = "{}"
}
'''


def sandbox_manifest(ns: str = NS, perms=None) -> manifest.Manifest:
    return manifest.validate({
        "module_id": SID, "version": "0.1.0", "entrypoint": "tofu", "state_key": f"sandbox/stratabi/{SID}/terraform.tfstate",
        "supports_destroy": True, "required_permissions": perms if perms is not None else C.SIMPLE_NORMAL,
        "facies": {"facies_id": SID, "origin_module_id": "sales_demo", "registry_module_id": ns},
        "sandbox": {"owner": "dana", "ttl_hours": 8}})


def rc(rtype, address, after, actions=("create",), unknown=None, before=None):
    return {"address": address, "mode": "managed", "type": rtype,
            "change": {"actions": list(actions), "after": after, "after_unknown": unknown or {}, "before": before}}


def good_tags():
    return {"strata:sandbox": SID, "strata:sandbox-ns": NS, "strata:sandbox-nsh": NSH}


def registry_item(**over):
    item = {"module_id": {"S": NS}, "status": {"S": "active"}, "module_s3_key": {"S": f"analyst/modules/{NS}/module.json"},
            "lambda_function_names": {"L": [{"S": f"stratabi-{NS}-hello"}]},
            "lambda_arns": {"L": [{"S": f"arn:aws:lambda:us-east-1:111122223333:function:stratabi-{NS}-hello"}]},
            "sandbox": {"M": {"owner": {"S": "dana"}, "expires_at": {"N": "1"}}}}
    item.update(over)
    return json.dumps(item)


def good_plan():
    return {"resource_changes": [
        rc("aws_lambda_function", "aws_lambda_function.fn[\"hello\"]", {"function_name": f"stratabi-{NS}-hello", "tags_all": good_tags()}),
        rc("aws_iam_role", "aws_iam_role.fn[\"hello\"]",
           {"name": f"stratabi-{NS}-hello", "path": "/strataci-sandbox/", "permissions_boundary": BOUNDARY, "tags_all": good_tags(),
            "assume_role_policy": json.dumps({"Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
                                                             "Action": "sts:AssumeRole"}]})}),
        rc("aws_iam_role_policy_attachment", "aws_iam_role_policy_attachment.logs",
           {"role": f"stratabi-{NS}-hello", "policy_arn": "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"}),
        rc("aws_cloudwatch_log_group", "aws_cloudwatch_log_group.fn", {"name": f"/aws/lambda/stratabi-{NS}-hello", "tags_all": good_tags()}),
        rc("aws_s3_object", "aws_s3_object.module_json",
           {"bucket": "stratabi-system-111122223333", "key": f"analyst/modules/{NS}/module.json", "tags_all": good_tags()}),
        rc("aws_dynamodb_table_item", "aws_dynamodb_table_item.registry",
           {"table_name": "stratabi_module_registry", "hash_key": "module_id", "item": None}, unknown={"item": True}),
        rc("aws_lambda_layer_version", "aws_lambda_layer_version.dep[\"x\"]", {"layer_name": f"stratabi-{NS}-x"}, actions=("delete", "create")),
    ], "configuration": {"root_module": {"resources": [{"address": "aws_lambda_function.fn"}]}}}


class NamespaceTest(unittest.TestCase):
    """Layer 1."""

    def test_the_namespace_is_sbx_and_a_form_of_the_sandbox_id(self):
        self.assertEqual(facies.sandbox_namespace(SID), NS)
        self.assertTrue(facies.valid_sandbox_namespace(SID, NS))
        short = facies.sandbox_namespace(SID, max_len=24)
        self.assertTrue(short.startswith("sbx_") and len(short) <= 24 and facies.valid_sandbox_namespace(SID, short))
        self.assertFalse(facies.valid_sandbox_namespace(SID, SID))
        self.assertFalse(facies.valid_sandbox_namespace(SID, "sbx_stratalake"))
        self.assertEqual(sandbox.hyphen_namespace(NS), NSH)

    def test_the_manifest_accepts_sbx_only_for_sandboxes(self):
        self.assertEqual(sandbox_manifest().facies["registry_module_id"], NS)
        legacy = sandbox_manifest(ns=SID)                          # still parses: the runner explains it
        self.assertFalse(sandbox.is_guarded_namespace(legacy.facies["registry_module_id"]))
        with self.assertRaises(ManifestError):                     # an ordinary Facies never uses sbx_
            manifest.validate({"module_id": SID, "version": "1", "entrypoint": "tofu", "state_key": f"facies/x/{SID}/terraform.tfstate",
                               "facies": {"facies_id": SID, "origin_module_id": "sales_demo", "registry_module_id": NS}})

    def test_a_bundle_from_before_the_guard_rails_is_refused_with_what_to_do(self):
        with self.assertRaises(guard.LegacySandbox) as cm:
            guard.context(CFG, sandbox_manifest(ns=SID), "dana")
        text = str(cm.exception)
        for words in ("old sandbox namespace", "stratabi-sbx_", "/strataci-sandbox/", "NEW sandbox", "without --into", "Nothing was deployed"):
            self.assertIn(words, text)
        self.assertIn("administrator removes it", sandbox.legacy_message(SID, SID, "stratabi", destroying=True))
        ctx = guard.context(CFG, sandbox_manifest(), "dana")
        self.assertEqual((ctx.namespace, ctx.name_prefix, ctx.hyphen), (NS, f"stratabi-{NS}", NSH))

    def test_the_runner_injects_the_namespace_path_boundary_and_tags(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "main.tf").write_text(MAIN_TF, encoding="utf-8")
            Path(d, "facies_override.tf").write_text('locals {\n  module_id = "sbx_whatever"\n}\n', encoding="utf-8")
            guard.check_bundle(Path(d))
            self.assertEqual(guard.inject(Path(d), CTX), [])
            text = Path(d, guard.OVERRIDE_FILE).read_text(encoding="utf-8")
            self.assertFalse(Path(d, guard.PROVIDER_FILE).exists())       # merged into the module's own provider
            self.assertGreater(guard.OVERRIDE_FILE, "facies_override.tf")  # loaded after StrataForge's
        self.assertIn(f'module_id = "{NS}"', text)
        self.assertIn('resource "aws_iam_role" "fn" {\n  path = "/strataci-sandbox/"\n  permissions_boundary = "' + BOUNDARY, text)
        self.assertIn('resource "aws_iam_policy" "extra" {\n  path = "/strataci-sandbox/"\n}', text)
        for k, v in good_tags().items():
            self.assertIn(f'"{k}" = "{v}"', text)

    def test_without_an_aws_provider_block_the_runner_adds_one(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "main.tf").write_text('provider "aws" {\n  alias = "east"\n}\nlocals {\n  x = 1\n}\n', encoding="utf-8")
            notes = guard.inject(Path(d), CTX)
            self.assertIn("default_tags", Path(d, guard.PROVIDER_FILE).read_text(encoding="utf-8"))
            self.assertNotIn("module_id", Path(d, guard.OVERRIDE_FILE).read_text(encoding="utf-8"))
        self.assertTrue(notes and "no local.module_id" in notes[0])

    def test_a_good_plan_passes(self):
        guard.check_plan(good_plan(), CTX)

    def test_the_plan_is_refused_when_it_reaches_outside(self):
        cases = {
            "platform function": rc("aws_lambda_function", "a", {"function_name": "stratabi-rbac-resolver", "tags_all": good_tags()},
                                    actions=("update",)),
            "other sandbox": rc("aws_lambda_function", "b", {"function_name": f"stratabi-{C.OTHER_NS}-x", "tags_all": good_tags()}),
            "role path": rc("aws_iam_role", "c", {"name": f"stratabi-{NS}-r", "path": "/", "permissions_boundary": BOUNDARY,
                                                   "tags_all": good_tags(), "assume_role_policy": json.dumps(
                                                       {"Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}}]})}),
            "no boundary": rc("aws_iam_role", "d", {"name": f"stratabi-{NS}-r", "path": "/strataci-sandbox/", "permissions_boundary": None,
                                                     "tags_all": good_tags(), "assume_role_policy": json.dumps(
                                                         {"Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}}]})}),
            "outside trust": rc("aws_iam_role", "e", {"name": f"stratabi-{NS}-r", "path": "/strataci-sandbox/", "permissions_boundary": BOUNDARY,
                                                       "tags_all": good_tags(), "assume_role_policy": json.dumps(
                                                           {"Statement": [{"Effect": "Allow", "Principal": {"AWS": "arn:aws:iam::999999999999:root"}}]})}),
            "unknown trust": rc("aws_iam_role", "f", {"name": f"stratabi-{NS}-r", "path": "/strataci-sandbox/", "permissions_boundary": BOUNDARY,
                                                       "tags_all": good_tags()}, unknown={"assume_role_policy": True}),
            "untagged": rc("aws_lambda_function", "g", {"function_name": f"stratabi-{NS}-x", "tags_all": {}}),
            "wrong tag": rc("aws_lambda_function", "h", {"function_name": f"stratabi-{NS}-x",
                                                        "tags_all": {**good_tags(), "strata:sandbox": C.OTHER_SID}}),
            "user": rc("aws_iam_user", "i", {"name": f"stratabi-{NS}-u"}),
            "platform policy": rc("aws_iam_role_policy_attachment", "j", {"role": f"stratabi-{NS}-r",
                                                                         "policy_arn": "arn:aws:iam::111122223333:policy/stratabi-task-policy"}),
            "registry row": rc("aws_dynamodb_table_item", "k", {"table_name": "stratabi_module_registry", "hash_key": "module_id",
                                                                "item": registry_item(lambda_arns={"L": [{"S": "arn:aws:lambda:us-east-1:111122223333:function:stratabi-stratalake-admin"}]})},
                               actions=("update",)),
            "delete unknown": rc("aws_sqs_queue_policy", "l", {}, actions=("delete",), before={}),
        }
        for label, change in cases.items():
            with self.subTest(label):
                with self.assertRaisesRegex(RuntimeError, "reaches outside the sandbox's namespace") as cm:
                    guard.check_plan({"resource_changes": [change]}, CTX)
                self.assertIn("Nothing was applied", str(cm.exception))

    def test_provisioners_in_the_plan_are_refused(self):
        plan = good_plan()
        plan["configuration"]["root_module"]["module_calls"] = {
            "x": {"module": {"resources": [{"address": "null_resource.run", "provisioners": [{"type": "local-exec"}]}]}}}
        with self.assertRaisesRegex(RuntimeError, "module.x.null_resource.run — provisioners"):
            guard.check_plan(plan, CTX)

    def test_registry_rows_describe_only_the_sandbox(self):
        self.assertEqual(guard.registry_problems(registry_item(), CTX), [])
        bad = guard.registry_problems(registry_item(module_id={"S": "stratalake"},
                                                    lambda_function_names={"L": [{"S": "stratabi-rbac-resolver"}]},
                                                    sandbox={"M": {"owner": {"S": "mallory"}}}), CTX)
        self.assertEqual(len(bad), 3)
        self.assertTrue(guard.registry_problems(registry_item(sandbox={"NULL": True}), CTX))   # unmarked: shown to everyone
        state = {"values": {"root_module": {"resources": [
            {"mode": "managed", "type": "aws_dynamodb_table_item", "address": "aws_dynamodb_table_item.registry",
             "values": {"table_name": "stratabi_module_registry", "item": registry_item()}}]}}}
        self.assertEqual([a for a, _ in guard.state_registry_items(state)], ["aws_dynamodb_table_item.registry"])


class SessionPolicyTest(unittest.TestCase):
    """Layer 3."""

    def scope(self):
        return sandbox_session.Scope(sandbox_id=SID, namespace=NS, platform_prefix="stratabi", state_bucket=CFG["bucket"],
                                     lock_table="strataci_tf_locks", state_key=f"sandbox/stratabi/{SID}/terraform.tfstate")

    def test_simple_form_gets_its_services_on_the_namespace_only(self):
        policy, dropped = sandbox_session.build(sandbox_manifest(perms=["lambda", "iam", "apigateway"]), self.scope())
        ns = next(s for s in policy["Statement"] if s["Sid"] == "InTheNamespace")
        self.assertEqual(ns["Action"], ["lambda:*", "iam:*"])
        self.assertEqual(ns["Resource"], [f"arn:aws:*:*:*:*{NS}*", f"arn:aws:*:*:*:*{NSH}*", "arn:aws:lambda:*:*:event-source-mapping:*"])
        self.assertEqual(dropped, ["apigateway"])
        for st in policy["Statement"]:
            if st["Resource"] == "*":
                self.assertIn(st["Sid"], ("Reads", "StateKms", "FunctionEnvKms"))
                self.assertFalse([a for a in st["Action"] if a.endswith(":*")])

    def test_structured_form_keeps_its_actions_not_its_resources(self):
        policy, _ = sandbox_session.build(sandbox_manifest(perms=C.scaffold_permissions()), self.scope())
        ns = next(s for s in policy["Statement"] if s["Sid"] == "InTheNamespace")
        self.assertIn("iam:CreateRole", ns["Action"])
        self.assertIn("s3:PutObjectTagging", ns["Action"])      # the tags the runner adds need it
        self.assertNotIn("iam:*", ns["Action"])
        self.assertIn("arn:aws:dynamodb:*:*:table/stratabi_module_registry", ns["Resource"])
        self.assertFalse([r for r in ns["Resource"] if "*-system-*" in r], "the bundle's own resources are not used")

    def test_the_session_policy_names_the_configured_partition(self):
        scope = sandbox_session.Scope(sandbox_id=SID, namespace=NS, platform_prefix="stratabi", state_bucket=CFG["bucket"],
                                      lock_table="strataci_tf_locks", state_key=f"sandbox/stratabi/{SID}/terraform.tfstate",
                                      partition="aws-cn")
        text = sandbox_session.policy_json(sandbox_manifest(perms=["lambda", "dynamodb", "s3"]), scope)
        self.assertNotIn("arn:aws:", text)
        self.assertIn("arn:aws-cn:", text)

    def test_an_empty_manifest_gets_only_its_own_state(self):
        policy, _ = sandbox_session.build(sandbox_manifest(perms=[]), self.scope())
        self.assertEqual([s["Sid"] for s in policy["Statement"]], ["State", "StateList", "StateLock", "StateKms"])
        self.assertEqual(policy["Statement"][0]["Resource"], f"arn:aws:s3:::{CFG['bucket']}/sandbox/stratabi/{SID}/terraform.tfstate")

    def test_every_manifest_fits_sts(self):
        for perms in (C.SIMPLE_ALL, C.scaffold_permissions(), []):
            self.assertLessEqual(len(sandbox_session.policy_json(sandbox_manifest(perms=perms), self.scope())), sandbox_session.SESSION_POLICY_MAX)

    def test_the_runner_never_assumes_the_bare_role(self):
        calls = []

        class Sts:
            def assume_role(self, **kw):
                calls.append(kw)
                return {"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "S", "SessionToken": "T"}}

        session = mock.Mock()
        session.client.return_value = Sts()
        for perms in (C.SIMPLE_ALL, [], C.scaffold_permissions()):
            sandbox_runner._deploy_env(session, CFG, sandbox_manifest(perms=perms), CTX)
        self.assertEqual(len(calls), 3)
        for kw in calls:
            self.assertEqual(kw["RoleArn"], CFG["deploy_role_arn"])     # from sandbox/config.json
            self.assertTrue(kw["Policy"])
            self.assertEqual({t["Key"]: t["Value"] for t in kw["Tags"]}, good_tags())


class HygieneTest(unittest.TestCase):
    """Layer 5."""

    def test_only_allow_listed_providers_run(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".terraform.lock.hcl").write_text('provider "registry.opentofu.org/hashicorp/aws" {\n}\n'
                                                      'provider "registry.opentofu.org/hashicorp/archive" {\n}\n', encoding="utf-8")
            guard.check_providers(Path(d))
            Path(d, ".terraform", "providers", "registry.opentofu.org", "hashicorp", "http").mkdir(parents=True)
            with self.assertRaisesRegex(RuntimeError, "hashicorp/http"):
                guard.check_providers(Path(d))
            Path(d, ".terraform", "providers", "registry.opentofu.org", "hashicorp", "http").rmdir()
            Path(d, ".terraform.lock.hcl").write_text('provider "registry.opentofu.org/someone/aws" {\n}\n', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "someone/aws"):
                guard.check_providers(Path(d))

    def test_bundle_override_files_and_provisioners_are_refused(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "main.tf").write_text(MAIN_TF, encoding="utf-8")
            Path(d, "zzzzzzzzz_override.tf").write_text("locals {}\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "override files"):
                guard.check_bundle(Path(d))
            Path(d, "zzzzzzzzz_override.tf").unlink()
            Path(d, "sub").mkdir()
            Path(d, "sub", "x.tf").write_text('resource "null_resource" "x" {\n  provisioner "local-exec" {\n  }\n}\n', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "provisioners"):
                guard.check_bundle(Path(d))

    def test_a_build_with_overrides_outside_the_allow_list_is_refused(self):
        project = {"environment": {"image": "img", "type": "LINUX_CONTAINER", "computeType": "S", "privilegedMode": False,
                                   "environmentVariables": [{"name": "STRATA_PKG", "value": "stratactl", "type": "PLAINTEXT"},
                                                            {"name": "STRATA_SANDBOX_PIPELINE", "value": "1", "type": "PLAINTEXT"}]},
                   "serviceRole": "arn:aws:iam::1:role/strataci-sandbox-runner-role"}

        def run(extra, action="sandbox_install", **env_over):
            build = json.loads(json.dumps(project))
            build["environment"]["environmentVariables"] += extra
            build["environment"].update(env_over)
            cb = mock.Mock()
            cb.batch_get_builds.return_value = {"builds": [build]}
            cb.batch_get_projects.return_value = {"projects": [project]}
            session = mock.Mock()
            session.client.return_value = cb
            with mock.patch.dict(os.environ, {"CODEBUILD_BUILD_ID": "strataci-sandbox:1"}):
                sandbox_runner._check_build_overrides(session, {"project": "strataci-sandbox"}, action)

        spec = [{"name": n, "value": "v"} for n in sandbox.LAUNCHER_OVERRIDES]
        run(spec)                                                                       # the job spec: fine
        run([{"name": "STRATA_ACTION", "value": "sandbox_reap"}], action="sandbox_reap")
        for bad, kw in (([{"name": "STRATA_PKG", "value": "evil==1"}], {}),             # replaces a project value
                        ([{"name": "STRATA_DEPLOY_ROLE_ARN", "value": "x"}], {}),       # not on the list
                        ([], {"image": "attacker/image"}),
                        ([], {"privilegedMode": True})):
            with self.subTest(bad=bad, kw=kw), self.assertRaisesRegex(RuntimeError, "outside the allow-list"):
                run(spec + bad, **kw)
        with self.assertRaisesRegex(RuntimeError, "STRATA_MODULE"):
            run([{"name": "STRATA_MODULE", "value": "x"}], action="sandbox_reap")    # the reaper gets the action only

    def test_a_buildspec_or_source_override_is_refused(self):
        project = {"environment": {"image": "img", "type": "LINUX_CONTAINER", "computeType": "S", "privilegedMode": False,
                                   "environmentVariables": []},
                   "source": {"type": "NO_SOURCE", "buildspec": "version: 0.2", "insecureSsl": False},
                   "serviceRole": "arn:aws:iam::1:role/strataci-sandbox-runner-role"}

        def run(**over):
            build = json.loads(json.dumps(project))
            for key, value in over.items():
                if key == "secondarySources":
                    build[key] = value
                else:
                    build["source"][key] = value
            cb = mock.Mock()
            cb.batch_get_builds.return_value = {"builds": [build]}
            cb.batch_get_projects.return_value = {"projects": [project]}
            session = mock.Mock()
            session.client.return_value = cb
            with mock.patch.dict(os.environ, {"CODEBUILD_BUILD_ID": "strataci-sandbox:1"}):
                sandbox_runner._check_build_overrides(session, {"project": "strataci-sandbox"}, "sandbox_install")

        run()                                                                           # as the project defines it
        for over in ({"buildspec": "version: 0.2\nphases: {install: {commands: [curl evil]}}"},
                     {"type": "S3", "location": "attacker-bucket/src.zip"},
                     {"secondarySources": [{"type": "S3", "location": "attacker-bucket/x.zip"}]}):
            with self.subTest(over=over), self.assertRaisesRegex(RuntimeError, "outside the allow-list"):
                run(**over)

    def test_the_partition_comes_from_the_config_or_the_region(self):
        self.assertEqual(sandbox_runner._partition({"partition": "aws-us-gov", "region": "us-east-1"}), "aws-us-gov")
        self.assertEqual(sandbox_runner._partition({"region": "cn-north-1"}), "aws-cn")
        self.assertEqual(sandbox_runner._partition({"region": "us-gov-west-1"}), "aws-us-gov")
        self.assertEqual(sandbox_runner._partition({"region": "eu-west-1"}), "aws")

    def test_the_bundle_must_be_the_sandboxs_own_staged_copy(self):
        with mock.patch.dict(os.environ, {"STRATA_ARTIFACT_S3": f"s3://{CFG['bucket']}/sandbox/bundles/{C.OTHER_SID}/module.zip"}):
            with self.assertRaisesRegex(RuntimeError, f"sandbox/bundles/{SID}/module.zip"):
                sandbox_runner.install(mock.Mock(), CFG, SID, None)

    def test_the_runner_writes_nothing_to_s3(self):
        src = Path(sandbox_runner.__file__).read_text(encoding="utf-8")
        for call in ("put_object", "upload_file", "delete_object", "_backend_credentials", ".tfbackend"):
            self.assertNotIn(call, src)

    def test_a_legacy_sandbox_is_left_for_an_administrator_and_not_reaped_again(self):
        self.assertNotIn(sandbox.LEGACY, sandbox.LIVE)
        self.assertEqual(sandbox.due([{"sandbox_id": "x", "status": sandbox.LEGACY, "expires_at": 1}], now=10), [])
        recorded = []
        with mock.patch.object(sandbox_runner, "_prepare", lambda *a, **k: (sandbox_manifest(ns=SID), Path("."), "sha")), \
                mock.patch.object(sandbox_runner, "_state_exists", lambda *a, **k: True), \
                mock.patch.object(sandbox, "record", lambda s, t, sid, **kw: recorded.append(kw)):
            with self.assertRaises(guard.LegacySandbox):
                sandbox_runner.destroy(mock.Mock(), CFG, {"sandbox_id": SID, "bundle_s3": "s3://b/k", "sha256": "x",
                                                          "state_key": f"sandbox/stratabi/{SID}/terraform.tfstate", "owner": "dana"})
            self.assertEqual(recorded[-1]["status"], sandbox.LEGACY)
            self.assertIn("administrator removes it", recorded[-1]["error"])
            with mock.patch.object(sandbox, "list_all", lambda *a: [{"sandbox_id": SID, "status": "ready", "expires_at": 1,
                                                                     "bundle_s3": "s3://b/k", "state_key": f"sandbox/stratabi/{SID}/terraform.tfstate"}]):
                self.assertEqual(sandbox_runner.reap(mock.Mock(), CFG), 0)   # not counted as a failure: it waits for a person


class PlanGuardCommandTest(unittest.TestCase):
    """Bring-your-own CI gets the same sandbox guard: `stratactl plan-guard --manifest … --sandbox-boundary-arn …`."""

    def run_cmd(self, plan: dict, boundary=BOUNDARY):
        import argparse

        from strata.commands import envcmd
        from strata.errors import StrataError

        with tempfile.TemporaryDirectory() as d:
            Path(d, "plan.json").write_text(json.dumps({**plan, "variables": {"name_prefix": {"value": "stratabi"}}}), encoding="utf-8")
            Path(d, "m.json").write_text(json.dumps(sandbox_manifest().raw), encoding="utf-8")
            args = argparse.Namespace(plan_json=str(Path(d, "plan.json")), allow_replace=False, manifest=str(Path(d, "m.json")),
                                      name_prefix=None, allow_foreign_functions=False, sandbox_boundary_arn=boundary)
            try:
                return envcmd.run_planguard(None, args)
            except StrataError as exc:
                return str(exc)

    def test_plan_guard_checks_a_sandbox_plan(self):
        self.assertEqual(self.run_cmd(good_plan()), 0)
        bad = good_plan()
        # Named for the Facies (its bare id) but not in the sandbox namespace: the Facies guard lets it
        # through, the sandbox guard does not.
        bad["resource_changes"].append(rc("aws_lambda_function", "x", {"function_name": f"stratabi-{SID}-x", "tags_all": good_tags()}))
        self.assertIn("reaches outside the sandbox's namespace", self.run_cmd(bad))
        worse = good_plan()
        worse["resource_changes"].append(rc("aws_lambda_function", "y", {"function_name": "stratabi-rbac-resolver"}, actions=("update",)))
        self.assertIn("outside the Facies boundary", self.run_cmd(worse))
        self.assertIn("--sandbox-boundary-arn", self.run_cmd(good_plan(), boundary=None))


if __name__ == "__main__":
    unittest.main()
