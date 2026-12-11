"""Environment config (config/env/<env>.auto.tfvars.json), update guard, and plan guard."""

import io
import json

import pytest

from strata.errors import StrataError
from strata.install import envstore
from strata.runner import planguard


# --------------------------------------------------------------------------- fakes
class FakeS3:
    def __init__(self):
        self.objects = {}

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            err = Exception("NoSuchKey")
            err.response = {"Error": {"Code": "NoSuchKey"}}
            raise err
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[(Bucket, Key)] = Body


class FakeEC2:
    VPCS = {"vpc-good"}
    SUBNETS = {
        "subnet-a": {"SubnetId": "subnet-a", "VpcId": "vpc-good", "AvailabilityZone": "us-east-1a"},
        "subnet-b": {"SubnetId": "subnet-b", "VpcId": "vpc-good", "AvailabilityZone": "us-east-1b"},
        "subnet-x": {"SubnetId": "subnet-x", "VpcId": "vpc-other", "AvailabilityZone": "us-east-1c"},
    }

    def describe_vpcs(self, Filters):
        return {"Vpcs": [{"VpcId": v} for v in Filters[0]["Values"] if v in self.VPCS]}

    def describe_subnets(self, Filters):
        return {"Subnets": [self.SUBNETS[s] for s in Filters[0]["Values"] if s in self.SUBNETS]}


class FakeSession:
    def __init__(self, s3):
        self._s3 = s3

    def client(self, name):
        return self._s3 if name == "s3" else FakeEC2()


GOOD_ENV = {"name_prefix": "stratabi", "region": "us-east-1", "vpc_id": "vpc-good",
            "public_subnet_ids": ["subnet-a", "subnet-b"], "enable_private_subnets": False,
            "private_subnet_ids": []}
BAD_RENDER = {**GOOD_ENV, "vpc_id": "vpc-elsewhere", "public_subnet_ids": ["subnet-zz1", "subnet-zz2"],
              "enable_ai": True}


# --------------------------------------------------------------------------- envstore
def test_split_parse_diff():
    env, mod = envstore.split({**GOOD_ENV, "enable_ai": True})
    assert set(env) == set(envstore.ENV_KEYS) and mod == {"enable_ai": True}
    assert envstore.parse_assignment("public_subnet_ids=subnet-a, subnet-b") == (
        "public_subnet_ids", ["subnet-a", "subnet-b"])
    assert envstore.parse_assignment("enable_private_subnets=true") == ("enable_private_subnets", True)
    with pytest.raises(ValueError):
        envstore.parse_assignment("enable_ai=true")  # module key, not environment
    changes = envstore.diff(GOOD_ENV, {"vpc_id": "vpc-new"})
    assert changes == [("vpc_id", "vpc-good", "vpc-new")]


def test_validate_network():
    assert envstore.validate_network(FakeEC2(), GOOD_ENV) == []
    problems = envstore.validate_network(FakeEC2(), {"vpc_id": "vpc-nope", "public_subnet_ids": ["subnet-a", "subnet-x", "subnet-q"]})
    text = "\n".join(problems)
    assert "vpc-nope does not exist" in text
    assert "subnet-q does not exist" in text
    assert "subnet-x is in vpc-other" in text


def test_from_state():
    state = {"resources": [
        {"mode": "managed", "type": "aws_security_group", "name": "alb",
         "instances": [{"attributes": {"vpc_id": "vpc-good"}}]},
        {"mode": "data", "type": "aws_subnet", "name": "public",
         "instances": [{"index_key": 1, "attributes": {"id": "subnet-b"}},
                       {"index_key": 0, "attributes": {"id": "subnet-a"}}]},
        {"mode": "managed", "type": "aws_ecs_cluster", "name": "stratabi",
         "instances": [{"attributes": {"name": "stratabi-cluster"}}]},
    ]}
    env = envstore.from_state(state, "us-east-1")
    assert env == {"region": "us-east-1", "vpc_id": "vpc-good", "public_subnet_ids": ["subnet-a", "subnet-b"],
                   "private_subnet_ids": [], "enable_private_subnets": False, "name_prefix": "stratabi"}


# --------------------------------------------------------------------------- plan guard
def _plan(*changes):
    return {"resource_changes": [
        {"address": a, "type": t, "mode": "managed", "change": {"actions": acts}} for a, t, acts in changes]}


def test_planguard():
    benign = _plan(("null_resource.image_build[0]", "null_resource", ["delete", "create"]),
                   ("aws_ecs_task_definition.app", "aws_ecs_task_definition", ["delete", "create"]),
                   ("aws_ecs_service.app", "aws_ecs_service", ["update"]))
    assert planguard.check(benign) == []
    bad = _plan(("aws_security_group.alb", "aws_security_group", ["delete", "create"]),
                ("aws_dynamodb_table.t", "aws_dynamodb_table", ["delete"]))
    with pytest.raises(RuntimeError) as ei:
        planguard.check(bad)
    assert "replace aws_security_group.alb" in str(ei.value)
    assert "destroy aws_dynamodb_table.t" in str(ei.value)
    assert len(planguard.check(bad, allow_replace=True)) == 2


# --------------------------------------------------------------------------- install/update flow
@pytest.fixture
def flow(monkeypatch):
    from strata.commands import _common

    s3 = FakeS3()
    rendered = {}
    monkeypatch.setattr(_common, "_resolve_tfvars", lambda module_id: (dict(rendered), dict(rendered)))
    monkeypatch.setattr("builtins.input", lambda *_: "y")

    def run(action, reconfigure=False, module_id="stratabi"):
        _common._prepare_tfvars(FakeSession(s3), "bkt", action=action, module_id=module_id,
                                env_name="dev", reconfigure=reconfigure, assume_yes=False)

    def stored(key):
        raw = s3.objects.get(("bkt", key))
        return json.loads(raw) if raw is not None else None

    return run, rendered, s3, stored


def test_install_seeds_env_and_module(flow):
    run, rendered, _, stored = flow
    rendered.update({**GOOD_ENV, "enable_ai": True})
    run("install")
    assert stored(envstore.key("dev")) == GOOD_ENV
    assert stored(envstore.module_key("stratabi")) == {"enable_ai": True}


def test_update_ignores_strata_yaml(flow):
    run, rendered, _, stored = flow
    rendered.update({**GOOD_ENV, "enable_ai": True})
    run("install")
    rendered.clear(); rendered.update(BAD_RENDER)  # wrong-directory strata.yaml
    run("update")
    assert stored(envstore.key("dev")) == GOOD_ENV
    assert stored(envstore.module_key("stratabi")) == {"enable_ai": True}


def test_install_refuses_network_change_without_reconfigure(flow):
    run, rendered, _, stored = flow
    rendered.update(GOOD_ENV)
    run("install")
    rendered.update(BAD_RENDER)
    with pytest.raises(StrataError, match="refusing to change"):
        run("install", module_id="stratachat")
    assert stored(envstore.key("dev")) == GOOD_ENV


def test_reconfigure_runs_preflight(flow):
    run, rendered, _, stored = flow
    rendered.update(GOOD_ENV)
    run("install")
    rendered.update(BAD_RENDER)
    with pytest.raises(StrataError, match="network preflight failed"):
        run("update", reconfigure=True)
    assert stored(envstore.key("dev")) == GOOD_ENV  # nothing written on a failed preflight


def test_legacy_update_requires_env(flow):
    run, _, s3, _ = flow
    envstore.save_module(s3, "bkt", "stratabi", {**BAD_RENDER})  # pre-1.7.8 install: no env file
    with pytest.raises(StrataError, match="env import"):
        run("update")


# --------------------------------------------------------------------------- stored module settings on install
# Real files end to end: install.schema.json in the module's folder, strata.yaml in the working directory.
ARN = "arn:aws:kms:us-east-1:111122223333:key/stored-in-advance"
SCHEMA = {"fields": [
    {"key": "signing_key_arn", "prompt": "Signing key", "tfvar": "signing_key_arn", "default": ""},
    {"key": "retention_days", "prompt": "Retention", "tfvar": "retention_days", "type": "int", "default": 30},
    {"key": "admin_only", "prompt": "Admins only?", "tfvar": "admin_only", "type": "bool", "default": False},
    {"key": "label", "prompt": "Label (config only)", "default": "x"},
]}
DEFAULTS = {"retention_days": 30, "admin_only": False}
STORED = {"signing_key_arn": ARN, "retention_days": 90, "admin_only": True}


@pytest.fixture
def module_flow(monkeypatch, tmp_path):
    from strata.commands import _common

    folder, cwd, s3 = tmp_path / "usage", tmp_path / "cwd", FakeS3()
    folder.mkdir(), cwd.mkdir()
    (folder / "install.schema.json").write_text(json.dumps(SCHEMA), encoding="utf-8")
    monkeypatch.chdir(cwd)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("asked a question"))
    key = envstore.module_key("usage")

    class Flow:
        writes = []

        def store(self, data):
            envstore.save_module(s3, "bkt", "usage", data)

        def answers(self, **values):  # the module's section of strata.yaml
            from strata.install import store
            store.save(cwd / "strata.yaml", {store.module_section("usage"): values})

        def run(self, action="install", reconfigure=False):
            before = dict(s3.objects)
            _common._prepare_tfvars(FakeSession(s3), "bkt", action=action, module_id="usage", env_name="dev",
                                    reconfigure=reconfigure, assume_yes=False, extra_dirs=[folder])
            self.writes = [k for (_, k), v in s3.objects.items() if before.get(("bkt", k)) is not v]

        @property
        def stored(self):
            raw = s3.objects.get(("bkt", key))
            return json.loads(raw) if raw is not None else None

    return Flow()


def test_install_keeps_stored_settings_when_strata_yaml_says_nothing(module_flow, capsys):
    module_flow.store(STORED)
    module_flow.run()  # no strata.yaml at all: the render is only the schema's defaults
    assert module_flow.stored == STORED and module_flow.writes == []
    module_flow.answers()  # a strata.yaml whose module section is empty
    module_flow.run()
    assert module_flow.stored == STORED and module_flow.writes == []
    assert "keeping the stored settings" in capsys.readouterr().out


def test_install_adds_only_the_settings_not_stored_yet(module_flow, capsys):
    module_flow.store({"signing_key_arn": ARN, "not_in_schema": 1})  # stored in advance, before the first install
    module_flow.run()
    assert module_flow.stored == {**DEFAULTS, "signing_key_arn": ARN, "not_in_schema": 1}
    out = capsys.readouterr().out
    assert "added the ones not stored yet: admin_only, retention_days" in out and ARN not in out
    module_flow.store({"signing_key_arn": ARN})
    module_flow.answers(retention_days=7)  # set in strata.yaml, nothing stored to differ from
    module_flow.run()
    assert module_flow.stored == {"signing_key_arn": ARN, "retention_days": 7, "admin_only": False}


def test_install_accepts_strata_yaml_that_matches_the_stored_settings(module_flow):
    module_flow.store(STORED)
    module_flow.answers(signing_key_arn=ARN, retention_days=90)
    module_flow.run()
    assert module_flow.stored == STORED and module_flow.writes == []


def test_install_refuses_an_explicit_difference(module_flow, capsys):
    module_flow.store(STORED)
    module_flow.answers(signing_key_arn="arn:other", retention_days=90)
    with pytest.raises(StrataError) as ei:
        module_flow.run()
    assert module_flow.stored == STORED
    text = str(ei.value) + capsys.readouterr().out
    assert "--reconfigure" in text and "stored settings (s3://bkt/config/usage.auto.tfvars.json): signing_key_arn." in text
    assert "Stored settings it does not set stay as they are." in text  # what --reconfigure leaves alone
    assert ARN not in text and "arn:other" not in text  # names only: settings can be sensitive


def test_a_blank_answer_is_a_difference_too(module_flow):
    module_flow.store(STORED)
    module_flow.answers(signing_key_arn="", retention_days=90, admin_only=True)  # the wizard saves blanks
    with pytest.raises(StrataError, match="signing_key_arn"):
        module_flow.run()
    assert module_flow.stored == STORED
    module_flow.run(reconfigure=True)
    assert module_flow.stored == {"retention_days": 90, "admin_only": True}


@pytest.mark.parametrize("action", ["install", "update"])
def test_reconfigure_takes_strata_yaml_and_names_what_changes(module_flow, capsys, action):
    module_flow.store(STORED)
    module_flow.answers(retention_days=7, admin_only=True)
    module_flow.run(action, reconfigure=True)
    assert module_flow.stored == {"signing_key_arn": ARN, "retention_days": 7, "admin_only": True}
    out = capsys.readouterr().out
    assert "changing stored settings to strata.yaml's values: retention_days" in out
    assert "so they stay as stored: signing_key_arn" in out
    assert ARN not in out


def test_reconfigure_keeps_what_the_questionnaire_does_not_know(module_flow):
    """StrataBI's identity handoff, for example: set in the settings file by hand, asked by no installer."""
    module_flow.store({**STORED, "identity_handoff": True})
    module_flow.answers(retention_days=7)
    module_flow.run("update", reconfigure=True)
    assert module_flow.stored == {**STORED, "retention_days": 7, "identity_handoff": True}


def test_reconfigure_before_there_is_an_environment_keeps_the_stored_network(monkeypatch, tmp_path):
    """Pre-1.7.8: the network values are in the module's own file."""
    from strata.commands import _common
    from strata.install import store

    monkeypatch.chdir(tmp_path)
    legacy = {**GOOD_ENV, "name_prefix": "acme", "enable_rbac": True}
    store.save(tmp_path / "strata.yaml", {"features": {"enable_rbac": False}})
    s3 = FakeS3()
    envstore.save_module(s3, "bkt", "stratabi", legacy)
    _common._prepare_tfvars(FakeSession(s3), "bkt", action="update", module_id="stratabi", env_name="dev",
                            reconfigure=True, assume_yes=True)
    assert envstore.load(s3, "bkt", "dev") == {**GOOD_ENV, "name_prefix": "acme"}
    assert envstore.load_module(s3, "bkt", "stratabi") == {"enable_rbac": False}


def test_a_module_keeps_stored_network_values_while_nothing_else_has_them(module_flow):
    module_flow.store({**STORED, "name_prefix": "acme"})
    module_flow.answers(retention_days=7)
    module_flow.run("update", reconfigure=True)
    assert module_flow.stored == {**STORED, "name_prefix": "acme", "retention_days": 7}


def test_first_install_without_answers_uploads_the_defaults(module_flow):
    module_flow.run()
    assert module_flow.stored == DEFAULTS


def test_first_install_uploads_the_answers(module_flow):
    module_flow.answers(signing_key_arn=ARN, retention_days=7)
    module_flow.run()
    assert module_flow.stored == {"signing_key_arn": ARN, "retention_days": 7, "admin_only": False}


def test_platform_install_keeps_stored_settings(monkeypatch, tmp_path):
    """`install-stratabi` from a folder without strata.yaml: the defaults would open the load balancer."""
    from strata.commands import _common

    s3 = FakeS3()
    monkeypatch.chdir(tmp_path)
    env = {"name_prefix": "stratabi", "region": "us-east-1", "enable_private_subnets": False, "private_subnet_ids": []}
    envstore.save(s3, "bkt", "dev", env)
    envstore.save_module(s3, "bkt", "stratabi", {"enable_rbac": True, "allowed_ip_cidrs": ["10.0.0.0/8"]})
    _common._prepare_tfvars(FakeSession(s3), "bkt", action="install", module_id="stratabi", env_name="dev",
                            reconfigure=False, assume_yes=True)
    stored = envstore.load_module(s3, "bkt", "stratabi")
    assert stored["enable_rbac"] is True and stored["allowed_ip_cidrs"] == ["10.0.0.0/8"]


def test_install_seeds_env_from_a_legacy_module_file_not_the_defaults(monkeypatch, tmp_path):
    """Pre-1.7.8: the network values are in the module's file and no environment exists yet."""
    from strata.commands import _common

    s3 = FakeS3()
    monkeypatch.chdir(tmp_path)
    legacy = {**GOOD_ENV, "name_prefix": "acme", "enable_rbac": True}
    envstore.save_module(s3, "bkt", "stratabi", legacy)
    _common._prepare_tfvars(FakeSession(s3), "bkt", action="install", module_id="stratabi", env_name="dev",
                            reconfigure=False, assume_yes=True)
    assert envstore.load(s3, "bkt", "dev") == {**GOOD_ENV, "name_prefix": "acme"}
    assert legacy.items() <= envstore.load_module(s3, "bkt", "stratabi").items()
