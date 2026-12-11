"""A module's settings come from strata.yaml, read with the questions its own bundle declares: a customer has no copy of
the module's install.schema.json, and an answer that cannot be used must stop the job instead of being dropped."""
import hashlib
import io
import json
import zipfile
from types import SimpleNamespace
from unittest import mock

import pytest

from strata.commands import _common, init
from strata.errors import ArtifactError, StrataError
from strata.install import modules, store

KEY = "arn:aws:kms:us-east-1:111122223333:key/abc"
FIELDS = [{"key": "assertion_key_arns", "prompt": "Keys", "tfvar": "assertion_key_arns", "type": "list", "default": []},
          {"key": "memory_mb", "prompt": "Memory", "tfvar": "memory_mb", "type": "int", "default": 10240}]


def bundle_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, doc in files.items():
            z.writestr(name, doc if isinstance(doc, str) else json.dumps(doc))
    return buf.getvalue()


SCHEMA_BUNDLE = bundle_bytes({"install.schema.json": {"fields": FIELDS}, "module.json": {"module_id": "pg"}})


class S3:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})
        self.exceptions = SimpleNamespace(NoSuchKey=KeyError)

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise type("NoSuchKey", (Exception,), {"response": {"Error": {"Code": "NoSuchKey"}}})()
        return {"Body": io.BytesIO(self.objects[Key]), "ETag": "x"}

    def put_object(self, Bucket, Key, Body, **_):
        self.objects[Key] = Body

    def download_file(self, Bucket, Key, Filename):
        with open(Filename, "wb") as fh:
            fh.write(self.objects[Key])


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def answers(folder, **values):
    store.save(folder / "strata.yaml", {store.module_section("pg"): values})


@pytest.mark.parametrize("files, keys", [
    ({"install.schema.json": {"fields": FIELDS}}, ["assertion_key_arns", "memory_mb"]),
    ({"module.json": {"install_schema": {"fields": FIELDS[:1]}}}, ["assertion_key_arns"]),
    ({"module.json": {"module_id": "pg"}}, None),
    ({"tofu/main.tf": "x"}, None)])
def test_the_questions_are_read_from_the_bundle(tmp_path, files, keys):
    (tmp_path / "m.zip").write_bytes(bundle_bytes(files))
    schema = modules.from_bundle("pg", tmp_path / "m.zip")
    assert (None if schema is None else [f.key for f in schema.fields]) == keys


@pytest.mark.parametrize("data", [b"not a zip", bundle_bytes({"install.schema.json": "{broken"})])
def test_a_bundle_that_cannot_be_read_is_an_error(tmp_path, data):
    (tmp_path / "m.zip").write_bytes(data)
    with pytest.raises(ArtifactError, match="could not read the settings"):
        modules.from_bundle("pg", tmp_path / "m.zip")


def launch(s3, *, reconfigure=True, action="update", local_bundle=None):
    """The real launch, up to the job: what it stores is what the runner would get."""
    sess = SimpleNamespace(client=lambda *_a, **_k: s3)
    settings = SimpleNamespace(
        hq=SimpleNamespace(public_key="", require_signature="", region=""), region="us-east-1", source="stratahq",
        customer=SimpleNamespace(install_table="t", jobs_table="j", project="p"), resolved_bucket=lambda _a: "bkt")
    stop = mock.Mock(side_effect=RuntimeError("job"))
    with mock.patch.object(_common.aws_session, "make_session", return_value=sess), \
            mock.patch.object(_common.aws_session, "account_id", return_value="111122223333"), \
            mock.patch.object(_common, "_recorded_binding", return_value=None), \
            mock.patch.object(_common.jobs, "create", stop):
        with pytest.raises(RuntimeError, match="job"):
            _common.launch(settings, action=action, module_spec="customer_s3/pg", version="1.9.1", assume_yes=True,
                           reconfigure=reconfigure, local_bundle=local_bundle)
    return json.loads(s3.objects["config/pg.auto.tfvars.json"]) if "config/pg.auto.tfvars.json" in s3.objects else None


BUNDLE_KEY = "artifacts/pg/1.9.1/module.zip"


def stored(s3, **values):
    s3.objects["config/pg.auto.tfvars.json"] = json.dumps(values).encode()


def test_reconfigure_sets_a_setting_the_new_version_brought(folder):
    s3 = S3({BUNDLE_KEY: SCHEMA_BUNDLE})
    stored(s3, memory_mb=3008, connections={"a": 1})
    answers(folder, assertion_key_arns=[KEY])
    assert launch(s3) == {"assertion_key_arns": [KEY], "memory_mb": 3008, "connections": {"a": 1}}


def test_the_bundle_decides_not_an_older_file_in_the_folder(folder):
    (folder / "install.schema.json").write_text(json.dumps({"fields": FIELDS[1:]}), encoding="utf-8")
    s3 = S3({BUNDLE_KEY: SCHEMA_BUNDLE})
    answers(folder, assertion_key_arns=[KEY])
    assert launch(s3)["assertion_key_arns"] == [KEY]
    assert launch(S3({BUNDLE_KEY: SCHEMA_BUNDLE}), action="install", reconfigure=False)["assertion_key_arns"] == [KEY]


@pytest.mark.parametrize("files, text", [
    ({"install.schema.json": {"fields": FIELDS[1:]}}, "sets assertion_key_arns for pg, which pg@1.9.1 does not ask"),
    ({"module.json": {}}, "pg@1.9.1 declares none")])
def test_an_answer_the_version_does_not_know_stops_the_job(folder, files, text):
    s3 = S3({BUNDLE_KEY: bundle_bytes(files)})
    stored(s3, memory_mb=3008)
    answers(folder, assertion_key_arns=[KEY])
    with pytest.raises(StrataError) as ei:
        launch(s3)
    assert text in str(ei.value) and "Nothing was changed" in str(ei.value) and KEY not in str(ei.value)
    assert json.loads(s3.objects["config/pg.auto.tfvars.json"]) == {"memory_mb": 3008}


def test_a_value_of_the_wrong_kind_stops_the_job(folder):
    s3 = S3({BUNDLE_KEY: SCHEMA_BUNDLE})
    answers(folder, memory_mb="lots")
    with pytest.raises(StrataError, match="memory_mb in strata.yaml must be a whole number. Nothing was changed") as ei:
        launch(s3)
    assert "config/pg.auto.tfvars.json" not in s3.objects and "lots" not in str(ei.value)


def test_a_bare_on_in_yaml_is_the_word_the_setting_wants(folder):
    """YAML reads `native_reader: on` as true, and the module's choices are on and off."""
    fields = [{"key": "native_reader", "prompt": "?", "tfvar": "native_reader", "type": "enum",
               "choices": ["off", "on"], "default": "off"},
              {"key": "lake", "prompt": "?", "tfvar": "lake", "type": "bool", "default": True}]
    s3 = S3({BUNDLE_KEY: bundle_bytes({"install.schema.json": {"fields": fields}})})
    for text, want in (("on", "on"), ("off", "off"), ("'on'", "on"), ("yes", "on")):
        (folder / "strata.yaml").write_text(f"module:pg:\n  native_reader: {text}\n  lake: 'false'\n", encoding="utf-8")
        assert launch(s3) == {"native_reader": want, "lake": False}
    (folder / "strata.yaml").write_text("module:pg:\n  native_reader: maybe\n", encoding="utf-8")
    with pytest.raises(StrataError, match="native_reader in strata.yaml must be one of off, on"):
        launch(s3)
    (folder / "strata.yaml").write_text("module:pg:\n  lake: perhaps\n", encoding="utf-8")
    with pytest.raises(StrataError, match="lake in strata.yaml must be true or false"):
        launch(s3)


def test_a_broken_strata_yaml_is_named_without_its_text(folder):
    (folder / "strata.yaml").write_text("module:pg:\n  a: 1\n password: [hunter2\n", encoding="utf-8")
    with pytest.raises(StrataError, match="not valid YAML .line") as ei:
        launch(S3())
    assert "hunter2" not in str(ei.value)


def test_defaults_do_not_join_settings_that_are_stored(folder):
    """A default may contradict what was stored: a connector takes a secret or a credential, never both."""
    fields = FIELDS[:1] + [{"key": "credential", "prompt": "?", "tfvar": "credential", "default": "service"}]
    s3 = S3({BUNDLE_KEY: bundle_bytes({"install.schema.json": {"fields": fields}})})
    stored(s3, secret_arn="arn:secret")
    answers(folder, assertion_key_arns=[KEY])
    assert launch(s3) == {"secret_arn": "arn:secret", "assertion_key_arns": [KEY]}


def test_a_module_built_from_its_folder_keeps_its_questions(folder):
    from strata.artifacts import local

    mod = folder / "mod"
    (mod / "tofu").mkdir(parents=True)
    (mod / "tofu" / "main.tf").write_text('variable "memory_mb" {}\n', encoding="utf-8")
    (mod / "stratabi-module.json").write_text(json.dumps(
        {"module_id": "pg", "version": "1.2.3", "entrypoint": "tofu", "state_key": "pg/module.tfstate"}), encoding="utf-8")
    (mod / "module.json").write_text(json.dumps({"module_id": "pg"}), encoding="utf-8")
    (mod / "install.schema.json").write_text(json.dumps({"fields": FIELDS}), encoding="utf-8")
    answers(folder, memory_mb=3008)
    built = local.prepare(str(mod))
    s3 = S3()
    s3.head_object = lambda **_: (_ for _ in ()).throw(KeyError())
    assert launch(s3, action="install", reconfigure=False, local_bundle=built) == {"assertion_key_arns": [], "memory_mb": 3008}

    answers(folder, memory_mb="lots")           # refused before the bundle is uploaded
    s3 = S3()
    with pytest.raises(StrataError, match="Nothing was changed"):
        launch(s3, action="install", reconfigure=False, local_bundle=built)
    assert s3.objects == {}


def test_a_setting_the_stratabi_installer_does_not_ask_about(folder, capsys):
    store.save(folder / "strata.yaml", {"features": {"enable_rbac": True, "identity_handoff": True}})
    with pytest.raises(StrataError, match="sets features.identity_handoff.*Nothing was changed.*settings file"):
        _common.check_answers("stratabi", reconfigure=True)
    assert _common.check_answers("stratabi", reconfigure=False) is False
    assert "features.identity_handoff" in capsys.readouterr().out


def test_no_download_address():
    with pytest.raises(StrataError, match="no download address for pg"):
        _common.bundle_schema(None, None, "pg", {"STRATA_ARTIFACT_URL": ""})


@pytest.mark.parametrize("module_id", ["pg", "stratabi"])
def test_reconfigure_without_answers_stops(folder, module_id):
    with pytest.raises(StrataError, match="Nothing was changed"):
        _common.check_answers(module_id, reconfigure=True)
    assert _common.check_answers(module_id, reconfigure=False) is False


def test_without_answers_no_bundle_is_read(folder):
    s3 = S3()                                  # no bundle in the bucket: reading one would fail
    stored(s3, memory_mb=3008)
    assert launch(s3, reconfigure=False) == {"memory_mb": 3008}


def test_the_bundle_is_checked_before_it_is_read():
    settings = SimpleNamespace(hq=SimpleNamespace(public_key="key"))
    sess = SimpleNamespace(client=lambda *_: S3({"k": SCHEMA_BUNDLE}))
    env = {"STRATA_ARTIFACT_S3": "s3://bkt/k", "STRATA_ARTIFACT_SHA256": "0" * 64}
    with pytest.raises(ArtifactError, match="checksum mismatch"):
        _common.bundle_schema(sess, settings, "pg", env)
    env = {"STRATA_ARTIFACT_S3": "s3://bkt/k", "STRATA_ARTIFACT_SHA256": hashlib.sha256(SCHEMA_BUNDLE).hexdigest(),
           "STRATA_ARTIFACT_SIGNATURE": "bm90IGEgc2lnbmF0dXJl"}
    with pytest.raises(ArtifactError, match="signature verification"):
        _common.bundle_schema(sess, settings, "pg", env)


def test_init_asks_what_the_published_bundle_declares(folder, monkeypatch, capsys):
    ent = SimpleNamespace(version="1.9.1", artifact_url="https://x/m.zip?signed", sha256=None, signature=None)
    monkeypatch.setenv("STRATA_ALLOW_UNSIGNED", "1")
    settings = SimpleNamespace(hq=SimpleNamespace(public_key="", require_signature=""))
    args = SimpleNamespace(module_id="pg", non_interactive=True, schema=None, config=None, out=None, version="1.9.1")

    def download(url, dest, **_):
        dest.write_bytes(SCHEMA_BUNDLE)

    with mock.patch("strata.commands.entitlement.resolve_entitlement", return_value=("1", "pg", ent)) as ask, \
            mock.patch("strata.artifacts.bundle.download_url", download):
        assert init._run_module(settings, args) == 0
    assert vars(ask.call_args.args[1]) == {"module": "pg", "version": "1.9.1"}
    assert store.load(folder / "strata.yaml")["module:pg"] == {"assertion_key_arns": [], "memory_mb": 10240}
    out = capsys.readouterr().out
    assert "pg@1.9.1" in out and "signed" not in out


def test_init_says_whose_questions_it_asks(folder, capsys):
    (folder / "install.schema.json").write_text(json.dumps({"fields": FIELDS[1:]}), encoding="utf-8")
    args = SimpleNamespace(module_id="my-pg", non_interactive=True, schema=None, config=None, out=None, version=None)
    assert init._run_module(None, args) == 0
    assert "install.schema.json in this folder" in capsys.readouterr().out
    assert store.load(folder / "strata.yaml")["module:my_pg"] == {"memory_mb": 10240}    # the id `install` looks for


def test_init_refuses_a_bundle_without_a_signature(folder, monkeypatch):
    monkeypatch.delenv("STRATA_ALLOW_UNSIGNED", raising=False)
    ent = SimpleNamespace(version="1.9.1", artifact_url="https://x/m.zip", sha256=None, signature=None)
    settings = SimpleNamespace(hq=SimpleNamespace(public_key="k", require_signature=""))
    with mock.patch("strata.commands.entitlement.resolve_entitlement", return_value=("1", "pg", ent)), \
            pytest.raises(StrataError, match="has no signature"):
        init._published_schema(settings, "pg", "latest")


def test_init_with_a_schema_file_that_is_not_there(folder):
    args = SimpleNamespace(module_id="pg", non_interactive=True, schema="nope.json", config=None, out=None, version="1")
    with pytest.raises(StrataError, match="nope.json"):
        init._run_module(None, args)
