"""Plan guard: Lambda functions outside the deployment (<name_prefix>-*) are refused.

StrataBI invokes only its deployment's functions (its task role's policy and a check before every invoke), so a module
plan that creates or changes a function named otherwise is refused unless explicitly allowed.
Run: python -m pytest tests/test_planguard_functions.py   (from the stratactl package root). No network or AWS.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from strata.errors import StrataError
from strata.runner import planguard


def fn(address: str, name, actions=("create",), *, unknown=False, prefix=None) -> dict:
    after = {} if name is None else {"function_name": name}
    change = {"actions": list(actions), "after": after, "after_unknown": {"function_name": True} if unknown else {}}
    return {"address": address, "type": "aws_lambda_function", "mode": "managed", "change": change}


def plan(*changes, name_prefix=None) -> dict:
    out = {"resource_changes": list(changes)}
    if name_prefix:
        out["variables"] = {"name_prefix": {"value": name_prefix}}
    return out


def test_functions_named_for_the_deployment_pass():
    p = plan(fn('aws_lambda_function.fn["ranking"]', "stratabi-egt_split-ranking"),
             fn('aws_lambda_function.fn["trend"]', "stratabi-egt_split-trend", ("update",)),
             fn("aws_lambda_function.old", "legacy-thing", ("delete",)))       # deleting one is not creating it
    assert planguard.check_functions(p) == []
    assert planguard.check_functions(plan(fn("aws_lambda_function.x", "acme-sales-x"), name_prefix="acme")) == []


def test_a_function_outside_the_deployment_is_refused_with_its_name():
    p = plan(fn("aws_lambda_function.export", "payroll-export"),
             fn('aws_lambda_function.fn["a"]', "stratabi-mod-a"))
    with pytest.raises(RuntimeError) as err:
        planguard.check_functions(p)
    text = str(err.value)
    assert "StrataBI calls only this deployment's functions (stratabi-*)" in text
    assert "aws_lambda_function.export (payroll-export): it is not named stratabi-…" in text
    assert "stratabi-mod-a" not in text
    assert "--allow-foreign-functions" in text and "extra_invoke_functions" in text


def test_a_name_unknown_at_plan_time_cannot_be_checked_so_it_is_refused():
    with pytest.raises(RuntimeError, match="its name is not known at plan time"):
        planguard.check_functions(plan(fn("aws_lambda_function.r", None, unknown=True)))


def test_another_prefix_is_read_from_the_plan_and_a_flag_lets_it_through():
    p = plan(fn("aws_lambda_function.x", "stratabi-mod-x"), name_prefix="acme")
    with pytest.raises(RuntimeError, match=r"\(acme-\*\)"):
        planguard.check_functions(p)
    hits = planguard.check_functions(p, allow_foreign=True)
    assert [h["address"] for h in hits] == ["aws_lambda_function.x"]


def test_byo_ci_gets_the_same_check(tmp_path):
    from strata.commands import envcmd

    good = tmp_path / "good.json"
    good.write_text(json.dumps(plan(fn("aws_lambda_function.a", "stratabi-m-a"))))
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(plan(fn("aws_lambda_function.a", "other-a"))))
    args = SimpleNamespace(plan_json=str(good), allow_replace=False, manifest=None)
    assert envcmd.run_planguard(None, args) == 0
    args.plan_json = str(bad)
    with pytest.raises(StrataError, match="not named stratabi-"):
        envcmd.run_planguard(None, args)
    args.allow_replace = True                       # --allow-replace does not relax it
    with pytest.raises(StrataError):
        envcmd.run_planguard(None, args)
    args.allow_foreign_functions = True
    assert envcmd.run_planguard(None, args) == 0
    args.allow_foreign_functions, args.name_prefix = False, "other"
    assert envcmd.run_planguard(None, args) == 0
