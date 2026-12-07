from __future__ import annotations

import argparse
import json
import random
import re
import shlex
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import TypedDict

from .rt_common import canon

MAX_FILES = 64
MAX_BYTES = 256 * 1024
MAX_TOKENS = 32768
PIPE = {"|", "|&"}
CHAIN = {"&&", "||"}
BREAKS = {";", "\n", "&", "(", ")", *CHAIN}
TOKEN = re.compile(
    r"(?P<space>[ \t\r]++|\\\n)|(?P<comment>\#[^\n]*)|(?P<break>\n)|"
    r"(?P<function>[a-zA-Z_][a-zA-Z_0-9]*[ \t]*\([ \t]*\))|"
    r"(?P<op>\|[|&]?|&&|&>>?|[<>]&|<<<|<<-?|[();&<>])|"
    r'''(?P<word>(?:[^\s\\'"|;&()<>]++|'[^']*'|"(?:[^"\\]++|\\[\s\S])*+"|\\[\s\S])++)'''
)
IDENT = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]*\Z")
REASON = "a successful tee can mask a failed checker"


class Finding(TypedDict):
    path: str
    line: int
    code: str


class Report(TypedDict):
    schema: int
    scripts_checked: int
    findings: list[Finding]
    ok: bool


@dataclass(frozen=True)
class Statement:
    line: int
    words: tuple[str, ...]
    before: str
    after: str


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_pipeline_status",
        description="Locate shell verifier pipelines where tee can hide the checker's exit status.",
        epilog="Checks literal pipelines ending in tee, not the final verifier verdict. Recognizes "
        "set -o/+o pipefail and exit/return of the two-stage checker's PIPESTATUS[0], directly "
        "or through a saved variable. Does not execute scripts, expand aliases, or follow calls.",
    )
    parser.add_argument("paths", nargs="+", type=Path, help="shell scripts or task directories containing tests/test.sh")
    parser.add_argument("--assume-pipefail", action="store_true", help="assume the invoking shell enables pipefail on entry")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a pipeline can mask failure")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _skip_documents(text: str, pos: int, delimiters: list[tuple[str, bool]]) -> int:
    for delimiter, strip_tabs in delimiters:
        indent = r"\t*" if strip_tabs else ""
        end = re.compile(rf"^{indent}{re.escape(delimiter)}(?:\n|\Z)", re.M).search(text, pos)
        if end is None:
            raise ValueError(f"unterminated here-document on line {text.count(chr(10), 0, pos)}")
        pos = end.end()
    return pos


def _tokens(text: str) -> Iterator[tuple[int, str]]:
    assert len(text) <= MAX_BYTES
    pos, line = 0, 1
    delimiters: list[tuple[str, bool]] = []
    redirect = ""
    for _ in range(MAX_TOKENS):
        if pos == len(text):
            return
        match = TOKEN.match(text, pos)
        if match is None:
            raise ValueError(f"unsupported or unterminated shell token on line {line}")
        word = match[0]
        end = match.end()
        if word == "\n" and delimiters:
            end = _skip_documents(text, end, delimiters)
            delimiters.clear()
        if match.lastgroup not in ("space", "comment"):
            if redirect:
                if match.lastgroup != "word":
                    raise ValueError(f"expected a here-document delimiter on line {line}")
                delimiters.append((shlex.split(word)[0], redirect == "<<-"))
                redirect = ""
            if word in ("<<", "<<-"):
                redirect = word
            yield line, word
        line += text.count("\n", pos, end)
        pos = end
    if pos != len(text):
        raise ValueError(f"shell script exceeds {MAX_TOKENS} tokens")


def _statements(text: str) -> list[Statement]:
    statements: list[Statement] = []
    words: list[str] = []
    start, before = 1, ";"
    for line, word in _tokens(text):
        if word == "\n" and (not words or words[-1] in PIPE):
            continue
        if word not in BREAKS:
            if not words:
                start = line
            words.append(word)
            continue
        if words:
            statements.append(Statement(start, tuple(words), before, word))
            words.clear()
        if word in ("(", ")"):
            statements.append(Statement(line, (word,), before, word))
        before = word
    if words:
        statements.append(Statement(start, tuple(words), before, "\n"))
    return statements


def _set_option(words: tuple[str, ...], active: bool) -> bool:
    assert words and words[0] == "set"
    index = 1
    while index < len(words):
        flag = words[index]
        if re.fullmatch(r"[-+][a-zA-Z]+", flag) is None:
            break
        if flag.endswith("o"):
            index += 1
            if index < len(words) and words[index] == "pipefail":
                active = flag[0] == "-"
        index += 1
    return active


def _tee(words: tuple[str, ...]) -> bool:
    index = next((i for i in reversed(range(len(words))) if words[i] in PIPE), -1)
    if index < 0:
        return False
    index += 1
    if words[index:index + 1] == ("command",):
        index += 1
    if index >= len(words):
        return False
    name = shlex.split(words[index])
    return bool(name and name[0].rsplit("/", 1)[-1] == "tee")


def _expands(word: str, expr: str) -> bool:
    return word in (expr, f'"{expr}"')


def _propagates(statements: Sequence[Statement], index: int) -> bool:
    stmt = statements[index]
    if sum(word in PIPE for word in stmt.words) != 1:
        return False
    if stmt.after not in ("\n", ";", "&&") or index + 1 >= len(statements):
        return False
    following = statements[index + 1]
    if following.after == "&":
        return False
    words = following.words
    if len(words) == 2 and words[0] in ("exit", "return"):
        return _expands(words[1], "${PIPESTATUS[0]}")
    if len(words) != 1 or following.after not in ("\n", ";"):
        return False
    name, sep, value = words[0].partition("=")
    if not sep or not IDENT.fullmatch(name) or not _expands(value, "${PIPESTATUS[0]}"):
        return False
    for pos in range(index + 2, len(statements)):
        stmt = statements[pos]
        if stmt.after == "&":
            break
        if len(stmt.words) == 2 and stmt.words[0] in ("exit", "return"):
            return any(_expands(stmt.words[1], var) for var in (f"${name}", "${" + name + "}"))
        if stmt.words[0] not in ("echo", "printf", ":") or stmt.after not in ("\n", ";"):
            break
        if "-v" in stmt.words or any(word in PIPE or ":=" in word or "$((" in word for word in stmt.words):
            break
    return False


@dataclass
class Scope:
    kind: str
    entry: bool
    other_paths: bool


def _flow(words: tuple[str, ...], stack: list[Scope], active: bool) -> tuple[tuple[str, ...], bool]:
    index = 0
    while index < len(words):
        head = words[index]
        if head == "function" or (head.endswith(")") and head != ")"):
            stack.append(Scope("header", active, True))
            active = False
            index += 2 if head == "function" else 1
            continue
        if head == "{":
            if stack and stack[-1].kind == "header":
                stack[-1].kind = "function"
            else:
                stack.append(Scope("{", active, True))
        elif head in ("if", "while", "until", "for", "("):
            stack.append(Scope(head, active, True))
        elif head == "then" and stack and stack[-1].kind == "if":
            stack[-1].entry = active
        elif head in ("else", "elif") and stack and stack[-1].kind == "if":
            branch = stack[-1]
            branch.other_paths &= active
            active = branch.entry
            if head == "else":
                branch.kind = "if-else"
        elif head in ("fi", "done", ")", "}") and stack:
            closed = stack.pop()
            if closed.kind in ("(", "function"):
                active = closed.entry
            elif closed.kind != "{":
                active = active and closed.other_paths and (closed.kind == "if-else" or closed.entry)
        elif head == "case":
            raise ValueError("case arms are not supported")
        elif head != "do":
            break
        index += 1
    return words[index:], active


def _analyze(path: Path, statements: Sequence[Statement], active: bool) -> list[Finding]:
    findings: list[Finding] = []
    stack: list[Scope] = []
    for index, stmt in enumerate(statements):
        words, active = _flow(stmt.words, stack, active)
        if not active and _tee(words) and not _propagates(statements, index):
            findings.append({"path": str(path), "line": stmt.line, "code": "masked-checker-status"})
        if stmt.after != "&" and words[:1] == ("set",) and not any(word in PIPE for word in words):
            changed = _set_option(words, active)
            active = changed and (active or stmt.before not in CHAIN)
    return findings


def _scan(path: Path, active: bool) -> list[Finding]:
    if not path.is_file():
        raise ValueError(f"not a regular verifier script: {path}")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{path} exceeds {MAX_BYTES} bytes")
    try:
        return _analyze(path, _statements(data.decode("utf-8")), active)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if len(args.paths) > MAX_FILES:
            raise ValueError(f"expected at most {MAX_FILES} verifier scripts")
        scripts = sorted({path / "tests/test.sh" if path.is_dir() else path for path in args.paths})
        findings = [finding for path in scripts for finding in _scan(path, args.assume_pipefail)]
        report: Report = {"schema": 1, "scripts_checked": len(scripts), "ok": not findings, "findings": findings}
        if args.json:
            text = canon(report)
        else:
            lines = [f"{f['path']}:{f['line']}: {REASON}" for f in findings]
            lines.append(f"{len(findings)} finding(s) in {len(scripts)} verifier script(s)")
            text = "\n".join(lines)
        if args.out is None:
            print(text)
        else:
            if args.out.exists() and any(args.out.samefile(script) for script in scripts):
                raise ValueError("output must not overwrite an input script")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


def _dst_cli(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_scripts(base: Path, seed: int) -> tuple[list[str], list[tuple[str, int]]]:
    rng = random.Random(seed)
    pipeline = 'check 2>&1 | tee -a "$log"'
    captured = 'rc="${PIPESTATUS[0]}"'
    scenarios = [
        ("set -e", [pipeline], True),
        ("set -e", [pipeline, 'exit "$?"'], True),
        ("set -eu", [pipeline, 'exit "${PIPESTATUS[1]}"'], True),
        ("set -e", [pipeline, "echo done", 'exit "${PIPESTATUS[0]}"'], True),
        ("set -e", [pipeline, captured, "rc=0", 'exit "$rc"'], True),
        ("set -o pipefail; set +o pipefail", [pipeline], True),
        ("set -euo pipefail", [pipeline], False),
        ("set -e", [pipeline, 'exit "${PIPESTATUS[0]}"'], False),
        ("set -e", [pipeline, captured, 'echo "$rc"', 'exit "${rc}"'], False),
        ("set -e", ['echo "check | tee log"'], False),
        ("set -e", ["cat <<'TEXT'", pipeline, "TEXT"], False),
        ("(set -o pipefail)", [pipeline], True),
        ("unused() { set -o pipefail; }", [pipeline], True),
        ("if false; then set -o pipefail; fi", [pipeline], True),
        ("if true; then set -o pipefail; else set -eo pipefail; fi", [pipeline], False),
        ("set -e", ["run() { " + pipeline + "; }", "run"], True),
        ("set -e", ["check |", "  /usr/bin/tee log"], True),
    ]
    rng.shuffle(scenarios)
    paths: list[str] = []
    expected: list[tuple[str, int]] = []
    for index, (options, body, masked) in enumerate(scenarios):
        script = base / f"check-{index:02}.sh"
        fault = rng.randrange(1, 126)
        lines = ["log=/dev/null", f"check() {{ return {fault}; }}", options]
        lines.extend(rng.choice(("", "# pipeline fixture")) for _ in range(rng.randrange(4)))
        if masked:
            expected.append((str(script), len(lines) + 1))
        script.write_text("\n".join([*lines, *body, ""]), encoding="utf-8")
        paths.append(str(script))
    return paths, expected


def _dst_reports(base: Path) -> None:
    paths, expected = _dst_scripts(base, 9437)
    code, text, errors = _dst_cli(paths)
    assert code == 0 and not errors
    assert text.splitlines()[:-1] == [f"{path}:{line}: {REASON}" for path, line in expected]
    code, text, errors = _dst_cli(["--strict", "--json", *paths])
    assert code == 1 and not errors
    report = json.loads(text)
    assert text == canon(report) + "\n" and not report["ok"]
    assert [(f["path"], f["line"]) for f in report["findings"]] == expected
    assert _dst_cli(["--strict", "--json", *reversed(paths)]) == (code, text, errors)
    output = base / "reports" / "scan.json"
    assert _dst_cli(["--strict", "--json", "--out", str(output), *paths]) == (1, "", "")
    assert output.read_text(encoding="utf-8") == text


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        base = Path(temporary)
        _dst_reports(base)
        task = base / "task" / "tests" / "test.sh"
        task.parent.mkdir(parents=True)
        task.write_text("check | tee log\n", encoding="utf-8")
        code, text, errors = _dst_cli(["--assume-pipefail", "--strict", "--json", str(task.parents[1])])
        assert code == 0 and not errors and json.loads(text)["findings"] == []
        code, text, errors = _dst_cli(["--help"])
        assert code == 0 and not errors and all(flag in text for flag in ("--json", "--strict", "--out"))
        code, text, errors = _dst_cli([str(base / "missing.sh")])
        assert code == 2 and not text and "not a regular verifier script" in errors


if __name__ == "__main__":
    raise SystemExit(main())
