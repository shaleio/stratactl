"""Sandbox modules: the manifest, the job checks, expiry, the pipeline's refusals, the registry and
the reaper. No AWS (moto) and no tofu (the destroy step is replaced in the reaper test).

Run: python -m pytest tests/test_sandbox.py   (from the stratactl package root)
"""
from __future__ import annotations

import os
import time
import unittest
from pathlib import Path
from unittest import mock

from strata import sandbox
from strata.artifacts import manifest
from strata.errors import ManifestError
from strata.runner import sandbox_runner

FID = "sales_demo_facies_1794859200_a1b2"
KEY = f"sandbox/stratabi/{FID}/terraform.tfstate"
NS = f"sbx_{FID}"   # the sandbox namespace (guard rails); a bare FID is a pre-guard-rails bundle
CONFIG = (b'{"project": "strataci-sandbox", "table": "strataci_sandbox_modules", "max_ttl_hours": 24, '
          b'"boundary_arn": "arn:aws:iam::1:policy/strataci-sandbox-boundary", "guardrails": 1, '
          b'"deploy_role_arn": "arn:aws:iam::1:role/strataci-sandbox-deploy-role", "platform_prefix": "stratabi", '
          b'"iam_path": "/strataci-sandbox/", "account_id": "111122223333", "region": "us-east-1"}')


def sandbox_manifest(**over) -> dict:
    data = {
        "module_id": FID, "version": "0.1.0", "entrypoint": "tofu", "state_key": KEY, "supports_destroy": True,
        "facies": {"facies_id": FID, "origin_module_id": "sales_demo", "origin_version": "0.1.0"},
        "sandbox": {"owner": "dana", "ttl_hours": 8},
    }
    data.update(over)
    return data


class TestManifest(unittest.TestCase):
    def test_a_sandbox_is_a_facies_with_an_owner_and_its_own_state_prefix(self):
        m = manifest.validate(sandbox_manifest())
        self.assertEqual(m.sandbox, {"owner": "dana", "ttl_hours": 8.0})
        self.assertEqual(m.facies["facies_id"], FID)
        self.assertEqual(sandbox.state_key("StrataBI", FID), KEY)

    def test_the_state_must_live_under_sandbox(self):
        with self.assertRaises(ManifestError):
            manifest.validate(sandbox_manifest(state_key=f"facies/stratabi/{FID}/terraform.tfstate"))
        with self.assertRaises(ManifestError):   # and an ordinary Facies may not use the sandbox prefix
            data = sandbox_manifest()
            data.pop("sandbox")
            manifest.validate(data)

    def test_a_sandbox_needs_lineage_and_an_owner(self):
        data = sandbox_manifest()
        data.pop("facies")
        with self.assertRaises(ManifestError):
            sandbox.validate_manifest(data)
        with self.assertRaises(ManifestError):
            manifest.validate(sandbox_manifest(sandbox={"owner": "", "ttl_hours": 8}))
        with self.assertRaises(ManifestError):
            manifest.validate(sandbox_manifest(sandbox={"owner": "dana", "ttl_hours": -1}))
        self.assertIsNone(sandbox.validate_manifest({"module_id": "x"}))


class TestJob(unittest.TestCase):
    block = {"owner": "dana", "ttl_hours": 8.0}

    def test_the_owner_must_match_and_the_ttl_is_capped(self):
        self.assertEqual(sandbox.check_job(self.block, owner="dana", ttl_hours=None, max_ttl_hours=None), 8.0)
        self.assertEqual(sandbox.check_job(self.block, owner="dana", ttl_hours="72", max_ttl_hours="24"), 24.0)
        with self.assertRaises(RuntimeError):
            sandbox.check_job(self.block, owner="dave", ttl_hours=None, max_ttl_hours=None)
        with self.assertRaises(RuntimeError):
            sandbox.check_job(self.block, owner="", ttl_hours=None, max_ttl_hours=None)

    def test_due_picks_expired_sandboxes_that_still_hold_resources(self):
        now = 1_800_000_000
        rows = [{"sandbox_id": "a", "status": "ready", "expires_at": now - 10},
                {"sandbox_id": "b", "status": "ready", "expires_at": now + 10},
                {"sandbox_id": "c", "status": "destroyed", "expires_at": now - 99},
                {"sandbox_id": "d", "status": "failed", "expires_at": now - 99},
                {"sandbox_id": "e", "status": "deploying", "expires_at": 0}]
        self.assertEqual([r["sandbox_id"] for r in sandbox.due(rows, now)], ["d", "a"])


class TestPipeline(unittest.TestCase):
    def test_sandbox_actions_run_only_on_the_sandbox_project_and_nothing_else_runs_there(self):
        with mock.patch.dict(os.environ, {"STRATA_SANDBOX_PIPELINE": ""}, clear=False):
            self.assertEqual(sandbox_runner.run("sandbox_install"), 2)
        with mock.patch.dict(os.environ, {"STRATA_SANDBOX_PIPELINE": "1"}, clear=False):
            self.assertEqual(sandbox_runner.run("install"), 2)
            self.assertEqual(sandbox_runner.run("destroy"), 2)

    def test_the_ordinary_runner_hands_sandbox_actions_over(self):
        from strata.runner import main as runner_main
        with mock.patch.dict(os.environ, {"STRATA_ACTION": "sandbox_reap", "STRATA_SANDBOX_PIPELINE": ""}, clear=False):
            self.assertEqual(runner_main.main(), 2)          # refused: not the sandbox project
        with mock.patch.dict(os.environ, {"STRATA_ACTION": "install", "STRATA_SANDBOX_PIPELINE": "1"}, clear=False):
            self.assertEqual(runner_main.main(), 2)          # refused: the sandbox project installs nothing else


try:
    import boto3
    from moto import mock_aws
except ImportError:  # pragma: no cover
    mock_aws = None


@unittest.skipIf(mock_aws is None, "needs moto")
class TestRegistryAndReaper(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
        os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
        self.session = boto3.Session(region_name="us-east-1")
        self.session.client("dynamodb").create_table(
            TableName="strataci_sandbox_modules", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "sandbox_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "sandbox_id", "AttributeType": "S"}])

    def tearDown(self):
        self.mock.stop()

    def test_limits_come_from_the_bootstrap_config_not_the_build_environment(self):
        s3 = self.session.client("s3")
        s3.create_bucket(Bucket="strataci-test-bucket")
        cfg = {"table": "t", "region": "us-east-1", "bucket": "strataci-test-bucket", "locks": "l", "jobs": "j", "boundary": "", "max_ttl": "9999"}
        with self.assertRaises(RuntimeError):            # no config: refuse
            sandbox_runner._authoritative(self.session, cfg)
        # A pipeline from before the guard rails: refused, with the way to update it.
        s3.put_object(Bucket="strataci-test-bucket", Key="sandbox/config.json", Body=b'{"project": "strataci-sandbox", "table": "strataci_sandbox_modules", '
                      b'"max_ttl_hours": 24, "boundary_arn": "arn:aws:iam::1:policy/strataci-sandbox-boundary"}')
        with mock.patch.dict(os.environ, {"CODEBUILD_BUILD_ID": "strataci-sandbox:abc"}):
            with self.assertRaisesRegex(RuntimeError, "predates the sandbox guard rails.*stratactl bootstrap --run"):
                sandbox_runner._authoritative(self.session, cfg)
        s3.put_object(Bucket="strataci-test-bucket", Key="sandbox/config.json", Body=CONFIG)
        with mock.patch.dict(os.environ, {"CODEBUILD_BUILD_ID": "strataci-sandbox:abc", "STRATA_DEPLOY_ROLE_ARN": "arn:aws:iam::1:role/evil"}):
            out = sandbox_runner._authoritative(self.session, cfg)
        self.assertEqual((out["max_ttl"], out["table"]), ("24", "strataci_sandbox_modules"))
        self.assertTrue(out["boundary"].endswith("sandbox-boundary"))
        self.assertEqual(out["deploy_role_arn"], "arn:aws:iam::1:role/strataci-sandbox-deploy-role")   # never the build env's
        self.assertEqual(out["platform_prefix"], "stratabi")
        with mock.patch.dict(os.environ, {"CODEBUILD_BUILD_ID": "strataci-runner:abc"}):
            with self.assertRaises(RuntimeError):        # the main runner project may not run sandbox actions
                sandbox_runner._authoritative(self.session, cfg)

    def test_record_merges_fields_and_the_reaper_destroys_only_expired_ones(self):
        t = "strataci_sandbox_modules"
        now = int(time.time())
        sandbox.record(self.session, t, "old", status="ready", owner="dana", expires_at=now - 60, bundle_s3="s3://b/sandbox/x")
        sandbox.record(self.session, t, "new", status="ready", owner="dana", expires_at=now + 3600)
        sandbox.record(self.session, t, "old", error="")
        self.assertEqual(sandbox.get(self.session, t, "old")["owner"], "dana")   # an update keeps what it did not name

        destroyed = []
        cfg = {"table": t, "region": "us-east-1", "bucket": "b", "locks": "l", "jobs": "j", "boundary": "", "max_ttl": "24"}
        with mock.patch.object(sandbox_runner, "destroy", lambda s, c, row: destroyed.append(row["sandbox_id"])):
            self.assertEqual(sandbox_runner.reap(self.session, cfg), 0)
        self.assertEqual(destroyed, ["old"])

        def boom(s, c, row):
            raise RuntimeError("tofu destroy failed")
        with mock.patch.object(sandbox_runner, "destroy", boom):
            self.assertEqual(sandbox_runner.reap(self.session, cfg), 1)
        self.assertEqual(sandbox.get(self.session, t, "old")["status"], "failed")

    def test_a_sandbox_that_never_deployed_is_destroyed_without_tofu(self):
        """Its install failed before OpenTofu wrote state (seen 2026-11-19: a refused session policy).
        Destroying it must not run tofu (which fails the same way) and must free the slot."""
        t = "strataci_sandbox_modules"
        s3 = self.session.client("s3")
        s3.create_bucket(Bucket="strataci-test-state")
        sandbox.record(self.session, t, FID, status="failed", owner="dana", state_key=KEY, bundle_s3="s3://b/sandbox/x.zip")
        cfg = {"table": t, "region": "us-east-1", "bucket": "strataci-test-state", "locks": "l", "jobs": "j", "boundary": "b",
               "max_ttl": "24", "platform_prefix": "stratabi", "iam_path": "/strataci-sandbox/", "deploy_role_arn": "r"}
        m = manifest.validate(sandbox_manifest(facies={"facies_id": FID, "origin_module_id": "sales_demo", "registry_module_id": NS}))
        ran = []
        with mock.patch.object(sandbox_runner, "_prepare", lambda *a, **k: (m, a[4], "sha")), \
                mock.patch.object(sandbox_runner, "_sandbox_vars", lambda *a, **k: None), \
                mock.patch("strata.runner.main._tofu", lambda args, *a, **k: ran.append(args)), \
                mock.patch.object(sandbox_runner, "_deploy_env", lambda *a, **k: (ran.append("scoped"), {})[1]):
            sandbox_runner.destroy(self.session, cfg, sandbox.get(self.session, t, FID))
            self.assertEqual(ran, [])                                            # no state: tofu never ran
            self.assertEqual(sandbox.get(self.session, t, FID)["status"], "destroyed")
            s3.put_object(Bucket="strataci-test-state", Key=KEY, Body=b"{}")                       # with state: the normal path
            with mock.patch.object(sandbox_runner, "_init", lambda *a, **k: None), \
                    mock.patch.object(sandbox_runner, "_run_captured", lambda args, *a, **k: (ran.append(args), (0, ""))[1]):
                sandbox_runner.destroy(self.session, cfg, sandbox.get(self.session, t, FID))
        self.assertEqual(ran[0], "scoped")
        self.assertEqual(ran[1][0], "destroy")

    def test_an_item_that_was_never_written_does_not_block_the_teardown(self):
        """A module wrote its registry row with a range key the table does not have: the install failed
        at that row, and every destroy failed refreshing it (2026-11-20), so the sandbox held its
        owner's slot and its Lambda, role and logs stayed. The unreadable item leaves the state; the
        rest is destroyed."""
        out = ("│ Error: reading DynamoDB Table Item (stratabi_module_registry,m_facies_82c2c1e3,0.1.0): operation error "
               "DynamoDB: GetItem, https response error StatusCode: 400, RequestID: X, api error ValidationException: "
               "The provided key element does not match the schema\n│ \n│   with aws_dynamodb_table_item.registry,\n"
               "│   on main.tf line 73, in resource \"aws_dynamodb_table_item\" \"registry\":\n")
        self.assertEqual(sandbox_runner.unreadable_items(out), ["aws_dynamodb_table_item.registry"])
        self.assertEqual(sandbox_runner.unreadable_items("│ Error: deleting Lambda Function (x): AccessDenied\n│   with aws_lambda_function.fn,"), [])
        runs, removed = [(1, out), (0, "Destroy complete!")], []
        with mock.patch.object(sandbox_runner, "_run_captured", lambda args, *a, **k: runs.pop(0)), \
                mock.patch("strata.runner.main._tofu", lambda args, *a, **k: removed.append(args)):
            sandbox_runner._destroy_tofu(Path("."), None)
        self.assertEqual(removed, [["state", "rm", "aws_dynamodb_table_item.registry"]])
        self.assertEqual(runs, [])
        with mock.patch.object(sandbox_runner, "_run_captured", lambda args, *a, **k: (1, "│ Error: AccessDenied")), \
                mock.patch("strata.runner.main._tofu", lambda args, *a, **k: removed.append(args)):
            with self.assertRaises(RuntimeError):
                sandbox_runner._destroy_tofu(Path("."), None)
        self.assertEqual(len(removed), 1, "any other failure is a failure: nothing else leaves the state")


if __name__ == "__main__":
    unittest.main()
