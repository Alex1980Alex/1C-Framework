"""Read an explicit Git index or commit range without client state or writes."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import git_docs_policy as policy

SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
EXIT_CODES = {"PASS": 0, "FAIL": 1, "UNKNOWN": 2}


class CheckError(ValueError):
    """The selected input could not be checked completely."""


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def nul_fields(raw: object) -> list[str]:
    if not isinstance(raw, bytes) or (raw and not raw.endswith(b"\0")):
        raise CheckError("incomplete NUL output")
    return raw[:-1].decode("utf-8").split("\0") if raw else []


def valid_path(path: object) -> str:
    if (
        not isinstance(path, str)
        or not path
        or path.startswith("/")
        or "\\" in path
        or "\0" in path
        or re.match(r"^[A-Za-z]:", path)
        or any(p in ("", ".", "..") for p in path.split("/"))
    ):
        raise CheckError("expected literal repository-relative POSIX path")
    return path


def parse_changes(raw: object) -> list[dict[str, Any]]:
    result: list[dict[str, Any]]
    fields, result, i = nul_fields(raw), [], 0
    while i < len(fields):
        kind = fields[i]
        i += 1
        if not re.fullmatch(r"[AMDT]|[RC](?:100|[0-9]{1,2})", kind):
            raise CheckError("invalid name-status record")
        count = 2 if kind[0] in "RC" else 1
        if i + count > len(fields):
            raise CheckError("missing changed path")
        paths = [valid_path(p) for p in fields[i : i + count]]
        i += count
        result.append({"kind": kind, "source": paths[0] if count == 2 else None, "path": paths[-1]})
    return result


def parse_index(raw: object) -> dict[str, tuple[str, str]]:
    entries = {}
    for field in nul_fields(raw):
        meta, sep, path = field.partition("\t")
        parts = meta.split(" ")
        if (
            not sep
            or len(parts) != 3
            or parts[0] not in {"100644", "100755", "120000", "160000"}
            or not SHA.fullmatch(parts[1])
            or parts[2] != "0"
            or set(parts[1]) == {"0"}
        ):
            raise CheckError("invalid, unmerged or intent-to-add index")
        valid_path(path)
        if path in entries:
            raise CheckError("duplicate index path")
        entries[path] = (parts[0], parts[1])
    return entries


class Git:
    """Only plumbing reads; no worktree hashing or user-configured callbacks."""

    def __init__(self, root: str | Path, budget: float = 35, *, index_path: Any = None) -> None:
        if not math.isfinite(budget) or budget <= 0:
            raise CheckError("budget must be finite and positive")
        if not Path(root).is_absolute():
            raise CheckError("absolute root required")
        self.root = Path(root).resolve(strict=True)
        self.deadline = time.monotonic() + budget
        allowed = {"PATH", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP", "PATHEXT"}
        self.env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        self.env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0",
            GIT_OPTIONAL_LOCKS="0",
            GIT_NO_LAZY_FETCH="1",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_ATTR_NOSYSTEM="1",
            GIT_GRAFT_FILE=os.devnull,
            LC_ALL="C",
        )
        exe = shutil.which("git")
        if not exe:
            raise CheckError("Git unavailable")
        self.command = [
            exe,
            "--no-pager",
            "--no-optional-locks",
            "--literal-pathspecs",
            "-C",
            str(self.root),
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-c",
            "core.quotePath=false",
            "-c",
            "diff.external=",
            "-c",
            "core.pager=cat",
            "-c",
            "advice.graftFileDeprecated=false",
        ]
        private, _ = self.locations()
        self.private = Path(private)
        self.explicit_index = index_path is not None
        self.index_path = (
            self.validate_index(index_path) if self.explicit_index else self.private / "index"
        )
        self.env["GIT_INDEX_FILE"] = str(self.index_path)

    def validate_index(self, value: str | Path) -> Path:
        candidate = Path(value)
        if not candidate.is_absolute():
            raise CheckError("absolute index_path required")
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(self.private):
            raise CheckError("index_path must be inside the actual private Git directory")
        for part in (candidate, *candidate.parents):
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise CheckError("index_path must not traverse a symlink or reparse point")
        if not stat.S_ISREG(candidate.stat().st_mode):
            raise CheckError("index_path must be a regular file")
        return resolved

    def index_bytes(self) -> bytes | None:
        # Revalidate on every observation, including after Git has read the index.
        if self.explicit_index:
            if self.validate_index(self.index_path) != self.index_path:
                raise CheckError("index_path identity changed")
        elif self.index_path.is_symlink():
            raise CheckError("default index must not be a symlink")
        return self.index_path.read_bytes() if self.index_path.exists() else None

    def run(self, *args: str) -> bytes:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise CheckError("Git check budget expired")
        result = subprocess.run(
            self.command + list(args),
            env=self.env,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=min(12, remaining),
        )
        if result.returncode != 0 or result.stderr:
            detail = result.stderr.decode("utf-8", errors="replace")[:800]
            raise CheckError(f"git {args[0]} exit {result.returncode}: {detail}")
        return result.stdout

    def line(self, *args: str) -> str:
        raw = self.run(*args)
        if not raw.endswith(b"\n") or b"\0" in raw or b"\n" in raw[:-1]:
            raise CheckError("invalid single-line Git response")
        return raw[:-1].removesuffix(b"\r").decode("utf-8")

    def locations(self) -> tuple[str, str]:
        actual = Path(self.line("rev-parse", "--show-toplevel")).resolve(strict=True)
        if actual != self.root:
            raise CheckError("root must be the actual Git working tree root")
        private = Path(self.line("rev-parse", "--absolute-git-dir")).resolve(strict=True)
        common = Path(self.line("rev-parse", "--path-format=absolute", "--git-common-dir"))
        if self.line("rev-parse", "--is-shallow-repository") != "false":
            raise CheckError("shallow history is unsupported")
        return str(private), str(common.resolve(strict=True))

    def commit(self, value: object) -> str:
        if not isinstance(value, str) or not SHA.fullmatch(value):
            raise CheckError("full immutable commit SHA required")
        if self.line("rev-parse", "--verify", value + "^{commit}") != value:
            raise CheckError("input is not the exact commit object")
        return value

    def current_head(self) -> str:
        return self.commit(self.line("rev-parse", "--verify", "HEAD^{commit}"))

    def index_state(self) -> tuple[str, dict[str, tuple[str, str]]]:
        before = self.index_bytes()
        raw = self.run("ls-files", "--stage", "-z")
        entries = parse_index(raw)
        after = self.index_bytes()
        if before != after:
            raise CheckError("index changed while reading")
        # Logical entries also cover shared-index content in split-index repositories.
        return digest((b"missing" if before is None else b"present" + before) + raw), entries

    def diff(self, mode: str, base: Any, head: Any) -> list[dict[str, Any]]:
        args = [
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-status",
            "-z",
            "--find-renames",
            "--ignore-submodules=none",
            "--diff-algorithm=myers",
        ]
        if mode == "index":
            args += ["--cached", "--ita-visible-in-index", head]
        else:
            args += [base, head]
        raw = self.run(*args, "--")
        if mode == "index":
            invisible = [
                "--ita-invisible-in-index" if a == "--ita-visible-in-index" else a for a in args
            ]
            if self.run(*invisible, "--") != raw:
                raise CheckError("intent-to-add index entries are unsupported")
        return parse_changes(raw)

    def tree_entry(
        self, mode: str, path: str, head: str, entries: dict[str, tuple[str, str]]
    ) -> tuple[str, str]:
        if mode == "index":
            entry = entries.get(path)
        else:
            fields = nul_fields(self.run("ls-tree", "-z", head, "--", path))
            if len(fields) != 1:
                raise CheckError("missing or ambiguous changed tree entry")
            meta, sep, found = fields[0].partition("\t")
            parts = meta.split(" ")
            if not sep or found != path or len(parts) != 3 or not SHA.fullmatch(parts[2]):
                raise CheckError("invalid ls-tree entry")
            if parts[0] not in {"100644", "100755", "120000", "160000"}:
                raise CheckError("unsupported changed tree entry mode")
            entry = (parts[0], parts[2])
        if entry is None:
            raise CheckError("changed path missing from selected tree/index")
        if entry[0] != "160000" and self.line("cat-file", "-t", entry[1]) != "blob":
            raise CheckError("non-blob object in selected file entry")
        return entry

    def regular_blob(self, entry: Any) -> bool:
        if entry[0] not in {"100644", "100755"}:
            return False
        size = self.line("cat-file", "-s", entry[1])
        if not re.fullmatch(r"[0-9]+", size):
            raise CheckError("invalid blob size")
        return int(size) > 0


def empty_report(
    root: str | Path, mode: str, paths: Iterable[str], base: Any, head: Any
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "policy_version": policy.POLICY_VERSION,
        "policy_sha256": policy.POLICY_SHA256,
        "verdict": "UNKNOWN",
        "scope": {
            "mode": mode,
            "paths": list(paths),
            "exclusions": {"patterns": policy.RULES["SKIP_PATTERNS"], "submodule_worktrees": True},
        },
        "checked_root": str(root),
        "git_dir": None,
        "git_common_dir": None,
        "base": base,
        "head": head,
        "index_fingerprint": None,
        "index_path": None,
        "comparison_policy": "net" if mode == "range" else "current_head_delta",
        "range_policy": "net" if mode == "range" else None,
        "snapshot": {"id": None, "stable": False},
        "changes": [],
        "findings": [],
        "errors": [],
        "author": "not_assessed",
        "adapter_status": "not_used",
    }


def verify(
    root: str | Path,
    mode: str,
    *,
    base: Any = None,
    head: Any = None,
    paths: Iterable[str] = (),
    budget: float = 35,
    index_path: Any = None,
) -> dict[str, Any]:
    """Return v1, with incomplete observations taking precedence over violations."""
    report = empty_report(root, mode, paths, base, head)
    try:
        paths = tuple(sorted({valid_path(p) for p in paths}))
        report["scope"]["paths"] = list(paths)
        if mode == "worktree":
            if base is not None or head is not None or index_path is not None:
                raise CheckError("worktree mode does not accept base/head/index_path")
            return _verify_worktree(Git(root, budget), report, paths)
        if mode not in {"index", "range"}:
            raise CheckError("unsupported mode")
        if mode == "index" and (base is not None or head is not None):
            raise CheckError("index mode does not accept base/head")
        if mode != "index" and index_path is not None:
            raise CheckError("index_path is only valid in index mode")
        git = Git(root, budget, index_path=index_path)
        report["checked_root"] = str(git.root)
        locations = git.locations()
        report["git_dir"], report["git_common_dir"] = locations
        if mode == "index":
            report["index_path"] = str(git.index_path)
            head = git.current_head()
            report["head"] = head
            before, entries = git.index_state()
            report["index_fingerprint"] = before
        else:
            git.commit(base)
            git.commit(head)
            git.run("merge-base", "--is-ancestor", base, head)
            before, entries = None, {}
        changes = git.diff(mode, base, head)

        def selected(path: str) -> bool:
            return not paths or any(path == p or path.startswith(p + "/") for p in paths)

        # A rename is atomic: selecting either endpoint includes both in the report/rules.
        changes = [
            c
            for c in changes
            if selected(c["path"]) or (c["source"] is not None and selected(c["source"]))
        ]
        report["changes"] = changes
        sources, updated = set(), set()
        for change in changes:
            path, source = change["path"], change["source"]
            sources.add(path)
            if source:
                sources.add(source)
            entry = git.tree_entry(mode, path, head, entries) if change["kind"] != "D" else None
            if (
                change["kind"] != "D"
                and (
                    path.lower().startswith(("docs/", ".claude/skills/", ".agents/skills/"))
                    or path.lower() == "claude.md"
                )
                and git.regular_blob(entry)
            ):
                updated.add(path)
        report["findings"] = policy.evaluate(sources, updated)
        if git.locations() != locations:
            raise CheckError("Git repository locations changed during check")
        if mode == "index":
            if git.current_head() != head or git.index_state()[0] != before:
                raise CheckError("HEAD or index changed during check; retry")
        else:
            git.commit(base)
            git.commit(head)
        if (
            digest(Path(policy.__file__).with_name("git_docs_rules.json").read_bytes())
            != policy.POLICY_SHA256
        ):
            raise CheckError("policy changed during check; restart checker")
        identity = {
            "mode": mode,
            "root": report["checked_root"],
            "locations": locations,
            "base": base,
            "head": head,
            "index": before,
            "paths": paths,
            "index_path": report["index_path"],
            "policy": policy.POLICY_SHA256,
            "changes": changes,
        }
        report["snapshot"] = {
            "stable": True,
            "id": digest(json.dumps(identity, ensure_ascii=True, sort_keys=True).encode()),
        }
        if time.monotonic() >= git.deadline:
            report["snapshot"]["stable"] = False
            raise CheckError("Git check budget expired")
        report["verdict"] = "FAIL" if report["findings"] else "PASS"
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        report["errors"].append(str(exc))
    return report


def _worktree_check_deadline(git):
    remaining = git.deadline - time.monotonic()
    if remaining <= 0:
        raise CheckError("worktree observation budget expired")
    return remaining


_WORKTREE_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])\Z", re.IGNORECASE)

def _worktree_reject_name(component):
    if component.casefold() in ("", ".", "..", ".git"):
        raise CheckError("empty or non-simple path component")
    if component.endswith((".", " ")):
        raise CheckError("component ends with a dot or space")
    if any(ch in component for ch in ':*?"<>|'):
        raise CheckError("component contains a reserved or nonportable character")
    if _WORKTREE_RESERVED.fullmatch(component.split(".", 1)[0].rstrip()):
        raise CheckError("component is a reserved Windows device name")
    if any(ord(ch) < 0x20 for ch in component):
        raise CheckError("component contains a control character")
    return component


def _worktree_validate_paths(paths):
    if not isinstance(paths, (tuple, list, set, frozenset)) or len(paths) == 0:
        raise CheckError("paths must be a nonempty collection of exact paths")
    out = {}
    for raw in paths:
        path = valid_path(raw)
        for part in path.split("/"):
            _worktree_reject_name(part)
        key = path.casefold()
        if key in out and out[key] != path:
            raise CheckError("ambiguous case-insensitive duplicate path")
        out[key] = path
    return tuple(sorted(out.values()))


def _worktree_lstat_or_none(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _worktree_is_symlink_or_reparse(info):
    if info is None:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _worktree_snapshot(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _worktree_walk_parents(git, root, head, path):
    """Reject ambiguous canonical aliases and unsafe symlinks/reparse points in parents.

    Returns True if the full parent chain exists and is safe, False if any parent is absent.
    """
    _worktree_check_deadline(git)
    parents = path.split("/")[:-1]
    # Overlapping ls-tree pathspecs also return siblings of the selected path.
    for end in range(1, len(parents) + 1):
        prefix = "/".join(parents[:end])
        fields = nul_fields(git.run("ls-tree", "-z", head, "--", prefix))
        for field in fields:
            meta, sep, name = field.partition("\t")
            parts = meta.split(" ")
            if (
                not sep or name != prefix or len(parts) != 3
                or parts[:2] != ["040000", "tree"] or not SHA.fullmatch(parts[2])
            ):
                raise CheckError("selected file has a non-directory ancestor in HEAD")
    current = root
    for part in parents:
        current = current / part
        info = _worktree_lstat_or_none(current)
        if info is None:
            return False
        if not stat.S_ISDIR(info.st_mode):
            raise CheckError(f"parent component is not a directory: {part}")
        if _worktree_is_symlink_or_reparse(info):
            raise CheckError(f"parent component is a symlink or reparse point: {part}")
        if _worktree_lstat_or_none(current / ".git") is not None:
            raise CheckError("nested Git worktree is outside the selected snapshot")
        resolved = current.resolve()
        if str(resolved) != str(current):
            raise CheckError(f"ambiguous parent component (symlink/reparse): {part}")
    return True


def _worktree_read_leaf(git, full):
    before = _worktree_lstat_or_none(full)
    if before is None:
        return ("absent", None)
    if not stat.S_ISREG(before.st_mode):
        raise CheckError("selected path is not a regular file")
    if _worktree_is_symlink_or_reparse(before):
        raise CheckError("selected path is a symlink or reparse point")
    if str(full.resolve(strict=True)) != str(full):
        raise CheckError("ambiguous selected path spelling")
    if before.st_size > 16 * 1024 * 1024:
        raise CheckError("selected file exceeds the 16 MiB per-file limit")
    before_id = _worktree_snapshot(before)
    chunks = []
    total = 0
    try:
        with open(full, "rb") as handle:
            _worktree_check_deadline(git)
            after_fd = os.fstat(handle.fileno())
            if _worktree_snapshot(after_fd) != before_id:
                raise CheckError("selected file identity changed before reading")
            while True:
                _worktree_check_deadline(git)
                chunk = handle.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > before.st_size:
                    raise CheckError("selected file grew during read")
                chunks.append(chunk)
            _worktree_check_deadline(git)
            after_fd2 = os.fstat(handle.fileno())
            if _worktree_snapshot(after_fd2) != before_id:
                raise CheckError("selected file identity changed after reading")
    except OSError as exc:
        raise CheckError(f"cannot read {full!s}: {exc}") from exc
    finally:
        _worktree_check_deadline(git)
    after = _worktree_lstat_or_none(full)
    if after is None:
        raise CheckError("selected file disappeared after read")
    if _worktree_snapshot(after) != before_id:
        raise CheckError("selected file identity changed after read")
    if total != before.st_size:
        raise CheckError("selected file length disagrees with its observed size")
    return ("present", b"".join(chunks))


def _worktree_ls_tree_entry(git, head, path):
    _worktree_check_deadline(git)
    fields = nul_fields(git.run("ls-tree", "-z", head, "--", path))
    if not fields:
        return None
    if len(fields) != 1:
        raise CheckError("missing or ambiguous HEAD tree entry")
    meta, sep, found = fields[0].partition("\t")
    parts = meta.split(" ")
    if not sep or found != path or len(parts) != 3 or not SHA.fullmatch(parts[2]):
        raise CheckError("invalid ls-tree entry for selected path")
    mode, _, object_id = parts
    if mode not in ("100644", "100755"):
        raise CheckError("selected path is a tree, gitlink, symlink or special entry in HEAD")
    if git.line("cat-file", "-t", object_id) != "blob":
        raise CheckError("non-blob object for selected regular-file entry")
    return object_id


def _worktree_baseline_bytes(git, object_id):
    _worktree_check_deadline(git)
    size_text = git.line("cat-file", "-s", object_id)
    if not re.fullmatch(r"[0-9]+", size_text):
        raise CheckError("invalid blob size")
    if int(size_text) > 16 * 1024 * 1024:
        raise CheckError("baseline blob exceeds the 16 MiB per-file limit")
    raw = git.run("cat-file", "blob", object_id)
    if len(raw) != int(size_text):
        raise CheckError("baseline blob length mismatch")
    return raw


def _worktree_is_docs(path):
    lower = path.lower()
    return (lower.startswith("docs/")
            or lower.startswith(".agents/skills/")
            or lower.startswith(".claude/skills/")
            or lower == "claude.md")


def worktree_observation(git, head, paths):
    head = git.commit(head)
    selected = _worktree_validate_paths(paths)

    changes = []
    updated = set()
    fingerprint_parts = {}

    for path in selected:
        _worktree_check_deadline(git)
        object_id = _worktree_ls_tree_entry(git, head, path)
        baseline = _worktree_baseline_bytes(git, object_id) if object_id is not None else None
        parents_exist = _worktree_walk_parents(git, git.root, head, path)
        state, data = _worktree_read_leaf(git, git.root / path) if parents_exist else ("absent", None)

        if state == "present":
            disk_bytes = data
            disk_kind = "empty" if not disk_bytes else "nonempty"
            changed = baseline is None or disk_bytes != baseline
            kind = "A" if baseline is None else ("M" if changed else None)
            if kind is not None:
                changes.append({"kind": kind, "path": path, "source": None})
                if changed and disk_kind == "nonempty" and _worktree_is_docs(path):
                    updated.add(path)
            fingerprint_parts[path] = {
                "baseline": object_id,
                "disk": "present",
                "digest": digest(disk_bytes),
                "type": disk_kind,
            }
        else:  # absent
            if baseline is None:
                raise CheckError(f"selected path absent from both HEAD and disk: {path}")
            changes.append({"kind": "D", "path": path, "source": None})
            fingerprint_parts[path] = {
                "baseline": object_id,
                "disk": "absent",
                "digest": None,
                "type": None,
            }

    changes.sort(key=lambda change: change["path"])
    updated = frozenset(updated)

    payload = {"head": head, "files": fingerprint_parts}
    fingerprint = digest(json.dumps(payload, ensure_ascii=True, sort_keys=True).encode())
    return changes, updated, fingerprint


def _verify_worktree(git, report, paths):
    locations = git.locations()
    head = git.current_head()
    changes, updated, fingerprint = worktree_observation(git, head, paths)
    report.update(
        checked_root=str(git.root),
        git_dir=locations[0],
        git_common_dir=locations[1],
        head=head,
        changes=changes,
        comparison_policy="worktree_head_delta",
    )
    report["findings"] = policy.evaluate({change["path"] for change in changes}, updated)
    if worktree_observation(git, head, paths)[2] != fingerprint:
        raise CheckError("worktree changed during check")
    if git.current_head() != head or git.locations() != locations:
        raise CheckError("worktree HEAD or Git locations changed during check")
    if digest(Path(policy.__file__).with_name("git_docs_rules.json").read_bytes()) != policy.POLICY_SHA256:
        raise CheckError("policy changed during check; restart checker")
    _worktree_check_deadline(git)
    identity = {
        "mode": "worktree", "root": str(git.root), "locations": locations, "head": head,
        "paths": paths, "observation": fingerprint, "policy": policy.POLICY_SHA256,
    }
    report["snapshot"] = {"stable": True, "id": digest(json.dumps(
        identity, ensure_ascii=True, sort_keys=True).encode())}
    report["verdict"] = "FAIL" if report["findings"] else "PASS"
    return report
