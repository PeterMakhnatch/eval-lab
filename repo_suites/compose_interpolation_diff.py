from __future__ import annotations

import argparse
import errno
import itertools
import json
import os
import random
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import builder, spec
from .rt_common import canon

SCHEMA = 1
MAX_BYTES = 1 << 20
MAX_DEPTH = 64
MAX_DOCUMENTS = 512
MAX_VARIABLES = 8192
DST_SEEDS = tuple(range(64))
DST_MARK = "S3CR3T"
_INVALID = "invalid interpolation template"
_QUOTED_RE = r""""(?:[^"\\]|\\.)*"|'(?:[^']|'')*'"""
_QUOTED = re.compile(_QUOTED_RE)
_BEFORE_COMMENT = re.compile(rf"(?:(?<![^\s\[{{,])(?:{_QUOTED_RE})|(?!(?<!\S)#).)*")
_FLOW_ITEM = re.compile(rf"\s*({_QUOTED_RE}|[^,\[\]{{}}\"'\s][^,\[\]{{}}]*|)\s*(?:,|$)")
_ENV_LINE = re.compile(rf"(?:export\s+)?([^\s=#\"']+)\s*(?:=\s*({_QUOTED_RE}|.*?))?\s*(?:\s#.*)?")
_REFERENCE = re.compile(r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)(?:(\})|(:?[-+?])))")
_PLAIN_KEY = re.compile(r"[A-Za-z0-9_-]+")
_BLOCK = re.compile(r"[|>][+-]?")
_NULLS = frozenset({"", "~", "null", "Null", "NULL"})
_DST_ORACLE = {"": "  V", ":-": "DDV", "-": "D V", ":+": "  D", "+": " DD", ":?": "EEV", "?": "E V"}
Env = Mapping[str, str]
FieldPath = tuple[str | int, ...]
Leaf = tuple[FieldPath, Any]


@dataclass
class _Frame:
    indent: int
    path: FieldPath
    is_seq: bool | None
    in_map: bool = True
    count: int = 0


def _closing(segment: str, start: int) -> int:
    newline = segment.find("\n", start)
    last = segment.rfind("}", start, len(segment) if newline < 0 else newline)
    depth, index = 0, start
    while index <= last:
        char = segment[index]
        depth += (char == "{") - (char == "}")
        if char == "}" and depth == 0:
            return index
        index += 1 + (char == "{")
    return last


def render(text: str, env: Env) -> tuple[str | None, frozenset[str]]:
    stack: list[tuple[str, int, list[str], str, str]] = []
    names: set[str] = set()
    segment, index, failed = text, 0, False
    parts: list[str] = []
    while index < len(segment) or stack:
        match = _REFERENCE.match(segment, index)
        if index >= len(segment):
            word = "".join(parts)
            segment, index, parts, name, op = stack.pop()
            value = env.get(name)
            usable = value is not None and (len(op) == 1 or value != "")
            if op[-1] == "+":
                value = word if usable else ""
            elif not usable:
                value = word if op[-1] == "-" else None
            failed = failed or value is None
            parts.append(value or "")
        elif segment.startswith("$$", index):
            parts.append("$")
            index += 2
        elif match is None:
            if segment.startswith("${", index):
                raise ValueError(_INVALID)
            parts.append(segment[index])
            index += 1
        elif match[4] is None:
            names.add(match[1] or match[2])
            parts.append(env.get(match[1] or match[2], ""))
            index = match.end()
        else:
            end = _closing(segment, index)
            if end < match.end() or len(stack) >= MAX_DEPTH:
                raise ValueError(_INVALID)
            names.add(match[2])
            stack.append((segment, end + 1, parts, match[2], match[4]))
            segment, index, parts = segment[match.end():end], 0, []
    return (None if failed else "".join(parts)), frozenset(names)


def _atom(raw: str, row: int) -> Any:
    if raw in _NULLS:
        return None
    if raw[0] not in "\"'":
        if raw[0] in "&*!|>%@`[{":
            raise ValueError(f"line {row}: anchors, aliases, tags and multi-line scalars are not supported")
        return raw
    if _QUOTED.fullmatch(raw) is None:
        raise ValueError(f"line {row}: a quoted scalar must open and close on one line")
    try:
        return raw[1:-1].replace("''", "'") if raw[0] == "'" else json.loads(raw, strict=False)
    except json.JSONDecodeError:
        raise ValueError(f"line {row}: unsupported escape in a double-quoted scalar") from None


def _flow(raw: str, row: int) -> list[tuple[str | int, Any]]:
    error = ValueError(f"line {row}: only flat flow sequences and flat JSON flow mappings are supported")
    try:
        value = json.loads(raw, strict=False)
    except json.JSONDecodeError:
        if raw[0] != "[" or raw[-1] != "]":
            raise error from None
        value, inner, position = [], raw[1:-1], 0
        while position < len(inner):
            match = _FLOW_ITEM.match(inner, position)
            if match is None:
                raise error from None
            value.append(_atom(match[1].strip(), row))
            position = match.end()
    pairs: list[tuple[str | int, Any]] = [*value.items()] if isinstance(value, dict) else [*enumerate(value)]
    if any(isinstance(item, (list, dict)) for _, item in pairs):
        raise error
    return pairs


def _split_key(body: str, row: int) -> tuple[str, str] | None:
    quoted = _QUOTED.match(body)
    if quoted is not None:
        rest = body[quoted.end():].lstrip()
        if rest != ":" and not rest.startswith(": "):
            return None
        return str(_atom(quoted[0], row)), rest[1:].strip()
    cut = body.find(": ")
    cut = len(body) - 1 if cut < 0 and body.endswith(":") else cut
    if cut < 0 or body[0] in "[{\"'":
        return None
    key = body[:cut].rstrip()
    if not key or key[0] in "&*!?" or key == "<<":
        raise ValueError(f"line {row}: anchors, aliases, merge keys and complex keys are not supported")
    return key, body[cut + 1:].strip()


def _open_frame(stack: list[_Frame], leaves: list[Leaf], indent: int, is_item: bool, row: int) -> _Frame:
    top = stack[-1]
    if top.is_seq is None:
        if indent > top.indent or (is_item and indent == top.indent and top.in_map):
            top.indent, top.is_seq = indent, is_item
            return top
        leaves.append((stack.pop().path, None))
    while stack[-1].indent > indent or (stack[-1].indent == indent and stack[-1].is_seq and not is_item):
        stack.pop()
    if stack[-1].indent != indent or stack[-1].is_seq != is_item:
        raise ValueError(f"line {row}: inconsistent indentation")
    return stack[-1]


def scan_compose(text: str) -> list[Leaf]:
    if len(text) > MAX_BYTES:
        raise ValueError("compose file is too large")
    lines = text.split("\n")
    leaves: list[Leaf] = []
    stack = [_Frame(0, (), False)]
    row = 0
    while row < len(lines):
        line = next(_BEFORE_COMMENT.finditer(lines[row]))[0].rstrip()
        row += 1
        body = line.lstrip(" ")
        if not body or (body == "---" and not leaves and len(stack) == 1):
            continue
        is_item = body == "-" or body.startswith("- ")
        rest = body[1:].lstrip(" ") if is_item else body
        if body[0] == "\t" or len(stack) >= MAX_DEPTH or (is_item and (rest == "-" or rest.startswith("- "))):
            raise ValueError(f"line {row}: tabs, inline nested sequences and deep nesting are not supported")
        frame = _open_frame(stack, leaves, len(line) - len(body), is_item, row)
        path = (*frame.path, frame.count) if is_item else frame.path
        frame.count += is_item
        pair = _split_key(rest, row) if rest else None
        if pair is None and not is_item:
            raise ValueError(f"line {row}: expected a mapping entry")
        if pair is not None and is_item:
            stack.append(frame := _Frame(len(line) - len(rest), path, False))
        if pair is not None:
            path, rest = (*path, pair[0]), pair[1]
        if not rest:
            stack.append(_Frame(frame.indent, path, None, pair is not None))
        elif _BLOCK.fullmatch(rest):
            start, deeper = row, " " * (frame.indent + 1)
            while row < len(lines) and (not lines[row].strip() or lines[row].startswith(deeper)):
                row += 1
            leaves.append((path, "\n".join(item.strip() for item in lines[start:row])))
        elif rest[0] in "[{":
            items = [((*path, key), value) for key, value in _flow(rest, row)]
            leaves.extend(items or [(path, None)])
        else:
            leaves.append((path, _atom(rest, row)))
    if stack[-1].is_seq is None:
        leaves.append((stack[-1].path, None))
    return leaves


def format_path(path: FieldPath) -> str:
    parts = [
        f"[{part}]" if isinstance(part, int) else f".{part}" if _PLAIN_KEY.fullmatch(part)
        else f"[{json.dumps(part, ensure_ascii=False)}]" for part in path
    ]
    return "".join(parts).removeprefix(".")


def _outcome(path: FieldPath, value: Any, env: Env) -> tuple[tuple[str, str | None], frozenset[str]]:
    key = path[3] if len(path) == 4 and path[0] == "services" and path[2] == "environment" else None
    if value is None and isinstance(key, str):
        return ("passthrough", env.get(key)), frozenset((key,))
    if not isinstance(value, str):
        return ("value", None), frozenset()
    if isinstance(key, int) and "=" not in value and "$" not in value:
        return ("passthrough", env.get(value)), frozenset((value,))
    rendered, names = render(value, env)
    return ("value" if rendered is not None else "required", rendered), names


def diff_document(source: str, text: str, baseline: Env, host: Env) -> dict[str, Any]:
    override = {**baseline, **host}
    changed: list[dict[str, Any]] = []
    unrenderable: list[str] = []
    interpolated = 0
    try:
        leaves = scan_compose(text)
        services = {path[1] for path, _ in leaves if path[0] == "services" and len(path) > 1}
        if not services or not all(isinstance(name, str) for name in services):
            raise ValueError("services mapping is missing")
    except ValueError as exc:
        raise ValueError(f"{source}: {exc}") from None
    for path, value in leaves:
        try:
            before, names = _outcome(path, value, baseline)
            after = _outcome(path, value, override)[0]
        except ValueError as exc:
            raise ValueError(f"{source}: {format_path(path)}: {exc}") from None
        interpolated += bool(names)
        if before[0] == after[0] == "required":
            unrenderable.append(format_path(path))
        elif before != after:
            kinds = ("required_without_host", "required_with_host", before[0])
            variables = sorted(name for name in names if baseline.get(name) != override.get(name))
            assert variables, source
            changed.append({
                "service": path[1] if path[0] == "services" and len(path) > 1 else None,
                "path": format_path(path), "variables": variables,
                "kind": kinds[0 if before[0] == "required" else 1 if after[0] == "required" else 2],
            })
    return {
        "source": source, "services": len(services), "scalars": len(leaves), "interpolated": interpolated,
        "baseline_variables": len(baseline), "changed": changed, "unrenderable": unrenderable,
    }


def build_report(documents: Sequence[tuple[str, str, Env]], host: Env) -> dict[str, Any]:
    if not 0 < len(documents) <= MAX_DOCUMENTS or len(host) > MAX_VARIABLES:
        raise ValueError(f"expected 1 to {MAX_DOCUMENTS} compose files and at most {MAX_VARIABLES} variables")
    rows = [diff_document(source, text, baseline, host) for source, text, baseline in documents]
    changed = sum(len(row["changed"]) for row in rows)
    unrenderable = sum(len(row["unrenderable"]) for row in rows)
    return {
        "schema": SCHEMA, "ok": changed == 0 and unrenderable == 0, "documents_checked": len(rows),
        "changed_paths": changed, "unrenderable_paths": unrenderable, "host_variables": len(host), "documents": rows,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"compose-interpolation-diff ok={report['ok']} documents={report['documents_checked']} "
             f"changed_paths={report['changed_paths']} unrenderable_paths={report['unrenderable_paths']} "
             f"host_variables={report['host_variables']}"]
    for row in report["documents"]:
        lines.append(f"DOC {row['source']} services={row['services']} scalars={row['scalars']} "
                     f"interpolated={row['interpolated']} baseline_variables={row['baseline_variables']}")
        lines.extend(f"  CHANGED {item['path']} kind={item['kind']} service={item['service'] or '-'} "
                     f"variables={','.join(item['variables'])}" for item in row["changed"])
        lines.extend(f"  UNRENDERABLE {path}" for path in row["unrenderable"])
    return "\n".join(lines) + "\n"


def parse_env_text(text: str, label: str) -> dict[str, str]:
    lines = text.split("\n")
    if len(lines) > MAX_VARIABLES:
        raise ValueError(f"{label}: too many lines")
    env: dict[str, str] = {}
    for row, raw in enumerate(lines, 1):
        match = _ENV_LINE.fullmatch(raw.strip())
        if match is None and raw.strip() and not raw.strip().startswith("#"):
            raise ValueError(f"{label}: line {row}: expected KEY=VALUE")
        if match is not None and match[2] is not None:
            env[match[1]] = match[2][1:-1] if _QUOTED.fullmatch(match[2]) else match[2]
    return env


def _read(path: Path) -> str:
    with path.open("rb") as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{path}: larger than {MAX_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{path}: not UTF-8") from None


def _inputs(args: argparse.Namespace, environ: Env) -> tuple[list[tuple[str, str, Env]], Env]:
    if max(len(args.compose), len(args.env_file)) > MAX_DOCUMENTS:
        raise ValueError(f"more than {MAX_DOCUMENTS} compose files or env files")
    shared: dict[str, str] | None = None
    for path in args.env_file:
        shared = {**(shared or {}), **parse_env_text(_read(path), str(path))}
    documents: list[tuple[str, str, Env]] = []
    for path in args.compose:
        dotenv = path.parent / ".env"
        local = parse_env_text(_read(dotenv), str(dotenv)) if shared is None and dotenv.is_file() else {}
        documents.append((str(path), _read(path), local if shared is None else shared))
    recorded = args.host_env_file
    return documents, dict(environ) if recorded is None else parse_env_text(_read(recorded), str(recorded))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.compose_interpolation_diff",
        description="Render Compose interpolation with and without host environment overrides and "
        "list the field paths that change. Values are never printed.",
    )
    parser.add_argument("compose", nargs="+", type=Path, help="compose files to render")
    parser.add_argument("--env-file", action="append", default=[], type=Path, metavar="PATH",
                        help="baseline variables for both renders; default: .env beside each compose file")
    parser.add_argument("--host-env-file", type=Path, metavar="PATH",
                        help="recorded host environment to use instead of this process environment")
    parser.add_argument("--strict", action="store_true", help="exit 1 on any changed or unrenderable path")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(*_inputs(args, os.environ))
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.out is None:
        sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    assert DST_MARK not in output.getvalue() + errors.getvalue()
    return code, output.getvalue(), errors.getvalue()


def _dst_semantics() -> None:
    env = {"SET": "v", "EMPTY": ""}
    cases = {
        "$SET/${SET}": "v/v", "$$SET $${SET}": "$SET ${SET}", "[${UNSET}$UNSET]": "[]", "$SET_x": "",
        "${UNSET:-d}": "d", "${EMPTY:-d}": "d", "${EMPTY-d}": "", "${SET:-d}": "v", "$1 a $ b $": "$1 a $ b $",
        "${SET:+r}": "r", "${EMPTY:+r}": "", "${EMPTY+r}": "r", "${UNSET+r}": "", "${UNSET:-a{b}": "a{b",
        "${SET:?m}": "v", "${UNSET:?m}": None, "${EMPTY:?m}": None, "${EMPTY?m}": "", "${UNSET:-{}": "{",
        "${UNSET?m}": None, "${UNSET:-${EMPTY:-$SET}}": "v", '${UNSET:-{"a":{}}}': '{"a":{}}',
        "a${UNSET:-b}c$$": "abc$", "${SET:-${UNSET:?m}}": None, "${UNSET:-}": "", "{$SET}": "{v}",
        "${SET:-a}b}": "vb}", "${UNSET:-{a}b}": "{a}b", "${UNSET:-a}b}c}": "ab}c}", "${UNSET:-$$x}": "$x",
    }
    for template, expected in cases.items():
        assert render(template, env)[0] == expected, template
    assert render("${A:-$B}${C+x}", env)[1] == {"A", "B", "C"}
    for template in ("${", "${1A}", "${A", "${A:-x", "${A!}", "${A:-${B}", "${}", "${ A }", "${A:=x}", "${A:-\n}"):
        with suppress(ValueError):
            raise AssertionError(template, render(template, env))
    assert format_path(("services", "a.b", "ports", 0, "x y")) == 'services["a.b"].ports[0]["x y"]'
    parsed = parse_env_text("# c\nexport A=1 # t\nB='x y'\nC=\"q\" # t\nD\nE=\n F = a b\n", "env")
    assert parsed == {"A": "1", "B": "x y", "C": "q", "E": "", "F": "a b"}
    text = "a: # c\n- x: [p, 'q,r', \"s\"] # c\n  y: {}\n-\n  - |\n    t $U\n\n\"b # c\": >-\n c\nd: e#f # g\n"
    assert dict(scan_compose(text)) == {
        ("a", 0, "x", 0): "p", ("a", 0, "x", 1): "q,r", ("a", 0, "x", 2): "s", ("a", 0, "y"): None,
        ("a", 1, 0): "t $U\n", ("b # c",): "c", ("d",): "e#f",
    }


def _dst_slot(rng: random.Random, serial: int, baseline: dict[str, str], host: dict[str, str]) -> tuple[str, str | None]:
    name, word = f"VAR_{serial}", f"{DST_MARK}w{serial}"
    op = rng.choice(tuple(_DST_ORACLE))
    if rng.random() < 0.6:
        baseline[name] = rng.choice(("", f"{DST_MARK}b{serial}"))
    choice = rng.randrange(4)
    if choice < 2:
        host[name] = ("", f"{DST_MARK}h{serial}")[choice]
    elif choice == 2 and name in baseline:
        host[name] = baseline[name]
    template = f"${{{name}{op}{word}}}" if op else rng.choice((f"${name}", f"${{{name}}}"))
    outcomes: list[str | None] = []
    for env in (baseline, {**baseline, **host}):
        value = env.get(name)
        symbol = _DST_ORACLE[op][0 if value is None else 1 if value == "" else 2]
        outcomes.append({"V": value, "D": word, " ": "", "E": None}[symbol])
    if outcomes[0] == outcomes[1]:
        return template, "unrenderable" if outcomes[0] is None else None
    kinds = ("required_without_host", "required_with_host", "value")
    return template, kinds[0 if outcomes[0] is None else 1 if outcomes[1] is None else 2]


def _dst_document(rng: random.Random) -> tuple[str, dict[str, str], dict[str, str], dict[str, str]]:
    baseline: dict[str, str] = {}
    host: dict[str, str] = {}
    expected: dict[str, str] = {}
    serials = itertools.count()
    lines = ["---", "# generated", "services:"]

    def slot(path: str, prefix: str = "", styles: int = 4) -> str:
        template, kind = _dst_slot(rng, next(serials), baseline, host)
        expected.update({path: kind} if kind else {})
        text = f"{prefix}pre-{template}-post"
        return (json.dumps(text), f"'{text}'", f"{text} # note", text)[rng.randrange(styles)]

    for number in range(rng.randrange(1, 4)):
        base, as_list, count = f"services.svc{number}", rng.random() < 0.5, rng.randrange(1, 4)
        lines += [f"  svc{number}:", f"    image: {slot(base + '.image')}", "    environment:"]
        for index in range(count):
            if as_list:
                lines.append(f"    - {slot(f'{base}.environment[{index}]', f'KEY_{index}=')}")
            else:
                lines.append(f"      KEY_{index}: {slot(f'{base}.environment.KEY_{index}')}")
        lines.append(f"    - PASS_{number}" if as_list else f"      PASS_{number}:")
        if rng.random() < 0.5:
            host[f"PASS_{number}"] = DST_MARK + "p"
            expected[f"{base}.environment" + (f"[{count}]" if as_list else f".PASS_{number}")] = "passthrough"
        if rng.random() < 0.5:
            items = [slot(f"{base}.command[{index}]", styles=2) for index in range(2)]
            lines.append(f"    command: [{items[0]}, {items[1]} ]")
        else:
            lines += ["    command:", f"      - {slot(base + '.command[0]')}", "      -", "", "        x: 1"]
        label = base + '.labels["com.example.tag"]'
        lines += ["    labels:", f"      com.example.tag: {slot(label)}", "    healthcheck:", "      test: |-"]
        lines += [f"        probe {slot(base + '.healthcheck.test')}", "", "        done # kept"]
    lines += ["networks:", "  net:", f"    name: {slot('networks.net.name')}"]
    return "\n".join(lines) + "\n", baseline, host, expected


def _dst_seed(seed: int) -> None:
    rng = random.Random(seed)
    text, baseline, host, expected = _dst_document(rng)
    row = diff_document("doc", text, baseline, host)
    actual = {item["path"]: item["kind"] for item in row["changed"]} | dict.fromkeys(row["unrenderable"], "unrenderable")
    assert actual == expected, (seed, actual, expected)
    for item in row["changed"]:
        prefix = "networks." if item["service"] is None else f"services.{item['service']}."
        assert item["path"].startswith(prefix) and item["variables"], (seed, item)
    report = build_report([("doc", text, baseline)], host)
    assert report["ok"] == (not expected) and report["documents"] == [row]
    assert report["changed_paths"] + report["unrenderable_paths"] == len(expected)
    assert DST_MARK not in canon(report) + format_text(report), seed
    assert diff_document("doc", text, baseline, {})["changed"] == [] and row["scalars"] > 0
    for _ in range(4):
        with suppress(ValueError):
            diff_document("torn", text[: rng.randrange(len(text))], baseline, host)


def _dst_faults(root: Path) -> None:
    secret = f"{DST_MARK}x"
    bodies = (
        f"services:\n\tweb: {secret}\n", f"services:\n  web: &a {secret}\n",
        f"services:\n  web:\n    image: *{secret}\n", f"services:\n  web: {secret}\n    deep: 1\n",
        f"services: [a, {{b: {secret}}}]\n", f'services:\n  web:\n    image: "{secret}\n',
        f"services:\n  web: 1\n---\nb: {secret}\n", f"- {secret}\n", f"version: {secret}\n",
        f"services: {secret}\n", f"services:\n  - - {secret}\n", f"services: [{secret}]\n",
        f'services:\n  web:\n    image: "{secret}${{"\n', f"services:\n  web:\n    image: {secret}${{X:=1}}\n",
        f"services:\n  web:\n    <<: {secret}\n", f'services:\n  web: "\\q{secret}"\n',
        f"services:\n  web: {{a: {secret}}}\n", f"services:\n  web:\n    {secret}\n",
        f"services:\n  web:\n    a:\n      b: 1\n     c: {secret}\n",
        "services:\n" + "".join(f"{' ' * depth}k:\n" for depth in range(1, MAX_DEPTH + 2)),
    )
    for index, body in enumerate(bodies):
        path = root / f"fault-{index}.yaml"
        path.write_text(body, encoding="utf-8")
        code, output, errors = _capture(lambda path=path: main([str(path), "--host-env-file", os.devnull]))
        assert code == 2 and output == "" and "error:" in errors and str(path) in errors, body
    good, binary, bad_env = root / "fault-good.yaml", root / "fault-bytes.yaml", root / "fault.env"
    good.write_text('services:\n  web:\n    image: "app:${TAG:-latest}"\n', encoding="utf-8")
    binary.write_bytes(b"services:\n  web: \xff\xfe\n")
    bad_env.write_text(f"TAG=1\n={secret}\n", encoding="utf-8")
    argvs = (
        [], [str(binary)], [str(root / "missing.yaml")], [str(root)], [str(good), "--env-file", str(bad_env)],
        [str(good), "--host-env-file", str(bad_env)], [str(good), "--host-env-file", str(binary)],
        [str(good), "--env-file", str(root / "no.env")], [str(good), "--out", str(good / "report.txt")],
        [str(good)] * (MAX_DOCUMENTS + 1),
    )
    for argv in argvs:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    target = root / "fault-full.txt"
    with patch.object(Path, "write_text", side_effect=OSError(errno.ENOSPC, "No space left on device")):
        code, output, errors = _capture(lambda: main([str(good), "--out", str(target)]))
    assert code == 2 and output == "" and "No space left" in errors and not target.exists()


def _dst_suites() -> None:
    documents: list[tuple[str, str, Env]] = []
    for content in builder.all_contents()[:MAX_DOCUMENTS]:
        for mode in content.modes:
            seats = spec.seats_for(content, mode)
            tokens = builder.seat_tokens(content, mode, builder.DEFAULT_TOKEN_SEED)
            text = builder._compose_with_tokens(seats, mode, tokens)
            leaves = dict(scan_compose(text))
            assert all(leaves["services", seat, "environment", "SEAT_TOKEN"] == tokens[seat] for seat in seats)
            assert all(leaves["networks", f"{seat}-world", "internal"] == "true" for seat in seats)
            assert leaves["services", "main", "healthcheck", "test", 2] == "-c"
            documents.append((spec.task_dir_name(content, mode), text, {}))
    names = ("SEAT_TOKENS", "SEAT_TOKEN", "SEAT_NAME", "RS_URL", "RS_MODE", "PATH", "HOME", "main")
    report = build_report(documents, dict.fromkeys(names, DST_MARK))
    assert report["ok"] and report["documents_checked"] == len(documents) > 1
    assert all(row["services"] >= 2 and row["interpolated"] == 0 for row in report["documents"])


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and errors == "" and "--host-env-file" in output and "--strict" in output
    compose = root / "task" / "environment" / "docker-compose.yaml"
    compose.parent.mkdir(parents=True, exist_ok=True)
    compose.write_text(
        "services:\n  web:\n    image: app:${TAG:-latest}\n    environment:\n      - DEBUG\n"
        "      - \"${LEAK}\"\n      - MODE=${MODE?needed}\n    ports: [\"${PORT:-80}:80\", 9000]\n"
        "  db:\n    image: db:$TAG\n    environment:\n      PGPASSWORD:\n      FIXED: plain\n",
        encoding="utf-8",
    )
    (compose.parent / ".env").write_text(f"TAG={DST_MARK}1\nMODE=dev\n", encoding="utf-8")
    recorded = root / "host.env"
    recorded.write_text(f"TAG={DST_MARK}\nDEBUG={DST_MARK}\nLEAK={DST_MARK}\nPGPASSWORD={DST_MARK}\nU=1\n", encoding="utf-8")
    argv = [str(compose), "--host-env-file", str(recorded), "--json"]
    code, output, errors = _capture(lambda: main(argv))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and not report["ok"]
    assert report["host_variables"] == 5 and report["documents"][0]["baseline_variables"] == 2
    assert [(item["path"], item["kind"], item["variables"]) for item in report["documents"][0]["changed"]] == [
        ("services.web.image", "value", ["TAG"]), ("services.web.environment[0]", "passthrough", ["DEBUG"]),
        ("services.web.environment[1]", "value", ["LEAK"]), ("services.db.image", "value", ["TAG"]),
        ("services.db.environment.PGPASSWORD", "passthrough", ["PGPASSWORD"]),
    ]
    target = root / "nested" / "report.json"
    code, quiet, errors = _capture(lambda: main([*argv, "--strict", "--out", str(target)]))
    assert code == 1 and quiet == "" and errors == "" and target.read_text(encoding="utf-8") == output
    with patch.dict(os.environ, {"TAG": f"{DST_MARK}1", "MODE": "", "PORT": ""}, clear=True):
        code, text, errors = _capture(lambda: main([str(compose), "--strict"]))
    assert code == 1 and errors == "" and "ok=False" in text and "host_variables=3" in text
    assert "  CHANGED services.web.environment[2] kind=value service=web variables=MODE\n" in text
    assert text.count("CHANGED") == 1 and "UNRENDERABLE" not in text
    code, text, errors = _capture(lambda: main([str(compose), "--host-env-file", os.devnull, "--strict"]))
    assert code == 0 and errors == "" and "ok=True" in text and "changed_paths=0 unrenderable_paths=0" in text
    argv = [str(compose), "--env-file", os.devnull, "--host-env-file", os.devnull, "--strict"]
    code, text, errors = _capture(lambda: main(argv))
    assert code == 1 and errors == "" and "  UNRENDERABLE services.web.environment[2]\n" in text
    assert "changed_paths=0 unrenderable_paths=1" in text and "baseline_variables=0" in text
    args = build_parser().parse_args(["x.yaml"])
    assert (args.compose, args.env_file, args.host_env_file, args.out) == ([Path("x.yaml")], [], None, None)
    assert not args.strict and not args.json


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_semantics()
    for seed in DST_SEEDS:
        _dst_seed(seed)
    _dst_faults(root)
    _dst_suites()
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
