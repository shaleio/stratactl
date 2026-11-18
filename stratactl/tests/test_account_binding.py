"""StrataHQ's account binding: a bundle issued to one AWS account installs there and only there.
The message format is a contract with StrataHQ (lambda/entitlement/_binding.py); both repos pin it
with the same vector."""
import base64
import types
import unittest
from unittest import mock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from strata.artifacts import bundle
from strata.artifacts.manifest import validate
from strata.commands import _common
from strata.errors import ArtifactError
from strata.runner.main import check_binding

VECTOR = (b"stratahq-binding/v1\n"
          b"account=123456789012\n"
          b"module=stratamail\n"
          b"version=1.8.0\n"
          b"sha256=" + b"ab" * 32)
ACCOUNT, OTHER, SHA = "123456789012", "210987654321", "ab" * 32


def keypair():
    key = ec.generate_private_key(ec.SECP256R1())
    der = key.public_key().public_bytes(serialization.Encoding.DER,
                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    return key, base64.b64encode(der).decode()


def bind(key, account=ACCOUNT, module="stratamail", version="1.8.0", sha=SHA):
    return base64.b64encode(key.sign(bundle.binding_message(account, module, version, sha),
                                     ec.ECDSA(hashes.SHA256()))).decode()


def manifest(licensed=True):
    data = {"module_id": "stratamail", "version": "1.8.0", "entrypoint": "tofu",
            "state_key": "stratamail/terraform.tfstate"}
    if licensed:
        data["license"] = "stratahq"
    return validate(data)


class Message(unittest.TestCase):
    def test_the_message_is_the_shared_contract(self):
        self.assertEqual(bundle.binding_message(ACCOUNT, "stratamail", "1.8.0", "AB" * 32), VECTOR)


class VerifyBinding(unittest.TestCase):
    def setUp(self):
        self.key, self.pub = keypair()

    def test_a_binding_for_this_account_and_bundle_verifies(self):
        bundle.verify_binding(ACCOUNT, "stratamail", "1.8.0", SHA, bind(self.key), self.pub)

    def test_another_account_another_bundle_or_another_key_is_refused(self):
        b = bind(self.key)
        with self.assertRaisesRegex(ArtifactError, f"not issued to account {OTHER}"):
            bundle.verify_binding(OTHER, "stratamail", "1.8.0", SHA, b, self.pub)
        with self.assertRaises(ArtifactError):
            bundle.verify_binding(ACCOUNT, "stratamail", "1.8.0", "cd" * 32, b, self.pub)
        with self.assertRaises(ArtifactError):
            bundle.verify_binding(ACCOUNT, "stratamail", "1.9.0", SHA, b, self.pub)
        _, other_pub = keypair()
        with self.assertRaises(ArtifactError):
            bundle.verify_binding(ACCOUNT, "stratamail", "1.8.0", SHA, b, other_pub)


class RunnerPolicy(unittest.TestCase):
    def setUp(self):
        self.key, self.pub = keypair()

    def test_a_licensed_bundle_installs_with_its_binding(self):
        self.assertTrue(check_binding(manifest(), ACCOUNT, SHA, bind(self.key), self.pub, "install"))

    def test_a_licensed_bundle_without_a_binding_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, f"no binding to account {ACCOUNT}"):
            check_binding(manifest(), ACCOUNT, SHA, None, self.pub, "install")

    def test_a_licensed_bundle_copied_to_another_account_is_refused(self):
        with self.assertRaises(ArtifactError):
            check_binding(manifest(), OTHER, SHA, bind(self.key, account=ACCOUNT), self.pub, "update")

    def test_a_customer_bundle_needs_no_binding(self):
        self.assertFalse(check_binding(manifest(licensed=False), ACCOUNT, SHA, None, self.pub, "install"))

    def test_teardown_never_needs_one(self):
        self.assertFalse(check_binding(manifest(), OTHER, SHA, None, self.pub, "destroy"))

    def test_without_the_key_pinned_nothing_changes(self):
        self.assertFalse(check_binding(manifest(), ACCOUNT, SHA, None, None, "install"))


class RecordedBinding(unittest.TestCase):
    def test_reused_only_for_the_version_it_was_issued_for(self):
        settings = types.SimpleNamespace(customer=types.SimpleNamespace(install_table="t"))
        rec = {"module_id": "stratamail", "version": "1.8.0", "binding": "Zm9v"}
        with mock.patch.object(_common.installs, "get", return_value=rec):
            self.assertEqual(_common._recorded_binding(object(), settings, "stratamail", "1.8.0"), "Zm9v")
            self.assertIsNone(_common._recorded_binding(object(), settings, "stratamail", "1.9.0"))


if __name__ == "__main__":
    unittest.main()
