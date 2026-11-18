"""Outputs a module marks sensitive never reach the install registry (or the CLI that prints it)."""
import unittest

from strata.runner import sensitive


class SensitiveOutputs(unittest.TestCase):
    def test_sensitive_values_are_masked_and_the_rest_kept(self):
        raw = {
            "system_bucket": {"value": "stratabi-system-1", "type": "string", "sensitive": False},
            "mcp_auth_token": {"value": "s3cr3t", "type": "string", "sensitive": True},
            "env_file_preview": {"value": "STRATABI_MODE=aws\n", "type": "string", "sensitive": False},
            "legacy": "plain",
        }
        safe = sensitive.redact_outputs(raw)
        self.assertEqual(safe["mcp_auth_token"], {"value": sensitive.MASK, "type": "string", "sensitive": True})
        self.assertEqual(safe["system_bucket"], raw["system_bucket"])
        self.assertEqual(safe["env_file_preview"], raw["env_file_preview"])
        self.assertEqual(safe["legacy"], "plain")
        self.assertNotIn("s3cr3t", repr(safe))
        self.assertEqual(raw["mcp_auth_token"]["value"], "s3cr3t")   # the runner's own copy is untouched

    def test_nothing_in_nothing_out(self):
        self.assertEqual(sensitive.redact_outputs(None), {})


if __name__ == "__main__":
    unittest.main()
