from __future__ import annotations

import argparse
import bisect
import io
import json
import random
import re
import stat
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_TEXT = 256 * 1024
MAX_LINES = 20_000
MAX_FILES = 256
MAX_STAGES = 256
MAX_HEREDOCS = 16
MAX_USES = 20_000
PLATFORM_ARGS = tuple(a + b for a in ("BUILD", "TARGET") for b in ("ARCH", "OS", "PLATFORM", "VARIANT"))
_PROXIES = ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "NO_PROXY", "ALL_PROXY")
PROXY_ARGS = frozenset((*_PROXIES, *(name.lower() for name in _PROXIES)))
SHELLS = frozenset({"sh", "bash", "dash", "ash", "zsh", "ksh"})
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_DIRECTIVE = re.compile(r"#\s*(escape|syntax|check)\s*=\s*(\S+)\s*", re.I)
_REF = re.compile(rf"""\\.|'|"|\$\{{[#!]?({_NAME})|\$({_NAME})""", re.S)
_SUBST = re.compile(rf"\$(\{{)?({_NAME})(?(1)(?::?-([^}}]*))?\}})")
_ASSIGN = re.compile(
    r"(?:^|[;&|({\n]|\b(?:export|local|declare|typeset|readonly|then|do|else)\s)\s*(?:-[A-Za-z]+\s+)*"
    rf"""({_NAME})\+?=(?:"[^"]*"|'[^']*'|[^\s;&|)])*"""
    rf"|\bfor\s+({_NAME})\s+in\b|\bread\s+(?:-[A-Za-z]+\s+)*({_NAME})\b"
)
_HEREDOC = re.compile(r"""(?:^|(?<=\s))\d*<<(-?)(?:"([^"\s<]+)"|'([^'\s<]+)'|([^\s<>"'|;&()]+))(?=\s|$)""")
_PAIR = re.compile(r"""\s*([^\s="']+)(?:=((?:"(?:\\.|[^"\\])*"|'[^']*'|[^\s"'])*))?(?:\s+|$)""")
_RUN_FLAGS = re.compile(r"(?:--[A-Za-z][\w-]*(?:=\S*)?\s+)*")
_Heredoc = tuple[int, str, bool]
_Reference = tuple[int, str, str, bool]


@dataclass(frozen=True, slots=True)
class Instruction:
    line: int
    keyword: str
    text: str
    marks: tuple[tuple[int, int], ...]
    heredocs: tuple[_Heredoc, ...]


@dataclass(slots=True)
class Stage:
    index: int
    label: str
    name: str | None
    base: str
    line: int
    parent: int | None
    args: dict[str, int] = field(default_factory=dict)
    envs: dict[str, int] = field(default_factory=dict)
    runs: int = 0


@dataclass(slots=True)
class _State:
    overrides: Mapping[str, str]
    ignore: frozenset[str]
    scope: dict[str, str | None] = field(default_factory=dict)
    declared: dict[str, dict[str, Any]] = field(default_factory=dict)
    stages: list[Stage] = field(default_factory=list)
    names: dict[str, int] = field(default_factory=dict)
    uses: list[dict[str, Any]] = field(default_factory=list)


def _logical(lines: list[str], i: int, escape: str) -> tuple[str, list[tuple[int, int]], int]:
    parts: list[str] = []
    marks: list[tuple[int, int]] = []
    size = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        if parts and (not raw.strip() or raw.lstrip().startswith("#")):
            continue
        segment = (raw if parts else raw.lstrip()).rstrip(" \t")
        continued = len(segment) - len(segment.rstrip(escape)) == 1
        segment = segment[:-1] if continued else segment
        marks.append((size, i))
        parts.append(segment)
        size += len(segment)
        if not continued:
            break
    return "".join(parts), marks, i


def _heredocs(lines: list[str], i: int, text: str, line: int) -> tuple[tuple[_Heredoc, ...], int]:
    found: list[_Heredoc] = []
    for match in _HEREDOC.finditer(text):
        if len(found) == MAX_HEREDOCS:
            raise ValueError(f"line {line}: more than {MAX_HEREDOCS} heredocs")
        name = match[2] or match[3] or match[4]
        start = i
        while i < len(lines) and (lines[i].lstrip("\t") if match[1] else lines[i]) != name:
            i += 1
        if i == len(lines):
            raise ValueError(f"line {line}: unterminated heredoc {name}")
        found.append((start + 1, "\n".join(lines[start:i]), match[4] is not None))
        i += 1
    return tuple(found), i


def _instructions(text: str) -> list[Instruction]:
    lines = [line.rstrip("\r") for line in text.split("\n")]
    if len(lines) > MAX_LINES:
        raise ValueError(f"more than {MAX_LINES} lines")
    result: list[Instruction] = []
    escape = "\\"
    directives = True
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        directive = _DIRECTIVE.fullmatch(stripped) if directives else None
        directives = directive is not None
        if directive is not None and directive[1].lower() == "escape":
            escape = directive[2]
            if escape not in ("\\", "`"):
                raise ValueError(f"line {i + 1}: invalid escape directive")
        if directive is not None or not stripped or stripped.startswith("#"):
            i += 1
            continue
        line = i + 1
        statement, marks, i = _logical(lines, i, escape)
        assert i >= line
        fields = statement.split(None, 1)
        if not fields:
            continue
        cut = len(statement) - len(fields[1]) if len(fields) == 2 else len(statement)
        keyword = fields[0].upper()
        marked = statement[cut:] if keyword in ("RUN", "COPY", "ADD", "ONBUILD") else ""
        heredocs, i = _heredocs(lines, i, marked, line)
        offsets = tuple((max(0, start - cut), number) for start, number in marks)
        result.append(Instruction(line, keyword, statement[cut:], offsets, heredocs))
    return result


def _scan(text: str, shell: bool) -> list[_Reference]:
    assigned: dict[str, int] = {}
    for match in _ASSIGN.finditer(text) if shell else ():
        assigned.setdefault(match[1] or match[2] or match[3], match.end())
    found: list[_Reference] = []
    double = False
    position = 0
    for _ in range(len(text) + 1):
        match = _REF.search(text, position)
        if match is None:
            break
        position = match.end()
        token = match[0]
        if token == "'" and shell and not double:
            position = text.find("'", position) + 1 or len(text)
        elif token == '"':
            double = shell and not double
        elif token[0] == "$":
            name = match[1] or match[2]
            close = text.find("}", position) if match[1] else -1
            reference = text[match.start():close + 1] if 0 <= close < match.start() + 80 else token
            found.append((match.start(), name, reference, assigned.get(name, len(text)) < match.start()))
    return found


def _expand(value: str, scope: Mapping[str, str | None]) -> str | None:
    if any(scope.get(match[2]) is None and match[3] is None for match in _SUBST.finditer(value)):
        return None
    return _SUBST.sub(lambda match: scope.get(match[2]) or match[3] or "", value)


def _pairs(text: str, line: int, keyword: str) -> list[tuple[str, str | None]]:
    found: list[tuple[str, str | None]] = []
    position = 0
    while position < len(text) or not found:
        match = _PAIR.match(text, position)
        if match is None:
            raise ValueError(f"line {line}: invalid {keyword} syntax")
        assert match.end() > position
        found.append((match[1], match[2]))
        position = match.end()
    return found


def _names(inst: Instruction) -> list[str]:
    first = inst.text.split(None, 1)[:1]
    if inst.keyword == "ENV" and first and "=" not in first[0]:
        return first
    return [name for name, _ in _pairs(inst.text, inst.line, inst.keyword)]


def _declare_global(state: _State, inst: Instruction) -> None:
    for name, raw in _pairs(inst.text, inst.line, "ARG"):
        quoted = raw is not None and len(raw) > 1 and raw[0] == raw[-1] and raw[0] in "\"'"
        default = None if raw is None else _expand(raw[1:-1] if quoted else raw, state.scope)
        state.scope[name] = state.overrides.get(name, default)
        state.declared[name] = {"name": name, "line": inst.line, "has_default": raw is not None, "origin": "declared"}


def _open_stage(state: _State, inst: Instruction) -> None:
    tokens = [token for token in inst.text.split() if not token.startswith("--")]
    if len(tokens) != 1 and (len(tokens) != 3 or tokens[1].lower() != "as"):
        raise ValueError(f"line {inst.line}: invalid FROM syntax")
    name = tokens[2].lower() if len(tokens) == 3 else None
    if len(state.stages) == MAX_STAGES:
        raise ValueError(f"line {inst.line}: more than {MAX_STAGES} stages")
    if name is not None and name in state.names:
        raise ValueError(f"line {inst.line}: duplicate stage name {name}")
    resolved = _expand(tokens[0], state.scope)
    parent = None if resolved is None else state.names.get(resolved.lower())
    index = len(state.stages)
    state.stages.append(Stage(index, name or str(index), name, tokens[0], inst.line, parent))
    if name is not None:
        state.names[name] = index


def _line_at(inst: Instruction, offset: int) -> int:
    index = bisect.bisect_right(inst.marks, (offset, MAX_LINES + 1)) - 1
    assert 0 <= index < len(inst.marks)
    return inst.marks[index][1]


def _run_references(inst: Instruction) -> list[_Reference]:
    flags = _RUN_FLAGS.match(inst.text)
    assert flags is not None
    cut = flags.end()
    command = inst.text[cut:]
    try:
        argv = json.loads(command) if command.startswith("[") else None
    except (ValueError, RecursionError):
        argv = None
    shell = not (isinstance(argv, list) and all(isinstance(word, str) for word in argv))
    parts = [(0, inst.text[:cut], False)]
    if shell or (argv and argv[0].rsplit("/", 1)[-1] in SHELLS):
        parts.append((cut, command, shell))
    found = [
        (_line_at(inst, base + offset), name, reference, assigned)
        for base, text, mode in parts
        for offset, name, reference, assigned in _scan(text, mode)
    ]
    script = command.startswith("<<")
    for line, body, expand in inst.heredocs:
        if script or expand:
            found.extend(
                (line + body.count("\n", 0, offset), name, reference, assigned)
                for offset, name, reference, assigned in _scan(body, script)
            )
    return found


def _resolve(stages: list[Stage], stage: Stage, name: str) -> tuple[str, str | None, int | None]:
    current = stage
    for _ in range(len(stages)):
        via = None if current is stage else current.label
        if name in current.args:
            return ("inherited" if via else "redeclared"), via, current.args[name]
        if name in current.envs:
            return "env", via, current.envs[name]
        if current.parent is None:
            break
        assert current.parent < current.index
        current = stages[current.parent]
    return "unscoped", None, None


def _record_run(state: _State, inst: Instruction) -> None:
    stage = state.stages[-1]
    stage.runs += 1
    for line, name, reference, assigned in _run_references(inst):
        entry = state.declared.get(name)
        if entry is None:
            continue
        status, via, scope_line = _resolve(state.stages, stage, name)
        if status == "unscoped" and name in state.ignore:
            status = "ignored"
        elif status == "unscoped" and assigned:
            status = "shell"
        elif status == "unscoped" and name in PROXY_ARGS and not entry["has_default"]:
            status = "predefined"
        if len(state.uses) == MAX_USES:
            raise ValueError(f"line {line}: more than {MAX_USES} argument uses")
        state.uses.append({
            "line": line, "stage": stage.label, "stage_index": stage.index, "name": name,
            "reference": reference, "origin": entry["origin"], "global_line": entry["line"],
            "status": status, "via": via, "scope_line": scope_line, "redeclared_line": None,
        })


def _file_report(state: _State) -> dict[str, Any]:
    counts = [0] * len(state.stages)
    for row in state.uses:
        if row["status"] == "unscoped":
            counts[row["stage_index"]] += 1
            row["redeclared_line"] = state.stages[row["stage_index"]].args.get(row["name"])
    stages = [{
        "index": stage.index, "name": stage.name, "base": stage.base, "line": stage.line,
        "parent": None if stage.parent is None else state.stages[stage.parent].label,
        "runs": stage.runs, "args": sorted(stage.args), "finding_count": counts[stage.index],
    } for stage in state.stages]
    declared = [entry for entry in state.declared.values() if entry["origin"] == "declared"]
    return {
        "globals": sorted(declared, key=lambda entry: (entry["line"], entry["name"])), "stages": stages,
        "uses": state.uses, "use_count": len(state.uses), "finding_count": sum(counts), "ok": not any(counts),
    }


def check_text(
    text: str, overrides: Mapping[str, str] | None = None, ignore: Sequence[str] = (),
    platform_args: bool = True,
) -> dict[str, Any]:
    state = _State(dict(overrides or {}), frozenset(ignore))
    for name in PLATFORM_ARGS if platform_args else ():
        state.declared[name] = {"name": name, "line": None, "has_default": False, "origin": "automatic"}
    for inst in _instructions(text):
        if inst.keyword == "FROM":
            _open_stage(state, inst)
        elif not state.stages:
            if inst.keyword != "ARG":
                raise ValueError(f"line {inst.line}: {inst.keyword} before the first FROM")
            _declare_global(state, inst)
        elif inst.keyword in ("ARG", "ENV"):
            stage = state.stages[-1]
            for name in _names(inst):
                (stage.args if inst.keyword == "ARG" else stage.envs).setdefault(name, inst.line)
        elif inst.keyword == "RUN":
            _record_run(state, inst)
    if not state.stages:
        raise ValueError("no FROM instruction")
    return _file_report(state)


def _read_text(path: Path) -> str:
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("expected a regular file")
    with path.open("rb") as stream:
        raw = stream.read(MAX_TEXT + 1)
    if len(raw) > MAX_TEXT:
        raise ValueError(f"exceeds {MAX_TEXT} bytes")
    return raw.decode("utf-8-sig")


def build_report(
    paths: Sequence[Path], overrides: Mapping[str, str] | None = None, ignore: Sequence[str] = (),
    platform_args: bool = True,
) -> dict[str, Any]:
    if not 0 < len(paths) <= MAX_FILES:
        raise ValueError(f"expected 1 to {MAX_FILES} Dockerfiles, got {len(paths)}")
    files: list[dict[str, Any]] = []
    for path in paths:
        try:
            report = check_text(_read_text(path), overrides, ignore, platform_args)
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from exc
        files.append({"path": path.as_posix(), **report})
    totals = {key: sum(entry[key] for entry in files) for key in ("use_count", "finding_count")}
    ok = not totals["finding_count"]
    return {"schema": SCHEMA, "files": files, "files_checked": len(files), **totals, "ok": ok}


def _render(report: Mapping[str, Any]) -> str:
    lines = ["Dockerfile build-argument scope"]
    for entry in report["files"]:
        lines.append(
            f"{'PASS' if entry['ok'] else 'FAIL'} {entry['path']}: stages={len(entry['stages'])} "
            f"global_args={len(entry['globals'])} uses={entry['use_count']} findings={entry['finding_count']}"
        )
        for row in (row for row in entry["uses"] if row["status"] == "unscoped"):
            name, later = row["name"], row["redeclared_line"]
            declared = f"pre-FROM ARG {name} (line {row['global_line']})"
            source = declared if row["origin"] == "declared" else f"automatic platform ARG {name}"
            hint = f"ARG {name} at line {later} comes after this RUN" if later else f"add ARG {name} before this RUN"
            lines.append(
                f"{entry['path']}:{row['line']}: stage {row['stage']}: {row['reference']} reads {source}, "
                f"which the stage neither redeclares nor inherits; {hint}"
            )
    lines.append(" ".join(f"{key}={report[key]}" for key in ("ok", "files_checked", "use_count", "finding_count")))
    return "\n".join(lines)


def _build_arg(raw: str) -> tuple[str, str]:
    name, separator, value = raw.partition("=")
    if not separator or not re.fullmatch(_NAME, name):
        raise argparse.ArgumentTypeError("expected NAME=VALUE")
    return name, value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.docker_build_arg_scope",
        description="Check that each RUN use of a pre-FROM Dockerfile ARG is in scope for its build stage.",
    )
    parser.add_argument("paths", nargs="*", type=Path, default=[Path("Dockerfile")], metavar="DOCKERFILE",
                        help="Dockerfile to check; repeatable (default: Dockerfile)")
    parser.add_argument("--build-arg", action="append", default=[], type=_build_arg, metavar="NAME=VALUE",
                        help="override a pre-FROM ARG default when resolving FROM; repeatable")
    parser.add_argument("--ignore", action="append", default=[], metavar="NAME",
                        help="do not flag this argument, e.g. when the base image sets it; repeatable")
    parser.add_argument("--no-platform-args", action="store_true", help="skip automatic arguments such as TARGETARCH")
    parser.add_argument("--strict", action="store_true", help="exit 1 if a RUN use is out of scope")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.paths, dict(args.build_arg), args.ignore, not args.no_platform_args)
        text = (canon(report) if args.json else _render(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


_DST_SEEDS = (*range(48), 271828, 314159)
_DST_NAMES = ("ALPHA", "BRAVO", "CHARLIE", "DELTA")
_DST_OPS = (
    "ARG {0}", "ENV {0}=1", "RUN echo ${0}", 'RUN echo "${{{0}:-fallback}}"', "RUN echo '${0}' \\${0}",
    "RUN true \\\n  # note\n\n  && echo ${{{0}}}", "RUN <<EOF\necho ${0}\nEOF",
)
_DST_FIXTURE = (
    "# syntax=docker/dockerfile:1\nARG BASE=alpine:3.20\nARG VERSION=1.2.3 CHANNEL\nARG HTTP_PROXY\n"
    'ARG NO_PROXY="localhost"\nFROM ${BASE} AS base\nARG VERSION\n'
    "RUN echo \"$VERSION\" '$CHANNEL' \\$CHANNEL\nENV CHANNEL=stable\nRUN echo $CHANNEL\nFROM base AS build\n"
    "RUN echo ${VERSION} \\\n    # comment inside the continuation\n    && echo $CHANNEL \\\n"
    '    && curl -x "$HTTP_PROXY" --noproxy $NO_PROXY example.invalid\nFROM scratch AS final\n'
    "RUN <<EOF\necho $VERSION\nCHANNEL=beta; echo $CHANNEL\nEOF\nRUN cat <<'EOT' > /quoted\n$VERSION\nEOT\n"
    "RUN cat <<EOT > /expanded\n'$VERSION'\nEOT\nRUN echo $TARGETARCH ${BASE:-none}\nARG BASE\n"
    'RUN ["sh", "-c", "echo $VERSION"]\nRUN ["echo", "$VERSION"]\nONBUILD RUN echo $VERSION\n'
    "RUN --mount=type=cache,target=/c/$CHANNEL make VERSION=$VERSION\n"
)
_DST_PARENT = "ARG PARENT=scratch\nARG TOOL=1\nFROM scratch AS tools\nARG TOOL\nFROM ${PARENT} AS app\nRUN echo $TOOL\n"
_DST_CLEAN = "ARG TOOL=1\nFROM scratch\nARG TOOL\nRUN echo $TOOL\n"


def _dst_fixture() -> None:
    report = check_text(_DST_FIXTURE)
    assert [(row["line"], row["name"], row["status"], row["via"]) for row in report["uses"]] == [
        (8, "VERSION", "redeclared", None), (10, "CHANNEL", "env", None),
        (12, "VERSION", "inherited", "base"), (14, "CHANNEL", "env", "base"),
        (15, "HTTP_PROXY", "predefined", None), (15, "NO_PROXY", "unscoped", None),
        (18, "VERSION", "unscoped", None), (19, "CHANNEL", "shell", None),
        (25, "VERSION", "unscoped", None), (27, "TARGETARCH", "unscoped", None),
        (27, "BASE", "unscoped", None), (29, "VERSION", "unscoped", None),
        (32, "CHANNEL", "unscoped", None), (32, "VERSION", "unscoped", None),
    ]
    assert not report["ok"] and report["finding_count"] == 8 and report["use_count"] == 14
    assert [(stage["name"], stage["parent"], stage["finding_count"]) for stage in report["stages"]] == [
        ("base", None, 0), ("build", "base", 1), ("final", None, 7)]
    assert [entry["name"] for entry in report["globals"]] == ["BASE", "CHANNEL", "VERSION", "HTTP_PROXY", "NO_PROXY"]
    rows = {(row["line"], row["name"]): row for row in report["uses"]}
    assert rows[(27, "BASE")]["redeclared_line"] == 28 and rows[(27, "BASE")]["reference"] == "${BASE:-none}"
    assert rows[(27, "TARGETARCH")]["origin"] == "automatic" and rows[(12, "VERSION")]["scope_line"] == 7
    backtick = check_text("# escape=`\nARG A=1\nFROM scratch\nRUN echo `\n  $A\n")
    assert [(row["line"], row["status"]) for row in backtick["uses"]] == [(5, "unscoped")]


def _dst_generate(rng: random.Random) -> tuple[str, list[tuple[int, str, bool]]]:
    declared = rng.sample(_DST_NAMES, rng.randint(1, len(_DST_NAMES)))
    lines = [f"ARG {name}=v" if rng.random() < 0.5 else f"ARG {name}" for name in declared]
    expected: list[tuple[int, str, bool]] = []
    visible: list[set[str]] = []
    for index in range(rng.randint(1, 4)):
        parent = rng.choice((None, *range(index)))
        live = set() if parent is None else set(visible[parent])
        lines.append(f"FROM {'scratch' if parent is None else f'stage{parent}'} AS stage{index}")
        for _ in range(rng.randint(1, 6)):
            name = rng.choice(_DST_NAMES)
            op = rng.choice(_DST_OPS)
            if not op.startswith("RUN"):
                live.add(name)
            lines.extend(op.format(name).split("\n"))
            if op.startswith("RUN") and "'" not in op and name in declared:
                expected.append((len(lines) - int(op.endswith("EOF")), name, name not in live))
        visible.append(live)
    return "\n".join(lines) + "\n", expected


def _dst_model(seed: int) -> None:
    rng = random.Random(seed)
    text, expected = _dst_generate(rng)
    report = check_text(text)
    actual = [(row["line"], row["name"], row["status"] == "unscoped") for row in report["uses"]]
    assert actual == expected, (seed, actual, expected)
    assert report["finding_count"] == sum(flagged for _, _, flagged in expected), seed
    assert canon(report) == canon(check_text(text)), seed
    faults = ("", "\\", "\nRUN <<EOF\n", "\nARG =\n", "\nFROM a b c\n", "\nENV A='\n", "\x00")
    for _ in range(8):
        mutated = text[:rng.randrange(len(text) + 1)] + rng.choice(faults)
        try:
            damaged = check_text(mutated)
        except ValueError:
            continue
        unscoped = sum(row["status"] == "unscoped" for row in damaged["uses"])
        assert damaged["finding_count"] == unscoped and damaged["ok"] == (unscoped == 0), seed
        assert all(1 <= row["line"] <= mutated.count("\n") + 1 for row in damaged["uses"]), seed


def _capture(args: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path) -> None:
    code, text, errors = _capture(("--help",))
    assert code == 0 and not errors and all(flag in text for flag in ("--json", "--strict", "--out", "--build-arg"))
    assert build_parser().parse_args(()).paths == [Path("Dockerfile")]
    bodies = (("clean.Dockerfile", _DST_CLEAN), ("parent.Dockerfile", _DST_PARENT), ("Dockerfile", _DST_FIXTURE))
    for name, body in bodies:
        (root / name).write_text(body, encoding="utf-8")
    clean, parent, fixture = paths = [(root / name).as_posix() for name, _ in bodies]
    code, text, errors = _capture((clean, "--strict", "--json"))
    report = json.loads(text)
    assert code == 0 and not errors and report["ok"] and text == canon(report) + "\n"
    assert report["files"][0]["uses"][0]["status"] == "redeclared"
    out = root / "reports" / "scope.json"
    code, text, errors = _capture((*paths, "--strict", "--json", "--out", str(out)))
    report = json.loads(text)
    assert code == 1 and not errors and text == out.read_text(encoding="utf-8") == canon(report) + "\n"
    assert [entry["finding_count"] for entry in report["files"]] == [0, 1, 8]
    assert (report["files_checked"], report["use_count"], report["finding_count"], report["ok"]) == (3, 16, 9, False)
    code, text, errors = _capture(paths)
    assert code == 0 and not errors and f"FAIL {fixture}: stages=3 global_args=5 uses=14 findings=8" in text
    assert f"PASS {clean}: stages=1" in text and text.endswith("files_checked=3 use_count=16 finding_count=9\n")
    assert f"{fixture}:27: stage final: $TARGETARCH reads automatic platform ARG TARGETARCH" in text
    assert f"{fixture}:27: stage final: ${{BASE:-none}} reads pre-FROM ARG BASE (line 2)" in text and "at line 28" in text
    code, text, errors = _capture((parent, "--strict", "--json", "--build-arg", "PARENT=tools"))
    row = json.loads(text)["files"][0]["uses"][0]
    assert code == 0 and not errors and (row["status"], row["via"], row["scope_line"]) == ("inherited", "tools", 4)
    relaxed = (fixture, "--strict", "--json", "--no-platform-args", "--ignore", "VERSION", "--ignore", "NO_PROXY")
    code, text, errors = _capture(relaxed)
    assert code == 1 and not errors and json.loads(text)["finding_count"] == 2
    code, text, errors = _capture((*relaxed, "--ignore", "BASE", "--ignore", "CHANNEL"))
    assert code == 0 and not errors and json.loads(text)["ok"]


def _dst_faults(root: Path) -> None:
    good = str(root / "clean.Dockerfile")
    bodies = {
        "utf8": (b"FROM scratch\nRUN echo \xff\n", "codec"),
        "large": (b"#" * (MAX_TEXT + 1), "exceeds"),
        "heredoc": (b"FROM scratch\nRUN <<EOF\necho\n", "unterminated heredoc"),
        "early": (b"ARG A=1\nRUN echo $A\nFROM scratch\n", "before the first FROM"),
        "stageless": (b"ARG A=1\n", "no FROM instruction"),
        "duplicate": (b"FROM scratch AS a\nFROM scratch AS A\n", "duplicate stage name"),
        "escape": (b"# escape=!\nFROM scratch\n", "invalid escape directive"),
    }
    cases = [
        ((str(root / "absent"),), "No such file"), ((str(root),), "expected a regular file"),
        ((good, "--build-arg", "novalue"), "expected NAME=VALUE"), ([good] * (MAX_FILES + 1), "expected 1 to"),
    ]
    for name, (body, message) in bodies.items():
        (root / name).write_bytes(body)
        cases.append(((str(root / name),), message))
    for args, message in cases:
        code, text, errors = _capture((*args, "--json", "--strict"))
        assert code == 2 and not text and "error:" in errors and message in errors, (args, errors)
    blocked = root / "blocked.json"
    for target, argv in (("write_text", (good, "--out", str(blocked))), ("open", (good,))):
        with patch.object(Path, target, side_effect=OSError(f"injected {target} fault")):
            code, text, errors = _capture(argv)
        assert code == 2 and not text and f"injected {target} fault" in errors and not blocked.exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_fixture()
    for seed in _DST_SEEDS:
        _dst_model(seed)
    with tempfile.TemporaryDirectory(prefix="rs-build-arg-scope-", dir=root) as raw:
        _dst_cli(Path(raw))
        _dst_faults(Path(raw))


if __name__ == "__main__":
    raise SystemExit(main())
