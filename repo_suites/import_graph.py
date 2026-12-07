from __future__ import annotations

import argparse
import ast
import json
import random
import sys
from collections.abc import Callable, Collection, Container, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from .rt_common import canon

SCHEMA = 1
PACKAGE_ROOT = Path(__file__).resolve().parent
MAX_MODULES = 2048
MAX_DIRS = 256
MAX_SOURCE_BYTES = 1 << 20
MAX_STATEMENTS = 200_000
MAX_EDGES = 50_000
DST_SEEDS = 24
SCOPES = ("eager", "deferred", "typing")
KINDS = ("parse", "non_stdlib", "unresolved", "cycle", "layering")
LAYERS = ("analyzer", "cli", "package", "private")
CLI_MODULES = frozenset(("cli", "__main__"))
DEFAULT_CLI_CLIENTS = ("cli_fuzz", "cli_parity")
DISPATCH_TABLE = "MODULES"
BLOCK_FIELDS = ("body", "orelse", "finalbody", "handlers", "cases")
LAYER_RULES = {
    ("private", "cli"): "private-imports-cli",
    ("analyzer", "cli"): "analyzer-imports-cli",
    ("cli", "private"): "cli-imports-private",
}


class Edge(NamedTuple):
    source: str
    target: str
    scope: str
    line: int


class Finding(NamedTuple):
    kind: str
    rule: str
    module: str
    line: int
    detail: str


class Graph(NamedTuple):
    package: str
    modules: tuple[str, ...]
    edges: tuple[Edge, ...]
    dispatch: tuple[tuple[str, str, int], ...]
    findings: tuple[Finding, ...]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.import_graph",
        description="Check the package import graph for non-stdlib imports, cycles, and layering.",
    )
    parser.add_argument("--root", type=Path, default=PACKAGE_ROOT, help="package directory to scan")
    parser.add_argument("--package", help="import name of the package (default: root directory name)")
    parser.add_argument("--allow-import", action="append", default=[], metavar="NAME", help="extra allowed import root")
    parser.add_argument("--cli-client", action="append", default=[], metavar="MODULE", help="extra analyzer that may import the CLI")
    parser.add_argument("--include-deferred", action="store_true", help="also fail on cycles through function-scoped imports")
    parser.add_argument("--graph", action="store_true", help="include the adjacency table")
    parser.add_argument("--strict", action="store_true", help="exit 1 on any finding")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def layer_of(name: str) -> str:
    parts = name.split(".")
    if parts[-1] == "__init__":
        return "package"
    if len(parts) == 1 and name in CLI_MODULES:
        return "cli"
    if any(part.startswith("_") and not part.startswith("__") for part in parts):
        return "private"
    return "analyzer"


def discover(root: Path) -> dict[str, Path]:
    assert isinstance(root, Path)
    if not root.is_dir():
        raise ValueError(f"package root is not a directory: {root}")
    modules: dict[str, Path] = {}
    pending = [root]
    for _ in range(MAX_DIRS):
        if not pending:
            break
        for child in sorted(pending.pop().iterdir()):
            if child.name == "__pycache__" or not child.stem.isidentifier():
                continue
            if child.is_dir():
                if not child.is_symlink():
                    pending.append(child)
            elif child.suffix == ".py" and child.is_file():
                modules[".".join(child.relative_to(root).with_suffix("").parts)] = child
    if pending:
        raise ValueError(f"more than {MAX_DIRS} package directories under {root}")
    if not 0 < len(modules) <= MAX_MODULES:
        raise ValueError(f"expected 1..{MAX_MODULES} modules under {root}, found {len(modules)}")
    return dict(sorted(modules.items()))


def _read_source(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(MAX_SOURCE_BYTES + 1)


def _parse(module: str, path: Path, reader: Callable[[Path], bytes]) -> ast.Module | Finding:
    try:
        data = reader(path)
        if len(data) > MAX_SOURCE_BYTES:
            raise ValueError(f"source is larger than {MAX_SOURCE_BYTES} bytes")
        return ast.parse(data, filename=module)
    except OSError as exc:
        return Finding("parse", "unreadable", module, 1, exc.strerror or type(exc).__name__)
    except SyntaxError as exc:
        return Finding("parse", "unparsable", module, exc.lineno or 1, exc.msg)
    except (ValueError, RecursionError) as exc:
        return Finding("parse", "unparsable", module, 1, str(exc) or type(exc).__name__)


def _collect_imports(tree: ast.Module) -> list[tuple[ast.Import | ast.ImportFrom, str]]:
    found: list[tuple[ast.Import | ast.ImportFrom, str]] = []
    stack: list[tuple[ast.AST, str]] = [(node, "eager") for node in reversed(tree.body)]
    for _ in range(MAX_STATEMENTS):
        if not stack:
            break
        node, scope = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append((node, scope))
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and scope == "eager":
            scope = "deferred"
        for field in BLOCK_FIELDS:
            block = getattr(node, field, None)
            if isinstance(block, list):
                test = node.test if isinstance(node, ast.If) and field == "body" else None
                guard = "TYPE_CHECKING" in (getattr(test, "id", None), getattr(test, "attr", None))
                inner = "typing" if guard else scope
                stack.extend((child, inner) for child in reversed(block))
    assert not stack, f"more than {MAX_STATEMENTS} statements in one module"
    return found


def _lookup(parts: Sequence[str], modules: Container[str]) -> str | None:
    dotted = ".".join(parts)
    if dotted in modules:
        return dotted
    package = ".".join((*parts, "__init__"))
    return package if package in modules else None


def _targets(parts: Sequence[str], names: Sequence[str], modules: Container[str]) -> list[str | None]:
    whole = _lookup(parts, modules)
    return [(None if leaf == "*" else _lookup((*parts, leaf), modules)) or whole for leaf in names] or [whole]


def _references(
    node: ast.Import | ast.ImportFrom, module: str, package: str, modules: Container[str],
) -> list[tuple[str, list[str | None] | None]]:
    if isinstance(node, ast.Import):
        names: list[str] = []
        dotted = [alias.name for alias in node.names]
    else:
        names = [alias.name for alias in node.names]
        dotted = [node.module or ""]
    if isinstance(node, ast.ImportFrom) and node.level:
        home = module.split(".")[:-1]
        keep = len(home) - node.level + 1
        base = [*home[:keep], *(node.module.split(".") if node.module else [])]
        return [("." * node.level + dotted[0], _targets(base, names, modules) if keep >= 0 else [None])]
    return [
        (name, _targets(name.split(".")[1:], names, modules) if name.split(".")[0] == package else None)
        for name in dotted
    ]


def _module_links(
    module: str, tree: ast.Module, package: str, modules: Container[str], allowed: Container[str],
) -> tuple[list[Edge], list[Finding]]:
    edges: list[Edge] = []
    findings: list[Finding] = []
    for node, scope in _collect_imports(tree):
        for shown, targets in _references(node, module, package, modules):
            if targets is None:
                if shown.partition(".")[0] not in allowed:
                    detail = f"{shown} is not in the standard library"
                    findings.append(Finding("non_stdlib", "non-stdlib-import", module, node.lineno, detail))
                continue
            if None in targets:
                detail = f"{shown} does not name a {package} module"
                findings.append(Finding("unresolved", "unresolved-import", module, node.lineno, detail))
            edges.extend(Edge(module, target, scope, node.lineno) for target in targets if target is not None)
    return edges, findings


def _dispatch_entries(tree: ast.Module) -> list[tuple[str, int]]:
    entries: list[tuple[str, int]] = []
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)):
            continue
        if any(isinstance(target, ast.Name) and target.id == DISPATCH_TABLE for target in node.targets):
            entries.extend(
                (value.value, value.lineno) for value in node.value.values
                if isinstance(value, ast.Constant) and isinstance(value.value, str)
            )
    return entries


def scan_package(
    root: Path, package: str | None = None, allow: Sequence[str] = (),
    reader: Callable[[Path], bytes] = _read_source,
) -> Graph:
    assert isinstance(root, Path)
    name = root.resolve().name if package is None else package
    if not name.isidentifier():
        raise ValueError(f"package name is not an identifier: {name}")
    invalid = sorted(item for item in allow if not item.isidentifier())
    if invalid:
        raise ValueError(f"--allow-import needs top-level module names, got: {', '.join(invalid)}")
    modules = discover(root)
    allowed = sys.stdlib_module_names | frozenset(allow)
    edges: dict[tuple[str, str, str], int] = {}
    dispatch: list[tuple[str, str, int]] = []
    findings: set[Finding] = set()
    for module, path in modules.items():
        tree = _parse(module, path, reader)
        if isinstance(tree, Finding):
            findings.add(tree)
            continue
        found, problems = _module_links(module, tree, name, modules, allowed)
        findings.update(problems)
        for edge in found:
            key = (edge.source, edge.target, edge.scope)
            edges[key] = min(edges.get(key, edge.line), edge.line)
        if layer_of(module) == "cli":
            dispatch.extend((module, raw, line) for raw, line in _dispatch_entries(tree))
    assert len(edges) <= MAX_EDGES, f"more than {MAX_EDGES} import edges"
    ordered = tuple(Edge(key[0], key[1], key[2], line) for key, line in sorted(edges.items()))
    assert all(edge.source in modules and edge.target in modules for edge in ordered)
    return Graph(name, tuple(modules), ordered, tuple(dispatch), tuple(sorted(findings)))


def _components(nodes: Sequence[str], adjacency: Mapping[str, Sequence[str]]) -> list[list[str]]:
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    live: set[str] = set()
    found: list[list[str]] = []
    budget = len(nodes) + sum(len(adjacency[node]) for node in nodes)
    for start in nodes:
        work = [] if start in index else [(start, 0)]
        while work:
            node, cursor = work.pop()
            if cursor == 0:
                index[node] = low[node] = len(index)
                stack.append(node)
                live.add(node)
            budget -= 1
            assert budget >= 0, "component search exceeded its node and edge bound"
            if cursor < len(adjacency[node]):
                work.append((node, cursor + 1))
                target = adjacency[node][cursor]
                if target not in index:
                    work.append((target, 0))
                elif target in live:
                    low[node] = min(low[node], index[target])
                continue
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == index[node]:
                cut = stack.index(node)
                members = stack[cut:]
                del stack[cut:]
                live.difference_update(members)
                if len(members) > 1 or node in adjacency[node]:
                    found.append(sorted(members))
    assert not stack and len(index) == len(nodes)
    return sorted(found)


def _cycle_path(members: Sequence[str], adjacency: Mapping[str, Sequence[str]]) -> list[str]:
    start = min(members)
    fresh = set(members) - {start}
    queue = [[start]]
    for cursor in range(len(members)):
        if cursor >= len(queue):
            break
        for target in adjacency[queue[cursor][-1]]:
            if target == start:
                return [*queue[cursor], start]
            if target in fresh:
                fresh.discard(target)
                queue.append([*queue[cursor], target])
    raise AssertionError(f"component has no cycle through {start}")


def _cycles(graph: Graph, scopes: Collection[str]) -> list[dict[str, Any]]:
    lines: dict[str, dict[str, int]] = {name: {} for name in graph.modules}
    for edge in graph.edges:
        if edge.scope in scopes:
            lines[edge.source][edge.target] = min(lines[edge.source].get(edge.target, edge.line), edge.line)
    adjacency = {name: sorted(targets) for name, targets in lines.items()}
    rows: list[dict[str, Any]] = []
    for members in _components(graph.modules, adjacency):
        path = _cycle_path(members, adjacency)
        rows.append({"modules": members, "path": path, "line": lines[path[0]][path[1]]})
    return rows


def _layering_findings(graph: Graph, clients: Container[str]) -> list[Finding]:
    findings: list[Finding] = []
    for edge in graph.edges:
        source_layer, target_layer = layer_of(edge.source), layer_of(edge.target)
        rule = LAYER_RULES.get((source_layer, target_layer))
        if rule is None or (rule == "analyzer-imports-cli" and edge.source in clients):
            continue
        detail = f"{edge.source} ({source_layer}) imports {edge.target} ({target_layer}), {edge.scope}"
        findings.append(Finding("layering", rule, edge.source, edge.line, detail))
    for source, raw, line in graph.dispatch:
        target = _lookup(raw.split("."), graph.modules)
        if target is None:
            detail = f"{DISPATCH_TABLE} target {raw} does not name a {graph.package} module"
            findings.append(Finding("unresolved", "cli-dispatch-missing", source, line, detail))
        elif layer_of(target) == "private":
            detail = f"{DISPATCH_TABLE} dispatches to the private helper {target}"
            findings.append(Finding("layering", "cli-dispatches-private", source, line, detail))
    return findings


def build_report(
    graph: Graph, cli_clients: Sequence[str] = (), include_deferred: bool = False,
    with_graph: bool = False,
) -> dict[str, Any]:
    assert 0 < len(graph.modules) <= MAX_MODULES
    unknown = sorted(set(cli_clients) - set(graph.modules))
    if unknown:
        raise ValueError(f"--cli-client does not name a {graph.package} module: {', '.join(unknown)}")
    eager = _cycles(graph, ("eager",))
    eager_sets = [row["modules"] for row in eager]
    deferred = [
        row for row in _cycles(graph, ("eager", "deferred")) if row["modules"] not in eager_sets
    ]
    findings = [*graph.findings, *_layering_findings(graph, frozenset((*DEFAULT_CLI_CLIENTS, *cli_clients)))]
    for rule, rows in (("eager-cycle", eager), ("deferred-cycle", deferred if include_deferred else [])):
        findings.extend(
            Finding("cycle", rule, row["path"][0], row["line"], " -> ".join(row["path"])) for row in rows
        )
    findings.sort(key=lambda item: (KINDS.index(item.kind), item.module, item.line, item.rule, item.detail))
    layers = [layer_of(name) for name in graph.modules]
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "package": graph.package,
        "ok": not findings,
        "modules": len(graph.modules),
        "edges": {scope: sum(edge.scope == scope for edge in graph.edges) for scope in SCOPES},
        "layers": {layer: layers.count(layer) for layer in LAYERS},
        "dispatch_targets": len(graph.dispatch),
        "include_deferred": include_deferred,
        "finding_counts": {kind: sum(item.kind == kind for item in findings) for kind in KINDS},
        "findings": [item._asdict() for item in findings],
        "cycles": eager,
        "deferred_cycles": deferred,
    }
    if with_graph:
        table: dict[str, dict[str, Any]] = {
            name: {"layer": layer_of(name), **{scope: [] for scope in SCOPES}} for name in graph.modules
        }
        for edge in graph.edges:
            table[edge.source][edge.scope].append(edge.target)
        report["graph"] = table
    assert sum(report["layers"].values()) == report["modules"]
    assert sum(report["finding_counts"].values()) == len(findings)
    return report


def format_text(report: Mapping[str, Any]) -> str:
    edges, layers, counts = report["edges"], report["layers"], report["finding_counts"]
    lines = [
        "Repo suites import graph",
        f"package={report['package']} modules={report['modules']} "
        + " ".join(f"{scope}_edges={edges[scope]}" for scope in SCOPES)
        + f" dispatch_targets={report['dispatch_targets']}",
        "layers " + " ".join(f"{layer}={layers[layer]}" for layer in LAYERS),
    ]
    for name, row in report.get("graph", {}).items():
        targets = " ".join(f"{scope}={','.join(row[scope]) or '-'}" for scope in SCOPES)
        lines.append(f"module {name} layer={row['layer']} {targets}")
    for row in report["findings"]:
        lines.append(f"FAIL {row['kind']} {row['module']}:{row['line']} [{row['rule']}] {row['detail']}")
    if not report["include_deferred"]:
        lines.extend(f"INFO deferred-cycle {' -> '.join(row['path'])}" for row in report["deferred_cycles"])
    totals = " ".join(f"{kind}={counts[kind]}" for kind in KINDS)
    lines.append(f"ok={report['ok']} findings={len(report['findings'])} {totals}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        graph = scan_package(args.root, args.package, args.allow_import)
        report = build_report(graph, args.cli_client, args.include_deferred, args.graph)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


Fault = tuple[str, str, str, str, str, str]
_FIXTURE = {
    "__init__.py": "",
    "__main__.py": "from . import cli\n",
    "cli.py": 'from . import spec\n\nMODULES = {"alpha": "alpha", "beta": "beta"}\n',
    "spec.py": "import json\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from . import alpha\n",
    "alpha.py": "import os.path\nfrom . import _helper, spec\nfrom ._helper import render as render\n",
    "beta.py": "import fixture.alpha\nfrom .alpha import render\n\n\ndef late():\n    from . import gamma\n",
    "gamma.py": "try:\n    from . import beta\nexcept ImportError:\n    beta = None\n",
    "_helper.py": "import os\n\n\ndef render():\n    return os.sep\n",
}
_ANCHOR = '"beta": "beta"'


def _faults() -> tuple[Fault, ...]:
    late = "\n\ndef entry():\n    from {} import {}\n"
    return (
        ("non-stdlib-import", "alpha.py", "", "import requests.adapters\n", "non_stdlib", "non-stdlib-import"),
        ("non-stdlib-deferred", "gamma.py", "", late.format("yaml", "safe_load"), "non_stdlib", "non-stdlib-import"),
        ("missing-sibling", "beta.py", "", "from .ghost import thing\n", "unresolved", "unresolved-import"),
        ("relative-escape", "spec.py", "", "from ... import outside\n", "unresolved", "unresolved-import"),
        ("analyzer-imports-cli", "gamma.py", "", late.format(".cli", "MODULES"), "layering", "analyzer-imports-cli"),
        ("private-imports-cli", "_helper.py", "", late.format(".", "cli"), "layering", "private-imports-cli"),
        ("cli-imports-private", "cli.py", "", "from . import _helper\n", "layering", "cli-imports-private"),
        ("eager-cycle", "alpha.py", "", "from . import gamma\n", "cycle", "eager-cycle"),
        ("self-import", "spec.py", "", "from . import spec\n", "cycle", "eager-cycle"),
        ("syntax-error", "broken.py", "", "def (:\n", "parse", "unparsable"),
        ("null-byte", "binary.py", "", "x = 1\0\n", "parse", "unparsable"),
        ("oversized", "huge.py", "", "x = 1\n" * (MAX_SOURCE_BYTES // 6 + 1), "parse", "unparsable"),
        ("dispatch-missing", "cli.py", _ANCHOR, _ANCHOR + ', "ghost": "ghost"', "unresolved", "cli-dispatch-missing"),
        ("dispatch-private", "cli.py", _ANCHOR, _ANCHOR + ', "helper": "_helper"', "layering", "cli-dispatches-private"),
    )


def _write_tree(root: Path, faults: Sequence[Fault]) -> Path:
    package = root / "fixture"
    package.mkdir(parents=True)
    files = dict(_FIXTURE)
    for label, file, old, new, _, _ in faults:
        base = files.get(file, "")
        assert old in base, label
        files[file] = base.replace(old, new) if old else base + new
    for rel, text in files.items():
        (package / rel).write_text(text, encoding="utf-8")
    return package


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _fault_report(root: Path, faults: Sequence[Fault]) -> dict[str, Any]:
    package = _write_tree(root, faults)
    report = build_report(scan_package(package))
    assert canon(report) == canon(build_report(scan_package(package)))
    expected = sorted((kind, rule, Path(file).stem) for _, file, _, _, kind, rule in faults)
    actual = sorted((row["kind"], row["rule"], row["module"]) for row in report["findings"])
    assert actual == expected, (actual, expected)
    assert report["ok"] is not bool(faults)
    assert report["finding_counts"] == {kind: sum(fault[4] == kind for fault in faults) for kind in KINDS}
    return report


def _dst_clean(root: Path) -> Path:
    report = _fault_report(root / "clean", ())
    assert report["package"] == "fixture" and report["modules"] == len(_FIXTURE)
    assert report["edges"] == {"eager": 6, "deferred": 1, "typing": 1}
    assert report["layers"] == {"analyzer": 4, "cli": 2, "package": 1, "private": 1}
    assert report["dispatch_targets"] == 2 and report["cycles"] == []
    assert report["deferred_cycles"] == [{"modules": ["beta", "gamma"], "path": ["beta", "gamma", "beta"], "line": 6}]
    package = root / "clean" / "fixture"
    table = build_report(scan_package(package), with_graph=True)["graph"]
    assert table["beta"] == {"layer": "analyzer", "eager": ["alpha"], "deferred": ["gamma"], "typing": []}
    assert table["spec"]["typing"] == ["alpha"] and table["__main__"]["eager"] == ["cli"]
    assert table["alpha"]["eager"] == ["_helper", "spec"] and table["_helper"]["layer"] == "private"
    return package


def _dst_faults(root: Path, clean: Path) -> None:
    faults = _faults()
    by_label = {fault[0]: fault for fault in faults}
    assert len(by_label) == len(faults) and {fault[4] for fault in faults} == set(KINDS)
    for fault in faults:
        _fault_report(root / "single" / fault[0], (fault,))
    cycle = _fault_report(root / "cycle", (by_label["eager-cycle"], by_label["self-import"]))
    assert [row["path"] for row in cycle["cycles"]] == [["alpha", "gamma", "beta", "alpha"], ["spec", "spec"]]
    assert cycle["deferred_cycles"] == []
    for seed in range(DST_SEEDS):
        rng = random.Random(seed)
        _fault_report(root / f"seed-{seed:02d}", rng.sample(faults, rng.randint(2, 5)))

    def broken_disk(path: Path) -> bytes:
        if path.name == "beta.py":
            raise OSError(5, "Input/output error")
        return _read_source(path)

    report = build_report(scan_package(clean, reader=broken_disk))
    assert [(row["rule"], row["module"]) for row in report["findings"]] == [("unreadable", "beta")]
    assert report["finding_counts"]["parse"] == 1 and report["deferred_cycles"] == []


def _dst_cli(root: Path, clean: Path) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--include-deferred"))
    base = ["--root", str(clean)]
    target = root / "nested" / "import-graph.json"
    code, output, errors = _capture(lambda: main([*base, "--json", "--strict", "--out", str(target)]))
    report = json.loads(output)
    assert code == 0 and errors == "" and report["ok"] and "graph" not in report
    assert output == canon(report) + "\n" == target.read_text(encoding="utf-8")
    code, output, errors = _capture(lambda: main([*base, "--graph"]))
    assert code == 0 and errors == "" and output.endswith("non_stdlib=0 unresolved=0 cycle=0 layering=0\n")
    assert "INFO deferred-cycle beta -> gamma -> beta\n" in output
    assert "module beta layer=analyzer eager=alpha deferred=gamma typing=-\n" in output
    code, output, _ = _capture(lambda: main([*base, "--include-deferred", "--strict"]))
    assert code == 1 and "FAIL cycle beta:6 [deferred-cycle] beta -> gamma -> beta\n" in output
    assert "INFO" not in output
    assert _capture(lambda: main([*base, "--include-deferred"]))[0] == 0
    by_label = {fault[0]: fault for fault in _faults()}
    dirty = _write_tree(root / "dirty", (by_label["non-stdlib-import"], by_label["analyzer-imports-cli"]))
    argv = ["--root", str(dirty), "--json", "--strict"]
    code, output, errors = _capture(lambda: main(argv))
    assert code == 1 and errors == "" and json.loads(output)["finding_counts"]["layering"] == 1
    assert _capture(lambda: main(argv[:-1]))[0] == 0
    assert _capture(lambda: main([*argv, "--allow-import", "requests"]))[0] == 1
    code, output, _ = _capture(lambda: main([*argv, "--allow-import", "requests", "--cli-client", "gamma"]))
    assert code == 0 and json.loads(output)["ok"]
    empty = root / "empty"
    empty.mkdir()
    for bad in (
        ["--root", str(root / "absent")], ["--root", str(empty)], ["--root", str(clean / "cli.py")],
        [*base, "--package", "not-a-name"], [*base, "--allow-import", "os.path"],
        [*base, "--cli-client", "ghost"], [*base, "--out"],
    ):
        code, output, errors = _capture(lambda bad=bad: main(bad))
        assert code == 2 and output == "" and "error:" in errors, bad


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    clean = _dst_clean(root)
    _dst_faults(root, clean)
    _dst_cli(root, clean)
    code, output, errors = _capture(lambda: main(["--json", "--strict", "--graph"]))
    report = json.loads(output)
    assert code == 0 and errors == "" and report["ok"], report["findings"]
    assert report["package"] == PACKAGE_ROOT.name and report["cycles"] == []
    assert report["modules"] == len(report["graph"]) > 1 and report["layers"]["cli"] == 2
    assert report["finding_counts"] == dict.fromkeys(KINDS, 0)
    own = report["graph"][Path(__file__).stem]
    assert own == {"layer": "analyzer", "eager": ["rt_common"], "deferred": [], "typing": []}
    args = build_parser().parse_args(())
    assert args.root == PACKAGE_ROOT and args.package is None and args.out is None
    assert args.allow_import == [] and args.cli_client == []
    assert not (args.strict or args.json or args.graph or args.include_deferred)


if __name__ == "__main__":
    raise SystemExit(main())
