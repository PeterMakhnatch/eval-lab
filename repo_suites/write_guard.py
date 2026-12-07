from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import cli_parity
from .rt_common import canon

SCHEMA = 1
MAX_COMMANDS = 128
COMMAND_TIMEOUT_SECONDS = 30
MAX_TREE_ENTRIES = 4096
MAX_FILE_BYTES = 64 << 20
READ_ONLY_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("store", "stats"),
    ("store", "query", "--sql", "SELECT COUNT(*) FROM runs"),
    ("store", "search", "completed"),
    ("store", "leaderboard"),
    ("store", "diff", "run-solo", "run-team"),
    ("store", "reliability"),
    ("store", "models"),
    ("store", "cross-audit"),
    ("audit-digest",),
    ("budget",),
    ("compare", "--a", "solo", "--b", "team"),
    ("compare-models", "--a", "model-a", "--b", "model-b"),
    ("control-room", "--out", "{out}/control-room.html"),
    ("coord-graph",),
    ("cost-forecast",),
    ("coverage-matrix",),
    ("diff-runs", "--run-a", "run-solo", "--run-b", "run-team"),
    ("doctor",),
    ("drift",),
    ("econ",),
    ("eval-snapshot", "--runs-dir", "{runs}", "--out-dir", "{out}/snapshot"),
    ("export-data", "--out-dir", "{out}/export"),
    ("failure-taxonomy",),
    ("flaky",),
    ("health",),
    ("index-verify", "--runs-dir", "{runs}"),
    ("matrix",),
    ("outliers",),
    ("prune", "--keep-latest", "1"),
    ("regressions", "--baseline-mode", "solo", "--candidate-mode", "team"),
    ("retention-plan", "--runs-dir", "{runs}"),
    ("search", "--query", "completed"),
    ("seat-stats",),
    ("sla-report",),
    ("trace-diff", "--run-a", "run-solo", "--run-b", "run-team"),
    ("triage",),
    ("wal-verify",),
)
Tree = dict[str, tuple[str, str]]


def _command_name(argv: Sequence[str]) -> str:
    assert argv
    return " ".join(argv[:2]) if argv[0] == "store" else argv[0]


def _select(command: str | None) -> tuple[tuple[str, ...], ...]:
    assert 0 < len(READ_ONLY_COMMANDS) <= MAX_COMMANDS
    names = {_command_name(argv) for argv in READ_ONLY_COMMANDS}
    assert len(names) == len(READ_ONLY_COMMANDS)
    selected = tuple(
        argv for argv in READ_ONLY_COMMANDS
        if command is None or command in (argv[0], _command_name(argv))
    )
    if not selected:
        raise ValueError(f"unknown read-only command: {command}")
    return selected


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.write_guard",
        description="Compare the complete seeded store file tree before and after read-only commands.",
    )
    parser.add_argument("--command", help="check one command, for example 'store stats' or 'store'")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a mutation or failed command")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _file_hash(path: Path) -> tuple[str, str]:
    if path.is_symlink():
        return "symlink", hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    if not path.is_file():
        raise ValueError(f"non-regular store file: {path}")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"store file exceeds hash limit: {path}")
    with path.open("rb") as stream:
        return "file", hashlib.file_digest(stream, "sha256").hexdigest()


def _hash_tree(root: Path) -> Tree:
    if not root.exists() and not root.is_symlink():
        return {}
    if root.is_symlink() or not root.is_dir():
        return {".": _file_hash(root)}
    tree: Tree = {}
    pending = [root]
    entries = 0
    for _ in range(MAX_TREE_ENTRIES + 1):
        if not pending:
            return tree
        directory = pending.pop()
        with os.scandir(directory) as scan:
            for entry in scan:
                entries += 1
                if entries > MAX_TREE_ENTRIES:
                    raise ValueError("store tree exceeds entry limit")
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                else:
                    relative = path.relative_to(root).as_posix()
                    assert relative not in tree
                    tree[relative] = _file_hash(path)
    assert not pending
    return tree


def _changes(before: Tree, after: Tree) -> dict[str, list[str]]:
    return {
        "created": sorted(after.keys() - before.keys()),
        "changed": sorted(path for path in before.keys() & after.keys() if before[path] != after[path]),
        "deleted": sorted(before.keys() - after.keys()),
    }


def _invoke(argv: Sequence[str]) -> tuple[int | None, str | None]:
    try:
        result = subprocess.run(
            [sys.executable, "-m", "repo_suites", *argv],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
        return result.returncode, None
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, type(exc).__name__


def _check_command(argv: Sequence[str], working: Path, out: Path, db_name: str) -> dict[str, Any]:
    out.mkdir(parents=True)
    args = [arg.format(out=out, runs=working / "fixture-runs") for arg in argv]
    args.extend(("--db", str(working / db_name)))
    before = _hash_tree(working)
    assert db_name in before
    code, error = _invoke(args)
    changes = _changes(before, _hash_tree(working))
    mutated = any(changes.values())
    return {
        "command": _command_name(argv),
        "exit_code": code,
        "error": error,
        **changes,
        "mutated": mutated,
        "ok": not mutated and code == 0 and error is None,
    }


def _remove_copy(working: Path) -> None:
    if working.is_symlink() or (working.exists() and not working.is_dir()):
        working.unlink()
    elif working.is_dir():
        shutil.rmtree(working)


def check(command: str | None = None, *, root: Path | None = None) -> dict[str, Any]:
    selected = _select(command)
    with tempfile.TemporaryDirectory(prefix="repo-suites-write-guard-", dir=root) as raw:
        base = Path(raw).resolve()
        working, seed = base / "store", base / "seed"
        working.mkdir()
        db_name = cli_parity._seed_db(working).name
        working.rename(seed)
        rows = []
        for index, argv in enumerate(selected):
            shutil.copytree(seed, working)
            rows.append(_check_command(argv, working, base / "output" / str(index), db_name))
            _remove_copy(working)
    violations = sum(row["mutated"] for row in rows)
    failures = sum(row["exit_code"] != 0 or row["error"] is not None for row in rows)
    assert len(rows) == len(selected)
    return {
        "schema": SCHEMA,
        "ok": violations == failures == 0,
        "commands_checked": len(rows),
        "violation_count": violations,
        "failed_count": failures,
        "commands": rows,
    }


def format_text(report: dict[str, Any]) -> str:
    lines = ["Repo suites write guard"]
    for row in report["commands"]:
        status = "PASS" if row["ok"] else "FAIL"
        lines.append(f"{status} {row['command']} (exit={row['exit_code']})")
        if row["error"] is not None:
            lines.append(f"  error: {row['error']}")
        for change in ("created", "changed", "deleted"):
            lines.extend(f"  {change}: {path}" for path in row[change])
    for key in ("ok", "commands_checked", "violation_count", "failed_count"):
        lines.append(f"{key}={report[key]}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = check(args.command)
        rendered = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is None:
            print(rendered, end="")
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_fault(root: Path) -> None:
    real_run = subprocess.run

    def mutate(command: Sequence[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        result = real_run(command, **options)
        argv = command[3:]
        if tuple(argv[:2]) != ("store", "stats"):
            return result
        assert result.returncode == 0
        db = Path(argv[argv.index("--db") + 1])
        (db.parent / (db.name + "-wal")).write_bytes(b"sidecar")
        summary = db.parent / "fixture-runs" / "solo" / "summary.json"
        original = summary.read_bytes()
        summary.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        (db.parent / "fixture-audits.json").unlink()
        result.returncode = 2
        return result

    with patch.object(subprocess, "run", side_effect=mutate):
        report = check("store", root=root)
        args = ("--command", "store stats", "--json")
        code, output, errors = _capture((*args, "--strict"))
        assert code == 1 and not errors and json.loads(output)["violation_count"] == 1
        code, output, errors = _capture(args)
        assert code == 0 and not errors and not json.loads(output)["ok"]
    assert not report["ok"] and report["violation_count"] == report["failed_count"] == 1
    first, *rest = report["commands"]
    assert first["command"] == "store stats" and first["exit_code"] == 2
    assert first["created"] == ["cli-parity.db-wal"]
    assert first["changed"] == ["fixture-runs/solo/summary.json"]
    assert first["deleted"] == ["fixture-audits.json"]
    assert len(rest) == 7 and all(row["ok"] for row in rest)
    text = format_text(report)
    assert "FAIL store stats" in text and "created: cli-parity.db-wal" in text
    with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("repo_suites", COMMAND_TIMEOUT_SECONDS)):
        timed_out = check("store stats", root=root)
    assert not timed_out["ok"] and timed_out["failed_count"] == 1
    assert timed_out["violation_count"] == 0
    row = timed_out["commands"][0]
    assert row["exit_code"] is None and row["error"] == "TimeoutExpired"


def _dst_tree(root: Path) -> None:
    with tempfile.TemporaryDirectory(dir=root) as raw:
        tree = Path(raw)
        (tree / "nested").mkdir()
        (tree / "nested" / ".hidden").write_bytes(b"ab")
        (tree / "old").write_bytes(b"same")
        before = _hash_tree(tree)
        (tree / "nested" / ".hidden").write_bytes(b"ba")
        (tree / "old").rename(tree / "new")
        (tree / "alias").symlink_to("new")
        after = _hash_tree(tree)
        assert _changes(before, after) == {
            "created": ["alias", "new"], "changed": ["nested/.hidden"], "deleted": ["old"],
        }
        (tree / "alias").unlink()
        (tree / "alias").write_bytes(b"new")
        assert _changes(after, _hash_tree(tree))["changed"] == ["alias"]


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--command" in output and "--strict" in output and not errors
    code, output, errors = _capture(("--command", "store ingest"))
    assert code == 2 and not output and "unknown read-only command" in errors
    args = ("--command", "store query", "--json", "--strict")
    code, output, errors = _capture(args)
    report = json.loads(output)
    assert code == 0 and not errors and report["ok"] and report["commands_checked"] == 1
    assert output == canon(report) + "\n"
    target = root / "write-guard-output" / "report.json"
    code, captured, errors = _capture((*args, "--out", str(target)))
    assert code == 0 and not captured and not errors
    assert target.read_text(encoding="utf-8") == output


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    report = check(root=root)
    assert report["ok"], report
    assert report["commands_checked"] == len(READ_ONLY_COMMANDS)
    assert report["violation_count"] == report["failed_count"] == 0
    assert {row["command"] for row in report["commands"]} == {
        _command_name(argv) for argv in READ_ONLY_COMMANDS
    }
    assert all(not row["created"] and not row["changed"] and not row["deleted"] for row in report["commands"])
    _dst_tree(root)
    _dst_fault(root)
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
