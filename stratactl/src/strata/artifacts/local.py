"""A module you built yourself, installed from its directory (or a .zip you made) with no StrataHQ.

    stratactl install ./samples/modules/engine-health
    stratactl install ./my-module.zip

The bundle is staged from an allow-list of the module's files, zipped reproducibly, uploaded to your own
artifact location (s3://<your bucket>/artifacts/<module_id>/<version>/module.zip, where `customer_s3`
installs already look) and installed by the same runner as any other bundle. It is UNSIGNED and built by
you: nothing here weakens verification. A deployment that requires signed bundles (require_signature, or
StrataHQ's key pinned for StrataHQ bundles) refuses it unless STRATA_ALLOW_UNSIGNED=1, and a manifest that
claims a StrataHQ licence is refused outright (it could not be verified). Secrets never go into the zip:
only the files below, minus state, variable files and keys.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from strata.artifacts import manifest as manifest_
from strata.artifacts.bundle import MAX_BUNDLE_BYTES, MAX_FILES
from strata.errors import ArtifactError

MANIFEST = "stratabi-module.json"
MANIFEST_DIRS = (".", "stratahq-bundle")      # where the installer manifest may live in a module directory
TOP_FILES = ("module.json", "install.schema.json", "llm_context.txt", "README.md")
TOP_DIRS = ("tofu", "blocks", "sample", "config")
SKIP_DIRS = {".terraform", "__pycache__", ".git", "node_modules"}


def _skipped(name: str) -> bool:
    low = name.lower()
    return (low.endswith((".pyc", ".tfstate", ".tfplan", ".pem", ".key", ".p12", ".tfvars", ".tfvars.json"))
            or ".tfstate" in low or low.startswith(".env") or low in {"terraform.tfvars", ".terraform.lock.hcl",
                                                                       "strata.yaml", "hq.plan"})


@dataclass
class LocalBundle:
    module_id: str
    version: str
    zip_path: Path
    sha256: str
    source: str                                   # the directory or zip it came from, for the notice
    files: list[str] = field(default_factory=list)

    @property
    def notice(self) -> str:
        return (f"local bundle: {self.module_id}@{self.version} built by you from {self.source} "
                f"(unsigned, sha256 {self.sha256[:12]}...)")


def is_local_spec(spec: str) -> bool:
    """A path, not a module id: it names a directory or a .zip that exists and looks like a path."""
    if not spec or "://" in spec:
        return False
    p = Path(spec).expanduser()
    looks_like_path = spec in (".", "..") or any(c in spec for c in "/\\") or spec.lower().endswith(".zip")
    return looks_like_path and p.exists() and (p.is_dir() or p.suffix.lower() == ".zip")


def _manifest_path(module_dir: Path) -> Path:
    for d in MANIFEST_DIRS:
        cand = module_dir / d / MANIFEST
        if cand.is_file():
            return cand
    raise ArtifactError(f"{module_dir} has no {MANIFEST} (looked in {', '.join(MANIFEST_DIRS)}): "
                        "it is not a module directory.")


def _check_manifest(data: dict) -> manifest_.Manifest:
    m = manifest_.validate(data)
    if m.licensed:
        raise ArtifactError(f"{m.module_id} declares a StrataHQ licence; a licensed bundle can only be installed "
                            "from StrataHQ, where it is verified. A local bundle must not carry that marker.")
    return m


def _collect(module_dir: Path) -> dict[str, bytes | Path]:
    """arcname -> file path, from the allow-list, in a stable order. Links are refused."""
    out: dict[str, Path] = {}
    for name in TOP_FILES:
        f = module_dir / name
        if f.is_file():
            out[name] = f
    for top in TOP_DIRS:
        root = module_dir / top
        if not root.is_dir():
            continue
        for f in sorted(root.rglob("*")):
            rel = f.relative_to(module_dir)
            if any(part in SKIP_DIRS for part in rel.parts) or _skipped(f.name):
                continue
            if f.is_symlink():
                raise ArtifactError(f"refusing a link in the bundle: {rel.as_posix()}")
            if f.is_file():
                out[rel.as_posix()] = f
    return out


def _write_zip(dest: Path, manifest_bytes: bytes, files: dict[str, Path]) -> None:
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        def add(name: str, data: bytes) -> None:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))    # reproducible: same files, same sha256
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
        add(MANIFEST, manifest_bytes)
        for name in sorted(files):
            add(name, files[name].read_bytes())


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 256):
            h.update(chunk)
    return h.hexdigest()


def prepare(spec: str, workdir: Optional[Path] = None) -> LocalBundle:
    """Stage and zip a module directory, or check a zip you built. Nothing is uploaded here."""
    src = Path(spec).expanduser().resolve()
    workdir = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="stratactl-local-"))
    workdir.mkdir(parents=True, exist_ok=True)

    if src.is_file():                                              # a zip you made
        try:
            with zipfile.ZipFile(src) as zf:
                data = json.loads(zf.read(MANIFEST).decode("utf-8"))
                names = zf.namelist()
        except KeyError:
            raise ArtifactError(f"{src.name} has no {MANIFEST} at its top level.") from None
        except (zipfile.BadZipFile, ValueError) as exc:
            raise ArtifactError(f"{src.name} is not a valid bundle: {exc}") from exc
        m = _check_manifest(data)
        if src.stat().st_size > MAX_BUNDLE_BYTES:
            raise ArtifactError("bundle exceeds size cap")
        return LocalBundle(m.module_id, m.version, src, _sha256(src), str(src), names)

    manifest_path = _manifest_path(src)
    manifest_bytes = manifest_path.read_bytes()
    try:
        m = _check_manifest(json.loads(manifest_bytes.decode("utf-8")))
    except ValueError as exc:
        raise ArtifactError(f"{MANIFEST} is not valid JSON: {exc}") from exc
    if not (src / "tofu").is_dir():
        raise ArtifactError(f"{src} has no tofu/ directory: nothing to deploy.")
    if (src / "scripts" / "build.sh").is_file() and not (src / "tofu" / "pkg").is_dir():
        raise ArtifactError("tofu/pkg is missing: run scripts/build.sh first (it assembles the function package), "
                            "then install again.")
    files = _collect(src)
    if len(files) + 1 > MAX_FILES:
        raise ArtifactError("bundle has too many files")
    zip_path = workdir / "module.zip"
    _write_zip(zip_path, manifest_bytes, files)
    if zip_path.stat().st_size > MAX_BUNDLE_BYTES:
        raise ArtifactError("bundle exceeds size cap")
    return LocalBundle(m.module_id, m.version, zip_path, _sha256(zip_path), str(src), [MANIFEST, *sorted(files)])


def artifact_key(bundle: LocalBundle) -> str:
    return f"artifacts/{bundle.module_id}/{bundle.version}/module.zip"
