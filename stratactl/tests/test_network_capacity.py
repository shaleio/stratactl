"""Free-IP preflight (envstore.ip_capacity, run by `stratactl env validate` and the install preflight).
Read-only: only DescribeVpcs / DescribeSubnets results go in; the fakes refuse any other call."""

import pytest

from strata.install import envstore


def _subnet(sid, az, free, vpc="vpc-good"):
    return {"SubnetId": sid, "VpcId": vpc, "AvailabilityZone": az, "AvailableIpAddressCount": free}


class ReadOnlyEC2:
    """Only the two describe calls exist; anything mutating would raise AttributeError."""

    def __init__(self, subnets, deny=False):
        self.subnets = {s["SubnetId"]: s for s in subnets}
        self.deny = deny
        self.calls = []

    def _maybe_deny(self):
        if self.deny:
            err = Exception("denied")
            err.response = {"Error": {"Code": "UnauthorizedOperation"}}
            raise err

    def describe_vpcs(self, Filters):
        self.calls.append("DescribeVpcs")
        self._maybe_deny()
        return {"Vpcs": [{"VpcId": v} for v in Filters[0]["Values"] if v == "vpc-good"]}

    def describe_subnets(self, Filters):
        self.calls.append("DescribeSubnets")
        self._maybe_deny()
        return {"Subnets": [self.subnets[s] for s in Filters[0]["Values"] if s in self.subnets]}


ENV = {"vpc_id": "vpc-good", "public_subnet_ids": ["subnet-a", "subnet-b"], "enable_private_subnets": False,
       "private_subnet_ids": []}


def _levels(out):
    return [level for level, _ in out]


def test_roomy_subnets_pass():
    ec2 = ReadOnlyEC2([_subnet("subnet-a", "us-east-1a", 4000), _subnet("subnet-b", "us-east-1b", 4000)])
    notes = []
    assert envstore.validate_network(ec2, ENV, warnings=notes, capacity={"tasks": 10}) == []
    assert len(notes) == 1 and notes[0].startswith("PASS") and "peak need 20" in notes[0]
    assert set(ec2.calls) <= {"DescribeVpcs", "DescribeSubnets"}


def test_a_full_zone_fails_even_when_the_vpc_has_room():
    subs = {"subnet-a": _subnet("subnet-a", "us-east-1a", 4000), "subnet-b": _subnet("subnet-b", "us-east-1b", 12)}
    out = envstore.ip_capacity(subs, ENV, tasks=10)  # peak 20, share 10 per zone; b has 12 - 8 (ALB) = 4
    assert "FAIL" in _levels(out)
    fail = [m for lvl, m in out if lvl == "FAIL"][0]
    assert "us-east-1b" in fail and "4 free IPs" in fail and "about 10" in fail


def test_alb_subnet_below_eight_free_fails():
    subs = {"subnet-a": _subnet("subnet-a", "us-east-1a", 7), "subnet-b": _subnet("subnet-b", "us-east-1b", 500)}
    out = envstore.ip_capacity(subs, ENV)
    assert any(lvl == "FAIL" and "subnet-a has 7 free IPs" in m for lvl, m in out)


def test_thin_headroom_warns_and_does_not_fail():
    subs = {"subnet-a": _subnet("subnet-a", "us-east-1a", 25), "subnet-b": _subnet("subnet-b", "us-east-1b", 25)}
    out = envstore.ip_capacity(subs, ENV, tasks=10)  # share 10, 17 free per zone: < 2x
    assert "FAIL" not in _levels(out)
    assert _levels(out).count("WARN") == 2
    assert out[-1][0] == "PASS"


def test_rolling_deploy_peak_counts_double_by_default():
    subs = {"subnet-a": _subnet("subnet-a", "us-east-1a", 18), "subnet-b": _subnet("subnet-b", "us-east-1b", 18)}
    # 10 free per zone after the ALB's 8. 10 tasks: steady state 5 a zone fits, the 200 % peak (10) just fits.
    assert "FAIL" not in _levels(envstore.ip_capacity(subs, ENV, tasks=10))
    assert "FAIL" in _levels(envstore.ip_capacity(subs, ENV, tasks=11))
    assert "FAIL" not in _levels(envstore.ip_capacity(subs, ENV, tasks=11, max_percent=100))


def test_extra_consumers_and_private_task_subnets():
    env = {**ENV, "enable_private_subnets": True, "private_subnet_ids": ["subnet-p1", "subnet-p2"]}
    subs = {
        "subnet-a": _subnet("subnet-a", "us-east-1a", 100), "subnet-b": _subnet("subnet-b", "us-east-1b", 100),
        "subnet-p1": _subnet("subnet-p1", "us-east-1a", 30), "subnet-p2": _subnet("subnet-p2", "us-east-1b", 30),
    }
    ok = envstore.ip_capacity(subs, env, tasks=2, extra_ips=40, task_subnets="private")  # peak 44, share 22
    assert "FAIL" not in _levels(ok)
    bad = envstore.ip_capacity(subs, env, tasks=2, extra_ips=60, task_subnets="private")  # share 32 > 30
    assert _levels(bad).count("FAIL") == 2


def test_single_zone_task_subnets_warn():
    env = {**ENV, "enable_private_subnets": True, "private_subnet_ids": ["subnet-p1"]}
    subs = {"subnet-a": _subnet("subnet-a", "us-east-1a", 100), "subnet-b": _subnet("subnet-b", "us-east-1b", 100),
            "subnet-p1": _subnet("subnet-p1", "us-east-1a", 1000)}
    out = envstore.ip_capacity(subs, env, task_subnets="private")
    assert any(lvl == "WARN" and "one availability zone" in m for lvl, m in out)


def test_missing_permission_is_reported_not_crashed():
    ec2 = ReadOnlyEC2([], deny=True)
    with pytest.raises(PermissionError):
        envstore.validate_network(ec2, ENV)


def test_describe_results_without_free_counts_skip_the_check():
    subs = {"subnet-a": {"SubnetId": "subnet-a", "AvailabilityZone": "us-east-1a"},
            "subnet-b": {"SubnetId": "subnet-b", "AvailabilityZone": "us-east-1b"}}
    assert envstore.ip_capacity(subs, ENV, tasks=100) == []


def test_validate_command_passes_capacity_options(monkeypatch, capsys):
    from strata.commands import envcmd

    seen = {}

    def fake_validate(ec2, cfg, warnings=None, capacity=None):
        seen.update(capacity or {})
        warnings.append("WARN: thin")
        return []

    monkeypatch.setattr(envstore, "validate_network", fake_validate)

    class Sess:
        def client(self, name):
            return object()

    assert envcmd._validate(Sess(), ENV, {"tasks": 4, "max_percent": 150, "extra_ips": 3, "task_subnets": "public"})
    assert seen == {"tasks": 4, "max_percent": 150, "extra_ips": 3, "task_subnets": "public"}
    assert "! WARN: thin" in capsys.readouterr().out
