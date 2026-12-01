"""External HTML blocks: package validation, and publishing that is complete-or-absent,
immutable per version and removable in a safe order.

Run: python -m pytest tests/test_blocks.py   (from the stratactl package root)
No network or AWS: S3 and DynamoDB are small in-memory fakes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from strata import blocks
from strata.errors import ManifestError, RegistryError

ENTRY = ('<!doctype html><html><head><link rel="stylesheet" href="assets/lib.min.css"></head><body>'
         '<div id="c"></div><script src="assets/lib.min.js"></script><script>draw()</script></body></html>')


def package(root: Path, name="timeseries", manifest=None, files=None, drop=()) -> Path:
    """Write a block directory. `manifest` overrides keys (None removes one); `files` adds or
    replaces files; `drop` removes default files."""
    base = {
        "contract": 1, "block": name, "version": "1.0.0", "name": "Time series",
        "entry": "renderer.html", "assets": ["assets/lib.min.js", "assets/lib.min.css"],
        "schema": "options.schema.json",
        "example": {"options": {"x": "t"}},
        "third_party": [{"name": "lib", "version": "1.2.3", "license": "MIT",
                         "files": ["assets/lib.min.js", "assets/lib.min.css"], "notice": "licenses/lib-LICENSE.txt"}],
    }
    for k, v in (manifest or {}).items():
        if v is None:
            base.pop(k, None)
        else:
            base[k] = v
    content = {
        "renderer.html": ENTRY,
        "assets/lib.min.js": "var lib=1;",
        "assets/lib.min.css": ".u{color:red}",
        "options.schema.json": json.dumps({"type": "object", "additionalProperties": False,
                                           "properties": {"x": {"type": "string"}}}),
        "licenses/lib-LICENSE.txt": "MIT License",
    }
    content.update(files or {})
    block_dir = root / "blocks" / name
    if block_dir.exists():                      # each call writes the package afresh
        shutil.rmtree(block_dir)
    for rel, body in content.items():
        if rel in drop:
            continue
        path = block_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(body, bytes):
            path.write_bytes(body)
        else:
            path.write_text(body, encoding="utf-8")
    (block_dir / "block.json").write_text(json.dumps(base), encoding="utf-8")
    return block_dir


class FakeS3:
    def __init__(self, fail_on=None):
        self.objects, self.log, self.fail_on = {}, [], fail_on

    def put_object(self, Bucket, Key, Body, ContentType, ChecksumSHA256):
        if self.fail_on and Key.endswith(self.fail_on):
            raise RuntimeError("AccessDenied")
        assert base64.b64decode(ChecksumSHA256) == hashlib.sha256(Body).digest(), "S3 would reject this upload"
        self.objects[(Bucket, Key)] = (Body, ContentType)
        self.log.append(("put", Key))

    def head_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise KeyError("404")
        return {"ContentLength": len(self.objects[(Bucket, Key)][0])}

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        self.log.append(("list", Prefix))
        return {"Contents": [{"Key": k} for (b, k) in sorted(self.objects) if b == Bucket and k.startswith(Prefix)]}

    def delete_objects(self, Bucket, Delete):
        for o in Delete["Objects"]:
            self.objects.pop((Bucket, o["Key"]), None)
            self.log.append(("delete", o["Key"]))


class FakeTable:
    name = "stratabi_external_blocks"

    def __init__(self, s3_log=None):
        self.rows, self.log = {}, s3_log if s3_log is not None else []

    @staticmethod
    def _k(key):
        return (key["module_id"], key["block_version"])

    def get_item(self, Key):
        row = self.rows.get(self._k(Key))
        return {"Item": dict(row)} if row else {}

    def put_item(self, Item, ConditionExpression=None):
        key = self._k(Item)
        if ConditionExpression and key in self.rows:
            raise type("ConditionalCheckFailedException", (Exception,), {})("exists")
        self.rows[key] = dict(Item)
        self.log.append(("row", Item["block_version"], Item["status"]))

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues):
        row = self.rows[self._k(Key)]
        row["status"] = ExpressionAttributeValues[":s"]
        row["updated_at"] = ExpressionAttributeValues[":u"]
        self.log.append(("row", Key["block_version"], row["status"]))

    def delete_item(self, Key):
        self.rows.pop(self._k(Key), None)
        self.log.append(("row-deleted", Key["block_version"]))

    def query(self, **kwargs):
        module_id = kwargs["ExpressionAttributeValues"][":m"]
        return {"Items": [dict(r) for (m, _), r in sorted(self.rows.items()) if m == module_id]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def problems(self, **kw) -> str:
        with self.assertRaises(ManifestError) as ctx:
            blocks.load(package(self.root, **kw))
        return str(ctx.exception)


class TestValidation(Base):
    def test_a_good_package_loads_with_a_stable_digest(self):
        pkg = blocks.load(package(self.root))
        self.assertEqual((pkg.block, pkg.version), ("timeseries", "1.0.0"))
        self.assertEqual([f["path"] for f in pkg.files],
                         ["assets/lib.min.css", "assets/lib.min.js", "block.json", "licenses/lib-LICENSE.txt",
                          "options.schema.json", "renderer.html"])
        self.assertRegex(pkg.content_digest, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(pkg.content_digest, blocks.load(pkg.path).content_digest)
        self.assertEqual(blocks.load_bundle(self.root)[0].block, "timeseries")
        self.assertEqual(blocks.load_bundle(self.root / "nothing-here"), [])

    def test_the_shipped_sample_is_valid(self):
        sample = Path(__file__).resolve().parents[3] / "stratadev" / "examples" / "uplot-blocks"
        if not (sample / "blocks").is_dir():
            self.skipTest("the StrataDev checkout with the uPlot sample is not next to this repository")
        (pkg,) = blocks.load_bundle(sample)
        self.assertEqual((pkg.block, pkg.manifest["third_party"][0]["license"]), ("timeseries", "MIT"))

    def test_scripts_and_styles_may_only_be_bundled_declared_files(self):
        remote = ENTRY.replace("<div", '<script src="https://cdn.example.com/x.js"></script><div')
        self.assertIn("cannot load scripts or styles from the network", self.problems(files={"renderer.html": remote}))
        protocol_relative = ENTRY.replace("<div", '<link rel="stylesheet" href="//cdn.example.com/x.css"><div')
        self.assertIn("from the network", self.problems(files={"renderer.html": protocol_relative}))
        undeclared = ENTRY.replace("<div", '<script src="assets/other.js"></script><div')
        self.assertIn("not listed under 'assets'", self.problems(files={"renderer.html": undeclared, "assets/other.js": "1"}))
        unused = self.problems(manifest={"assets": ["assets/lib.min.js", "assets/lib.min.css", "assets/extra.js"]},
                               files={"assets/extra.js": "1"})
        self.assertIn("never loads it", unused)

    def test_third_party_code_must_be_named_licensed_and_carry_its_notice(self):
        self.assertIn("looks like a third-party library", self.problems(manifest={"third_party": None}))
        no_notice = self.problems(drop=("licenses/lib-LICENSE.txt",))
        self.assertIn("'notice' must name the license / notice file shipped in the package", no_notice)
        incomplete = self.problems(manifest={"third_party": [{"name": "lib", "files": ["assets/lib.min.js"],
                                                              "notice": "licenses/lib-LICENSE.txt"}]})
        self.assertIn("'version' is required", incomplete)
        self.assertIn("'license' is required", incomplete)
        self.assertIn("assets/lib.min.css: looks like a third-party library", incomplete)

    def test_manifest_fields(self):
        self.assertIn("'contract' must be one of [1]", self.problems(manifest={"contract": 2}))
        self.assertIn("'version' must look like 1.2.3", self.problems(manifest={"version": "v1"}))
        self.assertIn("they must match", self.problems(manifest={"block": "other"}))
        self.assertIn("'block' must be lowercase", self.problems(name="TimeSeries"))
        self.assertIn("'entry' is required", self.problems(manifest={"entry": None}))
        self.assertIn("must be a relative path inside the block", self.problems(manifest={"entry": "../x.html"}))
        self.assertIn("'height' must be a CSS length", self.problems(manifest={"height": "tall"}))
        self.assertIn("'name' is required", self.problems(manifest={"name": None}))
        several = self.problems(manifest={"version": "x", "contract": 9, "height": "tall"})
        self.assertEqual(several.count("\n  - "), 3)                # every problem, in one go

    def test_schema_and_example_are_checked(self):
        self.assertIn("not valid JSON", self.problems(files={"options.schema.json": "{nope"}))
        self.assertIn("not a valid JSON Schema", self.problems(files={"options.schema.json": '{"type": "no-such-type"}'}))
        self.assertIn("example.options does not match", self.problems(manifest={"example": {"options": {"y": 1}}}))

    def test_only_expected_files_are_allowed(self):
        self.assertIn("file type not allowed", self.problems(files={"tools/build.py": "print(1)"}))
        self.assertIn("may not start with a dot", self.problems(files={".env": "SECRET=1"}))
        self.assertIn("limit", self.problems(files={"assets/big.png": b"x" * (blocks.MAX_FILE_BYTES + 1)}))

    def test_two_blocks_cannot_share_an_id_and_module_ids_are_checked(self):
        with self.assertRaises(ManifestError):
            blocks.check_module_id("Not A Module/..")
        self.assertEqual(blocks.owner_id("uplot_blocks", None), "uplot_blocks")
        facies = {"facies_id": "uplot_blocks_facies_1794859200_a1b2",
                  "registry_module_id": "uplot_blocks_facies_1794859200_a1b2", "origin_module_id": "uplot_blocks"}
        self.assertEqual(blocks.owner_id("uplot_blocks_facies_1794859200_a1b2", facies), facies["registry_module_id"])


class TestAppsAndBridge(Base):
    """StrataBI module schema 1.6.0: an html_app's front end is a package of kind "app"; a block may ask
    for the page's inputs ("bridge": ["params"]) and nothing more."""

    APP = {"kind": "app", "entry": "index.html", "assets": [], "schema": None, "example": None, "third_party": None}

    def module(self, **app):
        doc = {"module_id": "mailapp", "module_type": "html_app",
               "lambdas": [{"function_id": "ui_handler", "handler": "h.handler", "runtime": "python3.12"}],
               "app": {"entry": "app/index.html",
                       "operations": [{"op": "state", "function_id": "ui_handler", "mode": "sync"}], **app}}
        (self.root / "module.json").write_text(json.dumps(doc), encoding="utf-8")

    def app(self, **manifest):
        return package(self.root, name="app", manifest={**self.APP, **manifest},
                       files={"index.html": "<!doctype html><p>mail</p>"})

    def test_kind_and_bridge_are_checked(self):
        self.assertIn("'kind' must be one of block, app", self.problems(manifest={"kind": "aap"}))
        self.assertIn("'bridge' may only be", self.problems(manifest={"bridge": ["params", "call"]}))
        self.assertIn("'bridge' may only be", self.problems(manifest={"bridge": "params"}))
        self.assertEqual(blocks.load(package(self.root, manifest={"bridge": ["params"]})).manifest["bridge"], ["params"])
        with self.assertRaises(ManifestError) as ctx:
            blocks.load(self.app(bridge=["params"]))
        self.assertIn("'bridge' is for blocks", str(ctx.exception))

    def test_an_html_app_bundle_ships_the_app_its_entry_names(self):
        self.app()
        self.module()
        (pkg,) = blocks.load_bundle(self.root)
        self.assertEqual((pkg.block, pkg.manifest["kind"]), ("app", "app"))

    def test_an_html_app_bundle_that_does_not_match_is_refused(self):
        self.module(entry="app/main.html")
        self.app()
        with self.assertRaises(ManifestError) as ctx:
            blocks.load_bundle(self.root)
        self.assertIn("app.entry names main.html", str(ctx.exception))
        self.module(operations=[{"op": "state", "function_id": "nowhere", "mode": "sync"}])
        with self.assertRaises(ManifestError) as ctx:
            blocks.load_bundle(self.root)
        self.assertIn("'nowhere', which is not in lambdas[]", str(ctx.exception))
        self.module(entry="ui/index.html")
        with self.assertRaises(ManifestError) as ctx:
            blocks.load_bundle(self.root)
        self.assertIn("blocks/ui/ is not in the bundle", str(ctx.exception))
        self.assertIn("blocks/app is an app package that module.json app.entry does not name", str(ctx.exception))

    def test_an_app_package_needs_an_html_app_module(self):
        self.app()
        (self.root / "module.json").write_text(json.dumps({"module_id": "x", "module_type": "microservices"}),
                                               encoding="utf-8")
        with self.assertRaises(ManifestError) as ctx:
            blocks.load_bundle(self.root)
        self.assertIn("is not an html_app", str(ctx.exception))


class TestPublish(Base):
    def setUp(self):
        super().setUp()
        self.s3 = FakeS3()
        self.table = FakeTable(self.s3.log)
        self.pkg = blocks.load(package(self.root))

    def publish(self, pkg=None, **kw):
        return blocks.publish(self.s3, self.table, pkg or self.pkg, module_id="uplot_blocks", bucket="sys", **kw)

    def test_files_first_then_the_row(self):
        row, outcome = self.publish(module_version="1.0.0", installed_by="job-1")
        self.assertEqual(outcome, "published")
        kinds = [entry[0] for entry in self.s3.log]
        self.assertEqual(kinds, ["put"] * 6 + ["row"])               # every file, then the registry row
        prefix = "external-blocks/uplot_blocks/timeseries/1.0.0/"
        self.assertEqual(sorted(k for _, k in self.s3.objects),
                         sorted(prefix + f["path"] for f in self.pkg.files))
        self.assertEqual(self.s3.objects[("sys", prefix + "renderer.html")][1], "text/html; charset=utf-8")
        self.assertEqual(row["block_version"], "timeseries#1.0.0")
        self.assertEqual((row["status"], row["contract"], row["s3_bucket"], row["s3_prefix"]),
                         ("active", 1, "sys", prefix))
        self.assertEqual(row["entry_key"], prefix + "renderer.html")
        self.assertEqual(row["schema_key"], prefix + "options.schema.json")
        self.assertEqual(row["content_digest"], self.pkg.content_digest)
        self.assertEqual(row["files"], self.pkg.files)
        self.assertEqual(row["third_party"], [{"name": "lib", "version": "1.2.3", "license": "MIT",
                                               "notice_key": prefix + "licenses/lib-LICENSE.txt"}])
        self.assertEqual((row["origin"], row["origin_module_id"], row["installed_by"]), ("module", "uplot_blocks", "job-1"))

    def test_the_row_holds_pointers_never_content(self):
        row, _ = self.publish()
        text = json.dumps(row)
        self.assertNotIn("draw()", text)
        self.assertNotIn("var lib", text)
        self.assertLess(len(text), 4000)

    def test_a_failed_upload_leaves_no_registry_row_and_a_rerun_finishes(self):
        self.s3.fail_on = "renderer.html"
        with self.assertRaises(RuntimeError):
            self.publish()
        self.assertEqual(self.table.rows, {})                        # never resolvable half-installed
        self.s3.fail_on = None
        _, outcome = self.publish()
        self.assertEqual(outcome, "published")
        self.assertEqual(len(self.table.rows), 1)

    def test_a_file_that_did_not_arrive_blocks_activation(self):
        real_put = self.s3.put_object

        def lossy(**kw):
            if not kw["Key"].endswith("block.json"):
                real_put(**kw)
        self.s3.put_object = lossy
        with self.assertRaises(RegistryError):
            self.publish()
        self.assertEqual(self.table.rows, {})

    def test_publishing_the_same_version_again_changes_nothing(self):
        first, _ = self.publish()
        del self.s3.objects[("sys", first["s3_prefix"] + "assets/lib.min.js")]      # someone deleted a file
        blocks.set_status(self.table, "uplot_blocks", blocks.DISABLED)
        again, outcome = self.publish()
        self.assertEqual(outcome, "unchanged")
        self.assertIn(("sys", first["s3_prefix"] + "assets/lib.min.js"), self.s3.objects)   # restored
        self.assertEqual(self.table.rows[("uplot_blocks", "timeseries#1.0.0")]["status"], "active")
        self.assertEqual(again["installed_at"], first["installed_at"])

    def test_an_installed_version_is_immutable(self):
        self.publish()
        before = dict(self.s3.objects)
        changed = blocks.load(package(self.root, files={"renderer.html": ENTRY.replace("draw()", "draw(2)")}))
        self.assertEqual(len(blocks.conflicts(self.table, [changed], "uplot_blocks")), 1)
        with self.assertRaises(RegistryError) as ctx:
            self.publish(changed)
        self.assertIn("immutable", str(ctx.exception))
        self.assertEqual(self.s3.objects, before)                    # nothing was overwritten
        # Even a disabled version cannot be replaced in place.
        blocks.set_status(self.table, "uplot_blocks", blocks.DISABLED)
        with self.assertRaises(RegistryError):
            self.publish(changed)

    def test_a_new_version_sits_beside_the_old_one(self):
        self.publish()
        newer = blocks.load(package(self.root, manifest={"version": "1.1.0"},
                                    files={"renderer.html": ENTRY.replace("draw()", "draw(2)")}))
        self.assertEqual(blocks.conflicts(self.table, [newer], "uplot_blocks"), [])
        self.publish(newer)
        self.assertEqual(sorted(k[1] for k in self.table.rows), ["timeseries#1.0.0", "timeseries#1.1.0"])
        old = "external-blocks/uplot_blocks/timeseries/1.0.0/renderer.html"
        self.assertIn(b"draw()", self.s3.objects[("sys", old)][0])   # the pinned version is untouched

    def test_a_facies_publishes_under_its_own_id_with_its_lineage(self):
        fid = "uplot_blocks_facies_1794859200_a1b2"
        facies = {"facies_id": fid, "registry_module_id": fid, "origin_module_id": "uplot_blocks",
                  "root_origin_module_id": "uplot_blocks"}
        owner = blocks.owner_id(fid, facies)
        row, _ = blocks.publish(self.s3, self.table, self.pkg, module_id=owner, bucket="sys", facies=facies)
        self.assertEqual(row["module_id"], fid)
        self.assertEqual(row["s3_prefix"], f"external-blocks/{fid}/timeseries/1.0.0/")
        self.assertEqual((row["origin"], row["origin_module_id"], row["facies_id"]), ("facies", "uplot_blocks", fid))
        self.publish()                                               # the origin module, side by side
        self.assertEqual(len(blocks.installed(self.table, fid)), 1)
        self.assertEqual(len(blocks.installed(self.table, "uplot_blocks")), 1)

    def test_removal_disables_then_deletes_files_then_the_row(self):
        self.publish()
        other, _ = blocks.publish(self.s3, self.table, self.pkg, module_id="other_module", bucket="sys")
        # A row that lies about where its files are must not redirect the delete.
        self.table.rows[("uplot_blocks", "timeseries#1.0.0")]["s3_prefix"] = "analyst/dashboards/"
        self.s3.objects[("sys", "analyst/dashboards/keep.json")] = (b"{}", "application/json")
        del self.s3.log[:]
        removed = blocks.remove(self.s3, self.table, "sys", "uplot_blocks")
        self.assertEqual(len(removed), 1)
        kinds = [entry[0] for entry in self.s3.log]
        self.assertEqual(kinds[0], "row")                            # disabled first
        self.assertEqual(self.s3.log[0][2], "disabled")
        self.assertEqual(kinds[-1], "row-deleted")                   # the row goes last
        self.assertEqual(("list", "external-blocks/uplot_blocks/timeseries/1.0.0/"), self.s3.log[1])
        self.assertIn(("sys", "analyst/dashboards/keep.json"), self.s3.objects)
        self.assertEqual(blocks.installed(self.table, "uplot_blocks"), [])
        self.assertEqual(len(blocks.installed(self.table, "other_module")), 1)      # untouched
        self.assertIn(("sys", other["s3_prefix"] + "renderer.html"), self.s3.objects)

    def test_one_version_can_be_disabled_or_removed(self):
        self.publish()
        newer = blocks.load(package(self.root, manifest={"version": "1.1.0"}))
        self.publish(newer)
        blocks.set_status(self.table, "uplot_blocks", blocks.DISABLED, block="timeseries", version="1.0.0")
        statuses = {k[1]: r["status"] for k, r in self.table.rows.items()}
        self.assertEqual(statuses, {"timeseries#1.0.0": "disabled", "timeseries#1.1.0": "active"})
        blocks.remove(self.s3, self.table, "sys", "uplot_blocks", version="1.0.0")
        self.assertEqual([k[1] for k in self.table.rows], ["timeseries#1.1.0"])


class TestInstallerTarget(unittest.TestCase):
    def test_target_comes_from_the_modules_outputs(self):
        outputs = {"stratabi_system_bucket": {"value": "sys", "type": "string"},
                   "external_block_registry_table": {"value": "stratabi_external_blocks"}}
        self.assertEqual(blocks.target_from_outputs(outputs), ("sys", "stratabi_external_blocks"))
        self.assertEqual(blocks.require_target(outputs), ("sys", "stratabi_external_blocks"))
        # A planned output whose value is not known yet has no "value".
        self.assertEqual(blocks.target_from_outputs({"stratabi_system_bucket": {"sensitive": False}}), (None, None))
        with self.assertRaises(ManifestError) as ctx:
            blocks.require_target({"stratabi_system_bucket": {"value": "sys"}})
        self.assertIn("external_block_registry_table", str(ctx.exception))

    def test_publish_bundle_with_no_blocks_needs_no_target(self):
        self.assertEqual(blocks.publish_bundle(None, [], module_id="m", outputs={}), [])


class TestJsonOutput(unittest.TestCase):
    """`blocks list --json` is read by other programs: nothing but the JSON goes to stdout."""

    def _run(self, argv):
        import contextlib
        import io
        from unittest import mock

        from strata import cli, commands

        def fake(settings, args):
            if args.json:
                print(json.dumps([{"module_id": "uplot_blocks", "block_version": "timeseries#1.0.0"}]))
            else:
                print("timeseries 1.0.0 active")
            return 0

        out = io.StringIO()
        with mock.patch.object(cli, "load_settings", lambda overrides: object()), \
                mock.patch.object(commands.blocks, "run", fake), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(argv), 0)
        return out.getvalue()

    def test_json_listing_is_only_json(self):
        rows = json.loads(self._run(["blocks", "list", "--table", "t", "--json"]))
        self.assertEqual(rows[0]["block_version"], "timeseries#1.0.0")

    def test_plain_listing_keeps_the_sign_off(self):
        self.assertTrue(self._run(["blocks", "list", "--table", "t"]).rstrip().endswith("\U0001f528"))


if __name__ == "__main__":
    unittest.main()
