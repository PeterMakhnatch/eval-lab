from __future__ import annotations

import argparse
import heapq
import io
import json
import re
import shutil
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from .rt_common import GENESIS, MAX_ROW_BYTES, canon, make_row, run_git, seed_commit

MAX_BUNDLE_RUNS = 500
MAX_BUNDLE_FILES = 2000
MAX_BUNDLE_COMMITS = 2000
MAX_BUNDLE_REFS = 2000
MAX_DIRECTORY_ENTRIES = 100_000
MAX_FILE_CHANGES = MAX_BUNDLE_FILES * MAX_BUNDLE_COMMITS
OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _metadata(run_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    summary_path = run_dir / "summary.json"
    summary = json.loads(summary_path.read_bytes()) if summary_path.is_file() and not summary_path.is_symlink() else {}
    assert isinstance(summary, dict)
    started: dict[str, Any] = {}
    events = run_dir / "events.jsonl"
    if events.is_file() and not events.is_symlink():
        with events.open("rb") as handle:
            first = handle.readline(MAX_ROW_BYTES + 1)
        if first:
            if len(first) > MAX_ROW_BYTES:
                raise ValueError(f"oversized start event: {events}")
            row = json.loads(first)
            if isinstance(row, dict) and row.get("kind") == "world_started":
                started = row["data"]
                assert isinstance(started, dict)
    return summary, started


def _heads(bundle: Path, repo: Path) -> list[bytes]:
    rows = run_git(["bundle", "list-heads", str(bundle)], cwd=repo).stdout.splitlines()
    if len(rows) > MAX_BUNDLE_REFS:
        raise ValueError("bundle ref limit exceeded")
    heads = set()
    for row in rows:
        oid, _, ref = row.partition(b" ")
        assert OID.fullmatch(oid) and ref
        heads.add(oid)
    return sorted(heads)


def _commit_heads(repo: Path, heads: list[bytes]) -> list[bytes]:
    assert 0 < len(heads) <= MAX_BUNDLE_REFS
    requests = b"\n".join(oid + b"^{commit}" for oid in heads) + b"\n"
    rows = run_git(["cat-file", "--batch-check=%(objectname) %(objecttype)"], cwd=repo, data=requests).stdout.splitlines()
    assert len(rows) == len(heads)
    commits = set()
    for row in rows:
        oid, _, kind = row.partition(b" ")
        if kind == b"commit":
            assert OID.fullmatch(oid)
            commits.add(oid)
        else:
            assert kind == b"missing"
    return sorted(commits)


def _commits(repo: Path, heads: list[bytes], base: str) -> list[bytes]:
    assert len(heads) <= MAX_BUNDLE_REFS
    if not heads:
        return []
    revisions = b"\n".join(heads) + b"\n"
    if base:
        oid = base.encode("ascii")
        assert OID.fullmatch(oid) and set(oid) != {ord("0")}
        revisions += b"^" + oid + b"\n"
    commits = run_git(["rev-list", "--stdin", f"--max-count={MAX_BUNDLE_COMMITS + 1}"], cwd=repo, data=revisions).stdout.splitlines()
    if len(commits) > MAX_BUNDLE_COMMITS:
        raise ValueError("bundle commit limit exceeded")
    assert len(set(commits)) == len(commits) and all(OID.fullmatch(oid) for oid in commits)
    return commits


def _numstat(repo: Path, commits: list[bytes]) -> dict[str, dict[str, int]]:
    assert len(commits) <= MAX_BUNDLE_COMMITS
    if not commits:
        return {}
    raw = run_git([
        "diff-tree", "--stdin", "--root", "-r", "--no-commit-id", "--numstat", "-z",
        "--no-renames", "--no-ext-diff", "--no-textconv", "--diff-merges=first-parent",
    ], cwd=repo, data=b"\n".join(commits) + b"\n").stdout
    assert not raw or raw.endswith(b"\0")
    records = raw.split(b"\0", MAX_FILE_CHANGES + 1)[:-1]
    if len(records) > MAX_FILE_CHANGES:
        raise ValueError("bundle file change limit exceeded")
    files: dict[str, dict[str, int]] = {}
    for record in records:
        added, removed, path = record.split(b"\t", 2)
        assert path and ((added == removed == b"-") or (added.isdigit() and removed.isdigit()))
        key = path.decode("utf-8", "surrogateescape")
        if key not in files:
            if len(files) == MAX_BUNDLE_FILES:
                raise ValueError("bundle file limit exceeded")
            files[key] = {"commits": 0, "insertions": 0, "deletions": 0, "binary_changes": 0}
        entry = files[key]
        entry["commits"] += 1
        entry["insertions"] += int(added) if added != b"-" else 0
        entry["deletions"] += int(removed) if removed != b"-" else 0
        entry["binary_changes"] += int(added == b"-")
        assert entry["commits"] <= len(commits)
    return dict(sorted(files.items()))


def _inspect_git(bundle: Path, base: str) -> tuple[int, dict[str, dict[str, int]]]:
    assert bundle.is_absolute() and bundle.is_file()
    with tempfile.TemporaryDirectory(prefix="rs-bundle-stats-") as raw:
        repo = Path(raw)
        run_git(["init", "-q", "--bare"], cwd=repo)
        heads = _heads(bundle, repo)
        if not heads:
            return 0, {}
        run_git(["bundle", "unbundle", str(bundle)], cwd=repo)
        commits = _commits(repo, _commit_heads(repo, heads), base)
        return len(commits), _numstat(repo, commits)


def inspect_bundle(run_dir: Path) -> dict[str, Any]:
    assert isinstance(run_dir, Path) and run_dir.is_dir()
    summary, started = _metadata(run_dir)
    base = str(started.get("base") or "")
    if base and not base.strip("0"):
        base = ""
    bundle = run_dir / "repo.bundle"
    present = not bundle.is_symlink() and bundle.is_file() and bundle.stat().st_size > 0
    count, files = _inspect_git(bundle.resolve(), base) if present else (0, {})
    return {
        "path": str(run_dir), "label": str(summary.get("label") or run_dir.name),
        "task": str(summary.get("task") or started.get("task") or ""),
        "mode": str(summary.get("orchestration_mode") or summary.get("mode") or started.get("mode") or ""),
        "has_bundle": present, "base": base, "commit_count": count,
        "files_changed": len(files), "insertions": sum(row["insertions"] for row in files.values()),
        "deletions": sum(row["deletions"] for row in files.values()), "files": files,
    }


def _is_native(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink() and (
        (path / "events.jsonl").is_file() or (path / "summary.json").is_file()
    )


def _discover(target: Path, limit: int) -> list[Path]:
    assert 0 < limit <= MAX_BUNDLE_RUNS
    target = target.resolve()
    if _is_native(target):
        return [target]
    if not target.is_dir():
        raise ValueError(f"not a run or directory: {target}")
    paths = []
    for index, child in enumerate(target.iterdir()):
        if index >= MAX_DIRECTORY_ENTRIES:
            raise ValueError("target directory entry limit exceeded")
        if _is_native(child):
            paths.append(child)
    return heapq.nsmallest(limit, paths)


def _file_churn(runs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    assert len(runs) <= MAX_BUNDLE_RUNS
    by_file: dict[str, dict[str, Any]] = {}
    for run in runs:
        assert len(run["files"]) <= MAX_BUNDLE_FILES
        for path, counts in run["files"].items():
            entry = by_file.setdefault(path, {
                "path": path, "run_count": 0, "tasks": set(), "commits": 0,
                "insertions": 0, "deletions": 0, "binary_changes": 0,
            })
            entry["run_count"] += 1
            if run["task"]:
                entry["tasks"].add(run["task"])
            for metric in ("commits", "insertions", "deletions", "binary_changes"):
                entry[metric] += counts[metric]
    assert len(by_file) <= MAX_BUNDLE_RUNS * MAX_BUNDLE_FILES
    for entry in by_file.values():
        entry["tasks"] = sorted(entry["tasks"])
        entry["task_count"] = len(entry["tasks"])
        entry["churn"] = entry["insertions"] + entry["deletions"]
    return sorted(by_file.values(), key=lambda row: (-row["run_count"], -row["task_count"], -row["churn"], row["path"]))


def inspect_target(target: Path, limit: int = 100) -> dict[str, Any]:
    assert isinstance(target, Path) and type(limit) is int and 0 < limit <= MAX_BUNDLE_RUNS
    paths = _discover(target, limit)
    if not paths:
        raise ValueError(f"no native runs found under {target}")
    runs = [inspect_bundle(path) for path in paths]
    churn = _file_churn(runs)
    return {
        "target": str(target), "run_count": len(runs), "bundle_count": sum(run["has_bundle"] for run in runs),
        "commit_count": sum(run["commit_count"] for run in runs), "files_changed": len(churn),
        "insertions": sum(run["insertions"] for run in runs), "deletions": sum(run["deletions"] for run in runs),
        "file_churn": churn, "hotspots": [row for row in churn if row["run_count"] > 1], "runs": runs,
    }


def _cell(value: Any) -> str:
    return str(value).encode("utf-8", "backslashreplace").decode("utf-8").replace("\\", "\\\\").replace("|", "\\|").replace("\n", "\\n").replace("\r", "\\r")


def format_bundle_stats_md(report: Mapping[str, Any]) -> str:
    assert len(report["runs"]) <= MAX_BUNDLE_RUNS and len(report["hotspots"]) <= MAX_BUNDLE_RUNS * MAX_BUNDLE_FILES
    lines = [
        "# Bundle statistics", "",
        f"Runs: {report['run_count']} ({report['bundle_count']} with bundles)",
        f"Commits: {report['commit_count']}; files: {report['files_changed']}; insertions: {report['insertions']}; deletions: {report['deletions']}",
        "Counts use unique commits reachable from bundle refs per run, excluding the recorded base and its ancestors when available. Churn uses first-parent diffs; binary changes have no line counts.",
        "", "## Runs", "", "| Run | Task | Bundle | Commits | Files | Insertions | Deletions |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for run in report["runs"]:
        values = (run["label"], run["task"], "yes" if run["has_bundle"] else "no", run["commit_count"], run["files_changed"], run["insertions"], run["deletions"])
        lines.append("| " + " | ".join(map(_cell, values)) + " |")
    lines.extend(["", "## File churn (shared hotspots first)", "", "| File | Runs | Tasks | Commits | Insertions | Deletions | Churn |", "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"])
    assert len(report["file_churn"]) <= MAX_BUNDLE_RUNS * MAX_BUNDLE_FILES
    for row in report["file_churn"]:
        values = (row["path"], row["run_count"], row["task_count"], row["commits"], row["insertions"], row["deletions"], row["churn"])
        lines.append("| " + " | ".join(map(_cell, values)) + " |")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.bundle_stats")
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--limit", default=100, type=int)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if not 0 < args.limit <= MAX_BUNDLE_RUNS:
        parser.error(f"--limit must be in [1, {MAX_BUNDLE_RUNS}]")
    try:
        report = inspect_target(args.target, args.limit)
        text = json.dumps(report, sort_keys=True, indent=2) + "\n" if args.json else format_bundle_stats_md(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError, RuntimeError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return 0


def _fixture(run_dir: Path, task: str, base: str = "") -> None:
    run_dir.mkdir()
    (run_dir / "summary.json").write_text(canon({"task": task, "label": run_dir.name, "mode": "solo"}), encoding="utf-8")
    row = make_row(GENESIS, 1, 1.0, "world_started", None, {"task": task, "base": base})
    (run_dir / "events.jsonl").write_text(canon(row) + "\n", encoding="utf-8")


def _assert_cli(root: Path, report: Mapping[str, Any]) -> None:
    out = root / "reports" / "stats.json"
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        assert main(["--target", str(root), "--json", "--out", str(out)]) == 0
    assert json.loads(stdout.getvalue()) == report == json.loads(out.read_text(encoding="utf-8"))
    with redirect_stdout(io.StringIO()) as md:
        assert main(["--target", str(root), "--limit", "1"]) == 0
    assert "Runs: 1 (1 with bundles)" in md.getvalue()
    with redirect_stderr(io.StringIO()):
        for args in ([], ["--target", str(root), "--limit", "0"], ["--target", str(root), "--limit", "501"], ["--target", str(root), "--limit", "abc"], ["--target", str(root / "absent")]):
            try:
                main(args)
            except SystemExit as exc:
                assert exc.code == 2
            else:
                raise AssertionError(f"accepted invalid arguments: {args}")


def _assert_merge_and_tag(root: Path) -> None:
    repo = root / "merge-source"
    base = seed_commit(repo, {"base.txt": "base\n"}, "seed")
    run_git(["checkout", "-qb", "side"], cwd=repo)
    (repo / "side.txt").write_text("side\n", encoding="utf-8")
    run_git(["add", "-A"], cwd=repo)
    run_git(["commit", "-qm", "side"], cwd=repo)
    run_git(["checkout", "-q", "main"], cwd=repo)
    (repo / "main.txt").write_text("main\n", encoding="utf-8")
    run_git(["add", "-A"], cwd=repo)
    run_git(["commit", "-qm", "main"], cwd=repo)
    run_git(["merge", "-q", "--no-ff", "-m", "merge", "side"], cwd=repo)
    run_git(["tag", "-a", "-m", "result", "result"], cwd=repo)
    run_dir = root / "tag-run"
    _fixture(run_dir, "merge", base)
    run_git(["bundle", "create", str((run_dir / "repo.bundle").resolve()), "refs/tags/result"], cwd=repo)
    shutil.rmtree(repo)
    report = inspect_bundle(run_dir)
    assert (report["commit_count"], report["files_changed"], report["insertions"], report["deletions"]) == (3, 2, 3, 0)
    assert report["files"]["side.txt"]["commits"] == 2


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    runs = root / "runs"
    runs.mkdir()
    repo = root / "source"
    base = seed_commit(repo, {"shared.txt": "old\nkeep\n", "other.txt": "old\n"}, "seed")
    first = runs / "a"
    _fixture(first, "task-a", base)
    (repo / "shared.txt").write_text("new\nkeep\nextra\n", encoding="utf-8")
    (repo / "other.txt").write_text("new\n", encoding="utf-8")
    run_git(["add", "-A"], cwd=repo)
    run_git(["commit", "-qm", "first"], cwd=repo)
    (repo / "shared.txt").write_text("new\nextra\n", encoding="utf-8")
    (repo / "only-a.txt").write_text("one\ntwo\n", encoding="utf-8")
    run_git(["add", "-A"], cwd=repo)
    run_git(["commit", "-qm", "second"], cwd=repo)
    run_git(["branch", "duplicate"], cwd=repo)
    run_git(["bundle", "create", str((first / "repo.bundle").resolve()), "--all"], cwd=repo)
    second = runs / "b"
    _fixture(second, "task-b", base)
    run_git(["reset", "--hard", base], cwd=repo)
    run_git(["branch", "-D", "duplicate"], cwd=repo)
    (repo / "shared.txt").write_text("old\nkeep\nadded\n", encoding="utf-8")
    (repo / "other.txt").unlink()
    run_git(["add", "-A"], cwd=repo)
    run_git(["commit", "-qm", "third"], cwd=repo)
    run_git(["bundle", "create", str((second / "repo.bundle").resolve()), "--all"], cwd=repo)
    shutil.rmtree(repo)
    _fixture(runs / "c", "task-c")
    _fixture(runs / "d", "task-d")
    (runs / "d" / "repo.bundle").touch()
    report = inspect_target(runs)
    a, b, c, d = report["runs"]
    assert (a["commit_count"], a["files_changed"], a["insertions"], a["deletions"]) == (2, 3, 5, 3)
    assert (b["commit_count"], b["files_changed"], b["insertions"], b["deletions"]) == (1, 2, 1, 1)
    assert not c["has_bundle"] and not d["has_bundle"] and c["files"] == d["files"] == {}
    assert (report["run_count"], report["bundle_count"], report["commit_count"], report["files_changed"], report["insertions"], report["deletions"]) == (4, 2, 3, 3, 6, 4)
    assert [(row["path"], row["run_count"], row["task_count"], row["churn"]) for row in report["hotspots"]] == [("shared.txt", 2, 2, 5), ("other.txt", 2, 2, 3)]
    assert inspect_target(first)["runs"] == [a]
    _assert_cli(runs, report)
    _assert_merge_and_tag(root)


if __name__ == "__main__":
    raise SystemExit(main())
