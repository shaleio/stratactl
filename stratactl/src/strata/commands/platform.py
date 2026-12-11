"""Install StrataBI itself (not a module) through the runner.

The StrataBI Platform and the StrataBI SDK ship as module.zip-format bundles whose `tofu/` is the platform's
infrastructure:

  * StrataBI Platform  -> licensed (source=stratahq, entitlement
    required), module id "stratabi".
  * StrataBI SDK -> source-available. NO StrataHQ contract
    required, and StrataHQ is never contacted. Its bundle comes from:
      - the SDK's GitHub release (the default; artifacts/sdk_release.py): the runner
        fetches the zip and checks it against the release's SHA-256;
      - a public URL (--source https://.../stratabi_dev.zip); or
      - your own S3 (--source s3://..., or customer_s3 for the usual key).
    Module id "stratabi_dev".

They run through the identical install path (source → runner → tofu), so
update/uninstall/list/logs work on them too.
"""

from strata.artifacts import sdk_release
from strata.commands import _common

PLATFORM_MODULE = "stratabi"
DEV_MODULE = "stratabi_dev"


def run_platform(settings, args) -> int:
    return _common.launch(
        settings,
        action="install",
        module_spec=PLATFORM_MODULE,
        version=getattr(args, "version", "latest"),
        cli_source=getattr(args, "source", None) or "stratahq",
        env_name=getattr(args, "env", None) or "dev",
        reconfigure=getattr(args, "reconfigure", False),
        allow_replace=getattr(args, "allow_replace", False),
    )


def run_dev(settings, args) -> int:
    source = getattr(args, "source", None)
    version = getattr(args, "version", "latest")
    sha256 = None
    if source is None and getattr(settings, "source", None) == "customer_s3":
        source = "customer_s3"      # STRATA_SOURCE or [defaults] source: they keep their own copy
    if source in (None, "public", "github"):
        release = sdk_release.find(version)
        source, version, sha256 = release.url, release.version, release.sha256
    # An explicit artifact URI installs the StrataBI SDK HQ-free — a public https URL
    # (e.g. a GitHub release: ZERO StrataHQ contact) or your own s3:// bundle. Pass it
    # as the spec and force the module id so the artifact filename need not be exactly
    # "stratabi_dev".
    if source and source.startswith(("http://", "https://", "s3://")):
        return _common.launch(
            settings,
            action="install",
            module_spec=source,
            version=version,
            module_id_override=DEV_MODULE,
            sha256=sha256,
            env_name=getattr(args, "env", None) or "dev",
            reconfigure=getattr(args, "reconfigure", False),
            allow_replace=getattr(args, "allow_replace", False),
            expect_module=DEV_MODULE,
        )
    # Otherwise `source` is a source KIND: customer_s3 (your own bucket at the conventional key).
    return _common.launch(
        settings,
        action="install",
        module_spec=DEV_MODULE,
        version=version,
        cli_source=source,
        env_name=getattr(args, "env", None) or "dev",
        reconfigure=getattr(args, "reconfigure", False),
        allow_replace=getattr(args, "allow_replace", False),
        expect_module=DEV_MODULE,
    )
