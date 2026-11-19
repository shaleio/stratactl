"""Facies: id grammar, manifest rules, state isolation, lineage immutability, and the plan boundary.

Run: python -m pytest tests/test_facies.py   (from the stratactl package root)
No network or AWS: plans are synthetic `tofu show -json` documents.
"""

from __future__ import annotations

import json
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path

from strata import facies
from strata.artifacts import bundle, manifest
from strata.errors import ArtifactError, ManifestError

FID = "stratamail_facies_1794859200_a1b2"
KEY = f"facies/stratabi/{FID}/terraform.tfstate"


def facies_manifest(**over) -> dict:
    data = {
        "module_id": FID, "version": "1.0.0", "entrypoint": "tofu", "state_key": KEY,
        "supports_destroy": True,
        "facies": {"facies_id": FID, "origin_module_id": "stratamail", "origin_version": "1.7.21"},
    }
    data.update(over)
    return data


def change(rtype, name, actions, after=None, before=None, mode="managed"):
    return {"address": f"{rtype}.{name}", "mode": mode, "type": rtype, "name": name,
            "change": {"actions": actions, "after": after, "before": before}}


class TestIds(unittest.TestCase):
    def test_grammar(self):
        self.assertEqual(facies.new_id("StrataMail", epoch=1794859200, token="a1b2"), FID)
        self.assertEqual(facies.new_id("flappy-data", epoch=1794859200, token="a1b2"),
                         "flappy_data_facies_1794859200_a1b2")          # same normalisation as module ids
        self.assertEqual(facies.parse(FID), {"origin": "stratamail", "epoch": 1794859200, "token": "a1b2"})
        self.assertTrue(facies.is_facies_id(FID))
        for bad in ("stratamail", "stratamail_facies_17_a1b2", FID + "x", "my-mod_facies_1794859200_a1b2"):
            self.assertFalse(facies.is_facies_id(bad), bad)
        self.assertEqual(facies.root_origin(FID), "stratamail")
        self.assertEqual(facies.new_id(FID, epoch=1794859201, token="zzzz"), "stratamail_facies_1794859201_zzzz")

    def test_state_key(self):
        self.assertEqual(facies.state_key("stratabi", FID), KEY)
        with self.assertRaises(ValueError):
            facies.state_key("stratabi", "stratamail")

    def test_physical_names(self):
        self.assertEqual(facies.physical(FID), FID)
        self.assertEqual(facies.physical(FID, hyphen=True), "stratamail-facies-1794859200-a1b2")
        self.assertEqual(facies.physical(FID, max_len=28), "stratamail_facies_tom280a1b2")
        short = facies.physical(FID, max_len=22)
        self.assertLessEqual(len(short), 22)
        self.assertIn("_facies_", short)
        self.assertEqual(short, facies.physical(FID, max_len=22))
        bucket = facies.physical_for("s3_bucket", FID, prefix="stratabi-", suffix="-data")
        self.assertNotIn("_", bucket)
        self.assertLessEqual(len(bucket), 63)
        self.assertLessEqual(len(facies.physical_for("target_group", FID, prefix="sb-")), 32)
        self.assertTrue(facies.valid_namespace(FID, FID))
        self.assertTrue(facies.valid_namespace(FID, "stratamail_facies_tom280a1b2"))
        self.assertFalse(facies.valid_namespace(FID, "anything_else"))
        self.assertFalse(facies.valid_namespace("stratamail", "stratamail"))


class TestManifest(unittest.TestCase):
    def test_ordinary_modules_are_untouched(self):
        m = manifest.validate({"module_id": "stratamail", "version": "1.7.21", "entrypoint": "tofu",
                               "state_key": "stratamail/module.tfstate"})
        self.assertIsNone(m.facies)

    def test_valid_facies(self):
        m = manifest.validate(facies_manifest())
        self.assertEqual(m.facies["facies_id"], FID)
        self.assertEqual(m.facies["registry_module_id"], FID)
        self.assertEqual(m.facies["root_origin_module_id"], "stratamail")
        self.assertEqual(m.state_key, KEY)

    def test_inconsistent_facies_manifests_are_rejected(self):
        bad = [
            facies_manifest(state_key="stratamail/module.tfstate"),             # the source's state
            facies_manifest(state_key=f"facies/stratabi/other_facies_1794859200_zzzz/terraform.tfstate"),
            {k: v for k, v in facies_manifest().items() if k != "facies"},      # marker, no lineage
            facies_manifest(module_id="stratamail"),                            # lineage, no facies id
            facies_manifest(module_id="stratamail_facies_fake"),
            facies_manifest(facies={"facies_id": FID}),                         # no origin
            facies_manifest(facies={"facies_id": "x_facies_1794859200_a1b2", "origin_module_id": "x"}),
            facies_manifest(facies={"facies_id": FID, "origin_module_id": "stratamail",
                                    "registry_module_id": "stratamail"}),       # names as the original
            facies_manifest(facies={"facies_id": FID, "origin_module_id": "stratamail",
                                    "shared_resources": "aws_s3_bucket.x"}),
        ]
        for data in bad:
            with self.assertRaises(ManifestError, msg=json.dumps(data)[:120]):
                manifest.validate(data)


class TestInstallChecks(unittest.TestCase):
    def test_state_isolation(self):
        installs = [{"module_id": "stratamail", "state_key": "stratamail/module.tfstate"},
                    {"module_id": "stratabi", "state_key": "stratabi/platform.tfstate"},
                    {"module_id": FID, "state_key": KEY}]
        facies.check_state_isolation(installs, FID, KEY)                        # its own record: fine
        for taken in ("stratamail/module.tfstate", "stratabi/platform.tfstate"):
            with self.assertRaises(RuntimeError):
                facies.check_state_isolation(installs, "other_facies_1794859200_zzzz", taken)
        other = "stratamail_facies_1794859200_zzzz"
        self.assertNotEqual(facies.state_key("stratabi", other), KEY)           # two Facies, two states

    def test_lineage_is_immutable_and_recorded_once(self):
        block = manifest.validate(facies_manifest()).facies
        first = facies.record(block)
        self.assertTrue(first["is_facies"])
        self.assertEqual(first["origin_version"], "1.7.21")
        facies.check_lineage({"facies": first}, block)                          # same lineage: ok
        facies.check_lineage(None, block)                                       # first install: ok
        moved = manifest.validate(facies_manifest(
            facies={"facies_id": FID, "origin_module_id": "stratachat"})).facies
        with self.assertRaises(RuntimeError):
            facies.check_lineage({"facies": first}, moved)
        newer = dict(block, origin_version="9.9.9")                             # an update keeps the original
        again = facies.record(newer, {"facies": first})
        self.assertEqual(again["origin_version"], "1.7.21")
        self.assertEqual(again["created_at"], first["created_at"])


class TestPlanBoundary(unittest.TestCase):
    def setUp(self):
        self.block = manifest.validate(facies_manifest()).facies

    def plan(self, *changes):
        return {"resource_changes": list(changes)}

    def test_a_properly_namespaced_plan_passes(self):
        plan = self.plan(
            change("aws_iam_role", "fn", ["create"], {"name": f"stratabi-{FID}-mail_sender"}),
            change("aws_lambda_function", "fn", ["create"], {"function_name": f"stratabi-{FID}-mail_sender", "role": None}),
            change("aws_iam_role_policy_attachment", "logs", ["create"], {"role": f"stratabi-{FID}-mail_sender"}),
            change("aws_dynamodb_table", "t", ["create"], {"name": f"stratabi-{FID}"}),
            change("aws_s3_bucket", "b", ["create"], {"bucket": "stratabi-stratamail-facies-1794859200-a1b2-data"}),
            change("aws_s3_object", "module_json", ["create"],
                   {"bucket": "stratabi-system-123456789012", "key": f"analyst/modules/{FID}/module.json"}),
            change("aws_dynamodb_table_item", "registry", ["create"],
                   {"table_name": "stratabi_module_registry", "hash_key": "module_id",
                    "item": json.dumps({"module_id": {"S": FID}, "label": {"S": "PackageBI"}})}),
            change("aws_apigatewayv2_route", "r", ["create"], {"route_key": "POST /x"}),      # identity not yet known
            change("null_resource", "build", ["create"], {"triggers": {}}),
            change("aws_caller_identity", "current", ["read"], {}, mode="data"),
            change("aws_lambda_function", "old", ["no-op"], {"function_name": "stratabi-stratamail-mail_sender"}),
        )
        self.assertEqual(facies.plan_violations(plan, self.block), [])
        facies.check_plan(plan, self.block)

    def test_touching_the_source_module_is_refused(self):
        plan = self.plan(
            change("aws_lambda_function", "fn", ["create"], {"function_name": "stratabi-stratamail-mail_sender"}),
            change("aws_iam_role_policy", "p", ["update"], {"name": "stratabi-stratamail-policy", "role": "stratabi-stratamail-role"},
                   {"name": "stratabi-stratamail-policy", "role": "stratabi-stratamail-role"}),
            change("aws_dynamodb_table", "t", ["delete"], None, {"name": "stratabi-stratamail-reports"}),
        )
        hits = facies.plan_violations(plan, self.block)
        self.assertEqual([h["address"] for h in hits],
                         ["aws_lambda_function.fn", "aws_iam_role_policy.p", "aws_dynamodb_table.t"])
        with self.assertRaises(RuntimeError) as ctx:
            facies.check_plan(plan, self.block)
        self.assertIn("Nothing was applied", str(ctx.exception))

    def test_shared_rows_objects_and_bucket_settings_are_refused(self):
        plan = self.plan(
            # overwriting the ORIGINAL module's registry row / manifest in the shared table/bucket
            change("aws_dynamodb_table_item", "registry", ["create"],
                   {"table_name": "stratabi_module_registry", "hash_key": "module_id",
                    "item": json.dumps({"module_id": {"S": "stratamail"}})}),
            change("aws_s3_object", "module_json", ["create"],
                   {"bucket": "stratabi-system-123456789012", "key": "analyst/modules/stratamail/module.json"}),
            # reconfiguring a bucket the Facies does not own
            change("aws_s3_bucket_lifecycle_configuration", "sys", ["create"], {"bucket": "stratabi-system-123456789012"}),
        )
        self.assertEqual(len(facies.plan_violations(plan, self.block)), 3)

    def test_unattributable_changes_fail_closed_but_creates_do_not(self):
        plan = self.plan(
            change("aws_apigatewayv2_stage", "s", ["update"], {"auto_deploy": True}, {"auto_deploy": False}),
            change("aws_apigatewayv2_stage", "d", ["delete"], None, {"auto_deploy": True}),
            change("aws_apigatewayv2_stage", "c", ["create"], {"auto_deploy": True}),
        )
        self.assertEqual([h["address"] for h in facies.plan_violations(plan, self.block)],
                         ["aws_apigatewayv2_stage.s", "aws_apigatewayv2_stage.d"])

    def test_inline_role_policies_belong_to_their_role(self):
        """An inline policy's own name ("tile-contract") is not its identity: its role is. Seen in the
        sandbox go-live: the scaffold's tile-contract policy was refused while its role was new."""
        plan = self.plan(
            change("aws_iam_role", "fn", ["create"], {"name": f"stratabi-{FID}-hello"}),
            change("aws_iam_role_policy", "new_role", ["create"], {"name": "tile-contract"}),          # role unknown yet
            change("aws_iam_role_policy", "own", ["update"], {"name": "tile-contract", "role": f"stratabi-{FID}-hello"},
                   {"name": "tile-contract", "role": f"stratabi-{FID}-hello"}),
            change("aws_iam_role_policy", "foreign", ["create"], {"name": f"{FID}-sneaky", "role": "stratabi-stratamail-ui"}),
            change("aws_iam_role_policy", "unknown", ["delete"], None, {"name": "tile-contract"}),
        )
        self.assertEqual([h["address"] for h in facies.plan_violations(plan, self.block)],
                         ["aws_iam_role_policy.foreign", "aws_iam_role_policy.unknown"])

    def test_declared_shared_resources_are_the_only_exception(self):
        shared = "aws_s3_bucket_lifecycle_configuration.sys"
        block = manifest.validate(facies_manifest(facies={
            "facies_id": FID, "origin_module_id": "stratamail", "shared_resources": [shared]})).facies
        plan = self.plan(
            change("aws_s3_bucket_lifecycle_configuration", "sys", ["create"], {"bucket": "stratabi-system-123456789012"}),
            change("aws_lambda_function", "fn", ["create"], {"function_name": "stratabi-stratamail-mail_sender"}),
        )
        self.assertEqual([h["address"] for h in facies.plan_violations(plan, block)], ["aws_lambda_function.fn"])

    def test_compact_namespace_is_recognised(self):
        ns = facies.physical(FID, max_len=28)
        block = manifest.validate(facies_manifest(facies={
            "facies_id": FID, "origin_module_id": "stratamail", "registry_module_id": ns})).facies
        plan = self.plan(change("aws_lambda_function", "fn", ["create"],
                                {"function_name": f"stratabi-{ns}-a_very_long_function_identifier"}))
        self.assertEqual(facies.plan_violations(plan, block), [])


class TestSafeExtract(unittest.TestCase):
    def _zip(self, tmp: Path, entries: dict, links: tuple = ()) -> Path:
        path = tmp / "b.zip"
        with zipfile.ZipFile(path, "w") as zf:
            for name, data in entries.items():
                zf.writestr(name, data)
            for name in links:
                info = zipfile.ZipInfo(name)
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, "/etc/passwd")
        return path

    def test_normal_bundle_extracts(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            out = bundle.safe_extract(self._zip(tmp, {"stratabi-module.json": "{}", "tofu/main.tf": "x"}), tmp / "bundle")
            self.assertEqual((out / "tofu" / "main.tf").read_text(), "x")

    def test_sibling_prefix_traversal_is_rejected(self):
        # "<workdir>-evil/x" shares a string prefix with "<workdir>" but is outside it.
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            for name in ("../bundle-evil/x", "../../x", "/abs/x"):
                with self.assertRaises(ArtifactError, msg=name):
                    bundle.safe_extract(self._zip(tmp, {"ok": "1", name: "pwn"}), tmp / "bundle")
            self.assertFalse((tmp / "bundle-evil").exists())

    def test_links_are_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            with self.assertRaises(ArtifactError):
                bundle.safe_extract(self._zip(tmp, {"ok": "1"}, links=("tofu/link",)), tmp / "bundle")


class TestPlanGuardCli(unittest.TestCase):
    def test_manifest_flag_applies_the_facies_boundary(self):
        from types import SimpleNamespace

        from strata.commands import envcmd
        from strata.errors import StrataError

        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "stratabi-module.json").write_text(json.dumps(facies_manifest()))
            good = {"resource_changes": [change("aws_lambda_function", "fn", ["create"], {"function_name": f"stratabi-{FID}-x"})]}
            bad = {"resource_changes": [change("aws_lambda_function", "fn", ["create"], {"function_name": "stratabi-stratamail-x"})]}
            (tmp / "good.json").write_text(json.dumps(good))
            (tmp / "bad.json").write_text(json.dumps(bad))
            args = SimpleNamespace(plan_json=str(tmp / "good.json"), allow_replace=False, manifest=str(tmp / "stratabi-module.json"))
            self.assertEqual(envcmd.run_planguard(None, args), 0)
            args.plan_json = str(tmp / "bad.json")
            args.allow_replace = True                    # --allow-replace must not relax the boundary
            with self.assertRaises(StrataError):
                envcmd.run_planguard(None, args)


if __name__ == "__main__":
    unittest.main()
