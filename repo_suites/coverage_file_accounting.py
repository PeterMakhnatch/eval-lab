from __future__ import annotations

import argparse
import io
import json
import os
import random
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from .rt_common import canon

MAX_COVERAGE_BYTES = 64 << 20
MAX_REPORT_FILES = 100_000
MAX_REQUIRED_FILES = 10_000


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.coverage_file_accounting",
        description="Classify required files by statement coverage in a coverage.py JSON report.",
    )
    parser.add_argument(
        "--coverage-json",
        type=Path,
        default=Path("coverage.json"),
        help="coverage.py JSON report (default: %(default)s)",
    )
    parser.add_argument(
        "--required",
        nargs="+",
        action="extend",
        required=True,
        metavar="PATH",
        help="required source path; supply multiple paths or repeat this option",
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
        help="exit 1 when a required file has zero coverage or is omitted",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="also write identical report text to this file, creating parent directories",
    )
    return parser


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def _load_report(path: Path) -> Any:
    with path.open("rb") as stream:
        raw = stream.read(MAX_COVERAGE_BYTES + 1)
    if len(raw) > MAX_COVERAGE_BYTES:
        raise ValueError(f"coverage JSON exceeds {MAX_COVERAGE_BYTES} bytes: {path}")
    return json.loads(raw, object_pairs_hook=_json_object)


def _normalize_path(value: str, root: str) -> str:
    if not value or "\x00" in value:
        raise ValueError(f"invalid source path: {value!r}")
    return os.path.relpath(os.path.join(root, value), root)


def _covered_lines(entry: Any, path: str) -> int:
    if not isinstance(entry, dict):
        raise ValueError(f"coverage report entry is not an object: {path}")
    summary = entry.get("summary")
    if not isinstance(summary, dict):
        raise ValueError(f"coverage report entry has no summary object: {path}")
    covered = summary.get("covered_lines")
    if type(covered) is not int or covered < 0:
        raise ValueError(f"summary.covered_lines must be a nonnegative integer: {path}")
    return covered


def account(
    coverage_path: Path, required_paths: Sequence[str], root: Path
) -> dict[str, Any]:
    if not required_paths:
        raise ValueError("at least one required path is needed")
    if len(required_paths) > MAX_REQUIRED_FILES:
        raise ValueError(f"more than {MAX_REQUIRED_FILES} required paths")
    normalized_root = os.path.abspath(root)
    required = {_normalize_path(path, normalized_root) for path in required_paths}
    document = _load_report(coverage_path)
    if not isinstance(document, dict) or not isinstance(document.get("files"), dict):
        raise ValueError("coverage JSON must contain a files object")
    files = document["files"]
    if len(files) > MAX_REPORT_FILES:
        raise ValueError(f"coverage JSON contains more than {MAX_REPORT_FILES} files")
    entries: dict[str, Any] = {}
    for path, entry in files.items():
        key = _normalize_path(path, normalized_root)
        if key in entries:
            raise ValueError(f"ambiguous normalized coverage report path: {key}")
        entries[key] = entry
    covered: list[str] = []
    zero_covered: list[str] = []
    omitted: list[str] = []
    for path in sorted(required):
        if path not in entries:
            omitted.append(path)
        elif _covered_lines(entries[path], path) > 0:
            covered.append(path)
        else:
            zero_covered.append(path)
    assert len(covered) + len(zero_covered) + len(omitted) == len(required)
    return {
        "schema": 1,
        "ok": not zero_covered and not omitted,
        "covered": covered,
        "zero_covered": zero_covered,
        "omitted": omitted,
    }


def _text_report(report: dict[str, Any]) -> str:
    lines = ["Coverage file accounting"]
    for classification in ("covered", "zero_covered", "omitted"):
        lines.append(f"{classification}:")
        lines.extend(f"  {path}" for path in report[classification])
    lines.append(f"ok={report['ok']}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = account(args.coverage_json, args.required, args.root)
        text = canon(report) + "\n" if args.json else _text_report(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError, RecursionError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_cli(root: Path, source: Path) -> None:
    files = {
        "unrelated.py": {"summary": {"covered_lines": 0}},
        "elsewhere/missing.py": {"summary": {"covered_lines": 8}},
        "pkg/zero.py": {"summary": {"covered_lines": 0}, "executed_lines": [1]},
        str(root / "pkg" / "covered.py"): {"summary": {"covered_lines": 3}},
        "pkg/empty.py": {"summary": {"covered_lines": 0, "num_statements": 0, "percent_covered": 100}},
    }
    source.write_text(canon({"files": files}), encoding="utf-8")
    base = ["--root", str(root), "--coverage-json", str(source), "--required", "pkg/covered.py"]
    required = ["--required", "./pkg/covered.py", "pkg/nested/../covered.py",
                "pkg/zero.py", "pkg/empty.py", "missing.py"]
    buckets = {
        "covered": ["pkg/covered.py"],
        "zero_covered": ["pkg/empty.py", "pkg/zero.py"],
        "omitted": ["missing.py"],
    }
    full = [*base, *required, "--json"]
    text = canon({"schema": 1, "ok": False, **buckets}) + "\n"
    out = root / "nested" / "report.json"
    assert _dst_capture(full) == (0, text, "")
    assert _dst_capture([*full, "--strict", "--out", str(out)]) == (1, text, "")
    assert out.read_text(encoding="utf-8") == text
    for path, code in (("pkg/covered.py", 0), ("pkg/zero.py", 1), ("missing.py", 1)):
        assert _dst_capture([*base, path, "--strict"])[0] == code
    code, output, errors = _dst_capture([*base, *required])
    assert code == 0 and not errors
    for bucket, paths in buckets.items():
        assert f"{bucket}:\n" + "\n".join(f"  {path}" for path in paths) in output
    assert "unrelated.py" not in output and "elsewhere/missing.py" not in output


def _dst_errors(root: Path, source: Path) -> None:
    code, help_text, errors = _dst_capture(["--help"])
    assert code == 0 and not errors
    for option in ("--coverage-json", "--required", "--root", "--json", "--strict", "--out"):
        assert option in help_text
    base = ["--root", str(root), "--coverage-json", str(source)]
    argv = [*base, "--required", "a.py", "--json"]
    for invalid in (base, [*argv, "--coverage-json", str(root / "absent.json")]):
        code, output, errors = _dst_capture(invalid)
        assert code == 2 and not output and "error:" in errors
    for raw in ("{", "[]", '{"files":[]}', '{"files":{"a.py":{},"a.py":{}}}'):
        source.write_text(raw, encoding="utf-8")
        code, output, errors = _dst_capture(argv)
        assert code == 2 and not output and "error:" in errors
    invalid_files = [
        {"a.py": {}}, {"a.py": {"summary": {}}},
        {"a.py": {"summary": {"covered_lines": 1}}, "./a.py": {"summary": {"covered_lines": 2}}},
        *({"a.py": {"summary": {"covered_lines": v}}} for v in (True, -1, 1.0, "1")),
    ]
    for files in invalid_files:
        source.write_text(canon({"files": files}), encoding="utf-8")
        code, output, errors = _dst_capture(argv)
        assert code == 2 and not output and "error:" in errors


def _dst_mutations(root: Path, source: Path) -> None:
    rng = random.Random(0xC0FFEE)
    paths = ["z.py", "a.py", "m.py", "b.py", "q.py"]
    argv = ["--coverage-json", str(source), "--root", str(root), "--required", *paths, "--json"]
    for _ in range(12):
        rng.shuffle(paths)
        covered, zero, omitted = paths[:2], paths[2:4], paths[4:]
        files = {path: {"summary": {"covered_lines": rng.randrange(1, 20)}} for path in covered}
        files.update({path: {"summary": {"covered_lines": 0}} for path in zero})
        source.write_text(canon({"files": files}), encoding="utf-8")
        expected = {"schema": 1, "ok": False, "covered": sorted(covered),
                    "zero_covered": sorted(zero), "omitted": omitted}
        assert _dst_capture(argv) == (0, canon(expected) + "\n", "")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        fixture = Path(raw)
        source = fixture / "coverage.json"
        _dst_cli(fixture, source)
        _dst_errors(fixture, source)
        _dst_mutations(fixture, source)


if __name__ == "__main__":
    raise SystemExit(main())
