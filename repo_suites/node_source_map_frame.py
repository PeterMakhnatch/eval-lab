from __future__ import annotations

import argparse
import base64
import errno
import hashlib
import itertools
import json
import random
import re
import shlex
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote, unquote

from . import typescript_typecheck_sentinel as sentinel
from .rt_common import canon

SCHEMA = 1
DEFAULT_TIMEOUT = 300.0
MIN_TIMEOUT, MAX_TIMEOUT = sentinel.MIN_TIMEOUT, sentinel.MAX_TIMEOUT
SCRATCH_NAME, SCRATCH_MARK = sentinel.SCRATCH_NAME, sentinel.SCRATCH_MARK
MAX_SOURCE_BYTES = 4 << 20
MAX_BUNDLE_BYTES = 64 << 20
MAX_MAP_BYTES = 128 << 20
MAX_STACK_LINES = 100_000
MAX_VLQ_SHIFT = 60
WORK_PREFIX = ".node-source-map-frame-"
DEFAULT_NODE = "node --enable-source-maps"
DEFAULT_MARKER = "@source-map-frame"
TOKEN_PREFIX = "node-source-map-frame-"
BASE64_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
BASE64_DIGITS = {char: index for index, char in enumerate(BASE64_CHARS)}
MAP_URL_RE = re.compile(r"^[ \t]*//[#@][ \t]*sourceMappingURL=(\S+)[ \t]*\r?$", re.MULTILINE)
DATA_URL_RE = re.compile(r"^data:application/json[^,]*;base64,(.+)$", re.DOTALL)
ODD_TERMINATOR_RE = re.compile("\r(?!\n)|[\u2028\u2029]")
FRAME_RE = re.compile(r"^\s+at (?:.*? \()?(?P<file>[^()]+?):(?P<line>\d+):(?P<column>\d+)\)?\s*$")
SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+://")
MAP_STATUSES = ("unchecked", "absent", "unreferenced", "unreadable", "inline", "file")
STATUSES = ("ok", "frame_unmapped", "frame_wrong_file", "frame_wrong_line", "frame_missing",
            "throw_not_reached", "bundle_failed", "bundle_missing", "timeout", "launch_failed")
Runner = Callable[[Sequence[str], Path, float], tuple[int | None, str]]
Row = dict[str, Any]


class Config(NamedTuple):
    project: Path
    source: str
    marker: str
    bundle: tuple[str, ...]
    entry: str
    node: tuple[str, ...]
    work: Path
    timeout: float


class Target(NamedTuple):
    scratch: Path
    source: str
    entry: str
    line: int
    token: str


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.node_source_map_frame",
        description="Copy a TypeScript project to a scratch directory, put a throw on the marked line, bundle it, "
        "run the bundle with Node, and require the first stack frame to name the original file and line. "
        "A source map that only exists does not pass.",
        epilog="Exit codes: 0 report written, 1 finding with --strict, 2 usage or probe error.",
    )
    add = parser.add_argument
    add("--project", type=Path, default=Path("."), metavar="DIR", help="project root; it is never modified (default: .)")
    add("--source", required=True, metavar="REL", help="project-relative TypeScript file that holds the marker")
    add("--marker", default=DEFAULT_MARKER, metavar="TEXT", help="text on exactly 1 line of SOURCE that holds only a // comment (default: %(default)s)")
    add("--bundle", required=True, metavar="CMD", help="bundler command run in the scratch copy; it must write ENTRY")
    add("--entry", required=True, metavar="REL", help="project-relative bundled JavaScript file that Node runs")
    add("--node", default=DEFAULT_NODE, metavar="CMD", help="Node command; ENTRY is added as the last argument (default: %(default)s)")
    add("--timeout", type=sentinel._timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS", help=f"limit for each command, in [{MIN_TIMEOUT}, {MAX_TIMEOUT}] (default: %(default)s)")
    add("--work", type=Path, default=Path(tempfile.gettempdir()), metavar="DIR", help="existing directory outside the project for the scratch copy (default: system temp)")
    add("--strict", action="store_true", help="exit 1 when the status is not ok")
    add("--json", action="store_true", help="emit canonical JSON")
    add("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def throw_token(source: str) -> str:
    return TOKEN_PREFIX + hashlib.sha256(source.encode("utf-8")).hexdigest()[:8]


def plant_throw(text: str, marker: str, token: str, source: str) -> tuple[int, str]:
    assert marker and token.startswith(TOKEN_PREFIX)
    if ODD_TERMINATOR_RE.search(text):
        raise ValueError(f"{source} has a line terminator that is not LF or CRLF")
    lines = text.split("\n")
    hits = [index for index, line in enumerate(lines) if marker in line]
    if len(hits) != 1:
        raise ValueError(f"{source} must hold the marker {marker} on exactly 1 line, found {len(hits)}")
    comment = lines[hits[0]].lstrip()
    if not comment.startswith("//"):
        raise ValueError(f"{source}:{hits[0] + 1}: the marked line must hold only a // comment")
    lines[hits[0]] = f'{lines[hits[0]][: -len(comment)]}throw new Error("{token}"); {comment}'
    return hits[0] + 1, "\n".join(lines)


def _read_bounded(path: Path, limit: int) -> bytes | None:
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError:
        return None
    return data if len(data) <= limit else None


def classify(file: str, base: Path, target: Target) -> str:
    pairs = (("source", target.source), ("bundle", target.entry))
    plain = unquote(file[7:]) if file.startswith("file://") else file
    if SCHEME_RE.match(plain) is None:
        try:
            resolved = (base / plain).resolve()
            return next((kind for kind, rel in pairs if resolved == (target.scratch / rel).resolve()), "other")
        except (OSError, RuntimeError, ValueError):
            return "other"
    parts = [part for part in SCHEME_RE.sub("", plain).split("/") if part not in ("", ".")]
    return next((kind for kind, rel in pairs if parts[-(rel.count("/") + 1):] == rel.split("/")), "other")


def find_frame(output: str, token: str) -> tuple[bool, tuple[str, int, int] | None]:
    lines = output.splitlines()[:MAX_STACK_LINES]
    needle = f"Error: {token}"
    start = next((index for index, line in enumerate(lines) if needle in line), None)
    if start is None:
        return False, None
    match = FRAME_RE.match(lines[start + 1]) if start + 1 < len(lines) else None
    return True, (match["file"], int(match["line"]), int(match["column"])) if match else None


def mapped_lines(mappings: str, wanted: frozenset[int]) -> set[int] | None:
    assert len(mappings) <= MAX_MAP_BYTES
    state = [0, 0, 0, 0, 0]
    field = value = shift = 0
    lines: set[int] = set()
    for char in itertools.chain(mappings, ";"):
        if char in ",;":
            if shift or field in (2, 3):
                return None
            if field >= 4 and state[1] in wanted:
                lines.add(state[2])
            field = 0
            state[0] = 0 if char == ";" else state[0]
            continue
        digit = BASE64_DIGITS.get(char)
        if digit is None or field > 4:
            return None
        value |= (digit & 31) << shift
        shift = shift + 5 if digit & 32 else 0
        if shift > MAX_VLQ_SHIFT:
            return None
        if not shift:
            state[field] += -(value >> 1) if value & 1 else value >> 1
            field, value = field + 1, 0
    return lines


def _load_map(bundle: Path) -> tuple[str, Any]:
    data = _read_bounded(bundle, MAX_BUNDLE_BYTES)
    urls = MAP_URL_RE.findall(data.decode("utf-8", "replace")) if data is not None else []
    if data is None or not urls:
        orphan = bundle.with_name(bundle.name + ".map").is_file()
        return ("unreadable" if data is None else "unreferenced" if orphan else "absent"), None
    inline = DATA_URL_RE.match(urls[-1])
    try:
        if inline is not None:
            return "inline", json.loads(base64.b64decode(inline[1], validate=True))
        raw = _read_bounded(bundle.parent / unquote(urls[-1]), MAX_MAP_BYTES)
        return ("unreadable", None) if raw is None else ("file", json.loads(raw))
    except (ValueError, RecursionError):
        return "unreadable", None


def inspect_map(target: Target) -> Row:
    bundle = target.scratch / target.entry
    status, data = _load_map(bundle)
    info: Row = {"status": status, "lists_source": None, "maps_marked_line": None}
    if status not in ("inline", "file"):
        return info
    sources, mappings = (data.get("sources"), data.get("mappings")) if isinstance(data, dict) else (None, None)
    if not isinstance(sources, list) or not isinstance(mappings, str):
        return {**info, "status": "unreadable"}
    root = data["sourceRoot"] if isinstance(data.get("sourceRoot"), str) else ""
    wanted = frozenset(index for index, name in enumerate(sources)
                       if classify(root + str(name), bundle.parent, target) == "source")
    lines = mapped_lines(mappings, wanted) if wanted else set()
    return {**info, "lists_source": bool(wanted),
            "maps_marked_line": None if lines is None else target.line - 1 in lines}


def _run_step(runner: Runner, name: str, argv: Sequence[str], cwd: Path, timeout: float) -> tuple[Row, str]:
    try:
        code, output = runner(argv, cwd, timeout)
    except OSError as exc:
        return {"name": name, "exit": None, "status": "launch_failed", "detail": sentinel._errno_name(exc)}, ""
    detail = sentinel._detail(sentinel._scrub(output, cwd))
    return {"name": name, "exit": code, "status": "timeout" if code is None else "exited", "detail": detail}, output


def _probe(config: Config, runner: Runner, target: Target, planted: str) -> tuple[list[Row], Row, Row | None, bool]:
    scratch, bundle = target.scratch, target.scratch / target.entry
    (scratch / target.source).write_bytes(planted.encode("utf-8"))
    bundle.unlink(missing_ok=True)
    step, _ = _run_step(runner, "bundle", config.bundle, scratch, config.timeout)
    if step["exit"] != 0 or not bundle.is_file():
        return [step], {"status": "unchecked", "lists_source": None, "maps_marked_line": None}, None, False
    info = inspect_map(target)
    run, output = _run_step(runner, "node", (*config.node, target.entry), scratch, config.timeout)
    reached, location = find_frame(output, target.token)
    if run["status"] != "exited" or location is None:
        return [step, run], info, None, reached
    file, line, column = location
    shown = sentinel._scrub("file://" + unquote(file[7:]) if file.startswith("file://") else file, scratch)
    kind = classify(file, scratch, target)
    return [step, run], info, {"file": shown[: sentinel.MAX_DETAIL], "line": line, "column": column, "kind": kind}, reached


def verdict(steps: Sequence[Row], info: Row, frame: Row | None, reached: bool, line: int) -> tuple[str, str | None]:
    assert 1 <= len(steps) <= 2 and [row["name"] for row in steps] == ["bundle", "node"][: len(steps)]
    last = steps[-1]
    if last["status"] == "launch_failed":
        return "launch_failed", f"{last['name']}:{last['detail']}"
    if last["status"] == "timeout":
        return "timeout", last["name"]
    if len(steps) == 1:
        return ("bundle_failed", f"exit_{last['exit']}") if last["exit"] != 0 else ("bundle_missing", None)
    if not reached:
        return "throw_not_reached", f"exit_{last['exit']}"
    if frame is None:
        return "frame_missing", None
    if frame["kind"] != "source":
        return ("frame_unmapped" if frame["kind"] == "bundle" else "frame_wrong_file"), f"map_{info['status']}"
    if frame["line"] != line:
        return "frame_wrong_line", f"line_{frame['line']}_expected_{line}"
    return "ok", None


def _check_config(config: Config) -> tuple[Path, str]:
    if not MIN_TIMEOUT <= config.timeout <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]: {config.timeout}")
    if not config.bundle or not config.node:
        raise ValueError("the bundle and node commands must not be empty")
    if not config.marker.strip() or "\n" in config.marker or "\r" in config.marker:
        raise ValueError("--marker must be text on 1 line")
    entry = Path(config.entry)
    excluded = any(part in sentinel.EXCLUDED_DIRS for part in entry.parts)
    if not config.entry or entry.is_absolute() or ".." in entry.parts or excluded:
        raise ValueError(f"--entry must be a relative path inside the project: {config.entry}")
    for label, path in (("project", config.project), ("work", config.work)):
        if not path.is_dir():
            raise ValueError(f"{label} directory does not exist: {path}")
    project = config.project.resolve()
    if config.work.resolve().is_relative_to(project):
        raise ValueError(f"work directory must be outside the project: {config.work}")
    return project, entry.as_posix()


def build_report(config: Config, runner: Runner = sentinel._run_real) -> Row:
    project, entry = _check_config(config)
    source = sentinel._validate_source(project, config.source)
    data = _read_bounded(project / source, MAX_SOURCE_BYTES)
    if data is None:
        raise ValueError(f"cannot read {source}, or it has more than {MAX_SOURCE_BYTES} bytes")
    token = throw_token(source)
    line, planted = plant_throw(data.decode("utf-8"), config.marker, token, source)
    base = Path(tempfile.mkdtemp(prefix=WORK_PREFIX, dir=config.work)).resolve()
    try:
        target = Target(base / SCRATCH_NAME, source, entry, line, token)
        sentinel._copy_tree(project, target.scratch)
        steps, info, frame, reached = _probe(config, runner, target, planted)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    status, cause = verdict(steps, info, frame, reached, line)
    assert status in STATUSES and info["status"] in MAP_STATUSES and (status != "ok" or frame is not None)
    unchanged = _read_bounded(project / source, MAX_SOURCE_BYTES) == data
    return {
        "schema": SCHEMA, "project": str(project), "source": source, "marker": config.marker,
        "marked_line": line, "entry": entry, "bundle": list(config.bundle), "node": list(config.node),
        "timeout_seconds": config.timeout, "steps": steps, "map": info, "frame": frame,
        "status": status, "cause": cause, "original_unchanged": unchanged, "cleaned": not base.exists(),
        "ok": status == "ok" and unchanged,
    }


def format_text(report: Mapping[str, Any]) -> str:
    frame, info = report["frame"], report["map"]
    where = f"{frame['file']}:{frame['line']}:{frame['column']} kind={frame['kind']}" if frame else "-"
    lines = [
        f"Node source map frame: source={report['source']}:{report['marked_line']} status={report['status']} "
        f"cause={report['cause'] or '-'} {'PASS' if report['ok'] else 'FAIL'}",
        f"project={ascii(report['project'])} entry={report['entry']} frame={ascii(where)} "
        f"original_unchanged={report['original_unchanged']} cleaned={report['cleaned']}",
        f"map: status={info['status']} lists_source={info['lists_source']} maps_marked_line={info['maps_marked_line']}",
    ]
    for row in report["steps"]:
        lines.append(f"step={row['name']}: {row['status']} exit={row['exit']} detail={row['detail'] or '-'}")
    return "\n".join(lines)


def _execute(args: argparse.Namespace, runner: Runner) -> int:
    bundle, node = sentinel._command(args.bundle, "--bundle"), sentinel._command(args.node, "--node")
    config = Config(args.project, args.source, args.marker, bundle, args.entry, node, args.work, args.timeout)
    report = build_report(config, runner)
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, sentinel._run_real)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


DST_SEEDS = (5, 19, 2026)
DST_STEPS = 20
DST_SHIFT = 2
DST_ENTRY = "dist/app.js"
DST_BUNDLED = ("src/main.ts", "src/lib/boom.ts")
DST_MARKS = (("src/lib/boom.ts", DEFAULT_MARKER, 4), ("src/main.ts", "@frame-main", 2))
DST_EXPECTED: dict[str, tuple[str, str | None]] = {
    "none": ("ok", None), "inline": ("ok", None), "webpack": ("ok", None), "caught": ("ok", None),
    "no_flag": ("frame_unmapped", "map_file"), "unreferenced": ("frame_unmapped", "map_unreferenced"),
    "absent": ("frame_unmapped", "map_absent"), "corrupt": ("frame_unmapped", "map_unreadable"),
    "stale": ("frame_wrong_line", None), "intermediate": ("frame_wrong_file", "map_file"),
    "no_frames": ("frame_missing", None), "swallowed": ("throw_not_reached", "exit_0"),
    "bundle_broken": ("bundle_failed", "exit_1"), "bundle_noop": ("bundle_missing", None),
    "bundle_hang": ("timeout", "bundle"), "node_hang": ("timeout", "node"),
    "launch_bundle": ("launch_failed", "bundle:ENOENT"), "launch_node": ("launch_failed", "node:EACCES"),
}
DST_FAULTS = tuple(sorted(DST_EXPECTED))
DST_NO_BUNDLE = frozenset({"bundle_broken", "bundle_noop", "bundle_hang", "launch_bundle"})
DST_NO_MAP = {"unreferenced": "unreferenced", "absent": "absent", "corrupt": "unreadable"}
DST_UNMAPPED = frozenset({"no_flag", *DST_NO_MAP})
DST_NO_FRAME = DST_NO_BUNDLE | {"launch_node", "node_hang", "swallowed", "no_frames"}
ESBUILD_MAPPINGS = (";;;;;;;;;;;;;;;;;;;AAAA;AAAA;AAAA;AAAA;AAAA;;;ACAO,SAAS,KAAK,GAAmB;AACtC,QAAM,IAAY,IAAI;"
                    "AAEtB,QAAM,IAAI,MAAM,2BAA2B;AAC7C;;;ADFO,SAAS,OAAa;AAC3B,OAAK,CAAC;AACR;AACA,KAAK;")
NODE_STACK = ('/tmp/p/src/lib/boom.ts:4\n  throw new Error("{token}"); // @source-map-frame\n  ^\n\n\nError: {token}\n'
              "    at fail (/tmp/p/src/lib/boom.ts:4:9)\n    at main (/tmp/p/src/index.ts:4:3)\n\nNode.js v22.11.0\n")
FAKE_TOOL = (
    "import pathlib, sys\n"
    "source, bundle = pathlib.Path('src/lib/boom.ts').resolve(), pathlib.Path('dist/app.js').resolve()\n"
    "if sys.argv[1] == 'bundle':\n"
    "    bundle.write_bytes(source.read_bytes() + b'//# sourceMappingURL=app.js.map\\n')\n"
    "    bundle.with_name('app.js.map').write_text(sys.argv[2], encoding='utf-8')\n"
    "    sys.exit(0)\n"
    "row = 1 + bundle.read_bytes().split(b'throw new Error(')[0].count(b'\\n')\n"
    "shown = source if '--enable-source-maps' in sys.argv else bundle\n"
    "sys.exit(f'Error: {sys.argv[2]}\\n    at fail ({shown}:{row}:9)')\n"
)


def _vlq(value: int) -> str:
    number = (-value << 1) | 1 if value < 0 else value << 1
    count = max(1, -(-number.bit_length() // 5))
    assert count <= MAX_VLQ_SHIFT // 5 + 1
    return "".join(BASE64_CHARS[(number >> 5 * index & 31) | (32 if index < count - 1 else 0)] for index in range(count))


class _FakeToolchain:
    def __init__(self, fault: str, seed: int, project: Path, source: str) -> None:
        assert fault in DST_EXPECTED and source in DST_BUNDLED
        self.fault, self.rng, self.project, self.source = fault, random.Random(seed), project, source
        self.calls, self.start = 0, 0

    def run(self, argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int | None, str]:
        assert cwd.name == SCRATCH_NAME and cwd != self.project and timeout >= MIN_TIMEOUT
        assert (cwd / "node_modules").is_symlink() and not (cwd / ".git").exists()
        self.calls += 1
        assert self.calls == (1 if argv[0] == "bundle" else 2) and argv[-1] in ("bundle", DST_ENTRY)
        return self._bundle(cwd) if argv[0] == "bundle" else self._node(argv, cwd)

    def _bundle(self, cwd: Path) -> tuple[int | None, str]:
        assert not (cwd / DST_ENTRY).exists()
        if self.fault == "launch_bundle":
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", "bundle")
        if self.fault in DST_NO_BUNDLE:
            return {"bundle_hang": (None, "building"), "bundle_noop": (0, "up to date")}.get(
                self.fault, (1, f'{cwd}/src/main.ts: error: Could not resolve "./missing"'))
        shift = DST_SHIFT if self.fault == "stale" else 0
        body = [f"// bundle header {index}" for index in range(self.rng.randrange(1, 40))]
        groups, previous = [""] * len(body), (0, 0, 0)
        for index, rel in enumerate(DST_BUNDLED):
            self.start = len(body) if rel == self.source else self.start
            for number, text in enumerate((cwd / rel).read_bytes().decode("utf-8").split("\n")[:-1]):
                current = (index, number + shift, len(text) - len(text.lstrip()))
                deltas = (current[2], *(new - old for new, old in zip(current, previous, strict=True)))
                groups.append("".join(_vlq(value) for value in deltas))
                previous = current
                body.append(text)
        prefix = {"webpack": "webpack://app/./", "intermediate": "../build/"}.get(self.fault, "../")
        document = canon({"version": 3, "sources": [prefix + rel for rel in DST_BUNDLED], "mappings": ";".join(groups)})
        url = "app.js.map"
        if self.fault == "inline":
            url = "data:application/json;base64," + base64.b64encode(document.encode("utf-8")).decode("ascii")
        elif self.fault != "absent":
            cut = len(document) // 2 if self.fault == "corrupt" else len(document)
            (cwd / (DST_ENTRY + ".map")).write_text(document[:cut], encoding="utf-8")
        tail = [] if self.fault in ("absent", "unreferenced") else [f"//# sourceMappingURL={url}"]
        (cwd / DST_ENTRY).write_bytes("\n".join([*body, *tail, ""]).encode("utf-8"))
        return 0, f"{DST_ENTRY} {len(body)} lines"

    def _node(self, argv: Sequence[str], cwd: Path) -> tuple[int | None, str]:
        if self.fault == "launch_node":
            raise PermissionError(errno.EACCES, "Permission denied", argv[0])
        if self.fault in ("node_hang", "swallowed"):
            return (None, "") if self.fault == "node_hang" else (0, "handled\n")
        token = throw_token(self.source)
        lines = (cwd / DST_ENTRY).read_bytes().decode("utf-8").split("\n")
        row = next(index for index, text in enumerate(lines) if f'throw new Error("{token}"); //' in text)
        column = lines[row].index("new Error") + 1
        raw = "file://" + quote(str(cwd / DST_ENTRY)) if self.rng.random() < 0.5 else str(cwd / DST_ENTRY)
        line = row - self.start + 1 + (DST_SHIFT if self.fault == "stale" else 0)
        shown = {"webpack": f"webpack://app/{self.source}",
                 "intermediate": str(cwd / "build" / self.source)}.get(self.fault, str(cwd / self.source))
        if "--enable-source-maps" not in argv or self.fault in DST_UNMAPPED:
            shown, line = raw, row + 1
        head = f"{shown}:{line}\n{lines[row]}\n  ^\n\nError: {token}"
        noise = f"(node:{self.rng.randrange(1000, 9999)}) Warning: seeded\n" * self.rng.randrange(3)
        if self.fault == "no_frames":
            return 1, f"{noise}[{head}]\n\nNode.js v22.11.0\n"
        stack = f"    at fail ({shown}:{line}:{column})\n    at main ({raw}:{row + 5}:3)"
        return (0 if self.fault == "caught" else 1), f"{noise}{head}\n{stack}\n\nNode.js v22.11.0\n"


def _make_project(root: Path) -> Path:
    project = root / "app"
    files = {
        "src/main.ts": 'import { fail } from "./lib/boom";\n// @frame-main\nexport const run = fail(2);\n',
        "src/lib/boom.ts": "export function fail(n: number): number {\n  const m: number = n * 2;\n"
        "  if (m < 0) return m;\n  // @source-map-frame\r\n  return m;\n}\n",
        "src/types.d.ts": "// @source-map-frame\ndeclare const marked: string;\n",
        "src/odd.ts": "// @twice\nexport const odd = 1; // @trailing\n// @twice\n",
        "node_modules/dep/index.js": "module.exports = 1;\n",
        "dist/app.js": "console.log('stale bundle');\n//# sourceMappingURL=app.js.map\n",
        ".git/HEAD": "ref: refs/heads/main\n",
    }
    for rel, text in files.items():
        (project / rel).parent.mkdir(parents=True, exist_ok=True)
        (project / rel).write_bytes(text.encode("utf-8"))
    return project.resolve()


def _dst_check(report: Mapping[str, Any], fault: str, work: Path, line: int) -> None:
    status, cause = DST_EXPECTED[fault]
    cause = f"line_{line + DST_SHIFT}_expected_{line}" if fault == "stale" else cause
    assert (report["status"], report["cause"]) == (status, cause), (fault, report["status"], report["cause"])
    assert report["ok"] == (status == "ok") and report["cleaned"] and report["original_unchanged"]
    assert report["marked_line"] == line and len(report["steps"]) == (1 if fault in DST_NO_BUNDLE else 2)
    assert not any(work.iterdir()) and json.loads(canon(report)) == report and str(work) not in canon(report)
    listed = None if fault in DST_NO_MAP or fault in DST_NO_BUNDLE else fault != "intermediate"
    mapped = line - 1 >= DST_SHIFT if fault == "stale" else listed
    default = "unchecked" if fault in DST_NO_BUNDLE else "inline" if fault == "inline" else "file"
    expected = {"status": DST_NO_MAP.get(fault, default), "lists_source": listed, "maps_marked_line": mapped}
    assert report["map"] == expected, (fault, report["map"])
    frame = report["frame"]
    kind = "bundle" if fault in DST_UNMAPPED else "other" if fault == "intermediate" else "source"
    prefixes = (SCRATCH_MARK + "/", "file://" + SCRATCH_MARK + "/", "webpack://app/src/")
    assert (frame is None) == (fault in DST_NO_FRAME), (fault, frame)
    assert frame is None or (frame["kind"] == kind and frame["file"].startswith(prefixes)), (fault, frame)
    assert frame is None or kind != "source" or (frame["line"] == line) == (fault != "stale"), (fault, frame)
    text = format_text(report)
    assert text.count("\n") == len(report["steps"]) + 2 and report["status"] in text


def _dst_seed(root: Path, project: Path, seed: int) -> set[str]:
    rng = random.Random(seed)
    work = root / f"seed-{seed}"
    work.mkdir(parents=True)
    seen: set[str] = set()
    for step in range(DST_STEPS):
        fault = DST_FAULTS[(seed + step) % len(DST_FAULTS)] if step < len(DST_FAULTS) else rng.choice(DST_FAULTS)
        source, marker, line = rng.choice(DST_MARKS)
        node = ("node",) if fault == "no_flag" else ("node", "--enable-source-maps")
        timeout = rng.choice((MIN_TIMEOUT, 1.0, DEFAULT_TIMEOUT))
        config = Config(project, source, marker, ("bundle",), DST_ENTRY, node, work, timeout)
        world = _FakeToolchain(fault, seed * 1000 + step, project, source)
        first = build_report(config, world.run)
        _dst_check(first, fault, work, line)
        replay = _FakeToolchain(fault, seed * 1000 + step, project, source)
        assert canon(build_report(config, replay.run)) == canon(first) and world.calls == replay.calls
        seen.add(fault)
    return seen


def _dst_parsers() -> None:
    assert mapped_lines(ESBUILD_MAPPINGS, frozenset({1})) == {0, 1, 3, 4}
    assert mapped_lines(ESBUILD_MAPPINGS, frozenset({0})) == {0, 2, 3, 4, 5}
    assert mapped_lines(ESBUILD_MAPPINGS, frozenset()) == set() == mapped_lines("", frozenset({0}))
    assert all(mapped_lines(bad, frozenset({0})) is None for bad in ("A!AA", "AAAg", "AAA", "AAAAAA", "g" * 14))
    assert all(mapped_lines(_vlq(value) + "AAA", frozenset({0})) == {0} for value in (0, -1, 15, 16, -(2**40)))
    token = throw_token("src/lib/boom.ts")
    assert find_frame(NODE_STACK.format(token=token), token) == (True, ("/tmp/p/src/lib/boom.ts", 4, 9))
    assert find_frame(NODE_STACK.format(token=token), throw_token("other.ts")) == (False, None)
    esm = f"Error: {token}\n    at file:///tmp/p/dist/a.mjs:11:1\n"
    assert find_frame(esm, token) == (True, ("file:///tmp/p/dist/a.mjs", 11, 1))
    assert find_frame(f'  throw new Error("{token}");\n', token) == (False, None)
    assert find_frame(f"Error: {token}\n", token) == (True, None)
    planted = f'a();\r\n  throw new Error("{token}"); // @here\r\nb();\n'
    assert plant_throw("a();\r\n  // @here\r\nb();\n", "@here", token, "a.ts") == (2, planted)


def _dst_real(root: Path, project: Path) -> None:
    work, script, source = root / "real", root / "fake_tool.py", DST_MARKS[0][0]
    work.mkdir()
    script.write_text(FAKE_TOOL, encoding="utf-8")
    tool = (sys.executable, "-S", str(script))
    document = canon({"version": 3, "sources": ["../" + source], "mappings": "AAAA" + ";AACA" * 5})
    base = ("--project", str(project), "--work", str(work), "--source", source, "--entry", "./" + DST_ENTRY,
            "--json", "--strict", "--timeout", "30", "--bundle", shlex.join((*tool, "bundle", document)))
    for flags, expected, status in ((("--enable-source-maps",), 0, "ok"), ((), 1, "frame_unmapped")):
        node = shlex.join((*tool, "node", throw_token(source), *flags))
        code, output, errors = sentinel._capture(lambda node=node: main((*base, "--node", node)))
        report = json.loads(output)
        assert code == expected and errors == "" and report["status"] == status and report["cleaned"]
        assert report["map"] == {"status": "file", "lists_source": True, "maps_marked_line": True}
        assert report["frame"]["line"] == 4 and report["entry"] == DST_ENTRY and not any(work.iterdir())
    code, output, errors = sentinel._capture(lambda: main((*base, "--bundle", str(root / "missing-bundler"))))
    assert code == 1 and errors == "" and json.loads(output)["cause"] == "bundle:ENOENT"


def _dst_cli(root: Path, project: Path) -> None:
    code, output, errors = sentinel._capture(lambda: main(("--help",)))
    assert code == 0 and "--bundle" in output and "--strict" in output and errors == ""
    work = root / "cli"
    work.mkdir()
    base = ("--project", str(project), "--work", str(work), "--timeout", "2", "--bundle", "bundle",
            "--entry", DST_ENTRY, "--source", "src/lib/boom.ts")
    invalid = (("--timeout", "0"), ("--timeout", "x"), ("--project", str(root / "missing")), ("--bogus",),
               ("--source", "../escape.ts"), ("--source", "src/types.d.ts"), ("--source", "src/missing.ts"),
               ("--source", "src/main.ts"), ("--marker", "@nowhere"), ("--marker", " "), ("--marker", "@a\n@b"),
               ("--source", "src/odd.ts", "--marker", "@twice"), ("--source", "src/odd.ts", "--marker", "@trailing"),
               ("--entry", "../app.js"), ("--entry", ""), ("--entry", str(project / DST_ENTRY)),
               ("--entry", "node_modules/dep/index.js"), ("--bundle", ""), ("--node", "'unterminated"),
               ("--node", ""), ("--work", str(root / "missing")), ("--work", str(project / "src")))
    for extra in invalid:
        code, output, errors = sentinel._capture(lambda extra=extra: main((*base, *extra)))
        assert code == 2 and output == "" and "error:" in errors, extra
    code, output, errors = sentinel._capture(lambda: main(base[:-2]))
    assert code == 2 and output == "" and "required" in errors
    args = build_parser().parse_args(base[-6:])
    assert args.out is None and not args.strict and not args.json and args.timeout == DEFAULT_TIMEOUT
    assert args.marker == DEFAULT_MARKER and args.node == DEFAULT_NODE and args.project == Path(".")
    for fault, flags, expected in (("none", ("--strict", "--json"), 0), ("unreferenced", (), 0),
                                   ("unreferenced", ("--strict",), 1), ("stale", ("--strict", "--json"), 1),
                                   ("no_flag", ("--strict", "--node", "node"), 1)):
        args = build_parser().parse_args((*base, *flags))
        world = _FakeToolchain(fault, 7, project, "src/lib/boom.ts")
        code, output, errors = sentinel._capture(lambda args=args, world=world: _execute(args, world.run))
        assert code == expected and errors == "" and DST_EXPECTED[fault][0] in output, (fault, output)
        assert not args.json or output == canon(json.loads(output)) + "\n"
    target = root / "nested" / "frame.json"
    args = build_parser().parse_args((*base, "--json", "--out", str(target)))
    world = _FakeToolchain("intermediate", 3, project, "src/lib/boom.ts")
    code, output, errors = sentinel._capture(lambda: _execute(args, world.run))
    written = target.read_text(encoding="utf-8")
    assert code == 0 and output == "" and errors == "" and written == canon(json.loads(written)) + "\n"
    assert json.loads(written)["frame"]["file"] == SCRATCH_MARK + "/build/src/lib/boom.ts" and not any(work.iterdir())


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-node-source-map-frame-dst-", dir=root) as raw:
        scratch = Path(raw).resolve()
        project = _make_project(scratch)
        snapshot = {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}
        _dst_parsers()
        seen = set().union(*(_dst_seed(scratch / "sim", project, seed) for seed in DST_SEEDS))
        assert seen == set(DST_FAULTS), sorted(set(DST_FAULTS) - seen)
        _dst_real(scratch, project)
        _dst_cli(scratch, project)
        assert snapshot == {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}


if __name__ == "__main__":
    raise SystemExit(main())
