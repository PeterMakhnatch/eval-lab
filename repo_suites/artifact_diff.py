from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import stat
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from itertools import islice
from pathlib import Path
from typing import Any

from .rt_common import canon, run_git, seed_commit

SCHEMA = 1
MAX_ENTRIES = 10_000
MAX_DEPTH = 32
MAX_TOTAL_BYTES = 1 << 30
MAX_PATCH_BYTES = 8 << 20
CHUNK_BYTES = 1 << 20
GIT_TIMEOUT = 10.0
BUNDLE_PATHS = ("repo.bundle", "bundle.bundle", "artifacts/logs/world/repo.bundle")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.artifact_diff",
        description="Compare saved run artifacts, workspace files and patch statistics without applying patches.",
    )
    parser.add_argument("--before", required=True, type=Path, help="baseline run directory")
    parser.add_argument("--after", required=True, type=Path, help="candidate run directory")
    parser.add_argument("--workspace", type=Path, help="compare only this relative directory in both runs")
    parser.add_argument("--ref", default="refs/heads/main", help="workspace ref in saved repository bundles")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on differences or incomplete inspection")
    parser.add_argument("--out", type=Path, help="write report outside the input runs instead of stdout")
    return parser


def _directory(root: Path, workspace: Path | None) -> Path:
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"not a run directory: {root}")
    current = root.resolve()
    if workspace is None:
        return current
    if workspace.is_absolute() or len(workspace.parts) > MAX_DEPTH or ".." in workspace.parts:
        raise ValueError("workspace must be a relative directory inside each run")
    for part in workspace.parts:
        current = current / part
        if current.is_symlink() or not current.is_dir():
            raise ValueError(f"not a workspace directory: {current}")
    return current


def _name(path: Path, root: Path) -> str:
    name = path.relative_to(root).as_posix()
    name.encode("utf-8")
    assert name and name != "."
    return name


def _read_file(path: Path, remaining: int, patch: bool) -> tuple[dict[str, Any], bytes | None]:
    assert 0 <= remaining <= MAX_TOTAL_BYTES
    limit = min(remaining, MAX_PATCH_BYTES) if patch else remaining
    digest = hashlib.sha256()
    payload = bytearray() if patch else None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        initial = os.fstat(stream.fileno())
        if not stat.S_ISREG(initial.st_mode):
            raise ValueError("not a regular file")
        if initial.st_size > limit:
            raise ValueError("file exceeds inspection byte limit")
        count = 0
        for _ in range(limit // CHUNK_BYTES + 2):
            data = stream.read(min(CHUNK_BYTES, limit - count + 1))
            if not data:
                break
            count += len(data)
            if count > limit:
                raise ValueError("file exceeds inspection byte limit")
            digest.update(data)
            if payload is not None:
                payload.extend(data)
        final = os.fstat(stream.fileno())
        if count != initial.st_size or (initial.st_size, initial.st_mtime_ns) != (final.st_size, final.st_mtime_ns):
            raise ValueError("file changed during inspection")
    return {
        "bytes": count, "sha256": digest.hexdigest(), "executable": bool(initial.st_mode & 0o111),
    }, bytes(payload) if payload is not None else None


def _numstat(data: bytes) -> dict[str, Any]:
    records = data.split(b"\0", MAX_ENTRIES + 1)
    if records[-1] or len(records) > MAX_ENTRIES + 1:
        raise ValueError("invalid or oversized patch statistics")
    files: list[dict[str, Any]] = []
    for record in records[:-1]:
        added, removed, path = record.split(b"\t", 2)
        if not path or not ((added == removed == b"-") or (added.isdigit() and removed.isdigit())):
            raise ValueError("invalid patch statistics")
        files.append({
            "path": path.decode("utf-8"), "binary": added == b"-",
            "insertions": int(added) if added != b"-" else 0,
            "deletions": int(removed) if removed != b"-" else 0,
        })
    return {
        "files": sorted(files, key=lambda row: row["path"]), "file_count": len(files),
        "insertions": sum(row["insertions"] for row in files),
        "deletions": sum(row["deletions"] for row in files),
        "binary_files": sum(row["binary"] for row in files),
    }


def _inspect_patch(data: bytes, scratch: Path) -> dict[str, Any]:
    assert len(data) <= MAX_PATCH_BYTES
    if not data.strip():
        return _numstat(b"")
    proc = run_git(["apply", "--numstat", "-z"], cwd=scratch, data=data, timeout=GIT_TIMEOUT, check=False)
    if proc.returncode:
        raise ValueError("invalid or unsupported patch")
    return _numstat(proc.stdout)


def _scan(root: Path, scratch: Path) -> dict[str, Any]:
    files: dict[str, Any] = {}
    patches: dict[str, Any] = {}
    findings: list[dict[str, str]] = []
    pending = [(root, 0)]
    seen = total = 0
    for _ in range(MAX_ENTRIES + 1):
        if not pending:
            break
        directory, depth = pending.pop()
        children = sorted(islice(directory.iterdir(), MAX_ENTRIES - seen + 1))
        seen += len(children)
        if seen > MAX_ENTRIES:
            raise ValueError("artifact entry limit exceeded")
        for path in children:
            name = _name(path, root)
            if path.name == ".git":
                continue
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                if depth >= MAX_DEPTH:
                    raise ValueError("artifact depth limit exceeded")
                pending.append((path, depth + 1))
                continue
            if not stat.S_ISREG(mode):
                findings.append({"path": name, "reason": "unsupported_entry"})
                continue
            try:
                patch = path.suffix.lower() in (".diff", ".patch")
                entry, payload = _read_file(path, MAX_TOTAL_BYTES - total, patch)
            except (OSError, ValueError):
                findings.append({"path": name, "reason": "unreadable_or_oversized"})
                continue
            files[name] = entry
            total += entry["bytes"]
            if payload is not None:
                try:
                    patches[name] = {"sha256": entry["sha256"], **_inspect_patch(payload, scratch)}
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    findings.append({"path": name, "reason": "invalid_patch"})
    assert not pending and len(files) <= seen <= MAX_ENTRIES and total <= MAX_TOTAL_BYTES
    return {"files": files, "patches": patches, "bytes": total, "findings": findings}


def _bundle_tree(bundle: Path, ref: str, scratch: Path) -> dict[str, Any]:
    assert bundle.is_absolute() and scratch.is_dir()
    run_git(["init", "-q", "--bare"], cwd=scratch, timeout=GIT_TIMEOUT)
    raw = run_git(["bundle", "list-heads", str(bundle)], cwd=scratch, timeout=GIT_TIMEOUT).stdout
    heads = raw.splitlines()
    if len(heads) > MAX_ENTRIES:
        raise ValueError("bundle ref limit exceeded")
    matches = [head.split(b" ", 1)[0] for head in heads if head.endswith(b" " + ref.encode("utf-8"))]
    if len(matches) != 1 or len(matches[0]) not in (40, 64):
        raise ValueError("bundle workspace ref missing or ambiguous")
    oid = matches[0].decode("ascii")
    if any(char not in "0123456789abcdef" for char in oid):
        raise ValueError("invalid bundle object id")
    run_git(["bundle", "unbundle", str(bundle)], cwd=scratch, timeout=GIT_TIMEOUT)
    raw = run_git(["ls-tree", "-r", "-z", oid], cwd=scratch, timeout=GIT_TIMEOUT).stdout
    records = raw.split(b"\0", MAX_ENTRIES + 1)
    if records[-1] or len(records) > MAX_ENTRIES + 1:
        raise ValueError("bundle tree entry limit exceeded")
    files = {}
    for record in records[:-1]:
        meta, name = record.split(b"\t", 1)
        mode, kind, object_id = meta.decode("ascii").split(" ")
        path = name.decode("utf-8")
        if not path or path in files:
            raise ValueError("invalid bundle tree path")
        files[path] = {"mode": mode, "kind": kind, "oid": object_id}
    return {"ref": ref, "commit": oid, "files": files}


def _workspace(root: Path, ref: str, scan: dict[str, Any], scratch: Path) -> dict[str, Any] | None:
    for name in BUNDLE_PATHS:
        if name not in scan["files"]:
            continue
        try:
            return _bundle_tree(root / name, ref, scratch)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            scan["findings"].append({"path": name, "reason": "invalid_bundle_or_missing_ref"})
            return None
    return None


def _compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    assert len(before) <= MAX_ENTRIES and len(after) <= MAX_ENTRIES
    added = {path: after[path] for path in sorted(after.keys() - before.keys())}
    removed = {path: before[path] for path in sorted(before.keys() - after.keys())}
    modified = {
        path: {"before": before[path], "after": after[path]}
        for path in sorted(before.keys() & after.keys()) if before[path] != after[path]
    }
    unchanged = len(before.keys() & after.keys()) - len(modified)
    assert len(before) == len(removed) + len(modified) + unchanged
    assert len(after) == len(added) + len(modified) + unchanged
    return {"added": added, "removed": removed, "modified": modified, "unchanged": unchanged,
            "changed_count": len(added) + len(removed) + len(modified)}


def inspect_runs(before: Path, after: Path, workspace: Path | None = None, ref: str = "refs/heads/main") -> dict[str, Any]:
    assert isinstance(before, Path) and isinstance(after, Path)
    if not ref.startswith("refs/") or any(char.isspace() for char in ref):
        raise ValueError("ref must be a full Git ref without whitespace")
    left, right = _directory(before, workspace), _directory(after, workspace)
    with tempfile.TemporaryDirectory(prefix="rs-artifact-diff-") as raw:
        scratch = Path(raw)
        scans = [_scan(path, scratch) for path in (left, right)]
        trees = []
        if workspace is None:
            for index, (path, scan) in enumerate(zip((left, right), scans, strict=True)):
                repo = scratch / str(index)
                repo.mkdir()
                trees.append(_workspace(path, ref, scan, repo))
    files = _compare(scans[0]["files"], scans[1]["files"])
    patches = _compare(scans[0]["patches"], scans[1]["patches"])
    bundle: dict[str, Any] | None = None
    if len(trees) == 2:
        first, second = trees
        if first is not None and second is not None:
            bundle = {"ref": ref, "before_commit": first["commit"], "after_commit": second["commit"],
                      "files": _compare(first["files"], second["files"])}
        elif first is not None or second is not None:
            missing = 0 if first is None else 1
            if not any(item["path"] in BUNDLE_PATHS for item in scans[missing]["findings"]):
                scans[missing]["findings"].append({"path": "repo.bundle", "reason": "workspace_unavailable"})
    findings = []
    for side, scan in zip(("before", "after"), scans, strict=True):
        findings.extend({"side": side, **item} for item in sorted(scan["findings"], key=lambda row: (row["path"], row["reason"])))
    changed = files["changed_count"] > 0 or patches["changed_count"] > 0
    changed = changed or (bundle is not None and bundle["files"]["changed_count"] > 0)
    return {
        "schema": SCHEMA, "before": str(left), "after": str(right), "files": files, "patches": patches,
        "bundle_workspace": bundle, "findings": findings, "complete": not findings,
        "changed": changed, "ok": not changed and not findings,
        "before_bytes": scans[0]["bytes"], "after_bytes": scans[1]["bytes"],
    }


def _text(report: dict[str, Any]) -> str:
    lines = [f"Artifact diff: {report['before']} -> {report['after']}",
             f"changed={report['changed']} complete={report['complete']}"]
    groups = [("Artifacts", report["files"]), ("Patches", report["patches"])]
    if report["bundle_workspace"] is not None:
        groups.append(("Bundle workspace", report["bundle_workspace"]["files"]))
    for title, group in groups:
        lines.append(f"{title}: {group['changed_count']} changed, {group['unchanged']} unchanged")
        for status in ("added", "removed", "modified"):
            for path, row in group[status].items():
                lines.append(f"  {status} {path!r}")
                if title == "Patches":
                    for side, stats in (row.items() if status == "modified" else [(status, row)]):
                        lines.append(f"    {side}: +{stats['insertions']} -{stats['deletions']} binary={stats['binary_files']}")
    for issue in report["findings"]:
        lines.append(f"  {issue['side']} {issue['path']!r}: {issue['reason']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None:
            output = args.out.resolve()
            if any(output.is_relative_to(root.resolve()) for root in (args.before, args.after)):
                raise ValueError("output must be outside both input runs")
        report = inspect_runs(args.before, args.after, args.workspace, args.ref)
        text = canon(report) if args.json else _text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _fixture(root: Path) -> tuple[Path, Path]:
    before, after = root / "before", root / "after"
    for side in (before, after):
        (side / "workspace").mkdir(parents=True)
        (side / "workspace" / "same.txt").write_text("same\n", encoding="utf-8")
    (before / "workspace" / "old.txt").write_text("old\n", encoding="utf-8")
    (after / "workspace" / "new.txt").write_text("new\n", encoding="utf-8")
    for side, content in ((before, "old"), (after, "new")):
        (side / "workspace" / "edit.txt").write_text(content + "\n", encoding="utf-8")
    (before / "diff.patch").touch()
    (after / "diff.patch").write_text(
        "diff --git a/edit.txt b/edit.txt\n--- a/edit.txt\n+++ b/edit.txt\n@@ -1 +1,2 @@\n-old\n+new\n+extra\n",
        encoding="utf-8",
    )
    return before, after


def _dst_files(before: Path, after: Path) -> None:
    report = inspect_runs(before, after)
    assert report == inspect_runs(before, after)
    assert report["complete"] and report["changed"] and not report["ok"]
    files = report["files"]
    assert set(files["added"]) == {"workspace/new.txt"}
    assert set(files["removed"]) == {"workspace/old.txt"}
    assert set(files["modified"]) == {"diff.patch", "workspace/edit.txt"}
    assert files["unchanged"] == 1
    patch = report["patches"]["modified"]["diff.patch"]
    assert patch["before"]["file_count"] == 0
    assert patch["after"]["files"] == [{"path": "edit.txt", "binary": False, "insertions": 2, "deletions": 1}]
    assert inspect_runs(before, before)["ok"]
    selected = inspect_runs(before, after, Path("workspace"))
    assert selected["files"]["changed_count"] == 3 and selected["patches"]["changed_count"] == 0


def _dst_bundles(root: Path, before: Path, after: Path) -> None:
    repo = root / "repo"
    base = seed_commit(repo, {"edit.txt": "original\n", "drop.txt": "drop\n"}, "artifact-dst")
    run_git(["bundle", "create", str(before / "repo.bundle"), "--all"], cwd=repo)
    (repo / "edit.txt").write_text("edited\n", encoding="utf-8")
    (repo / "drop.txt").unlink()
    (repo / "new.txt").write_text("added\n", encoding="utf-8")
    run_git(["add", "--", "edit.txt", "drop.txt", "new.txt"], cwd=repo)
    run_git(["commit", "-qm", "edit"], cwd=repo)
    run_git(["bundle", "create", str(after / "repo.bundle"), "--all"], cwd=repo)
    report = inspect_runs(before, after)
    assert report["complete"]
    workspace = report["bundle_workspace"]
    assert workspace["before_commit"] == base and workspace["after_commit"] != base
    assert set(workspace["files"]["added"]) == {"new.txt"}
    assert set(workspace["files"]["removed"]) == {"drop.txt"}
    assert set(workspace["files"]["modified"]) == {"edit.txt"}
    bad_ref = inspect_runs(before, after, ref="refs/heads/missing")
    assert not bad_ref["complete"] and bad_ref["bundle_workspace"] is None
    assert len(bad_ref["findings"]) == 2


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_cli(root: Path, before: Path, after: Path) -> None:
    argv = ("--before", str(before), "--after", str(after))
    code, output, errors = _capture((*argv, "--json", "--strict"))
    assert code == 1 and errors == "" and output == canon(inspect_runs(before, after)) + "\n"
    target = root / "reports" / "diff.json"
    assert _capture((*argv, "--json", "--out", str(target))) == (0, "", "")
    assert target.read_text(encoding="utf-8") == output
    code, text, errors = _capture(argv)
    assert code == 0 and "Patches: 1 changed" in text and errors == ""
    assert _capture(("--before", str(before), "--after", str(before), "--strict"))[0] == 0
    code, help_text, errors = _capture(("--help",))
    assert code == 0 and "--workspace" in help_text and errors == ""
    for invalid in ((), (*argv, "--workspace", "../"), (*argv, "--workspace", "missing"),
                    (*argv, "--out", str(before / "diff.patch"))):
        code, text, errors = _capture(invalid)
        assert code == 2 and not text and "error:" in errors


def _dst_faults(before: Path, after: Path) -> None:
    (after / "invalid.diff").write_text("not a patch\n", encoding="utf-8")
    (after / "link").symlink_to(before / "diff.patch")
    os.mkfifo(after / "fifo")
    with (after / "oversized.patch").open("wb") as handle:
        handle.truncate(MAX_PATCH_BYTES + 1)
    (after / "repo.bundle").write_bytes(b"broken bundle\n")
    report = inspect_runs(before, after)
    reasons = {row["path"]: row["reason"] for row in report["findings"] if row["side"] == "after"}
    assert reasons == {"invalid.diff": "invalid_patch", "link": "unsupported_entry", "fifo": "unsupported_entry",
                       "oversized.patch": "unreadable_or_oversized", "repo.bundle": "invalid_bundle_or_missing_ref"}
    assert not report["complete"] and not report["ok"] and report["bundle_workspace"] is None
    code, output, errors = _capture(("--before", str(after), "--after", str(after), "--strict", "--json"))
    assert code == 1 and not errors and not json.loads(output)["changed"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        fixture = Path(raw)
        before, after = _fixture(fixture)
        _dst_files(before, after)
        _dst_cli(fixture, before, after)
        _dst_bundles(fixture, before, after)
        _dst_faults(before, after)


if __name__ == "__main__":
    raise SystemExit(main())
