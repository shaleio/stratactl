"""Renaming an installed module (strata.rename): one transaction moves the install record, stored
settings follow, and the runner refuses two live installs sharing one state object."""
from __future__ import annotations

import unittest

from strata import rename
from strata.errors import StrataError
from strata.registry import installs

try:
    import boto3
    from moto import mock_aws
except ImportError:  # pragma: no cover
    mock_aws = None

OLD = {"module_id": "stratadev", "version": "1.8.2", "state_key": "stratadev/module.tfstate", "status": "INSTALLED",
       "delivery": "local", "bundle_uri": "s3://b/x.zip", "outputs": {"service_url": "https://x/forge/"}}


class PlanTests(unittest.TestCase):
    def test_the_new_record_is_the_old_one_under_the_new_id(self):
        rec = rename.plan(OLD, None, "stratadev", "strataforge")
        self.assertEqual(rec["module_id"], "strataforge")
        self.assertEqual(rec["renamed_from"], "stratadev")
        self.assertEqual(rec["state_key"], OLD["state_key"])
        self.assertEqual(rec["outputs"], OLD["outputs"])

    def test_refusals(self):
        for old_rec, new_rec, old, new in [
            (None, None, "stratadev", "strataforge"),                                   # nothing installed
            ({**OLD, "status": "REMOVED"}, None, "stratadev", "strataforge"),
            ({**OLD, "status": "RENAMED", "renamed_to": "x"}, None, "stratadev", "strataforge"),
            (OLD, {"module_id": "strataforge", "status": "INSTALLED"}, "stratadev", "strataforge"),
            ({**OLD, "facies": {"facies_id": "f"}}, None, "stratadev", "strataforge"),
            (OLD, None, "stratadev", "stratadev"),
            (OLD, None, "stratadev", "Bad-Id"),
        ]:
            with self.assertRaises(StrataError):
                rename.plan(old_rec, new_rec, old, new)
        # A removed record under the new id may be replaced.
        self.assertEqual(rename.plan(OLD, {"module_id": "strataforge", "status": "REMOVED"}, "stratadev", "strataforge")["module_id"],
                         "strataforge")

    def test_one_live_install_per_state_object(self):
        recs = [OLD, {"module_id": "gone", "state_key": "g", "status": "REMOVED"}]
        with self.assertRaisesRegex(RuntimeError, "stratactl rename stratadev strataforge"):
            rename.check_shared_state(recs, "strataforge", "stratadev/module.tfstate", ["stratadev"])
        with self.assertRaisesRegex(RuntimeError, "is the state of the installed module"):
            rename.check_shared_state(recs, "other", "stratadev/module.tfstate")
        rename.check_shared_state(recs, "stratadev", "stratadev/module.tfstate")                 # its own state
        rename.check_shared_state([{**OLD, "status": "RENAMED"}], "strataforge", "stratadev/module.tfstate")


@unittest.skipIf(mock_aws is None, "needs moto")
class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
        self.session = boto3.Session(region_name="us-east-1")
        ddb = self.session.client("dynamodb")
        ddb.create_table(TableName="reg", KeySchema=[{"AttributeName": "module_id", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "module_id", "AttributeType": "S"}], BillingMode="PAY_PER_REQUEST")
        s3 = self.session.client("s3")
        s3.create_bucket(Bucket="strataci-test")
        s3.put_object(Bucket="strataci-test", Key="config/stratadev.auto.tfvars.json", Body=b'{"aws_mcp": "knowledge"}')
        self.session.resource("dynamodb").Table("reg").put_item(Item=OLD)

    def tearDown(self):
        self.mock.stop()

    def test_dry_run_changes_nothing_then_the_rename_moves_record_and_settings(self):
        out = rename.apply(self.session, "reg", "strataci-test", "stratadev", "strataforge", dry_run=True)
        self.assertEqual(out["settings"], "s3://strataci-test/config/strataforge.auto.tfvars.json")
        self.assertIsNone(installs.get(self.session, "reg", "strataforge"))
        rename.apply(self.session, "reg", "strataci-test", "stratadev", "strataforge")
        new = installs.get(self.session, "reg", "strataforge")
        old = installs.get(self.session, "reg", "stratadev")
        self.assertEqual((new["status"], new["state_key"], new["renamed_from"]), ("INSTALLED", OLD["state_key"], "stratadev"))
        self.assertEqual((old["status"], old["renamed_to"]), ("RENAMED", "strataforge"))
        body = self.session.client("s3").get_object(Bucket="strataci-test", Key="config/strataforge.auto.tfvars.json")["Body"].read()
        self.assertEqual(body, b'{"aws_mcp": "knowledge"}')
        with self.assertRaises(StrataError):                                                    # only once
            rename.apply(self.session, "reg", "strataci-test", "stratadev", "strataforge")


if __name__ == "__main__":
    unittest.main()
