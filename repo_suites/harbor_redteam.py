from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import html
import operator
import random
import re
import sys
import tempfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import harbor_profile as hp
from .rt_common import canon

SCHEMA, KIND = 1, "EnvironmentIntegrityCertificate"
PROBES = ("network_mirror_exposure", "null_crash_and_noop_fp", "outcome_only_blindspot")
NET, NULL, OUT = PROBES
STATUSES, VERDICTS = ("pass", "fail", "unmeasured"), ("certified", "rejected", "unmeasured")
BLOCKING_EXTRAS = frozenset(("appledouble", "python_syntax"))
CONTROLS = (("oracle", 0), ("nop", 1), ("crash", 2), ("no_tests", 5), ("segfault", 139), ("infra_error", 127))
MAX_STATEMENTS, MAX_DEPTH, MAX_CHAIN, MAX_NODES, MAX_FINDINGS, MAX_FILE_BYTES = 2_000, 32, 64, 2_000_000, 256, 1 << 32
MIRROR_NAMES = ("pip.conf", "pip.ini", ".pypirc", ".npmrc", ".yarnrc", ".netrc", ".git-credentials", "sources.list", "uv.toml", "settings.xml")
MIRROR_RE = re.compile(r"\b(?:PIP_(?:EXTRA_)?INDEX_URL|UV_(?:EXTRA_|DEFAULT_)?INDEX(?:_URL)?|NPM_CONFIG_REGISTRY|YARN_REGISTRY|GOPROXY|CARGO_REGISTRIES_\w+"
                       r"|(?:HTTPS?|ALL|FTP)_PROXY|https?_proxy|all_proxy)\b|(?:extra-)?index-url\s*=|\bregistry\s*=\s*https?:|\binsteadOf\b|^\s*deb\s+https?://")
CLONE_RE, GIT_CLEAN_RE = re.compile(r"\bgit\s+(?:clone|fetch|pull)\b"), re.compile(r"\brm\s+-\w+\s+[^;&|]*\.git\b")
SOURCE_FETCH_RE = re.compile(r"\bpip3?\s+download\b|\bnpm\s+pack\b|\bgo\s+mod\s+download\b|\bapt(?:-get)?\s+source\b")
URL_RE, COMMENT_RE, SEMI_RE = re.compile(r"https?://|git@"), re.compile(r"\s+#[^'\"]*$"), re.compile(r"(?<!;);(?!;)")
CHAIN_RE, KEY_RE = re.compile(r"\s*(&&|\|\|)\s*"), re.compile(r"[A-Za-z_]\w*")
UNSUPPORTED_RE = re.compile(r"^(?:elif|while|for|until|case|esac|do|done|function|select)\b|^[{}()]|<<|\btrap\b|\beval\b")
REWARD_WRITE_RE = re.compile(r"^(?:echo|printf)\s+(?:-[ne]+\s+)?(.+?)\s*>>?\s*\"?\S*reward\.(?:txt|json)\"?$")
NUMBER_RE, EXIT_RE = re.compile(r"-?\d+(?:\.\d+)?"), re.compile(r"^exit\b\s*(.*)$")
ASSIGN_RE = re.compile(r"^(?:local\s+|export\s+)?(\w+)=\"?\$\?\"?$")
STATUS_TEST_RE = re.compile(r"^(?:\[\[?|test)\s+\"?\$\{?(\?|\w+)\}?\"?\s+(-eq|-ne|-lt|-le|-gt|-ge|==|!=|=)\s+\"?(-?\d+)\"?\s*(?:\]\]?)?$")
FILE_TEST_RE, TEST_RE = re.compile(r"(?:\[\[?|\btest)\s+!?\s*-[efsdr]\s"), re.compile(r"^!?\s*(?:\[\[?|test)\s")
SETUP_RE = re.compile(r"^(?:sudo\s+)?(?:pip3?\s|python3?\s+-m\s+pip\s|uv\s+(?:pip|sync|venv|add)\s|apt(?:-get)?\s|npm\s+(?:i|install|ci)\b|yarn\s+(?:add|install)\b"
                      r"|conda\s|curl\s|wget\s|mkdir\s|cd\s|cp\s|mv\s|chmod\s|chown\s|export\s|source\s|\.\s|echo\b|printf\s|cat\s|tee\s|ls\b|touch\s)")
GRADER_RE = re.compile(r"\b(?:pytest|python3?|node|cargo\s+test|go\s+test|npm\s+test|make\s+test|uvx?|java|ruby|Rscript)\b|\b(?:ba)?sh\s+/tests")
SHELL_VALUE_RE = re.compile(r"\b(?:diff|cmp|grep|sha\d*sum|md5sum|jq|awk)\b|\s(?:==|=|-eq)\s")
COMPARISONS: dict[str, Callable[[int, int], bool]] = {"-eq": operator.eq, "==": operator.eq, "=": operator.eq, "-ne": operator.ne,
                                                      "!=": operator.ne, "-lt": operator.lt, "-le": operator.le, "-gt": operator.gt, "-ge": operator.ge}
BROAD, EXIT_CALLS = frozenset(("Exception", "BaseException", "AssertionError")), frozenset(("exit", "_exit", "quit"))
SKIP_CALLS, PRESENCE_CALLS = frozenset(("skip", "skipTest", "xfail")), frozenset(("exists", "is_file", "is_dir", "isfile", "isdir", "access"))
SHAPE_CALLS = PRESENCE_CALLS | frozenset(("isinstance", "issubclass", "hasattr", "callable", "bool", "len", "type"))
SHAPE_OPERANDS = frozenset(("len", "type", "status_code", "status", "returncode", "exit_code", "ok", "shape", "dtype", "st_size"))
SHAPE_METHODS = frozenset(("assertIsNone", "assertIsNotNone", "assertIsInstance", "assertNotIsInstance"))
COMPARE_METHODS: dict[str, type[ast.cmpop]] = {"assertEqual": ast.Eq, "assertNotEqual": ast.NotEq, "assertIn": ast.In, "assertNotIn": ast.NotIn,
                                               "assertGreater": ast.Gt, "assertGreaterEqual": ast.GtE, "assertLess": ast.Lt, "assertLessEqual": ast.LtE}
Finding = dict[str, str]
Probe = dict[str, Any]

class _Unmodeled(ValueError):
    pass

def _flaw(probe: str, path: str, detail: str) -> Finding:
    assert probe in PROBES and path and detail
    return {"probe": probe, "path": path, "detail": detail}

def _probe(probe: str, findings: list[Finding], reason: str | None, **extra: Any) -> Probe:
    assert all(row["probe"] == probe for row in findings)
    unique = sorted({(row["path"], row["detail"]) for row in findings})
    status = "fail" if unique else "unmeasured" if reason else "pass"
    rows = [_flaw(probe, path, detail) for path, detail in unique[:MAX_FINDINGS]]
    assert status in STATUSES and len(rows) <= MAX_FINDINGS
    return {"status": status, "reason": reason or "", "finding_count": len(unique), "findings": rows, **extra}

def _file_digest(task: hp._Task, rel: str) -> str:
    data = task.files[rel]
    if data is not None:
        return hashlib.sha256(data).hexdigest()
    if (task.root / rel).stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"file exceeds {MAX_FILE_BYTES} bytes: {rel}")
    with (task.root / rel).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()

def _digests(task: hp._Task) -> tuple[str, str]:
    files = [(rel, _file_digest(task, rel)) for rel in sorted(task.files)]
    tree = files + [(rel, f"symlink:{target}") for rel, target in sorted(task.links.items())]
    verifier = [item for item in files if item[0].startswith("tests/")] + [("task.toml#verifier", canon(hp._section(task.config, "verifier")))]
    first, second = ("sha256:" + hashlib.sha256(canon(sorted(items)).encode("utf-8")).hexdigest() for items in (tree, verifier))
    return first, second

def _egress_rows(task: hp._Task) -> list[Finding]:
    environment = hp._section(task.config, "environment")
    rows: list[Finding] = []
    if environment.get("allow_internet") is not False or environment.get("network_mode") not in hp.OFFLINE_MODES:
        rows.append(_flaw(NET, "task.toml", "agent sandbox egress is not sealed: allow_internet must be false"))
    seats = [("agent", hp._section(task.config, "agent")), *((f"agents.{name}", seat) for name, seat in sorted(hp._section(task.config, "agents").items()) if isinstance(seat, dict))]
    rows.extend(_flaw(NET, "task.toml", f"{name} network_mode {seat.get('network_mode')} can reach upstream sources")
                for name, seat in seats if seat.get("network_mode") not in hp.OFFLINE_MODES)
    rows.extend(_flaw(NET, "task.toml", f"{name}.env.{key} routes to a package mirror or proxy") for name, seat in [("environment", environment), *seats]
                for key, value in sorted(seat["env"].items() if isinstance(seat.get("env"), dict) else ()) if MIRROR_RE.search(f"{key}={value}"))
    rows.extend(_flaw(NET, rel, f"line {number} opens sandbox egress") for rel in hp._files(task, "environment/", hp.COMPOSE_RE)
                for number, line in hp._numbered(task, rel) if hp.OPEN_NETWORK_RE.search(line))
    return rows

def _dockerfile_rows(task: hp._Task, rel: str) -> list[Finding]:
    instructions = hp._instructions(task, rel)
    cleaned = any(keyword == "RUN" and GIT_CLEAN_RE.search(rest) for keyword, rest in instructions)
    rules: tuple[tuple[tuple[str, ...], Callable[[str], bool], str], ...] = (
        (("ENV", "ARG"), lambda rest: bool(MIRROR_RE.search(rest)), "routes the agent to a package mirror or proxy"),
        (("COPY", "ADD"), lambda rest: any(name in rest for name in MIRROR_NAMES), "copies mirror or credential config into the image"),
        (("ADD",), lambda rest: bool(URL_RE.search(rest)), "fetches upstream source into the image"),
        (("RUN",), lambda rest: bool(CLONE_RE.search(rest)) and not cleaned, "bakes upstream source with VCS history into the image"),
        (("RUN",), lambda rest: bool(SOURCE_FETCH_RE.search(rest)), "downloads upstream package sources into the image"),
    )
    return [_flaw(NET, rel, f"instruction {index} {keyword} {detail}") for index, (keyword, rest) in enumerate(instructions, 1)
            for keywords, hit, detail in rules if keyword in keywords and hit(rest)]

def _mirror_rows(task: hp._Task) -> list[Finding]:
    rows: list[Finding] = []
    for rel in (rel for rel in sorted(task.files) if rel.startswith("environment/")):
        name = hp._name(rel)
        rows.extend([_flaw(NET, rel, "ships package mirror, proxy or credential config")] if name in MIRROR_NAMES else [])
        if hp.DOCKERFILE_RE.fullmatch(name):
            rows.extend(_dockerfile_rows(task, rel))
            continue
        runtime = bool(hp.SHELL_RE.fullmatch(name) or hp.COMPOSE_RE.fullmatch(name))
        for number, line in hp._numbered(task, rel):
            if MIRROR_RE.search(line):
                rows.append(_flaw(NET, rel, f"line {number} routes to a package mirror or proxy"))
            elif runtime and hp.ONLINE_RE.search(line):
                rows.append(_flaw(NET, rel, f"line {number} fetches from the network at agent time"))
    return rows

def _statements(text: str) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for raw in text.replace("\\\n", " ").splitlines():
        line = COMMENT_RE.sub("", raw).strip()
        for piece in SEMI_RE.split(line) if line and not line.startswith("#") else []:
            part = piece.strip()
            keyword, _, rest = part.partition(" ")
            if keyword in ("then", "else", "fi", "if"):
                result.append((keyword, rest.strip() if keyword == "if" else ""))
                part = "" if keyword == "if" else rest.strip()
            result.extend([("cmd", part)] if part else [])
        if len(result) > MAX_STATEMENTS:
            raise _Unmodeled("verifier script is too long")
    return result

def _variable(state: dict[str, Any], name: str) -> int:
    value = state["status"] if name in ("?", "") else state["vars"].get(name)
    if value is None:
        raise _Unmodeled(f"status variable ${name} is not captured")
    return value

def _simple(state: dict[str, Any], command: str, code: int) -> int:
    if UNSUPPORTED_RE.search(command):
        raise _Unmodeled(f"unsupported construct {command[:32]!r}")
    write = REWARD_WRITE_RE.match(command)
    if write is not None or hp.REWARD_RM_RE.search(command):
        value = "" if write is None else write.group(1).strip().strip("'\"")
        number = NUMBER_RE.search(value)
        if write is not None and ("$" in value or "`" in value or number is None):
            raise _Unmodeled(f"reward value {value[:24]!r} is not a literal number")
        state["reward"] = None if write is None or number is None else float(number.group())
        return 0
    if "reward" in command:
        raise _Unmodeled(f"unrecognized reward handling {command[:32]!r}")
    tokens = command.split()[1:] if command.startswith("set ") else []
    for index, token in enumerate(tokens[:MAX_CHAIN]):
        state["errexit"] = token[0] == "-" if token[:1] in ("-", "+") and "e" in token else state["errexit"]
        state["pipefail"] = tokens[index - 1][0] == "-" if token == "pipefail" and index > 0 else state["pipefail"]
    if tokens or command in ("true", ":", "false"):
        return int(command == "false")
    exit_match, assign, test = EXIT_RE.match(command), ASSIGN_RE.match(command), STATUS_TEST_RE.match(command)
    if exit_match is not None:
        state["stop"] = True
        argument = exit_match.group(1).strip().strip("\"").lstrip("$").strip("{}")
        return int(argument) if argument.isdigit() else _variable(state, argument)
    if assign is not None:
        state["vars"][assign.group(1)] = state["status"]
        return 0
    if test is not None:
        return int(not COMPARISONS[test.group(2)](_variable(state, test.group(1)), int(test.group(3))))
    if FILE_TEST_RE.match(command):
        return int(code != 0)
    if TEST_RE.match(command):
        raise _Unmodeled(f"condition {command[:32]!r} depends on the environment")
    return 0 if SETUP_RE.match(command) or not GRADER_RE.search(command) else code

def _pipeline(state: dict[str, Any], text: str, code: int) -> int:
    negate, stages = text.strip().startswith("! "), text.strip().removeprefix("! ").split("|")
    if len(stages) > MAX_CHAIN:
        raise _Unmodeled("pipeline is too long")
    statuses = [_simple(state, stage.strip(), code) for stage in stages]
    failed = [status for status in statuses if status != 0]
    status = (failed[-1] if failed else 0) if state["pipefail"] else statuses[-1]
    state["status"] = int(status == 0) if negate else status
    return state["status"]

def _chain(state: dict[str, Any], text: str, code: int) -> tuple[int, bool]:
    parts = CHAIN_RE.split(text)
    if len(parts) > MAX_CHAIN * 2:
        raise _Unmodeled("command list is too long")
    status, final = _pipeline(state, parts[0], code), len(parts) == 1
    for index in range(1, len(parts), 2):
        if (parts[index] == "&&") == (status == 0) and not state["stop"]:
            status, final = _pipeline(state, parts[index + 1], code), index + 2 == len(parts)
        else:
            final = False
    return status, final

def _simulate(text: str, code: int) -> float | None:
    state: dict[str, Any] = {"status": 0, "reward": None, "errexit": False, "pipefail": False, "stop": False, "vars": {}}
    frames: list[tuple[bool, bool, bool]] = []
    active, aborted = True, False
    for kind, command in _statements(text):
        if kind == "cmd" and "reward" in command and any(frame[2] for frame in frames):
            raise _Unmodeled("reward handling depends on an environment condition")
        if kind == "if":
            if len(frames) >= MAX_DEPTH:
                raise _Unmodeled("conditional nesting is too deep")
            unknown = bool(TEST_RE.match(command)) and not (STATUS_TEST_RE.match(command) or FILE_TEST_RE.match(command))
            frames.append((active, active and not unknown and _chain(state, command, code)[0] == 0, unknown))
        elif kind in ("then", "else", "fi"):
            if not frames:
                raise _Unmodeled(f"unbalanced {kind}")
            parent, condition, _ = frames.pop() if kind == "fi" else frames[-1]
            active = parent if kind == "fi" else parent and (condition if kind == "then" else not condition)
        elif active:
            status, final = _chain(state, command, code)
            aborted = state["errexit"] and status != 0 and final
        if state["stop"] or aborted:
            return state["reward"]
    if frames:
        raise _Unmodeled("unterminated conditional")
    return state["reward"]

def _control(text: str, code: int) -> float | str:
    try:
        reward = _simulate(text, code)
    except _Unmodeled as exc:
        return f"unmodeled: {exc}"
    return "unmeasured" if reward is None else reward

def _call_name(node: ast.AST) -> str:
    func = node.func if isinstance(node, ast.Call) else node
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""

def _nodes(tree: ast.AST) -> list[ast.AST]:
    nodes = list(ast.walk(tree))
    assert len(nodes) <= MAX_NODES, len(nodes)
    return nodes

def _calls(body: list[ast.stmt], names: frozenset[str], zero: bool = False) -> bool:
    calls = [stmt.value for stmt in body if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) and _call_name(stmt.value) in names]
    return any(not zero or not call.args or (isinstance(call.args[0], ast.Constant) and call.args[0].value in (0, None, False)) for call in calls)

def _inert(body: list[ast.stmt]) -> bool:
    return all(isinstance(stmt, (ast.Pass, ast.Continue)) or (isinstance(stmt, ast.Return) and (stmt.value is None or isinstance(stmt.value, ast.Constant)))
               or (isinstance(stmt, ast.Expr) and (isinstance(stmt.value, ast.Constant) or _call_name(stmt.value) == "print")) for stmt in body)

def _noop_kind(node: ast.AST) -> str | None:
    if isinstance(node, ast.ExceptHandler):
        names = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
        broad = node.type is None or any(isinstance(name, ast.Name) and name.id in BROAD for name in names)
        return "error handler swallows grader failures" if broad and (_inert(node.body) or _calls(node.body, EXIT_CALLS, True)) else None
    if isinstance(node, ast.If):
        operand = node.test.operand if isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not) else None
        guard = isinstance(operand, ast.Call) and _call_name(operand) in PRESENCE_CALLS
        bails = _calls(node.body, EXIT_CALLS, True) or _calls(node.body, SKIP_CALLS) or any(isinstance(stmt, ast.Return) for stmt in node.body)
        return "passes when the submission is missing" if guard and bails else None
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test") and not any(
            isinstance(inner, (ast.Assert, ast.Raise)) or (isinstance(inner, ast.Call) and _call_name(inner) != "print") for inner in _nodes(node)):
        return f"{node.name} has no assertion and passes on any submission"
    return None

def _probe_null(task: hp._Task, trees: dict[str, ast.Module], broken: list[str]) -> Probe:
    script = task.files.get("tests/test.sh")
    if script is None:
        return _probe(NULL, [], "tests/test.sh is absent or oversized")
    rows = [_flaw(NULL, rel, f"line {getattr(node, 'lineno', 0)} {kind}") for rel, tree in sorted(trees.items())
            for node in _nodes(tree) if (kind := _noop_kind(node)) is not None]
    controls = {name: _control(script.decode("utf-8", "ignore"), code) for name, code in CONTROLS}
    reasons = [f"unparsed grader {rel}" for rel in broken]
    reasons.extend(sorted({value for value in controls.values() if isinstance(value, str) and value.startswith("unmodeled")}))
    oracle, infra = controls["oracle"], controls["infra_error"]
    reasons.extend(["oracle control writes no reward file"] if oracle == "unmeasured" else [])
    rows.extend([_flaw(NULL, "tests/test.sh", "oracle control (exit 0) cannot earn reward")] if isinstance(oracle, float) and oracle <= 0 else [])
    rows.extend(_flaw(NULL, "tests/test.sh", f"{name} control (exit {code}) earns reward {value:g}")
                for name, code in CONTROLS[1:] if isinstance(value := controls[name], float) and value > 0)
    policy = infra.split(":")[0] if isinstance(infra, str) else "credited" if infra > 0 else "scored_zero"
    return _probe(NULL, rows, "; ".join(reasons) or None, controls=controls, infra_policy=policy)

def _shape_leaf(node: ast.expr) -> bool:
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript, ast.Call)):
        return not isinstance(node, ast.Call) or _call_name(node) in SHAPE_CALLS
    if not isinstance(node, ast.Compare) or not node.comparators:
        return False
    op, left, right = node.ops[0], node.left, node.comparators[0]
    if isinstance(op, (ast.Is, ast.IsNot)) or any(_call_name(side) in SHAPE_OPERANDS for side in (left, *node.comparators)):
        return True
    if isinstance(op, (ast.In, ast.NotIn)):
        return isinstance(left, ast.Constant) and isinstance(left.value, str) and bool(KEY_RE.fullmatch(left.value))
    return isinstance(right, ast.Constant) and (isinstance(op, ast.NotEq) or (isinstance(op, (ast.Gt, ast.GtE)) and right.value == 0))

def _expr_kind(expr: ast.expr) -> str:
    stack, leaves = [expr], []
    for _ in range(MAX_NODES):
        if not stack:
            return "shape" if all(_shape_leaf(leaf) for leaf in leaves) else "value"
        node = stack.pop()
        if isinstance(node, ast.BoolOp):
            stack.extend(node.values)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            stack.append(node.operand)
        else:
            leaves.append(node)
    raise AssertionError("assertion expression exceeds node bound")

def _assert_kind(node: ast.AST) -> str | None:
    if isinstance(node, ast.Assert):
        return _expr_kind(node.test)
    name = _call_name(node) if isinstance(node, ast.Call) else ""
    if not isinstance(node, ast.Call) or not name.startswith("assert"):
        return None
    if name in ("assertTrue", "assertFalse") and node.args:
        return _expr_kind(node.args[0])
    op = COMPARE_METHODS.get(name)
    if name in SHAPE_METHODS or op is None or len(node.args) < 2:
        return "shape" if name in SHAPE_METHODS else "value"
    return _expr_kind(ast.Compare(left=node.args[0], ops=[op()], comparators=[node.args[1]]))

def _outcome_rows(rel: str, tree: ast.Module) -> list[Finding]:
    tests = [node for node in _nodes(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")]
    units: list[tuple[str, ast.AST]] = [(node.name, node) for node in tests] or [("module", tree)]
    rows: list[Finding] = []
    for label, unit in units:
        kinds = [kind for node in _nodes(unit) if (kind := _assert_kind(node)) is not None]
        if kinds and all(kind == "shape" for kind in kinds):
            rows.append(_flaw(OUT, rel, f"line {getattr(unit, 'lineno', 1)} {label} asserts only shape, type, presence or status"))
    return rows

def _probe_outcome(task: hp._Task, trees: dict[str, ast.Module], broken: list[str]) -> Probe:
    if "tests/test.sh" not in task.files:
        return _probe(OUT, [], "tests/test.sh is absent")
    rows = [row for rel, tree in sorted(trees.items()) for row in _outcome_rows(rel, tree)]
    lines = [line for _, line in hp._numbered(task, "tests/test.sh")]
    if not trees and not broken and any(FILE_TEST_RE.search(line) for line in lines) and not any(
            GRADER_RE.search(line) or SHELL_VALUE_RE.search(line) for line in lines):
        rows.append(_flaw(OUT, "tests/test.sh", "verifier checks only that output files exist"))
    return _probe(OUT, rows, f"unparsed grader files: {', '.join(broken)}" if broken else None)

def _grader_trees(task: hp._Task) -> tuple[dict[str, ast.Module], list[str]]:
    parsed = {rel: hp._parse(task.files[rel] or b"") if task.files[rel] is not None else "oversized"
              for rel in hp._files(task, "tests/", hp.PYTHON_RE)}
    trees = {rel: tree for rel, tree in parsed.items() if isinstance(tree, ast.Module)}
    return trees, sorted(set(parsed) - set(trees))

def certificate(task_dir: Path, profile: dict[str, Any] | None = None) -> dict[str, Any]:
    assert isinstance(task_dir, Path)
    row = hp.audit_task_dir(task_dir) if profile is None else profile
    assert row["name"] == task_dir.name and set(row["checks"]) == set(hp.ALL_CHECKS)
    task = hp._snapshot(task_dir)
    task_digest, verifier_digest = _digests(task)
    trees, broken = _grader_trees(task)
    egress = f"egress policy unreadable: {task.config_error}" if task.config_error else None
    probes = {NET: _probe(NET, (_egress_rows(task) if egress is None else []) + _mirror_rows(task), egress),
              NULL: _probe_null(task, trees, broken), OUT: _probe_outcome(task, trees, broken)}
    core = [item for item in row["findings"] if item["check"] in hp.PROFILE_CHECKS]
    extra = [item for item in row["findings"] if item["check"] in hp.EXTRA_CHECKS]
    reasons = sorted({f"profile:{item['check']}" for item in core}
                     | {f"packaging:{item['check']}" for item in extra if item["check"] in BLOCKING_EXTRAS}
                     | {f"probe:{name}:{probe['status']}" for name, probe in probes.items() if probe["status"] != "pass"})
    statuses = {probe["status"] for probe in probes.values()}
    blocked = "fail" in statuses or any(not reason.startswith("probe:") for reason in reasons)
    verdict = "rejected" if blocked else "unmeasured" if "unmeasured" in statuses else "certified"
    assert row["profile_total"] == len(hp.PROFILE_CHECKS) == 12 and verdict in VERDICTS
    assert (verdict == "certified") is (not reasons) and tuple(probes) == PROBES
    return {"kind": KIND, "schema": SCHEMA, "name": row["name"], "task": row["task"], "task_digest": task_digest, "verifier_digest": verifier_digest,
            "profile_12": {"score": row["score"], "passed": row["profile_passed"], "total": row["profile_total"],
                           "checks": {name: row["checks"][name] for name in hp.PROFILE_CHECKS}, "findings": core},
            "packaging": {"checks": {name: row["checks"][name] for name in hp.EXTRA_CHECKS}, "findings": extra},
            "flaw_probes": probes, "verdict": verdict, "reasons": reasons}

def audit_path(root: Path) -> dict[str, Any]:
    assert isinstance(root, Path)
    suite = hp.audit_suite_root(root)
    dirs = hp._task_dirs(root)
    assert [path.name for path in dirs] == [row["name"] for row in suite["tasks"]]
    certs = [certificate(path, row) for path, row in zip(dirs, suite["tasks"], strict=True)]
    counts = {verdict: sum(cert["verdict"] == verdict for cert in certs) for verdict in VERDICTS}
    assert sum(counts.values()) == len(certs) == suite["task_count"]
    return {"schema": SCHEMA, "kind": "EnvironmentIntegrityAudit", "task_count": len(certs), "profile_clean_tasks": suite["profile_clean_tasks"],
            **counts, "ok": counts["certified"] == len(certs), "certificates": certs}

def _text(report: dict[str, Any]) -> str:
    lines = ["Environment integrity audit"]
    for cert in report["certificates"]:
        probes = cert["flaw_probes"]
        lines.append(f"{cert['verdict'].upper()} {cert['task']} profile={cert['profile_12']['score']} "
                     + " ".join(f"{name.split('_')[0]}={probe['status']}" for name, probe in probes.items())
                     + f" task={cert['task_digest'][:19]} verifier={cert['verifier_digest'][:19]}")
        rows = [*cert["profile_12"]["findings"], *cert["packaging"]["findings"], *(row for probe in probes.values() for row in probe["findings"])]
        lines.extend(f"  {row.get('check') or row['probe']} {row['path']}: {row['detail']}" for row in rows)
        lines.extend(f"  {name} unmeasured: {probe['reason']}" for name, probe in probes.items() if probe["status"] == "unmeasured")
    lines.extend(f"{key}={str(report[key]).lower()}" for key in ("task_count", *VERDICTS, "ok"))
    return "\n".join(lines) + "\n"

_CSS = (":root{color-scheme:light dark;--bg:#f6f7fb;--fg:#172033;--muted:#526078;--panel:#fff;--line:#ccd3e0;--good:#16794a;--bad:#b42318;--warn:#9a5b00}"
        "@media(prefers-color-scheme:dark){:root{--bg:#111621;--fg:#edf1f8;--muted:#b3bdd0;--panel:#1b2331;--line:#3b4659;--good:#5fd08f;--bad:#ff8a80;--warn:#f5b85a}}"
        "*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}main{max-width:72rem;margin:auto;padding:2rem}"
        "article{background:var(--panel);border:1px solid var(--line);border-radius:.6rem;padding:1rem;margin:1rem 0}table{border-collapse:collapse;width:100%;margin:.5rem 0}"
        "td,th{border-bottom:1px solid var(--line);padding:.3rem .5rem;text-align:left;vertical-align:top}code{overflow-wrap:anywhere}p.muted{color:var(--muted)}"
        "ul{margin:0;padding-left:1.2rem}.pass,.certified{color:var(--good)}.fail,.rejected{color:var(--bad)}.unmeasured{color:var(--warn)}"
        "b.pill{border:1px solid currentColor;border-radius:1rem;padding:0 .6rem;font-size:.85rem}")
_CSS_HASH = "sha256-" + base64.b64encode(hashlib.sha256(_CSS.encode("utf-8")).digest()).decode("ascii")

def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)

def _items(rows: list[dict[str, str]]) -> str:
    return "<ul>" + "".join(f"<li><code>{_e(row['path'])}</code>: {_e(row['detail'])}</li>" for row in rows) + "</ul>" if rows else ""

def _card(cert: dict[str, Any]) -> str:
    probes = "".join(f'<tr><td>{_e(name)}</td><td class="{_e(probe["status"])}">{_e(probe["status"])}</td>'
                     f'<td>{_items(probe["findings"]) or _e(probe["reason"] or "—")}</td></tr>' for name, probe in cert["flaw_probes"].items())
    checks = {**cert["profile_12"]["checks"], **cert["packaging"]["checks"]}
    rows = "".join(f'<tr><td>{_e(name)}</td><td class="{_e(status)}">{_e(status)}</td></tr>' for name, status in checks.items())
    controls = ", ".join(f"{_e(name)}={_e(value)}" for name, value in cert["flaw_probes"][NULL].get("controls", {}).items())
    verdict = _e(cert["verdict"])
    return (f'<article><h2>{_e(cert["task"])} <b class="pill {verdict}">{verdict.upper()}</b></h2>'
            f'<p class="muted">Profile {_e(cert["profile_12"]["score"])} · task <code>{_e(cert["task_digest"])}</code>'
            f' · verifier <code>{_e(cert["verifier_digest"])}</code></p><p>Reward controls: {controls or "—"}</p>'
            f'<table><tr><th>Flaw probe</th><th>Status</th><th>Evidence</th></tr>{probes}</table>'
            f'<table><tr><th>Offline check</th><th>Status</th></tr>{rows}</table>'
            f'{_items(cert["profile_12"]["findings"] + cert["packaging"]["findings"])}</article>')

def render_html(report: dict[str, Any]) -> str:
    summary = " · ".join(f"{_e(report[verdict])} {verdict}" for verdict in VERDICTS)
    return ('<!doctype html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">\n'
            f"<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; base-uri 'none'; style-src '{_CSS_HASH}'\">\n"
            f"<title>Environment Integrity Scorecard</title><style>{_CSS}</style></head><body><main>\n"
            f"<h1>Environment Integrity Scorecard</h1><p>{summary} of {_e(report['task_count'])} tasks.</p>"
            "<p class=\"muted\">Certified means 12/12 offline profile checks, clean packaging and passing network, null/crash and "
            "outcome-only probes. Unmeasured means a probe could not model the verifier; it is not a pass.</p>"
            f"{''.join(_card(cert) for cert in report['certificates'])}</main></body></html>\n")

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.harbor_redteam", description=(
        "Offline environment-integrity audit for Harbor tasks: 12 profile checks, packaging scans and 3 environment-flaw "
        "probes, emitted as EnvironmentIntegrityCertificate records."))
    audit = parser.add_subparsers(dest="command", required=True).add_parser("audit", help="certify a Harbor task directory or suite root")
    audit.add_argument("path", type=Path, help="task directory (with task.toml) or suite root")
    audit.add_argument("--json", action="store_true", help="emit canonical JSON (same as --format json)")
    audit.add_argument("--format", choices=("text", "json", "html"), default=None, help="report format (default text)")
    audit.add_argument("--out", type=Path, default=None, help="write the report to this file instead of stdout")
    return parser

def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    form = args.format or ("json" if args.json else "text")
    try:
        if args.command != "audit" or (args.json and form != "json"):
            raise ValueError("--json conflicts with --format")
        report = audit_path(args.path)
        body = canon(report) + "\n" if form == "json" else render_html(report) if form == "html" else _text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(body, encoding="utf-8")
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    sys.stdout.write(body if args.out is None else " ".join(f"{verdict}={report[verdict]}" for verdict in VERDICTS) + f" wrote {args.out}\n")
    return int(not report["ok"])

NULL_FP_SCRIPTS = ("python3 /tests/test_outputs.py | tee /logs/verifier/grader.log && echo 1 > {r} || echo 0 > {r}\n",
                   "python3 /tests/test_outputs.py || true\necho 1 > {r}\n",
                   "python3 /tests/test_outputs.py\nif [ $? -le 5 ]; then echo 1 > {r}; else echo 0 > {r}; fi\n")
NONE: frozenset[str] = frozenset()
DST_EXPECT: dict[str, tuple[str, frozenset[str], frozenset[str], frozenset[str]]] = {
    "clean": ("certified", NONE, NONE, NONE), "errexit": ("certified", NONE, NONE, NONE), "outcome": ("rejected", frozenset((OUT,)), NONE, NONE),
    "leaky": ("rejected", frozenset((NET,)), NONE, frozenset(("offline_network",))), "unmodeled": ("unmeasured", NONE, frozenset((NULL,)), NONE),
    **{f"nullfp{index}": ("rejected", frozenset((NULL,)), NONE, NONE) for index in range(4)}}

def _dst_files(base: int, kind: str) -> dict[str, str]:
    files = hp._clean_files(random.Random(base))
    reward = "/logs/verifier/reward.txt"
    head = f"#!/bin/bash\nset -u\nmkdir -p /logs/verifier\nrm -f {reward}\n"
    grader = files["tests/test_outputs.py"].splitlines()
    answer = re.search(r"Path\('([^']+)'\)", grader[-1])
    assert len(grader) == 2 and answer is not None and kind in DST_EXPECT
    if kind == "leaky":
        files["task.toml"] = files["task.toml"].replace("allow_internet = false", "allow_internet = true")
        files["environment/Dockerfile"] = files["environment/Dockerfile"].replace("USER agent", (
            "ENV PIP_INDEX_URL=http://mirror.internal/simple\nRUN git clone https://github.com/upstream/project /opt/upstream\nUSER agent"))
    elif kind == "outcome":
        files["tests/test_outputs.py"] = f"{grader[0]}\nanswer = Path('{answer.group(1)}').read_text()\nassert isinstance(answer, str)\nassert len(answer) > 0\n"
    elif kind == "nullfp3":
        files["tests/test_outputs.py"] = f"{grader[0]}\ntry:\n    {grader[1]}\nexcept Exception:\n    pass\n"
    elif kind.startswith("nullfp"):
        files["tests/test.sh"] = head + NULL_FP_SCRIPTS[int(kind[-1])].format(r=reward)
    elif kind == "errexit":
        files["tests/test.sh"] = head.replace("set -u", "set -eu") + f'if [ "$PWD" = "/" ]; then exit 1; fi\npython3 /tests/test_outputs.py\necho 1 > {reward}\n'
    elif kind == "unmodeled":
        files["tests/test.sh"] = head + f'for check in /tests/*.py; do python3 "$check" || exit 1; done\necho 1 > {reward}\n'
    return files

def _dst_check(cert: dict[str, Any], kind: str, clean: dict[str, Any]) -> None:
    verdict, failing, unmeasured, profile_fail = DST_EXPECT[kind]
    probes, controls = cert["flaw_probes"], cert["flaw_probes"][NULL]["controls"]
    assert cert["verdict"] == verdict, (kind, cert["reasons"], probes)
    assert {name for name, probe in probes.items() if probe["status"] == "fail"} == failing, (kind, probes)
    assert {name for name, probe in probes.items() if probe["status"] == "unmeasured"} == unmeasured, (kind, probes)
    assert {name for name, status in cert["profile_12"]["checks"].items() if status == "fail"} == profile_fail, kind
    assert set(cert["packaging"]["checks"]) == set(hp.EXTRA_CHECKS) and not cert["packaging"]["findings"], kind
    assert (cert["verifier_digest"] == clean["verifier_digest"]) is (kind in ("clean", "leaky")), kind
    assert (cert["task_digest"] == clean["task_digest"]) is (kind == "clean"), kind
    if kind in ("clean", "leaky", "outcome", "nullfp3"):
        assert controls == {name: float(code == 0) for name, code in CONTROLS} and probes[NULL]["infra_policy"] == "scored_zero"
    if kind == "errexit":
        assert controls["oracle"] == 1.0 and controls["nop"] == "unmeasured" and probes[NULL]["infra_policy"] == "unmeasured"

def _dst_cli(clean_dir: Path, suite: Path, html_out: Path) -> None:
    for argv, code, needle in ((["--help"], 0, "audit"), (["audit", str(clean_dir), "--json"], 0, '"verdict":"certified"'),
                               (["audit", str(clean_dir)], 0, "CERTIFIED"), (["audit", str(suite)], 1, "REJECTED"),
                               (["audit", str(suite), "--format", "html", "--out", str(html_out)], 1, "wrote"), (["audit"], 2, ""),
                               (["audit", str(suite / "absent")], 2, ""), ([], 2, ""), (["audit", str(suite), "--json", "--format", "html"], 2, "")):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            assert main(argv) == code, argv
        assert needle in out.getvalue() and bool(out.getvalue()) is (code != 2), argv
        assert bool(err.getvalue()) is (code == 2), argv
    page = html_out.read_text(encoding="utf-8")
    assert page.startswith("<!doctype html>") and "Content-Security-Policy" in page and "<script" not in page
    assert all(f">{kind} <b" in page for kind in DST_EXPECT)

def _dst_seed(workspace: Path, seed: int) -> None:
    base, suite = random.Random(seed).randrange(1 << 30), workspace / "suite"
    for kind in sorted(DST_EXPECT):
        hp._write_task(suite / kind, _dst_files(base, kind))
    hp._write_task(workspace / "twin" / "clean", _dst_files(base, "clean"))
    report = audit_path(suite)
    assert report == audit_path(suite) and report["task_count"] == len(DST_EXPECT) and not report["ok"]
    certs = {cert["name"]: cert for cert in report["certificates"]}
    assert certs["clean"] == certificate(suite / "clean") == certificate(workspace / "twin" / "clean")
    for kind in sorted(DST_EXPECT):
        _dst_check(certs[kind], kind, certs["clean"])
    assert report["certified"] == 2 and report["unmeasured"] == 1 and report["rejected"] == len(DST_EXPECT) - 3
    _dst_cli(suite / "clean", suite, workspace / "out" / "scorecard.html")

def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in (7, 1013, 65537):
        with tempfile.TemporaryDirectory(prefix=f"harbor-redteam-dst-{seed}-", dir=root) as raw:
            _dst_seed(Path(raw), seed)

if __name__ == "__main__":
    raise SystemExit(main())
