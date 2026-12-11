"""Uninstall looks before it deletes (strata.runner.teardown, runner.main._uninstall): without --delete-data nothing
that holds data is touched; with it, everything goes, and nothing the module may not delete itself."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from sandbox_policies_render import tofu_bin
from strata.commands import _common, bootstrap
from strata.errors import StrataError
from strata.registry import installs
from strata.runner import main as runner
from strata.runner import permissions, teardown

try:
    import boto3
    from moto import mock_aws
except ImportError:  # pragma: no cover
    mock_aws = None

REGION, ACCOUNT = "us-east-1", "123456789012"


def change(rtype, name, before, actions=("delete",)):
    return {"address": f"{rtype}.{name}", "mode": "managed", "type": rtype, "name": name,
            "change": {"actions": list(actions), "before": before}}


def table(name, **before):
    return change("aws_dynamodb_table", name, {"name": f"x-{name}", "arn": f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/x-{name}",
                                               "ttl": [{"enabled": False}], **before})


def bucket(name, **before):
    return change("aws_s3_bucket", name, {"bucket": f"x-{name}", "arn": f"arn:aws:s3:::x-{name}", "force_destroy": False, **before})


def holds(session, rtype, name, **kw):
    return teardown.holds_anything(session, teardown.Store(address="", type=rtype, name=name, arn="", **kw))


def plan(*changes):
    return {"resource_changes": list(changes)}


class LiftTests(unittest.TestCase):
    def lift(self, text, name="main.tf"):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
            found = teardown.lift_prevent_destroy(Path(d))
            return (*found, path.read_bytes().decode())

    def test_each_protected_resource_is_named_and_lifted(self):
        protected, sure, text = self.lift('''
resource "aws_s3_bucket" "a" {
  bucket = "b-${var.x["}"]}"
  lifecycle {
    prevent_destroy = true # files live here
  }
}
resource "aws_s3_bucket" "b" { bucket = "c" }
resource "aws_dynamodb_table" "t" {
  lifecycle { prevent_destroy=true }
}
''')
        self.assertEqual(protected, {("aws_s3_bucket", "a"), ("aws_dynamodb_table", "t")})
        self.assertTrue(sure)
        self.assertNotIn("true", text)
        self.assertIn("# files live here", text)

    def test_comments_strings_and_heredocs_are_not_code(self):
        source = '''
# resource "aws_s3_bucket" "old" { lifecycle { prevent_destroy = true } }
/* resource "x" "y" { */
resource "aws_iam_policy" "p" {
  description = "prevent_destroy = true }}}"
  policy = <<-EOT
    { "note": "prevent_destroy = true", "open": "{{{"
  EOT
}
resource "aws_dynamodb_table" "t" {
  lifecycle { prevent_destroy = true }
}
'''
        protected, sure, text = self.lift(source)
        self.assertEqual((protected, sure), ({("aws_dynamodb_table", "t")}, True))
        self.assertEqual(text, source.replace("lifecycle { prevent_destroy = true }\n}\n", "lifecycle { prevent_destroy = false }\n}\n"))

    def test_module_folders_and_windows_line_ends(self):
        protected, sure, text = self.lift('resource "aws_kms_key" "k" {\r\n  lifecycle { prevent_destroy = true }\r\n}\r\n',
                                          "modules/app/main.tf")
        self.assertEqual((protected, sure), ({("aws_kms_key", "k")}, True))
        self.assertIn("prevent_destroy = false }\r\n", text)

    def test_one_that_cannot_be_traced_is_reported(self):
        self.assertEqual(self.lift("lifecycle { prevent_destroy = true }\n")[:2], (set(), False))

    @unittest.skipUnless(tofu_bin(), "needs tofu or terraform")
    def test_tofu_plans_the_removal_only_once_lifted(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "main.tf").write_text('resource "terraform_data" "kept" {\n  lifecycle { prevent_destroy = true }\n}\n')

            def tofu(*args):
                return subprocess.run([tofu_bin(), *args, "-no-color"], cwd=d, capture_output=True, text=True)
            self.assertEqual(tofu("init").returncode, 0)
            self.assertEqual(tofu("apply", "-auto-approve").returncode, 0)
            self.assertNotEqual(tofu("plan", "-destroy").returncode, 0)
            self.assertEqual(teardown.lift_prevent_destroy(Path(d)), ({("terraform_data", "kept")}, True))
            self.assertIn("1 to destroy", tofu("plan", "-destroy").stdout)


class SurveyTests(unittest.TestCase):
    def survey(self, *changes, protected=(), sure=True, holds=True):
        return {s.address.split(".")[1]: s for s in
                teardown.survey(plan(*changes), set(protected), sure, lambda s: holds(s) if callable(holds) else holds)}

    def test_protected_stores_need_the_flag_even_when_empty(self):
        got = self.survey(table("t"), bucket("b"), protected=[("aws_dynamodb_table", "t"), ("aws_s3_bucket", "b")], holds=False)
        self.assertTrue(got["t"].needs_flag and got["b"].needs_flag)
        self.assertFalse(got["t"].lift or got["b"].empty)

    def test_deletion_protection_on_a_table_is_lifted_on_request(self):
        s = self.survey(table("t", deletion_protection_enabled=True), holds=False)["t"]
        self.assertTrue(s.needs_flag and s.lift)
        self.assertEqual(s.blocked, "")

    def test_data_nobody_protected_still_needs_the_flag(self):
        got = self.survey(table("mail"), bucket("files"))
        self.assertTrue(got["mail"].needs_flag and got["files"].needs_flag and got["files"].empty)
        got = self.survey(table("mail"), bucket("files"), holds=None)      # could not be read
        self.assertTrue(got["mail"].needs_flag and got["files"].needs_flag)

    def test_what_may_go_goes_without_a_question(self):
        got = self.survey(table("replay", ttl=[{"enabled": True, "attribute_name": "ttl"}]), bucket("tmp", force_destroy=True),
                          change("aws_lambda_function", "f", {}), table("kept") | {"change": {"actions": ["no-op"], "before": {}}},
                          holds=lambda s: s.type != "aws_dynamodb_table" or s.ttl != "ttl")
        self.assertEqual(sorted(got), ["replay", "tmp"])
        self.assertFalse(any(s.needs_flag for s in got.values()))
        self.assertFalse(self.survey(table("t"), bucket("b"), holds=False)["b"].needs_flag)

    def test_an_expiry_setting_does_not_waive_rows_that_stay(self):
        self.assertTrue(self.survey(table("notes", ttl=[{"enabled": True, "attribute_name": "ttl"}]))["notes"].needs_flag)

    def test_keys_catalogs_and_query_history(self):
        arn = f"arn:aws:glue:{REGION}:{ACCOUNT}:database/lake"
        got = self.survey(change("aws_kms_key", "k", {"id": "1-2", "description": "Encrypts stored credentials"}),
                          change("aws_glue_catalog_database", "db", {"name": "lake", "arn": arn}),
                          change("aws_glue_catalog_table", "own", {"name": "usage", "database_name": "lake"}),
                          change("aws_athena_workgroup", "wg", {"name": "wg"}), change("aws_athena_workgroup", "tmp", {"name": "t", "force_destroy": True}))
        self.assertEqual({k for k, s in got.items() if s.needs_flag}, {"k", "db", "wg"})
        self.assertEqual({k for k, s in got.items() if s.empty}, {"wg"})
        self.assertEqual((got["k"].name, got["db"].known), ("Encrypts stored credentials", frozenset({"usage"})))
        self.assertIn("can no longer be read", teardown.report(got.values(), module_id="m", command="c"))
        self.assertEqual(teardown.statements(got["db"])[0]["Resource"][2], f"arn:aws:glue:{REGION}:{ACCOUNT}:table/lake/*")

    def test_expiring_rows_do_not_waive_protection(self):
        self.assertTrue(self.survey(table("t", ttl=[{"enabled": True}], deletion_protection_enabled=True))["t"].needs_flag)

    def test_untraced_protection_covers_every_store(self):
        got = self.survey(table("t"), bucket("b", force_destroy=True), sure=False, holds=False)
        self.assertTrue(got["t"].needs_flag and got["b"].needs_flag)

    def test_protection_we_do_not_switch_off_stops_even_with_the_flag(self):
        got = self.survey(change("aws_db_instance", "d", {"identifier": "db", "deletion_protection": True}),
                          change("aws_cognito_user_pool", "u", {"name": "people", "deletion_protection": "ACTIVE"}),
                          change("aws_lb", "lb", {"name": "lb", "enable_deletion_protection": True}))
        self.assertTrue(all(s.blocked for s in got.values()))
        self.assertEqual(len(got), 3)
        text = teardown.report(got.values(), module_id="m", command="c")
        self.assertIn("database db: its deletion protection", text)
        self.assertNotIn("--delete-data", text)

    def test_users_file_systems_and_databases_always_need_it(self):
        got = self.survey(change("aws_cognito_user_pool", "u", {"name": "people"}), change("aws_efs_file_system", "e", {"id": "fs-1"}))
        self.assertTrue(all(s.needs_flag and not s.blocked for s in got.values()))

    def test_a_replace_or_a_create_is_not_a_removal(self):
        self.assertEqual(self.survey(change("aws_s3_bucket", "n", {}, ["create"])), {})

    def test_the_report_lists_the_data_and_the_command(self):
        text = teardown.report(self.survey(table("mail"), bucket("files")).values(), module_id="stratamail",
                               command="stratactl uninstall stratamail --delete-data")
        self.assertTrue(text.startswith("Nothing was removed."))
        for part in ("table   x-mail", "bucket  x-files  with everything in it", "--delete-data"):
            self.assertIn(part, text)


class PermissionTests(unittest.TestCase):
    def test_only_what_the_module_declared(self):
        m = types.SimpleNamespace(permissions_are_scoped=True, required_permissions=[
            {"service": "s3", "actions": ["s3:Delete*"], "resources": ["arn:aws:s3:::*-mine-*"]},
            {"service": "dynamodb", "actions": ["dynamodb:*"], "resources": ["arn:aws:dynamodb:*:*:table/*-mine-*"]}])
        self.assertTrue(permissions.allows(m, "s3:DeleteBucket", "arn:aws:s3:::a-mine-1"))
        self.assertFalse(permissions.allows(m, "s3:DeleteBucket", "arn:aws:s3:::stratabi-system-1"))
        self.assertFalse(permissions.allows(m, "ecr:DeleteRepository", "arn:aws:s3:::a-mine-1"))
        self.assertTrue(permissions.allows(m, "dynamodb:DeleteTable", "arn:aws:dynamodb:us-east-1:1:table/a-mine-t"))
        m.permissions_are_scoped = False
        self.assertTrue(permissions.allows(m, "s3:DeleteBucket", "arn:aws:s3:::anything"))


@unittest.skipIf(mock_aws is None, "needs moto")
class AwsTests(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
        self.addCleanup(self.mock.stop)
        self.session = boto3.Session(region_name=REGION, aws_access_key_id="x", aws_secret_access_key="x")
        self.ddb, self.s3, self.ecr = (self.session.client(c) for c in ("dynamodb", "s3", "ecr"))

    def make_table(self, name, **kw):
        self.ddb.create_table(TableName=name, KeySchema=[{"AttributeName": "module_id", "KeyType": "HASH"}], BillingMode="PAY_PER_REQUEST",
                              AttributeDefinitions=[{"AttributeName": "module_id", "AttributeType": "S"}], **kw)

    def make_bucket(self, name, n=3):
        self.s3.create_bucket(Bucket=name)
        self.s3.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
        for i in range(n):
            self.s3.put_object(Bucket=name, Key=f"k{i % 2}", Body=b"x")
        if n:
            self.s3.delete_object(Bucket=name, Key="k0")


class ClearTests(AwsTests):
    def test_every_version_goes(self):
        self.make_bucket("bkt", 5)
        self.assertTrue(holds(self.session, "aws_s3_bucket", "bkt"))
        self.assertEqual(teardown.empty_bucket(self.s3, "bkt"), 6)        # 5 versions and a delete marker
        self.assertFalse(holds(self.session, "aws_s3_bucket", "bkt"))
        self.s3.delete_bucket(Bucket="bkt")

    def test_a_refused_delete_is_an_error(self):
        s3 = mock.Mock()
        s3.list_object_versions.return_value = {"Versions": [{"Key": "k", "VersionId": "1"}]}
        s3.delete_objects.return_value = {"Errors": [{"Key": "k", "Code": "AccessDenied", "Message": "locked"}]}
        with self.assertRaisesRegex(RuntimeError, "could not empty bucket b: AccessDenied on k"):
            teardown.empty_bucket(s3, "b")

    def test_images_go_and_a_stuck_store_is_an_error(self):
        ecr = mock.Mock()
        pages = [[{"imageIds": [{"imageDigest": "index"}, {"imageDigest": "child"}]}], [{"imageIds": [{"imageDigest": "child"}]}], [{"imageIds": []}]]
        ecr.get_paginator.return_value.paginate.side_effect = pages
        ecr.batch_delete_image.side_effect = [{"imageIds": [{"imageDigest": "index"}], "failures": [{"failureReason": "referenced"}]},
                                              {"imageIds": [{"imageDigest": "child"}]}]
        self.assertEqual(teardown.empty_images(ecr, "r"), 2)
        ecr.get_paginator.return_value.paginate.side_effect = [pages[0]]
        ecr.batch_delete_image.side_effect = [{"imageIds": [], "failures": [{"failureReason": "referenced"}]}]
        with self.assertRaisesRegex(RuntimeError, "could not empty image store r: referenced"):
            teardown.empty_images(ecr, "r")

    def test_table_protection_is_switched_off(self):
        self.make_table("t", DeletionProtectionEnabled=True)
        self.assertFalse(holds(self.session, "aws_dynamodb_table", "t"))
        teardown.unprotect_table(self.session, "t", wait=lambda s: None)
        self.ddb.delete_table(TableName="t")

    def test_an_empty_page_is_read_past_and_a_huge_table_counts_as_data(self):
        session, more = mock.Mock(), {"Items": [], "LastEvaluatedKey": {"k": {"S": "a"}}}
        session.client.return_value.scan.side_effect = [more, {"Items": [{}]}]
        self.assertTrue(holds(session, "aws_dynamodb_table", "t"))
        session.client.return_value.scan.side_effect = [more, {"Items": []}]
        self.assertFalse(holds(session, "aws_dynamodb_table", "t"))
        session.client.return_value.scan = mock.Mock(return_value=more)
        self.assertTrue(holds(session, "aws_dynamodb_table", "t"))

    def test_only_rows_without_an_expiry_are_data(self):
        self.make_table("t")
        self.ddb.put_item(TableName="t", Item={"module_id": {"S": "throttle"}, "ttl": {"N": "1"}})
        self.assertFalse(holds(self.session, "aws_dynamodb_table", "t", ttl="ttl"))
        self.assertTrue(holds(self.session, "aws_dynamodb_table", "t"))
        self.ddb.put_item(TableName="t", Item={"module_id": {"S": "a notebook"}})
        self.assertTrue(holds(self.session, "aws_dynamodb_table", "t", ttl="ttl"))

    def test_a_catalogs_own_tables_are_not_data(self):
        session = mock.Mock()
        pages = [{"TableList": [{"Name": "usage"}]}, {"TableList": [{"Name": "somebodys"}]}]
        session.client.return_value.get_paginator.return_value.paginate.side_effect = [pages[:1], pages]
        self.assertFalse(holds(session, "aws_glue_catalog_database", "lake", known=frozenset({"usage"})))
        self.assertTrue(holds(session, "aws_glue_catalog_database", "lake", known=frozenset({"usage"})))

    def test_a_workgroup_is_deleted_with_its_history(self):
        athena = self.session.client("athena")
        athena.create_work_group(Name="wg")
        self.assertFalse(holds(self.session, "aws_athena_workgroup", "wg"))
        athena.start_query_execution(QueryString="select 1", WorkGroup="wg", ResultConfiguration={"OutputLocation": "s3://x/"})
        self.assertTrue(holds(self.session, "aws_athena_workgroup", "wg"))
        s = teardown.Store(address="", type="aws_athena_workgroup", name="wg", arn="", empty=True)
        self.assertTrue(teardown.clear([s], lambda _: self.session, lambda _: None))       # so the plan is made again
        self.assertNotIn("wg", [w["Name"] for w in athena.list_work_groups()["WorkGroups"]])
        self.assertFalse(teardown.clear([], lambda _: self.session, lambda _: None))


class UninstallTests(AwsTests):
    """runner.main._uninstall with moto behind it; OpenTofu is the part that is faked."""
    def setUp(self):
        super().setUp()
        self.make_table("reg")
        self.make_bucket("x-files")
        self.make_table("x-mail", DeletionProtectionEnabled=True)
        self.ddb.put_item(TableName="x-mail", Item={"module_id": {"S": "a letter"}})
        installs.upsert(self.session, "reg", module_id="m", version="1", state_key="s")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plans = [plan(table("mail", deletion_protection_enabled=True), bucket("files"))]
        self.applied = []

    def apply(self, args, cwd, env=None):
        self.applied.append(args)
        self.ddb.delete_table(TableName="x-mail")
        self.s3.delete_bucket(Bucket="x-files")

    def uninstall(self, *, delete_data, apply=None, permissions_=()):
        m = types.SimpleNamespace(module_id="m", facies=None, permissions_are_scoped=bool(permissions_),
                                  required_permissions=list(permissions_))
        plans = iter(self.plans + [self.plans[-1]] * 3)
        with mock.patch.dict(os.environ), mock.patch.object(runner, "_plan_removal", lambda *a: next(plans)), \
                mock.patch.object(runner, "_tofu", apply or self.apply), mock.patch.object(runner, "_retire_blocks", return_value=None) as retire:
            os.environ.pop("STRATA_DEPLOY_ROLE_ARN", None)
            try:
                runner._uninstall(self.session, m, tofu_dir=Path(self.tmp.name), deploy_env=lambda: None, region=REGION, delete_data=delete_data,
                                  install_table="reg", module_id="m", job_id="j")
            finally:
                self.retired = retire.called
        return installs.get(self.session, "reg", "m")["status"]

    def status(self):
        return installs.get(self.session, "reg", "m")["status"]

    def test_without_the_flag_nothing_changes(self):
        with self.assertRaises(teardown.Stopped) as stopped:
            self.uninstall(delete_data=False)
        self.assertIn("stratactl uninstall m --delete-data", str(stopped.exception))
        self.assertEqual((self.applied, self.retired, self.status()), ([], False, "INSTALLED"))
        self.assertTrue(self.ddb.describe_table(TableName="x-mail")["Table"]["DeletionProtectionEnabled"])
        self.assertTrue(holds(self.session, "aws_s3_bucket", "x-files"))

    def test_with_it_everything_goes(self):
        self.assertEqual(self.uninstall(delete_data=True), "REMOVED")
        self.assertEqual(self.applied, [["apply", "-input=false", "destroy.bin"]])

    def test_a_module_without_data_needs_no_flag(self):
        self.plans = [plan(change("aws_lambda_function", "f", {}))]
        self.assertEqual(self.uninstall(delete_data=False, apply=lambda *a, **k: None), "REMOVED")

    def test_a_bucket_refilled_meanwhile_is_emptied_again(self):
        calls = []

        def apply(args, cwd, env=None):
            calls.append(args)
            if len(calls) == 1:
                self.ddb.delete_table(TableName="x-mail")
                self.s3.put_object(Bucket="x-files", Key="late", Body=b"x")
                raise RuntimeError("tofu apply failed (exit 1)")
            self.s3.delete_bucket(Bucket="x-files")
        self.plans = [self.plans[0], plan(bucket("files"))]
        self.assertEqual(self.uninstall(delete_data=True, apply=apply), "REMOVED")
        self.assertEqual(len(calls), 2)

    def test_any_other_failure_stands_and_is_recorded(self):
        def apply(*a, **k):
            raise RuntimeError("tofu apply failed (exit 1)")
        self.plans = [self.plans[0], plan(change("aws_lambda_function", "f", {}))]
        with self.assertRaisesRegex(RuntimeError, r"^tofu apply failed"):
            self.uninstall(delete_data=True, apply=apply)
        self.assertEqual(self.status(), "REMOVE_FAILED")

    def test_a_store_the_module_may_not_delete_is_never_emptied(self):
        mine = [{"service": "dynamodb", "actions": ["dynamodb:*"], "resources": ["arn:aws:dynamodb:*:*:table/x-mail"]}]
        with self.assertRaisesRegex(teardown.Stopped, "do not include s3:DeleteBucket"):
            self.uninstall(delete_data=True, permissions_=mine)
        self.assertEqual((self.applied, self.status()), ([], "INSTALLED"))
        self.assertTrue(holds(self.session, "aws_s3_bucket", "x-files"))

    def test_the_narrow_session_asks_for_those_rights_only(self):
        sts = mock.Mock()
        sts.client.return_value.assume_role.return_value = {"Credentials": {"AccessKeyId": "a", "SecretAccessKey": "b", "SessionToken": "c"}}
        store = teardown.Store(address="", type="aws_s3_bucket", name="b", arn="arn:aws:s3:::b")
        with mock.patch.dict(os.environ, {"STRATA_DEPLOY_ROLE_ARN": "arn:aws:iam::1:role/d"}):
            runner._narrow_session(sts, REGION, teardown.statements(store))
        policy = json.loads(sts.client.return_value.assume_role.call_args.kwargs["Policy"])
        self.assertEqual({r for s in policy["Statement"] for r in [s["Resource"]]}, {"arn:aws:s3:::b", "arn:aws:s3:::b/*"})


    def test_a_modules_block_files_go_with_rights_to_that_folder_only(self):
        self.ddb.create_table(TableName="blocks", BillingMode="PAY_PER_REQUEST",
                              KeySchema=[{"AttributeName": "module_id", "KeyType": "HASH"}, {"AttributeName": "block_version", "KeyType": "RANGE"}],
                              AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("module_id", "block_version")])
        blocks = self.session.resource("dynamodb").Table("blocks")
        for owner in ("m", "other"):
            blocks.put_item(Item={"module_id": owner, "block_version": "app#1.0.0", "block_id": "app", "version": "1.0.0", "status": "active"})
            self.s3.put_object(Bucket="x-files", Key=f"external-blocks/{owner}/app/1.0.0/index.html", Body=b"x")
        asked = []

        def narrow(session, region, statements):
            asked.extend(statements)
            return session
        with mock.patch.object(runner, "_narrow_session", narrow):
            runner._remove_blocks(self.session, REGION, "m", ("x-files", blocks))
        self.assertEqual([r["module_id"] for r in blocks.scan()["Items"]], ["other"])
        self.assertEqual([o["Key"] for o in self.s3.list_objects_v2(Bucket="x-files", Prefix="external-blocks/")["Contents"]],
                         ["external-blocks/other/app/1.0.0/index.html"])
        self.assertEqual(asked[0]["Condition"], {"StringLike": {"s3:prefix": "external-blocks/m/*"}})
        self.assertEqual(asked[1]["Resource"], "arn:aws:s3:::x-files/external-blocks/m/*")
        self.assertEqual(asked[2]["Condition"], {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["m"]}})


class CommandTests(unittest.TestCase):
    def test_the_options_reach_the_runner(self):
        from strata import cli
        for argv, module, data in ((["uninstall", "stratalake", "--delete-data", "--yes"], "stratalake", True),
                                   (["uninstall", "stratalake"], "stratalake", False), (["dev", "uninstall", "--delete-data"], "stratabi_dev", True)):
            with mock.patch.object(_common, "launch", return_value=0) as launch:
                self.assertEqual(cli.main(argv), 0)
            self.assertEqual((launch.call_args.kwargs["module_spec"], launch.call_args.kwargs["delete_data"]), (module, data))

    def test_a_runner_without_the_check_refuses_the_job(self):
        from strata.registry import jobs
        self.assertNotIn(jobs.CHECKED_UNINSTALL, ("install", "update", "uninstall", "destroy"))   # all that 1.9.0 knows
        self.assertFalse(jobs.CHECKED_UNINSTALL.startswith("sandbox_"))

    def test_a_modules_credentials_reach_its_own_state_only(self):
        m = types.SimpleNamespace(permissions_are_scoped=True, required_permissions=[])
        s = permissions.build_session_policy(m, state_bucket="b", lock_table="t", state_key="lake/module.tfstate")["Statement"][0]
        self.assertEqual(s["Resource"], ["arn:aws:s3:::b", "arn:aws:s3:::b/lake/module.tfstate"])

    def test_stratabi_stays_while_modules_run_on_it(self):
        rec = [{"module_id": "stratabi", "status": "INSTALLED"}, {"module_id": "stratalake", "status": "REMOVE_FAILED"},
               {"module_id": "strataindex", "status": "INSTALLED"}, {"module_id": "gone", "status": "REMOVED"}]
        with self.assertRaisesRegex(StrataError, "still has modules installed: strataindex, stratalake"):
            _common.check_dependents(rec, "stratabi")
        _common.check_dependents([rec[0], rec[3]], "stratabi")
        _common.check_dependents([*rec, {"module_id": "stratabi_dev", "status": "INSTALLED"}], "stratabi_dev")

    def test_deleting_data_is_confirmed_by_name(self):
        def confirm(answer, yes=False):
            with mock.patch("builtins.input", side_effect=[answer]):
                _common.confirm_removal("stratabi", "1.9.2", ACCOUNT, REGION, yes)
        confirm("stratabi")
        confirm(AssertionError("not asked"), yes=True)
        for answer in ("y", "yes", "", EOFError()):
            with self.assertRaisesRegex(StrataError, "Nothing was changed"):
                confirm(answer)


@unittest.skipIf(mock_aws is None, "needs moto")
class BootstrapDestroyTests(AwsTests):
    def setUp(self):
        super().setUp()
        self.make_table("strataci_install_registry")
        self.make_bucket("strataci-b")
        self.s3.put_object(Bucket="strataci-b", Key="bootstrap/terraform.tfstate", Body=b"{}")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls, self.broken, self.pointed_at = [], False, "strataci-b"

    def run_destroy(self, answer=ACCOUNT, **kw):
        doc = plan(change("aws_s3_bucket", "strataci", {"bucket": "strataci-b"}),
                   change("aws_dynamodb_table", "install_registry", {"name": "strataci_install_registry"}))

        def run(cmd, **k):
            self.calls.append(cmd[1])
            if cmd[1] == "apply" and not self.broken:
                self.s3.delete_bucket(Bucket="strataci-b")
            return types.SimpleNamespace(returncode=int(cmd[1] == "apply" and self.broken), stdout=json.dumps(doc), stderr="")
        settings = types.SimpleNamespace(profile=None, region=REGION, resolved_bucket=lambda a: self.pointed_at)
        with mock.patch.object(bootstrap.subprocess, "run", run), mock.patch("builtins.input", side_effect=[answer]):
            return bootstrap._destroy(settings, self.session, ACCOUNT, REGION, "tofu", Path(self.tmp.name), **kw)

    def test_it_empties_its_bucket_and_finishes(self):
        self.assertEqual(self.run_destroy(), 0)
        self.assertEqual(self.calls, ["init", "plan", "show", "apply"])
        self.assertFalse(Path(self.tmp.name, "zz_destroy_override.tf").exists())   # a later bootstrap keeps its protection

    def test_it_refuses_while_modules_are_installed(self):
        installs.upsert(self.session, "strataci_install_registry", module_id="stratabi", version="1", state_key="s")
        with self.assertRaisesRegex(StrataError, "still manages stratabi. Nothing was removed"):
            self.run_destroy()
        self.assertNotIn("apply", self.calls)
        self.assertTrue(holds(self.session, "aws_s3_bucket", "strataci-b"))
        self.assertEqual(self.run_destroy(leave_modules=True), 0)

    def test_it_refuses_over_an_install_that_failed_half_way(self):
        doc = {"resources": [{"mode": "managed", "type": "aws_vpc", "instances": [{}]}]}
        self.s3.put_object(Bucket="strataci-b", Key="stratabi/platform.tfstate", Body=json.dumps(doc).encode())
        with self.assertRaisesRegex(StrataError, r"an unfinished install \(stratabi/platform.tfstate\)"):
            self.run_destroy()
        self.assertTrue(holds(self.session, "aws_s3_bucket", "strataci-b"))
        self.s3.put_object(Bucket="strataci-b", Key="stratabi/platform.tfstate", Body=b'{"resources": []}')   # since removed
        self.assertEqual(self.run_destroy(), 0)

    def test_it_refuses_while_a_job_holds_a_lock(self):
        self.ddb.create_table(TableName="locks", KeySchema=[{"AttributeName": "LockID", "KeyType": "HASH"}], BillingMode="PAY_PER_REQUEST",
                              AttributeDefinitions=[{"AttributeName": "LockID", "AttributeType": "S"}])
        self.ddb.put_item(TableName="locks", Item={"LockID": {"S": "b/x-md5"}, "Digest": {"S": "0"}})
        doc = plan(change("aws_dynamodb_table", "tf_locks", {"name": "locks"}))
        self.assertEqual(bootstrap._still_deployed(self.session, doc, None), [])
        self.ddb.put_item(TableName="locks", Item={"LockID": {"S": "b/x"}, "Info": {"S": "{}"}})
        self.assertEqual(bootstrap._still_deployed(self.session, doc, None), ["a job that is running (b/x)"])

    def test_it_never_empties_a_bucket_it_was_not_pointed_at(self):
        self.make_bucket("strataci-c")
        self.s3.put_object(Bucket="strataci-c", Key="bootstrap/terraform.tfstate", Body=b"{}")
        self.pointed_at = "strataci-c"
        with self.assertRaisesRegex(StrataError, "of another bucket, strataci-b"):
            self.run_destroy()
        self.assertTrue(holds(self.session, "aws_s3_bucket", "strataci-b"))

    def test_a_state_that_cannot_be_read_is_not_replaced_by_an_old_copy(self):
        Path(self.tmp.name, "terraform.tfstate").write_text("{}")
        from botocore.exceptions import ClientError
        refused = mock.Mock()
        refused.client.return_value.get_object.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        self.session = refused
        with self.assertRaisesRegex(StrataError, "could not read StrataCI's state"):
            self.run_destroy()
        self.assertEqual(self.calls, [])

    def test_a_wrong_answer_changes_nothing(self):
        for answer in ("yes", EOFError()):
            self.assertEqual(self.run_destroy(answer), 1)
        self.assertNotIn("apply", self.calls)
        self.assertTrue(holds(self.session, "aws_s3_bucket", "strataci-b"))

    def test_a_failure_is_a_message_not_a_traceback(self):
        self.broken = True
        with self.assertRaisesRegex(StrataError, "removed only in part"):
            self.run_destroy()


if __name__ == "__main__":
    unittest.main()
