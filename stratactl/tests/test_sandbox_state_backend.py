"""The sandbox state backend runs with the deploy session in OpenTofu's environment: no credentials
are written to any file (R2, 2026-12-09: the runner's own credentials sat in the module's folder,
readable by the module's code with file()). The deploy session reaches only its own state key and
lock (its session tags and session policy)."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from strata.runner import sandbox_guard, sandbox_runner


class StateBackendTest(unittest.TestCase):
    def test_init_writes_no_credentials_and_uses_the_deploy_session_only(self):
        calls = []
        cfg = {"bucket": "strataci-1-us-east-1", "region": "us-east-1", "locks": "strataci_tf_locks"}
        deploy_env = {"AWS_ACCESS_KEY_ID": "AKIADEPLOY", "AWS_SECRET_ACCESS_KEY": "deploy-secret", "AWS_SESSION_TOKEN": "t"}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("strata.runner.main._tofu", lambda args, cwd, env=None: calls.append((args, env))):
            sandbox_runner._init(Path(d), cfg, "sandbox/stratabi/x_facies_1_abcd/terraform.tfstate", deploy_env)
            self.assertEqual(sorted(os.listdir(d)), [], "init writes nothing into the module's folder")
        args, env = calls[0]
        self.assertIs(env, deploy_env)
        self.assertIn("-backend-config=key=sandbox/stratabi/x_facies_1_abcd/terraform.tfstate", args)
        joined = " ".join(args)
        for secret in ("AKIA", "deploy-secret", "access_key", "secret_key", "token"):
            self.assertNotIn(secret, joined)

    def test_no_backend_credential_file_helper_remains(self):
        self.assertFalse(hasattr(sandbox_runner, "_backend_credentials"))

    def test_tofu_gets_the_deploy_session_and_nothing_else_from_the_build(self):
        build = {"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/abc", "AWS_ACCESS_KEY_ID": "AKIARUNNER",
                 "AWS_SECRET_ACCESS_KEY": "runner-secret", "AWS_SESSION_TOKEN": "runner-token", "STRATA_ARTIFACT_S3": "s3://x",
                 "STRATA_PKG": "evil", "CODEBUILD_BUILD_ID": "p:1", "AWS_PROFILE": "x", "PATH": "/usr/bin", "HOME": "/root"}
        creds = {"AccessKeyId": "AKIADEPLOY", "SecretAccessKey": "deploy-secret", "SessionToken": "deploy-token"}
        with mock.patch.dict(os.environ, build, clear=True):
            env = sandbox_guard.tofu_env(creds, "us-east-1")
        self.assertEqual(env["AWS_ACCESS_KEY_ID"], "AKIADEPLOY")
        self.assertEqual(env["AWS_SESSION_TOKEN"], "deploy-token")
        self.assertEqual(env["AWS_EC2_METADATA_DISABLED"], "true")
        self.assertEqual(env["PATH"], "/usr/bin")
        for k in ("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "STRATA_ARTIFACT_S3", "STRATA_PKG", "CODEBUILD_BUILD_ID", "AWS_PROFILE"):
            self.assertNotIn(k, env)
        self.assertNotIn("runner-secret", " ".join(env.values()))


if __name__ == "__main__":
    unittest.main()
