"""`tofu test` for the sandbox guard rails, and the bootstrap's packaged infra.

  * the policy module's own tests (tests/tofu/render_sandbox_policies/tests): offline, always run when
    tofu or terraform is on PATH;
  * the bootstrap's sandbox pipeline with a mocked AWS provider (tests/tofu/bootstrap): needs the AWS
    provider downloaded for `tofu init`, so it runs only with STRATACTL_TOFU_TESTS=1.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from sandbox_policies_render import HARNESS, MODULE, tofu_bin
from strata.commands import bootstrap as bootstrap_cmd

INFRA = MODULE.parents[1]


class ExtractTest(unittest.TestCase):
    def test_the_bootstrap_extracts_its_local_modules(self):
        with tempfile.TemporaryDirectory() as d:
            written = bootstrap_cmd._extract_infra(Path(d))
            self.assertIn("sandbox.tf", written)
            self.assertIn("sandbox_detection.tf", written)
            self.assertIn("modules/sandbox_policies/main.tf", written)
            self.assertTrue(Path(d, "modules", "sandbox_policies", "outputs.tf").is_file())


@unittest.skipUnless(tofu_bin(), "needs tofu or terraform")
class TofuTest(unittest.TestCase):
    def run_tofu(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([tofu_bin(), *args], cwd=str(cwd), capture_output=True, text=True)

    def test_policy_module(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "main.tf").write_text(HARNESS.read_text(encoding="utf-8").replace(
                "../../../src/strata/bootstrap/infra/modules/sandbox_policies", MODULE.as_posix()), encoding="utf-8")
            shutil.copytree(HARNESS.parent / "tests", root / "tests")
            self.assertEqual(self.run_tofu(root, "init", "-input=false", "-no-color").returncode, 0)
            out = self.run_tofu(root, "test", "-no-color")
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    @unittest.skipUnless(os.environ.get("STRATACTL_TOFU_TESTS") == "1", "set STRATACTL_TOFU_TESTS=1 (downloads the AWS provider)")
    def test_bootstrap_sandbox_pipeline(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bootstrap_cmd._extract_infra(root)
            (root / "tests").mkdir()
            shutil.copy(Path(__file__).parent / "tofu" / "bootstrap" / "sandbox.tftest.hcl", root / "tests")
            init = self.run_tofu(root, "init", "-input=false", "-backend=false", "-no-color")
            self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
            self.assertEqual(self.run_tofu(root, "validate", "-no-color").returncode, 0)
            out = self.run_tofu(root, "test", "-no-color")
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)


if __name__ == "__main__":
    unittest.main()
