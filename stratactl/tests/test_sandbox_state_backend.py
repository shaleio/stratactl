"""The sandbox state backend uses the runner's credentials, not the deploy role's: the deploy role
is denied StrataCI's own bucket and tables, so `tofu init` was refused reading the sandbox's state
(seen in the sandbox go-live, 2026-11-19)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import boto3

from strata.runner import sandbox_runner


class StateBackendTest(unittest.TestCase):
    def test_init_passes_the_runner_credentials_to_the_backend_only(self):
        session = boto3.Session(aws_access_key_id="AKIARUNNER", aws_secret_access_key="runner-secret",
                                aws_session_token="runner-token", region_name="us-east-1")
        calls = []
        cfg = {"bucket": "strataci-1-us-east-1", "region": "us-east-1", "locks": "strataci_tf_locks"}
        deploy_env = {"AWS_ACCESS_KEY_ID": "AKIADEPLOY"}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("strata.runner.main._tofu", lambda args, cwd, env=None: calls.append((args, env))):
            sandbox_runner._init(Path(d), cfg, "sandbox/stratabi/x_facies_1_abcd/terraform.tfstate", deploy_env, session)
            args, env = calls[0]
            creds = Path(d) / "zz-strataci-state.s3.tfbackend"
            text = creds.read_text()
            self.assertIn('access_key = "AKIARUNNER"', text)
            self.assertIn('token = "runner-token"', text)
            self.assertIn(f"-backend-config={creds.name}", args)
            self.assertIn("-backend-config=workspace_key_prefix=sandbox/workspaces", args)
            self.assertIs(env, deploy_env)          # the providers keep the deploy role
            self.assertNotIn("runner-secret", " ".join(args))   # never on the command line

    def test_bootstrap_limits_the_runner_to_sandbox_lock_keys(self):
        tf = Path(sandbox_runner.__file__).parents[1].joinpath("bootstrap", "infra", "sandbox.tf").read_text()
        self.assertIn('"dynamodb:LeadingKeys" = ["${aws_s3_bucket.strataci.bucket}/sandbox/*"]', tf)
        self.assertIn('Sid      = "NotStrataCIsOwn"', tf)  # the deploy role still never touches StrataCI


if __name__ == "__main__":
    unittest.main()
