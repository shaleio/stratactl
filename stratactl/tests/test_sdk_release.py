"""`stratactl dev install` without a source: the SDK's GitHub release, read strictly, never StrataHQ."""
from __future__ import annotations

import http.client as http_client
import io
import json
import types
import unittest
import urllib.error
from unittest import mock

from strata.artifacts import sdk_release
from strata.commands import _common, platform
from strata.errors import StrataError

GOOD = {"module_id": "stratabi_dev", "version": "1.9.10", "artifact": "stratabi_dev-1.9.10-module.zip", "sha256": "a" * 64}


class FindTests(unittest.TestCase):
    def find(self, answer, version="latest"):
        self.asked = []

        def open_https(url, timeout):
            self.asked.append(url)
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(answer if isinstance(answer, bytes) else json.dumps(answer).encode())
        with mock.patch.object(sdk_release, "open_https", open_https):
            return sdk_release.find(version)

    def test_latest_and_a_version(self):
        for version in ("latest", "1.9.10", "v1.9.10"):
            got = self.find(GOOD, version)
            self.assertEqual((got.version, got.sha256), ("1.9.10", "a" * 64))
            self.assertEqual(got.url, "https://github.com/shaleio/stratabi-dev/releases/download/v1.9.10/stratabi_dev-1.9.10-module.zip")
        self.assertEqual(self.asked, ["https://github.com/shaleio/stratabi-dev/releases/download/v1.9.10/stratabi_dev-release.json"])
        self.find(GOOD)
        self.assertEqual(self.asked, ["https://github.com/shaleio/stratabi-dev/releases/latest/download/stratabi_dev-release.json"])

    def test_a_manifest_that_says_anything_else_is_refused(self):
        bad = [{"module_id": "stratabi"}, {"version": "1.9.10/../../x"}, {"version": 1}, {"artifact": "https://elsewhere/x.zip"},
               {"artifact": "stratabi_dev-1.9.9-module.zip"}, {"sha256": ""}, {"sha256": "A" * 64}, {"sha256": None}]
        for change in bad:
            with self.assertRaisesRegex(StrataError, "Nothing was started", msg=str(change)):
                self.find({**GOOD, **change})
        for raw in (b"", b"<html>", b"[]", b"null", b"x" * (1024 * 1024 + 1), b"\xff\xfe"):
            with self.assertRaisesRegex(StrataError, "Nothing was started"):
                self.find(raw)
        with self.assertRaisesRegex(StrataError, "Nothing was started"):      # another version than the one asked for
            self.find(GOOD, "1.9.9")

    def test_what_the_operator_reads_when_there_is_none(self):
        def http(code):
            return urllib.error.HTTPError("u", code, "x", None, None)
        for answer, version, text in ((http(404), "1.9.9", "StrataBI SDK 1.9.9 is not a release that has a data-plane bundle"),
                                      (http(404), "latest", "No StrataBI SDK release with a data-plane bundle was found"),
                                      (http(403), "latest", "answered 403: GitHub, or a proxy"), (urllib.error.URLError("no route"), "latest", "could not reach"),
                                      (http_client.BadStatusLine("x"), "latest", "could not reach"), (b"<html>blocked</html>", "latest", "the page of a proxy")):
            with self.assertRaisesRegex(StrataError, text) as caught:
                self.find(answer, version)
            self.assertIn("--source s3://", str(caught.exception))
        for version in ("", "1.9", "../x", "1.9.9/../..", "latest/x"):
            with self.assertRaisesRegex(StrataError, "is not a version"):
                self.find(GOOD, version)
            self.assertEqual(self.asked, [])


class SourceTests(unittest.TestCase):
    """Whoever set their own bucket as the source, in whatever way, keeps it."""
    def source(self, argv, env=None):
        import os
        from strata import cli
        found = sdk_release.SdkRelease("1.9.10", "https://x/y.zip", "a" * 64)
        with mock.patch.dict(os.environ, env or {}), mock.patch.object(sdk_release, "find", return_value=found) as find, \
                mock.patch.object(_common, "launch", return_value=0) as launch:
            self.assertEqual(cli.main(argv), 0)
        kw = launch.call_args.kwargs
        return (kw.get("cli_source") or kw["module_spec"]), find.called

    def test_an_explicit_source_is_never_replaced_by_github(self):
        own = ("customer_s3", False)
        self.assertEqual(self.source(["dev", "install", "--source", "customer_s3"]), own)
        self.assertEqual(self.source(["--source", "customer_s3", "dev", "install"]), own)
        self.assertEqual(self.source(["--source", "customer_s3", "install-stratabi-dev"]), own)
        self.assertEqual(self.source(["dev", "install"], {"STRATA_SOURCE": "customer_s3"}), own)
        self.assertEqual(self.source(["dev", "install", "--source", "s3://mine/x.zip"]), ("s3://mine/x.zip", False))
        self.assertEqual(self.source(["dev", "install"]), ("https://x/y.zip", True))

    def test_dev_install_takes_the_options_its_messages_name(self):
        from strata import cli
        found = sdk_release.SdkRelease("1.9.10", "https://x/y.zip", "a" * 64)
        with mock.patch.object(sdk_release, "find", return_value=found), mock.patch.object(_common, "launch", return_value=0) as launch:
            cli.main(["dev", "install", "--reconfigure", "--allow-replace"])
        self.assertTrue(launch.call_args.kwargs["reconfigure"] and launch.call_args.kwargs["allow_replace"])


class InstallTests(unittest.TestCase):
    def test_the_runner_gets_the_release_and_its_checksum(self):
        args = types.SimpleNamespace(source=None, version="latest", env=None)
        with mock.patch.object(sdk_release, "find", return_value=sdk_release.SdkRelease("1.9.10", "https://x/y.zip", "a" * 64)) as find, \
                mock.patch.object(_common, "launch", return_value=0) as launch:
            platform.run_dev(object(), args)
            platform.run_dev(object(), types.SimpleNamespace(source="s3://mine/x.zip", version="1.0.0", env=None))
        self.assertEqual(find.call_count, 1)                                   # an explicit source asks GitHub nothing
        first, second = (c.kwargs for c in launch.call_args_list)
        self.assertEqual((first["module_spec"], first["version"], first["sha256"]), ("https://x/y.zip", "1.9.10", "a" * 64))
        self.assertEqual((second["module_spec"], second["sha256"]), ("s3://mine/x.zip", None))

    def test_launch_passes_the_checksum_to_the_job_and_never_asks_stratahq(self):
        from strata.config.models import Settings
        started = {}

        class Runner:
            def start(self, session, *, job_id, env, **kw):
                started.update(env)
                return {"build_id": "b"}
        with mock.patch.object(_common.aws_session, "make_session"), mock.patch.object(_common.aws_session, "account_id", return_value="123456789012"), \
                mock.patch.object(_common, "_prepare_tfvars"), mock.patch.object(_common, "jobs"), \
                mock.patch.object(_common.launcher, "for_settings", return_value=Runner()), mock.patch.object(_common, "stream_build", return_value="SUCCEEDED"), \
                mock.patch.object(_common.hq, "check_entitlement", side_effect=AssertionError("StrataHQ was asked")):
            _common.launch(Settings(), action="install", module_spec="https://x/y.zip", version="1.9.10", module_id_override="stratabi_dev", sha256="a" * 64)
            self.assertEqual((started["STRATA_ARTIFACT_URL"], started["STRATA_ARTIFACT_SHA256"]), ("https://x/y.zip", "a" * 64))
            with mock.patch("builtins.print") as said:
                _common.launch(Settings(), action="install", module_spec="https://x/y.zip?sig=abc", version="1.9.10", module_id_override="stratabi_dev")
            self.assertEqual(started["STRATA_ARTIFACT_URL"], "https://x/y.zip?sig=abc")
            self.assertNotIn("sig=abc", str(said.call_args_list))
            with self.assertRaisesRegex(StrataError, "stratactl dev install"):
                _common.launch(Settings(), action="update", module_spec="stratabi_dev", version="latest", cli_source="stratahq")


class LogTests(unittest.TestCase):
    """The live log can lose lines; the reason a job stopped is in its record, and the operator always reads it."""
    def drain(self, pages):
        from strata.runner import logs as runner_logs
        client, shown = mock.Mock(), []
        client.exceptions.ResourceNotFoundException = KeyError
        client.get_log_events.side_effect = pages
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            token = runner_logs._drain(client, "g", "s", None, shown)
        self.assertEqual(out.getvalue(), "".join(m if m.endswith("\n") else m + "\n" for m in shown))
        return token, shown

    def test_every_page_is_read(self):
        def page(text, token):
            return {"events": [{"message": text}], "nextForwardToken": token}
        self.assertEqual(self.drain([page("a\n", "1"), page("b", "2"), {"events": [], "nextForwardToken": "2"}]), ("2", ["a\n", "b"]))

    def launch(self, streamed, recorded):
        from strata.config.models import Settings
        said = []

        def stream(session, build, shown):
            shown.extend(streamed)
            return "FAILED"
        jobs = mock.Mock()
        jobs.get.return_value = {"error": recorded}
        with mock.patch.object(_common.aws_session, "make_session"), mock.patch.object(_common.aws_session, "account_id", return_value="123456789012"), \
                mock.patch.object(_common.installs, "get", return_value={"version": "1", "status": "INSTALLED"}), mock.patch.object(_common, "jobs", jobs), \
                mock.patch.object(_common.launcher, "for_settings"), mock.patch.object(_common, "stream_build", stream), \
                mock.patch("builtins.print", lambda *a, **k: said.append(" ".join(map(str, a)))):
            self.assertEqual(_common.launch(Settings(), action="uninstall", module_spec="stratalake", version="installed", cli_source="customer_s3"), 1)
        return "\n".join(said)

    def test_a_lost_list_is_printed_from_the_record(self):
        report = "Nothing was removed. Uninstalling stratalake deletes this data for good:\n  table  registry\nTo delete it:\n  x --delete-data"
        self.assertIn(report, self.launch(["Plan: 19 to destroy.\n"], report))
        self.assertIn(report, self.launch([report.splitlines()[0] + "\n"], report))            # half of it arrived
        self.assertNotIn(report, self.launch([line + "\n" for line in report.splitlines()], report))
        self.assertIn("did not finish", self.launch([], None))


if __name__ == "__main__":
    unittest.main()
