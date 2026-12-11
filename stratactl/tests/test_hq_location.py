"""No StrataHQ location is packaged: the endpoint comes from the operator's own settings."""
import pytest

from strata.config import provider
from strata.errors import ConfigError
from strata.hq import client


@pytest.fixture(autouse=True)
def only_packaged_settings(monkeypatch, tmp_path):
    for name in list(provider._ENV_MAP) + ["STRATA_DISABLE_DISCOVERY"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("STRATA_DISABLE_SSM", "1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(provider.Path, "home", lambda: tmp_path)


def test_the_packaged_defaults_name_no_hq_location():
    hq = provider.load_settings().hq
    assert hq.endpoint == "" and hq.artifact_bucket == ""


def test_the_environment_sets_the_endpoint(monkeypatch):
    monkeypatch.setenv("STRATA_HQ_ENDPOINT", "https://hq.example/v1")
    assert provider.load_settings().hq.endpoint == "https://hq.example/v1"


def test_without_an_endpoint_the_error_names_where_to_set_it():
    with pytest.raises(ConfigError, match="STRATA_HQ_ENDPOINT.*/strataci/hq/endpoint"):
        client.check_entitlement(provider.load_settings().hq, "111122223333", "stratachat", "1.9.0")
