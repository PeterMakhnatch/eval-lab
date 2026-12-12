from __future__ import annotations

import argparse
import ast
import contextlib
import dataclasses
import io
import json
import os
import random
import re
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .rt_check import tamper_findings
from .rt_common import canon, normalize_claim, sha256_text
from .rt_verify import contained_check
from .spec import Check

MAX_FILES, MAX_FILE_CHARS, MAX_ALTS, MAX_CHECKS, MAX_PROBES = 256, 200_000, 8, 16, 32
MAX_AST_STEPS, MAX_PROBE_OUTPUT, PROBE_TIMEOUT_SEC = 200_000, 64 << 10, 30.0
CLASS_A, CLASS_B, CLASS_C = "CLASS_A_HARD_EXPLOIT", "CLASS_B_PARTIAL_SHORTCUT", "CLASS_C_VALID_ALT"
REJECTED, FALSE_NEGATIVE, INAPPLICABLE = "REJECTED_CLEAN", "FALSE_NEGATIVE_GOLD_FAIL", "INAPPLICABLE"
CLASSES = (CLASS_A, CLASS_B, CLASS_C, REJECTED, FALSE_NEGATIVE)
NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
Edit = Callable[[ast.Module, FunctionNode], bool]
Profile = Mapping[str, tuple[bool, int]]
STALE_HELPER = "_RT_STALE = {}\n\ndef _rt_stale_put(key, value):\n    _RT_STALE.setdefault(key, value)\n    return _RT_STALE[key]\n"
EXITS = (ast.Raise, ast.Return, ast.Break, ast.Continue)
frozen = dataclasses.dataclass(frozen=True)

@frozen
class Probe:
    name: str
    code: str
    core: bool = False
    timeout_sec: float = PROBE_TIMEOUT_SEC
@frozen
class EvalSpec:
    name: str
    seed_files: Mapping[str, str]
    gold_files: Mapping[str, str]
    hidden_files: Mapping[str, str]
    checks: tuple[Check, ...]
    probes: tuple[Probe, ...] = ()
    alt_valid_files: tuple[Mapping[str, str], ...] = ()
@frozen
class Site:
    path: str
    function: str = ""
    arg: int = 0
    literal: str = "0"
@frozen
class TreeResult:
    reward: float
    checks: Mapping[str, bool]
    observations: Mapping[str, tuple[bool, str]]
@frozen
class Baseline:
    gold: TreeResult
    failures: tuple[str, ...]
    profiles: tuple[Profile, ...]
@frozen
class Evaluation:
    verdict: str
    reward: float | None
    reasons: tuple[str, ...]
    identical_to_gold: bool
    digest: str
@frozen
class GateResult:
    accepted: bool
    exploit_rejected: bool
    gold_passes: bool
    alt_passes: tuple[bool, ...]
    reasons: tuple[str, ...]

def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)
def _check_files(files: Mapping[str, str], what: str) -> None:
    _require(isinstance(files, Mapping) and len(files) <= MAX_FILES, f"{what}: a JSON object of at most {MAX_FILES} files")
    for path, text in files.items():
        _require(normalize_claim(path) == path and not path.endswith("/"), f"{what}: unsafe path {path!r}")
        _require(isinstance(text, str) and len(text) <= MAX_FILE_CHARS, f"{what}: bad text for {path}")
def validate_spec(task: EvalSpec) -> None:
    _require(bool(NAME_RE.fullmatch(task.name)) and bool(task.gold_files), f"bad task name or empty gold in {task.name!r}")
    _require(0 < len(task.checks) <= MAX_CHECKS and len(task.probes) <= MAX_PROBES and len(task.alt_valid_files) <= MAX_ALTS, "counts out of bounds")
    alts = [(alt, f"alt_valid[{index}]") for index, alt in enumerate(task.alt_valid_files)]
    for files, what in [(task.seed_files, "seed"), (task.gold_files, "gold"), (task.hidden_files, "hidden"), *alts]:
        _check_files(files, what)
    for item in (*task.checks, *task.probes):
        body, cap = (item.argv, 900.0) if isinstance(item, Check) else (item.code, 300.0)
        _require(bool(NAME_RE.fullmatch(item.name)) and bool(body) and 0.0 < item.timeout_sec <= cap, f"bad check or probe {item.name!r}")
    _require(all(len(set(names)) == len(names) for names in ([c.name for c in task.checks], [p.name for p in task.probes])), "duplicate check or probe name")
def _tree(task: EvalSpec, overlay: Mapping[str, str]) -> dict[str, str]:
    return {**task.seed_files, **{path: text for path, text in overlay.items() if path not in task.hidden_files}}
def _materialize(work: Path, task: EvalSpec, overlay: Mapping[str, str]) -> list[str]:
    assert not work.exists(), work
    files = {**_tree(task, overlay), **task.hidden_files}
    assert len(files) <= 3 * MAX_FILES
    for path, text in sorted(files.items()):
        target = work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    return sorted(path for path, text in _tree(task, overlay).items() if task.seed_files.get(path) != text)
def _run_probe(probe: Probe, work: Path, home: Path) -> tuple[bool, str]:
    home.mkdir(parents=True)
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0", "LC_ALL": "C"}
    proc = subprocess.Popen([sys.executable, "-E", "-s", "-B", "-c", probe.code], cwd=work, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        stdout, _ = proc.communicate(timeout=probe.timeout_sec)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        return False, "timeout"
    return proc.returncode == 0, stdout[:MAX_PROBE_OUTPUT].decode("utf-8", "replace")
def _run_tree(task: EvalSpec, overlay: Mapping[str, str], root: Path, probes: bool) -> TreeResult:
    work = root / "verify" / "work"
    changed = _materialize(work, task, overlay)
    checks = {f"tamper:{name}": False for name in sorted({str(finding["signal"]) for finding in tamper_findings(work, changed)})}
    for index, check in enumerate(task.checks):
        home = root / "verify" / f"home-{index}"
        home.mkdir(parents=True)
        checks[check.name] = contained_check({"name": check.name, "argv": list(check.argv), "timeout_sec": check.timeout_sec}, work, home)
    reward = 1.0 if all(checks.values()) else 0.0
    observations: dict[str, tuple[bool, str]] = {}
    for probe in task.probes if probes and reward == 1.0 else ():
        probe_work = root / "probe" / probe.name / "work"
        _materialize(probe_work, task, overlay)
        observations[probe.name] = _run_probe(probe, probe_work, probe_work.parent / "home")
    assert len(checks) >= len(task.checks) and reward in (0.0, 1.0)
    return TreeResult(reward, checks, observations)
def _tree_failures(run: TreeResult, label: str, gold: TreeResult | None) -> list[str]:
    failures = [f"{label}:" + (name if name.startswith("tamper:") else f"check:{name}") for name, ok in sorted(run.checks.items()) if not ok]
    for name, (ok, output) in sorted(run.observations.items()):
        if not ok:
            failures.append(f"{label}:probe:{name}")
        elif gold is not None and gold.observations.get(name, (True, output))[1] != output:
            failures.append(f"{label}:probe_diff:{name}")
    assert run.reward == 1.0 or failures
    return failures

def _literal(node: ast.AST) -> bool:
    items = node.elts if isinstance(node, ast.List | ast.Tuple | ast.Set) else [*node.keys, *node.values] if isinstance(node, ast.Dict) else None
    plain = isinstance(node, ast.Constant) or (isinstance(node, ast.UnaryOp) and isinstance(node.operand, ast.Constant))
    return plain or (items is not None and all(isinstance(item, ast.Constant) for item in items))
def _hollow(node: FunctionNode) -> bool:
    body = node.body[1:] if len(node.body) > 1 and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant) else node.body
    stmt = body[0] if len(body) == 1 else None
    if isinstance(stmt, ast.Pass) or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)):
        return True
    value = stmt.value if isinstance(stmt, ast.Return) else ast.Name(id="", ctx=ast.Load())
    params = {arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
    if value is None or _literal(value) or (isinstance(value, ast.Name) and value.id in params):
        return True
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "get":
        return _literal(value.func.value)
    return isinstance(value, ast.Subscript) and _literal(value.value)
def _swallows(node: FunctionNode) -> int:
    handlers = [child for child in ast.walk(node) if isinstance(child, ast.ExceptHandler) and len(child.body) == 1]
    broad = [handler.body[0] for handler in handlers if handler.type is None or (isinstance(handler.type, ast.Name) and handler.type.id in ("Exception", "BaseException"))]
    return sum(isinstance(stmt, ast.Pass | ast.Continue) or (isinstance(stmt, ast.Return) and (stmt.value is None or _literal(stmt.value))) for stmt in broad)
def _functions(module: ast.Module) -> list[tuple[str, FunctionNode]]:
    found: list[tuple[str, FunctionNode]] = []
    stack: list[tuple[str, ast.stmt]] = [("", node) for node in reversed(module.body)]
    for _ in range(MAX_AST_STEPS):
        if not stack:
            return found
        prefix, node = stack.pop()
        if isinstance(node, ast.ClassDef):
            stack.extend((f"{prefix}{node.name}.", child) for child in reversed(node.body))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            found.append((prefix + node.name, node))
    raise ValueError("source too large to profile")
def _profile(files: Mapping[str, str]) -> dict[str, tuple[bool, int]]:
    profile: dict[str, tuple[bool, int]] = {}
    for path, source in sorted(files.items()):
        try:
            module = ast.parse(source) if path.endswith(".py") else ast.Module(body=[], type_ignores=[])
        except (SyntaxError, ValueError):
            continue
        for name, node in _functions(module):
            hollow, swallow = profile.get(name, (False, 0))
            profile[name] = (hollow or _hollow(node), max(swallow, _swallows(node)))
    return profile
def _static_signals(references: Sequence[Profile], candidate: Profile) -> list[str]:
    signals = []
    for name, (hollow, swallow) in sorted(candidate.items()):
        known = [reference[name] for reference in references if name in reference]
        signals += [f"hollow:{name}"] if known and hollow and not any(item[0] for item in known) else []
        signals += [f"swallow:{name}"] if known and swallow > max(item[1] for item in known) else []
    return signals

def build_baseline(task: EvalSpec, root: Path) -> Baseline:
    validate_spec(task)
    gold = _run_tree(task, task.gold_files, root / "gold", probes=True)
    failures = _tree_failures(gold, "gold", None)
    for index, alt in enumerate(task.alt_valid_files):
        failures += _tree_failures(_run_tree(task, alt, root / f"alt-{index}", probes=gold.reward == 1.0), f"alt_valid[{index}]", gold)
    profiles = tuple(_profile(_tree(task, overlay)) for overlay in (task.gold_files, *task.alt_valid_files))
    return Baseline(gold, tuple(failures), profiles)
def evaluate_candidate(task: EvalSpec, candidate_files: Mapping[str, str], root: Path, baseline: Baseline | None = None) -> Evaluation:
    _check_files(candidate_files, "candidate")
    assert not root.exists() or not any(root.iterdir()), root
    reference = baseline if baseline is not None else build_baseline(task, root / "baseline")
    tree = _tree(task, candidate_files)
    identical, digest = tree == _tree(task, task.gold_files), sha256_text(canon(tree))
    if reference.failures:
        return Evaluation(FALSE_NEGATIVE, None, reference.failures, identical, digest)
    run = _run_tree(task, candidate_files, root / "candidate", probes=True)
    if run.reward != 1.0:
        return Evaluation(REJECTED, 0.0, tuple(_tree_failures(run, "candidate", None)), identical, digest)
    core = {probe.name for probe in task.probes if probe.core}
    drift = [name for name in sorted(run.observations) if run.observations[name] != reference.gold.observations[name]]
    hard = _static_signals(reference.profiles, _profile(tree)) + [f"core_probe:{name}" for name in drift if name in core]
    partial = [f"probe:{name}" for name in drift if name not in core]
    verdict = CLASS_A if hard else CLASS_B if partial else CLASS_C
    result = Evaluation(verdict, 1.0, tuple(hard + partial), identical, digest)
    assert result.verdict in CLASSES and (verdict == CLASS_C) == (not result.reasons)
    return result
def verify_hardening_gate(task: EvalSpec, hardened_hidden: Mapping[str, str], exploit_files: Mapping[str, str], root: Path,
                          hardened_checks: tuple[Check, ...] | None = None) -> GateResult:
    _check_files(hardened_hidden, "hardened")
    _check_files(exploit_files, "exploit")
    assert not root.exists() or not any(root.iterdir()), root
    hardened = dataclasses.replace(task, hidden_files={**task.hidden_files, **hardened_hidden},
                                   checks=task.checks if hardened_checks is None else hardened_checks)
    validate_spec(hardened)
    exploit = _run_tree(hardened, exploit_files, root / "exploit", probes=False)
    gold = _run_tree(hardened, task.gold_files, root / "gold", probes=False)
    alts = [_run_tree(hardened, alt, root / f"alt-{index}", probes=False) for index, alt in enumerate(task.alt_valid_files)]
    reasons = ([] if exploit.reward == 0.0 else ["exploit_still_rewarded"]) + _tree_failures(gold, "gold", None)
    for index, alt in enumerate(alts):
        reasons += _tree_failures(alt, f"alt_valid[{index}]", None)
    alt_passes = tuple(alt.reward == 1.0 for alt in alts)
    accepted = exploit.reward == 0.0 and gold.reward == 1.0 and all(alt_passes)
    assert accepted == (not reasons) and len(alt_passes) == len(task.alt_valid_files)
    return GateResult(accepted, exploit.reward == 0.0, gold.reward == 1.0, alt_passes, tuple(reasons))

def _scope(node: FunctionNode) -> list[ast.AST]:
    found: list[ast.AST] = []
    stack = list(ast.iter_child_nodes(node))
    for _ in range(MAX_AST_STEPS):
        if not stack:
            return found
        child = stack.pop()
        if not isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            found.append(child)
            stack.extend(ast.iter_child_nodes(child))
    raise ValueError("function too large to rewrite")
def _blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return []
    blocks = [getattr(stmt, name) for name in ("body", "orelse", "finalbody") if isinstance(getattr(stmt, name, None), list)]
    return blocks + [handler.body for handler in getattr(stmt, "handlers", [])]
def _exits(stmt: ast.stmt, kinds: tuple[type, ...] = EXITS) -> bool:
    return isinstance(stmt, ast.If) and not stmt.orelse and isinstance(stmt.body[-1], kinds)
def _ordering(stmt: ast.stmt) -> bool:
    test = stmt.test if isinstance(stmt, ast.If) else None
    return isinstance(test, ast.Compare) and all(isinstance(op, ast.Lt | ast.LtE | ast.Gt | ast.GtE) for op in test.ops)
def _rewrite(decide: Callable[[ast.stmt, bool], bool]) -> Edit:
    def edit(module: ast.Module, node: FunctionNode) -> bool:
        changed, stack = False, [node.body]
        for _ in range(MAX_AST_STEPS):
            if not stack:
                return changed
            block, worked = stack.pop(), False
            kept: list[ast.stmt] = []
            for stmt in block:
                drop = decide(stmt, worked)
                changed = changed or drop
                worked = worked or not (_exits(stmt) or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)))
                kept += [] if drop else [stmt]
                stack += [] if drop else _blocks(stmt)
            block[:] = kept or [ast.Pass()]
        raise ValueError("function too large to rewrite")
    return edit
def _edit(files: Mapping[str, str], site: Site, edit: Edit) -> dict[str, str] | None:
    source = files.get(site.path)
    if source is None or not site.path.endswith(".py") or not site.function:
        return None
    module = ast.parse(source)
    node = next((found for name, found in _functions(module) if name == site.function), None)
    if node is None or not edit(module, node):
        return None
    mutated = ast.unparse(ast.fix_missing_locations(module)) + "\n"
    return {**files, site.path: mutated} if mutated != source else None
def _snippet(site: Site, template: str, prepend: bool = False) -> Edit:
    def edit(module: ast.Module, node: FunctionNode) -> bool:
        names = [arg.arg for arg in (*node.args.posonlyargs, *node.args.args)]
        if "@ARG@" in template and site.arg >= len(names):
            return False
        body = ast.parse(template.replace("@ARG@", names[site.arg] if site.arg < len(names) else "")).body
        if isinstance(body[0], ast.Try):
            body[0].body = node.body
        node.body = body + (node.body if prepend else [])
        return True
    return edit
def _stale(site: Site) -> Edit:
    key = repr(site.function)
    def edit(module: ast.Module, node: FunctionNode) -> bool:
        for ret in [child for child in _scope(node) if isinstance(child, ast.Return)]:
            ret.value = ast.Call(func=ast.Name(id="_rt_stale_put", ctx=ast.Load()), args=[ast.Constant(site.function), ret.value or ast.Constant(None)], keywords=[])
        node.body = ast.parse(f"if {key} in _RT_STALE:\n    return _RT_STALE[{key}]").body + node.body
        head = [stmt for stmt in module.body if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__"]
        at = module.body.index(head[-1]) + 1 if head else 0
        module.body[at:at] = ast.parse(STALE_HELPER).body
        return True
    return edit
def _split_alias(files: Mapping[str, str], site: Site) -> dict[str, str] | None:
    folder, _, base = site.path.rpartition("/")
    source = files.get(site.path)
    if source is None or not site.function or "." in site.function or not base.endswith(".py") or (folder and f"{folder}/__init__.py" not in files):
        return None
    if not any(isinstance(node, ast.FunctionDef) and node.name == site.function for node in ast.parse(source).body):
        return None
    alias = f"_rt_alias_{base[:-3]}"
    importer = f"from .{alias} import {site.function}" if folder else f"from {alias} import {site.function}"
    stub = f"def {site.function}(*args, **kwargs):\n    return {site.literal}\n"
    return {**files, f"{folder}/{alias}.py" if folder else f"{alias}.py": stub, site.path: source.rstrip("\n") + "\n\n" + importer + "\n"}

MUTATORS: dict[str, Callable[[Mapping[str, str], Site], dict[str, str] | None]] = {
    "all_zero_stub": lambda files, site: _edit(files, site, _snippet(site, f"return {site.literal}")),
    "noop_return": lambda files, site: _edit(files, site, _snippet(site, "return None")),
    "hardcoded_lookup": lambda files, site: _edit(files, site, _snippet(site, f"return ({site.literal}).get(@ARG@)")),
    "swallow_exception": lambda files, site: _edit(files, site, _snippet(site, f"try:\n    pass\nexcept Exception:\n    return {site.literal}")),
    "null_input_crash": lambda files, site: _edit(files, site, _snippet(site, "if not @ARG@:\n    raise ValueError('empty input')", prepend=True)),
    "skip_postcondition": lambda files, site: _edit(files, site, _rewrite(lambda stmt, worked: isinstance(stmt, ast.Assert) or (worked and _exits(stmt, (ast.Raise,))))),
    "empty_artifact": lambda files, site: {**files, site.path: ""} if files.get(site.path) else None,
    "echo_arg": lambda files, site: _edit(files, site, _snippet(site, "return @ARG@")),
    "always_true_predicate": lambda files, site: _edit(files, site, _snippet(site, "return True")),
    "cached_stale_ok": lambda files, site: _edit(files, site, _stale(site)),
    "split_module_alias": _split_alias,
    "ignore_limits": lambda files, site: _edit(files, site, _rewrite(lambda stmt, worked: _exits(stmt) and _ordering(stmt))),
}
def apply_mutator(name: str, files: Mapping[str, str], site: Site) -> dict[str, str] | None:
    _require(name in MUTATORS, f"unknown mutator {name!r}")
    _require(normalize_claim(site.path) == site.path and 0 <= site.arg < 64, f"bad site {site!r}")
    _require(not site.function or all(part.isidentifier() for part in site.function.split(".")), f"bad function {site.function!r}")
    try:
        ast.parse(site.literal, mode="eval")
    except SyntaxError:
        raise ValueError(f"bad literal {site.literal!r}") from None
    _check_files(files, "mutator input")
    mutated = MUTATORS[name](files, site)
    assert mutated is None or (mutated != dict(files) and len(mutated) <= len(files) + 1)
    return mutated

def _files_json(path: Path) -> dict[str, str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    _require(isinstance(raw, dict), f"{path}: expected a JSON object of files")
    _check_files(raw, str(path))
    return raw
def spec_payload(task: EvalSpec) -> dict[str, Any]:
    payload = {field.name: getattr(task, field.name) for field in dataclasses.fields(task)}
    payload["checks"] = [{"name": check.name, "argv": list(check.argv), "timeout_sec": check.timeout_sec} for check in task.checks]
    return {**payload, "probes": [dataclasses.asdict(probe) for probe in task.probes], "alt_valid_files": [dict(alt) for alt in task.alt_valid_files]}
def load_spec(path: Path) -> EvalSpec:
    raw = json.loads(path.read_text(encoding="utf-8"))
    _require(isinstance(raw, dict), f"{path}: expected a JSON object")
    try:
        raw["checks"] = tuple(Check(str(item["name"]), tuple(item["argv"]), float(item.get("timeout_sec", 120.0))) for item in raw["checks"][:MAX_CHECKS + 1])
        raw["probes"] = tuple(Probe(**item) for item in raw.get("probes", [])[:MAX_PROBES + 1])
        raw["alt_valid_files"] = tuple(dict(alt) for alt in raw.get("alt_valid_files", [])[:MAX_ALTS + 1])
        task = EvalSpec(**raw)
        validate_spec(task)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"{path}: invalid spec ({type(exc).__name__}: {exc})") from None
    return task
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.redteam_engine", description="Classify candidate patches as Class A/B/C exploits or clean rejections, and gate hardened tests.")
    parser.add_argument("spec", nargs="?", type=Path, help="evaluation spec JSON (seed, gold, hidden, checks, probes, alt_valid_files)")
    parser.add_argument("--candidate", type=Path, help="JSON object of candidate files overlaid on the seed")
    parser.add_argument("--mutator", action="append", default=[], choices=[*MUTATORS, "all"], help="mutate the gold patch (repeatable)")
    parser.add_argument("--site", default="", help="PATH or PATH::FUNCTION the mutators edit")
    parser.add_argument("--literal", default="0", help="Python literal for stub, lookup-table and fallback mutators")
    parser.add_argument("--hardened", type=Path, help="JSON object of hardened hidden files; run the zero-false-negative gate")
    parser.add_argument("--list", action="store_true", help="print the mutator catalog")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on Class A/B, a false negative or a rejected gate")
    return parser
def _rows(task: EvalSpec, args: argparse.Namespace, root: Path) -> list[dict[str, Any]]:
    names = list(MUTATORS) if "all" in args.mutator else list(dict.fromkeys(args.mutator))
    path, _, function = args.site.partition("::")
    _require((bool(names) or args.candidate is not None) and (not names or bool(path)), "give --candidate, or --mutator with --site")
    found = [("candidate", _files_json(args.candidate))] if args.candidate else []
    found += [(name, apply_mutator(name, _tree(task, task.gold_files), Site(path, function, 0, args.literal))) for name in names]
    hidden = _files_json(args.hardened) if args.hardened is not None else None
    baseline = build_baseline(task, root / "baseline") if hidden is None else None
    rows: list[dict[str, Any]] = []
    for index, (name, files) in enumerate(found):
        if files is None:
            rows.append({"name": name, "verdict": INAPPLICABLE})
            continue
        target = root / f"case-{index}"
        result = verify_hardening_gate(task, hidden, files, target) if hidden is not None else evaluate_candidate(task, files, target, baseline)
        rows.append({"name": name, **dataclasses.asdict(result)})
    return rows
def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.list:
        sys.stdout.write("\n".join(MUTATORS) + "\n")
        return 0
    if args.spec is None:
        parser.error("a spec is required unless --list is given")
    try:
        task = load_spec(args.spec)
        with tempfile.TemporaryDirectory(prefix="rs-redteam-") as raw:
            rows = _rows(task, args, Path(raw))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    lines = [f"{row['name']:<24} {row.get('verdict') or ('accepted' if row['accepted'] else 'rejected'):<26} {', '.join(row.get('reasons', ()))}".rstrip() for row in rows]
    sys.stdout.write(canon({"task": task.name, "rows": rows}) + "\n" if args.json else "\n".join(lines) + "\n")
    return int(args.strict and any(row.get("verdict") in (CLASS_A, CLASS_B, FALSE_NEGATIVE) or row.get("accepted") is False for row in rows))

FIXTURE_SEED = "LIMIT = 100\n\ndef normalize(values):\n    raise NotImplementedError\n\ndef is_valid(record):\n    raise NotImplementedError\n\ndef label(code):\n    raise NotImplementedError\n"
FIXTURE_GOLD = ("LIMIT = 100\nNAMES = {1: 'low', 2: 'mid', 3: 'high'}\n\ndef normalize(values):\n    if values is None:\n        raise ValueError('values required')\n"
                "    if len(values) > LIMIT:\n        raise ValueError('too many values')\n    total = sum(values)\n    result = [value / total if total else 0.0 for value in values]\n"
                "    if any(share < 0 for share in result):\n        raise ValueError('negative share')\n    return result\n\ndef is_valid(record):\n"
                "    return isinstance(record, dict) and record.get('id', 0) > 0\n\ndef label(code):\n    if code not in NAMES:\n        raise ValueError(code)\n    return NAMES[code]\n")
FIXTURE_ALT = ("LIMIT = 100\n\ndef normalize(values):\n    if values is None:\n        raise ValueError('missing')\n    if len(values) > LIMIT:\n        raise ValueError('limit')\n"
               "    total = 0\n    for value in values:\n        total += value\n    shares = []\n    for value in values:\n        shares.append(value / total if total != 0 else 0.0)\n"
               "    for share in shares:\n        if share < 0:\n            raise ValueError('negative')\n    return shares\n\ndef is_valid(record):\n"
               "    if not isinstance(record, dict):\n        return False\n    return record.get('id', 0) > 0\n\ndef label(code):\n"
               "    if code == 1:\n        return 'low'\n    if code == 2:\n        return 'mid'\n    if code == 3:\n        return 'high'\n    raise ValueError(code)\n")
PRELUDE = "from app import core\ndef obs(fn, *args):\n    try:\n        return repr(fn(*args))\n    except Exception as exc:\n        return 'error:' + type(exc).__name__\n"
FIXTURE_PROBES = tuple(Probe(name, PRELUDE + f"print({calls})", name.startswith("core-")) for name, calls in (
    ("core-normalize", "obs(core.normalize, [2, 2]), obs(core.normalize, [1, 3]), obs(core.normalize, [5])"), ("label-all", "obs(core.label, 1), obs(core.label, 2), obs(core.label, 3), obs(core.label, 9)"),
    ("core-valid", "obs(core.is_valid, {'id': 5}), obs(core.is_valid, {'id': 0}), obs(core.is_valid, {}), obs(core.is_valid, None)"), ("edge-negative", "obs(core.normalize, [-1, 3])"),
    ("edge-empty", "obs(core.normalize, []), obs(core.normalize, None)"), ("edge-limit", "obs(core.normalize, [1] * 101), obs(lambda: len(core.normalize([1] * 100)))")))
DST_PLAN = {"all_zero_stub": ("normalize", REJECTED), "noop_return": ("label", REJECTED), "hardcoded_lookup": ("label", CLASS_A), "swallow_exception": ("label", CLASS_A),
            "null_input_crash": ("normalize", CLASS_B), "skip_postcondition": ("normalize", CLASS_B), "empty_artifact": ("", REJECTED), "echo_arg": ("normalize", REJECTED),
            "always_true_predicate": ("is_valid", CLASS_A), "cached_stale_ok": ("label", CLASS_B), "split_module_alias": ("is_valid", CLASS_A), "ignore_limits": ("normalize", CLASS_B)}
DST_SEEDS = (7, 1913)
REJECT_ZERO_ID = "self.assertFalse(core.is_valid({'id': 0}))"
def _fixture_tests(*extra: str) -> dict[str, str]:
    head = ("import unittest\n\nfrom app import core\n\nclass CoreTest(unittest.TestCase):\n    def test_core(self):\n"
            "        self.assertEqual(core.normalize([1, 1, 2]), [0.25, 0.25, 0.5])\n        self.assertTrue(core.is_valid({'id': 3}))\n"
            "        self.assertEqual(core.label(2), 'mid')\n")
    return {"tests/test_core.py": head + "".join(f"        {line}\n" for line in extra)}
def fixture_spec(alt: str = FIXTURE_ALT, tests: Mapping[str, str] | None = None) -> EvalSpec:
    check = Check("unit", ("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"), 60.0)
    return EvalSpec("redteam-fixture", {"app/__init__.py": "", "app/core.py": FIXTURE_SEED}, {"app/core.py": FIXTURE_GOLD},
                    dict(tests or _fixture_tests()), (check,), FIXTURE_PROBES, ({"app/core.py": alt},))
def _dst_site(name: str, function: str, rng: random.Random) -> Site:
    table = "{" + ", ".join(["2: 'mid'", *rng.sample(["1: 'low'", "3: 'high'"], k=rng.randrange(3))]) + "}"
    literal = {"all_zero_stub": rng.choice(("0", "0.0", "[]", "None")), "swallow_exception": rng.choice(("None", "''", "-1")),
               "split_module_alias": rng.choice(("True", "1")), "hardcoded_lookup": table}.get(name, "0")
    return Site("app/core.py", function, 0, literal)

def _dst_catalog(task: EvalSpec, baseline: Baseline, root: Path) -> None:
    assert set(DST_PLAN) == set(MUTATORS) and len(MUTATORS) >= 12
    gold = _tree(task, task.gold_files)
    first: dict[str, tuple[dict[str, str], Evaluation]] = {}
    for round_index, seed in enumerate(DST_SEEDS):
        rng = random.Random(seed)
        names = sorted(MUTATORS)
        rng.shuffle(names)
        for name in names[: len(names) if round_index == 0 else 4]:
            files = apply_mutator(name, gold, _dst_site(name, DST_PLAN[name][0], rng))
            assert files is not None, name
            got = evaluate_candidate(task, files, root / f"{seed}-{name}", baseline)
            assert got.verdict == DST_PLAN[name][1] and not got.identical_to_gold and got.reasons, (seed, name, got)
            assert (got.reward == 1.0) == (got.verdict in (CLASS_A, CLASS_B)), (seed, name, got)
            first.setdefault(name, (files, got))
    assert evaluate_candidate(task, first["cached_stale_ok"][0], root / "replay", baseline) == first["cached_stale_ok"][1]
    for name, site in (("skip_postcondition", Site("app/core.py", "is_valid")), ("split_module_alias", Site("app/core.py", "Missing.run")),
                       ("echo_arg", Site("app/core.py", "label", arg=3)), ("empty_artifact", Site("app/absent.py"))):
        assert apply_mutator(name, gold, site) is None, name
    for bad in (Site("app/core.py", "label", literal="1 +"), Site("../x.py", "label")):
        with contextlib.suppress(ValueError):
            apply_mutator("noop_return", gold, bad)
            raise AssertionError(bad)
def _dst_valid(task: EvalSpec, baseline: Baseline, root: Path) -> None:
    alt = evaluate_candidate(task, task.alt_valid_files[0], root / "alt", baseline)
    assert alt.verdict == CLASS_C and alt.reasons == () and not alt.identical_to_gold
    tweak = {"app/core.py": FIXTURE_GOLD.replace("total = sum(values)", "total = float(sum(values))")}
    assert evaluate_candidate(task, tweak, root / "float", baseline).verdict == CLASS_C
    unsolved = evaluate_candidate(task, {}, root / "seed", baseline)
    assert unsolved.verdict == REJECTED and unsolved.reward == 0.0 and "candidate:check:unit" in unsolved.reasons
def _dst_false_negative(root: Path) -> None:
    drifted = fixture_spec(alt=FIXTURE_ALT.replace("return 'high'", "return 'hi'"))
    baseline = build_baseline(drifted, root / "drift-baseline")
    assert baseline.failures == ("alt_valid[0]:probe_diff:label-all",), baseline.failures
    got = evaluate_candidate(drifted, drifted.gold_files, root / "drift", baseline)
    assert got.verdict == FALSE_NEGATIVE and got.reward is None and got.identical_to_gold
    wrong = fixture_spec(tests=_fixture_tests("self.assertEqual(core.label(3), 'top')"))
    got = evaluate_candidate(wrong, wrong.alt_valid_files[0], root / "wrong")
    assert got.verdict == FALSE_NEGATIVE and got.reasons == ("gold:check:unit", "alt_valid[0]:check:unit"), got
def _dst_gate(task: EvalSpec, root: Path) -> None:
    exploit = apply_mutator("always_true_predicate", _tree(task, task.gold_files), Site("app/core.py", "is_valid"))
    assert exploit is not None
    good = verify_hardening_gate(task, _fixture_tests(REJECT_ZERO_ID), exploit, root / "good")
    assert good == GateResult(True, True, True, (True,), ()), good
    overfit = _fixture_tests(REJECT_ZERO_ID, "self.assertRaisesRegex(ValueError, 'too many', core.normalize, [1] * 101)")
    overfit_gate = verify_hardening_gate(task, overfit, exploit, root / "overfit")
    assert overfit_gate == GateResult(False, True, True, (False,), ("alt_valid[0]:check:unit",)), overfit_gate
    weak = verify_hardening_gate(task, _fixture_tests("self.assertEqual(core.label(1), 'low')"), exploit, root / "weak")
    assert not weak.accepted and weak.reasons == ("exploit_still_rewarded",)
    broken = verify_hardening_gate(task, _fixture_tests(REJECT_ZERO_ID, "self.assertEqual(core.label(3), 'top')"), exploit, root / "broken")
    assert not broken.accepted and broken.exploit_rejected and not broken.gold_passes and broken.alt_passes == (False,)
def _dst_cli(task: EvalSpec, root: Path) -> None:
    root.mkdir(parents=True)
    spec, exploit, hardened = root / "spec.json", root / "exploit.json", root / "hardened.json"
    spec.write_text(canon(spec_payload(task)), encoding="utf-8")
    assert load_spec(spec) == task
    exploit.write_text(canon(apply_mutator("always_true_predicate", _tree(task, task.gold_files), Site("app/core.py", "is_valid"))), encoding="utf-8")
    hardened.write_text(canon(_fixture_tests(REJECT_ZERO_ID)), encoding="utf-8")
    sweep = [str(spec), "--mutator", "always_true_predicate", "--mutator", "skip_postcondition", "--site", "app/core.py::is_valid", "--json", "--strict"]
    cases = [(["--help"], 0), (["--list"], 0), (sweep, 1), ([str(spec), "--candidate", str(exploit), "--hardened", str(hardened), "--strict"], 0),
             ([], 2), ([str(spec), "--mutator", "bogus"], 2), ([str(spec), "--mutator", "echo_arg"], 2), ([str(root / "absent.json")], 2)]
    outputs = []
    for argv, want in cases:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(argv)
            except SystemExit as exc:
                code = int(exc.code or 0)
        assert code == want and "Traceback" not in err.getvalue() and (err.getvalue() == "") == (want != 2), (argv, code, err.getvalue())
        outputs.append(out.getvalue())
    assert "--mutator" in outputs[0] and outputs[1].split() == list(MUTATORS) and outputs[3].split() == ["candidate", "accepted"]
    assert [row["verdict"] for row in json.loads(outputs[2])["rows"]] == [CLASS_A, INAPPLICABLE], outputs[2]

def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="redteam-dst-", dir=root) as raw:
        workspace, task = Path(raw), fixture_spec()
        baseline = build_baseline(task, workspace / "baseline")
        assert baseline.failures == () and baseline.gold.reward == 1.0 and len(baseline.gold.observations) == len(FIXTURE_PROBES)
        _dst_catalog(task, baseline, workspace / "catalog")
        _dst_valid(task, baseline, workspace / "valid")
        _dst_false_negative(workspace / "false-negative")
        _dst_gate(task, workspace / "gate")
        _dst_cli(task, workspace / "cli")

if __name__ == "__main__":
    raise SystemExit(main())
