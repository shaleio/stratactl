"""The Official Module delivery notice: shown before an install/update, confirmed by the
operator (or --yes / env), and sent to StrataHQ as `delivery_notice` — not an acceptance of
separate terms (Standard Order Terms v1.2, Section 12.6)."""
import io
import sys

import pytest

from strata.errors import StrataError
from strata.legal import delivery


class _Tty(io.StringIO):
    def isatty(self):
        return True


def _notice(**kw):
    return delivery.confirm_delivery(module_id="stratachat", version="1.8.1",
                                     account_id="063876841308", **kw)


def test_notice_names_the_order_documents_not_the_old_terms(capsys, monkeypatch):
    monkeypatch.delenv("STRATA_ASSUME_YES", raising=False)
    monkeypatch.delenv("STRATA_ACCEPT_ORDER_FORM", raising=False)
    block = _notice(assume_yes=True)
    out = capsys.readouterr().out
    assert "Standard Order Terms v1.2, Section 12" in out and "Commercial License" in out
    assert delivery.TERMS_URL in out
    assert "module-order-terms" not in out and "acceptance" not in out.lower()
    assert block["confirmed"] is True and block["confirmed_by"] == "cli:--yes"
    assert block["terms_url"] == delivery.TERMS_URL and block["notice_version"] == delivery.NOTICE_VERSION
    assert "accepted" not in block and "terms_sha256" not in block


@pytest.mark.parametrize("var", ["STRATA_ASSUME_YES", "STRATA_ACCEPT_ORDER_FORM"])
def test_env_confirms_non_interactively(var, monkeypatch, capsys):
    monkeypatch.delenv("STRATA_ASSUME_YES", raising=False)
    monkeypatch.delenv("STRATA_ACCEPT_ORDER_FORM", raising=False)
    monkeypatch.setenv(var, "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))      # no terminal: env is enough
    assert _notice()["confirmed_by"] == "cli:env"


def test_no_terminal_and_no_yes_refuses_before_anything_is_extracted(monkeypatch):
    monkeypatch.delenv("STRATA_ASSUME_YES", raising=False)
    monkeypatch.delenv("STRATA_ACCEPT_ORDER_FORM", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(StrataError, match="--yes"):
        _notice()


@pytest.mark.parametrize("reply,ok", [("y", True), ("yes", True), ("", False), ("n", False)])
def test_interactive_confirmation(reply, ok, monkeypatch):
    monkeypatch.delenv("STRATA_ASSUME_YES", raising=False)
    monkeypatch.delenv("STRATA_ACCEPT_ORDER_FORM", raising=False)
    monkeypatch.setattr(sys, "stdin", _Tty(reply + "\n"))
    monkeypatch.setattr("builtins.input", lambda prompt="": reply)
    if ok:
        assert _notice()["confirmed_by"] == "cli:interactive"
    else:
        with pytest.raises(StrataError, match="nothing was extracted"):
            _notice()


def test_fetch_notice_is_shown_not_asked(capsys):
    block = delivery.fetch_notice(module_id="stratamcp", version="latest", account_id="063876841308")
    err = capsys.readouterr().err
    assert "Fetching module: stratamcp" in err and delivery.TERMS_URL in err
    assert block["confirmed"] is False and block["confirmed_by"] == ""


def test_client_sends_delivery_notice_and_no_acceptance(monkeypatch):
    from strata.hq import client

    sent = {}

    def fake_send(session, url, payload, hq, region, timeout):
        import json
        sent.update(json.loads(payload))
        return 200, b'{"allow": true, "module_id": "stratachat", "version": "1.8.1", "artifact_url": "u"}'

    monkeypatch.setattr(client, "_send", fake_send)
    hq = type("HQ", (), {"endpoint": "https://hq.example/v1", "token": "t"})()
    client.check_entitlement(hq, "063876841308", "stratachat", "1.8.1", action="fetch",
                             delivery_notice={"confirmed": False, "notice_version": "2"})
    assert sent["action"] == "fetch" and sent["delivery_notice"]["notice_version"] == "2"
    assert "order_acceptance" not in sent


def test_the_old_terms_text_is_no_longer_shipped():
    from importlib import resources
    names = [p.name for p in resources.files("strata.legal").iterdir()]
    assert "order_form.md" not in names and "order_form.py" not in names
