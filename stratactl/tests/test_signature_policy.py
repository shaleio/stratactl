"""Once StrataHQ's signing key is pinned, StrataHQ bundles must be signed; customer-built bundles
are only held to it when require_signature is set; STRATA_ALLOW_UNSIGNED=1 is the escape hatch."""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from strata.artifacts.source import KIND_CUSTOMER, KIND_PUBLIC, KIND_STRATAHQ
from strata.commands._common import signature_required


def settings(public_key=None, require=False):
    return SimpleNamespace(hq=SimpleNamespace(public_key=public_key, require_signature=require))


class TestSignaturePolicy(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("STRATA_ALLOW_UNSIGNED", None)

    def test_a_pinned_key_makes_stratahq_bundles_require_a_signature(self):
        self.assertTrue(signature_required(settings(public_key="MFkw..."), KIND_STRATAHQ))
        self.assertFalse(signature_required(settings(public_key=None), KIND_STRATAHQ))   # nothing to verify with yet
        self.assertFalse(signature_required(settings(public_key=""), KIND_STRATAHQ))

    def test_customer_built_bundles_follow_require_signature_only(self):
        for kind in (KIND_CUSTOMER, KIND_PUBLIC):
            self.assertFalse(signature_required(settings(public_key="MFkw..."), kind))
            self.assertTrue(signature_required(settings(public_key="MFkw...", require=True), kind))
            self.assertTrue(signature_required(settings(require="true"), kind))

    def test_the_escape_hatch_is_explicit(self):
        os.environ["STRATA_ALLOW_UNSIGNED"] = "1"
        self.assertFalse(signature_required(settings(public_key="MFkw...", require=True), KIND_STRATAHQ))

    def test_the_packaged_defaults_have_a_place_for_the_key(self):
        from importlib import resources
        text = resources.files("strata.config").joinpath("defaults.toml").read_text(encoding="utf-8")
        self.assertIn("public_key", text)


if __name__ == "__main__":
    unittest.main()
