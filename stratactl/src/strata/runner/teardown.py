"""Uninstall: look first, then delete.

Bundles protect what a customer would miss: `prevent_destroy` on StrataBI's tables and bucket, deletion
protection on a module's table, a bucket OpenTofu will not delete while it holds files. `tofu destroy` meets
those one at a time, so an uninstall either never started or stopped half way with the functions gone.

The runner plans the whole removal first and asks this module what in it holds data. Without `--delete-data`
(STRATA_DELETE_DATA=1) it stops there, with the list, and has changed nothing. With it, the protection is lifted,
what OpenTofu cannot delete full is emptied, and exactly that plan is applied.

`prevent_destroy` is lifted in the runner's own throwaway copy of the bundle, so this works for versions that were
published before it. It is this module's check, not that setting, that then stands between an uninstall and the
data: whatever cannot be told for sure counts as holding data.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

# What each store is called in the list a person reads.
KINDS = {
    "aws_dynamodb_table": "table",
    "aws_s3_bucket": "bucket",
    "aws_ecr_repository": "image store",
    "aws_efs_file_system": "file system",
    "aws_db_instance": "database",
    "aws_rds_cluster": "database",
    "aws_cognito_user_pool": "sign-in users",
    "aws_kms_key": "encryption key",
    "aws_glue_catalog_database": "data catalog",
    "aws_athena_workgroup": "query history",
}
# What a store loses, when that is not plain from its kind.
_NOTES = {
    "aws_s3_bucket": "with everything in it",
    "aws_ecr_repository": "with everything in it",
    "aws_kms_key": "whatever it encrypted can no longer be read",
    "aws_glue_catalog_database": "with the table definitions in it",
}
# Attributes by which AWS itself refuses a delete. Only a DynamoDB table's is switched off here.
_AWS_PROTECTION = ("deletion_protection_enabled", "deletion_protection", "enable_deletion_protection")


class Stopped(RuntimeError):
    """The uninstall stopped before it changed anything. The message is what the operator reads."""


@dataclass
class Store:
    """One resource in the removal plan that holds data, or that something protects."""
    address: str
    type: str
    name: str
    arn: str
    note: str = ""            # what is in it, as far as it is known
    needs_flag: bool = False  # deleted only with --delete-data
    lift: bool = False        # a table whose deletion protection is switched off first
    empty: bool = False       # a bucket, image store or workgroup that is emptied first
    blocked: str = ""         # why even --delete-data cannot delete it
    ttl: str = ""             # a table's expiry attribute: rows that carry it are working state, not data
    known: frozenset = frozenset()   # what the plan itself deletes from it (a catalog's own tables)

    @property
    def kind(self) -> str:
        return KINDS.get(self.type, self.type.removeprefix("aws_").replace("_", " "))


# --------------------------------------------------------------------------- #
# prevent_destroy, in the runner's copy of the bundle
# --------------------------------------------------------------------------- #
_RESOURCE = re.compile(r'\bresource\s+"([^"]+)"\s+"([^"]+)"\s*\{')
_PREVENT = re.compile(r"\bprevent_destroy\s*=\s*true\b")
_HEREDOC = re.compile(r"<<-?([A-Za-z_][\w-]*)[^\n]*\n")


def _skip_string(text: str, i: int) -> int:
    """Index just past the quoted string that opens at text[i], templates included."""
    i += 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text[i] == '"':
            return i + 1
        elif text[i] in "$%" and text[i + 1:i + 2] == "{":
            i, depth = i + 2, 1
            while i < len(text) and depth:
                if text[i] == '"':
                    i = _skip_string(text, i)
                    continue
                depth += {"{": 1, "}": -1}.get(text[i], 0)
                i += 1
        else:
            i += 1
    return i


def _code_only(text: str) -> str:
    """The same text with comments, strings and heredocs blanked out, every offset unchanged."""
    out, i, n = list(text), 0, len(text)
    while i < n:
        two, end = text[i:i + 2], None
        if text[i] == "#" or two == "//":
            end = text.find("\n", i)
        elif two == "/*":
            end = text.find("*/", i + 2)
            end = end + 2 if end >= 0 else end
        elif text[i] == '"':
            end = _skip_string(text, i)
        elif two == "<<":
            m = _HEREDOC.match(text, i)
            if m:
                close = re.compile(rf"^[ \t]*{re.escape(m.group(1))}[ \t\r]*$", re.M).search(text, m.end())
                end = close.end() if close else -1
        if end is None:
            i += 1
            continue
        end = n if end < 0 else end
        out[i:end] = [c if c in "\r\n" else " " for c in text[i:end]]
        i = end
    return "".join(out)


def lift_prevent_destroy(tofu_dir: Path) -> tuple[set[tuple[str, str]], bool]:
    """Set every `prevent_destroy = true` under `tofu_dir` to false. Returns the (type, name) of the resources
    that had it, and whether each one found could be traced to its resource."""
    protected: set[tuple[str, str]] = set()
    sure = True
    for tf in sorted(tofu_dir.rglob("*.tf")):
        text = tf.read_bytes().decode("utf-8", errors="surrogateescape")
        code = _code_only(text)
        hits = list(_PREVENT.finditer(code))
        if not hits:
            continue
        blocks = []
        for m in _RESOURCE.finditer(text):
            if code[m.start():m.start() + 8] != "resource":   # in a comment or a string
                continue
            depth, i = 1, m.end()
            while i < len(code) and depth:
                depth += {"{": 1, "}": -1}.get(code[i], 0)
                i += 1
            blocks.append((m.end(), i, (m.group(1), m.group(2))))
        for h in reversed(hits):
            owner = next((key for start, end, key in blocks if start <= h.start() < end), None)
            if owner:
                protected.add(owner)
            else:
                sure = False
            text = text[:h.start()] + re.sub(r"true$", "false", h.group(0)) + text[h.end():]
        tf.write_bytes(text.encode("utf-8", errors="surrogateescape"))
    return protected, sure


# --------------------------------------------------------------------------- #
# What the plan would delete
# --------------------------------------------------------------------------- #
def _on(value: Any) -> bool:
    return value is True or str(value).lower() in ("active", "enabled", "true")


def _deletes(plan: dict[str, Any]) -> Iterable[tuple[dict[str, Any], dict[str, Any]]]:
    for rc in plan.get("resource_changes") or []:
        change = rc.get("change") or {}
        if rc.get("mode", "managed") == "managed" and "delete" in (change.get("actions") or []):
            yield rc, change


def survey(plan: dict[str, Any], protected: set[tuple[str, str]], sure: bool,
           has_content: Callable[[Store], Optional[bool]]) -> list[Store]:
    """Every store in a destroy plan, and what it takes to delete it.

    `has_content(store)` answers whether it holds anything a person would miss, None when it could not be read.
    None counts as yes."""
    found = []
    own_tables: dict[str, set[str]] = {}
    for rc, change in _deletes(plan):
        if rc.get("type") == "aws_glue_catalog_table":
            b = change.get("before") or {}
            own_tables.setdefault(str(b.get("database_name")), set()).add(str(b.get("name")))
    for rc, change in _deletes(plan):
        rtype, before = rc.get("type") or "", change.get("before") or {}
        guarded = (rtype, rc.get("name")) in protected or (not sure and rtype in KINDS)
        aws_guard = next((a for a in _AWS_PROTECTION if _on(before.get(a))), "")
        if not (rtype in KINDS or guarded or aws_guard):
            continue
        name = str(before.get("bucket") or before.get("name") or before.get("identifier")
                   or before.get("cluster_identifier") or before.get("id") or rc.get("address"))
        s = Store(address=rc.get("address") or "", type=rtype, name=name, arn=str(before.get("arn") or ""),
                  needs_flag=bool(guarded or aws_guard))
        s.note = _NOTES.get(rtype, "")
        if rtype == "aws_kms_key":
            s.name = str(before.get("description") or s.name)   # its id says nothing to a person
        if rtype != "aws_dynamodb_table" and aws_guard:
            s.blocked = f"its deletion protection ({aws_guard}) is on: switch it off in AWS, then uninstall again"
        elif rtype in _LOOK_INTO:
            # The bundle says OpenTofu may delete it with whatever is in it: its author's decision.
            disposable = _on(before.get("force_destroy")) or _on(before.get("force_delete"))
            if not disposable:
                s.ttl = next((str((t or {}).get("attribute_name") or "") for t in before.get("ttl") or []
                              if _on((t or {}).get("enabled"))), "")
                s.known = frozenset(own_tables.get(name, ()))
                holds = has_content(s)
                if holds is not True:
                    s.note = "could not be read" if holds is None else "nothing that lasts" if s.ttl else "empty"
                s.empty = rtype in _EMPTY and holds is not False
                s.needs_flag = s.needs_flag or holds is not False
            s.lift = bool(aws_guard)
        elif rtype in KINDS:
            s.needs_flag = True
        found.append(s)
    return found


# Looked into before it counts as data, and emptied here because AWS refuses to delete it full.
_LOOK_INTO = frozenset({"aws_dynamodb_table", "aws_s3_bucket", "aws_ecr_repository", "aws_glue_catalog_database",
                        "aws_athena_workgroup"})
_EMPTY = frozenset({"aws_s3_bucket", "aws_ecr_repository", "aws_athena_workgroup"})


def report(stores: Iterable[Store], *, module_id: str, command: str) -> str:
    """Why the uninstall stopped, for the operator."""
    rows = [s for s in stores if s.needs_flag]
    blocked = [s for s in rows if s.blocked]
    kind = max((len(s.kind) for s in rows), default=0)
    name = max((len(s.name) for s in rows), default=0)

    def lines(items):
        return "\n".join(f"  {s.kind.ljust(kind)}  {s.name.ljust(name)}  {s.note}".rstrip() for s in items)

    if blocked:
        return (f"Nothing was removed. {module_id} cannot be uninstalled yet:\n"
                + "\n".join(f"  {s.kind} {s.name}: {s.blocked}" for s in blocked))
    return (f"Nothing was removed. Uninstalling {module_id} deletes this data for good:\n{lines(rows)}\n"
            f"Keep a copy of what you need. To delete it and uninstall:\n  {command}")


# --------------------------------------------------------------------------- #
# Clearing the way
# --------------------------------------------------------------------------- #
def statements(store: Store) -> list[dict[str, Any]]:
    """The rights needed to look into a store and to clear it, on that store alone."""
    def allow(actions, resource):
        return {"Effect": "Allow", "Action": actions, "Resource": resource}

    if store.type == "aws_dynamodb_table":
        return [allow(["dynamodb:Scan", "dynamodb:DescribeTable", "dynamodb:UpdateTable"], store.arn)]
    if store.type == "aws_s3_bucket":
        return [allow(["s3:ListBucketVersions"], store.arn),
                allow(["s3:DeleteObject", "s3:DeleteObjectVersion"], store.arn + "/*")]
    if store.type == "aws_ecr_repository":
        return [allow(["ecr:ListImages", "ecr:BatchDeleteImage"], store.arn)]
    if store.type == "aws_athena_workgroup":
        return [allow(["athena:ListQueryExecutions", "athena:ListNamedQueries", "athena:DeleteWorkGroup"], store.arn)]
    if store.type == "aws_glue_catalog_database":
        # Glue checks a table call on the catalog and the database as well as the tables.
        base, _, name = store.arn.partition(":database/")
        return [allow(["glue:GetTables"], [f"{base}:catalog", store.arn, f"{base}:table/{name}/*"])]
    return []


# The call OpenTofu makes to delete each kind. A module may have a store emptied only if it may delete it: its
# state file is its own, and must not be a way to have somebody else's bucket emptied.
DELETE_ACTION = {"aws_dynamodb_table": "dynamodb:DeleteTable", "aws_s3_bucket": "s3:DeleteBucket",
                 "aws_ecr_repository": "ecr:DeleteRepository", "aws_athena_workgroup": "athena:DeleteWorkGroup"}
_SCAN_PAGES = 100   # about 100 MB: a table with more than that of expiring rows counts as holding data


def holds_anything(session, store: Store) -> bool:
    if store.type == "aws_dynamodb_table":
        # Rows without the expiry attribute stay until somebody deletes them, whatever the table's setting says.
        ask: dict[str, Any] = {"TableName": store.name, "ConsistentRead": True}
        if store.ttl:
            ask.update(FilterExpression="attribute_not_exists(#t)", ExpressionAttributeNames={"#t": store.ttl})
        client = session.client("dynamodb")
        for _ in range(_SCAN_PAGES):
            page = client.scan(**ask)
            if page.get("Items"):
                return True
            if not page.get("LastEvaluatedKey"):
                return False
            ask["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return True
    if store.type == "aws_s3_bucket":
        page = session.client("s3").list_object_versions(Bucket=store.name, MaxKeys=1)
        return bool(page.get("Versions") or page.get("DeleteMarkers"))
    if store.type == "aws_ecr_repository":
        return bool(session.client("ecr").list_images(repositoryName=store.name, maxResults=1).get("imageIds"))
    if store.type == "aws_athena_workgroup":
        athena = session.client("athena")
        return bool(athena.list_query_executions(WorkGroup=store.name, MaxResults=1).get("QueryExecutionIds")
                    or athena.list_named_queries(WorkGroup=store.name, MaxResults=1).get("NamedQueryIds"))
    if store.type == "aws_glue_catalog_database":
        pages = session.client("glue").get_paginator("get_tables").paginate(DatabaseName=store.name)
        return any(t["Name"] not in store.known for page in pages for t in page.get("TableList") or [])
    return True


def unprotect_table(session, name: str, *, wait=time.sleep, tries: int = 60) -> None:
    client = session.client("dynamodb")
    client.update_table(TableName=name, DeletionProtectionEnabled=False)
    for _ in range(tries):
        table = client.describe_table(TableName=name)["Table"]
        if table.get("TableStatus") == "ACTIVE" and not table.get("DeletionProtectionEnabled"):
            return
        wait(2)
    raise RuntimeError(f"table {name} did not become ready after its deletion protection was switched off")


def empty_bucket(s3, bucket: str, log: Callable[[str], None] = lambda _: None) -> int:
    """Delete every version of every object. Returns how many."""
    gone = 0
    while True:
        page = s3.list_object_versions(Bucket=bucket, MaxKeys=1000)
        ids = [{"Key": o["Key"], "VersionId": o["VersionId"]}
               for kind in ("Versions", "DeleteMarkers") for o in page.get(kind) or []]
        if not ids:
            return gone
        failed = s3.delete_objects(Bucket=bucket, Delete={"Objects": ids, "Quiet": True}).get("Errors")
        if failed:
            first = failed[0]
            raise RuntimeError(f"could not empty bucket {bucket}: {first.get('Code')} on {first.get('Key')} "
                               f"({first.get('Message')})")
        if gone // 10000 != (gone + len(ids)) // 10000:
            log(f"{bucket}: {gone + len(ids)} file versions deleted so far")
        gone += len(ids)


def empty_images(ecr, repository: str) -> int:
    """Delete every image. An image inside a multi-platform one goes only after it, hence the rounds."""
    gone = 0
    while True:
        ids = [i for page in ecr.get_paginator("list_images").paginate(repositoryName=repository)
               for i in page.get("imageIds") or []]
        if not ids:
            return gone
        deleted, failures = 0, []
        for n in range(0, len(ids), 100):
            r = ecr.batch_delete_image(repositoryName=repository, imageIds=ids[n:n + 100])
            deleted += len(r.get("imageIds") or [])
            failures += r.get("failures") or []
        if not deleted:
            raise RuntimeError(f"could not empty image store {repository}: "
                               f"{(failures or [{}])[0].get('failureReason', 'no image was deleted')}")
        gone += deleted


def clear(stores: Iterable[Store], session_for: Callable[[Store], Any], log: Callable[[str], None]) -> bool:
    """Make each store deletable: protection first, files last (that part cannot be undone). Returns whether
    something in the plan is gone already (a workgroup is emptied by deleting it), so that it must be made again."""
    stores = list(stores)
    for s in [s for s in stores if s.lift]:
        unprotect_table(session_for(s), s.name)
        log(f"table {s.name}: deletion protection switched off")
    workgroups = [s for s in stores if s.empty and s.type == "aws_athena_workgroup"]
    for s in workgroups:
        session_for(s).client("athena").delete_work_group(WorkGroup=s.name, RecursiveDeleteOption=True)
        log(f"Athena workgroup {s.name}: deleted with its query history")
    for s in [s for s in stores if s.empty and s.type == "aws_ecr_repository"]:
        log(f"image store {s.name}: {empty_images(session_for(s).client('ecr'), s.name)} image entries deleted")
    for s in [s for s in stores if s.empty and s.type == "aws_s3_bucket"]:
        log(f"bucket {s.name}: {empty_bucket(session_for(s).client('s3'), s.name, log)} file versions deleted")
    return bool(workgroups)
