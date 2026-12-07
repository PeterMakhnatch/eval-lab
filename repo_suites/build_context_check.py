from __future__ import annotations

import argparse
import io
import json
import os
import posixpath
import random
import re
import shlex
import stat
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .rt_common import canon

MAX_TEXT = 256 * 1024
MAX_VISITS = 50_000
MAX_INPUTS = 512
_Tokens = tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class Rule:
    line: int
    pattern: str
    negated: bool
    tokens: _Tokens


def _class_char(pattern: str, i: int) -> tuple[str, int]:
    if i == len(pattern) or pattern[i] in "-]":
        raise ValueError("invalid character class")
    i += int(pattern[i] == "\\")
    if i == len(pattern):
        raise ValueError("trailing escape")
    return pattern[i], i + 1


def _class(pattern: str, i: int) -> tuple[str, int]:
    negated = pattern.startswith("^", i)
    i += int(negated)
    body = []
    while i < len(pattern) and pattern[i] != "]":
        lo, i = _class_char(pattern, i)
        term = re.escape(lo)
        if pattern.startswith("-", i):
            hi, i = _class_char(pattern, i + 1)
            if lo > hi:
                raise ValueError("reversed range")
            term += "-" + re.escape(hi)
        body.append(term)
    if not body or i == len(pattern):
        raise ValueError("invalid character class")
    return "[" + ("^" if negated else "") + "".join(body) + "]", i + 1


def _tokens(pattern: str, docker: bool = True) -> _Tokens:
    result: list[tuple[str, str]] = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        i += 1
        if ch == "\\":
            if i >= len(pattern):
                raise ValueError("trailing escape")
            result.append(("literal", pattern[i]))
            i += 1
        elif ch == "[":
            value, i = _class(pattern, i)
            result.append(("class", value))
        elif ch == "?":
            result.append(("?", ""))
        elif ch == "*":
            if docker and i < len(pattern) and pattern[i] == "*":
                i += 1
                if i < len(pattern) and pattern[i] == "/":
                    i += 1
                kind = "tail" if i == len(pattern) else "dirs"
                if i == 2 and not any(ch in pattern[i:] for ch in r"\[*?"):
                    kind = "any"
                result.append((kind, ""))
            else:
                if not docker:
                    while i < len(pattern) and pattern[i] == "*":
                        i += 1
                if not result or result[-1][0] != "*":
                    result.append(("*", ""))
        else:
            result.append(("literal", ch))
    return tuple(result)


def _compile(raw: str) -> _Tokens:
    negated = raw.startswith("!")
    pattern = raw[1:].strip() if negated else raw
    if not pattern:
        raise ValueError("empty exclusion pattern")
    if pattern.startswith("/"):
        pattern = "/" + pattern.lstrip("/")
    pattern = posixpath.normpath(pattern)
    if len(pattern) > 1 and pattern.startswith("/"):
        pattern = pattern[1:]
    return _tokens(pattern)


def _rules(text: str) -> list[Rule]:
    rules: list[Rule] = []
    for number, line in enumerate(text.split("\n"), 1):
        if line.startswith("#"):
            continue
        pattern = line.strip()
        if not pattern:
            continue
        try:
            if len(rules) == 4096 or len(pattern) > 4096:
                raise ValueError("ignore rule limit exceeded")
            tokens = _compile(pattern)
        except ValueError as error:
            raise ValueError(f"line {number}: {error}") from error
        rules.append(Rule(number, pattern, pattern.startswith("!"), tokens))
    return rules


def _matches(tokens: _Tokens, path: str, parents: bool = False) -> bool:
    ends = {0}
    for kind, value in tokens:
        if not ends:
            return False
        if kind == "tail":
            return True
        if kind == "*":
            for i in range(min(ends), len(path)):
                if i in ends and path[i] != "/":
                    ends.add(i + 1)
        elif kind in ("dirs", "any"):
            ends.update(i + 1 for i in range(min(ends), len(path)) if kind == "any" or path[i] == "/")
        elif kind == "class":
            matcher = re.compile(value)
            ends = {i + 1 for i in ends if i < len(path) and matcher.match(path, i)}
        elif kind == "?":
            ends = {i + 1 for i in ends if i < len(path) and path[i] != "/"}
        else:
            ends = {i + 1 for i in ends if i < len(path) and path[i] == value}
    return len(path) in ends or (parents and any(path[i] == "/" for i in ends))


def _deciding(rules: list[Rule], path: str) -> Rule | None:
    if path == ".":
        return None
    return next((r for r in reversed(rules) if _matches(r.tokens, path, parents=True)), None)


_DIRECTIVE = re.compile(r"#\s*(escape|syntax|check)\s*=\s*(\S+)\s*", re.I)
_FLAG = re.compile(r"""(--[a-z0-9-]+)(?:=([^\s"'\\]+))?(?:\s+|$)""")
_REMOTE = re.compile(r"(?:https?|git|ssh)://|[\w-]+@[\w.-]+:")


def _error(line: int, message: str) -> ValueError:
    return ValueError(f"line {line}: {message}; use --input for resolved paths")


def _logical(lines: list[str], i: int, escape: str) -> tuple[str, int]:
    start = i + 1
    parts = []
    while i < len(lines):
        raw = lines[i]
        i += 1
        trimmed = raw.rstrip()
        count = len(trimmed) - len(trimmed.rstrip(escape))
        if count != 1:
            parts.append(trimmed)
            return "".join(parts).strip(), i
        parts.append(trimmed[:-1])
        while i < len(lines) and (not lines[i].strip() or lines[i].lstrip().startswith("#")):
            i += 1
    raise _error(start, "unterminated line continuation")


def _flags(text: str, line: int, allow_from: bool) -> tuple[str, bool]:
    valued = {"--chown", "--chmod", "--checksum", "--exclude", "--from"}
    boolean = {"--link", "--parents", "--keep-git-dir", "--unpack"}
    while text.startswith("--"):
        match = _FLAG.match(text)
        if not match:
            raise _error(line, "unsupported COPY/ADD flag syntax")
        flag, value = match.groups()
        if flag not in valued and flag not in boolean:
            raise _error(line, f"unsupported COPY/ADD flag {flag}")
        text = text[match.end():]
        if flag in valued and value is None:
            raise _error(line, f"missing value for {flag}")
        if flag == "--from":
            if not allow_from:
                raise _error(line, "ADD does not support --from")
            return "", True
    return text, False


def _operands(text: str, line: int, escape: str) -> list[str]:
    if text.lstrip().startswith("["):
        try:
            values = json.loads(text)
        except (json.JSONDecodeError, RecursionError) as exc:
            raise _error(line, "invalid JSON array form") from exc
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise _error(line, "JSON array form requires string operands")
    else:
        try:
            values = text.split()
            for i, word in enumerate(values):
                if any(ch in word for ch in (escape, "'", '"')):
                    lexer = shlex.shlex(word, posix=True)
                    lexer.whitespace_split, lexer.commenters, lexer.escape = True, "", escape
                    values[i], = lexer
        except ValueError as exc:
            raise _error(line, "unsupported shell-form quoting") from exc
    if not 2 <= len(values) <= MAX_INPUTS + 1:
        raise _error(line, "COPY/ADD needs 1 to 512 sources and one destination")
    if any(not value for value in values):
        raise _error(line, "empty COPY/ADD operand")
    return values


def _sources(text: str) -> list[tuple[int, str]]:
    lines = text.splitlines()
    result = []
    escape = "\\"
    directives = True
    i = 0
    while i < len(lines):
        line = i + 1
        stripped = lines[i].strip()
        if directives and (match := _DIRECTIVE.fullmatch(stripped)):
            if match[1].lower() == "escape":
                escape = match[2]
                if escape not in {"\\", "`"}:
                    raise _error(line, "invalid escape directive")
            i += 1
            continue
        if not stripped or stripped.startswith("#"):
            directives = False
            i += 1
            continue
        directives = False
        statement, i = _logical(lines, i, escape)
        fields = statement.split(None, 1)
        if not fields:
            continue
        command = fields[0].upper()
        args = fields[1] if len(fields) == 2 else ""
        if "<<" in args and command in {"RUN", "COPY", "ADD", "ONBUILD"}:
            raise _error(line, "heredoc syntax needs explicit inputs")
        if command not in {"COPY", "ADD"}:
            continue
        args, external = _flags(args, line, command == "COPY")
        if external:
            continue
        values = _operands(args, line, escape)
        for source in values[:-1]:
            if command == "ADD" and _REMOTE.match(source):
                continue
            if "$" in source:
                raise _error(line, f"dynamic source {source!r} is unsupported")
            if len(result) == MAX_INPUTS:
                raise _error(line, "source limit exceeded")
            result.append((line, source))
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.build_context_check",
        description="Check local Docker COPY and ADD sources without running a build.",
    )
    parser.add_argument("--context", type=Path, default=Path("."), help="build context directory (default: .)")
    parser.add_argument("-f", "--dockerfile", type=Path, default=Path("Dockerfile"),
                        help="Dockerfile, relative to the context or absolute (default: Dockerfile)")
    parser.add_argument("--input", action="append", metavar="PATH",
                        help="check this literal context-relative path instead of reading COPY/ADD; repeatable")
    parser.add_argument("--strict", action="store_true", help="exit 1 if a source is missing or fully excluded")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _read_text(path: Path) -> str:
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError(f"expected a regular file: {path}")
    with path.open("rb") as stream:
        raw = stream.read(MAX_TEXT + 1)
    if len(raw) > MAX_TEXT:
        raise ValueError(f"{path}: exceeds {MAX_TEXT} bytes")
    return raw.decode("utf-8-sig")


def _ignore(context: Path, dockerfile: Path) -> tuple[str | None, list[Rule]]:
    for path in (dockerfile.with_name(dockerfile.name + ".dockerignore"), context / ".dockerignore"):
        try:
            text = _read_text(path)
        except FileNotFoundError:
            continue
        name = os.path.relpath(path, context)
        try:
            return name, _rules(text)
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from exc
    return None, []


@dataclass
class _Budget:
    remaining: int = MAX_VISITS

    def spend(self) -> None:
        if self.remaining == 0:
            raise ValueError(f"context scan exceeds {MAX_VISITS} entries; use narrower --input paths")
        self.remaining -= 1


def _names(directory: Path, budget: _Budget) -> list[str]:
    names = []
    with os.scandir(directory) as entries:
        for entry in entries:
            budget.spend()
            names.append(entry.name)
    return sorted(names)


def _mode(path: Path) -> int:
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return 0


def _candidates(context: Path, source: str, literal: bool, budget: _Budget) -> list[tuple[Path, int]]:
    if not source or len(source) > 4096 or "\0" in source:
        raise ValueError(f"invalid build input: {source!r}")
    if literal and (source.startswith("/") or ".." in source.split("/")):
        raise ValueError(f"--input must be relative to the context: {source!r}")
    parts = Path(posixpath.normpath("/" + source.lstrip("/")).lstrip("/")).parts
    candidates = [(context, stat.S_IFDIR)]
    for part in parts:
        matcher = _tokens(part, docker=False) if not literal and any(ch in part for ch in "*?[\\") else None
        matches = []
        for parent, mode in candidates:
            if stat.S_ISLNK(mode):
                raise ValueError(f"cannot inspect a source through a symlink: {parent}")
            if not stat.S_ISDIR(mode):
                continue
            names = _names(parent, budget) if matcher else (part,)
            for name in names:
                if matcher and not _matches(matcher, name):
                    continue
                budget.spend()
                path = parent / name
                if child_mode := _mode(path):
                    matches.append((path, child_mode))
        candidates = matches
        if not candidates:
            break
    return candidates


def _included_child(context: Path, directory: Path, rules: list[Rule], budget: _Budget) -> tuple[str, Rule] | None:
    pending = [directory]
    while pending:
        parent = pending.pop()
        for name in _names(parent, budget):
            child = parent / name
            relative = child.relative_to(context).as_posix()
            rule = _deciding(rules, relative)
            assert rule is not None
            if rule.negated:
                return relative, rule
            if stat.S_ISDIR(_mode(child)):
                pending.append(child)
    return None


def _match(context: Path, path: Path, mode: int, rules: list[Rule], ignore: str | None,
           budget: _Budget) -> dict[str, Any]:
    relative = path.relative_to(context).as_posix()
    rule = _deciding(rules, relative)
    via = None
    if rule and not rule.negated and stat.S_ISDIR(mode) and any(r.negated and r.line > rule.line for r in rules):
        witness = _included_child(context, path, rules, budget)
        if witness:
            via, rule = witness
    return {
        "path": relative, "status": "excluded" if rule and not rule.negated else "included",
        "rule": {"file": ignore, "line": rule.line, "pattern": rule.pattern} if rule else None,
        "via": via,
    }


def build_report(context: Path, dockerfile: Path, inputs: Sequence[str] = ()) -> dict[str, Any]:
    context = context.resolve(strict=True)
    if not context.is_dir():
        raise ValueError(f"not a build context directory: {context}")
    if len(inputs) > MAX_INPUTS:
        raise ValueError(f"expected at most {MAX_INPUTS} inputs")
    dockerfile = context / dockerfile
    ignore, rules = _ignore(context, dockerfile)
    sources = [(0, source) for source in inputs] if inputs else _sources(_read_text(dockerfile))
    if len(sources) > MAX_INPUTS:
        raise ValueError(f"expected at most {MAX_INPUTS} local sources")
    budget = _Budget()
    rows = []
    for line, source in sources:
        candidates = _candidates(context, source, bool(inputs), budget)
        matches = [_match(context, p, m, rules, ignore, budget) for p, m in candidates]
        visible = any(match["status"] == "included" for match in matches)
        status = "included" if visible else "excluded" if matches else "missing"
        rows.append({"source": source, "line": line or None, "status": status, "matches": matches})
    return {"dockerfile": os.path.relpath(dockerfile, context), "ignore_file": ignore, "inputs": rows,
            "ok": all(row["status"] == "included" for row in rows)}


def _render(report: dict[str, Any]) -> str:
    lines = [f"Dockerfile: {report['dockerfile']}; ignore file: {report['ignore_file'] or '(none)'}"]
    for row in report["inputs"]:
        prefix = f"{report['dockerfile']}:{row['line']}: " if row["line"] else ""
        lines.append(f"{prefix}{row['source']}: {row['status']}")
        for match in row["matches"]:
            if rule := match["rule"]:
                via = f" via {match['via']}" if match["via"] else ""
                lines.append(f"  {match['path']}: {match['status']}{via} by {rule['file']}:{rule['line']}: {rule['pattern']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.context, args.dockerfile, args.input or ())
        text = (canon(report) if args.json else _render(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        sys.stdout.write(text)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_rule_order(context: Path) -> None:
    rng = random.Random(314159)
    target = context / "src/file"
    assert target.is_file()
    choices = (("**/f?le", True), ("/src/", True), ("src", True), ("file", False), ("src/*/file", False))
    lines: list[str] = []
    decision = None
    included = True
    for step in range(1, 25):
        pattern, matches = rng.choice(choices)
        negate = rng.choice((False, True))
        raw = "!" + pattern if negate else pattern
        lines.append(raw)
        if matches:
            decision = {"file": ".dockerignore", "line": step, "pattern": raw}
            included = negate
        (context / ".dockerignore").write_text("\n".join(lines), encoding="utf-8")
        if step % 3 == 0:
            target.unlink()
        else:
            target.touch()
        row = build_report(context, Path("Dockerfile"), ["src/file"])["inputs"][0]
        if step % 3 == 0:
            assert row["status"] == "missing" and not row["matches"]
        else:
            assert (row["status"] == "included") == included and row["matches"][0]["rule"] == decision


def _capture(args: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_local(context: Path, root: Path) -> None:
    dockerfile = context / "Dockerfile"
    dockerfile.write_text("FROM scratch\nCOPY src/*.cfg /app/\nADD --chown=1 \\\n# two local sources\n"
                          '["src/keep.cfg", "src/a b.txt", "/opt/"]\n'
                          "COPY --from=other /stage /opt/\nADD https://example.invalid/pkg /tmp/\n",
                          encoding="utf-8")
    src = context / "src"
    src.mkdir()
    for name in ("keep.cfg", "hide.cfg", "a b.txt"):
        (src / name).touch()
    args = ("--context", str(context))
    code, clean, errors = _capture((*args, "--strict", "--json"))
    data = json.loads(clean)
    assert code == 0 and not errors and data["ok"] and data["ignore_file"] is None
    assert [(r["line"], r["source"]) for r in data["inputs"]] == [
        (2, "src/*.cfg"), (3, "src/keep.cfg"), (3, "src/a b.txt")]
    ignore = context / ".dockerignore"
    ignore.write_text("# this is not a pattern\n**/*.cfg\n!src/keep.cfg\nsrc/a b.txt\n", encoding="utf-8")
    code, text, errors = _capture((*args, "--strict"))
    assert code == 1 and not errors and "src/a b.txt: excluded by .dockerignore:4: src/a b.txt" in text
    out = root / "reports" / "actual.json"
    code, text, errors = _capture((*args, "--out", str(out), "--json"))
    assert code == 0 and not errors and text == out.read_text(encoding="utf-8")
    data = json.loads(text)
    assert not data["ok"] and text == canon(data) + "\n"
    glob, keep, hidden = data["inputs"]
    assert glob["status"] == keep["status"] == "included" and hidden["status"] == "excluded"
    assert [(m["path"], m["status"], m["rule"]["line"]) for m in glob["matches"]] == [
        ("src/hide.cfg", "excluded", 2), ("src/keep.cfg", "included", 3)]
    (src / "a b.txt").unlink()
    code, text, errors = _capture((*args, "--strict", "--json"))
    assert code == 1 and not errors
    assert json.loads(text)["inputs"][-1] == {"line": 3, "source": "src/a b.txt", "status": "missing", "matches": []}
    (src / "keep.cfg").unlink()
    assert build_report(context, dockerfile)["inputs"][0]["status"] == "excluded"
    (src / "hide.cfg").unlink()
    assert build_report(context, dockerfile)["inputs"][0]["status"] == "missing"


def _dst_specific(context: Path) -> None:
    dockerfile = Path("build/release.Dockerfile")
    (context / dockerfile.parent).mkdir()
    (context / dockerfile).write_text("FROM scratch\nCOPY src/file /out\n", encoding="utf-8")
    (context / "src/file").touch()
    (context / ".dockerignore").write_text("src\n", encoding="utf-8")
    specific = "build/release.Dockerfile.dockerignore"
    path = context / specific
    args = ("--context", str(context), "-f", str(dockerfile), "--strict", "--json")
    assert _capture(args)[0] == 1
    for rules in ("", "file\n"):
        path.write_text(rules, encoding="utf-8")
        code, raw, errors = _capture(args)
        report = json.loads(raw)
        assert code == 0 and not errors and report["ignore_file"] == specific
        assert report["inputs"][0]["matches"][0]["rule"] is None
    for rules, status, line, pattern in (
        ("/src/\n", "excluded", 1, "/src/"),
        ("/src/\n!**/file\n", "included", 2, "!**/file"),
        ("/src/\n!**/file\nsrc/f?l[e]\n", "excluded", 3, "src/f?l[e]"),
    ):
        path.write_text(rules, encoding="utf-8")
        code, raw, errors = _capture((*args, "--input", "src/file", "--input", "src"))
        file, parent = json.loads(raw)["inputs"]
        assert not errors and code == int(status == "excluded")
        assert file["status"] == parent["status"] == status
        assert file["matches"][0]["rule"] == {"file": specific, "line": line, "pattern": pattern}
        assert parent["matches"][0]["via"] == ("src/file" if status == "included" else None)


def _dst_errors(context: Path) -> None:
    args = ("--context", str(context), "--json")
    ignore = context / ".dockerignore"
    ignore.write_text("**/ok\n!\n", encoding="utf-8")
    code, text, errors = _capture((*args, "--input", "src/file"))
    assert code == 2 and not text and ".dockerignore" in errors
    ignore.unlink()
    (context / "Dockerfile").write_text("FROM scratch\nCOPY $NAME /opt/\n", encoding="utf-8")
    code, text, errors = _capture(args)
    assert code == 2 and not text and "--input" in errors
    assert _capture((*args, "--strict", "--input", "src/file"))[0] == 0
    code, text, errors = _capture((*args, "--input", "../outside"))
    assert code == 2 and not text and "relative to the context" in errors
    code, text, errors = _capture(("--help",))
    assert code == 0 and not errors and "--context" in text and "--input" in text


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        context = Path(tmp) / "context"
        context.mkdir()
        _dst_local(context, Path(tmp))
        _dst_specific(context)
        _dst_errors(context)
        _dst_rule_order(context)


if __name__ == "__main__":
    raise SystemExit(main())
