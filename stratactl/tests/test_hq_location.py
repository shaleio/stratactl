"""StrataHQ's address is packaged, so a licensed install needs only the license token; an operator's own setting wins."""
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


def test_the_license_token_is_all_a_customer_sets(monkeypatch):
    monkeypatch.setenv("STRATA_HQ_TOKEN", "t")
    asked = []

    def stop(session, url, *args):
        asked.append(url)
        raise ConfigError("stop")

    monkeypatch.setattr(client, "_send", stop)
    with pytest.raises(ConfigError, match="^stop$"):
        client.check_entitlement(provider.load_settings().hq, "111122223333", "stratabi", "latest")
    assert asked == ["https://hq.shaleio.com/v1/entitlement"]


def test_the_environment_wins(monkeypatch):
    monkeypatch.setenv("STRATA_HQ_ENDPOINT", "https://hq.example/v1")
    assert provider.load_settings().hq.endpoint == "https://hq.example/v1"


def test_the_config_file_wins(tmp_path):
    (tmp_path / ".stratactl.toml").write_text('[hq]\nendpoint = "https://hq.example/v1"\n', encoding="utf-8")
    assert provider.load_settings().hq.endpoint == "https://hq.example/v1"


def test_without_a_token_the_error_asks_for_the_token():
    with pytest.raises(ConfigError, match="STRATA_HQ_TOKEN"):
        client.check_entitlement(provider.load_settings().hq, "111122223333", "stratabi", "latest")


def test_an_empty_setting_leaves_the_packaged_address(monkeypatch, tmp_path):
    (tmp_path / ".stratactl.toml").write_text('[hq]\nendpoint = ""\n', encoding="utf-8")
    monkeypatch.setenv("STRATA_HQ_ENDPOINT", "")
    assert provider.load_settings().hq.endpoint == "https://hq.shaleio.com/v1"
