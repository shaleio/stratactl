"""Artifact bundle handling, used by the runner: download, verify, safe-extract.

Bundle layout:
    module.zip
      ├── stratabi-module.json
      ├── tofu/{main,variables,outputs,versions}.tf
      ├── config/defaults.json
      └── README.md
"""

from __future__ import annotations

import hashlib
import stat
import urllib.request
import zipfile
from pathlib import Path
from typing import Optional

from strata.errors import ArtifactError

MAX_BUNDLE_BYTES = 256 * 1024 * 1024   # 256 MB cap
MAX_FILES = 5000


class _HttpsRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise ArtifactError("the download was redirected away from https; refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_https_only = urllib.request.build_opener(_HttpsRedirects)


def open_https(url: str, timeout: int = 60):
    """Open an https URL, following redirects to https only."""
    if not url.lower().startswith("https://"):
        raise ArtifactError("a bundle is downloaded over https only")
    return _https_only.open(url, timeout=timeout)


def download_url(url: str, dest: Path, timeout: int = 60) -> Path:
    """Download a presigned (or any) https URL to dest, following redirects to https only. Never logs the URL."""
    try:
        with open_https(url, timeout=timeout) as resp, open(dest, "wb") as fh:
            total = 0
            while chunk := resp.read(1024 * 256):
                total += len(chunk)
                if total > MAX_BUNDLE_BYTES:
                    raise ArtifactError("bundle exceeds size cap")
                fh.write(chunk)
    except OSError as exc:
        raise ArtifactError(f"failed to download artifact: {exc}") from exc
    return dest


def download_s3(s3_client, s3_uri: str, dest: Path) -> Path:
    if not s3_uri.startswith("s3://"):
        raise ArtifactError(f"not an s3 uri: {s3_uri}")
    bucket, key = s3_uri[len("s3://"):].split("/", 1)
    try:
        s3_client.download_file(bucket, key, str(dest))
    except Exception as exc:
        raise ArtifactError(f"failed to download {s3_uri}: {exc}") from exc
    return dest


def verify_sha256(path: Path, expected: Optional[str]) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 256):
            h.update(chunk)
    actual = h.hexdigest()
    if expected and actual.lower() != expected.lower():
        raise ArtifactError(
            f"artifact checksum mismatch (expected {expected[:12]}…, got {actual[:12]}…)"
        )
    return actual


MAX_UNPACKED_BYTES = 2 * 1024 * 1024 * 1024   # 2 GiB cap on what a bundle may expand to


def safe_extract(zip_path: Path, workdir: Path) -> Path:
    """Extract a zip, rejecting absolute paths / traversal / links / overlarge bundles.

    Checked before anything is written:
      * every entry resolves strictly inside `workdir` (a real containment test — a string
        prefix check would accept a sibling such as `<workdir>-evil/...`);
      * no symlink or other special entry (a link could redirect a later write outside);
      * the declared uncompressed size stays under MAX_UNPACKED_BYTES (zip-bomb guard).
    """
    workdir.mkdir(parents=True, exist_ok=True)
    root = workdir.resolve()
    try:
        with zipfile.ZipFile(zip_path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_FILES:
                raise ArtifactError("bundle has too many entries")
            total = 0
            for info in infos:
                name = info.filename
                # Unix file type lives in the high bits of external_attr; 0 = not recorded.
                ftype = stat.S_IFMT((info.external_attr >> 16) & 0o177777)
                if ftype not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ArtifactError(f"bundle contains a link or special file: {name}")
                target = (root / name).resolve()
                if target != root and root not in target.parents:
                    raise ArtifactError(f"unsafe path in bundle: {name}")
                total += info.file_size
                if total > MAX_UNPACKED_BYTES:
                    raise ArtifactError("bundle expands beyond the size cap")
            zf.extractall(root)
    except zipfile.BadZipFile as exc:
        raise ArtifactError(f"corrupt bundle: {exc}") from exc
    return workdir


def verify_signature(digest_hex: str, signature_b64: str, public_key_b64der: str) -> None:
    """Offline verify a KMS ECDSA-P256 signature over the bundle's sha256 digest
    (Decision C). No AWS call, no cross-account KMS. Raises ArtifactError on
    failure. `cryptography` is imported lazily — only needed when verifying."""
    import base64

    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, utils
        from cryptography.hazmat.primitives.serialization import load_der_public_key
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise ArtifactError("signature verification requires the 'cryptography' package") from exc

    try:
        pub = load_der_public_key(base64.b64decode(public_key_b64der))
        pub.verify(
            base64.b64decode(signature_b64),
            bytes.fromhex(digest_hex),
            ec.ECDSA(utils.Prehashed(hashes.SHA256())),
        )
    except Exception as exc:  # invalid signature or key
        raise ArtifactError(f"bundle signature verification failed: {exc}") from exc


BINDING_PREFIX = "stratahq-binding/v1"


def binding_message(account: str, module_id: str, version: str, sha256: str) -> bytes:
    """What StrataHQ signs to bind a bundle to an AWS account. A contract with StrataHQ
    (lambda/entitlement/_binding.py); both sides pin it with the same test vector."""
    return "\n".join([
        BINDING_PREFIX,
        f"account={account}",
        f"module={module_id}",
        f"version={version}",
        f"sha256={sha256.lower()}",
    ]).encode("utf-8")


def verify_binding(account: str, module_id: str, version: str, digest_hex: str,
                   binding_b64: str, public_key_b64der: str) -> None:
    """Offline verify StrataHQ's account binding: this bundle (digest, module, version) was issued
    to `account`. Raises ArtifactError when it was not (another account, another bundle) or the
    binding is malformed."""
    import base64

    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import load_der_public_key
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise ArtifactError("binding verification requires the 'cryptography' package") from exc

    try:
        pub = load_der_public_key(base64.b64decode(public_key_b64der))
        pub.verify(base64.b64decode(binding_b64),
                   binding_message(account, module_id, version, digest_hex),
                   ec.ECDSA(hashes.SHA256()))
    except Exception as exc:
        raise ArtifactError(f"this bundle was not issued to account {account} "
                            f"({module_id} {version}): {type(exc).__name__}") from exc


def cache_to_customer_s3(s3_client, bucket: str, module_id: str, version: str,
                         zip_path: Path) -> str:
    """Store the verified bundle so uninstall/update work without StrataHQ."""
    key = f"artifacts/{module_id}/{version}/module.zip"
    s3_client.upload_file(str(zip_path), bucket, key)
    return f"s3://{bucket}/{key}"
