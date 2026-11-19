"""The post-apply health gate asks ECS with the deploy credentials tofu ran with, not the runner's
own role (which has no ECS rights: with it the waiter failed on its first call and a healthy
rollout was reported as FAILED — seen in the sandbox on 2026-11-19)."""
import inspect

from strata.runner import main as runner


def test_health_gate_uses_the_deploy_session():
    src = inspect.getsource(runner.main)
    assert "_wait_for_service(_deploy_session(session, deploy_env, region), outputs)" in src
    assert "_wait_for_service(session, outputs)" not in src


def test_deploy_session_carries_the_deploy_credentials():
    env = {"AWS_ACCESS_KEY_ID": "AKIAEXAMPLE", "AWS_SECRET_ACCESS_KEY": "s", "AWS_SESSION_TOKEN": "t"}
    sess = runner._deploy_session(object(), env, "us-east-1")
    creds = sess.get_credentials()
    assert creds.access_key == "AKIAEXAMPLE" and creds.token == "t" and sess.region_name == "us-east-1"
    base = object()
    assert runner._deploy_session(base, None, "us-east-1") is base
