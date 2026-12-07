from __future__ import annotations

import argparse
import io
import json
import os
import random
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import patch

_MAX_RECORD_BYTES = 8 * 1024 * 1024
_MAX_FILE_BYTES = 64 * 1024 * 1024
_MAX_DEPTH = 256


class _Object:
    __slots__ = ("pairs",)

    def __init__(self, pairs: list[tuple[str, Any]]) -> None:
        self.pairs = pairs


def _ignore_number(value: str) -> None:
    return None


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


_DECODER = json.JSONDecoder(
    object_pairs_hook=_Object,
    parse_int=_ignore_number,
    parse_float=_ignore_number,
    parse_constant=_reject_constant,
)


def _pointer(path: list[str | int]) -> str:
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in path)


def _error(name: str, message: str, line: int | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {"kind": "error", "file": name, "error": message}
    if line is not None:
        row["line"] = line
    return row


def _object_duplicates(
    node: _Object, path: list[str | int], name: str, line: int | None
) -> Iterator[dict[str, Any]]:
    if len(node.pairs) < 2:
        return
    counts: dict[str, int] = {}
    for key, _ in node.pairs:
        counts[key] = counts.get(key, 0) + 1
    pointer = None
    for key, count in counts.items():
        if count < 2:
            continue
        if pointer is None:
            pointer = _pointer(path)
        row: dict[str, Any] = {
            "kind": "duplicate",
            "file": name,
            "object_path": pointer,
            "key": key,
            "occurrences": count,
        }
        if line is not None:
            row["line"] = line
        yield row


def _scan_tree(root: Any, name: str, line: int | None) -> Iterator[dict[str, Any]]:
    frames: list[Iterator[tuple[str | int, Any]]] = [iter((("", root),))]
    path: list[str | int] = []
    while frames:
        child = next(frames[-1], None)
        if child is None:
            frames.pop()
            if path:
                path.pop()
            continue
        key, node = child
        if not isinstance(node, (_Object, list)):
            continue
        if len(frames) > _MAX_DEPTH:
            yield _error(name, f"JSON nesting exceeds {_MAX_DEPTH} levels", line)
            return
        if len(frames) > 1:
            path.append(key)
        if isinstance(node, _Object):
            yield from _object_duplicates(node, path, name, line)
            frames.append(iter(node.pairs))
        else:
            frames.append(enumerate(node))
        assert len(frames) <= _MAX_DEPTH + 1


def _scan_record(raw: bytes, name: str, line: int | None = None) -> Iterator[dict[str, Any]]:
    try:
        root = _DECODER.decode(raw.decode("utf-8"))
    except ValueError as exc:
        yield _error(name, str(exc), line)
        return
    except RecursionError:
        yield _error(name, "JSON parser nesting limit exceeded", line)
        return
    yield from _scan_tree(root, name, line)


def _scan_jsonl(source: BinaryIO, name: str) -> Iterator[dict[str, Any]]:
    total = 0
    for line in range(1, _MAX_FILE_BYTES + 2):
        raw = source.readline(min(_MAX_RECORD_BYTES, _MAX_FILE_BYTES - total) + 1)
        if not raw:
            return
        total += len(raw)
        if total > _MAX_FILE_BYTES:
            yield _error(name, f"file exceeds {_MAX_FILE_BYTES}-byte limit", line)
            return
        if len(raw) > _MAX_RECORD_BYTES:
            yield _error(name, f"record exceeds {_MAX_RECORD_BYTES}-byte limit", line)
            return
        if raw.isspace() and b"\v" not in raw and b"\f" not in raw:
            continue
        yield from _scan_record(raw, name, line)


def _scan_file(path: Path, name: str) -> Iterator[dict[str, Any]]:
    jsonl = path.suffix.lower() == ".jsonl"
    limit = _MAX_FILE_BYTES if jsonl else _MAX_RECORD_BYTES
    try:
        with path.open("rb") as source:
            if os.fstat(source.fileno()).st_size > limit:
                yield _error(name, f"file exceeds {limit}-byte limit")
            elif jsonl:
                yield from _scan_jsonl(source, name)
            else:
                raw = source.read(limit + 1)
                if len(raw) > limit:
                    yield _error(name, f"file exceeds {limit}-byte limit")
                else:
                    yield from _scan_record(raw, name)
    except OSError as exc:
        yield _error(name, exc.strerror or str(exc))


MAX_DIRECTORY_ENTRIES = 100_000
MAX_FILES = 8192
MAX_FINDINGS = 50_000
MAX_REPORT_CHARS = 4 << 20
ARTIFACT_SUFFIXES = (".json", ".jsonl")


def _artifact_files(root: Path) -> tuple[Path, list[Path]]:
    if root.is_symlink():
        raise ValueError(f"input must not be a symbolic link: {root}")
    if root.is_file() and root.suffix.lower() in ARTIFACT_SUFFIXES:
        return root.parent, [root]
    if not root.is_dir():
        raise ValueError(f"expected a directory, .json file, or .jsonl file: {root}")
    files: list[Path] = []
    directories = [root]
    visited = 0
    while directories:
        with os.scandir(directories.pop()) as entries:
            for entry in entries:
                visited += 1
                if visited > MAX_DIRECTORY_ENTRIES:
                    raise ValueError(f"input exceeds {MAX_DIRECTORY_ENTRIES} directory entries")
                if entry.is_dir(follow_symlinks=False):
                    directories.append(Path(entry.path))
                elif entry.name.lower().endswith(ARTIFACT_SUFFIXES) and entry.is_file(follow_symlinks=False):
                    if len(files) == MAX_FILES:
                        raise ValueError(f"input exceeds {MAX_FILES} artifacts")
                    files.append(Path(entry.path))
    if not files:
        raise ValueError(f"no .json or .jsonl artifacts found in {root}")
    return root, sorted(files, key=Path.as_posix)


def build_report(path: Path) -> dict[str, Any]:
    assert isinstance(path, Path)
    base, files = _artifact_files(path)
    findings: list[dict[str, Any]] = []
    errors = 0
    chars = 0
    for artifact in files:
        for row in _scan_file(artifact, artifact.relative_to(base).as_posix()):
            chars += sum(len(value) for value in row.values() if isinstance(value, str))
            if len(findings) == MAX_FINDINGS or chars > MAX_REPORT_CHARS:
                raise ValueError("report exceeds size limit; scan a smaller input")
            findings.append(row)
            errors += int(row["kind"] == "error")
    return {
        "ok": not findings,
        "files_checked": len(files),
        "duplicate_count": len(findings) - errors,
        "error_count": errors,
        "findings": findings,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.json_duplicate_members",
        description=(
            "Report keys repeated in the same JSON object. "
            "Object paths are JSON Pointers; the root is the empty string."
        ),
    )
    parser.add_argument("path", type=Path, help="a .json or .jsonl artifact, or a run directory to scan recursively")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable JSON report")
    parser.add_argument("--strict", action="store_true", help="exit 1 for duplicate members or unreadable or invalid artifacts")
    parser.add_argument("--out", type=Path, help="write the report to this file outside the input instead of stdout")
    return parser


def _text_report(report: dict[str, Any]) -> str:
    lines = [
        f"files_checked={report['files_checked']} duplicate_count={report['duplicate_count']} "
        f"error_count={report['error_count']}"
    ]
    for row in report["findings"]:
        file = json.dumps(row["file"])
        location = f"{file}:{row['line']}" if "line" in row else file
        if row["kind"] == "error":
            lines.append(f"{location}: error={json.dumps(row['error'])}")
        else:
            lines.append(
                f"{location}: object_path={json.dumps(row['object_path'])} "
                f"key={json.dumps(row['key'])} occurrences={row['occurrences']}"
            )
    return "\n".join(lines)


def _write_report(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"--out must name a regular file: {path}")
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        temporary = Path(staging) / "report"
        with temporary.open("x", encoding="utf-8") as output:
            print(text, file=output)
        temporary.replace(path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None and args.out.resolve().is_relative_to(args.path.resolve()):
            raise ValueError("--out must be outside the input file or directory")
        report = build_report(args.path)
        text = json.dumps(report, sort_keys=True, separators=(",", ":")) if args.json else _text_report(report)
        if args.out is None:
            print(text)
        else:
            _write_report(args.out, text)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_capture(argv: tuple[str, ...]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_duplicate(file: str, pointer: str, key: str, count: int, line: int | None = None) -> dict[str, Any]:
    row = {"kind": "duplicate", "file": file, "object_path": pointer, "key": key, "occurrences": count}
    if line is not None:
        row["line"] = line
    return row


def _dst_assert_report(
    report: dict[str, Any], files: int, duplicates: list[dict[str, Any]], errors: list[dict[str, Any]]
) -> None:
    assert report["ok"] is (not duplicates and not errors)
    assert report["files_checked"] == files
    assert report["duplicate_count"] == len(duplicates)
    assert report["error_count"] == len(errors)
    actual_duplicates = []
    actual_errors = []
    for row in report["findings"]:
        if row["kind"] == "duplicate":
            actual_duplicates.append(row)
        else:
            assert row["kind"] == "error" and isinstance(row["error"], str) and row["error"].strip()
            actual_errors.append({key: value for key, value in row.items() if key != "error"})
    def ordered(rows: list[dict[str, Any]]) -> list[str]:
        return sorted(json.dumps(row, sort_keys=True) for row in rows)

    assert ordered(actual_duplicates) == ordered(duplicates)
    assert ordered(actual_errors) == ordered(errors)


def _dst_fixtures(root: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    root.mkdir()
    nested = root / "nested"
    nested.mkdir()
    (root / "a.json").write_text(
        r'{"":{"direct":0,"direct":1,"~/":{"n":0,"n":1}},"":"second",'
        r'"dup":{"x":0,"x":1},"dup":{"x":2,"x":3,"x":4},"escaped":0,"\u0065scaped":1,'
        r'"left":{"scope":0},"right":{"scope":1},"array":[{"scope":2},{"scope":3},{"scope":4,"scope":5}]}',
        encoding="utf-8",
    )
    (root / "b-invalid.json").write_text('{"lost":0,"lost":1,', encoding="utf-8")
    (nested / "c.jsonl").write_text(
        '{"scope":0}\n{"broken":1,"broken":2,\n{"scope":1,"scope":2,"items":[{"id":0,"id":1}]}\n{"scope":3}\n',
        encoding="utf-8",
    )
    (nested / "z-clean.json").write_text('{"scope":4}', encoding="utf-8")
    (root / "ignored.txt").write_text('{"ignore":1,"ignore":2}', encoding="utf-8")
    (root / "link.json").symlink_to("a.json")
    (root / "dir-link").symlink_to("nested", target_is_directory=True)
    duplicates = [
        _dst_duplicate("a.json", "", "", 2),
        _dst_duplicate("a.json", "/", "direct", 2),
        _dst_duplicate("a.json", "//~0~1", "n", 2),
        _dst_duplicate("a.json", "", "dup", 2),
        _dst_duplicate("a.json", "/dup", "x", 2),
        _dst_duplicate("a.json", "/dup", "x", 3),
        _dst_duplicate("a.json", "", "escaped", 2),
        _dst_duplicate("a.json", "/array/2", "scope", 2),
        _dst_duplicate("nested/c.jsonl", "", "scope", 2, 3),
        _dst_duplicate("nested/c.jsonl", "/items/0", "id", 2, 3),
    ]
    errors = [
        {"kind": "error", "file": "b-invalid.json"},
        {"kind": "error", "file": "nested/c.jsonl", "line": 2},
    ]
    return duplicates, errors


def _dst_cli(root: Path, inputs: Path, duplicates: list[dict[str, Any]], errors: list[dict[str, Any]]) -> None:
    argv = (str(inputs),)
    code, output, stderr = _dst_capture((*argv, "--json"))
    assert code == 0 and stderr == ""
    report = json.loads(output)
    _dst_assert_report(report, 4, duplicates, errors)
    assert _dst_capture((*argv, "--json")) == (0, output, "")
    assert _dst_capture((*argv, "--json", "--strict")) == (1, output, "")
    code, text, stderr = _dst_capture(argv)
    assert code == 0 and stderr == ""
    assert any("a.json" in line and "/dup" in line and "x" in line for line in text.splitlines())
    assert any("nested/c.jsonl" in line and "3" in line and "scope" in line for line in text.splitlines())
    assert "b-invalid.json" in text
    assert any("nested/c.jsonl" in line and "2" in line and "object_path=" not in line
               for line in text.splitlines())
    out = root / "report.json"
    assert _dst_capture((*argv, "--json", "--strict", "--out", str(out))) == (1, "", "")
    assert json.loads(out.read_text(encoding="utf-8")) == report
    code, output, stderr = _dst_capture((str(inputs / "nested" / "z-clean.json"), "--json", "--strict"))
    assert code == 0 and stderr == ""
    _dst_assert_report(json.loads(output), 1, [], [])
    code, text, stderr = _dst_capture(("--help",))
    assert code == 0 and stderr == "" and all(flag in text for flag in ("--json", "--strict", "--out"))
    for invalid in ((), (str(root / "missing"),), (str(inputs / "ignored.txt"),)):
        code, text, stderr = _dst_capture(invalid)
        assert code == 2 and not text and "error:" in stderr
    protected = inputs / "a.json"
    original = protected.read_bytes()
    for invalid in ((*argv, "--out", str(inputs / "report.json")),
                    (str(protected), "--out", str(protected))):
        code, text, stderr = _dst_capture(invalid)
        assert code == 2 and not text and "error:" in stderr
    assert protected.read_bytes() == original


def _dst_single_files(inputs: Path, duplicates: list[dict[str, Any]], errors: list[dict[str, Any]]) -> None:
    for name in ("a.json", "nested/c.jsonl"):
        path = inputs / name
        expected = [{**row, "file": path.name} for row in duplicates if row["file"] == name]
        expected_errors = [{**row, "file": path.name} for row in errors if row["file"] == name]
        code, output, stderr = _dst_capture((str(path), "--json", "--strict"))
        assert code == 1 and stderr == ""
        _dst_assert_report(json.loads(output), 1, expected, expected_errors)


def _dst_seeded_mutations(root: Path) -> None:
    rng = random.Random(731729)
    path = root / "mutation.json"
    keys = ("alpha", "", "a/~b", "shared", "雪")
    objects = []
    expected = []
    for index in range(32):
        pairs = [(key, rng.randrange(100)) for key in keys]
        for key in keys:
            extra_count = rng.randrange(4)
            pairs.extend((key, rng.randrange(100)) for _ in range(extra_count))
            if extra_count:
                expected.append(_dst_duplicate(path.name, f"/{index}", key, 1 + extra_count))
        rng.shuffle(pairs)
        objects.append("{" + ",".join(f"{json.dumps(key, ensure_ascii=rng.choice((True, False)))}:{value}"
                                      for key, value in pairs) + "}")
    path.write_text("[" + ",".join(objects) + "]", encoding="utf-8")
    code, output, stderr = _dst_capture((str(path), "--json", "--strict"))
    assert code == 1 and stderr == ""
    _dst_assert_report(json.loads(output), 1, expected, [])
    assert _dst_capture((str(path), "--json", "--strict")) == (1, output, "")


def _dst_faults(root: Path) -> None:
    path = root / "events.JSONL"
    depth = _MAX_DEPTH + 1
    path.write_bytes(b"\n" + b"[" * depth + b"]" * depth + b'\n\xff\nNaN\n{"ok":1,"ok":2}\n')
    expected = [_dst_duplicate(path.name, "", "ok", 2, 5)]
    errors = [{"kind": "error", "file": path.name, "line": line} for line in (2, 3, 4)]
    _dst_assert_report(build_report(path), 1, expected, errors)
    with patch.object(Path, "open", side_effect=PermissionError("read denied")):
        code, output, stderr = _dst_capture((str(path), "--json", "--strict"))
    assert code == 1 and not stderr
    _dst_assert_report(json.loads(output), 1, [], [{"kind": "error", "file": path.name}])


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        fixture = Path(raw)
        inputs = fixture / "inputs"
        duplicates, errors = _dst_fixtures(inputs)
        _dst_cli(fixture, inputs, duplicates, errors)
        _dst_single_files(inputs, duplicates, errors)
        _dst_seeded_mutations(fixture)
        _dst_faults(fixture)


if __name__ == "__main__":
    raise SystemExit(main())
