from __future__ import annotations

import argparse
import json
import os
import random
import stat
import sys
import tempfile
import tokenize
from collections.abc import Sequence
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path, PurePosixPath
from typing import Any

from . import spec
from .rt_common import canon

SCHEMA = 1
MAX_TASKS = 256
MAX_ENTRIES = 64_000
MAX_SOURCES = 8192
MAX_SOURCE_BYTES = 1 << 20
MAX_JSON_BYTES = 8 << 20
MAX_TOTAL_BYTES = 128 << 20
MAX_JSON_FILES = 4096
MAX_JSON_ROLES = 32
MAX_FINDINGS = 1024
MAX_VIRTUAL_PATH = 512
CARRIERS = (
    "tests/hidden.json",
    "tests/seed_repo.json",
    "environment/hub/seed_repo.json",
    "solution/gold.json",
)
SKIP_DIRS = frozenset({".git", "__pycache__"})


class _Problem(Exception):
    def __init__(self, message: str, line: int = 1) -> None:
        super().__init__(message)
        self.message = message
        self.line = line


class _Abort(Exception):
    pass


class _State:
    __slots__ = ("entries", "files_checked", "findings", "total_bytes")

    def __init__(self) -> None:
        self.entries = 0
        self.files_checked = 0
        self.findings: list[dict[str, Any]] = []
        self.total_bytes = 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.render_compile",
        description="Compile-check Python sources in rendered repo suite task trees.",
    )
    parser.add_argument(
        "--suite-dir", "--root", dest="suite_dir", required=True, type=Path,
        help="rendered task directory or a parent directory containing tasks",
    )
    parser.add_argument("--json", action="store_true", help="emit a JSON report")
    parser.add_argument("--strict", action="store_true", help="exit 1 when findings exist")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _add(state: _State, file: str, line: int, message: str) -> None:
    assert file and isinstance(line, int) and line >= 1 and message
    if len(state.findings) >= MAX_FINDINGS - 1:
        raise _Abort("finding limit exceeded")
    state.findings.append({"file": file, "line": line, "message": message})


def _byte_line(data: bytes, offset: int) -> int:
    assert 0 <= offset <= len(data) <= MAX_JSON_BYTES
    return 1 + data.count(b"\n", 0, offset) + data.count(b"\r", 0, offset) - data.count(b"\r\n", 0, offset)


def _validate_encoding(data: bytes) -> None:
    null = data.find(b"\0")
    if null >= 0:
        raise _Problem("null byte in Python source", _byte_line(data, null))
    normalized = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n") if b"\r" in data else data
    stream = BytesIO(normalized)

    def header() -> bytes:
        line = stream.readline()
        return line if line.isascii() else line.decode("utf-8", errors="replace").encode("utf-8")

    try:
        encoding, _ = tokenize.detect_encoding(header)
    except SyntaxError as exc:
        line = 1 + normalized.count(b"\n", 0, max(0, stream.tell() - 1))
        raise _Problem(exc.msg, line) from exc
    if encoding == "utf-8" and data.isascii():
        return
    try:
        data.decode(encoding)
    except UnicodeDecodeError as exc:
        raise _Problem(f"invalid {encoding} source", _byte_line(exc.object, exc.start)) from exc
    except (LookupError, UnicodeError) as exc:
        line = 1 + normalized.count(b"\n", 0, max(0, stream.tell() - 1))
        raise _Problem(f"invalid Python source encoding: {encoding}", line) from exc


def _read_regular(path: Path, limit: int, state: _State) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise _Problem("not a regular file")
        if info.st_size > limit:
            raise _Problem(f"file exceeds {limit} byte limit")
        if state.total_bytes + info.st_size > MAX_TOTAL_BYTES:
            raise _Abort("total input byte limit exceeded")
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise _Problem("file size changed during inspection")
    state.total_bytes += len(data)
    return data


def _compile_source(file: str, data: bytes, state: _State) -> None:
    if len(data) > MAX_SOURCE_BYTES:
        _add(state, file, 1, f"Python source exceeds {MAX_SOURCE_BYTES} byte limit")
        return
    if state.files_checked >= MAX_SOURCES:
        raise _Abort("Python source limit exceeded")
    state.files_checked += 1
    try:
        _validate_encoding(data)
        compile(data, file, "exec", dont_inherit=True)
    except _Problem as exc:
        _add(state, file, exc.line, exc.message)
    except SyntaxError as exc:
        line = exc.lineno if isinstance(exc.lineno, int) and exc.lineno > 0 else 1
        _add(state, file, line, f"Python syntax error: {exc.msg}")
    except (ValueError, OverflowError, RecursionError) as exc:
        _add(state, file, 1, f"Python compilation failed: {type(exc).__name__}")


def _entries(path: Path, state: _State) -> list[os.DirEntry[str]]:
    rows: list[os.DirEntry[str]] = []
    with os.scandir(path) as entries:
        for entry in entries:
            state.entries += 1
            if state.entries > MAX_ENTRIES:
                raise _Abort("directory entry limit exceeded")
            rows.append(entry)
    rows.sort(key=lambda entry: entry.name)
    return rows


def _is_task(path: Path) -> bool:
    try:
        return stat.S_ISREG((path / "task.toml").lstat().st_mode)
    except FileNotFoundError:
        return False


def _discover(root: Path, state: _State) -> list[Path]:
    if _is_task(root):
        return [root]
    tasks = []
    for entry in _entries(root, state):
        if entry.is_dir(follow_symlinks=False) and _is_task(Path(entry.path)):
            if len(tasks) == MAX_TASKS:
                raise _Abort("rendered task limit exceeded")
            tasks.append(Path(entry.path))
    return tasks


def _virtual_path(carrier: str, name: str) -> str:
    unsafe = not name or len(name) > MAX_VIRTUAL_PATH or "\\" in name or "::" in name
    unsafe |= PurePosixPath(name).is_absolute() or any(part in ("", ".", "..") for part in name.split("/"))
    if unsafe:
        raise _Problem("invalid embedded Python path")
    return f"{carrier}::{name}"


def _json_tables(carrier: str, value: Any, gold: bool) -> list[tuple[str, dict[str, Any]]]:
    if not isinstance(value, dict):
        raise _Problem("JSON carrier must contain an object")
    if gold and len(value) > MAX_JSON_ROLES:
        raise _Problem("JSON role table limit exceeded")
    tables = [(f"{carrier}::{role}", table) for role, table in value.items()] if gold else [(carrier, value)]
    for _, table in tables:
        if not isinstance(table, dict) or len(table) > MAX_JSON_FILES:
            raise _Problem("invalid embedded file table")
    return tables


def _embedded_source(carrier: str, name: str, value: Any, state: _State) -> None:
    virtual = _virtual_path(carrier, name)
    if not isinstance(value, str):
        _add(state, virtual, 1, "embedded Python source must be a string")
        return
    try:
        data = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        prefix = value[:exc.start]
        line = 1 + prefix.count("\n") + prefix.count("\r") - prefix.count("\r\n")
        _add(state, virtual, line, "embedded Python source is not valid UTF-8 text")
        return
    _compile_source(virtual, data, state)


def _scan_carrier(rel: str, data: bytes, gold: bool, state: _State) -> None:
    try:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _Problem("JSON carrier is not valid UTF-8", _byte_line(data, exc.start)) from exc
        value = json.loads(text)
        tables = _json_tables(rel, value, gold)
    except _Problem as exc:
        _add(state, rel, exc.line, exc.message)
        return
    except json.JSONDecodeError as exc:
        _add(state, rel, exc.lineno, f"invalid JSON: {exc.msg}")
        return
    except ValueError:
        _add(state, rel, 1, "invalid JSON value")
        return
    except RecursionError:
        _add(state, rel, 1, "JSON nesting limit exceeded")
        return
    for carrier, table in tables:
        for name, value in table.items():
            if not name.endswith(".py"):
                continue
            try:
                _embedded_source(carrier, name, value, state)
            except _Problem as exc:
                _add(state, rel, exc.line, exc.message)


def _scan_tree(root: Path, task: Path, state: _State) -> None:
    stack = [task]
    while stack:
        for entry in _entries(stack.pop(), state):
            path = Path(entry.path)
            if entry.name in SKIP_DIRS:
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(path)
                continue
            rel = path.relative_to(root).as_posix()
            carrier = path.relative_to(task).as_posix()
            if entry.is_symlink():
                _add(state, rel, 1, "symbolic link in rendered task")
                continue
            if carrier not in CARRIERS and not entry.name.endswith(".py"):
                continue
            try:
                if carrier in CARRIERS:
                    data = _read_regular(path, MAX_JSON_BYTES, state)
                    _scan_carrier(rel, data, carrier == "solution/gold.json", state)
                else:
                    _compile_source(rel, _read_regular(path, MAX_SOURCE_BYTES, state), state)
            except (_Problem, OSError) as exc:
                _add(state, rel, 1, str(exc))


def scan(root: Path) -> dict[str, Any]:
    assert root.is_dir() and not root.is_symlink()
    state = _State()
    try:
        tasks = _discover(root, state)
        if not tasks:
            _add(state, ".", 1, "no rendered task trees found")
        for task in tasks:
            before = state.files_checked
            _scan_tree(root, task, state)
            if state.files_checked == before:
                _add(state, task.relative_to(root).as_posix(), 1, "no Python sources found")
    except _Abort as exc:
        state.findings.append({"file": ".", "line": 1, "message": str(exc)})
    assert len(state.findings) <= MAX_FINDINGS
    state.findings.sort(key=lambda row: (row["file"], row["line"], row["message"]))
    return {
        "schema": SCHEMA,
        "ok": state.files_checked > 0 and not state.findings,
        "files_checked": state.files_checked,
        "findings": state.findings,
    }


def format_text(report: dict[str, Any]) -> str:
    findings = report["findings"]
    lines = [f"{row['file']}:{row['line']}: {row['message']}" for row in findings]
    lines.append(f"{report['files_checked']} Python files checked; {len(findings)} findings")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = args.suite_dir
    try:
        if not root.is_dir() or root.is_symlink():
            raise ValueError(f"not a rendered suite directory: {root}")
        report = scan(root)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and bool(report["findings"]))


def _invoke(argv: Sequence[str]) -> tuple[int, str]:
    output = StringIO()
    with redirect_stdout(output):
        try:
            status = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            status = exc.code
    return status, output.getvalue()


def _dst_inject(task: Path, marker: Path, seed: int) -> dict[str, int]:
    rng = random.Random(seed)
    (task / "tripwire.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8"
    )
    (task / "latin.py").write_bytes(b"# coding: latin-1  \xe9\nlabel = '\xe9'\n")
    bad_line = rng.randrange(3, 9)
    (task / "bad.py").write_bytes(b"pass\r\n" * (bad_line - 1) + b"# \xff\r\n")
    (task / "cookie.py").write_bytes(b"\n# coding: unknown-dst-codec\n")
    hidden_path = task / "tests/hidden.json"
    hidden = json.loads(hidden_path.read_bytes())
    assert 0 < len(hidden) <= spec.MAX_FILES
    check = rng.choice(sorted(name for name in hidden if name.endswith(".py")))
    return_line = rng.randrange(2, 9)
    hidden[check] = "\n" * (return_line - 1) + "return 0\n"
    hidden_path.write_text(canon(hidden), encoding="utf-8")
    return {"bad.py": bad_line, "cookie.py": 2, f"tests/hidden.json::{check}": return_line}


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    from . import builder, suite_api

    with tempfile.TemporaryDirectory(prefix="render-compile-dst-", dir=root) as raw:
        fixture = Path(raw)
        entry = builder.write_task(suite_api.CONTENT, "team", fixture,
                                   token_seed=builder.DEFAULT_TOKEN_SEED, overwrite=False)
        task = fixture / entry["name"]
        args = ["--suite-dir", str(task)]
        status, help_text = _invoke(["--help"])
        assert status == 0 and "--suite-dir" in help_text and "--strict" in help_text
        status, text = _invoke([*args, "--json", "--strict"])
        clean = json.loads(text)
        assert status == 0 and clean["ok"] and clean["files_checked"] > 0 and not clean["findings"]
        status, text = _invoke(["--root", str(fixture), "--json", "--strict"])
        assert status == 0 and json.loads(text)["files_checked"] == clean["files_checked"]
        marker = fixture / "executed"
        expected = _dst_inject(task, marker, 20261207)
        out = fixture / "findings.json"
        status, text = _invoke([*args, "--json", "--strict", "--out", str(out)])
        report = json.loads(text)
        assert status == 1 and not report["ok"] and out.read_bytes() == text.encode()
        assert report["files_checked"] == clean["files_checked"] + 4
        findings = report["findings"]
        assert len(findings) == len(expected) == 3
        assert {row["file"]: row["line"] for row in findings} == expected
        assert _invoke([*args, "--json"]) == (0, text)
        status, text = _invoke(args)
        assert status == 0
        for row in findings:
            assert f"{row['file']}:{row['line']}" in text and row["message"] in text
        assert not marker.exists()
        assert next(task.rglob("__pycache__"), None) is None and next(task.rglob("*.pyc"), None) is None


if __name__ == "__main__":
    raise SystemExit(main())
