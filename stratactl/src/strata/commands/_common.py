"""Shared install/update/uninstall flow: resolve source, (maybe) check
entitlement, launch the CodeBuild runner, stream logs."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from strata import hq
from strata.artifacts.source import KIND_PUBLIC, KIND_STRATAHQ, resolve_source
from strata.aws import session as aws_session
from strata.config.models import Settings
from strata.errors import StrataError
from strata.legal.delivery import PLATFORM_IDS as _PLATFORM_IDS
from strata.registry import installs, jobs
from strata.runner import launcher
from strata.runner.logs import stream_build


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def signature_required(settings, source_kind: str, action: str = "install", *, delivery: str = "") -> bool:
    """Whether the runner must refuse a bundle without a valid signature. Always when
    require_signature is set, and always for a bundle StrataHQ delivers: StrataHQ signs every
    bundle it publishes, and its key is packaged (config/defaults.toml). Without a key nothing can
    be checked, so nothing is installed (check_signable). STRATA_ALLOW_UNSIGNED=1 is the explicit
    escape hatch.

    A teardown runs what was installed, from your own copy (delivery "local") whatever its source
    was, so only a bundle fetched from StrataHQ again ("managed") must be signed. A signature that
    was recorded with the install is checked either way."""
    if _truthy(os.getenv("STRATA_ALLOW_UNSIGNED", "")):
        return False
    if _truthy(settings.hq.require_signature):
        return True
    if action in ("uninstall", "destroy"):
        return delivery == "managed" and bool(settings.hq.public_key)
    return source_kind == KIND_STRATAHQ


def check_signing_key(settings) -> None:
    """Refuse when signatures must be checked and there is no key to check them with. For a StrataHQ
    bundle this comes before StrataHQ is asked: its answer records a delivery."""
    if not settings.hq.public_key:
        raise StrataError(
            "StrataHQ's signing key is not configured, so a bundle's signature cannot be checked. Nothing was "
            "launched. Released versions of stratactl carry the key; with another build, set STRATA_HQ_PUBKEY "
            "(base64 DER).")


def check_signable(settings, module_id: str, version: str, signature: Optional[str]) -> None:
    """Refuse, before anything is launched or written, a bundle that must be signed and cannot be verified."""
    if not signature:
        raise StrataError(
            f"{module_id}@{version} has no signature, and this deployment requires signed bundles. "
            "Nothing was launched. If this is expected, re-run with STRATA_ALLOW_UNSIGNED=1.")
    check_signing_key(settings)


def bundle_schema(sess, settings: Settings, module_id: str, artifact_env: dict, local_zip=None):
    """The settings a module asks for (InstallSchema), read from the bundle `artifact_env` names, checked as
    the runner will check it; None when it declares none."""
    import tempfile

    from strata.artifacts import bundle
    from strata.install import modules as mod_discovery

    if local_zip is not None:
        return mod_discovery.from_bundle(module_id, Path(local_zip))
    with tempfile.TemporaryDirectory(prefix="stratactl-") as tmp:
        dest = Path(tmp) / "module.zip"
        if artifact_env.get("STRATA_ARTIFACT_URL"):
            bundle.download_url(artifact_env["STRATA_ARTIFACT_URL"], dest)
        elif artifact_env.get("STRATA_ARTIFACT_S3"):
            bundle.download_s3(sess.client("s3"), artifact_env["STRATA_ARTIFACT_S3"], dest)
        else:
            raise StrataError(f"StrataHQ returned no download address for {module_id}, so its settings could not be "
                              "read. Nothing was changed.")
        digest = bundle.verify_sha256(dest, artifact_env.get("STRATA_ARTIFACT_SHA256"))
        if artifact_env.get("STRATA_ARTIFACT_SIGNATURE") and settings.hq.public_key:
            bundle.verify_signature(digest, artifact_env["STRATA_ARTIFACT_SIGNATURE"], settings.hq.public_key)
        return mod_discovery.from_bundle(module_id, dest)


def check_answers(module_id: str, *, reconfigure: bool) -> bool:
    """Whether strata.yaml answers this module's questions. `--reconfigure` without any answer is a mistake
    (usually the wrong folder), so it stops instead of reporting a success that changed nothing."""
    from strata.install import store

    path = store.config_path(None)
    if module_id in _PLATFORM_IDS:
        if reconfigure and not store.exists(path):
            raise StrataError(f"--reconfigure takes {module_id}'s settings from strata.yaml, and there is none here "
                              f"({path}). Nothing was changed. Run it in the folder that has it.")
        from strata.install.schema import stratabi_schema

        known = {(f.section, f.key) for f in stratabi_schema().fields}
        unknown = sorted(f"{section}.{key}" for section, body in store.load(path).items()
                         if not str(section).startswith("module:") and isinstance(body, dict)
                         for key in body if (section, key) not in known)
        if unknown:
            text = (f"strata.yaml sets {', '.join(unknown)}, which the StrataBI installer does not ask about. {{}} Put "
                    f"such a setting in StrataBI's settings file, config/{module_id}.auto.tfvars.json in your StrataCI "
                    f"bucket (`stratactl env show` names it), and run `stratactl update {module_id}`; or correct the name.")
            if reconfigure:
                raise StrataError(text.format("Nothing was changed."))
            print("warning: " + text.format("It is ignored."))
        return False
    if store.load(path).get(store.module_section(module_id)):
        return True
    if reconfigure:
        raise StrataError(f"--reconfigure takes {module_id}'s settings from strata.yaml, and {path} has none for it. "
                          f"Nothing was changed. Run it in the folder that has them, or answer {module_id}'s "
                          f"questions first: stratactl init module {module_id}")
    return False


def check_schema(module_id: str, version: str, schema) -> None:
    """Every answer in strata.yaml must be one of this version's settings: an unknown one would change nothing."""
    from strata.install import store

    if schema is None:
        raise StrataError(f"strata.yaml has settings for {module_id}, but {module_id}@{version} declares none. Nothing "
                          f"was changed. Take the section '{store.module_section(module_id)}' out of strata.yaml.")
    answers = store.load(store.config_path(None)).get(store.module_section(module_id))
    if not isinstance(answers, dict):
        raise StrataError(f"'{store.module_section(module_id)}' in strata.yaml must hold settings, one per line. "
                          "Nothing was changed.")
    unknown = sorted(set(map(str, answers)) - {f.key for f in schema.fields})
    if unknown:
        raise StrataError(f"strata.yaml sets {', '.join(unknown)} for {module_id}, which {module_id}@{version} does not "
                          "ask about. Nothing was changed. Correct the name, or take it out of strata.yaml.")
    _answers(module_id, schema)


def _answers(module_id: str, schema) -> tuple[dict, dict]:
    """(rendered, explicit) of a module whose questions are known; an answer of the wrong kind stops the command."""
    from strata.install import store
    from strata.install import tfvars as tfv

    config = store.load(store.config_path(None))
    try:
        return tfv.render_module_json(schema, config, module_id), tfv.explicit_json(schema, config)
    except StrataError as exc:
        raise StrataError(f"{module_id}: {exc} Nothing was changed.") from None


def _resolve_tfvars(module_id: str, extra_dirs: Optional[list] = None, schema=None) -> tuple[dict, dict]:
    """The customer's `strata init` values (from strata.yaml) as JSON-able tfvars dicts for the
    runner: (rendered, explicit). `rendered` fills what strata.yaml leaves out with the schema's
    defaults; `explicit` holds only what strata.yaml sets. Both are {} if nothing is configured.
    schema: the module's questions from its bundle; without it a file in the folder is looked for.
    An answer that cannot be used stops the command; nothing else here does."""
    if schema is not None:
        return _answers(module_id, schema)
    try:
        from strata.install import store
        from strata.install import tfvars as tfv

        config = store.load(store.config_path(None))
        if module_id in ("stratabi", "stratabi_dev"):
            from strata.install.schema import stratabi_schema
            schema = stratabi_schema()
            return tfv.render_json(schema, config), tfv.explicit_json(schema, config)
        from strata.install import modules as mod_discovery
        schema = mod_discovery.discover(
            module_id, search_dirs=[*(extra_dirs or []), Path.cwd(), Path.cwd() / "infra"]
        )
        if not schema:
            return {}, {}
        return tfv.render_module_json(schema, config, module_id), tfv.explicit_json(schema, config)
    except StrataError as exc:
        raise StrataError(f"{exc} Nothing was changed.") from None
    except Exception as exc:  # noqa: BLE001
        print(f"warning: could not render tfvars for {module_id}: {exc}")
        return {}, {}


def _upload_tfvars(sess, bucket: str, module_id: str, data: dict) -> Optional[str]:
    """Upload the customer tfvars to a deterministic key the runner fetches. The
    runner writes it as zz-customer.auto.tfvars.json so it overrides the bundle's
    baked defaults.auto.tfvars.json."""
    if not data:
        return None
    key = f"config/{module_id}.auto.tfvars.json"
    sess.client("s3").put_object(
        Bucket=bucket, Key=key,
        Body=json.dumps(data, indent=2).encode("utf-8"),
        ContentType="application/json",
    )
    return key


def _reason(sess, table: str, job_id: str) -> str:
    """Why the job failed, as the runner recorded it. Empty when that cannot be read: the log is still there."""
    try:
        return str((jobs.get(sess, table, job_id) or {}).get("error") or "")
    except StrataError:
        return ""


def add_uninstall_flags(parser) -> None:
    parser.add_argument("--delete-data", dest="delete_data", action="store_true",
                        help="Also delete the data it holds (tables, files, images), for good. Asks you to type "
                             "its name. Without this, an uninstall that would delete data lists it and stops.")
    parser.add_argument("--leave-modules", dest="leave_modules", action="store_true",
                        help="Remove StrataBI although modules that run on it are still installed.")
    parser.add_argument("--yes", action="store_true", help="Do not ask for the confirmation.")


def check_dependents(records: list, platform_id: str) -> None:
    """Refuse to remove StrataBI under the modules that run on it. Some read its load balancer and cluster while
    they are being uninstalled, so afterwards their own uninstall could no longer finish."""
    live = [r["module_id"] for r in records if r.get("status") in installs.LIVE]
    others = sorted(i for i in live if i not in _PLATFORM_IDS)
    both = sorted(i for i in live if i in _PLATFORM_IDS and i != platform_id)
    if others and both:   # nothing recorded says which of the two a module belongs to
        print(f"Note: {', '.join(others)} stay installed. Go on only if they run on {both[0]}, not on {platform_id}.")
    elif others:
        raise StrataError(
            f"{platform_id} still has modules installed: {', '.join(others)}. Nothing was changed. Uninstall them "
            "first:\n" + "\n".join(f"  stratactl uninstall {i}" for i in others)
            + "\nAdd --leave-modules only if they are to stay behind.")


def confirm_removal(module_id: str, version: str, account: str, region: str, assume_yes: bool) -> None:
    """`--delete-data` names what goes and has it typed, unless --yes says the question was answered already."""
    if assume_yes:
        return
    print(f"This deletes {module_id} {version} from account {account} ({region}) together with its data. It cannot "
          "be undone.\nThe same command without --delete-data lists that data and changes nothing.")
    try:
        typed = input(f"Type {module_id} to delete it: ").strip()
    except EOFError:
        raise StrataError("--delete-data asks for a confirmation, and there is no terminal to answer it. Nothing was "
                          "changed. Add --yes if the decision was made.") from None
    if typed != module_id:
        raise StrataError("That is not the module's name. Nothing was changed.")


def _confirm(prompt: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    try:
        return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _prepare_tfvars(sess, bucket: str, *, action: str, module_id: str, env_name: str,
                    reconfigure: bool, assume_yes: bool, extra_dirs: Optional[list] = None,
                    schema=None) -> None:
    """Decide what configuration the runner gets, BEFORE anything is launched.

    * Environment values (network + identity — envstore.ENV_KEYS) live once per env at
      config/env/<env>.auto.tfvars.json. The runner loads them last, so they win.
    * install: seed the environment from strata.yaml if it doesn't exist yet; upload the
      module's own values. If the module already has stored settings they are kept: a schema
      default only fills a key that isn't stored, and a value strata.yaml sets differently
      stops the install (key names only, settings can be sensitive) unless --reconfigure.
    * update: reuse what's stored — strata.yaml is NOT re-read (an upgrade must not pick up
      whatever config sits in the current directory).
    * --reconfigure: what strata.yaml sets replaces what is stored. A stored setting it does not set stays
      (it may have been put there by hand, or by an installer that asked other questions) and is named.
    * Before launching, the environment's network is checked against the account.
    """
    from strata.install import envstore

    s3 = sess.client("s3")
    env_cfg = envstore.load(s3, bucket, env_name)
    stored_mod = envstore.load_module(s3, bucket, module_id)
    env_label = f"environment '{env_name}' (s3://{bucket}/{envstore.key(env_name)})"
    mod_label = f"s3://{bucket}/{envstore.module_key(module_id)}"

    def preflight(cfg) -> None:
        if not cfg:
            return
        try:
            problems = envstore.validate_network(sess.client("ec2"), cfg)
        except PermissionError:
            print("env: warning — no ec2:Describe* permission; skipped the network preflight.")
            return
        if problems:
            raise StrataError(f"network preflight failed for {env_label}:\n  - "
                              + "\n  - ".join(problems)
                              + "\nNothing was changed. Fix it with `stratactl env set` (or "
                                "`env import`), then re-run.")
        print(f"env: {env_label} — network preflight OK")

    if action == "install" or reconfigure:
        rendered, explicit = (_resolve_tfvars(module_id, schema=schema) if schema is not None
                              else _resolve_tfvars(module_id, extra_dirs) if extra_dirs
                              else _resolve_tfvars(module_id))
        new_env, new_mod = envstore.split(rendered)
        stored_env, stored_own = envstore.split(stored_mod or {})
        # A module file from before 1.7.8 may hold network values too; they count until the
        # environment exists (from then on the environment's values win).
        stored = (stored_mod or {}) if env_cfg is None else stored_own
        # Stored settings strata.yaml sets to something else, and the ones it doesn't set: those stay.
        changed = sorted(k for k, v in stored.items() if k in explicit and explicit[k] != v)
        kept = {k: v for k, v in stored.items() if k not in explicit}
        candidate, write_env = env_cfg, False

        if env_cfg is None:
            if new_env:      # the installer's defaults, then what is stored, then (--reconfigure) what strata.yaml sets
                answered = {k: v for k, v in new_env.items() if k in explicit} if reconfigure else {}
                candidate, write_env = {**new_env, **stored_env, **answered}, True
        else:
            new_env = {k: v for k, v in new_env.items() if k in explicit}   # the questionnaire's defaults change nothing
            changes = envstore.diff(env_cfg, new_env)
            if changes:
                print(f"env: strata.yaml differs from {env_label}:\n{envstore.format_diff(changes)}")
                if not reconfigure:
                    raise StrataError(
                        "refusing to change the environment's network/identity during an "
                        f"{action}. Keep the stored values (fix strata.yaml), or re-run with "
                        "--reconfigure to change them, or use `stratactl env set`.")
                if not _confirm("Apply these environment changes?", assume_yes):
                    raise StrataError("aborted — environment unchanged.")
                candidate, write_env = {**env_cfg, **new_env}, True

        if changed and not reconfigure:
            raise StrataError(
                f"strata.yaml differs from {module_id}'s stored settings ({mod_label}): {', '.join(changed)}. "
                "Refusing to change them during an install; nothing was launched. Keep the stored values "
                "(fix strata.yaml, or use `stratactl update`, which doesn't read it), or re-run with "
                "--reconfigure to take these from strata.yaml. Stored settings it does not set stay as they are.")

        preflight(candidate)  # before anything is written
        if write_env:
            envstore.save(s3, bucket, env_name, candidate)
            verb = "created" if env_cfg is None else "updated"
            print(f"env: {verb} {env_label}")
        if reconfigure or stored_mod is None:
            if new_mod or stored_mod is None or changed:
                if changed:
                    print(f"tfvars: changing stored settings to strata.yaml's values: {', '.join(changed)}")
                named = sorted(k for k, v in kept.items() if rendered.get(k) != v)
                if named:
                    print(f"tfvars: strata.yaml does not set these, so they stay as stored: {', '.join(named)}")
                if stored_mod is not None:      # defaults are for a first install: here only answers change anything
                    new_mod = {k: v for k, v in new_mod.items() if k in explicit}
                if env_cfg is not None or write_env:
                    kept = envstore.split(kept)[1]      # the environment's file has the network values
                envstore.save_module(s3, bucket, module_id, {**kept, **new_mod})
                print(f"tfvars: uploaded {mod_label}")
        else:  # install over stored settings: they win; only keys not stored yet are added
            added = sorted(set(new_mod) - set(stored_mod))
            if added:
                envstore.save_module(s3, bucket, module_id, {**new_mod, **stored_mod})
            print(f"tfvars: keeping the stored settings in {mod_label}"
                  + (f"; added the ones not stored yet: {', '.join(added)}" if added else ""))
    else:  # update without --reconfigure: reuse stored config untouched
        print(f"tfvars: reusing stored {mod_label}"
              + ("" if stored_mod is not None else " (none stored)"))
        if env_cfg is None and stored_mod and envstore.split(stored_mod)[0]:
            raise StrataError(
                f"no {env_label} yet, and this module's stored tfvars carry network values. "
                "Create the environment first so an upgrade can't change the network:\n"
                f"  stratactl env import --env {env_name}     # read it from the deployed platform\n"
                f"  stratactl env show   --env {env_name}     # check it\n"
                "then re-run this update.")
        preflight(env_cfg)


def _recorded_binding(sess, settings, module_id: str, version: str) -> Optional[str]:
    """The StrataHQ binding recorded when this account installed `version` of the module, if any."""
    try:
        rec = installs.get(sess, settings.customer.install_table, module_id)
    except Exception:  # noqa: BLE001 - no record to reuse
        return None
    if rec and str(rec.get("version")) == str(version):
        return rec.get("binding")
    return None


def launch(settings: Settings, *, action: str, module_spec: str, version: str,
           cli_source: Optional[str] = None, module_id_override: Optional[str] = None,
           assume_yes: bool = False, env_name: str = "dev", reconfigure: bool = False,
           allow_replace: bool = False, expect_module: Optional[str] = None,
           local_bundle=None, delete_data: bool = False, leave_modules: bool = False,
           sha256: Optional[str] = None) -> int:
    """sha256: what a bundle from a URL must hash to (the runner checks it before unpacking).

    delete_data, leave_modules: uninstall only (confirm_removal, check_dependents).

    expect_module: the only manifest module_id this install may deploy (the runner refuses any
    other bundle). `stratactl dev install` sets it, so an arbitrary --source cannot be deployed
    and recorded as the StrataBI SDK data plane."""
    sess = aws_session.make_session(settings)
    account = aws_session.account_id(sess)
    bucket = settings.resolved_bucket(account)

    if local_bundle is not None and action in ("install", "update"):
        # A module you built yourself: same customer-bucket location `customer_s3` installs read, no StrataHQ.
        from strata.artifacts.local import artifact_key
        from strata.artifacts.source import KIND_CUSTOMER, SourceSpec
        src = SourceSpec(kind=KIND_CUSTOMER, module_id=local_bundle.module_id)
        module_id_override, version = local_bundle.module_id, local_bundle.version
    else:
        src = resolve_source(module_spec, settings, cli_source)
        src.sha256 = sha256 or src.sha256
    # A public/explicit-URL spec derives its module_id from the URL filename, which
    # need not match the real module (e.g. a GitHub release asset). Callers that know
    # the true id (the SDK install command) pass it explicitly.
    module_id = module_id_override or src.module_id
    answered = (action == "install" or (action == "update" and reconfigure)) and check_answers(
        module_id, reconfigure=reconfigure)

    schema = None
    if answered and local_bundle is not None:      # a module you built: before anything is uploaded
        schema = bundle_schema(sess, settings, module_id, {}, local_bundle.zip_path)
        check_schema(module_id, version, schema)

    # For destroy we operate on the installed version's tofu. Where that tofu lives
    # depends on the delivery mode recorded at install time:
    #   local   -> the bundle was cached into the customer bucket; use it (offline).
    #   managed -> nothing was persisted; re-fetch from HQ. Destroy is ALWAYS
    #              permitted (even if the license lapsed or the version is retired),
    #              so we pass action="destroy" to the entitlement gate.
    delivery = ""
    if action in ("uninstall", "destroy"):
        rec = installs.get(sess, settings.customer.install_table, module_id)
        if rec and rec.get("status") == "RENAMED":
            raise StrataError(f"{module_id} was renamed to {rec.get('renamed_to')}: use that name.")
        if not rec or rec.get("status") == installs.REMOVED:
            raise StrataError(f"{module_id} is not installed in this account.")
        version = rec.get("version", version)
        if module_id in _PLATFORM_IDS and not leave_modules:
            check_dependents(installs.list_all(sess, settings.customer.install_table), module_id)
        if delete_data:
            confirm_removal(module_id, version, account, settings.region, assume_yes)
        delivery = rec.get("delivery", "local")
        if delivery == "managed":
            ent = hq.check_entitlement(settings.hq, customer_id=account,
                                       module_id=module_id, version=version,
                                       session=sess, region=settings.hq.region or settings.region,
                                       action="destroy")
            artifact_env = {"STRATA_ARTIFACT_URL": ent.artifact_url or ""}
            if ent.sha256:
                artifact_env["STRATA_ARTIFACT_SHA256"] = ent.sha256
            if ent.signature:
                artifact_env["STRATA_ARTIFACT_SIGNATURE"] = ent.signature
        else:  # local — teardown from the cached bundle, re-verified offline
            uri = rec.get("bundle_uri") or f"s3://{bucket}/artifacts/{module_id}/{version}/module.zip"
            artifact_env = {"STRATA_ARTIFACT_S3": uri}
            if rec.get("sha256"):
                artifact_env["STRATA_ARTIFACT_SHA256"] = rec["sha256"]
            if rec.get("signature"):
                artifact_env["STRATA_ARTIFACT_SIGNATURE"] = rec["signature"]
    elif src.kind == KIND_STRATAHQ and module_id == "stratabi_dev":
        raise StrataError("the StrataBI SDK does not come from StrataHQ. Install its data plane, or update it, with:\n"
                          "  stratactl dev install")
    elif src.kind == KIND_STRATAHQ:
        if signature_required(settings, src.kind, action):
            check_signing_key(settings)
        # An Official Module install/update is a delivery under the customer's order
        # documents (Standard Order Terms 12.6). Show the delivery notice and confirm the
        # install, then tell HQ how it was confirmed; HQ writes the authoritative,
        # account-stamped delivery record. Declining raises and aborts before anything is
        # extracted. The platform products are licensed by the order itself and skip this.
        from strata.legal import delivery as _dl
        delivery_notice = None
        if action in ("install", "update") and module_id not in _dl.PLATFORM_IDS:
            delivery_notice = _dl.confirm_delivery(
                module_id=module_id, version=version, account_id=account,
                assume_yes=assume_yes,
            )
        ent = hq.check_entitlement(settings.hq, customer_id=account,
                                   module_id=module_id, version=version,
                                   session=sess, region=settings.hq.region or settings.region,
                                   action=action, delivery_notice=delivery_notice)
        artifact_env = {"STRATA_ARTIFACT_URL": ent.artifact_url or ""}
        if ent.sha256:
            artifact_env["STRATA_ARTIFACT_SHA256"] = ent.sha256
        if ent.signature:
            artifact_env["STRATA_ARTIFACT_SIGNATURE"] = ent.signature
        if ent.binding:
            artifact_env["STRATA_ARTIFACT_BINDING"] = ent.binding
        version = ent.version
        print(f"entitled: {module_id}@{version} (StrataHQ)")
    elif src.kind == KIND_PUBLIC:
        # Public artifact (e.g. a GitHub release of the source-available StrataBI SDK).
        # Fetched directly over https by the runner — NO StrataHQ contact, no
        # entitlement, no token. Signature verification still applies if configured.
        if not src.public_url:
            raise StrataError("public source requires an http(s) URL")
        artifact_env = {"STRATA_ARTIFACT_URL": src.public_url}
        if src.sha256:
            artifact_env["STRATA_ARTIFACT_SHA256"] = src.sha256
        print(f"public source: {module_id}@{version} ({src.public_url.split('?')[0]})")   # a signed link's query is a secret
    elif local_bundle is not None:
        if signature_required(settings, src.kind):   # refuse before anything is uploaded
            raise StrataError(
                f"{module_id}@{version} is a local bundle you built, so it is unsigned, and this deployment "
                "requires signed bundles. Nothing was uploaded or launched. If you accept an unsigned bundle "
                "you built yourself, re-run with STRATA_ALLOW_UNSIGNED=1.")
        key = artifact_key(local_bundle)
        s3 = sess.client("s3")
        try:
            have = s3.head_object(Bucket=bucket, Key=key).get("Metadata", {}).get("sha256")
        except Exception:  # noqa: BLE001 - not there yet
            have = None
        if have and have != local_bundle.sha256 and not _confirm(
                f"s3://{bucket}/{key} already holds a different bundle for this version. Overwrite it?", assume_yes):
            raise StrataError("aborted - the stored bundle is unchanged. Bump the module version, or confirm.")
        with open(local_bundle.zip_path, "rb") as fh:
            s3.put_object(Bucket=bucket, Key=key, Body=fh, ContentType="application/zip",
                          Metadata={"sha256": local_bundle.sha256})
        print(local_bundle.notice)
        print(f"uploaded s3://{bucket}/{key}")
        artifact_env = {"STRATA_ARTIFACT_S3": f"s3://{bucket}/{key}", "STRATA_ARTIFACT_SHA256": local_bundle.sha256}
    else:  # customer_s3
        uri = src.customer_s3_uri or f"s3://{bucket}/artifacts/{module_id}/{version}/module.zip"
        artifact_env = {"STRATA_ARTIFACT_S3": uri}
        if src.sha256:
            artifact_env["STRATA_ARTIFACT_SHA256"] = src.sha256
        # Reinstalling a version this account was entitled to, from its cached bundle: StrataHQ's
        # binding was recorded with the install, and the runner checks it again offline.
        binding = _recorded_binding(sess, settings, module_id, version)
        if binding:
            artifact_env["STRATA_ARTIFACT_BINDING"] = binding

    # Before the module's settings are stored and a job is recorded.
    needs_signature = signature_required(settings, src.kind, action, delivery=delivery)
    if needs_signature:
        check_signable(settings, module_id, version, artifact_env.get("STRATA_ARTIFACT_SIGNATURE"))

    # Configuration for the ephemeral runner (install/update; destroy reuses what's stored).
    if action in ("install", "update"):
        if answered and schema is None:      # they are read with this version's own questions
            schema = bundle_schema(sess, settings, module_id, artifact_env)
            check_schema(module_id, version, schema)
        _prepare_tfvars(sess, bucket, action=action, module_id=module_id, env_name=env_name,
                        reconfigure=reconfigure, assume_yes=assume_yes, schema=schema,
                        extra_dirs=([Path(local_bundle.source)] if local_bundle is not None
                                    and Path(local_bundle.source).is_dir() else None))

    job = jobs.create(sess, settings.customer.jobs_table,
                      action=action, module_id=module_id, version=version)

    env = {
        "STRATA_ACTION": jobs.CHECKED_UNINSTALL if action == "uninstall" else action,
        "STRATA_MODULE": module_id,
        "STRATA_VERSION": version,
        "STRATA_REGION": settings.region,
        "STRATA_JOB_ID": job.job_id,
        # The licensed/verified account; the runner refuses to deploy if it finds
        # itself running in a different account (#2 account self-check).
        "STRATA_CUSTOMER_ID": account,
        "STRATA_STATE_BUCKET": bucket,
        "STRATA_LOCK_TABLE": settings.customer.lock_table,
        "STRATA_INSTALL_TABLE": settings.customer.install_table,
        "STRATA_JOBS_TABLE": settings.customer.jobs_table,
        "STRATA_ENV": env_name,
        **artifact_env,
    }
    if allow_replace:
        env["STRATA_ALLOW_REPLACE"] = "1"
    if delete_data and action == "uninstall":
        env["STRATA_DELETE_DATA"] = "1"
    if expect_module:
        env["STRATA_EXPECT_MODULE"] = expect_module

    # The runner must have the `strata` package to execute the job. On a standard
    # CodeBuild image it isn't present, so tell the buildspec how to install it
    # (imported as `strata`, distributed on PyPI as `stratactl`). Overridable to
    # point at an s3:// wheel or a different spec via STRATA_RUNNER_PKG. Harmless on a
    # prebaked image — the buildspec skips the install when `import strata` already
    # succeeds. Sent per-build so it always tracks the launching CLI, no re-bootstrap.
    # Default is PINNED to this CLI's version so the runner can't silently drift to a
    # newer PyPI release than the operator is running locally.
    from strata import __version__ as _strata_version
    env["STRATA_PKG"] = os.getenv("STRATA_RUNNER_PKG", f"stratactl=={_strata_version}")

    # Bundle-signing config (Decision C). Verification is offline in the runner.
    if settings.hq.public_key:
        env["STRATA_HQ_PUBKEY"] = settings.hq.public_key
    # Account binding (StrataHQ binding.tf): with this key pinned, the runner checks that a
    # bundle was issued to this account, and refuses a StrataHQ-licensed bundle that was not.
    if getattr(settings.hq, "binding_public_key", None):
        env["STRATA_HQ_BINDING_PUBKEY"] = settings.hq.binding_public_key
    if needs_signature:
        env["STRATA_REQUIRE_SIGNATURE"] = "1"

    runner = launcher.for_settings(settings)
    # Emptying a bucket with millions of file versions takes longer than a build's usual hour.
    handle = runner.start(sess, job_id=job.job_id, env=env, **({"timeout_minutes": 240} if delete_data else {}))
    log_location = None
    if handle.get("log_group") and handle.get("log_stream"):
        log_location = f"{handle['log_group']}:{handle['log_stream']}"
    jobs.attach_build(sess, settings.customer.jobs_table, job.job_id,
                      handle["build_id"], log_location)

    print(f"job {job.job_id} started ({action} {module_id}@{version})  build={handle['build_id']}")
    print("--- streaming runner logs ---")
    shown: list[str] = []
    status = stream_build(sess, handle["build_id"], shown=shown)
    print(f"--- runner finished: {status} ---")
    if status != "SUCCEEDED":
        reason = _reason(sess, settings.customer.jobs_table, job.job_id)
        log = "".join(shown)
        if any(line.strip() not in log for line in reason.splitlines()):   # the live log can lose its last lines
            print(f"\n{reason}")
    if status != "SUCCEEDED" and action == "uninstall":
        print("\nThe uninstall did not finish. The lines above say why, and whether anything was removed.\n"
              "Running it again is safe: it carries on from what is still there.\n"
              f"Full log: stratactl logs {job.job_id}")
    elif status != "SUCCEEDED":
        # E11: tell the operator what to do next instead of leaving them at a bare FAILED.
        print(
            "\nNext steps:\n"
            "  - Running the same command again is safe: state lives in your S3 backend, so it\n"
            "    only creates what's missing.\n"
            f"  - Inspect the full log:    stratactl logs {job.job_id}\n"
            "  - Common causes: an AlreadyExists_ name collision (pick a different install\n"
            "    name), no VPC / <2 AZ subnets, expired SSO (`aws sso login`), or Bedrock\n"
            "    model access not enabled when enable_ai=true."
        )
    return 0 if status == "SUCCEEDED" else 1
