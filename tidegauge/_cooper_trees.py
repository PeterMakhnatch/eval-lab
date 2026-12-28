from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from tidegauge._cooper_patch import inputs

Row = dict[str, Any]
TreeEnv = dict[str, str]
DIFFERENT_BASES = "Different base commits"
LABELS = ("lead", "member", "either", "neither", "unknown")
REASONS = {"invalid_receipt", "missing_base", "invalid_diff", "missing_patch", "invalid_patch",
           "unsupported_patch", "missing_objects", "apply_failed", "merge_failed", "diff_mismatch",
           "git_failed", "git_timeout", "unavailable", "blob_mismatch"}
LIMIT = ("This compares reconstructed source trees. A lead patch can contain a teammate's work. "
         "The archive can truncate merged diffs at 5,000 characters. No submitted code or tests run.")


def _git(env: TreeEnv, *args: str, data: bytes = b"", fault: str = "git_failed") -> bytes:
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.attributesFile=/dev/null",
           "-c", "gc.auto=0", "-c", "diff.renames=false", *args]
    try:
        proc = subprocess.run(cmd, input=data, cwd=env["HOME"], env=env, timeout=15,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ValueError("git_timeout") from None
    if proc.returncode or len(proc.stdout) > 8 << 20:
        raise ValueError(fault)
    return proc.stdout


def _oid(env: TreeEnv, *args: str, fault: str = "git_failed") -> str:
    raw = _git(env, *args, fault=fault)
    if not re.fullmatch(rb"[0-9a-f]{40}\n", raw):
        raise ValueError(fault)
    return raw.decode("ascii").strip()


def _environment(directory: Path, repo: Path, base: str) -> TreeEnv:
    db = repo / ".git" if (repo / ".git").is_dir() else repo
    objects = db / "objects"
    if (not objects.is_dir() or any(p.is_symlink() for p in (repo, db, objects))
            or os.pathsep in str(objects.resolve()) or (objects / "info" / "alternates").exists()):
        raise ValueError("missing_objects")
    directory = directory.resolve()
    stamp = "1700000000 +0000"
    env = dict(HOME=str(directory), LANG="C", PATH=os.environ.get("PATH", os.defpath),
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1",
               GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="",
               GIT_NO_LAZY_FETCH="1", GIT_AUTHOR_NAME="Replay", GIT_COMMITTER_NAME="Replay",
               GIT_AUTHOR_EMAIL="replay@example.invalid", GIT_COMMITTER_EMAIL="replay@example.invalid",
               GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    _git(env, "init", "--bare", "--template=", "--object-format=sha1", "-q", ".")
    env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(objects.resolve())
    (directory / "shallow").write_text(base + "\n", encoding="ascii")
    if _oid(env, "rev-parse", "--verify", base + "^{commit}", fault="missing_base") != base:
        raise ValueError("missing_base")
    return env


def _check_blobs(env: TreeEnv, base: str, tree: str, patch: bytes) -> None:
    changes = _git(env, "diff-tree", "--no-commit-id", "--abbrev=40", "--no-renames", "-r", base, tree)
    actual = {}
    for line in changes.splitlines():
        header, path = line.split(b"\t", 1)
        before, after, left, right, kind = header.split()
        if before != b":" + after or kind != b"M":
            raise ValueError("blob_mismatch")
        actual[path] = left, right, after
    declared = re.findall(rb"^diff --git a/(\S+) b/\1\nindex (\w+)\.\.(\w+) (\d+)$", patch, re.M)
    if len(declared) != len(actual) or not actual:
        raise ValueError("blob_mismatch")
    for path, old, new, mode in declared:
        a, b, stored_mode = actual.get(path, (b"", b"", b""))
        if not a.startswith(old) or not b.startswith(new) or mode != stored_mode:
            raise ValueError("blob_mismatch")


def _apply(env: TreeEnv, base: str, patch: bytes, role: str) -> tuple[str, str]:
    _git(env, "read-tree", base, fault="missing_objects")
    try:
        _git(env, "apply", "--cached", "-", data=patch, fault="apply_failed")
    except ValueError as exc:
        if str(exc) != "apply_failed":
            raise
        _git(env, "read-tree", base, fault="missing_objects")
        _git(env, "apply", "--cached", "--3way", "-", data=patch, fault="apply_failed")
    tree = _oid(env, "write-tree")
    _check_blobs(env, base, tree, patch)
    commit = _oid(env, "commit-tree", tree, "-p", base, "-m", role)
    return tree, commit


def _reconstruct(repo: Path, base: str, prefix: str, lead: bytes, member: bytes) -> Row:
    widths = [len(k) for k in re.findall(r"^index ([a-f0-9]{4,40})\.\.", prefix, re.M)]
    if not widths:
        raise ValueError("invalid_diff")
    with tempfile.TemporaryDirectory(prefix="cooper-trees-") as tmp:
        env = _environment(Path(tmp), repo, base)
        original = _oid(env, "rev-parse", base + "^{tree}")
        left, first = _apply(env, base, lead, "lead")
        right, second = _apply(env, base, member, "member")
        merged = _oid(env, "merge-tree", "--write-tree", second, first, fault="merge_failed")
        diff = _git(env, "diff", "--no-ext-diff", "--no-textconv", f"--abbrev={min(widths)}", base, merged)
    if diff.decode("utf-8")[:5000] != prefix:
        raise ValueError("diff_mismatch")
    equals = (left == merged, right == merged)
    label = {(True, True): "either", (True, False): "lead", (False, True): "member", (False, False): "neither"}
    return dict(label=label[equals], reason=None, base_commit=base,
                trees=dict(base=original, lead=left, member=right, both=merged),
                source_patch_sha256=dict(lead=hashlib.sha256(lead).hexdigest(), member=hashlib.sha256(member).hexdigest()),
                merged_diff_sha256=hashlib.sha256(diff).hexdigest(),
                archive_match="prefix" if len(prefix) == 5000 else "full")


def _case(root: Path, bases: Path, row: Row) -> Row:
    key = row["case_id"]
    repo, task, pair = key.split("/")
    out = dict(case_id=key, receipt_sha256=row["sha256"])
    try:
        folder = root / repo / task / pair
        if any(p.is_symlink() for p in (root, root / repo, root / repo / task, folder)):
            raise ValueError("unavailable")
        base, prefix, lead, member = inputs(folder, row["sha256"])
        return out | _reconstruct(bases / repo, base, prefix, lead, member)
    except (OSError, ValueError, OverflowError, RecursionError, RuntimeError) as exc:
        reason = str(exc) if str(exc) in REASONS else "unavailable"
        return out | dict(label="unknown", reason=reason)


def compare(path: Path, bases: Path, run: Row) -> Row:
    root = path if path.absolute().name == "coop" else path / "coop"
    eligible = [r for r in run["records"] if r["outcome"] == "pass" and r["method"] == "two_applied"]
    assert len(eligible) == run["passed_by_method"]["two_applied"] <= 4096
    rows = [_case(root, bases, row) for row in eligible]
    counts = Counter(r["label"] for r in rows)
    reasons = Counter(r["reason"] for r in rows if r["reason"])
    matches = Counter(r["archive_match"] for r in rows if r["label"] != "unknown")
    assert reasons.total() == counts["unknown"]
    assert matches.total() + reasons.total() == len(rows)
    return dict(eligible=len(rows), counts={k: counts[k] for k in LABELS}, records=rows,
                full=matches["full"], prefix=matches["prefix"], reasons=dict(sorted(reasons.items())))


def describe(runs: list[Row]) -> str:
    lines = ["Which submitted source tree matches the clean merge?"]
    for i, run in enumerate(runs, 1):
        result = run["trees"]
        counts = result["counts"]
        lines.append(f"Run {i}   {result['eligible']} clean passes   lead {counts['lead']}   "
                     f"member {counts['member']}   either {counts['either']}   "
                     f"neither {counts['neither']}   unknown {counts['unknown']}")
        lines.append(f"  Matched the full saved diff in {result['full']} and the prefix in {result['prefix']}.")
        if result["reasons"]:
            lines.append("  " + "   ".join(f"{k} {v}" for k, v in result["reasons"].items()))
    return "\n".join([*lines, "", LIMIT])


def exclusion(x: Row, y: Row) -> str:
    if "unknown" in (x["label"], y["label"]):
        return "Unknown reconstruction"
    if x["base_commit"] != y["base_commit"]:
        return DIFFERENT_BASES
    if x["trees"]["base"] != y["trees"]["base"]:
        return "Conflicting base trees"
    if x["source_patch_sha256"]["member"] == y["source_patch_sha256"]["member"] and x["trees"]["member"] != y["trees"]["member"]:
        return "Conflicting member trees"
    return ""


def label_changes(first: Row, second: Row) -> Row:
    a, b = ({r["case_id"]: r for r in section["records"]} for section in (first, second))
    shared = sorted(a.keys() & b.keys())
    assert len(a) == first["eligible"] and len(b) == second["eligible"]
    assert len(shared) <= 4096
    unknown = different = comparable_same_member = 0
    changes = []
    for key in shared:
        x, y = a[key], b[key]
        if reason := exclusion(x, y):
            different += int(reason == DIFFERENT_BASES)
            unknown += int(reason != DIFFERENT_BASES)
            continue
        same_patch = x["source_patch_sha256"]["member"] == y["source_patch_sha256"]["member"]
        same_tree = x["trees"]["member"] == y["trees"]["member"]
        comparable_same_member += int(same_patch)
        if x["label"] != y["label"]:
            changes.append(dict(case_id=key, first=x["label"], second=y["label"],
                                same_member_patch=same_patch, same_member_tree=same_tree))
    comparable = len(shared) - unknown - different
    same_member = sum(r["same_member_patch"] for r in changes)
    assert same_member <= comparable_same_member <= comparable
    assert same_member <= len(changes) <= comparable
    return dict(matched=len(shared), comparable=comparable, unknown=unknown, different_bases=different,
                comparable_same_member=comparable_same_member, same_member_patch=same_member,
                changed=len(changes), records=changes)


def describe_changes(result: Row) -> str:
    lines = [
        "Which input still matches the merged tree in the second run?",
        f"{result['matched']} shared clean passes   {result['comparable']} comparable   "
        f"{result['different_bases']} different bases   {result['unknown']} unknown",
        f"The matching side changed in {result['changed']} comparable cases.",
        f"Of {result['comparable_same_member']} cases with the same member source patch, "
        f"{result['same_member_patch']} changed which side matched.",
    ]
    for row in result["records"][:20]:
        flag = "same member source patch" if row["same_member_patch"] else "different member source patch"
        lines.append(f"{row['case_id']}   {row['first']} -> {row['second']}   {flag}")
    if result["changed"] > 20:
        lines.append("Showing the first 20 changes. Use --json for the complete list.")
    lines.append("Patch equality uses the filtered source edits. This comparison does not assign credit.")
    return "\n".join(lines)
