"""StrataHQ bundles must be signed, key or no key; customer-built bundles are only held to it when
require_signature is set; a teardown is never trapped; STRATA_ALLOW_UNSIGNED=1 is the escape hatch."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from strata.artifacts import bundle
from strata.artifacts.source import KIND_CUSTOMER, KIND_PUBLIC, KIND_STRATAHQ, resolve_source
from strata.commands import _common, fetch_runtime
from strata.commands._common import check_signable, signature_required
from strata.errors import ArtifactError, ConfigError, StrataError


def settings(public_key=None, require=False):
    return SimpleNamespace(hq=SimpleNamespace(public_key=public_key, require_signature=require))


class Case(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("STRATA_ALLOW_UNSIGNED", None)


class TestSignaturePolicy(Case):
    def test_stratahq_bundles_require_a_signature_with_or_without_a_key(self):
        for key in ("MFkw...", None, ""):
            for action in ("install", "update"):
                self.assertTrue(signature_required(settings(public_key=key), KIND_STRATAHQ, action))

    def test_customer_built_bundles_follow_require_signature_only(self):
        for kind in (KIND_CUSTOMER, KIND_PUBLIC):
            self.assertFalse(signature_required(settings(public_key="MFkw..."), kind))
            self.assertTrue(signature_required(settings(public_key="MFkw...", require=True), kind))
            self.assertTrue(signature_required(settings(require="true"), kind))

    def test_a_teardown_from_your_own_copy_is_never_trapped(self):
        """`stratactl uninstall mine` resolves to the default source, stratahq, whatever installed it."""
        for key in ("MFkw...", None):
            self.assertFalse(signature_required(settings(public_key=key), KIND_STRATAHQ, "uninstall", delivery="local"))
        self.assertTrue(signature_required(settings(public_key="MFkw..."), KIND_STRATAHQ, "destroy", delivery="managed"))
        self.assertTrue(signature_required(settings(require=True), KIND_STRATAHQ, "uninstall", delivery="local"))

    def test_the_escape_hatch_is_explicit(self):
        os.environ["STRATA_ALLOW_UNSIGNED"] = "1"
        self.assertFalse(signature_required(settings(public_key="MFkw...", require=True), KIND_STRATAHQ))

    def test_what_cannot_be_verified_is_refused_with_the_reason(self):
        with self.assertRaisesRegex(StrataError, "has no signature"):
            check_signable(settings(public_key="MFkw..."), "m", "1.0.0", None)
        with self.assertRaisesRegex(StrataError, "signing key is not configured"):
            check_signable(settings(), "m", "1.0.0", "MEUC...")
        check_signable(settings(public_key="MFkw..."), "m", "1.0.0", "MEUC...")

    def test_without_a_key_stratahq_is_not_even_asked(self):
        """Its answer records a delivery, for an install that would then be refused."""
        s = SimpleNamespace(hq=SimpleNamespace(public_key="", require_signature=False, region="us-east-1"),
                            source=KIND_STRATAHQ, region="us-east-1", resolved_bucket=lambda account: "b",
                            customer=SimpleNamespace(bucket="b", install_table="i", jobs_table="j"))
        with mock.patch.object(_common.aws_session, "make_session"), \
                mock.patch.object(_common.aws_session, "account_id", return_value="111122223333"), \
                mock.patch.object(_common.hq, "check_entitlement") as asked, \
                mock.patch.object(_common.jobs, "create") as job, \
                self.assertRaisesRegex(StrataError, "signing key is not configured"):
            _common.launch(s, action="install", module_spec="stratalake", version="1.9.0", cli_source=KIND_STRATAHQ,
                           env_name="dev")
        asked.assert_not_called()
        job.assert_not_called()


class TestFetchRuntime(Case):
    def fetch(self, key, signature):
        ent = SimpleNamespace(artifact_url="https://x/stratabi-1.whl", sha256=None, signature=signature, version="1")
        with tempfile.TemporaryDirectory() as tmp:
            s = SimpleNamespace(region="us-east-1", runtime=SimpleNamespace(module_id="stratabi-runtime", dist_dir=tmp),
                                hq=SimpleNamespace(public_key=key, require_signature=False, region=None))
            with mock.patch.object(fetch_runtime.aws_session, "make_session"), \
                    mock.patch.object(fetch_runtime.aws_session, "account_id", return_value="111122223333"), \
                    mock.patch.object(fetch_runtime.hq, "check_entitlement", return_value=ent), \
                    mock.patch.object(fetch_runtime.bundle, "download_url",
                                      side_effect=lambda url, dest: Path(dest).write_bytes(b"w")), \
                    mock.patch.object(fetch_runtime.bundle, "verify_signature"):
                try:
                    return fetch_runtime.run(s, SimpleNamespace(version="1", dir=tmp)), list(Path(tmp).iterdir())
                except StrataError as exc:
                    return str(exc), list(Path(tmp).iterdir())

    def test_the_wheel_is_kept_only_when_its_signature_verifies(self):
        self.assertEqual(self.fetch("MFkw...", "MEUC...")[0], 0)
        for key, signature, why in (("", "MEUC...", "key is not configured"), ("MFkw...", None, "no signature")):
            said, kept = self.fetch(key, signature)
            self.assertIn(why, said)
            self.assertEqual(kept, [])


class TestHttpsOnly(unittest.TestCase):
    def test_a_plain_http_address_is_refused(self):
        for url in ("http://example.com/m.zip", "HTTP://example.com/m.zip"):
            with self.assertRaisesRegex(ConfigError, "https only"):
                resolve_source(url, settings())
        for url in ("http://example.com/m.zip", "file:///etc/passwd", "ftp://x/m.zip"):
            with self.assertRaisesRegex(ArtifactError, "https only"):
                bundle.download_url(url, Path("never-written"))
        self.assertFalse(Path("never-written").exists())

    def test_a_redirect_away_from_https_is_refused(self):
        request = bundle.urllib.request.Request("https://example.com/m.zip")
        handler = bundle._HttpsRedirects()
        with self.assertRaisesRegex(ArtifactError, "away from https"):
            handler.redirect_request(request, None, 302, "Found", {}, "http://example.com/m.zip")
        onward = handler.redirect_request(request, None, 302, "Found", {}, "https://cdn.example.com/m.zip")
        self.assertEqual(onward.full_url, "https://cdn.example.com/m.zip")


class TestPackagedKey(unittest.TestCase):
    def test_the_packaged_key_is_empty_or_a_usable_one(self):
        """The release job refuses an empty one (.github/workflows/release.yml)."""
        import base64
        import tomllib
        from importlib import resources

        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import load_der_public_key

        text = resources.files("strata.config").joinpath("defaults.toml").read_text(encoding="utf-8")
        key = tomllib.loads(text)["hq"]["public_key"]
        if key:
            loaded = load_der_public_key(base64.b64decode(key, validate=True))
            self.assertIsInstance(loaded, ec.EllipticCurvePublicKey)


if __name__ == "__main__":
    unittest.main()
