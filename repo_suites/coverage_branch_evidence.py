from __future__ import annotations

import argparse
import io
import json
import os
import random
import re
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from .coverage_file_accounting import MAX_REPORT_FILES, _load_report, _normalize_path
from .rt_common import canon

SCHEMA = 1
MAX_BRANCHES = 10_000
MAX_EXITS = 32
MAX_FILE_ARCS = 1_000_000
MAX_SOURCE_LINES = 1_000_000
STATUSES = ("taken", "untaken", "unlisted", "line_only", "omitted")
BRANCH_KEYS = ("executed_branches", "missing_branches")
Arc = tuple[int, int]
BranchKey = tuple[str, int]
Evidence = tuple[set[int], tuple[set[Arc], set[Arc]] | None]
_NUMBER = "[1-9][0-9]{0,8}"
_SPEC = re.compile(f"(.+):({_NUMBER}):(-?{_NUMBER}(?:,-?{_NUMBER})+)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.coverage_branch_evidence",
        description="Check a coverage.py JSON report for execution evidence of every exit of required branches.",
    )
    parser.add_argument(
        "--coverage-json",
        type=Path,
        default=Path("coverage.json"),
        help="coverage.py JSON report (default: %(default)s)",
    )
    parser.add_argument(
        "--branch",
        nargs="+",
        action="extend",
        required=True,
        metavar="PATH:LINE:EXIT,EXIT",
        help="required branch line and its exits; a negative EXIT is a code-object exit as "
        "coverage.py records it; supply multiple branches or repeat this option",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="base for source paths on the command line and in the report (default: current directory)",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 unless every exit of every required branch is an executed arc",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="also write identical report text to this file, creating parent directories",
    )
    return parser


def _required(specs: Sequence[str], root: str) -> dict[BranchKey, tuple[int, ...]]:
    if not specs:
        raise ValueError("at least one required branch is needed")
    if len(specs) > MAX_BRANCHES:
        raise ValueError(f"more than {MAX_BRANCHES} required branches")
    required: dict[BranchKey, tuple[int, ...]] = {}
    for spec in specs:
        match = _SPEC.fullmatch(spec)
        if match is None:
            raise ValueError(f"branch must be PATH:LINE:EXIT,EXIT with nonzero exits: {spec!r}")
        listed = [int(raw) for raw in match[3].split(",")]
        exits = tuple(sorted(set(listed)))
        if len(exits) != len(listed) or len(exits) > MAX_EXITS:
            raise ValueError(f"branch needs 2 to {MAX_EXITS} distinct exits: {spec!r}")
        key = (_normalize_path(match[1], root), int(match[2]))
        if required.setdefault(key, exits) != exits:
            raise ValueError(f"branch {key[0]}:{key[1]} is required with conflicting exits")
    return required


def _declared_branch_run(document: dict[str, Any]) -> bool | None:
    meta = document.get("meta")
    if meta is None:
        return None
    if not isinstance(meta, dict):
        raise ValueError("coverage JSON meta must be an object")
    declared = meta.get("branch_coverage")
    if declared is not None and type(declared) is not bool:
        raise ValueError("meta.branch_coverage must be a boolean")
    return declared


def _entries(files: dict[str, Any], root: str) -> dict[str, Any]:
    if len(files) > MAX_REPORT_FILES:
        raise ValueError(f"coverage JSON contains more than {MAX_REPORT_FILES} files")
    entries: dict[str, Any] = {}
    for path, entry in files.items():
        key = _normalize_path(path, root)
        if key in entries:
            raise ValueError(f"ambiguous normalized coverage report path: {key}")
        entries[key] = entry
    return entries


def _arcs(entry: dict[str, Any], key: str, path: str) -> set[Arc]:
    raw = entry[key]
    if not isinstance(raw, list) or len(raw) > MAX_FILE_ARCS:
        raise ValueError(f"{key} must be a list of at most {MAX_FILE_ARCS} arcs: {path}")
    arcs: set[Arc] = set()
    for item in raw:
        if not (
            isinstance(item, list)
            and len(item) == 2
            and type(item[0]) is int
            and type(item[1]) is int
            and item[0] > 0
            and item[1] != 0
        ):
            raise ValueError(f"{key} holds an entry that is not a [line, exit] arc: {path}")
        arcs.add((item[0], item[1]))
    return arcs


def _file_evidence(entry: Any, path: str, declared: bool | None) -> Evidence:
    if not isinstance(entry, dict):
        raise ValueError(f"coverage report entry is not an object: {path}")
    lines = entry.get("executed_lines")
    if (
        not isinstance(lines, list)
        or len(lines) > MAX_SOURCE_LINES
        or not all(type(line) is int and line > 0 for line in lines)
    ):
        raise ValueError(f"executed_lines must be a list of positive integers: {path}")
    present = [key for key in BRANCH_KEYS if key in entry]
    if len(present) == 1:
        raise ValueError(f"{present[0]} appears without its counterpart: {path}")
    if declared is not None and declared != bool(present):
        raise ValueError(f"meta.branch_coverage={declared} contradicts the branch data of {path}")
    if not present:
        return set(lines), None
    executed = _arcs(entry, "executed_branches", path)
    missing = _arcs(entry, "missing_branches", path)
    if not executed.isdisjoint(missing):
        raise ValueError(f"an arc is both executed and missing: {path}")
    return set(lines), (executed, missing)


def _branch_row(
    path: str, line: int, exits: tuple[int, ...], evidence: Evidence | None
) -> dict[str, Any]:
    assert line > 0 and 2 <= len(exits) <= MAX_EXITS
    source_executed: bool | None = None
    if evidence is None:
        states = ["omitted"] * len(exits)
    else:
        lines, arcs = evidence
        source_executed = line in lines
        if arcs is None:
            states = ["line_only"] * len(exits)
        else:
            executed, missing = arcs
            states = [
                "taken" if (line, to) in executed else "untaken" if (line, to) in missing else "unlisted"
                for to in exits
            ]
    status = next(name for name in reversed(STATUSES) if name in states)
    assert (status == "taken") == all(state == "taken" for state in states)
    return {
        "path": path,
        "line": line,
        "status": status,
        "source_executed": source_executed,
        "exits": [{"to": to, "status": state} for to, state in zip(exits, states, strict=True)],
    }


def check(coverage_path: Path, specs: Sequence[str], root: Path) -> dict[str, Any]:
    base = os.path.abspath(root)
    required = _required(specs, base)
    document = _load_report(coverage_path)
    if not isinstance(document, dict) or not isinstance(document.get("files"), dict):
        raise ValueError("coverage JSON must contain a files object")
    declared = _declared_branch_run(document)
    entries = _entries(document["files"], base)
    evidence: dict[str, Evidence] = {}
    rows: list[dict[str, Any]] = []
    for (path, line), exits in sorted(required.items()):
        if path in entries and path not in evidence:
            evidence[path] = _file_evidence(entries[path], path, declared)
        rows.append(_branch_row(path, line, exits, evidence.get(path)))
    counts = {name: sum(row["status"] == name for row in rows) for name in STATUSES}
    assert sum(counts.values()) == len(rows) == len(required)
    return {
        "schema": SCHEMA,
        "ok": counts["taken"] == len(rows),
        "branch_coverage": declared,
        "counts": counts,
        "branches": rows,
    }


def _text_report(report: dict[str, Any]) -> str:
    lines = ["Coverage branch evidence"]
    for row in report["branches"]:
        exits = ",".join(f"{item['to']}={item['status']}" for item in row["exits"])
        lines.append(
            f"{row['status']} {row['path']}:{row['line']} "
            f"source_executed={row['source_executed']} exits={exits}"
        )
    lines.append(" ".join(f"{name}={count}" for name, count in report["counts"].items()))
    lines.append(f"branch_coverage={report['branch_coverage']}")
    lines.append(f"ok={report['ok']}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = check(args.coverage_json, args.branch, args.root)
        text = canon(report) + "\n" if args.json else _text_report(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError, RecursionError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


_DST_PATH = "pkg/mod.py"
_DST_LINES = (1, 2, 3, 4, 6, 7, 8, 9, 10)
_DST_ARCS: tuple[Arc, ...] = ((2, 3), (2, 4), (7, 8), (7, 9), (9, 10), (9, -6))
_DST_SPECS = (f"{_DST_PATH}:2:3,4", f"{_DST_PATH}:7:8,9", f"{_DST_PATH}:9:10,-6")


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_document(
    executed: Sequence[Arc] | None,
    missing: Sequence[Arc] = (),
    path: str = _DST_PATH,
    lines: Sequence[int] = _DST_LINES,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"executed_lines": list(lines), "summary": {"covered_lines": len(lines)}}
    if executed is not None:
        entry["executed_branches"] = [list(arc) for arc in executed]
        entry["missing_branches"] = [list(arc) for arc in missing]
    return {"meta": {"format": 3, "branch_coverage": executed is not None}, "files": {path: entry}}


def _dst_write(source: Path, document: Any) -> None:
    source.write_text(canon(document), encoding="utf-8")


def _dst_base(root: Path, source: Path) -> list[str]:
    return ["--root", str(root), "--coverage-json", str(source), "--json", "--branch"]


def _dst_gate(root: Path, source: Path) -> None:
    argv = [*_dst_base(root, source), *_DST_SPECS]
    _dst_write(source, _dst_document(_DST_ARCS))
    code, output, errors = _dst_capture([*argv, "--strict"])
    report = json.loads(output)
    assert code == 0 and not errors and report["ok"] and report["branch_coverage"] is True
    assert report["counts"] == {**dict.fromkeys(STATUSES, 0), "taken": 3}
    assert output == canon(report) + "\n"
    _dst_write(source, _dst_document(_DST_ARCS[:-1], _DST_ARCS[-1:]))
    code, untaken_text, errors = _dst_capture([*argv, "--strict"])
    untaken = json.loads(untaken_text)
    assert code == 1 and not errors and not untaken["ok"]
    assert _dst_capture(argv) == (0, untaken_text, "")
    assert untaken["counts"] == {**dict.fromkeys(STATUSES, 0), "taken": 2, "untaken": 1}
    assert untaken["branches"][2] == {
        "path": _DST_PATH, "line": 9, "status": "untaken", "source_executed": True,
        "exits": [{"to": -6, "status": "untaken"}, {"to": 10, "status": "taken"}],
    }
    _dst_write(source, _dst_document(None))
    code, line_only_text, errors = _dst_capture([*argv, "--strict"])
    line_only = json.loads(line_only_text)
    assert code == 1 and not errors and not line_only["ok"]
    assert line_only["branch_coverage"] is False
    assert line_only["counts"] == {**dict.fromkeys(STATUSES, 0), "line_only": 3}
    for row in line_only["branches"]:
        assert row["status"] == "line_only" and row["source_executed"] is True
        assert {item["status"] for item in row["exits"]} == {"line_only"}
    assert _dst_capture(argv) == (0, line_only_text, "")
    reached = _dst_document(_DST_ARCS[2:], _DST_ARCS[:2], lines=_DST_LINES[3:])
    _dst_write(source, reached)
    report = json.loads(_dst_capture(argv)[1])
    assert report["branches"][0]["status"] == "untaken"
    assert report["branches"][0]["source_executed"] is False
    reached["files"]["unrelated.py"] = 7
    del reached["meta"]
    _dst_write(source, reached)
    assert json.loads(_dst_capture(argv)[1]) == {**report, "branch_coverage": None}


def _dst_cli(root: Path, source: Path) -> None:
    _dst_write(source, _dst_document(_DST_ARCS[:-1], _DST_ARCS[-1:]))
    absolute = str(root / "pkg" / "mod.py")
    specs = [
        "pkg/absent.py:2:3,4", f"{absolute}:9:-6,10", "./pkg/mod.py:2:4,3",
        "pkg/nested/../mod.py:2:3,4", f"{_DST_PATH}:7:8,11", f"{_DST_PATH}:7:11,8",
    ]
    base = [*_dst_base(root, source), *specs]
    out = root / "nested" / "deeper" / "report.json"
    code, output, errors = _dst_capture([*base, "--strict", "--out", str(out)])
    report = json.loads(output)
    assert code == 1 and not errors and out.read_text(encoding="utf-8") == output
    assert [(row["path"], row["line"], row["status"]) for row in report["branches"]] == [
        ("pkg/absent.py", 2, "omitted"), (_DST_PATH, 2, "taken"),
        (_DST_PATH, 7, "unlisted"), (_DST_PATH, 9, "untaken"),
    ]
    assert report["branches"][0]["source_executed"] is None
    assert report["branches"][2]["exits"] == [
        {"to": 8, "status": "taken"}, {"to": 11, "status": "unlisted"},
    ]
    assert report["counts"] == {"taken": 1, "untaken": 1, "unlisted": 1, "line_only": 0, "omitted": 1}
    text_argv = [arg for arg in base if arg != "--json"]
    code, output, errors = _dst_capture(text_argv)
    assert code == 0 and not errors and output.startswith("Coverage branch evidence\n")
    for line in (
        "omitted pkg/absent.py:2 source_executed=None exits=3=omitted,4=omitted",
        f"untaken {_DST_PATH}:9 source_executed=True exits=-6=untaken,10=taken",
        "taken=1 untaken=1 unlisted=1 line_only=0 omitted=1",
        "branch_coverage=True",
        "ok=False",
    ):
        assert f"\n{line}\n" in output
    assert _dst_capture([*text_argv, "--strict", "--out", str(out)]) == (1, output, "")
    assert out.read_text(encoding="utf-8") == output
    code, help_text, errors = _dst_capture(["--help"])
    assert code == 0 and not errors
    for option in ("--coverage-json", "--branch", "--root", "--json", "--strict", "--out"):
        assert option in help_text
    args = build_parser().parse_args(["--branch", "a.py:1:2,3", "--branch", "b.py:4:5,-1"])
    assert args.branch == ["a.py:1:2,3", "b.py:4:5,-1"] and args.out is None
    assert args.coverage_json == Path("coverage.json") and not args.strict and not args.json


def _dst_errors(root: Path, source: Path) -> None:
    base = _dst_base(root, source)
    _dst_write(source, _dst_document(_DST_ARCS))
    many = ",".join(str(number) for number in range(1, MAX_EXITS + 2))
    invalid_specs = [
        [], ["pkg/mod.py"], ["pkg/mod.py:2"], ["pkg/mod.py:2:3"], ["pkg/mod.py:0:3,4"],
        ["pkg/mod.py:2:3,3"], ["pkg/mod.py:2:3,4,3"], ["pkg/mod.py:2:0,3"], ["pkg/mod.py:x:3,4"],
        ["pkg/mod.py:2:3,4,"], [":2:3,4"], ["pkg/mod.py:2:+3,4"], ["pkg/mod.py:02:3,4"],
        ["pkg/mod.py:-2:3,4"], ["pkg/mod.py:2:3,1234567890"], [f"pkg/mod.py:2:{many}"],
        ["pkg/mod.py:2:3,4", "./pkg/mod.py:2:3,5"],
    ]
    for specs in invalid_specs:
        code, output, errors = _dst_capture([*base, *specs])
        assert code == 2 and not output and "error:" in errors, specs
    argv = [*base, *_DST_SPECS]
    for raw in ("{", "[]", '{"files":[]}', '{"files":{"a.py":{},"a.py":{}}}', '{"meta":[],"files":{}}',
                '{"meta":{"branch_coverage":"yes"},"files":{}}', '{"meta":{"branch_coverage":1},"files":{}}'):
        source.write_text(raw, encoding="utf-8")
        code, output, errors = _dst_capture(argv)
        assert code == 2 and not output and "error:" in errors, raw
    good = [[2, 3], [2, 4]]
    invalid_entries: list[Any] = [
        7, {}, {"executed_lines": [0]}, {"executed_lines": [True]}, {"executed_lines": "2"},
        {"executed_lines": [2], "executed_branches": good},
        {"executed_lines": [2], "missing_branches": []},
        {"executed_lines": [2], "executed_branches": good, "missing_branches": [[2, 4]]},
        {"executed_lines": [2], "executed_branches": {}, "missing_branches": []},
        *(
            {"executed_lines": [2], "executed_branches": [*good, arc], "missing_branches": []}
            for arc in ([1], [1, 2, 3], [1, True], [0, 2], [2, 0], ["2", 3], [-2, 3], [2.0, 3], "23", None)
        ),
    ]
    for entry in invalid_entries:
        _dst_write(source, {"files": {_DST_PATH: entry, "./pkg/other.py": {}}})
        code, output, errors = _dst_capture(argv)
        assert code == 2 and not output and "error:" in errors, entry
    for document in (_dst_document(_DST_ARCS), _dst_document(None)):
        document["meta"]["branch_coverage"] = not document["meta"]["branch_coverage"]
        _dst_write(source, document)
        code, output, errors = _dst_capture(argv)
        assert code == 2 and not output and "contradicts" in errors
    twice = _dst_document(_DST_ARCS)
    twice["files"]["./" + _DST_PATH] = twice["files"][_DST_PATH]
    _dst_write(source, twice)
    code, output, errors = _dst_capture(argv)
    assert code == 2 and not output and "ambiguous" in errors


def _dst_faults(root: Path, source: Path) -> None:
    rng = random.Random(0x5EED)
    raw = canon(_dst_document(_DST_ARCS)).encode("utf-8")
    out = root / "fault" / "report.json"
    argv = [*_dst_base(root, source), *_DST_SPECS, "--strict"]
    for _ in range(12):
        source.write_bytes(raw[: rng.randrange(len(raw))])
        code, output, errors = _dst_capture([*argv, "--out", str(out)])
        assert code == 2 and not output and "error:" in errors and not out.exists()
    source.write_bytes(raw + b"\xff")
    assert _dst_capture(argv)[0] == 2
    source.write_bytes(raw)
    assert _dst_capture(argv)[0] == 0
    for unreadable in (root, root / "absent.json"):
        swapped = [str(unreadable) if arg == str(source) else arg for arg in argv]
        code, output, errors = _dst_capture(swapped)
        assert code == 2 and not output and "error:" in errors
    blocker = root / "blocker"
    blocker.write_text("", encoding="utf-8")
    code, output, errors = _dst_capture([*argv, "--out", str(blocker / "report.json")])
    assert code == 2 and not output and "error:" in errors
    assert blocker.read_text(encoding="utf-8") == ""


def _dst_mutations(root: Path, source: Path) -> None:
    rng = random.Random(0xB4A7C)
    base = _dst_base(root, source)
    for _ in range(24):
        mode = rng.choice(("branch", "branch", "branch", "line_only", "omitted"))
        executed: list[Arc] = []
        missing: list[Arc] = []
        specs: list[str] = []
        expected: dict[int, str] = {}
        for line in rng.sample(range(1, 200), rng.randrange(1, 7)):
            exits = (rng.randrange(-50, 0), rng.randrange(200, 400))
            states = [rng.choice(("taken", "taken", "untaken", "unlisted")) for _ in exits]
            executed.extend((line, to) for to, state in zip(exits, states, strict=True) if state == "taken")
            missing.extend((line, to) for to, state in zip(exits, states, strict=True) if state == "untaken")
            first_exit = rng.randrange(2)
            specs.append(f"m.py:{line}:{exits[first_exit]},{exits[1 - first_exit]}")
            worst = next(name for name in ("unlisted", "untaken", "taken") if name in states)
            expected[line] = worst if mode == "branch" else mode
        rng.shuffle(executed)
        rng.shuffle(missing)
        document = _dst_document(
            None if mode == "line_only" else executed, missing,
            path="other.py" if mode == "omitted" else "m.py", lines=sorted(expected),
        )
        _dst_write(source, document)
        first = _dst_capture([*base, *specs, "--strict"])
        rng.shuffle(specs)
        assert _dst_capture([*base, *specs, "--strict"]) == first
        report = json.loads(first[1])
        assert {row["line"]: row["status"] for row in report["branches"]} == expected
        assert [row["line"] for row in report["branches"]] == sorted(expected)
        accepted = all(state == "taken" for state in expected.values())
        assert first[0] == int(not accepted) and report["ok"] is accepted and not first[2]
        assert sum(report["counts"].values()) == len(expected)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        fixture = Path(raw)
        source = fixture / "coverage.json"
        _dst_gate(fixture, source)
        _dst_cli(fixture, source)
        _dst_errors(fixture, source)
        _dst_faults(fixture, source)
        _dst_mutations(fixture, source)


if __name__ == "__main__":
    raise SystemExit(main())
