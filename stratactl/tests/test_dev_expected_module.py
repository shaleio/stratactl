"""`stratactl dev install` deploys the StrataBI SDK data plane and nothing else: it names the
module the runner may deploy, and the runner refuses any other bundle."""
import types
import unittest
from unittest import mock

from strata.artifacts import sdk_release
from strata.commands import platform
from strata.runner.main import check_expected_module


class DevInstallNamesItsModule(unittest.TestCase):
    def _run(self, source):
        args = types.SimpleNamespace(source=source, version="latest", env=None, reconfigure=False,
                                     allow_replace=False)
        found = sdk_release.SdkRelease("1.9.9", "https://github.com/x/stratabi_dev-1.9.9-module.zip", "0" * 64)
        with mock.patch.object(platform._common, "launch", return_value=0) as launch, \
                mock.patch.object(sdk_release, "find", return_value=found):
            platform.run_dev(object(), args)
        return launch.call_args.kwargs

    def test_every_dev_source_expects_the_dev_module(self):
        for source in (None, "customer_s3", "public", "https://github.com/x/releases/download/v1/b.zip",
                       "s3://my-bucket/any/name.zip"):
            self.assertEqual(self._run(source)["expect_module"], platform.DEV_MODULE, source)


class RunnerRefusesAnotherBundle(unittest.TestCase):
    def test_the_dev_bundle_passes(self):
        check_expected_module("stratabi_dev", "stratabi_dev")

    def test_another_modules_bundle_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "installs 'stratabi_dev', but the bundle is 'stratabi_platform'"):
            check_expected_module("stratabi_platform", "stratabi_dev")

    def test_jobs_that_name_no_module_are_unchanged(self):
        check_expected_module("anything", None)
        check_expected_module("anything", "")


if __name__ == "__main__":
    unittest.main()
