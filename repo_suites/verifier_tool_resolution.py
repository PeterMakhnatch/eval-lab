from __future__ import annotations

import argparse
import errno
import json
import os
import random
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

SCHEMA = 1
MAX_TOOLS = 64
MAX_PATH_ENTRIES = 256
MAX_COMPARE_BYTES = 16 << 20
CHUNK_BYTES = 1 << 16
STATUSES = ("ok", "different_executable", "not_found", "expected_unusable")
RELATIONS = ("same_path", "symlink", "hardlink")
CANDIDATE_STATES = ("usable", "not_executable", "not_regular", "dangling", "error")
ABSENT_ERRNOS = (errno.ENOENT, errno.ENOTDIR)
ROW_FIELDS = (
    "relation", "selected", "selected_real", "path_index", "cwd_relative", "expected",
    "expected_state", "expected_real", "expected_index", "same_content",
)
DST_SEEDS = (1, 7, 42, 2024, 31337)
DST_STEPS = 16
DST_TOOL = "rs-vtr-tool"
DST_NAMES = ("git", "pytest", "python3", "run-tests.sh")
DST_FAULTS = ("none", "compare_error", "expected_denied")
DST_KINDS: dict[str, tuple[str | None, str | None, bool | None]] = {
    "absent": (None, None, None), "missing_dir": (None, None, None),
    "expected": ("usable", "same_path", None), "symlink": ("usable", "symlink", None),
    "chain": ("usable", "symlink", None), "hardlink": ("usable", "hardlink", None),
    "copy": ("usable", None, True), "other": ("usable", None, False),
    "symlink_other": ("usable", None, False), "not_executable": ("not_executable", None, None),
    "directory": ("not_regular", None, None), "dangling": ("dangling", None, None),
    "loop": ("error", None, None), "denied": ("error", None, None),
}
DST_LINKS = ("symlink", "chain", "symlink_other", "dangling", "loop")
DST_SCRIPTS = {
    "copy": ("expected", 0o755), "not_executable": ("imposter", 0o644),
    "other": ("imposter", 0o755), "denied": ("imposter", 0o755),
}


class Candidate(TypedDict):
    index: int | None
    path: str
    state: str
    errno: str | None


class Resolution(TypedDict):
    tool: str
    status: str
    relation: str | None
    expected: str
    expected_state: str
    expected_real: str | None
    expected_index: int | None
    selected: str | None
    selected_real: str | None
    path_index: int | None
    cwd_relative: bool | None
    same_content: bool | None
    candidates: list[Candidate]


class Ops(NamedTuple):
    lstat: Callable[[str], os.stat_result]
    stat: Callable[[str], os.stat_result]
    executable: Callable[[str], bool]
    same_bytes: Callable[[str, str, int], bool]


def _tool_spec(raw: str) -> tuple[str, str]:
    name, separator, expected = raw.partition("=")
    if not separator or not name or not expected:
        raise argparse.ArgumentTypeError("must be NAME=EXPECTED_PATH")
    return name, expected


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_tool_resolution",
        description=(
            "Resolve each tool on PATH from the verifier's working directory and report when "
            "the selected executable is not the expected file or a link to it."
        ),
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or input error.",
    )
    parser.add_argument(
        "--tool", dest="tools", action="append", type=_tool_spec, required=True,
        metavar="NAME=EXPECTED", help="tool and the absolute path of its expected executable",
    )
    parser.add_argument("--cwd", type=Path, help="verifier working directory (default: current)")
    parser.add_argument("--path", help="search path (default: the PATH environment variable)")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any tool has a finding")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _same_bytes(left: str, right: str, size: int) -> bool:
    assert 0 <= size <= MAX_COMPARE_BYTES
    with open(left, "rb") as one, open(right, "rb") as two:
        for _ in range(size // CHUNK_BYTES + 2):
            block = one.read(CHUNK_BYTES)
            if block != two.read(CHUNK_BYTES):
                return False
            if not block:
                return True
    raise OSError(errno.EBUSY, "file grew during comparison", left)


REAL_OPS = Ops(os.lstat, os.stat, lambda path: os.access(path, os.X_OK), _same_bytes)


def _inspect(ops: Ops, path: str) -> tuple[str, str | None, os.stat_result | None]:
    missing = "absent"
    try:
        info = ops.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            missing = "dangling"
            info = ops.stat(path)
    except OSError as exc:
        if exc.errno in ABSENT_ERRNOS:
            return missing, None, None
        return "error", errno.errorcode.get(exc.errno or 0, "UNKNOWN"), None
    if not stat.S_ISREG(info.st_mode):
        return "not_regular", None, info
    if not ops.executable(path):
        return "not_executable", None, info
    return "usable", None, info


def _scan(
    name: str, cwd: str, entries: Sequence[str], ops: Ops
) -> list[tuple[Candidate, os.stat_result | None]]:
    direct = "/" in name
    count = 1 if direct else len(entries)
    assert count <= MAX_PATH_ENTRIES
    found: list[tuple[Candidate, os.stat_result | None]] = []
    for position in range(count):
        path = os.path.join(cwd, name) if direct else os.path.join(cwd, entries[position], name)
        state, code, info = _inspect(ops, path)
        if state != "absent":
            index = None if direct else position
            row: Candidate = {"index": index, "path": path, "state": state, "errno": code}
            found.append((row, info))
    return found


def _relation(selected: str, expected: str, selected_real: str, expected_real: str) -> str:
    if os.path.normpath(selected) == os.path.normpath(expected):
        return "same_path"
    return "symlink" if selected_real == expected_real else "hardlink"


def _content_match(
    ops: Ops, selected: str, expected: str, left: os.stat_result, right: os.stat_result
) -> bool | None:
    if left.st_size != right.st_size:
        return False
    if left.st_size > MAX_COMPARE_BYTES:
        return None
    try:
        return ops.same_bytes(selected, expected, left.st_size)
    except OSError:
        return None


def _checked(row: Resolution) -> Resolution:
    usable = [item for item in row["candidates"] if item["state"] == "usable"]
    assert row["status"] in STATUSES
    assert all(item["state"] in CANDIDATE_STATES for item in row["candidates"])
    assert (row["relation"] in RELATIONS) == (row["relation"] is not None) == (row["status"] == "ok")
    assert (row["status"] == "expected_unusable") == (row["expected_state"] != "usable")
    assert (row["expected_real"] is not None) == (row["expected_state"] == "usable")
    assert row["selected"] == (usable[0]["path"] if usable else None)
    unselected = row["selected"] is None
    assert unselected == (row["selected_real"] is None) == (row["cwd_relative"] is None)
    assert (row["status"] == "not_found") == (not usable and row["expected_state"] == "usable")
    assert row["same_content"] is None or row["status"] == "different_executable"
    assert row["status"] != "ok" or row["expected_index"] == row["path_index"]
    return row


def _apply_selection(
    row: Resolution, path: str, info: os.stat_result, target: os.stat_result | None, ops: Ops
) -> None:
    real = os.path.realpath(path)
    row["selected"], row["selected_real"] = path, real
    expected_real = row["expected_real"]
    if target is None or expected_real is None:
        return
    if not os.path.samestat(info, target):
        row["status"] = "different_executable"
        row["same_content"] = _content_match(ops, path, row["expected"], info, target)
        return
    row["status"] = "ok"
    row["relation"] = _relation(path, row["expected"], real, expected_real)


def resolve_tool(
    name: str, expected: str, cwd: str, entries: Sequence[str], ops: Ops = REAL_OPS
) -> Resolution:
    assert name and os.path.isabs(expected) and os.path.isabs(cwd)
    assert len(entries) <= MAX_PATH_ENTRIES
    state, _, info = _inspect(ops, expected)
    target = info if state == "usable" else None
    found = _scan(name, cwd, entries, ops)
    usable = [
        (item, seen) for item, seen in found if seen is not None and item["state"] == "usable"
    ]
    aliases = [
        item["index"] for item, seen in usable
        if target is not None and os.path.samestat(seen, target)
    ]
    row: Resolution = {
        "tool": name, "status": "expected_unusable" if target is None else "not_found",
        "relation": None, "expected": expected, "expected_state": state,
        "expected_real": None if target is None else os.path.realpath(expected),
        "expected_index": aliases[0] if aliases else None, "selected": None,
        "selected_real": None, "path_index": None, "cwd_relative": None, "same_content": None,
        "candidates": [item for item, _ in found],
    }
    if usable:
        index = usable[0][0]["index"]
        row["path_index"] = index
        row["cwd_relative"] = not os.path.isabs(name if index is None else entries[index])
        _apply_selection(row, usable[0][0]["path"], usable[0][1], target, ops)
    return _checked(row)


def _checked_tools(tools: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    if not 0 < len(tools) <= MAX_TOOLS:
        raise ValueError(f"expected 1 to {MAX_TOOLS} tools, got {len(tools)}")
    names: set[str] = set()
    for name, expected in tools:
        if not name or name in names:
            raise ValueError(f"empty or duplicate tool name: {name!r}")
        if not os.path.isabs(expected):
            raise ValueError(f"expected executable must be an absolute path: {expected}")
        names.add(name)
    return list(tools)


def build_report(
    tools: Sequence[tuple[str, str]], cwd: Path, search_path: str, ops: Ops = REAL_OPS
) -> dict[str, Any]:
    assert isinstance(cwd, Path) and isinstance(search_path, str)
    checked = _checked_tools(tools)
    base = cwd.absolute()
    if not base.is_dir():
        raise ValueError(f"not a directory: {cwd}")
    entries = search_path.split(os.pathsep)
    if len(entries) > MAX_PATH_ENTRIES:
        raise ValueError(f"expected at most {MAX_PATH_ENTRIES} PATH entries, got {len(entries)}")
    rows = [resolve_tool(name, expected, str(base), entries, ops) for name, expected in checked]
    findings = sum(row["status"] != "ok" for row in rows)
    assert 0 <= findings <= len(rows) == len(checked)
    return {
        "schema": SCHEMA, "cwd": str(base), "path": entries, "tools": rows,
        "finding_count": findings, "ok": findings == 0,
    }


def _shown(value: Any) -> str:
    return "-" if value is None else ascii(value) if isinstance(value, str) else str(value)


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Verifier tool resolution: cwd={ascii(report['cwd'])} tools={len(report['tools'])} "
        f"path_entries={len(report['path'])} findings={report['finding_count']} {verdict}"
    ]
    for row in report["tools"]:
        fields = " ".join(f"{key}={_shown(row[key])}" for key in ROW_FIELDS)
        lines.append(f"{ascii(row['tool'])}: {row['status']} {fields}")
        lines.extend(
            f"  candidate path_index={_shown(item['index'])} path={ascii(item['path'])} "
            f"state={item['state']} errno={item['errno'] or '-'}"
            for item in row["candidates"]
        )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def _execute(args: argparse.Namespace, ops: Ops, environ: Mapping[str, str]) -> int:
    cwd = Path.cwd() if args.cwd is None else args.cwd
    search_path = environ.get("PATH", os.defpath) if args.path is None else args.path
    return _emit(args, build_report(args.tools, cwd, search_path, ops))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, REAL_OPS, os.environ)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _dst_script(path: Path, token: str, mode: int = 0o755) -> None:
    path.write_text(f"#!/bin/sh\necho {token}\n", encoding="utf-8")
    path.chmod(mode)


class _FakeWorld:
    def __init__(self, base: Path, seed: int) -> None:
        rng = random.Random(seed)
        self.name, self.fault = rng.choice(DST_NAMES), rng.choice(DST_FAULTS)
        self.base, self.cwd, self.store = base, base / "work", base / "store" / "bin"
        self.alternate = base / "store" / "alt" / self.name
        self.expected = str(self.store / self.name)
        self.denied = {self.expected} if self.fault == "expected_denied" else set()
        self.compares = 0
        self.slots: list[tuple[str, str]] = []
        for directory in (self.cwd, self.store, self.alternate.parent):
            directory.mkdir(parents=True)
        _dst_script(Path(self.expected), "expected")
        _dst_script(self.alternate, "alternate-tool")
        cwd_free = True
        for index in range(rng.randint(1, 6)):
            kind = rng.choice(tuple(DST_KINDS))
            form = rng.choice(("absolute", "relative", "dot_relative", "cwd"))
            if form == "cwd" and (not cwd_free or kind in ("expected", "missing_dir")):
                form = "relative"
            cwd_free = cwd_free and form != "cwd"
            self.slots.append((self._plant(index, kind, form, rng), kind))

    def _plant(self, index: int, kind: str, form: str, rng: random.Random) -> str:
        directory = self.cwd / f"d{index}"
        entry = f"./d{index}/" if form == "dot_relative" else f"d{index}"
        if kind == "expected":
            directory = self.store
            entry = rng.choice((str(self.store), os.path.relpath(self.store, self.cwd)))
        elif form == "cwd":
            directory, entry = self.cwd, rng.choice(("", "."))
        elif form == "absolute":
            directory = self.base / "abs" / f"d{index}"
            entry = str(directory)
        if kind not in ("expected", "missing_dir"):
            directory.mkdir(parents=True, exist_ok=True)
            self._materialize(directory / self.name, kind)
        return entry

    def _materialize(self, target: Path, kind: str) -> None:
        hop = target.with_name(f".hop-{target.name}")
        targets = (self.expected, hop.name, str(self.alternate), ".missing", target.name)
        links = dict(zip(DST_LINKS, targets, strict=True))
        if kind == "chain":
            hop.symlink_to(self.expected)
        if kind in DST_LINKS:
            target.symlink_to(links[kind])
        elif kind in DST_SCRIPTS:
            _dst_script(target, *DST_SCRIPTS[kind])
        elif kind == "hardlink":
            os.link(self.expected, target)
        elif kind == "directory":
            target.mkdir()
        if kind == "denied":
            self.denied.add(str(target))

    def ops(self) -> Ops:
        return Ops(self.lstat, os.stat, self.executable, self.same_bytes)

    def lstat(self, path: str) -> os.stat_result:
        if os.path.normpath(path) in self.denied:
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return os.lstat(path)

    def executable(self, path: str) -> bool:
        return bool(os.stat(path).st_mode & 0o111)

    def same_bytes(self, left: str, right: str, size: int) -> bool:
        self.compares += 1
        if self.fault == "compare_error":
            raise OSError(errno.EIO, "Input/output error", left)
        return _same_bytes(left, right, size)

    def model(self) -> dict[str, Any]:
        blocked = self.fault == "expected_denied"
        states = [
            "error" if blocked and kind == "expected" else DST_KINDS[kind][0]
            for _, kind in self.slots
        ]
        usable = [index for index, state in enumerate(states) if state == "usable"]
        aliases = [index for index in usable if DST_KINDS[self.slots[index][1]][1]]
        first = usable[0] if usable else None
        entry, kind = (None, "absent") if first is None else self.slots[first]
        _, relation, content = DST_KINDS[kind]
        status = "ok" if relation else "different_executable"
        if blocked or first is None:
            status = "expected_unusable" if blocked else "not_found"
        compared = status == "different_executable" and kind in ("copy", "other")
        if status != "different_executable" or (compared and self.fault == "compare_error"):
            content = None
        return {
            "status": status, "relation": relation if status == "ok" else None,
            "path_index": first, "same_content": content, "compares": int(compared),
            "cwd_relative": None if entry is None else not os.path.isabs(entry),
            "expected_index": aliases[0] if aliases and not blocked else None,
            "selected": None if entry is None else os.path.join(self.cwd, entry, self.name),
            "states": [(index, state) for index, state in enumerate(states) if state],
        }


def _dst_check(report: Mapping[str, Any], world: _FakeWorld) -> dict[str, Any]:
    model = world.model()
    row = report["tools"][0]
    context = (world.slots, world.fault, row)
    for key in sorted(model.keys() - {"states", "compares"}):
        assert row[key] == model[key], (key, model[key], context)
    assert [(item["index"], item["state"]) for item in row["candidates"]] == model["states"]
    for item in row["candidates"]:
        wanted = "ELOOP" if world.slots[item["index"]][1] == "loop" else "EACCES"
        assert item["errno"] == (wanted if item["state"] == "error" else None), context
    if row["relation"] is not None:
        aliased = row["selected_real"] == row["expected_real"]
        assert aliased == (row["relation"] != "hardlink"), context
    blocked = world.fault == "expected_denied"
    assert row["expected_state"] == ("error" if blocked else "usable"), context
    assert report["ok"] == (model["status"] == "ok") == (report["finding_count"] == 0)
    assert report["cwd"] == str(world.cwd) and len(report["path"]) == len(world.slots)
    return model


def _dst_seed(root: Path, seed: int) -> set[str]:
    seen: set[str] = set()
    for step in range(DST_STEPS):
        world = _FakeWorld(root / f"seed-{seed}" / f"step-{step}", seed * 1_000 + step)
        tools = ((world.name, world.expected),)
        search = os.pathsep.join(entry for entry, _ in world.slots)
        reports = [build_report(tools, world.cwd, search, world.ops()) for _ in range(2)]
        model = _dst_check(reports[0], world)
        assert canon(reports[0]) == canon(reports[1])
        assert world.compares == 2 * model["compares"]
        assert ("FAIL" in format_text(reports[0])) == (model["status"] != "ok")
        seen.update(f"kind:{kind}" for _, kind in world.slots)
        labels = {"fault": world.fault, "status": model["status"], "relation": model["relation"]}
        seen.update(f"{label}:{value}" for label, value in labels.items())
    return seen


def _dst_launch(name: str, cwd: Path, search: str) -> str:
    done = subprocess.run(
        [name], cwd=cwd, env={"PATH": search}, stdin=subprocess.DEVNULL, capture_output=True,
        timeout=10.0, check=True,
    )
    return done.stdout.decode("ascii").strip()


def _dst_row(name: str, expected: Path, cwd: Path, search: str) -> Resolution:
    return build_report(((name, str(expected)),), cwd, search)["tools"][0]


def _dst_real(root: Path) -> None:
    store, work, clean, links = (root / part for part in ("store", "work", "clean", "links"))
    for directory in (store, work, clean, links):
        directory.mkdir()
    expected = store / DST_TOOL
    _dst_script(expected, "expected")
    _dst_script(work / DST_TOOL, "imposter")
    (links / DST_TOOL).symlink_to(expected)
    search = os.pathsep.join((".", str(links), str(store)))
    row = _dst_row(DST_TOOL, expected, work, search)
    assert row["status"] == "different_executable" and row["same_content"] is False, row
    assert (row["path_index"], row["expected_index"], row["cwd_relative"]) == (0, 1, True), row
    assert _dst_launch(DST_TOOL, work, search) == "imposter"
    row = _dst_row(DST_TOOL, expected, clean, search)
    assert (row["status"], row["relation"], row["path_index"]) == ("ok", "symlink", 1), row
    assert row["cwd_relative"] is False and row["selected_real"] == row["expected_real"]
    assert _dst_launch(DST_TOOL, clean, search) == "expected"
    (work / DST_TOOL).chmod(0o644)
    row = _dst_row(DST_TOOL, expected, work, search)
    assert row["status"] == "ok" and row["candidates"][0]["state"] == "not_executable", row
    assert _dst_launch(DST_TOOL, work, search) == "expected"
    (work / DST_TOOL).chmod(0o755)


def _dst_edges(root: Path) -> None:
    store, work, clean = (root / part for part in ("store", "work", "clean"))
    expected, local = store / DST_TOOL, work / DST_TOOL
    row = _dst_row(DST_TOOL, expected, work, os.pathsep + str(store))
    assert row["status"] == "different_executable" and row["selected"] == str(local), row
    assert (row["path_index"], row["expected_index"], row["cwd_relative"]) == (0, 1, True), row
    row = _dst_row(f"./{DST_TOOL}", local, work, str(store))
    assert (row["status"], row["relation"], row["path_index"]) == ("ok", "same_path", None), row
    assert row["cwd_relative"] is True and row["expected_index"] is None
    assert _dst_row(f"./{DST_TOOL}", local, clean, str(store))["status"] == "not_found"
    assert _dst_row(str(expected), local, clean, "")["cwd_relative"] is False
    row = _dst_row(DST_TOOL, store / "gone", work, str(store))
    assert (row["status"], row["expected_state"]) == ("expected_unusable", "absent"), row
    assert row["selected"] == str(expected) and row["expected_index"] is None
    assert _dst_row(DST_TOOL, expected, work, str(clean))["status"] == "not_found"
    left, right = root / "blob-left", root / "blob-right"
    left.write_bytes(b"x" * CHUNK_BYTES)
    right.write_bytes(b"x" * (CHUNK_BYTES - 1) + b"y")
    same = [_same_bytes(str(left), str(other), CHUNK_BYTES) for other in (left, right)]
    assert same == [True, False]


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_usage(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--tool" in output and "--strict" in output and errors == ""
    spec = f"{DST_TOOL}={root / 'store' / DST_TOOL}"
    invalid = (
        (), ("--tool", DST_TOOL), ("--tool", "=/bin/sh"), ("--tool", f"{DST_TOOL}="),
        ("--tool", f"{DST_TOOL}=bin/tool"), ("--tool", spec, "--tool", spec),
        ("--tool", spec, "--cwd", str(root / "missing")),
        ("--tool", spec, "--cwd", str(root), "--path", os.pathsep * MAX_PATH_ENTRIES),
        tuple(arg for index in range(MAX_TOOLS + 1) for arg in ("--tool", f"t{index}=/bin/sh")),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args(("--tool", spec))
    assert args.tools == [(DST_TOOL, str(root / "store" / DST_TOOL))]
    assert args.cwd is None and args.path is None and args.out is None
    assert not args.strict and not args.json


def _dst_cli(root: Path) -> None:
    store, work, clean = (root / part for part in ("store", "work", "clean"))
    spec = f"{DST_TOOL}={store / DST_TOOL}"
    base = ("--tool", spec, "--path", os.pathsep.join((".", str(store))))
    passing = (*base, "--cwd", str(clean))
    failing = (*base, "--cwd", str(work))
    code, output, errors = _capture(lambda: main((*passing, "--json", "--strict")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["ok"]
    target = root / "nested" / "resolution.json"
    code, output, errors = _capture(lambda: main((*failing, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    written = target.read_text(encoding="utf-8")
    assert written == canon(json.loads(written)) + "\n" and not json.loads(written)["ok"]
    for flags, expected in (((), 0), (("--strict",), 1), (("--strict", "--json"), 1)):
        code, output, errors = _capture(lambda flags=flags: main((*failing, *flags)))
        assert code == expected and errors == "" and "different_executable" in output
    code, output, errors = _capture(lambda: main(failing))
    assert output.startswith("Verifier tool resolution:") and "findings=1 FAIL" in output
    args = build_parser().parse_args(("--tool", spec, "--cwd", str(clean), "--json"))
    for environ, status in (({"PATH": str(store)}, "ok"), ({}, "not_found")):
        code, output, errors = _capture(lambda environ=environ: _execute(args, REAL_OPS, environ))
        assert code == 0 and errors == "" and json.loads(output)["tools"][0]["status"] == status


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-verifier-tool-dst-", dir=root) as raw:
        scratch = Path(raw).absolute()
        seen: set[str] = set()
        for seed in DST_SEEDS:
            seen.update(_dst_seed(scratch / "sim", seed))
        wanted = {
            *(f"kind:{kind}" for kind in DST_KINDS), *(f"fault:{fault}" for fault in DST_FAULTS),
            *(f"status:{status}" for status in STATUSES),
            *(f"relation:{relation}" for relation in (*RELATIONS, None)),
        }
        assert seen == wanted, sorted(wanted ^ seen)
        _dst_real(scratch)
        _dst_edges(scratch)
        _dst_usage(scratch)
        _dst_cli(scratch)


if __name__ == "__main__":
    raise SystemExit(main())
