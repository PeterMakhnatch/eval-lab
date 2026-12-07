from __future__ import annotations

import argparse
import io
import json
import math
import os
import random
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA, SCORING_TYPE = 1, "float64"
SCORE_KEYS, CONTAINERS = frozenset({"reward", "score"}), frozenset({"rewards", "scores"})
EXPLICIT = frozenset({"NaN", "Infinity", "-Infinity"})
RESULTS = frozenset({"NaN", "Infinity", "-Infinity", "unrepresentable"})
ARTIFACT_SUFFIXES = (".json", ".jsonl")
MAX_FILE_BYTES, MAX_FILES, MAX_FINDINGS, MAX_SCORES = 8 << 20, 4096, 10_000, 50_000
MAX_DEPTH, MAX_NODES, MAX_LINES, MAX_DIRECTORY_ENTRIES = 64, 100_000, 100_000, 100_000
MAX_FIELDS, MAX_FIELD_CHARS, MAX_TOKEN_CHARS, MAX_POINTER = 64, 128, 128, 8192
_Frame = tuple[Any, tuple[str | int, ...], str | None, str]


class _Number(str):
    __slots__ = ()


class _Constant(str):
    __slots__ = ()


class _Pairs:
    __slots__ = ("pairs",)

    def __init__(self, pairs: list[tuple[str, Any]]) -> None:
        if len(pairs) > MAX_NODES:
            raise ValueError(f"JSON object exceeds {MAX_NODES} members")
        self.pairs = pairs


def _field_name(raw: str) -> str:
    if not raw or len(raw) > MAX_FIELD_CHARS or any(char.isspace() for char in raw):
        raise argparse.ArgumentTypeError("expected a score field name without whitespace")
    return raw


def _fields(raw: Sequence[str]) -> frozenset[str]:
    if isinstance(raw, str) or len(raw) > MAX_FIELDS:
        raise ValueError(f"expected at most {MAX_FIELDS} score fields")
    names = frozenset(raw)
    for name in names:
        if not isinstance(name, str) or not name or len(name) > MAX_FIELD_CHARS:
            raise ValueError("score field name is empty or too long")
        if any(char.isspace() for char in name):
            raise ValueError("score field name must not contain whitespace")
    return names


def _classify(token: Any) -> tuple[str, str, float | None]:
    if type(token) is _Constant:
        if token not in EXPLICIT:
            raise ValueError(f"unexpected JSON constant: {token}")
        return "explicit_token", str(token), None
    if type(token) is not _Number:
        raise ValueError("score token is not a JSON number")
    try:
        value = float(token)
    except OverflowError:
        return "overflow", "unrepresentable", None
    if math.isnan(value):
        raise ValueError("JSON number converted to NaN")
    if math.isinf(value):
        return "overflow", "-Infinity" if value < 0 else "Infinity", None
    assert math.isfinite(value)
    return "finite", "finite", value


def _pointer(path: Sequence[str | int]) -> str:
    assert len(path) <= MAX_DEPTH
    parts: list[str] = []
    size = 0
    for part in path:
        text = str(part).replace("~", "~0").replace("/", "~1")
        size += len(text) + 1
        if size > MAX_POINTER:
            raise ValueError(f"JSON pointer exceeds {MAX_POINTER} characters")
        parts.append("/" + text)
    return "".join(parts)


def _push_array(stack: list[_Frame], items: list[Any], path: tuple[str | int, ...], field: str | None, mode: str) -> None:
    assert len(items) <= MAX_NODES
    score_elements = mode in ("score", "container")
    for index in range(len(items) - 1, -1, -1):
        item = items[index]
        child = (*path, index)
        if score_elements and not isinstance(item, _Pairs):
            stack.append((item, child, field, "score"))
        else:
            stack.append((item, child, None, "walk"))


def _push_object(
    stack: list[_Frame], pairs: list[tuple[str, Any]], path: tuple[str | int, ...], mode: str, fields: frozenset[str]
) -> None:
    assert len(pairs) <= MAX_NODES
    for index in range(len(pairs) - 1, -1, -1):
        key, child = pairs[index]
        child_path = (*path, key)
        if mode == "container":
            stack.append((child, child_path, key, "score"))
        elif key in CONTAINERS:
            stack.append((child, child_path, key, "container"))
        elif key in fields or key in SCORE_KEYS:
            stack.append((child, child_path, key, "score"))
        else:
            stack.append((child, child_path, None, "walk"))


def _walk(root: Any, fields: frozenset[str]) -> list[tuple[str, str, Any]]:
    located: list[tuple[str, str, Any]] = []
    root_score = type(root) in (_Number, _Constant) or isinstance(root, list)
    stack: list[_Frame] = [(root, (), "value" if root_score else None, "score" if root_score else "walk")]
    nodes = 0
    while stack:
        value, path, field, mode = stack.pop()
        nodes += 1
        if nodes > MAX_NODES or len(stack) > MAX_NODES:
            raise ValueError(f"JSON document exceeds {MAX_NODES} values or {MAX_DEPTH} levels")
        if len(path) > MAX_DEPTH:
            raise ValueError(f"JSON document exceeds {MAX_DEPTH} levels")
        if type(value) in (_Number, _Constant):
            if field is not None and mode in ("score", "container"):
                if len(located) == MAX_SCORES:
                    raise ValueError(f"score count exceeds {MAX_SCORES}")
                located.append((_pointer(path), field, value))
            continue
        extra = len(value) if isinstance(value, list) else len(value.pairs) if isinstance(value, _Pairs) else 0
        if nodes + len(stack) + extra > MAX_NODES:
            raise ValueError(f"JSON document exceeds {MAX_NODES} values or {MAX_DEPTH} levels")
        if isinstance(value, list):
            _push_array(stack, value, path, field, mode)
        elif isinstance(value, _Pairs):
            _push_object(stack, value.pairs, path, mode, fields)
    return located


def _decode_text(text: str) -> Any:
    if len(text) > MAX_FILE_BYTES:
        raise ValueError(f"JSON exceeds {MAX_FILE_BYTES} bytes")
    try:
        return json.loads(text, object_pairs_hook=_Pairs, parse_int=_Number, parse_float=_Number, parse_constant=_Constant)
    except RecursionError as exc:
        raise ValueError(f"JSON nesting exceeds {MAX_DEPTH} levels") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc.msg}") from exc


def _error(name: str, message: str, line: int | None) -> dict[str, Any]:
    row: dict[str, Any] = {"kind": "error", "file": name, "error": message}
    if line is not None:
        row["line"] = line
    return row


def _score_row(name: str, path: str, field: str, token: str, kind: str, result: str, line: int | None) -> dict[str, Any]:
    assert kind in ("explicit_token", "overflow") and result in RESULTS and token
    row: dict[str, Any] = {
        "kind": kind, "file": name, "path": path, "field": field,
        "token": token if len(token) <= MAX_TOKEN_CHARS else token[:32] + "...(" + str(len(token)) + ")", "scoring_result": result,
    }
    if line is not None:
        row["line"] = line
    return row


def _add(findings: list[dict[str, Any]], row: dict[str, Any]) -> None:
    if len(findings) == MAX_FINDINGS:
        raise ValueError(f"findings exceed {MAX_FINDINGS}")
    findings.append(row)


def _consume(
    root: Any, name: str, line: int | None, fields: frozenset[str],
    findings: list[dict[str, Any]], scores: list[tuple[str, float | None]],
) -> None:
    try:
        located = _walk(root, fields)
    except ValueError as exc:
        _add(findings, _error(name, str(exc), line))
        return
    for path, field, token in located:
        kind, result, value = _classify(token)
        if len(scores) == MAX_SCORES:
            raise ValueError(f"score count exceeds {MAX_SCORES}")
        scores.append((field, value))
        if kind != "finite":
            _add(findings, _score_row(name, path, field, str(token), kind, result, line))
        else:
            assert value is not None and math.isfinite(value)


def _scan_jsonl(
    raw: bytes, name: str, fields: frozenset[str], findings: list[dict[str, Any]], scores: list[tuple[str, float | None]]
) -> None:
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        _add(findings, _error(name, "invalid UTF-8", None))
        return
    count = 0
    for line in io.StringIO(text):
        count += 1
        if count > MAX_LINES:
            raise ValueError(f"JSONL exceeds {MAX_LINES} lines")
        if not line.strip():
            continue
        try:
            root = _decode_text(line)
        except ValueError as exc:
            _add(findings, _error(name, str(exc), count))
            continue
        _consume(root, name, count, fields, findings, scores)


def _read_file(path: Path, name: str) -> bytes | dict[str, Any]:
    try:
        with path.open("rb") as source:
            if os.fstat(source.fileno()).st_size > MAX_FILE_BYTES:
                return _error(name, f"file exceeds {MAX_FILE_BYTES} bytes", None)
            raw = source.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        return _error(name, exc.strerror or "unreadable", None)
    if len(raw) > MAX_FILE_BYTES:
        return _error(name, f"file exceeds {MAX_FILE_BYTES} bytes", None)
    return raw


def _scan_file(
    path: Path, name: str, fields: frozenset[str], findings: list[dict[str, Any]], scores: list[tuple[str, float | None]]
) -> None:
    raw = _read_file(path, name)
    if isinstance(raw, dict):
        _add(findings, raw)
        return
    if path.suffix.lower() == ".jsonl":
        _scan_jsonl(raw, name, fields, findings, scores)
        return
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        _add(findings, _error(name, "invalid UTF-8", None))
        return
    try:
        root = _decode_text(text)
    except ValueError as exc:
        _add(findings, _error(name, str(exc), None))
        return
    _consume(root, name, None, fields, findings, scores)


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


def _split(values: Sequence[float | None]) -> tuple[list[float], int]:
    finite: list[float] = []
    excluded = 0
    for value in values:
        if value is None:
            excluded += 1
        else:
            assert math.isfinite(value)
            finite.append(value)
        if len(finite) + excluded > MAX_SCORES:
            raise ValueError(f"score count exceeds {MAX_SCORES}")
    assert len(finite) + excluded == len(values)
    return finite, excluded


def _field_aggregate(field: str, values: Sequence[float | None]) -> dict[str, Any]:
    finite, excluded = _split(values)
    total = 0.0
    overflow = False
    for value in finite:
        total += value
        if not math.isfinite(total):
            overflow = True
            break
    ready = bool(finite) and not overflow
    mean = total / len(finite) if ready else None
    assert mean is None or math.isfinite(mean)
    return {
        "field": field, "finite": len(finite), "excluded": excluded, "sum_overflow": overflow,
        "finite_sum": total if ready else None, "finite_mean": mean,
    }


def _aggregates(scores: Sequence[tuple[str, float | None]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[float | None]] = {}
    for field, value in scores:
        assert isinstance(field, str)
        bucket = grouped.setdefault(field, [])
        if len(bucket) == MAX_SCORES:
            raise ValueError(f"score count exceeds {MAX_SCORES}")
        bucket.append(value)
    rows = [_field_aggregate(field, grouped[field]) for field in sorted(grouped)]
    assert len(rows) <= len(scores) or not scores
    return rows


def _counts(findings: Sequence[Mapping[str, Any]], scores_seen: int) -> dict[str, int]:
    explicit = overflows = errors = 0
    for row in findings:
        kind = row["kind"]
        if kind == "explicit_token":
            explicit += 1
        elif kind == "overflow":
            overflows += 1
        elif kind == "error":
            errors += 1
        else:
            raise ValueError(f"unknown finding kind: {kind}")
    assert explicit + overflows + errors == len(findings)
    assert 0 <= explicit + overflows <= scores_seen <= MAX_SCORES
    return {
        "explicit_tokens": explicit, "overflows": overflows, "error_count": errors,
        "finite": scores_seen - explicit - overflows,
    }


def build_report(path: Path, fields: Sequence[str] = ()) -> dict[str, Any]:
    assert isinstance(path, Path)
    selected = _fields(fields)
    base, files = _artifact_files(path)
    findings: list[dict[str, Any]] = []
    scores: list[tuple[str, float | None]] = []
    for artifact in files:
        _scan_file(artifact, artifact.relative_to(base).as_posix(), selected, findings, scores)
    counts = _counts(findings, len(scores))
    report = {
        "schema": SCHEMA, "scoring_type": SCORING_TYPE,
        "ok": counts["explicit_tokens"] == counts["overflows"] == counts["error_count"] == 0,
        "files_checked": len(files), "scores_seen": len(scores), **counts,
        "findings": findings, "aggregates": _aggregates(scores),
    }
    assert counts["finite"] + counts["explicit_tokens"] + counts["overflows"] == len(scores)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.score_finiteness",
        description=(
            "Locate non-finite numeric scores before aggregation. "
            "Distinguish explicit NaN or Infinity tokens from valid JSON numbers that overflow float64."
        ),
    )
    parser.add_argument("path", type=Path, help="a .json or .jsonl score artifact, or a directory to scan")
    parser.add_argument(
        "--field", action="append", default=None, type=_field_name,
        help="also treat this key as a score; reward, score, rewards.*, and scores.* are automatic",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a score is non-finite or an artifact is unreadable")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _text_finding(row: Mapping[str, Any]) -> str:
    place = row["file"] if "line" not in row else f"{row['file']}:{row['line']}"
    if row["kind"] == "error":
        return f"{place}: error={json.dumps(row['error'])}"
    return (
        f"{place}: path={json.dumps(row['path'])} field={json.dumps(row['field'])} "
        f"kind={row['kind']} token={json.dumps(row['token'])} scoring_result={row['scoring_result']}"
    )


def _text_aggregate(row: Mapping[str, Any]) -> str:
    return (
        f"aggregate field={json.dumps(row['field'])} finite={row['finite']} excluded={row['excluded']} "
        f"sum_overflow={str(row['sum_overflow']).lower()} finite_sum={row['finite_sum']} finite_mean={row['finite_mean']}"
    )


def _text_report(report: Mapping[str, Any]) -> str:
    lines = [
        f"scoring_type={report['scoring_type']} files_checked={report['files_checked']} "
        f"scores_seen={report['scores_seen']} finite={report['finite']} "
        f"explicit_tokens={report['explicit_tokens']} overflows={report['overflows']} "
        f"error_count={report['error_count']}"
    ]
    lines.extend(_text_finding(row) for row in report["findings"])
    lines.extend(_text_aggregate(row) for row in report["aggregates"])
    return "\n".join(lines)


def _write_report(path: Path, text: str) -> None:
    assert text.endswith("\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"--out must name a regular file: {path}")
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        temporary = Path(staging) / "report"
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)


def _execute(args: argparse.Namespace) -> int:
    if args.out is not None:
        source, out = args.path.resolve(), args.out.resolve()
        if out == source or out.is_relative_to(source):
            raise ValueError("--out must be outside the input file or directory")
    report = build_report(args.path, tuple(args.field or ()))
    text = (canon(report) if args.json else _text_report(report)) + "\n"
    if args.out is None:
        sys.stdout.write(text)
    else:
        _write_report(args.out, text)
    return int(bool(args.strict) and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _load(token: str) -> Any:
    return json.loads(token, parse_int=_Number, parse_float=_Number, parse_constant=_Constant)


def _dst_scores(root: Path) -> None:
    number, constant, huge = _load("1e309"), _load("Infinity"), _load("1" + "0" * 400)
    assert _classify(number)[:2] == ("overflow", "Infinity") and type(number) is not type(constant)
    assert math.isinf(json.loads("1e309")) and json.loads("1e309") == json.loads("Infinity")
    assert _classify(constant)[:2] == ("explicit_token", "Infinity")
    assert _classify(_load("NaN"))[:2] == ("explicit_token", "NaN")
    assert _classify(_load("-Infinity"))[:2] == ("explicit_token", "-Infinity")
    assert _classify(_load("-1e309"))[:2] == ("overflow", "-Infinity")
    assert _classify(huge)[:2] == ("overflow", "Infinity") and type(huge) is _Number
    assert _classify(_load("1e308"))[0] == "finite"
    try:
        float(json.loads("1" + "0" * 400))
    except OverflowError:
        pass
    else:
        raise AssertionError("huge JSON integer must overflow the scoring type")
    clean = root / "clean.json"
    clean.write_text(
        '{"reward": 1, "score": 0, "skipped": true, "label": null, "wall_seconds": 1e309, '
        '"rewards": {"quality": 0.25, "note": "ok"}, "runs": [{"reward": -1}]}',
        encoding="utf-8",
    )
    report = build_report(clean)
    by_field = {row["field"]: row for row in report["aggregates"]}
    assert report["ok"] and report["scores_seen"] == 4 and not report["findings"] and report == build_report(clean)
    assert by_field["reward"]["finite_sum"] == 0.0 and by_field["quality"]["finite_sum"] == 0.25
    assert by_field["score"]["finite_mean"] == 0.0 and "wall_seconds" not in by_field
    kinds = root / "kinds.json"
    kinds.write_text(
        '{"reward": NaN, "score": Infinity, "other": -Infinity, "rewards": {"reward": 1e309, "quality": 0.5}, '
        '"tokens": NaN, "grade": Infinity}',
        encoding="utf-8",
    )
    graded = build_report(kinds, ("grade",))
    found = [(row["kind"], row["path"], row["token"], row["scoring_result"]) for row in graded["findings"]]
    assert found == [
        ("explicit_token", "/reward", "NaN", "NaN"), ("explicit_token", "/score", "Infinity", "Infinity"),
        ("overflow", "/rewards/reward", "1e309", "Infinity"), ("explicit_token", "/grade", "Infinity", "Infinity"),
    ]
    assert graded["finite"] == 1 and build_report(kinds)["explicit_tokens"] == 2
    (root / "bare.json").write_text("[1, NaN, 1e309]", encoding="utf-8")
    bare = [(row["kind"], row["path"], row["field"]) for row in build_report(root / "bare.json")["findings"]]
    assert bare == [("explicit_token", "/1", "value"), ("overflow", "/2", "value")]
    (root / "sum.json").write_text('[{"reward": 1e308}, {"reward": 1e308}, {"reward": 1}, {"score": 0.5}]', encoding="utf-8")
    summed = {row["field"]: row for row in build_report(root / "sum.json")["aggregates"]}
    assert build_report(root / "sum.json")["ok"] and summed["reward"]["sum_overflow"] and summed["reward"]["finite_sum"] is None
    assert summed["score"]["finite_sum"] == 0.5 and summed["reward"]["finite"] == 3
    (root / "mixed.json").write_text('{"reward": NaN, "reward": 1, "score": "1e309"}', encoding="utf-8")
    mixed = build_report(root / "mixed.json")
    assert mixed["explicit_tokens"] == 1 and mixed["overflows"] == 0 and mixed["finite"] == 1
    assert mixed["aggregates"][0]["excluded"] == 1 and mixed["aggregates"][0]["finite_sum"] == 1.0


def _dst_cli(root: Path) -> None:
    clean, dirty = root / "cli-clean.json", root / "cli-dirty.json"
    clean.write_text('{"reward": 1, "score": 0}\n', encoding="utf-8")
    dirty.write_text('{"reward": NaN, "score": 1e309, "grade": Infinity, "a/b": NaN}\n', encoding="utf-8")
    code, help_text, errors = _capture(("--help",))
    assert code == 0 and errors == "" and "--strict" in help_text and "--json" in help_text and "--out" in help_text
    assert "Infinity" in help_text and "overflow" in help_text
    assert _capture((str(clean), "--json", "--strict")) == (0, canon(build_report(clean)) + "\n", "")
    target = root / "nested" / "report.json"
    code, output, errors = _capture((str(dirty), "--json", "--out", str(target)))
    assert code == 0 and output == "" and errors == "" and _capture((str(dirty), "--json", "--strict"))[0] == 1
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"
    code, text, errors = _capture((str(dirty), "--field", "grade", "--field", "a/b"))
    assert code == 0 and errors == "" and "explicit_token" in text and "1e309" in text and "a~1b" in text
    original = dirty.read_bytes()
    for argv in ((str(dirty), "--out", str(dirty)), (str(root), "--out", str(root / "inside.json")), ("--field", "")):
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors
    assert dirty.read_bytes() == original


def _dst_faults(root: Path) -> None:
    rng, path = random.Random(731729), root / "seeded.json"
    choices = ("1", "0", "0.5", "1e308", "NaN", "Infinity", "-Infinity", "1e309", "-1e309", "1E400")
    overflow_tokens = ("1e309", "-1e309", "1E400")
    explicit = overflow = finite = 0
    rows: list[str] = []
    for _ in range(24):
        token = rng.choice(choices)
        rows.append('{"reward": ' + token + ', "tokens": NaN}')
        explicit += int(token in EXPLICIT)
        overflow += int(token in overflow_tokens)
        finite += int(token not in EXPLICIT and token not in overflow_tokens)
    path.write_text("[" + ",".join(rows) + "]", encoding="utf-8")
    report = build_report(path)
    assert (report["explicit_tokens"], report["overflows"], report["finite"], report["scores_seen"]) == (explicit, overflow, finite, 24)
    assert all(row["field"] == "reward" for row in report["findings"]) and canon(report) == canon(build_report(path))
    assert _capture((str(path), "--json", "--strict")) == (1, canon(report) + "\n", "")
    scan = root / "scan"
    scan.mkdir()
    (scan / "bad.json").write_text("{", encoding="utf-8")
    (scan / "good.json").write_text('{"reward": 1}\n', encoding="utf-8")
    (scan / "hidden.json").symlink_to(scan / "bad.json")
    (scan / "notes.txt").write_text("NaN\n", encoding="utf-8")
    (scan / "raw.json").write_bytes(b"\xff")
    (scan / "wide.JSONL").write_text('\n{"reward": 1}\n{"reward": +Infinity}\n', encoding="utf-8")
    scanned = build_report(scan)
    assert (scanned["files_checked"], scanned["finite"], scanned["error_count"], scanned["ok"]) == (4, 2, 3, False)
    (root / "deep.json").write_text('{"reward": ' * (MAX_DEPTH + 1) + "1" + "}" * (MAX_DEPTH + 1), encoding="utf-8")
    deep = build_report(root / "deep.json")
    assert deep["scores_seen"] == 0 and deep["error_count"] == 1
    code, output, errors = _capture((str(root / "missing.json"), "--strict"))
    assert code == 2 and output == "" and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        fixture = Path(raw)
        _dst_scores(fixture)
        _dst_cli(fixture)
        _dst_faults(fixture)
    args = build_parser().parse_args([str(root)])
    assert args.path == root and args.out is None and args.field is None and not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())
