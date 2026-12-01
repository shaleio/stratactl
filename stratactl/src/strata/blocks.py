"""External HTML blocks: validating a module's block packages and publishing them.

A module may ship reusable HTML/JavaScript visualizations ("external blocks") for StrataBI's
raw_html block. In the bundle they are plain directories::

    blocks/<block>/
      block.json            the block's manifest (below)
      renderer.html         its entry document
      assets/…              scripts, styles, images, fonts it uses — bundled, never fetched
      options.schema.json   JSON Schema for the options a dashboard may pass (optional)
      licenses/…            license / notice files for third-party code (required if any)

``block.json``::

    {
      "contract": 1,                          the INIT contract the block is written for
      "block": "timeseries",                  id, unique within the module
      "version": "1.0.0",                     immutable once published
      "name": "Time series (uPlot)",
      "description": "…",
      "entry": "renderer.html",
      "assets": ["assets/uPlot.iife.min.js", "assets/uPlot.min.css"],
      "schema": "options.schema.json",
      "height": "360px",
      "example": {"options": {…}, "data": {…}},
      "third_party": [{"name": "uPlot", "version": "1.6.32", "license": "MIT",
                       "files": ["assets/uPlot.iife.min.js", "assets/uPlot.min.css"],
                       "notice": "licenses/uPlot-LICENSE.txt",
                       "source": "https://github.com/leeoniya/uPlot"}],
      "bridge": ["params"]                    optional: set / read the page's inputs (never "call")
    }

An embedded application's front end (StrataBI module schema 1.6.0, module_type html_app) is packaged
the same way, with "kind": "app" in its block.json; the module's module.json names it in app.entry
("<block>/<entry file>"). It is published, hash-checked and size-limited exactly like a block, and
StrataBI shows it only as an html_app tile, never as a raw_html block.

Installing a module publishes each block version to the customer's own deployment::

    s3://<StrataBI system bucket>/external-blocks/<module_id>/<block>/<version>/<every file>
    <name_prefix>_external_blocks   { module_id, block_version = "<block>#<version>", … }

in that order — files first, all of them, then the registry row that makes the version
resolvable. A version is never overwritten: publishing the same content again is a no-op, and
different content under an installed version is refused. Old versions stay, so dashboards pinned
to them keep rendering. Nothing here contacts StrataHQ, and nothing is fetched from anywhere but
the verified bundle on disk.

This module is the whole implementation: pure validation (`load`), then `publish`, `disable`,
`remove` and `installed` against S3 / DynamoDB clients the caller supplies. The runner calls it
during install / uninstall; `stratactl blocks …` exposes the same functions for bring-your-own
pipelines.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from strata.errors import ManifestError, RegistryError

CONTRACT = 1
SUPPORTED_CONTRACTS = frozenset({1})
PREFIX = "external-blocks"
MANIFEST = "block.json"
BLOCKS_DIR = "blocks"

MODULE_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,79}$")
BLOCK_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
# Relative, every segment starting with a letter or digit: no "..", no leading "/", no dotfiles.
PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$")
HEIGHT_RE = re.compile(r"^\d+(\.\d+)?(px|vh|rem|em)$")

KINDS = ("block", "app")               # block.json "kind" (default "block"); "app": an html_app front end
BRIDGE = ("params",)                    # what a block may ask for on StrataBI's host bridge

MAX_FILE_BYTES = 2 * 1024 * 1024       # the same limits StrataBI enforces when it reads a block
MAX_PACKAGE_BYTES = 5 * 1024 * 1024
MAX_FILES = 200

CONTENT_TYPES = {
    "html": "text/html; charset=utf-8", "htm": "text/html; charset=utf-8",
    "js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8",
    "json": "application/json", "txt": "text/plain; charset=utf-8", "md": "text/markdown; charset=utf-8",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "webp": "image/webp", "svg": "image/svg+xml", "woff": "font/woff", "woff2": "font/woff2",
    "ttf": "font/ttf",
}
_ASSET_TAG = re.compile(
    r"<script\b[^>]*\bsrc\s*=\s*[\"']?([^\"'\s>]+)|"
    r"<link\b(?=[^>]*\brel\s*=\s*[\"']?stylesheet)[^>]*\bhref\s*=\s*[\"']?([^\"'\s>]+)", re.I)
_REMOTE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.I)

ACTIVE = "active"
DISABLED = "disabled"


@dataclass
class BlockPackage:
    """A validated block directory."""
    path: Path
    manifest: dict
    files: list = field(default_factory=list)        # [{"path", "sha256", "size"}], sorted by path

    @property
    def block(self) -> str:
        return self.manifest["block"]

    @property
    def version(self) -> str:
        return self.manifest["version"]

    @property
    def content_digest(self) -> str:
        lines = "".join(f"{f['sha256']}  {f['path']}\n" for f in self.files)
        return "sha256:" + hashlib.sha256(lines.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Validation (pure: reads the directory, touches nothing else)
# --------------------------------------------------------------------------- #
def discover(bundle_dir: Path) -> list[Path]:
    """Block directories of a bundle (``blocks/*/block.json``), sorted."""
    root = Path(bundle_dir) / BLOCKS_DIR
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and (p / MANIFEST).is_file())


def _ext(path: str) -> str:
    return path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""


def _walk(block_dir: Path, problems: list) -> dict:
    """{relative posix path: Path} for every file of the package. Links, dotfiles and unknown
    file types are problems — a package is exactly what is listed and nothing clever."""
    out, root = {}, block_dir.resolve()
    for p in sorted(block_dir.rglob("*")):
        rel = p.relative_to(block_dir).as_posix()
        if p.is_symlink():
            problems.append(f"{rel}: links are not allowed in a block package")
            continue
        if p.is_dir():
            continue
        if root not in p.resolve().parents:
            problems.append(f"{rel}: resolves outside the block directory")
            continue
        if not PATH_RE.match(rel):
            problems.append(f"{rel}: file names may use letters, digits, '.', '_' and '-' only, "
                            "and may not start with a dot")
            continue
        if _ext(rel) not in CONTENT_TYPES:
            problems.append(f"{rel}: file type not allowed in a block package "
                            f"(allowed: {', '.join(sorted(CONTENT_TYPES))})")
            continue
        out[rel] = p
    return out


def load(block_dir: Path) -> BlockPackage:
    """Validate a block directory. Raises ManifestError listing every problem found."""
    block_dir = Path(block_dir)
    label = block_dir.name
    manifest_path = block_dir / MANIFEST
    if not manifest_path.is_file():
        raise ManifestError(f"block '{label}': {MANIFEST} not found in {block_dir}")
    try:
        manifest = json.loads(manifest_path.read_text("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"block '{label}': {MANIFEST} is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ManifestError(f"block '{label}': {MANIFEST} must be a JSON object")

    problems: list[str] = []
    files = _walk(block_dir, problems)

    def want(key, kind, required=True):
        value = manifest.get(key)
        if value is None:
            if required:
                problems.append(f"{MANIFEST}: '{key}' is required")
            return None
        if not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
            problems.append(f"{MANIFEST}: '{key}' has the wrong type")
            return None
        return value

    contract = manifest.get("contract")
    if contract not in SUPPORTED_CONTRACTS or isinstance(contract, bool):
        problems.append(f"{MANIFEST}: 'contract' must be one of {sorted(SUPPORTED_CONTRACTS)} "
                        f"(the block contracts this stratactl knows), got {contract!r}")
    block = want("block", str)
    if block is not None and not BLOCK_RE.match(block):
        problems.append(f"{MANIFEST}: 'block' must be lowercase letters, digits and underscores, "
                        "starting with a letter (max 40)")
    if block and block != label:
        problems.append(f"{MANIFEST}: 'block' is '{block}' but the directory is '{label}' — they must match")
    version = want("version", str)
    if version is not None and not VERSION_RE.match(version):
        problems.append(f"{MANIFEST}: 'version' must look like 1.2.3")
    name = want("name", str)
    if name is not None and not (0 < len(name.strip()) <= 80):
        problems.append(f"{MANIFEST}: 'name' must be 1-80 characters")
    want("description", str, required=False)
    want("publisher", str, required=False)
    height = want("height", str, required=False)
    if height is not None and not HEIGHT_RE.match(height):
        problems.append(f"{MANIFEST}: 'height' must be a CSS length such as \"360px\" or \"50vh\"")
    kind = manifest.get("kind", "block")
    if kind not in KINDS:
        problems.append(f"{MANIFEST}: 'kind' must be one of {', '.join(KINDS)} (got {kind!r})")
    bridge = manifest.get("bridge")
    if bridge is not None:
        if kind == "app":
            problems.append(f"{MANIFEST}: 'bridge' is for blocks; an app gets the whole bridge from StrataBI")
        elif not (isinstance(bridge, list) and bridge and all(b in BRIDGE for b in bridge)):
            problems.append(f"{MANIFEST}: 'bridge' may only be [\"params\"] (a block never calls a Lambda)")

    def path_of(key, value, extensions):
        if not isinstance(value, str) or not PATH_RE.match(value):
            problems.append(f"{MANIFEST}: '{key}' must be a relative path inside the block (got {value!r})")
            return None
        if _ext(value) not in extensions:
            problems.append(f"{MANIFEST}: '{key}' must be a {' / '.join('.' + e for e in sorted(extensions))} file")
            return None
        if value not in files:
            problems.append(f"{MANIFEST}: '{key}' names {value}, which is not in the package")
            return None
        return value

    entry = want("entry", str)
    if entry is not None:
        entry = path_of("entry", entry, {"html", "htm"})
    assets = want("assets", list, required=False) or []
    asset_paths = []
    for i, a in enumerate(assets):
        p = path_of(f"assets[{i}]", a, set(CONTENT_TYPES) - {"html", "htm", "md", "txt"})
        if p:
            asset_paths.append(p)
    if len(set(asset_paths)) != len(asset_paths):
        problems.append(f"{MANIFEST}: 'assets' lists a file twice")
    schema_path = None
    if manifest.get("schema") is not None:
        schema_path = path_of("schema", manifest.get("schema"), {"json"})

    # ---- the entry may load only what the manifest declares, and nothing remote
    if entry:
        try:
            html = files[entry].read_text("utf-8")
        except UnicodeDecodeError:
            html = ""
            problems.append(f"{entry}: must be UTF-8 text")
        loaded = set()
        for m in _ASSET_TAG.finditer(html):
            ref = m.group(1) or m.group(2)
            if _REMOTE.match(ref):
                problems.append(f"{entry}: loads {ref[:100]} — a block cannot load scripts or styles "
                                "from the network; bundle the file and list it under 'assets'")
                continue
            rel = ref[2:] if ref.startswith("./") else ref
            if rel not in asset_paths:
                problems.append(f"{entry}: loads {ref}, which is not listed under 'assets' in {MANIFEST}")
            loaded.add(rel)
        for a in asset_paths:
            if _ext(a) in ("js", "css") and a not in loaded:
                problems.append(f"{MANIFEST}: 'assets' lists {a}, but {entry} never loads it "
                                "(<script src> / <link rel=\"stylesheet\" href>)")

    # ---- third-party code: named, versioned, licensed, notice shipped with it
    third = want("third_party", list, required=False) or []
    covered = set()
    for i, t in enumerate(third):
        where = f"{MANIFEST}: third_party[{i}]"
        if not isinstance(t, dict):
            problems.append(f"{where} must be an object")
            continue
        for key in ("name", "version", "license"):
            if not (isinstance(t.get(key), str) and t[key].strip()):
                problems.append(f"{where}: '{key}' is required")
        notice = t.get("notice")
        if not (isinstance(notice, str) and PATH_RE.match(notice) and notice in files):
            problems.append(f"{where}: 'notice' must name the license / notice file shipped in the package")
        t_files = t.get("files")
        if not (isinstance(t_files, list) and t_files and all(isinstance(f, str) for f in t_files)):
            problems.append(f"{where}: 'files' must list the files that come from this dependency")
            continue
        for f in t_files:
            if f not in files:
                problems.append(f"{where}: 'files' names {f}, which is not in the package")
            covered.add(f)
    for a in asset_paths:
        if a not in covered and re.search(r"[.-]min\.(js|css)$", a):
            problems.append(f"{a}: looks like a third-party library (minified) but no 'third_party' entry "
                            "lists it — add its name, version, license and notice file")

    # ---- options schema and the example
    schema = None
    if schema_path:
        try:
            schema = json.loads(files[schema_path].read_text("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            problems.append(f"{schema_path}: not valid JSON: {exc}")
        if schema is not None and not isinstance(schema, dict):
            problems.append(f"{schema_path}: a JSON Schema must be an object")
            schema = None
    example = manifest.get("example")
    if example is not None and not (isinstance(example, dict) and isinstance(example.get("options", {}), dict)):
        problems.append(f"{MANIFEST}: 'example' must be an object with an 'options' object")
        example = None
    if schema is not None:
        import jsonschema

        try:
            cls = jsonschema.validators.validator_for(schema)
            cls.check_schema(schema)
            if example is not None:
                for err in list(cls(schema).iter_errors(example.get("options", {})))[:3]:
                    at = "/".join(map(str, err.path)) or "options"
                    problems.append(f"{MANIFEST}: example.options does not match {schema_path} — {at}: {err.message}")
        except jsonschema.exceptions.SchemaError as exc:
            problems.append(f"{schema_path}: not a valid JSON Schema: {exc.message}")

    # ---- sizes
    listing, total = [], 0
    if len(files) > MAX_FILES:
        problems.append(f"the package has {len(files)} files (limit {MAX_FILES})")
    for rel, p in files.items():
        body = p.read_bytes()
        if len(body) > MAX_FILE_BYTES:
            problems.append(f"{rel}: {len(body)} bytes (limit {MAX_FILE_BYTES} per file)")
        total += len(body)
        listing.append({"path": rel, "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)})
    if total > MAX_PACKAGE_BYTES:
        problems.append(f"the package is {total} bytes (limit {MAX_PACKAGE_BYTES})")

    if problems:
        raise ManifestError(f"block '{label}' is not valid:\n  - " + "\n  - ".join(problems))
    return BlockPackage(path=block_dir, manifest=manifest, files=listing)


def load_bundle(bundle_dir: Path) -> list[BlockPackage]:
    """Validate every block of a bundle. Two blocks may not share an id, and an html_app module's
    app.entry must name the bundle's app package (module.json beside blocks/, when there is one)."""
    packages = [load(d) for d in discover(bundle_dir)]
    ids = [p.block for p in packages]
    if len(set(ids)) != len(ids):
        raise ManifestError("two blocks in this bundle have the same id")
    check_app(Path(bundle_dir) / "module.json", packages)
    return packages


def check_app(module_json: Path, packages: list) -> None:
    """An html_app module (StrataBI module schema 1.6.0) ships its front end as a package of kind "app"
    and names it in app.entry; its operations name the module's own functions. Packages of kind "app"
    belong to an html_app. Raises ManifestError listing every problem."""
    apps = [p for p in packages if p.manifest.get("kind") == "app"]
    try:
        module = json.loads(module_json.read_text("utf-8")) if module_json.is_file() else None
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"module.json is not valid JSON: {exc}") from exc
    problems: list[str] = []
    if not isinstance(module, dict) or module.get("module_type") != "html_app":
        if apps and isinstance(module, dict):
            problems.append(f"{BLOCKS_DIR}/{apps[0].block} is an app package (\"kind\": \"app\"), but module.json "
                            "is not an html_app (module_type html_app, with app.entry naming it)")
    else:
        app = module.get("app") if isinstance(module.get("app"), dict) else {}
        block, _, entry = str(app.get("entry") or "").partition("/")
        pkg = next((p for p in packages if p.block == block), None)
        if pkg is None:
            problems.append(f"module.json app.entry names {block or '(nothing)'}/{entry}, but {BLOCKS_DIR}/{block or '?'}/ "
                            "is not in the bundle")
        else:
            if pkg.manifest.get("kind") != "app":
                problems.append(f"{BLOCKS_DIR}/{block}/{MANIFEST} needs \"kind\": \"app\" (module.json app.entry names it)")
            if pkg.manifest.get("entry") != entry:
                problems.append(f"module.json app.entry names {entry}, but {BLOCKS_DIR}/{block}/{MANIFEST} has "
                                f"entry {pkg.manifest.get('entry')}")
        for other in apps:
            if other.block != block:
                problems.append(f"{BLOCKS_DIR}/{other.block} is an app package that module.json app.entry does not name")
        functions = {str(f.get("function_id")) for f in module.get("lambdas") or [] if isinstance(f, dict)}
        for op in app.get("operations") or []:
            if isinstance(op, dict) and op.get("function_id") not in functions:
                problems.append(f"module.json app.operations: {op.get('op')!r} names function "
                                f"{op.get('function_id')!r}, which is not in lambdas[]")
    if problems:
        raise ManifestError("the html_app front end is not valid:\n  - " + "\n  - ".join(problems))


# --------------------------------------------------------------------------- #
# Where a block lives
# --------------------------------------------------------------------------- #
def check_module_id(module_id: str) -> str:
    if not MODULE_RE.match(str(module_id or "")):
        raise ManifestError(f"'{module_id}' cannot own external blocks: a module id must be lowercase "
                            "letters, digits and underscores (max 80)")
    return module_id


def prefix_for(module_id: str, block: str, version: str) -> str:
    return f"{PREFIX}/{module_id}/{block}/{version}/"


def sort_key(block: str, version: str) -> str:
    return f"{block}#{version}"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def registry_row(pkg: BlockPackage, *, module_id: str, bucket: str, module_version: str = "",
                 origin: str = "", facies: Optional[dict] = None, installed_by: str = "") -> dict:
    """The registry row for a block version. Pointers and checksums only — never content."""
    m, prefix = pkg.manifest, prefix_for(module_id, pkg.block, pkg.version)
    now = _now()
    row: dict[str, Any] = {
        "module_id": module_id,
        "block_version": sort_key(pkg.block, pkg.version),
        "block_id": pkg.block,
        "version": pkg.version,
        "status": ACTIVE,
        "contract": int(m["contract"]),
        "name": m["name"],
        "description": m.get("description") or "",
        "publisher": m.get("publisher") or "",
        # Provenance: which module (or which Facies of which module) put this here.
        "origin": origin or ("facies" if facies else "module"),
        "origin_module_id": (facies or {}).get("root_origin_module_id")
                            or (facies or {}).get("origin_module_id") or module_id,
        "module_version": module_version or "",
        "s3_bucket": bucket,
        "s3_prefix": prefix,
        "entry_key": prefix + m["entry"],
        "manifest_key": prefix + MANIFEST,
        "files": [dict(f) for f in pkg.files],
        "content_digest": pkg.content_digest,
        "third_party": [{"name": t["name"], "version": t["version"], "license": t["license"],
                         "notice_key": prefix + t["notice"]} for t in m.get("third_party") or []],
        "installed_at": now,
        "updated_at": now,
    }
    if m.get("schema"):
        row["schema_key"] = prefix + m["schema"]
    if m.get("height"):
        row["height"] = m["height"]
    if facies:
        row["facies_id"] = facies.get("facies_id") or module_id
    if installed_by:
        row["installed_by"] = installed_by
    return row


# --------------------------------------------------------------------------- #
# Publishing (S3 + DynamoDB clients are the caller's)
# --------------------------------------------------------------------------- #
def _key(module_id: str, block: str, version: str) -> dict:
    return {"module_id": module_id, "block_version": sort_key(block, version)}


def conflicts(table, packages: list, module_id: str) -> list[str]:
    """Versions already installed with DIFFERENT content. Read-only; lets an install stop before
    it changes anything."""
    out = []
    for pkg in packages:
        row = table.get_item(Key=_key(module_id, pkg.block, pkg.version)).get("Item")
        if row and row.get("content_digest") != pkg.content_digest:
            out.append(f"{module_id}/{pkg.block} {pkg.version} is already installed with different "
                       "content. Published block versions are immutable — give the changed block a "
                       f"new version in {BLOCKS_DIR}/{pkg.block}/{MANIFEST}.")
    return out


def _upload(s3, bucket: str, prefix: str, pkg: BlockPackage) -> None:
    for f in pkg.files:
        body = (pkg.path / f["path"]).read_bytes()
        if hashlib.sha256(body).hexdigest() != f["sha256"]:
            raise ManifestError(f"{pkg.block}: {f['path']} changed on disk while it was being published")
        s3.put_object(
            Bucket=bucket, Key=prefix + f["path"], Body=body,
            ContentType=CONTENT_TYPES[_ext(f["path"])],
            # S3 verifies the upload against this and stores it with the object.
            ChecksumSHA256=base64.b64encode(bytes.fromhex(f["sha256"])).decode("ascii"),
        )


def _verify(s3, bucket: str, prefix: str, pkg: BlockPackage) -> None:
    for f in pkg.files:
        try:
            head = s3.head_object(Bucket=bucket, Key=prefix + f["path"])
        except Exception as exc:  # noqa: BLE001
            raise RegistryError(f"{pkg.block}: {f['path']} is not in s3://{bucket}/{prefix} after upload: {exc}") from exc
        if int(head.get("ContentLength", -1)) != f["size"]:
            raise RegistryError(f"{pkg.block}: {f['path']} in s3://{bucket}/{prefix} is not the size that was uploaded")


def publish(s3, table, pkg: BlockPackage, *, module_id: str, bucket: str, module_version: str = "",
            origin: str = "", facies: Optional[dict] = None, installed_by: str = "") -> tuple[dict, str]:
    """Install one block version. Returns (registry row, "published" | "unchanged").

    Files first — every one, verified — then the row; so a version that failed half-way is never
    resolvable, and running this again finishes the job. An installed version is never changed:
    the same content is a no-op (missing files are restored, a disabled row is re-activated),
    different content is refused."""
    check_module_id(module_id)
    prefix = prefix_for(module_id, pkg.block, pkg.version)
    key = _key(module_id, pkg.block, pkg.version)
    existing = table.get_item(Key=key).get("Item")
    if existing and existing.get("content_digest") != pkg.content_digest:
        raise RegistryError(conflicts(table, [pkg], module_id)[0])

    _upload(s3, bucket, prefix, pkg)
    _verify(s3, bucket, prefix, pkg)

    if existing:
        table.update_item(
            Key=key,
            UpdateExpression="SET #s = :s, updated_at = :u, module_version = :m",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":s": ACTIVE, ":u": _now(), ":m": module_version or existing.get("module_version", "")},
        )
        existing.update(status=ACTIVE)
        return existing, "unchanged"

    row = registry_row(pkg, module_id=module_id, bucket=bucket, module_version=module_version,
                       origin=origin, facies=facies, installed_by=installed_by)
    try:
        # Only ever create: if another install got there first, do not overwrite its row.
        table.put_item(Item=row, ConditionExpression="attribute_not_exists(module_id)")
    except Exception as exc:  # noqa: BLE001
        if "ConditionalCheckFailed" in type(exc).__name__ or "ConditionalCheckFailed" in str(exc):
            raise RegistryError(f"{module_id}/{pkg.block} {pkg.version} was registered by another install "
                                "while this one was running; run the install again") from exc
        raise RegistryError(f"could not register {module_id}/{pkg.block} {pkg.version}: {exc}") from exc
    return row, "published"


def installed(table, module_id: str) -> list[dict]:
    """Every block version registered for a module install."""
    rows, kwargs = [], {"KeyConditionExpression": "module_id = :m",
                        "ExpressionAttributeValues": {":m": module_id}}
    while True:
        page = table.query(**kwargs)
        rows.extend(page.get("Items", []))
        if not page.get("LastEvaluatedKey"):
            return rows
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def set_status(table, module_id: str, status: str, block: Optional[str] = None,
               version: Optional[str] = None) -> list[dict]:
    """Mark a module's block versions active / disabled (all of them, one block, or one version).
    StrataBI stops rendering a disabled version; its files stay where they are."""
    if status not in (ACTIVE, DISABLED):
        raise RegistryError(f"unknown block status '{status}'")
    changed = []
    for row in installed(table, module_id):
        if block and row.get("block_id") != block:
            continue
        if version and row.get("version") != version:
            continue
        table.update_item(
            Key={"module_id": module_id, "block_version": row["block_version"]},
            UpdateExpression="SET #s = :s, updated_at = :u",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":s": status, ":u": _now()},
        )
        changed.append(row)
    return changed


def remove(s3, table, bucket: str, module_id: str, block: Optional[str] = None,
           version: Optional[str] = None) -> list[dict]:
    """Remove a module's block versions: disable the row, delete the files, delete the row — in
    that order, so a half-finished removal never leaves a resolvable version without its files.
    The prefix deleted is derived from the row's KEY, never from what the row says."""
    check_module_id(module_id)
    removed = []
    for row in set_status(table, module_id, DISABLED, block=block, version=version):
        block_id, _, ver = str(row["block_version"]).partition("#")
        if not (BLOCK_RE.match(block_id) and VERSION_RE.match(ver)):
            raise RegistryError(f"refusing to remove a malformed registry row: {row['block_version']!r}")
        prefix = prefix_for(module_id, block_id, ver)
        token = None
        while True:
            kwargs = {"Bucket": bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            page = s3.list_objects_v2(**kwargs)
            keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if keys:
                s3.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True})
            token = page.get("NextContinuationToken")
            if not token:
                break
        table.delete_item(Key={"module_id": module_id, "block_version": row["block_version"]})
        removed.append(row)
    return removed


# --------------------------------------------------------------------------- #
# The installer's view: a whole bundle
# --------------------------------------------------------------------------- #
OUTPUT_BUCKET = "stratabi_system_bucket"
OUTPUT_TABLE = "external_block_registry_table"


def target_from_outputs(outputs: Optional[dict]) -> tuple[Optional[str], Optional[str]]:
    """(bucket, table) from a module's `tofu output -json` (or a plan's planned outputs). A
    module that ships blocks declares both outputs; that is how the installer learns which
    deployment the blocks belong to."""
    def value(key):
        v = (outputs or {}).get(key)
        v = v.get("value") if isinstance(v, dict) else v
        return v if isinstance(v, str) and v else None

    return value(OUTPUT_BUCKET), value(OUTPUT_TABLE)


def require_target(outputs: Optional[dict]) -> tuple[str, str]:
    bucket, table = target_from_outputs(outputs)
    if not (bucket and table):
        raise ManifestError(
            f"this bundle ships external blocks ({BLOCKS_DIR}/), so its OpenTofu must declare two outputs "
            f"telling the installer where they go: `{OUTPUT_BUCKET}` (the StrataBI system bucket) and "
            f"`{OUTPUT_TABLE}` (the deployment's external block registry, <name_prefix>_external_blocks).")
    return bucket, table


def owner_id(manifest_module_id: str, facies: Optional[dict]) -> str:
    """The id a block is registered under: the id dashboards use for the module — for a Facies,
    its registry id, so two Facies of one module never share (or resolve) each other's blocks."""
    return check_module_id((facies or {}).get("registry_module_id") or manifest_module_id)


def publish_bundle(session, packages: list, *, module_id: str, outputs: dict, module_version: str = "",
                   facies: Optional[dict] = None, installed_by: str = "", log=print) -> list[dict]:
    """Publish every block of a bundle with `session`'s credentials. Returns the registry rows."""
    if not packages:
        return []
    bucket, table_name = require_target(outputs)
    s3, table = session.client("s3"), session.resource("dynamodb").Table(table_name)
    rows = []
    for pkg in packages:
        row, outcome = publish(s3, table, pkg, module_id=module_id, bucket=bucket,
                               module_version=module_version, facies=facies, installed_by=installed_by)
        log(f"blocks: {outcome} {module_id}/{pkg.block} {pkg.version} — "
            f"s3://{bucket}/{row['s3_prefix']} ({len(pkg.files)} files, {pkg.content_digest[:19]}…)")
        rows.append(row)
    return rows
