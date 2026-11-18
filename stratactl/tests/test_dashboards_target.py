"""`stratactl dashboards` syncs git-registered dashboards of a StrataBI Enterprise deployment
(dashboards-as-code is an Enterprise feature) and refuses a Developer Edition data plane."""
import types
import unittest
from unittest import mock

from strata.commands import dashboards
from strata.errors import ConfigError


def settings(bucket="", table="", pinned=""):
    return types.SimpleNamespace(
        dashboards=types.SimpleNamespace(bucket=bucket, git_registry_table=table, pinned_table=pinned,
                                         prefix="analyst/dashboards", local_dir="dashboards"),
        customer=types.SimpleNamespace(install_table="strataci_install_registry"))


def enterprise_install(record):
    return mock.patch.multiple("strata.commands.dashboards", _enterprise_record=lambda s: record)


ENTERPRISE = {"status": "installed", "outputs": {
    "system_bucket": {"value": "acme-stratabi-system", "sensitive": False},
    "dashboard_git_registry_table": {"value": "acme-dashboard-git-registry", "sensitive": False},
    "dashboard_pinned_table": {"value": "acme-dashboard-pinned", "sensitive": False}}}


def dev_install(bucket):
    record = {"status": "installed", "outputs": {"system_bucket": {"value": bucket, "sensitive": False}}}
    return mock.patch("strata.commands.dev._record", return_value=(object(), record))


class DashboardsTarget(unittest.TestCase):
    def setUp(self):
        patcher = enterprise_install(None)   # no Enterprise install in these cases (and no AWS call)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_nothing_is_taken_from_a_dev_install(self):
        with dev_install("stratabi-dev-system-1"):
            with self.assertRaisesRegex(ConfigError, "No StrataBI Enterprise deployment"):
                dashboards._cfg(settings(), need_registry=True)

    def test_a_developer_edition_bucket_is_refused(self):
        with dev_install("stratabi-dev-system-1"):
            with self.assertRaisesRegex(ConfigError, "Developer Edition data plane.*stratabi dashboards push"):
                dashboards._cfg(settings("stratabi-dev-system-1", "t"), need_registry=True)

    def test_an_enterprise_deployment_is_used(self):
        with dev_install("stratabi-dev-system-1"):
            d = dashboards._cfg(settings("acme-stratabi-system", "acme-dashboard-git-registry"), need_registry=True)
        self.assertEqual((d.bucket, d.git_registry_table), ("acme-stratabi-system", "acme-dashboard-git-registry"))

    def test_without_any_dev_install_the_configured_deployment_is_used(self):
        with mock.patch("strata.commands.dev._record", side_effect=RuntimeError("no aws")):
            d = dashboards._cfg(settings("acme-stratabi-system"), need_registry=False)
        self.assertEqual(d.bucket, "acme-stratabi-system")

    def test_git_sync_still_needs_the_registry_table(self):
        with mock.patch("strata.commands.dev._record", side_effect=RuntimeError("no aws")):
            with self.assertRaisesRegex(ConfigError, "git-registry table"):
                dashboards._cfg(settings("acme-stratabi-system"), need_registry=True)


class FromTheEnterpriseInstall(unittest.TestCase):
    def test_bucket_and_tables_come_from_the_enterprise_install(self):
        with enterprise_install(ENTERPRISE), dev_install("stratabi-dev-system-1"):
            d = dashboards._cfg(settings(), need_registry=True)
        self.assertEqual((d.bucket, d.git_registry_table, d.pinned_table),
                         ("acme-stratabi-system", "acme-dashboard-git-registry", "acme-dashboard-pinned"))

    def test_explicit_settings_win(self):
        with enterprise_install(ENTERPRISE), dev_install("x"):
            d = dashboards._cfg(settings("other-bucket", "other-table"), need_registry=True)
        self.assertEqual((d.bucket, d.git_registry_table, d.pinned_table),
                         ("other-bucket", "other-table", "acme-dashboard-pinned"))

    def test_an_install_without_the_outputs_still_needs_configuration(self):
        with enterprise_install({"status": "installed", "outputs": {}}), dev_install("x"):
            with self.assertRaisesRegex(ConfigError, "No StrataBI Enterprise deployment"):
                dashboards._cfg(settings(), need_registry=True)


if __name__ == "__main__":
    unittest.main()
