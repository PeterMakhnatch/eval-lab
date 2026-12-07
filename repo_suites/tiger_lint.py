from __future__ import annotations

import argparse
import ast
import io
import itertools
import json
import random
import re
import sys
import tokenize
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeGuard

from .rt_common import canon

SCHEMA = 1
RULES = ("comment", "docstring", "fn_length", "import", "recursion", "unbounded_loop")
SYNTAX_RULE = "syntax"
DEFAULT_MAX_FN_LINES = 70
MAX_FN_LINES_LIMIT = 10_000
DEFAULT_ALLOW = ("repo_suites",)
MAX_FILES = 4_096
MAX_AST_NODES = 500_000
MAX_TOKENS = 500_000
MAX_FUNCTIONS = 20_000
MAX_DST_FRAGMENTS = 12
DST_SEEDS = 32
PACKAGE_DIR = Path(__file__).resolve().parent
INFINITE_ITERATORS = frozenset(("itertools.count", "itertools.cycle"))
ALLOWED_COMMENT_RE = re.compile(
    r"^#\s*(?:"
    r"noqa(?::\s*[A-Z]{1,8}[0-9]{1,5}(?:\s*,\s*[A-Z]{1,8}[0-9]{1,5})*)?"
    r"|(?:type|ty):\s*ignore(?:\[[A-Za-z0-9_,\s-]+\])?"
    r"|pragma:\s*(?:no\s+(?:cover|branch)|allowlist\s+secret)"
    r")\s*$"
)
MODULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
Reader = Callable[[Path], bytes]
Finding = tuple[int, str, str]
Frame = tuple[ast.AST, int | None, str | None]
DST_HEADER = "from __future__ import annotations\n\nimport itertools\n\n\n"
DST_FRAGMENTS: dict[str, tuple[str, dict[str, int]]] = {
    "clean": ("def clean_@(value: int) -> int:\n    return value + @\n", {}),
    "self_recursion": ("def rec_@(n: int) -> int:\n    return rec_@(n - 1) if n else 0\n", {"recursion": 1}),
    "mutual_recursion": (
        "def ping_@(n: int) -> int:\n    return pong_@(n - 1) if n else 0\n\n\n"
        "def pong_@(n: int) -> int:\n    return ping_@(n - 1) if n else 0\n",
        {"recursion": 2},
    ),
    "method_recursion": (
        "class Walker@:\n    def step(self, n: int) -> int:\n        return self.step(n - 1) if n else 0\n",
        {"recursion": 1},
    ),
    "nested_call": ("def outer_@() -> int:\n    def inner() -> int:\n        return @\n\n    return inner()\n", {}),
    "while_true": ("def spin_@() -> None:\n    while True:\n        break\n", {"unbounded_loop": 1}),
    "count_loop": ("def tick_@() -> None:\n    for _ in itertools.count():\n        break\n", {"unbounded_loop": 1}),
    "sentinel_loop": ("def poll_@() -> None:\n    for _ in iter(int, 1):\n        break\n", {"unbounded_loop": 1}),
    "repeat_comprehension": ("def rep_@() -> list[int]:\n    return [x for x in itertools.repeat(@)]\n", {"unbounded_loop": 1}),
    "bounded_loop": (
        "def sum_@(n: int) -> int:\n    total = 0\n    for step in itertools.repeat(n, 3):\n        total += step\n"
        "    while total > @:\n        total -= 1\n    return total\n",
        {},
    ),
    "comment": ("value_@ = @  # tuned by hand\n", {"comment": 1}),
    "directive": ("value_@ = @  # noqa: E501\n", {}),
    "docstring": ('def doc_@() -> None:\n    """Explain."""\n', {"docstring": 1}),
    "class_docstring": ('class Doc@:\n    """Explain."""\n', {"docstring": 1}),
    "foreign_import": ("def load_@() -> None:\n    import vendor_pkg_@\n", {"import": 1}),
    "first_party_import": (
        "def local_@() -> None:\n    import json\n    from repo_suites import spec\n    from . import rt_common\n",
        {},
    ),
}


@dataclass(frozen=True)
class LintConfig:
    rules: frozenset[str] = frozenset(RULES)
    max_fn_lines: int = DEFAULT_MAX_FN_LINES
    allow: frozenset[str] = frozenset(DEFAULT_ALLOW)

    def __post_init__(self) -> None:
        assert self.rules and self.rules <= frozenset(RULES)
        assert 0 < self.max_fn_lines <= MAX_FN_LINES_LIMIT
        assert all(MODULE_NAME_RE.match(name) for name in self.allow)


@dataclass
class _Function:
    node: ast.FunctionDef | ast.AsyncFunctionDef
    qualname: str
    parent: int | None
    class_name: str | None
    self_name: str | None
    local: dict[str, int] = field(default_factory=dict)


@dataclass
class _Scan:
    config: LintConfig
    findings: list[Finding] = field(default_factory=list)
    functions: list[_Function] = field(default_factory=list)
    module_fns: dict[str, int] = field(default_factory=dict)
    methods: dict[tuple[str, str], int] = field(default_factory=dict)
    calls: list[tuple[int, ast.Call]] = field(default_factory=list)
    aliases: dict[str, str] = field(default_factory=dict)
    doc_owners: dict[int, str] = field(default_factory=dict)
    longest: int = 0

    def add(self, rule: str, line: int, detail: str) -> None:
        assert rule in RULES and line >= 1
        if rule in self.config.rules:
            self.findings.append((line, rule, detail))


def _is_string_statement(node: ast.AST) -> TypeGuard[ast.Expr]:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def _note_docstring(scan: _Scan, body: Sequence[ast.stmt], owner: str) -> None:
    if body and _is_string_statement(body[0]):
        scan.doc_owners[id(body[0])] = f"{owner} has a docstring"


def _register(scan: _Scan, node: ast.FunctionDef | ast.AsyncFunctionDef, owner: int | None, class_name: str | None) -> int:
    index = len(scan.functions)
    assert index < MAX_FUNCTIONS, "function bound exceeded"
    prefix = scan.functions[owner].qualname + "." if owner is not None else ""
    qualname = prefix + (f"{class_name}." if class_name is not None else "") + node.name
    positional = [arg.arg for arg in (*node.args.posonlyargs, *node.args.args)]
    is_bound = class_name is not None and bool(positional) and positional[0] in ("self", "cls")
    scan.functions.append(_Function(node, qualname, owner, class_name, positional[0] if is_bound else None))
    if class_name is not None:
        scan.methods[(class_name, node.name)] = index
    elif owner is not None:
        scan.functions[owner].local[node.name] = index
    else:
        scan.module_fns[node.name] = index
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    span = end - node.lineno + 1
    scan.longest = max(scan.longest, span)
    limit = scan.config.max_fn_lines
    if span > limit:
        scan.add("fn_length", node.lineno, f"function {qualname!r} spans {span} lines (max {limit})")
    _note_docstring(scan, node.body, f"function {qualname!r}")
    return index


def _dotted(scan: _Scan, func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return scan.aliases.get(func.id, func.id)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return f"{scan.aliases.get(func.value.id, func.value.id)}.{func.attr}"
    return ""


def _check_iterable(scan: _Scan, iterable: ast.expr) -> None:
    if not isinstance(iterable, ast.Call):
        return
    name = _dotted(scan, iterable.func)
    endless_repeat = name == "itertools.repeat" and len(iterable.args) < 2 and all(
        keyword.arg != "times" for keyword in iterable.keywords
    )
    sentinel = name == "iter" and len(iterable.args) == 2
    if name in INFINITE_ITERATORS or endless_repeat or sentinel:
        scan.add("unbounded_loop", iterable.lineno, f"loop over unbounded iterator {name}()")


def _check_module(scan: _Scan, name: str, line: int) -> None:
    top = name.split(".")[0]
    if top not in sys.stdlib_module_names and top not in scan.config.allow:
        scan.add("import", line, f"non-stdlib import {name!r}")


def _check_import(scan: _Scan, node: ast.Import | ast.ImportFrom) -> None:
    if isinstance(node, ast.Import):
        for alias in node.names:
            top = alias.name.split(".")[0]
            scan.aliases[alias.asname or top] = alias.name if alias.asname else top
            _check_module(scan, alias.name, node.lineno)
        return
    if node.level > 0 or node.module is None:
        return
    for alias in node.names:
        scan.aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    _check_module(scan, node.module, node.lineno)


def _inspect(scan: _Scan, node: ast.AST, owner: int | None) -> None:
    if _is_string_statement(node):
        scan.add("docstring", node.lineno, scan.doc_owners.get(id(node), "standalone string expression"))
    elif isinstance(node, ast.While) and isinstance(node.test, ast.Constant) and bool(node.test.value):
        scan.add("unbounded_loop", node.lineno, "while loop with constant true condition")
    elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
        _check_iterable(scan, node.iter)
    elif isinstance(node, (ast.Import, ast.ImportFrom)):
        _check_import(scan, node)
    elif isinstance(node, ast.Call) and owner is not None:
        scan.calls.append((owner, node))


def _visit(scan: _Scan, node: ast.AST, owner: int | None, class_name: str | None) -> list[Frame]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        index = _register(scan, node, owner, class_name)
        return [(child, index, None) for child in node.body]
    if isinstance(node, ast.ClassDef):
        _note_docstring(scan, node.body, f"class {node.name!r}")
        return [(child, owner, node.name) for child in node.body]
    _inspect(scan, node, owner)
    return [(child, owner, None) for child in ast.iter_child_nodes(node)]


def _walk(scan: _Scan, tree: ast.Module) -> None:
    _note_docstring(scan, tree.body, "module")
    stack: list[Frame] = [(child, None, None) for child in reversed(tree.body)]
    visited = 0
    while stack:
        visited += 1
        assert visited <= MAX_AST_NODES, "AST node bound exceeded"
        node, owner, class_name = stack.pop()
        stack.extend(reversed(_visit(scan, node, owner, class_name)))


def _check_comments(scan: _Scan, source: str) -> None:
    if "comment" not in scan.config.rules:
        return
    readline = io.StringIO(source).readline
    for count, token in enumerate(tokenize.generate_tokens(readline), 1):
        assert count <= MAX_TOKENS, "token bound exceeded"
        if token.type != tokenize.COMMENT:
            continue
        shebang = token.start == (1, 0) and token.string.startswith("#!")
        if not shebang and ALLOWED_COMMENT_RE.match(token.string) is None:
            scan.add("comment", token.start[0], f"comment {token.string.strip()[:60]!r}")


def _resolve(scan: _Scan, owner: int, func: ast.expr) -> int | None:
    if isinstance(func, ast.Name):
        cursor: int | None = owner
        for _ in range(len(scan.functions)):
            if cursor is None:
                break
            found = scan.functions[cursor].local.get(func.id)
            if found is not None:
                return found
            cursor = scan.functions[cursor].parent
        return scan.module_fns.get(func.id)
    caller = scan.functions[owner]
    bound = isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == caller.self_name
    if bound and caller.class_name is not None and isinstance(func, ast.Attribute):
        return scan.methods.get((caller.class_name, func.attr))
    return None


def _reaches(edges: Sequence[set[int]], start: int) -> bool:
    seen = set(edges[start])
    queue = list(seen)
    for _ in range(len(edges) + 1):
        if not queue:
            return False
        current = queue.pop()
        if current == start:
            return True
        fresh = edges[current] - seen
        seen |= fresh
        queue.extend(sorted(fresh))
    raise AssertionError("call graph search bound exceeded")


def _check_recursion(scan: _Scan) -> None:
    if "recursion" not in scan.config.rules:
        return
    edges: list[set[int]] = [set() for _ in scan.functions]
    for owner, call in scan.calls:
        target = _resolve(scan, owner, call.func)
        if target is not None:
            edges[owner].add(target)
    for index, function in enumerate(scan.functions):
        if not _reaches(edges, index):
            continue
        how = "calls itself" if index in edges[index] else "is part of a call cycle"
        scan.add("recursion", function.node.lineno, f"function {function.qualname!r} {how}")


def _count_lines(data: bytes) -> int:
    return data.count(b"\n") + (0 if not data or data.endswith(b"\n") else 1)


def lint_source(data: bytes, path: str, config: LintConfig) -> dict[str, Any]:
    assert isinstance(data, bytes) and path
    scan = _Scan(config)
    try:
        source = data.decode("utf-8")
        tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError) as exc:
        line = exc.lineno if isinstance(exc, SyntaxError) and exc.lineno else 1
        detail = exc.msg if isinstance(exc, SyntaxError) else type(exc).__name__
        scan.findings.append((line, SYNTAX_RULE, f"cannot parse: {detail}"))
    else:
        _walk(scan, tree)
        _check_comments(scan, source)
        _check_recursion(scan)
    findings = [
        {"path": path, "line": line, "rule": rule, "detail": detail}
        for line, rule, detail in sorted(scan.findings)
    ]
    return {
        "path": path,
        "lines": _count_lines(data),
        "functions": len(scan.functions),
        "longest_function": scan.longest,
        "findings": findings,
    }


def _display(path: Path) -> str:
    resolved = path.resolve()
    cwd = Path.cwd().resolve()
    return resolved.relative_to(cwd).as_posix() if resolved.is_relative_to(cwd) else resolved.as_posix()


def discover(paths: Sequence[Path]) -> list[Path]:
    assert 0 < len(paths) <= MAX_FILES
    found: dict[Path, None] = {}
    for raw in paths:
        if raw.is_file():
            candidates = [raw]
        elif raw.is_dir():
            candidates = list(itertools.islice(raw.rglob("*.py"), MAX_FILES + 1))
        else:
            raise ValueError(f"no such file or directory: {raw}")
        for path in candidates:
            found[path.resolve()] = None
        if len(found) > MAX_FILES:
            raise ValueError(f"more than {MAX_FILES} python files selected")
    return sorted(found, key=_display)


def _read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def lint_files(paths: Sequence[Path], config: LintConfig, reader: Reader = _read_bytes) -> dict[str, Any]:
    assert len(paths) <= MAX_FILES
    rows = [lint_source(reader(path), _display(path), config) for path in paths]
    findings = [finding for row in rows for finding in row.pop("findings")]
    counts = dict.fromkeys((*RULES, SYNTAX_RULE), 0)
    for finding in findings:
        counts[finding["rule"]] += 1
    for row, path in zip(rows, paths, strict=True):
        row["finding_count"] = sum(1 for finding in findings if finding["path"] == row["path"])
        assert row["path"] == _display(path)
    report = {
        "schema": SCHEMA,
        "ok": not findings,
        "files_checked": len(rows),
        "functions": sum(row["functions"] for row in rows),
        "finding_count": len(findings),
        "counts": counts,
        "rules": sorted(config.rules),
        "max_fn_lines": config.max_fn_lines,
        "allow": sorted(config.allow),
        "findings": findings,
        "files": rows,
    }
    assert sum(counts.values()) == report["finding_count"]
    return report


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        "Repo suites tiger-lint",
        f"files: {report['files_checked']}  functions: {report['functions']}  "
        f"findings: {report['finding_count']}  ok: {'yes' if report['ok'] else 'no'}",
        "counts: " + " ".join(f"{rule}={count}" for rule, count in sorted(report["counts"].items())),
    ]
    lines.extend(
        f"{finding['path']}:{finding['line']}: {finding['rule']}: {finding['detail']}"
        for finding in report["findings"]
    )
    return "\n".join(lines) + "\n"


def _fn_limit(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer in 1..{MAX_FN_LINES_LIMIT}") from exc
    if not 0 < value <= MAX_FN_LINES_LIMIT:
        raise argparse.ArgumentTypeError(f"must be an integer in 1..{MAX_FN_LINES_LIMIT}")
    return value


def _module_name(raw: str) -> str:
    if MODULE_NAME_RE.match(raw) is None:
        raise argparse.ArgumentTypeError("must be a top-level module name")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.tiger_lint",
        description="Statically check python modules for TigerStyle violations.",
    )
    parser.add_argument("paths", nargs="*", type=Path, help="files or directories (default: repo_suites)")
    parser.add_argument("--rule", action="append", choices=RULES, help="check only this rule (repeatable)")
    parser.add_argument("--max-fn-lines", type=_fn_limit, default=DEFAULT_MAX_FN_LINES)
    parser.add_argument("--allow-module", action="append", type=_module_name, help="extra first-party module")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any finding exists")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _config(args: argparse.Namespace) -> LintConfig:
    return LintConfig(
        rules=frozenset(args.rule or RULES),
        max_fn_lines=args.max_fn_lines,
        allow=frozenset((*DEFAULT_ALLOW, *(args.allow_module or ()))),
    )


def main(argv: Sequence[str] | None = None, reader: Reader = _read_bytes) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = lint_files(discover(args.paths or [PACKAGE_DIR]), _config(args), reader)
        rendered = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.out is None:
        sys.stdout.write(rendered)
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _rule_counts(report: Mapping[str, Any]) -> dict[str, int]:
    assert report["counts"][SYNTAX_RULE] == 0
    return {rule: report["counts"][rule] for rule in RULES}


def _fragment(kind: str, index: int) -> tuple[str, dict[str, int]]:
    if kind == "long":
        body = "".join(f"    v{line} = {line}\n" for line in range(DEFAULT_MAX_FN_LINES + index % 7))
        return f"def long_{index}() -> int:\n{body}    return 0\n", {"fn_length": 1}
    template, counts = DST_FRAGMENTS[kind]
    return template.replace("@", str(index)), counts


def _dst_module(rng: random.Random) -> tuple[str, list[tuple[int, dict[str, int]]]]:
    kinds = (*sorted(DST_FRAGMENTS), "long")
    expected = dict.fromkeys(RULES, 0)
    source = DST_HEADER
    checkpoints = [(len(source), dict(expected))]
    for index in range(rng.randint(1, MAX_DST_FRAGMENTS)):
        text, counts = _fragment(rng.choice(kinds), index)
        source += text + "\n\n"
        for rule, count in counts.items():
            expected[rule] += count
        checkpoints.append((len(source), dict(expected)))
    assert source.isascii()
    return source, checkpoints


def _dst_seed(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    source, checkpoints = _dst_module(rng)
    path = root / f"seed_{seed:03d}.py"
    path.write_text(source, encoding="utf-8")
    config = LintConfig()
    report = lint_files([path], config)
    assert _rule_counts(report) == checkpoints[-1][1], (seed, report["findings"])
    assert canon(report) == canon(lint_files([path], config))
    assert all(1 <= finding["line"] <= report["files"][0]["lines"] for finding in report["findings"])
    subset = frozenset(rng.sample(RULES, rng.randint(1, len(RULES))))
    narrowed = _rule_counts(lint_files([path], LintConfig(rules=subset)))
    assert narrowed == {rule: count if rule in subset else 0 for rule, count in checkpoints[-1][1].items()}
    boundary, expected = rng.choice(checkpoints)
    data = source.encode("utf-8")
    assert _rule_counts(lint_files([path], config, lambda _: data[:boundary])) == expected
    cut = rng.randrange(len(data) + 1)
    first = lint_files([path], config, lambda _: data[:cut])
    assert canon(first) == canon(lint_files([path], config, lambda _: data[:cut]))
    assert first["counts"][SYNTAX_RULE] == 0 or first["finding_count"] == 1


def _dst_faults(root: Path) -> None:
    rng = random.Random(7_919)
    paths = [root / f"fault_{index}.py" for index in range(4)]
    for index, path in enumerate(paths):
        path.write_text(_fragment("clean", index)[0], encoding="utf-8")
    for data in (b"\xff\xfe", b"x = 1\x00\n", b"def broken(:\n"):
        report = lint_files(paths[:1], LintConfig(), lambda _, data=data: data)
        assert report["finding_count"] == report["counts"][SYNTAX_RULE] == 1 and not report["ok"]
    victim = rng.choice(paths)

    def failing(path: Path) -> bytes:
        if path.name == victim.name:
            raise OSError(f"injected read fault: {path.name}")
        return path.read_bytes()

    try:
        lint_files(paths, LintConfig(), failing)
    except OSError as exc:
        assert victim.name in str(exc)
    else:
        raise AssertionError("read fault must propagate")
    code, output, errors = _capture(lambda: main([str(root)], failing))
    assert code == 2 and output == "" and "injected read fault" in errors
    long_text, _ = _fragment("long", 3)
    long_path = root / "long_only.py"
    long_path.write_text(long_text, encoding="utf-8")
    span = DEFAULT_MAX_FN_LINES + 3 + 2
    assert lint_files([long_path], LintConfig(max_fn_lines=span))["ok"]
    assert lint_files([long_path], LintConfig(max_fn_lines=span - 1))["counts"]["fn_length"] == 1


def _dst_cli_errors(root: Path) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--max-fn-lines", "--rule", "--strict", "--json", "--out"))
    bad = (
        ["--max-fn-lines", "0"],
        ["--max-fn-lines", "x"],
        ["--rule", "bogus"],
        ["--allow-module", "bad name"],
        [str(root / "missing.py")],
    )
    for argv in bad:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args([])
    assert args.paths == [] and args.rule is None and args.allow_module is None and args.out is None
    assert args.max_fn_lines == DEFAULT_MAX_FN_LINES and not args.strict and not args.json


def _dst_cli(root: Path) -> None:
    dirty = root / "dirty.py"
    dirty.write_text(_fragment("comment", 0)[0] + _fragment("foreign_import", 0)[0], encoding="utf-8")
    clean = root / "clean.py"
    clean.write_text(_fragment("clean", 0)[0], encoding="utf-8")
    code, output, errors = _capture(lambda: main([str(dirty), "--json"]))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    assert report["counts"]["comment"] == report["counts"]["import"] == 1 and report["finding_count"] == 2
    code, output, _ = _capture(lambda: main([str(dirty), "--json", "--strict"]))
    assert code == 1 and not json.loads(output)["ok"]
    code, output, _ = _capture(lambda: main([str(dirty), "--strict", "--rule", "comment", "--json"]))
    assert code == 1 and json.loads(output)["finding_count"] == 1
    code, output, _ = _capture(lambda: main([str(dirty), "--strict", "--rule", "recursion"]))
    assert code == 0 and output.startswith("Repo suites tiger-lint\n") and "ok: yes" in output
    code, output, _ = _capture(lambda: main([str(dirty), "--strict", "--allow-module", "vendor_pkg_0"]))
    assert code == 1 and "comment" in output and "vendor_pkg_0" not in output
    code, output, _ = _capture(lambda: main([str(clean), "--strict"]))
    assert code == 0 and "findings: 0" in output
    target = root / "nested" / "lint.json"
    code, output, errors = _capture(lambda: main([str(clean), str(dirty), "--json", "--out", str(target)]))
    written = target.read_text(encoding="utf-8")
    assert code == 0 and output == errors == "" and written == canon(json.loads(written)) + "\n"
    assert json.loads(written)["files_checked"] == 2
    code, output, _ = _capture(lambda: main([str(root), "--json"]))
    assert code == 0 and json.loads(output)["files_checked"] == len(list(root.rglob("*.py")))


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    seeds_root, faults_root, cli_root = (root / f"tiger-lint-{name}" for name in ("seeds", "faults", "cli"))
    for directory in (seeds_root, faults_root, cli_root):
        directory.mkdir(exist_ok=True)
    for seed in range(DST_SEEDS):
        _dst_seed(seeds_root, seed)
    _dst_faults(faults_root)
    _dst_cli_errors(cli_root)
    _dst_cli(cli_root)
    own = lint_files([Path(__file__)], LintConfig())
    assert own["ok"] and own["files"][0]["longest_function"] <= DEFAULT_MAX_FN_LINES, own["findings"]


if __name__ == "__main__":
    raise SystemExit(main())
