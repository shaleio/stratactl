"""A module you built yourself, installed from its directory: `stratactl install ./my-module`.

No AWS, no StrataHQ: the S3 client, the runner and the job store are mocked. These check what goes into the
bundle (an allow-list, never state or variable files), that it is reproducible, that nothing weakens
verification (a licensed manifest and a signature-required deployment are refused, before any upload), and
that the install reaches the runner through the customer-bucket artifact path with no entitlement call.

Run: python -m unittest discover -s tests  (from the stratactl package root)
"""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from strata.artifacts import local
from strata.commands import _common
from strata.errors import ArtifactError, StrataError

MANIFEST = {"module_id": "demo_mod", "version": "1.2.3", "entrypoint": "tofu", "state_key": "demo_mod/module.tfstate",
            "supports_destroy": True}


def make_module(root: Path, manifest=None, pkg=True, build_script=True, manifest_dir=".") -> Path:
    (root / manifest_dir).mkdir(parents=True, exist_ok=True)
    (root / manifest_dir / "stratabi-module.json").write_text(json.dumps(manifest or MANIFEST))
    (root / "module.json").write_text('{"module_id": "demo_mod"}')
    (root / "llm_context.txt").write_text("how to use")
    (root / "tofu").mkdir(exist_ok=True)
    (root / "tofu" / "main.tf").write_text("# tofu")
    (root / "blocks" / "app").mkdir(parents=True, exist_ok=True)
    (root / "blocks" / "app" / "index.html").write_text("<html></html>")
    if pkg:
        (root / "tofu" / "pkg").mkdir()
        (root / "tofu" / "pkg" / "handler.py").write_text("x = 1")
    if build_script:
        (root / "scripts").mkdir(exist_ok=True)
        (root / "scripts" / "build.sh").write_text("echo build")
    # things that must never ship
    (root / "tofu" / "terraform.tfvars").write_text('token = "secret"')
    (root / "tofu" / "prod.auto.tfvars.json").write_text("{}")
    (root / "tofu" / "terraform.tfstate").write_text("{}")
    (root / "tofu" / ".terraform").mkdir()
    (root / "tofu" / ".terraform" / "provider.bin").write_text("x")
    (root / "tofu" / "pkg" / "__pycache__").mkdir(exist_ok=True) if pkg else None
    (root / ".env").write_text("SECRET=1")
    (root / "strata.yaml").write_text("secret: 1")
    (root / "media").mkdir(exist_ok=True)
    (root / "media" / "big.mp4").write_text("video")
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "harness.html").write_text("<html></html>")
    return root


class TestIsLocalSpec(unittest.TestCase):
    def test_paths_and_ids(self):
        with tempfile.TemporaryDirectory() as d:
            mod = make_module(Path(d) / "m")
            self.assertTrue(local.is_local_spec(str(mod)))
            self.assertFalse(local.is_local_spec("demo_mod"))
            self.assertFalse(local.is_local_spec("customer_s3/demo_mod"))
            self.assertFalse(local.is_local_spec("s3://bucket/artifacts/demo_mod/1.2.3/module.zip"))
            self.assertFalse(local.is_local_spec("https://example.com/demo_mod.zip"))
            self.assertFalse(local.is_local_spec(str(Path(d) / "missing")))


class TestPrepare(unittest.TestCase):
    def test_allow_list_and_exclusions(self):
        with tempfile.TemporaryDirectory() as d:
            b = local.prepare(str(make_module(Path(d) / "m")), Path(d) / "out")
            names = set(zipfile.ZipFile(b.zip_path).namelist())
            self.assertEqual((b.module_id, b.version), ("demo_mod", "1.2.3"))
            self.assertEqual(names, {"stratabi-module.json", "module.json", "llm_context.txt", "tofu/main.tf",
                                     "tofu/pkg/handler.py", "blocks/app/index.html"})
            self.assertIn("unsigned", b.notice)

    def test_manifest_in_stratahq_bundle_dir(self):
        with tempfile.TemporaryDirectory() as d:
            b = local.prepare(str(make_module(Path(d) / "m", manifest_dir="stratahq-bundle")), Path(d) / "out")
            self.assertIn("stratabi-module.json", zipfile.ZipFile(b.zip_path).namelist())

    def test_reproducible(self):
        with tempfile.TemporaryDirectory() as d:
            m = make_module(Path(d) / "m")
            self.assertEqual(local.prepare(str(m), Path(d) / "a").sha256, local.prepare(str(m), Path(d) / "b").sha256)

    def test_missing_pkg_asks_for_the_build(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ArtifactError, "scripts/build.sh"):
                local.prepare(str(make_module(Path(d) / "m", pkg=False)), Path(d) / "out")

    def test_licensed_manifest_refused(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ArtifactError, "StrataHQ licence"):
                local.prepare(str(make_module(Path(d) / "m", {**MANIFEST, "license": "stratahq"})), Path(d) / "out")

    def test_not_a_module(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "empty").mkdir()
            with self.assertRaisesRegex(ArtifactError, "not a module directory"):
                local.prepare(str(Path(d) / "empty"), Path(d) / "out")

    def test_zip_you_built(self):
        with tempfile.TemporaryDirectory() as d:
            z = Path(d) / "mine.zip"
            with zipfile.ZipFile(z, "w") as zf:
                zf.writestr("stratabi-module.json", json.dumps(MANIFEST))
                zf.writestr("tofu/main.tf", "# tofu")
            b = local.prepare(str(z))
            self.assertEqual((b.module_id, b.zip_path), ("demo_mod", z.resolve()))
            bad = Path(d) / "bad.zip"
            with zipfile.ZipFile(bad, "w") as zf:
                zf.writestr("readme.txt", "x")
            with self.assertRaisesRegex(ArtifactError, "no stratabi-module.json"):
                local.prepare(str(bad))


class TestLaunch(unittest.TestCase):
    def setUp(self):
        self.s3 = mock.MagicMock()
        self.s3.head_object.side_effect = Exception("404")
        self.sess = mock.MagicMock()
        self.sess.client.return_value = self.s3
        self.runner = mock.MagicMock()
        self.runner.start.return_value = {"build_id": "b1"}
        self.patches = [
            mock.patch.object(_common.aws_session, "make_session", return_value=self.sess),
            mock.patch.object(_common.aws_session, "account_id", return_value="111111111111"),
            mock.patch.object(_common, "_prepare_tfvars"),
            mock.patch.object(_common.jobs, "create", return_value=SimpleNamespace(job_id="j1")),
            mock.patch.object(_common.jobs, "attach_build"),
            mock.patch.object(_common.launcher, "for_settings", return_value=self.runner),
            mock.patch.object(_common, "stream_build", return_value="SUCCEEDED"),
            mock.patch.object(_common.hq, "check_entitlement", side_effect=AssertionError("StrataHQ was contacted")),
        ]
        self.mocks = [p.start() for p in self.patches]
        self.addCleanup(lambda: [p.stop() for p in self.patches])
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bundle = local.prepare(str(make_module(Path(self.tmp.name) / "m")), Path(self.tmp.name) / "out")

    def settings(self, require_signature=False, public_key=None):
        return SimpleNamespace(
            region="us-east-1", source="stratahq", resolved_bucket=lambda account: "my-artifacts",
            customer=SimpleNamespace(install_table="i", jobs_table="j", lock_table="l"),
            hq=SimpleNamespace(region=None, public_key=public_key, require_signature=require_signature,
                               binding_public_key=None))

    def launch(self, settings, **kw):
        return _common.launch(settings, action="install", module_spec=self.bundle.source, version="latest",
                              local_bundle=self.bundle, assume_yes=True, **kw)

    def test_uploads_to_the_customer_location_and_runs_without_hq(self):
        rc = self.launch(self.settings())
        self.assertEqual(rc, 0)
        put = self.s3.put_object.call_args.kwargs
        self.assertEqual((put["Bucket"], put["Key"]), ("my-artifacts", "artifacts/demo_mod/1.2.3/module.zip"))
        env = self.runner.start.call_args.kwargs["env"]
        self.assertEqual(env["STRATA_ARTIFACT_S3"], "s3://my-artifacts/artifacts/demo_mod/1.2.3/module.zip")
        self.assertEqual(env["STRATA_ARTIFACT_SHA256"], self.bundle.sha256)
        self.assertEqual((env["STRATA_MODULE"], env["STRATA_VERSION"]), ("demo_mod", "1.2.3"))
        self.assertNotIn("STRATA_ARTIFACT_SIGNATURE", env)
        self.assertNotIn("STRATA_REQUIRE_SIGNATURE", env)

    def test_signature_required_refuses_before_any_upload(self):
        with self.assertRaisesRegex(StrataError, "unsigned"):
            self.launch(self.settings(require_signature=True))
        self.s3.put_object.assert_not_called()
        self.runner.start.assert_not_called()

    def test_allow_unsigned_is_the_explicit_escape_hatch(self):
        with mock.patch.dict("os.environ", {"STRATA_ALLOW_UNSIGNED": "1"}):
            self.assertEqual(self.launch(self.settings(require_signature=True)), 0)

    def test_different_bundle_for_the_same_version_needs_confirmation(self):
        self.s3.head_object.side_effect = None
        self.s3.head_object.return_value = {"Metadata": {"sha256": "0" * 64}}
        with mock.patch("builtins.input", return_value="n"):
            with self.assertRaisesRegex(StrataError, "unchanged"):
                _common.launch(self.settings(), action="install", module_spec=self.bundle.source, version="latest",
                               local_bundle=self.bundle, assume_yes=False)
        self.s3.put_object.assert_not_called()


if __name__ == "__main__":
    unittest.main()
