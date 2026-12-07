from __future__ import annotations

import argparse
import ast
import io
import json
import os
import random
import sys
import warnings
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any
from unittest.mock import patch

from . import builder, spec
from .rt_common import canon

SCHEMA = 1
MAX_SUITES = 128
MAX_PATHS = 64
MAX_STATEMENTS = 200_000
MAX_SOURCE_CHARS = 1_000_000
MAX_FILE_BYTES = 256 << 20
MAX_TABLE_DEPTH = 1
SOURCE_TABLES = frozenset(("hidden.json", "seed_repo.json", "gold.json"))
MEMBER_SEPARATOR = "::"
MODULE_SCOPE = "<module>"
SUMMARY_KEYS = ("ok", "suites_checked", "files_checked", "definitions_checked", "shadowed_count", "unparsed_count")
Branch = tuple[tuple[int, int], ...]
Shadow = tuple[str, str, str, int, int]


@dataclass(frozen=True)
class _Definition:
    scope_key: int
    scope: str
    name: str
    kind: str
    place: tuple[int, int]
    is_test: bool
    branch: Branch


@dataclass(frozen=True)
class SourceScan:
    definitions: int
    shadows: tuple[Shadow, ...]
    error: tuple[int, str] | None


@dataclass
class _Tally:
    files: int = 0
    definitions: int = 0
    findings: list[dict[str, Any]] = field(default_factory=list)
    unparsed: list[dict[str, Any]] = field(default_factory=list)
    cache: dict[str, SourceScan] = field(default_factory=dict)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.shadowed_test_names",
        description="Find test definitions that a later definition silently replaces. "
        "Sources are parsed, never imported.",
    )
    parser.add_argument("--task", help="scan only this built-in suite")
    parser.add_argument("--mode", choices=spec.MODES, help="render this mode (default: first mode of each suite)")
    parser.add_argument(
        "--path", type=Path, action="append",
        help="scan a rendered tree, Python file, or source table instead of the built-in suites",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a shadowed or unparsed file")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _is_test_class(node: ast.ClassDef) -> bool:
    return (
        node.name.startswith("Test")
        or any(ast.unparse(base).endswith("TestCase") for base in node.bases)
        or any(
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test")
            for item in node.body
        )
    )


def _arms(node: ast.stmt) -> tuple[tuple[int | None, list[ast.stmt]], ...]:
    if isinstance(node, ast.If):
        return ((0, node.body), (1, node.orelse))
    if isinstance(node, (ast.Try, ast.TryStar)):
        handlers = tuple((index + 1, item.body) for index, item in enumerate(node.handlers))
        return ((0, node.body), (0, node.orelse), (None, node.finalbody), *handlers)
    if isinstance(node, ast.Match):
        return tuple((index, case.body) for index, case in enumerate(node.cases))
    if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
        return ((None, node.body), (None, node.orelse))
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return ((None, node.body),)
    return ()


def _collect(tree: ast.Module) -> list[_Definition]:
    found: list[_Definition] = []
    stack: list[tuple[list[ast.stmt], int, str, Branch]] = [(tree.body, 0, "", ())]
    scopes = 1
    visited = 0
    while stack:
        body, key, scope, branch = stack.pop()
        label = scope or MODULE_SCOPE
        for node in body:
            visited += 1
            if visited > MAX_STATEMENTS:
                raise ValueError("too many statements")
            place = (node.lineno, node.col_offset)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "method" if scope else "function"
                is_test = node.name.startswith("test")
                found.append(_Definition(key, label, node.name, kind, place, is_test, branch))
            elif isinstance(node, ast.ClassDef):
                found.append(_Definition(key, label, node.name, "class", place, _is_test_class(node), branch))
                stack.append((node.body, scopes, f"{scope}.{node.name}" if scope else node.name, ()))
                scopes += 1
            else:
                for arm, statements in _arms(node):
                    inner = branch if arm is None else (*branch, (visited, arm))
                    stack.append((statements, key, scope, inner))
    return found


def _exclusive(first: _Definition, second: _Definition) -> bool:
    for left, right in zip(first.branch, second.branch, strict=False):
        if left != right:
            return left[0] == right[0]
    return False


def _shadows(found: Sequence[_Definition]) -> tuple[Shadow, ...]:
    live: dict[tuple[int, str], list[_Definition]] = {}
    rows: list[Shadow] = []
    for current in sorted(found, key=lambda item: item.place):
        key = (current.scope_key, current.name)
        kept: list[_Definition] = []
        for earlier in live.get(key, ()):
            assert earlier.place < current.place
            if _exclusive(earlier, current):
                kept.append(earlier)
            elif earlier.is_test:
                rows.append((earlier.scope, earlier.name, earlier.kind, earlier.place[0], current.place[0]))
        live[key] = [*kept, current]
    return tuple(sorted(rows, key=lambda row: (row[3], row[4], row[0], row[1])))


def scan_source(text: str) -> SourceScan:
    assert isinstance(text, str)
    if text.isascii() and "test" not in text and "Test" not in text:
        return SourceScan(0, (), None)
    if len(text) > MAX_SOURCE_CHARS:
        return SourceScan(0, (), (1, "source is too large"))
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
        found = _collect(tree)
    except SyntaxError as exc:
        return SourceScan(0, (), (exc.lineno or 1, f"syntax error: {exc.msg}"))
    except (ValueError, RecursionError, MemoryError) as exc:
        return SourceScan(0, (), (1, f"cannot parse: {type(exc).__name__}"))
    return SourceScan(sum(item.is_test for item in found), _shadows(found), None)


def _table_members(text: str) -> list[tuple[str, str]] | None:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    members: list[tuple[str, str]] = []
    stack: list[tuple[str, dict[str, Any], int]] = [("", data, 0)]
    while stack:
        prefix, table, depth = stack.pop()
        if len(members) + len(table) > builder.MAX_TREE_FILES:
            return None
        for key, value in table.items():
            name = f"{prefix}{MEMBER_SEPARATOR}{key}" if prefix else key
            if isinstance(value, dict) and depth < MAX_TABLE_DEPTH:
                stack.append((name, value, depth + 1))
            elif not isinstance(value, str):
                return None
            elif key.endswith(".py"):
                members.append((name, value))
    return sorted(members)


def _unparsed(tally: _Tally, suite: str, path: str, line: int, reason: str) -> None:
    assert line >= 1 and reason
    tally.files += 1
    tally.unparsed.append({"suite": suite, "path": path, "line": line, "reason": reason})


def _record(tally: _Tally, suite: str, path: str, text: str) -> None:
    scan = tally.cache.get(text)
    if scan is None:
        scan = tally.cache[text] = scan_source(text)
    if scan.error is not None:
        _unparsed(tally, suite, path, *scan.error)
        return
    tally.files += 1
    tally.definitions += scan.definitions
    for scope, name, kind, first_line, second_line in scan.shadows:
        tally.findings.append({
            "suite": suite, "path": path, "scope": scope, "name": name, "kind": kind,
            "first_line": first_line, "second_line": second_line,
        })


def _scan_tree(tally: _Tally, suite: str, files: Mapping[str, str]) -> None:
    assert len(files) <= builder.MAX_TREE_FILES
    for path, text in sorted(files.items()):
        if path.endswith(".py"):
            _record(tally, suite, path, text)
        elif PurePosixPath(path).name in SOURCE_TABLES:
            members = _table_members(text)
            if members is None:
                _unparsed(tally, suite, path, 1, "invalid source table")
                continue
            for member, source in members:
                _record(tally, suite, f"{path}{MEMBER_SEPARATOR}{member}", source)


def _tree_candidates(root: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    visited = 0
    for directory, subdirectories, names in os.walk(root, followlinks=False):
        subdirectories.sort()
        visited += 1 + len(names)
        if visited > builder.MAX_TREE_FILES:
            raise ValueError(f"too many files under {root}")
        for name in sorted(names):
            path = Path(directory, name)
            if (name.endswith(".py") or name in SOURCE_TABLES) and path.is_file() and not path.is_symlink():
                found.append((path.relative_to(root).as_posix(), path))
    return found


def _load_tree(root: Path) -> tuple[dict[str, str], list[str]]:
    if not root.exists():
        raise ValueError(f"path does not exist: {root}")
    if root.is_dir():
        candidates = _tree_candidates(root)
    elif root.name.endswith(".py") or root.name in SOURCE_TABLES:
        candidates = [(root.name, root)]
    else:
        raise ValueError(f"not a directory, Python file, or source table: {root}")
    files: dict[str, str] = {}
    undecodable: list[str] = []
    for relative, path in candidates:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError(f"file is too large: {path}")
        try:
            files[relative] = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            undecodable.append(relative)
    return files, undecodable


def _report(tally: _Tally, suites: int) -> dict[str, Any]:
    findings = sorted(
        tally.findings, key=lambda row: (row["suite"], row["path"], row["first_line"], row["second_line"])
    )
    unparsed = sorted(tally.unparsed, key=lambda row: (row["suite"], row["path"], row["line"]))
    assert suites > 0 and tally.files >= len(unparsed) and tally.definitions >= 0
    assert all(row["first_line"] <= row["second_line"] for row in findings)
    return {
        "schema": SCHEMA, "ok": not findings and not unparsed, "suites_checked": suites,
        "files_checked": tally.files, "definitions_checked": tally.definitions,
        "shadowed_count": len(findings), "unparsed_count": len(unparsed),
        "findings": findings, "unparsed": unparsed,
    }


def scan_suites(
    contents: Sequence[spec.TaskContent], task: str | None = None, mode: str | None = None
) -> dict[str, Any]:
    assert 0 < len(contents) <= MAX_SUITES
    names = [content.name for content in contents]
    assert len(names) == len(set(names)), names
    if task is not None and task not in names:
        raise ValueError(f"unknown task: {task}; expected one of {', '.join(sorted(names))}")
    selected = [
        content for content in sorted(contents, key=lambda content: content.name)
        if (task is None or content.name == task) and (mode is None or mode in content.modes)
    ]
    if not selected:
        raise ValueError(f"no selected suite supports mode {mode}")
    tally = _Tally()
    for content in selected:
        chosen = content.modes[0] if mode is None else mode
        files = builder.render_task(content, chosen, builder.DEFAULT_TOKEN_SEED)
        _scan_tree(tally, spec.task_dir_name(content, chosen), files)
    return _report(tally, len(selected))


def scan_paths(paths: Sequence[Path]) -> dict[str, Any]:
    if not 0 < len(paths) <= MAX_PATHS:
        raise ValueError(f"expected between 1 and {MAX_PATHS} paths")
    if len(set(paths)) != len(paths):
        raise ValueError("duplicate path")
    tally = _Tally()
    for root in sorted(paths):
        assert isinstance(root, Path)
        files, undecodable = _load_tree(root)
        _scan_tree(tally, str(root), files)
        for relative in undecodable:
            _unparsed(tally, str(root), relative, 1, "not UTF-8")
    return _report(tally, len(paths))


def format_text(report: Mapping[str, Any]) -> str:
    lines = ["Repo suites shadowed test names"]
    for row in report["findings"]:
        lines.append(
            f"SHADOWED {row['suite']} {row['path']} {row['scope']}.{row['name']} "
            f"kind={row['kind']} first_line={row['first_line']} second_line={row['second_line']}"
        )
    for row in report["unparsed"]:
        lines.append(f"UNPARSED {row['suite']} {row['path']} line={row['line']} reason={row['reason']}")
    lines.append(" ".join(f"{key}={report[key]}" for key in SUMMARY_KEYS))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.path and (args.task is not None or args.mode is not None):
            raise ValueError("--path cannot be combined with --task or --mode")
        report = scan_paths(args.path) if args.path else scan_suites(builder.all_contents(), args.task, args.mode)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


_DST_SHADOWED = """\
import unittest
def test_total():
    assert 1 + 1 == 2
def test_total():
    assert 2 + 2 == 4
class OrderTests(unittest.TestCase):
    def test_create(self): self.assertTrue(True)
    def helper(self): return 1
    def helper(self): return 2
    async def test_create(self): self.assertTrue(True)
    @unittest.skip("later")
    def test_create(self): self.assertTrue(True)
"""
_DST_ACCEPTED = """\
import sys
import unittest
class CreateTests(unittest.TestCase):
    def test_roundtrip(self):
        def test_roundtrip(): return 1
        def test_roundtrip(): return 2
        self.assertEqual(test_roundtrip(), 2)
class DeleteTests(unittest.TestCase):
    def test_roundtrip(self): self.assertTrue(True)
if sys.platform == "win32":
    def test_platform(): assert True
elif sys.platform == "darwin":
    def test_platform(): assert True
else:
    def test_platform(): assert True
try:
    import tomllib
    def test_optional(): assert tomllib
except ImportError:
    def test_optional(): assert True
"""
_DST_BRANCHES = """\
FLAG = True
if FLAG:
    def test_flag(): assert True
else:
    def test_flag(): assert True
def test_flag(): assert True
class TestQueue:
    def test_push(self): assert True
class TestQueue:
    def test_push(self): assert True
"""
_DST_PROBE = "\n\ndef test_shadow_probe():\n    assert True\n\n\ndef test_shadow_probe():\n    assert False\n"
_DST_SIDE_EFFECT = (
    "from pathlib import Path\n\nPath({marker!r}).write_text('imported')\nraise SystemExit(7)\n"
    "\n\ndef test_a():\n    pass\n\n\ndef test_a():\n    pass\n"
)
_DST_SHADOWED_ROWS: tuple[Shadow, ...] = (
    (MODULE_SCOPE, "test_total", "function", 2, 4),
    ("OrderTests", "test_create", "method", 7, 10),
    ("OrderTests", "test_create", "method", 10, 12),
)
_DST_BRANCH_ROWS: tuple[Shadow, ...] = (
    (MODULE_SCOPE, "test_flag", "function", 3, 6),
    (MODULE_SCOPE, "test_flag", "function", 5, 6),
    (MODULE_SCOPE, "TestQueue", "class", 7, 9),
)


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_sources(root: Path) -> None:
    assert scan_source(_DST_SHADOWED) == SourceScan(6, _DST_SHADOWED_ROWS, None)
    assert scan_source(_DST_ACCEPTED) == SourceScan(9, (), None)
    assert scan_source(_DST_BRANCHES) == SourceScan(7, _DST_BRANCH_ROWS, None)
    assert scan_source("") == SourceScan(0, (), None)
    broken = scan_source("import os\n\ndef test_broken(:\n    pass\n")
    assert broken.definitions == 0 and not broken.shadows
    assert broken.error is not None and broken.error[0] == 3
    assert scan_source("test = 1\0\n").error is not None
    assert scan_source("x = 1\0\n(\n") == scan_source("ｔｅｓｔ = 1\n") == SourceScan(0, (), None)
    assert scan_source("test" + "x" * MAX_SOURCE_CHARS).error == (1, "source is too large")
    marker = root / "imported.marker"
    effect = scan_source(_DST_SIDE_EFFECT.format(marker=str(marker)))
    assert effect == SourceScan(2, ((MODULE_SCOPE, "test_a", "function", 7, 11),), None)
    assert not marker.exists()


def _dst_seeded(seed: int) -> None:
    rng = random.Random(seed)
    lines: list[str] = []
    expected: list[Shadow] = []
    module_last: dict[str, int] = {}
    pool = ("test_a", "test_b", "test_c", "helper")
    for index in range(rng.randint(1, 6)):
        if rng.random() < 0.5:
            name = rng.choice(pool)
            lines.extend((f"def {name}():", "    return None", ""))
            if name.startswith("test") and name in module_last:
                expected.append((MODULE_SCOPE, name, "function", module_last[name], len(lines) - 2))
            module_last[name] = len(lines) - 2
        scope = f"Case{index}"
        lines.append(f"class {scope}:")
        last: dict[str, int] = {}
        for _ in range(rng.randint(1, 8)):
            name = rng.choice(pool)
            lines.extend((f"    def {name}(self):", "        return None"))
            if name.startswith("test") and name in last:
                expected.append((scope, name, "method", last[name], len(lines) - 1))
            last[name] = len(lines) - 1
        lines.append("")
    scan = scan_source("\n".join(lines) + "\n")
    assert scan.error is None, (seed, scan.error)
    assert scan.shadows == tuple(sorted(expected, key=lambda row: (row[3], row[4]))), seed


def _dst_builtin(contents: Sequence[spec.TaskContent]) -> tuple[spec.TaskContent, spec.TaskContent]:
    clean = scan_suites(contents)
    assert clean["ok"] and clean["suites_checked"] == len(contents) > 1, clean
    assert clean["files_checked"] > 0 and clean["definitions_checked"] > 0
    assert scan_suites(contents[:3]) == scan_suites(tuple(reversed(contents[:3])))
    content = next(c for c in contents if any(path.endswith(".py") for path in c.hidden_files))
    path = min(path for path in content.hidden_files if path.endswith(".py"))
    base = content.hidden_files[path]
    fault = replace(content, hidden_files={**content.hidden_files, path: base + _DST_PROBE})
    first = base.count("\n") + 3
    report = scan_suites((fault,), mode=fault.modes[0])
    assert not report["ok"] and report["unparsed_count"] == 0
    assert report["findings"] == [{
        "suite": spec.task_dir_name(fault, fault.modes[0]),
        "path": f"tests/hidden.json{MEMBER_SEPARATOR}{path}",
        "scope": MODULE_SCOPE, "name": "test_shadow_probe", "kind": "function",
        "first_line": first, "second_line": first + 4,
    }], report["findings"]
    return content, fault


def _dst_render_fault(content: spec.TaskContent) -> None:
    render = builder.render_task

    def corrupt(*args: Any, **kwargs: Any) -> dict[str, str]:
        files = render(*args, **kwargs)
        files["tests/gates.py"] = "def test_gate(:\n"
        files["tests/hidden.json"] = "{"
        files["solution/gold.json"] = canon({"seat": {"app/test_gold.py": 1}})
        return files

    with patch.object(builder, "render_task", side_effect=corrupt):
        report = scan_suites((content,))
    assert not report["ok"] and report["shadowed_count"] == 0 and report["unparsed_count"] == 3
    assert [(row["path"], row["line"], row["reason"].partition(":")[0]) for row in report["unparsed"]] == [
        ("solution/gold.json", 1, "invalid source table"), ("tests/gates.py", 1, "syntax error"),
        ("tests/hidden.json", 1, "invalid source table"),
    ]


def _dst_disk(root: Path, content: spec.TaskContent) -> Path:
    entry = builder.write_task(
        content, content.modes[0], root / "rendered", token_seed=builder.DEFAULT_TOKEN_SEED, overwrite=True
    )
    disk = scan_paths((root / "rendered" / entry["name"],))
    memory = scan_suites((content,))
    assert disk["ok"] and all(disk[key] == memory[key] for key in SUMMARY_KEYS), (disk, memory)
    fault = root / "fault"
    builder._write_tree(fault, {
        "tests/test_outputs.py": _DST_SHADOWED, "tests/seed_repo.json": "[]", "tests/verify_config.json": "{",
        "tests/hidden.json": canon({"tests/test_hidden.py": _DST_BRANCHES, "notes.txt": "def test_a(:"}),
        "solution/gold.json": canon({"api": {"app/test_gold.py": _DST_ACCEPTED}}),
    })
    (fault / "tests" / "gates.py").write_bytes(b"\xff\xfe")
    link = fault / "tests" / "test_link.py"
    if not link.is_symlink():
        link.symlink_to(fault / "tests" / "test_outputs.py")
    report = scan_paths((fault,))
    assert report == scan_paths((fault,))
    assert not report["ok"] and report["suites_checked"] == 1 and report["files_checked"] == 5
    assert report["definitions_checked"] == 6 + 7 + 9
    rows = [
        (row["path"], row["scope"], row["name"], row["kind"], row["first_line"], row["second_line"])
        for row in report["findings"]
    ]
    assert rows == [
        *((f"tests/hidden.json{MEMBER_SEPARATOR}tests/test_hidden.py", *row) for row in _DST_BRANCH_ROWS),
        *(("tests/test_outputs.py", *row) for row in _DST_SHADOWED_ROWS),
    ], rows
    assert [(row["path"], row["reason"]) for row in report["unparsed"]] == [
        ("tests/gates.py", "not UTF-8"), ("tests/seed_repo.json", "invalid source table"),
    ]
    single = scan_paths((fault / "tests" / "test_outputs.py",))
    assert single["files_checked"] == 1 and single["shadowed_count"] == 3
    return fault


def _dst_cli(root: Path, content: spec.TaskContent, fault: spec.TaskContent, tree: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--task", "--mode", "--path", "--json", "--strict", "--out"))
    target = root / "nested" / "shadowed.json"
    selected = ("--path", str(tree), "--json")
    code, output, errors = _capture((*selected, "--strict", "--out", str(target)))
    report = json.loads(output)
    assert code == 1 and errors == "" and report["shadowed_count"] == 6
    assert output == canon(report) + "\n" == target.read_text(encoding="utf-8")
    assert _capture(selected) == (0, output, "")
    code, output, errors = _capture(("--path", str(tree), "--strict"))
    assert code == 1 and errors == "" and output == format_text(report) + "\n"
    assert f"{MODULE_SCOPE}.test_total kind=function first_line=2 second_line=4" in output
    assert output.count("SHADOWED ") == 6 and output.count("UNPARSED ") == 2
    builtin = ("--task", content.name, "--mode", content.modes[0], "--json", "--strict")
    code, output, errors = _capture(builtin)
    assert code == 0 and errors == "" and json.loads(output)["ok"]
    with patch.object(builder, "all_contents", return_value=(fault,)):
        code, output, errors = _capture(builtin)
        assert code == 1 and errors == "" and json.loads(output)["shadowed_count"] == 1
        assert _capture(builtin[:-1]) == (0, output, "")
    for argv in (
        ("--task",), ("--task", "not-a-real-suite"), ("--mode", "invalid"), ("--path",),
        ("--path", str(root / "missing")), ("--path", str(tree), "--task", content.name),
        ("--path", str(tree), "--path", str(tree)), ("--path", str(target)),
    ):
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors, argv


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_sources(root)
    for seed in range(32):
        _dst_seeded(seed)
    content, fault = _dst_builtin(builder.all_contents())
    _dst_render_fault(content)
    tree = _dst_disk(root, content)
    _dst_cli(root, content, fault, tree)


if __name__ == "__main__":
    raise SystemExit(main())
