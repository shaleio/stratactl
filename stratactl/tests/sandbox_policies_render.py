"""Render the sandbox policy documents offline: `tofu apply` (or terraform) on tests/tofu/render_sandbox_policies,
which calls the pure bootstrap module modules/sandbox_policies. No provider, no AWS, no network."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODULE = HERE.parent / "src" / "strata" / "bootstrap" / "infra" / "modules" / "sandbox_policies"
HARNESS = HERE / "tofu" / "render_sandbox_policies" / "main.tf"


def tofu_bin() -> str | None:
    return shutil.which("tofu") or shutil.which("terraform")


@lru_cache(maxsize=8)
def render(account_id: str = "111122223333", region: str = "us-east-1", kms_via: tuple = ("secretsmanager",),
           data_reads: bool = True) -> dict:
    exe = tofu_bin()
    if not exe:
        raise RuntimeError("needs tofu or terraform on PATH")
    with tempfile.TemporaryDirectory() as d:
        text = HARNESS.read_text(encoding="utf-8").replace("../../../src/strata/bootstrap/infra/modules/sandbox_policies",
                                                          MODULE.as_posix())
        (Path(d) / "main.tf").write_text(text, encoding="utf-8")
        (Path(d) / "render.auto.tfvars.json").write_text(json.dumps({
            "account_id": account_id, "region": region, "kms_via_services": list(kms_via), "module_data_reads": data_reads}))
        env_run = dict(cwd=d, check=True, capture_output=True, text=True)
        subprocess.run([exe, "init", "-input=false", "-no-color"], **env_run)
        subprocess.run([exe, "apply", "-auto-approve", "-input=false", "-no-color"], **env_run)
        out = subprocess.run([exe, "output", "-json", "policies"], **env_run).stdout
    return json.loads(out)


def documents(**kw) -> dict:
    """The rendered outputs, with every policy document parsed."""
    raw = render(**kw)
    out = dict(raw)
    for k in ("boundary_policy", "deploy_policy", "deploy_trust_policy", "runner_policy", "launcher_policy", "schedule_policy"):
        out[k] = json.loads(raw[k])
    out["guardrails_policies"] = [json.loads(p) for p in raw["guardrails_policies"]]
    out["scp_examples"] = [json.loads(p) for p in raw["scp_examples"]]
    out["detection_patterns"] = {k: json.loads(v) for k, v in raw["detection_patterns"].items()}
    out["_raw"] = raw
    return out
