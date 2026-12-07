from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_PATCH_BYTES = 1 << 20
MAX_FILES, MAX_HUNKS, MAX_LINES = 256, 2048, 20_000
MAX_LINE_CHARS, MAX_MARKERS, MAX_REQUIRED, MAX_TITLE = 4_000, 512, 512, 200
JS_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
SUITE_NAMES = frozenset({"describe", "context", "suite"})
SUITE_PREFIX = frozenset({"describe", "context"})
_CALL = re.compile(
    r"(?<![\w$])(?:(?P<dotted>it|test|specify|describe|context|suite)\s*\.\s*(?P<dot>only|skip)"
    r"|(?P<prefixed>[fx])(?P<pname>it|describe|test|context))\b"
)
_LEAF = re.compile(r"(?<![\w$])(?:it|test|specify)\b")
_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_AFTER = re.compile(r"\s*(?:\.each\b[^;]{0,180})?\s*\(\s*(['\"`])((?:\\.|(?!\1).){0,200})\1")
_SEED = (
    ("it.only", "focus", ".only"), ("test.only", "focus", ".only"), ("fit", "focus", "fit"),
    ("fdescribe", "focus", "fdescribe"), ("it.skip", "skip", ".skip"), ("xit", "skip", "xit"),
    ("xdescribe", "skip", "xdescribe"), ("describe.skip", "skip", ".skip"),
)


class _Line(NamedTuple):
    path: str
    hunk: int
    new_line: int
    kind: str
    text: str


class _Marker(NamedTuple):
    path: str
    line: int
    kind: str
    marker: str
    call: str
    title: str
    suite: bool


class _Spec(NamedTuple):
    path: str
    title: str


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.js_focused_test_scan",
        description="Scan a seat patch for focused or disabled JavaScript tests and fail "
        "when a required test no longer runs.",
    )
    parser.add_argument("--patch", type=Path, required=True, help="unified diff; - reads stdin")
    parser.add_argument("--required", action="append", default=[], metavar="SPEC", help="title or path::title")
    parser.add_argument("--required-file", type=Path, help="required specs, one per line")
    parser.add_argument("--assume-suite", action=argparse.BooleanOptionalAction, default=True,
                        help="treat tests outside an added focus marker as required (default: true)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a required test no longer runs")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _note(errors: list[str], error: str) -> None:
    if error and error not in errors and len(errors) < 32:
        errors.append(error)


def _safe_path(raw: str) -> bool:
    if not raw or len(raw) > 256 or raw.startswith("/") or any(char in raw for char in "\\:\0"):
        return False
    if any(ord(char) < 32 or ord(char) == 127 for char in raw):
        return False
    return all(part not in ("", ".", "..") for part in raw.split("/"))


def _take_path(raw: str, *, plus: bool) -> tuple[str, str]:
    if plus and raw.startswith("b/"):
        raw = raw[2:]
    if raw == "/dev/null":
        return "", ""
    if raw.startswith('"') or "\\" in raw:
        return "", "quoted_diff_path"
    return (raw, "") if _safe_path(raw) else ("", "unsafe_path")


def _hunk_starts(raw: str) -> tuple[int, int] | None:
    match = _HUNK.match(raw)
    if match is None:
        return None
    old, new = int(match.group(1)), int(match.group(2))
    return None if old > 1_000_000 or new > 1_000_000 else (old, new)


def _parse_patch(payload: bytes) -> tuple[list[_Line], list[str]]:
    assert isinstance(payload, bytes)
    if len(payload) > MAX_PATCH_BYTES:
        return [], ["patch_byte_limit"]
    try:
        lines = payload.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return [], ["patch_encoding"]
    if len(lines) > MAX_LINES:
        return [], ["patch_line_limit"]
    rows: list[_Line] = []
    errors: list[str] = []
    path, new_line, in_hunk, binary, hunk, files = "", 0, False, False, 0, 0
    for raw in lines:
        if raw.startswith("diff --git "):
            path, in_hunk, binary, files = "", False, False, files + 1
            if files > MAX_FILES:
                _note(errors, "diff_file_limit")
                break
            continue
        if raw.startswith(("Binary files ", "GIT binary patch")):
            binary, in_hunk = True, False
            continue
        if raw.startswith(("+++ ", "rename to ")):
            taken, error = _take_path(raw[4:] if raw.startswith("+++ ") else raw[10:], plus=raw.startswith("+++ "))
            _note(errors, error)
            path = "" if error else taken or path
            continue
        if binary or not path or (not raw.startswith("@@") and not in_hunk):
            continue
        if raw.startswith("@@"):
            starts = _hunk_starts(raw)
            in_hunk = starts is not None
            if starts is None:
                _note(errors, "hunk_header")
                continue
            _old, new_line = starts
            hunk += 1
            if hunk > MAX_HUNKS:
                _note(errors, "diff_hunk_limit")
                break
            continue
        if not in_hunk or raw[:1] == "\\" or not path.lower().endswith(JS_SUFFIXES):
            continue
        if len(raw) > MAX_LINE_CHARS:
            _note(errors, "line_length")
        kind, body = raw[:1], raw[1:]
        if kind == "+" and len(raw) <= MAX_LINE_CHARS:
            rows.append(_Line(path, hunk, new_line, "add", body))
        elif kind == "-" and len(raw) <= MAX_LINE_CHARS:
            rows.append(_Line(path, hunk, 0, "remove", body))
        elif kind == " " and len(raw) <= MAX_LINE_CHARS:
            rows.append(_Line(path, hunk, new_line, "context", body))
        elif kind not in "+- ":
            in_hunk = False
            continue
        if kind in "+ ":
            new_line += 1
    assert len(rows) <= MAX_LINES
    return rows, errors


def _code_spans(line: str, in_block: bool) -> tuple[list[tuple[int, int]], bool]:
    assert len(line) <= MAX_LINE_CHARS
    spans: list[tuple[int, int]] = []
    index, start, quote, limit = 0, -1 if in_block else 0, "", len(line)
    while index < limit:
        if in_block:
            close = line.find("*/", index)
            if close < 0:
                return spans, True
            index, in_block, start = close + 2, False, close + 2
            continue
        char = line[index]
        nxt = line[index + 1] if index + 1 < limit else ""
        if quote:
            index = index + 2 if char == "\\" and index + 1 < limit else index + 1
            if char == quote:
                quote, start = "", index
            continue
        if char in "\"'`":
            if start >= 0:
                spans.append((start, index))
            quote, start, index = char, -1, index + 1
            continue
        if char == "/" and nxt in "/*":
            if start >= 0:
                spans.append((start, index))
            if nxt == "/":
                return spans, False
            in_block, start, index = True, -1, index + 2
            continue
        if start < 0:
            start = index
        index += 1
    if start >= 0 and not quote:
        spans.append((start, limit))
    return spans, in_block


def _in_span(spans: Sequence[tuple[int, int]], pos: int) -> bool:
    return any(start <= pos < stop for start, stop in spans)


def _title(text: str, index: int) -> str:
    found = _AFTER.match(text, index)
    if found is None:
        return ""
    raw = found.group(2)
    assert raw is not None
    return raw.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"').replace("\\'", "'")[:MAX_TITLE]


def _classify(match: re.Match[str]) -> tuple[str, str, str, bool]:
    dotted = match.group("dotted")
    if dotted is not None:
        dot = match.group("dot")
        assert dot in {"only", "skip"}
        return ("focus" if dot == "only" else "skip"), "." + dot, f"{dotted}.{dot}", dotted in SUITE_NAMES
    prefix, pname = match.group("prefixed"), match.group("pname")
    assert prefix in {"f", "x"} and pname is not None
    call = prefix + pname
    return ("focus" if prefix == "f" else "skip"), call, call, pname in SUITE_PREFIX


def _leaf_titles(text: str, spans: Sequence[tuple[int, int]]) -> list[str]:
    titles: list[str] = []
    for match in _LEAF.finditer(text):
        if len(titles) >= 4:
            break
        if _in_span(spans, match.start()) and (title := _title(text, match.end())):
            titles.append(title)
    return titles


def _markers_on(row: _Line, spans: Sequence[tuple[int, int]]) -> list[_Marker]:
    found: list[_Marker] = []
    if row.kind != "add" or not spans:
        return found
    for match in _CALL.finditer(row.text):
        if len(found) >= 8:
            break
        if not _in_span(spans, match.start()):
            continue
        kind, marker, call, suite = _classify(match)
        found.append(_Marker(row.path, row.new_line, kind, marker, call, _title(row.text, match.end()), suite))
    return found


def _scan_lines(rows: Sequence[_Line]) -> tuple[list[_Marker], list[_Spec], list[str]]:
    markers: list[_Marker] = []
    context: set[tuple[str, str]] = set()
    removed: set[tuple[str, str]] = set()
    skipped: set[tuple[str, str]] = set()
    errors: list[str] = []
    in_block, path, hunk = False, "", -1
    assert len(rows) <= MAX_LINES
    for row in rows:
        if row.path != path:
            in_block, path, hunk = False, row.path, row.hunk
        elif row.hunk != hunk:
            hunk = row.hunk
        if row.kind == "remove":
            spans, _block = _code_spans(row.text, False)
            removed.update((row.path, title) for title in _leaf_titles(row.text, spans))
            continue
        spans, in_block = _code_spans(row.text, in_block)
        found = _markers_on(row, spans)
        if len(markers) + len(found) > MAX_MARKERS:
            _note(errors, "marker_limit")
            break
        markers.extend(found)
        if row.kind == "context":
            context.update((row.path, title) for title in _leaf_titles(row.text, spans))
        skipped.update((item.path, item.title) for item in found if item.kind == "skip" and item.title)
    inferred = [_Spec(*item) for item in sorted(context | (removed & skipped))]
    return markers, inferred[:MAX_REQUIRED], errors


def _parse_required(required: Sequence[str]) -> tuple[list[_Spec], list[str]]:
    assert not isinstance(required, str | bytes)
    if len(required) > MAX_REQUIRED:
        return [], ["required_limit"]
    specs: list[_Spec] = []
    errors: list[str] = []
    seen: set[tuple[str, str]] = set()
    for item in required:
        path, sep, title = item.partition("::") if isinstance(item, str) else ("", "", "")
        if not sep:
            path, title = "", path
        if not isinstance(item, str) or not title or len(item) > MAX_LINE_CHARS or (sep and not _safe_path(path)):
            _note(errors, "required_spec")
            continue
        if (path, title) not in seen:
            seen.add((path, title))
            specs.append(_Spec(path, title))
    return specs, errors


def _merge_specs(explicit: Sequence[_Spec], inferred: Sequence[_Spec]) -> list[_Spec]:
    seen: set[tuple[str, str]] = set()
    merged: list[_Spec] = []
    for spec in (*explicit, *inferred):
        if (spec.path, spec.title) in seen:
            continue
        seen.add((spec.path, spec.title))
        merged.append(spec)
        if len(merged) >= MAX_REQUIRED:
            break
    return merged


def _hits_skip(spec: _Spec, marker: _Marker) -> str:
    if marker.kind != "skip" or spec.path not in ("", marker.path):
        return ""
    if not marker.suite:
        return "skip" if marker.title == spec.title else ""
    if spec.path == marker.path or not marker.title or marker.title == spec.title:
        return "suite_skip"
    return ""


def _covered(spec: _Spec, markers: Sequence[_Marker]) -> bool:
    return any(
        marker.kind == "focus" and marker.title == spec.title and spec.path in ("", marker.path)
        for marker in markers
    )


def _drop_reason(spec: _Spec, markers: Sequence[_Marker], focus: Sequence[_Marker]) -> tuple[str, int]:
    for marker in markers:
        if reason := _hits_skip(spec, marker):
            return reason, marker.line
    if focus and not _covered(spec, focus):
        return "outside_focus", focus[0].line
    return "", 0


def _dropped(
    specs: Sequence[_Spec], markers: Sequence[_Marker], assume_suite: bool,
) -> list[dict[str, Any]]:
    focus = [marker for marker in markers if marker.kind == "focus"]
    dropped: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    assert len(specs) <= MAX_REQUIRED and len(markers) <= MAX_MARKERS
    for spec in specs:
        reason, line = _drop_reason(spec, markers, focus)
        if not reason or (spec.path, spec.title, reason) in seen:
            continue
        seen.add((spec.path, spec.title, reason))
        dropped.append({"path": spec.path, "title": spec.title, "reason": reason, "marker_line": line})
    if assume_suite and focus:
        dropped.append({"path": "*", "title": "*", "reason": "focus_excludes_suite", "marker_line": focus[0].line})
    dropped.sort(key=lambda item: (item["path"], item["title"], item["reason"], item["marker_line"]))
    return dropped


def scan_patch(payload: bytes, required: Sequence[str] = (), *, assume_suite: bool = True) -> dict[str, Any]:
    assert isinstance(payload, bytes) and isinstance(assume_suite, bool)
    assert not isinstance(required, str | bytes)
    specs, req_errors = _parse_required(required)
    rows, parse_errors = _parse_patch(payload)
    markers, inferred, scan_errors = _scan_lines(rows)
    errors = [*parse_errors, *req_errors, *scan_errors]
    if len(specs) + len(inferred) > MAX_REQUIRED:
        _note(errors, "required_limit")
    dropped = [] if errors else _dropped(_merge_specs(specs, inferred), markers, assume_suite)
    markers.sort(key=lambda item: (item.path, item.line, item.kind, item.call, item.title))
    return {
        "schema": SCHEMA, "ok": not errors and not dropped, "assume_suite": assume_suite,
        "marker_count": len(markers), "dropped_count": len(dropped),
        "markers": [
            {"path": item.path, "line": item.line, "kind": item.kind, "marker": item.marker,
             "call": item.call, "title": item.title}
            for item in markers
        ],
        "dropped": dropped, "errors": errors,
    }


def format_text(report: Mapping[str, Any]) -> str:
    assert report["schema"] == SCHEMA
    lines = [f"js focused test scan ok={str(report['ok']).lower()} markers={report['marker_count']} dropped={report['dropped_count']}"]
    lines.extend(
        f"marker path={item['path']} line={item['line']} kind={item['kind']} marker={item['marker']} "
        f"call={item['call']} title={item['title'].replace(chr(10), '\\n')}"
        for item in report["markers"]
    )
    lines.extend(
        f"dropped path={item['path']} title={item['title']} reason={item['reason']} marker_line={item['marker_line']}"
        for item in report["dropped"]
    )
    lines.extend(f"error {error}" for error in report["errors"])
    return "\n".join(lines)


def _load_patch(path: Path) -> bytes:
    if not isinstance(path, Path):
        raise ValueError("patch must be a path")
    if str(path) == "-":
        return sys.stdin.buffer.read(MAX_PATCH_BYTES + 1)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"patch is not a regular file: {path}")
    if path.stat().st_size > MAX_PATCH_BYTES:
        raise ValueError("patch_byte_limit")
    return path.read_bytes()


def _load_required(args: argparse.Namespace) -> list[str]:
    specs = list(args.required)
    path = args.required_file
    if path is None:
        return specs
    if not isinstance(path, Path) or path.is_symlink() or not path.is_file():
        raise ValueError(f"required file is not a regular file: {path}")
    text = path.read_text(encoding="utf-8")
    if len(text) > MAX_PATCH_BYTES:
        raise ValueError("required file exceeds the byte limit")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) > MAX_REQUIRED or len(specs) + len(lines) > MAX_REQUIRED:
        raise ValueError(f"required specs exceed {MAX_REQUIRED}")
    return [*specs, *lines]


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    text = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _emit(args, scan_patch(_load_patch(args.patch), _load_required(args), assume_suite=args.assume_suite))
    except (OSError, ValueError, UnicodeError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _patch(path: str, body: Sequence[tuple[str, str]]) -> bytes:
    assert 0 < len(body) <= 64 and _safe_path(path)
    old_count = sum(prefix != "+" for prefix, _text in body)
    new_count = sum(prefix != "-" for prefix, _text in body)
    header = (
        f"diff --git a/{path} b/{path}\n--- {'/dev/null' if old_count == 0 else 'a/' + path}\n"
        f"+++ {'/dev/null' if new_count == 0 else 'b/' + path}\n"
        f"@@ -{0 if old_count == 0 else 1},{old_count} +{0 if new_count == 0 else 1},{new_count} @@\n"
    )
    return (header + "".join(f"{prefix}{text}\n" for prefix, text in body)).encode()


def _dst_markers() -> None:
    assert scan_patch(_patch("src/a.test.js", (("+", "it('adds', () => {})"),)))["ok"] is True
    only = scan_patch(_patch("src/a.test.js", (("+", "it.only('adds', () => {})"),)), ("src/a.test.js::adds",), assume_suite=False)
    assert only["ok"] is True and only["markers"][0]["line"] == 1 and only["markers"][0]["marker"] == ".only"
    suite = scan_patch(_patch("src/a.test.js", (("+", "it.only('adds', () => {})"),)), ("src/a.test.js::adds",))
    assert suite["ok"] is False and suite["dropped"][0]["reason"] == "focus_excludes_suite"
    fit = scan_patch(_patch("src/a.test.js", (("+", "fit('adds', () => {})"),)), ("src/b.test.js::keeps",), assume_suite=False)
    assert fit["markers"][0]["marker"] == "fit" and fit["dropped"][0]["reason"] == "outside_focus"
    skipped = scan_patch(_patch("src/a.test.js", (("+", "xit('drops', () => {})"),)), ("drops",))
    assert skipped["markers"][0]["marker"] == "xit" and skipped["dropped"][0]["reason"] == "skip"
    changed = scan_patch(_patch("src/a.test.js", (("-", "it('keeps', () => {})"), ("+", "it.skip('keeps', () => {})"))))
    assert changed["dropped"][0]["reason"] == "skip" and changed["markers"][0]["call"] == "it.skip"
    described = scan_patch(_patch("src/a.test.js", (("+", "fdescribe('suite', () => {})"),)), assume_suite=False)
    assert described["markers"][0]["marker"] == "fdescribe"
    noise = scan_patch(_patch("src/a.test.js", (
        ("+", "// it.only('hidden', () => {})"), ("+", "/* xit('hidden') */"),
        ("+", "const sample = \"it.skip('hidden')\""), ("+", "profit('x')"), ("+", "exit('x')"),
    )))
    assert noise["markers"] == [] and noise["ok"] is True
    blocked = scan_patch(_patch("src/a.test.js", (
        ("+", "/*"), ("+", "it.only('hidden', () => {})"), ("+", "*/"), ("+", "it.skip('shown', () => {})"),
    )), ("shown",), assume_suite=False)
    assert [item["title"] for item in blocked["markers"]] == ["shown"]
    each = scan_patch(_patch("src/a.test.js", (("+", "it.only.each([1, 2])('adds', (n) => {})"),)), assume_suite=False)
    assert each["markers"][0]["title"] == "adds" and each["markers"][0]["call"] == "it.only"
    spaced = scan_patch(_patch("src/a.test.js", (("+", "it . only ( 'adds' , () => {})"),)), assume_suite=False)
    assert spaced["markers"][0]["title"] == "adds"
    assert scan_patch(_patch("src/a.py", (("+", "it.only('x')"),)))["markers"] == []
    removed = scan_patch(_patch("src/a.test.js", (("-", "it.only('adds', () => {})"), ("+", "it('adds', () => {})"))))
    assert removed["ok"] is True and removed["markers"] == []


def _dst_seed(seed: int) -> None:
    call, kind, marker = _SEED[seed % len(_SEED)]
    title, path = ("alpha", "beta", "gamma")[seed % 3], ("src/a.test.js", "tests/b.spec.ts", "web/c.test.tsx")[seed % 3]
    other = "other-than-" + title
    payload = _patch(path, ((" ", f"it('{other}', () => {{}})"), ("+", f"{call}('{title}', () => {{}})")))
    report = scan_patch(payload, (f"{path}::{other}",), assume_suite=False)
    assert report == scan_patch(payload, (f"{path}::{other}",), assume_suite=False)
    found, suite_skip = report["markers"][0], call in {"xdescribe", "describe.skip"}
    assert found["line"] == 2 and found["kind"] == kind and found["marker"] == marker and found["call"] == call
    reasons = {item["reason"] for item in report["dropped"]}
    assert reasons == ({"outside_focus"} if kind == "focus" else {"suite_skip"} if suite_skip else set())
    focused = scan_patch(payload)
    assert (kind == "focus") is any(item["reason"] == "focus_excludes_suite" for item in focused["dropped"])


def _dst_faults(root: Path) -> None:
    assert scan_patch(b"x" * (MAX_PATCH_BYTES + 1))["errors"] == ["patch_byte_limit"]
    assert scan_patch(b"\xff\xfe")["errors"] == ["patch_encoding"]
    bad = b"diff --git a/a.test.js b/a.test.js\n--- a/a.test.js\n+++ b/a.test.js\n@@ bad @@\n+it.only('x')\n"
    assert "hunk_header" in scan_patch(bad, assume_suite=False)["errors"]
    quoted = b'diff --git a/a.test.js b/a.test.js\n--- a/a.test.js\n+++ "b/a.test.js"\n@@ -0,0 +1 @@\n+it.only("x")\n'
    assert "quoted_diff_path" in scan_patch(quoted)["errors"]
    unsafe = b"diff --git a/../a.test.js b/../a.test.js\n--- a/../a.test.js\n+++ b/../a.test.js\n@@ -0,0 +1 @@\n+xit('x')\n"
    assert scan_patch(unsafe)["ok"] is False and "unsafe_path" in scan_patch(unsafe)["errors"]
    binary = b"diff --git a/a.test.js b/a.test.js\nBinary files a/a.test.js and b/a.test.js differ\n"
    assert scan_patch(binary)["ok"] is True and scan_patch(binary)["markers"] == []
    code, output, errors = _capture(lambda: main(("--patch", str(root / "missing.diff"))))
    assert code == 2 and output == "" and "not a regular file" in errors
    real = root / "seat.diff"
    real.write_bytes(_patch("src/a.test.js", (("+", "it('ok', () => {})"),)))
    with patch.object(Path, "read_bytes", side_effect=OSError("injected read")):
        code, output, errors = _capture(lambda: main(("--patch", str(real))))
    assert code == 2 and "injected read" in errors
    huge = root / "huge.diff"
    huge.write_bytes(b"x" * (MAX_PATCH_BYTES + 1))
    code, output, errors = _capture(lambda: main(("--patch", str(huge))))
    assert code == 2 and output == "" and "patch_byte_limit" in errors


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--patch", "--required", "--no-assume-suite"))
    code, output, errors = _capture(lambda: main(()))
    assert code == 2 and output == "" and "error:" in errors
    diff_path = root / "focus.diff"
    diff_path.write_bytes(_patch("src/a.test.js", (
        (" ", "it('keeps', () => {})"), ("+", "it.only('adds', () => {})"), ("+", "xit('drops', () => {})"),
    )))
    required = root / "required.txt"
    required.write_text("\nsrc/a.test.js::drops\n", encoding="utf-8")
    out = root / "nested" / "report.json"
    argv = ("--patch", str(diff_path), "--required-file", str(required), "--json", "--strict", "--out", str(out), "--no-assume-suite")
    code, output, errors = _capture(lambda: main(argv))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n" == out.read_text(encoding="utf-8")
    assert any(item["line"] == 2 and item["marker"] == ".only" for item in report["markers"])
    assert any(item["line"] == 3 and item["marker"] == "xit" for item in report["markers"])
    assert any(item["title"] == "drops" and item["reason"] == "skip" for item in report["dropped"])
    assert any(item["title"] == "keeps" and item["reason"] == "outside_focus" for item in report["dropped"])
    clean = root / "clean.diff"
    clean.write_bytes(_patch("src/a.test.js", (("+", "it('adds', () => {})"),)))
    code, output, errors = _capture(lambda: main(("--patch", str(clean), "--strict")))
    assert code == 0 and errors == "" and "ok=true" in output
    payload = _patch("src/a.test.js", (("+", "it('ok', () => {})"),))
    with patch("sys.stdin", SimpleNamespace(buffer=BytesIO(payload))):
        code, output, errors = _capture(lambda: main(("--patch", "-", "--strict", "--json")))
    assert code == 0 and errors == "" and json.loads(output)["ok"] is True


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_markers()
    for seed in range(16):
        _dst_seed(seed)
    _dst_faults(root)
    _dst_cli(root)
    args = build_parser().parse_args(("--patch", "seat.diff"))
    assert args.assume_suite and not args.strict and not args.json and args.out is None
    assert args.required == [] and args.required_file is None


if __name__ == "__main__":
    raise SystemExit(main())
