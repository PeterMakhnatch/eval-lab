from __future__ import annotations

import argparse
import itertools
import json
import random
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import analyze, store
from .rt_common import canon

SCHEMA = 1
DEFAULT_MAX_ENTRIES = 4096
MAX_ENTRIES = 65536
DST_SEEDS = tuple(range(24))
Lister = Callable[[Path], Iterable[Path]]


def _bounded_int(raw: str, upper: int) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {upper}") from exc
    if not 1 <= value <= upper:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {upper}")
    return value


def _run_limit(raw: str) -> int:
    return _bounded_int(raw, analyze.MAX_RUNS)


def _max_entries(raw: str) -> int:
    return _bounded_int(raw, MAX_ENTRIES)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.ingest_selection_preview",
        description="Preview which native run directories store ingest would select, without opening a database.",
    )
    parser.add_argument("path", type=Path, help="native run directory or parent of run directories")
    parser.add_argument("--limit", type=_run_limit, default=analyze.MAX_RUNS, help="run limit to apply")
    parser.add_argument("--max-entries", type=_max_entries, default=DEFAULT_MAX_ENTRIES)
    parser.add_argument("--strict", action="store_true", help="exit 1 when no run is selected or runs are omitted")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _skip_reason(child: Path) -> str | None:
    if child.is_symlink():
        return "symlink"
    if not child.is_dir():
        return "not_directory"
    if not (child / "events.jsonl").is_file():
        return "missing_events"
    return None


def _listing(resolved: Path, lister: Lister, max_entries: int) -> list[Path]:
    assert 1 <= max_entries <= MAX_ENTRIES
    entries = list(itertools.islice(lister(resolved), max_entries + 1))
    if len(entries) > max_entries:
        raise ValueError(f"{resolved} has more than {max_entries} entries")
    assert all(entry.parent == resolved for entry in entries)
    return sorted(entries)


def _report(
    resolved: Path, layout: str, limit: int, scanned: int,
    eligible: Sequence[str], skipped: Sequence[Mapping[str, str]],
) -> dict[str, Any]:
    selected = list(eligible[:limit])
    omitted = list(eligible[limit:])
    assert len(selected) + len(omitted) == len(eligible) <= scanned
    return {
        "schema": SCHEMA,
        "target": str(resolved),
        "layout": layout,
        "run_limit": limit,
        "entries_scanned": scanned,
        "eligible_count": len(eligible),
        "selected_count": len(selected),
        "omitted_count": len(omitted),
        "skipped_count": len(skipped),
        "selected": selected,
        "omitted": omitted,
        "skipped": list(skipped),
        "ok": bool(selected) and not omitted,
    }


def preview(
    target: Path, limit: int = analyze.MAX_RUNS, max_entries: int = DEFAULT_MAX_ENTRIES,
    lister: Lister | None = None,
) -> dict[str, Any]:
    assert isinstance(target, Path)
    if not 1 <= limit <= analyze.MAX_RUNS:
        raise ValueError(f"limit must be from 1 to {analyze.MAX_RUNS}")
    resolved = target.resolve()
    if not resolved.exists():
        return _report(resolved, "missing", limit, 0, (), ())
    if (resolved / "events.jsonl").is_file():
        return _report(resolved, "single", limit, 1, (".",), ())
    if not resolved.is_dir():
        return _report(resolved, "not_directory", limit, 0, (), ())
    entries = _listing(resolved, Path.iterdir if lister is None else lister, max_entries)
    eligible: list[str] = []
    skipped: list[dict[str, str]] = []
    for child in entries:
        reason = _skip_reason(child)
        if reason is None:
            eligible.append(child.name)
        else:
            skipped.append({"name": child.name, "reason": reason})
    return _report(resolved, "parent", limit, len(entries), eligible, skipped)


def selected_paths(report: Mapping[str, Any]) -> list[Path]:
    target = Path(report["target"])
    if report["layout"] == "single":
        return [target]
    return [target / name for name in report["selected"]]


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"target={report['target']} layout={report['layout']} run_limit={report['run_limit']} "
        f"entries_scanned={report['entries_scanned']} eligible={report['eligible_count']} "
        f"selected={report['selected_count']} omitted={report['omitted_count']} "
        f"skipped={report['skipped_count']} ok={str(report['ok']).lower()}"
    ]
    lines.extend(f"selected {name}" for name in report["selected"])
    lines.extend(f"omitted {name}" for name in report["omitted"])
    lines.extend(f"skipped {row['name']} {row['reason']}" for row in report["skipped"])
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = preview(args.path, args.limit, args.max_entries)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _make_run(path: Path) -> None:
    path.mkdir(parents=True)
    (path / "events.jsonl").write_text("", encoding="utf-8")


def _build_tree(root: Path, rng: random.Random) -> dict[str, str | None]:
    root.mkdir(parents=True)
    expected: dict[str, str | None] = {}
    kinds = ("run", "run", "run", "empty", "file", "link_run", "link_file", "events_dir")
    for index in range(rng.randint(0, 14)):
        name = f"{rng.choice('abcxyz')}{index:02d}"
        kind = rng.choice(kinds)
        path = root / name
        if kind == "run":
            _make_run(path)
        elif kind == "empty":
            path.mkdir()
        elif kind == "file":
            path.write_text("x", encoding="utf-8")
        elif kind == "events_dir":
            (path / "events.jsonl").mkdir(parents=True)
        else:
            path.symlink_to(root / "a00" if kind == "link_run" else root / "missing")
        expected[name] = {"run": None, "empty": "missing_events", "file": "not_directory",
                          "events_dir": "missing_events"}.get(kind, "symlink")
    assert len(expected) <= 14
    return expected


def _check_seed(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    target = root / f"seed-{seed:03d}"
    expected = _build_tree(target, rng)
    limit = rng.randint(1, 6)
    with patch.object(sqlite3, "connect", side_effect=AssertionError("preview opened a database")):
        report = preview(target, limit)
    eligible = sorted(name for name, reason in expected.items() if reason is None)
    assert report["layout"] == "parent" and report["entries_scanned"] == len(expected)
    assert report["selected"] == eligible[:limit] and report["omitted"] == eligible[limit:]
    assert {row["name"]: row["reason"] for row in report["skipped"]} == {
        name: reason for name, reason in expected.items() if reason is not None
    }
    assert report["ok"] == (0 < len(eligible) <= limit)
    with patch.object(analyze, "MAX_RUNS", limit):
        assert selected_paths(report) == store._discover_native(target)
    shuffled = sorted(target.resolve().iterdir())
    rng.shuffle(shuffled)
    assert canon(preview(target, limit, lister=lambda _: iter(shuffled))) == canon(report)
    assert not list(root.glob("**/*.db"))


def _dst_run_limit(root: Path) -> None:
    target = root / "full"
    target.mkdir()
    total = analyze.MAX_RUNS + 3
    for index in range(total):
        (target / f"run-{index:04d}").mkdir()
        (target / f"run-{index:04d}" / "events.jsonl").write_bytes(b"")
    report = preview(target)
    assert report["selected_count"] == analyze.MAX_RUNS and report["omitted_count"] == 3
    assert report["omitted"] == [f"run-{index:04d}" for index in range(analyze.MAX_RUNS, total)]
    assert selected_paths(report) == store._discover_native(target)
    assert not report["ok"]


def _dst_layouts(root: Path) -> None:
    single = root / "single-run"
    _make_run(single)
    report = preview(single)
    assert report["layout"] == "single" and report["selected"] == ["."] and report["ok"]
    assert selected_paths(report) == store._discover_native(single) == [single.resolve()]
    missing = preview(root / "absent")
    assert missing["layout"] == "missing" and not missing["ok"]
    assert store._discover_native(root / "absent") == selected_paths(missing) == []
    plain = root / "plain.txt"
    plain.write_text("x", encoding="utf-8")
    flat = preview(plain)
    assert flat["layout"] == "not_directory" and flat["entries_scanned"] == 0
    empty = root / "empty-parent"
    empty.mkdir()
    assert preview(empty)["selected_count"] == 0 and not preview(empty)["ok"]


def _failing_lister(after: int) -> Lister:
    def lister(path: Path) -> Iterable[Path]:
        for index, child in enumerate(sorted(path.iterdir())):
            if index >= after:
                raise PermissionError(f"injected listing fault after {after} entries")
            yield child
    return lister


def _dst_faults(root: Path) -> None:
    target = root / "faults"
    for index in range(5):
        _make_run(target / f"r{index}")
    for after in (0, 2):
        try:
            preview(target, lister=_failing_lister(after))
        except PermissionError as exc:
            assert "injected listing fault" in str(exc)
        else:
            raise AssertionError("listing fault must propagate")
    try:
        preview(target, max_entries=4)
    except ValueError as exc:
        assert "more than 4 entries" in str(exc)
    else:
        raise AssertionError("entry bound must reject large listings")
    assert preview(target, max_entries=5)["selected_count"] == 5
    with patch.object(Path, "iterdir", side_effect=PermissionError("injected iterdir fault")):
        code, output, errors = _capture(lambda: main([str(target), "--json"]))
    assert code == 2 and output == "" and "injected iterdir fault" in errors
    for value in ("0", str(analyze.MAX_RUNS + 1), "x"):
        code, output, errors = _capture(lambda value=value: main([str(target), "--limit", value]))
        assert code == 2 and output == "" and "error:" in errors
    code, output, errors = _capture(lambda: main([str(target), "--max-entries", "4"]))
    assert code == 2 and output == "" and "more than 4 entries" in errors


def _dst_cli(root: Path) -> None:
    target = root / "cli"
    for index in range(3):
        _make_run(target / f"r{index}")
    (target / "notes.txt").write_text("x", encoding="utf-8")
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and errors == "" and "--max-entries" in output and "--strict" in output
    out = root / "nested" / "preview.json"
    argv = [str(target), "--json", "--strict", "--limit", "2"]
    code, output, errors = _capture(lambda: main([*argv, "--out", str(out)]))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n" == out.read_text(encoding="utf-8")
    assert report["selected"] == ["r0", "r1"] and report["omitted"] == ["r2"]
    assert report["skipped"] == [{"name": "notes.txt", "reason": "not_directory"}]
    code, output, _ = _capture(lambda: main([arg for arg in argv if arg != "--strict"]))
    assert code == 0 and json.loads(output) == report
    code, output, errors = _capture(lambda: main([str(target), "--strict"]))
    assert code == 0 and errors == "" and output == format_text(preview(target))
    assert "selected r2" in output and "skipped notes.txt not_directory" in output
    code, output, _ = _capture(lambda: main([str(root / "absent"), "--strict"]))
    assert code == 1 and "layout=missing" in output
    args = build_parser().parse_args([str(target)])
    assert args.limit == analyze.MAX_RUNS and args.max_entries == DEFAULT_MAX_ENTRIES
    assert not args.strict and not args.json and args.out is None


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-ingest-preview-", dir=root) as raw:
        workspace = Path(raw)
        for seed in DST_SEEDS:
            _check_seed(workspace, seed)
        _dst_run_limit(workspace)
        _dst_layouts(workspace)
        _dst_faults(workspace)
        _dst_cli(workspace)


if __name__ == "__main__":
    raise SystemExit(main())
