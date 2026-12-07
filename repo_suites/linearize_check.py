from __future__ import annotations

import argparse
import itertools
import json
import random
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
MODELS = ("register", "kv")
FUNCTIONS = {"register": ("read", "write", "cas"), "kv": ("get", "put", "delete", "cas")}
READS = frozenset(("read", "get"))
OBSERVING = frozenset(("read", "get", "cas"))
WRITING = frozenset(("write", "put", "delete", "cas"))
VALUED = frozenset(("write", "put", "cas"))
FAULTS = ("none", "crash", "phantom", "stale", "lost")
MAX_OPS = 128
MAX_HISTORY_BYTES = 4 << 20
DEFAULT_MAX_STEPS = 200_000
MAX_STEPS_LIMIT = 10_000_000
DEFAULT_MAX_SHRINK = 512
MAX_SHRINK_LIMIT = 100_000
BRUTE_FORCE_MAX_OPS = 6
Scalar = str | int | None
State = str | int | None | tuple[tuple[str, str | int | None], ...]
Node = tuple[int, State]


@dataclass(frozen=True)
class Op:
    op_id: str
    process: str
    f: str
    key: str | None
    value: Scalar
    expected: Scalar
    output: Scalar | bool
    call: int
    ret: int | None


@dataclass(frozen=True)
class History:
    model: str
    init: State
    ops: tuple[Op, ...]


@dataclass(frozen=True)
class SearchResult:
    verdict: str
    steps: int
    order: tuple[int, ...]


def _bounded(low: int, high: int) -> Callable[[str], int]:
    assert 0 <= low <= high

    def parse(raw: str) -> int:
        value = int(raw)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.linearize_check",
        description="Check a recorded operation history for linearizability against a sequential model.",
    )
    parser.add_argument("history", type=Path)
    parser.add_argument("--model", choices=MODELS)
    parser.add_argument("--max-steps", type=_bounded(1, MAX_STEPS_LIMIT), default=DEFAULT_MAX_STEPS)
    parser.add_argument("--max-shrink-checks", type=_bounded(0, MAX_SHRINK_LIMIT), default=DEFAULT_MAX_SHRINK)
    for flag in ("--no-shrink", "--strict", "--json"):
        parser.add_argument(flag, action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _scalar(raw: Any, label: str) -> Scalar:
    if raw is None or type(raw) is str or type(raw) is int:
        return raw
    raise ValueError(f"{label} must be a string, integer, or null")


def _output(raw: Mapping[str, Any], f: str, pending: bool, op_id: str) -> Scalar | bool:
    if pending or f not in OBSERVING:
        return None
    if "output" not in raw:
        raise ValueError(f"op {op_id}: completed {f} needs an output")
    if f == "cas" and type(raw["output"]) is not bool:
        raise ValueError(f"op {op_id}: cas output must be a boolean")
    return raw["output"] if f == "cas" else _scalar(raw["output"], f"op {op_id}: output")


def _parse_op(raw: Any, model: str, position: int) -> Op:
    if not isinstance(raw, dict):
        raise ValueError(f"op {position} must be an object")
    op_id, process, f = raw.get("id"), raw.get("process"), raw.get("f")
    if not isinstance(op_id, str) or not op_id or not isinstance(process, str) or not process:
        raise ValueError(f"op {position} needs a nonempty string id and process")
    if f not in FUNCTIONS[model]:
        raise ValueError(f"op {op_id}: f must be one of {', '.join(FUNCTIONS[model])}")
    call, ret = raw.get("call"), raw.get("return")
    if type(call) is not int or call < 0:
        raise ValueError(f"op {op_id}: call must be a nonnegative integer")
    if ret is not None and (type(ret) is not int or ret < call):
        raise ValueError(f"op {op_id}: return must be null or an integer >= call")
    key = raw.get("key")
    if (model == "kv") != isinstance(key, str):
        raise ValueError(f"op {op_id}: key must be a string exactly for kv ops")
    value = _scalar(raw.get("value"), f"op {op_id}: value") if f in VALUED else None
    expected = _scalar(raw.get("expected"), f"op {op_id}: expected") if f == "cas" else None
    output = _output(raw, f, ret is None, op_id)
    return Op(op_id, process, f, key, value, expected, output, call, ret)


def _parse_init(raw: Any, model: str) -> State:
    if model == "register":
        return _scalar(raw, "init")
    if raw is None:
        return ()
    if not isinstance(raw, dict) or not all(isinstance(key, str) for key in raw):
        raise ValueError("kv init must be an object with string keys")
    return tuple(sorted((key, _scalar(value, f"init {key}")) for key, value in raw.items()))


def parse_history(doc: Any, model_override: str | None) -> History:
    if not isinstance(doc, dict) or not isinstance(doc.get("ops"), list):
        raise ValueError("history must be an object with an ops list")
    model = model_override or doc.get("model", "register")
    if model not in MODELS:
        raise ValueError(f"model must be one of {', '.join(MODELS)}")
    raw_ops = doc["ops"]
    if len(raw_ops) > MAX_OPS:
        raise ValueError(f"history has {len(raw_ops)} ops; limit is {MAX_OPS}")
    ops = tuple(_parse_op(raw, model, position) for position, raw in enumerate(raw_ops))
    if len({op.op_id for op in ops}) != len(ops):
        raise ValueError("op ids must be unique")
    return History(model, _parse_init(doc.get("init"), model), ops)


def load_history(path: Path, model_override: str | None) -> History:
    assert isinstance(path, Path)
    if path.stat().st_size > MAX_HISTORY_BYTES:
        raise ValueError(f"{path}: history exceeds {MAX_HISTORY_BYTES} bytes")
    return parse_history(json.loads(path.read_bytes().decode("utf-8")), model_override)


def _table(state: State) -> dict[str, Scalar]:
    assert isinstance(state, tuple)
    return dict(state)


def _observe(model: str, state: State, op: Op) -> Scalar | bool:
    assert op.f in OBSERVING
    if model == "register":
        assert not isinstance(state, tuple)
        current = state
    else:
        assert op.key is not None
        current = _table(state).get(op.key)
    if op.f == "cas":
        return current == op.expected
    return current


def _transition(model: str, state: State, op: Op) -> State:
    if model == "register":
        assert not isinstance(state, tuple)
        if op.f == "write" or (op.f == "cas" and state == op.expected):
            return op.value
        return state
    assert op.key is not None
    table = _table(state)
    if op.f == "delete":
        table.pop(op.key, None)
    elif op.f == "put" or (op.f == "cas" and table.get(op.key) == op.expected):
        table[op.key] = op.value
    else:
        return state
    return tuple(sorted(table.items()))


def _apply(model: str, state: State, op: Op) -> tuple[bool, State]:
    if op.ret is not None and op.f in OBSERVING and _observe(model, state, op) != op.output:
        return False, state
    return True, _transition(model, state, op)


def _candidates(ops: Sequence[Op], mask: int) -> list[int]:
    bound = min((op.ret for i, op in enumerate(ops) if not mask >> i & 1 and op.ret is not None), default=None)
    result: list[int] = []
    for index, op in enumerate(ops):
        if mask >> index & 1 or (op.ret is None and op.f in READS):
            continue
        if bound is None or op.call <= bound:
            result.append(index)
    return result


def _trace(parents: Mapping[Node, tuple[Node, int] | None], node: Node, limit: int) -> tuple[int, ...]:
    order: list[int] = []
    cursor = parents[node]
    for _ in range(limit + 1):
        if cursor is None:
            return tuple(reversed(order))
        previous, index = cursor
        order.append(index)
        cursor = parents[previous]
    raise AssertionError("trace exceeds op count")


def search(model: str, init: State, ops: tuple[Op, ...], max_steps: int) -> SearchResult:
    assert model in MODELS and len(ops) <= MAX_OPS and 1 <= max_steps <= MAX_STEPS_LIMIT
    goal = sum(1 << index for index, op in enumerate(ops) if op.ret is not None)
    root: Node = (0, init)
    parents: dict[Node, tuple[Node, int] | None] = {root: None}
    stack = [root]
    best, best_done, steps = root, -1, 0
    while stack and steps < max_steps:
        steps += 1
        node = stack.pop()
        mask, state = node
        if mask & goal == goal:
            return SearchResult("ok", steps, _trace(parents, node, len(ops)))
        done = (mask & goal).bit_count()
        if done > best_done:
            best, best_done = node, done
        for index in reversed(_candidates(ops, mask)):
            accepted, after = _apply(model, state, ops[index])
            child: Node = (mask | 1 << index, after)
            if accepted and child not in parents:
                parents[child] = (node, index)
                stack.append(child)
    assert len(parents) <= 1 + steps * max(len(ops), 1)
    verdict = "unknown" if stack else "violation"
    return SearchResult(verdict, steps, _trace(parents, best, len(ops)))


def _shrink_pass(
    model: str, init: State, ops: tuple[Op, ...], limits: tuple[int, int], checks: int
) -> tuple[tuple[Op, ...], int, bool]:
    max_steps, max_checks = limits
    current, index = ops, 0
    for _ in range(2 * len(ops) + 1):
        if index >= len(current):
            return current, checks, True
        if checks >= max_checks:
            return current, checks, False
        candidate = current[:index] + current[index + 1 :]
        checks += 1
        if search(model, init, candidate, max_steps).verdict == "violation":
            current = candidate
        else:
            index += 1
    raise AssertionError("shrink pass bound exceeded")


def shrink(
    model: str, init: State, ops: tuple[Op, ...], max_steps: int, max_checks: int
) -> tuple[tuple[Op, ...], int, bool]:
    assert 0 <= max_checks <= MAX_SHRINK_LIMIT
    current, checks = ops, 0
    for _ in range(len(ops) + 1):
        smaller, checks, complete = _shrink_pass(model, init, current, (max_steps, max_checks), checks)
        if not complete:
            return smaller, checks, False
        if len(smaller) == len(current):
            return smaller, checks, True
        current = smaller
    raise AssertionError("shrink bound exceeded")


def _op_json(op: Op) -> dict[str, Any]:
    row: dict[str, Any] = {"id": op.op_id, "process": op.process, "f": op.f, "call": op.call, "return": op.ret}
    fields = (
        ("key", op.key, op.key is not None), ("value", op.value, op.f in VALUED),
        ("expected", op.expected, op.f == "cas"), ("output", op.output, op.ret is not None and op.f in OBSERVING),
    )
    row.update((name, value) for name, value, present in fields if present)
    return row


def history_json(history: History) -> dict[str, Any]:
    init = history.init if history.model == "register" else dict(_table(history.init))
    return {"model": history.model, "init": init, "ops": [_op_json(op) for op in history.ops]}


def check_history(history: History, max_steps: int, max_shrink: int, shrink_enabled: bool) -> dict[str, Any]:
    result = search(history.model, history.init, history.ops, max_steps)
    ids = [history.ops[index].op_id for index in result.order]
    completed = sum(1 for op in history.ops if op.ret is not None)
    report: dict[str, Any] = {
        "schema": SCHEMA, "model": history.model, "ops": len(history.ops), "completed": completed,
        "pending": len(history.ops) - completed, "verdict": result.verdict, "steps": result.steps,
        "max_steps": max_steps, "linearization": ids if result.verdict == "ok" else None,
        "longest_prefix": None if result.verdict == "ok" else ids, "counterexample": None,
        "counterexample_ops": 0, "minimal": False, "shrink_checks": 0,
    }
    if result.verdict != "violation":
        return report
    ops, checks, minimal = history.ops, 0, False
    if shrink_enabled:
        ops, checks, minimal = shrink(history.model, history.init, history.ops, max_steps, max_shrink)
    report.update(
        counterexample=history_json(History(history.model, history.init, ops)),
        counterexample_ops=len(ops), minimal=minimal, shrink_checks=checks,
    )
    return report


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"linearize-check model={report['model']} verdict={report['verdict']} ops={report['ops']}"
             f" completed={report['completed']} pending={report['pending']} steps={report['steps']}/{report['max_steps']}"]
    if report["linearization"] is not None:
        lines.append("linearization: " + (" ".join(report["linearization"]) or "-"))
    if report["longest_prefix"] is not None:
        lines.append("longest prefix: " + (" ".join(report["longest_prefix"]) or "-"))
    counterexample = report["counterexample"]
    if counterexample is not None:
        lines.append(f"counterexample: ops={report['counterexample_ops']} minimal={str(report['minimal']).lower()}"
                     f" shrink_checks={report['shrink_checks']} init={canon(counterexample['init'])}")
        lines.extend("  " + canon(row) for row in counterexample["ops"])
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and report["verdict"] != "ok")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        history = load_history(args.history, args.model)
        report = check_history(history, args.max_steps, args.max_shrink_checks, not args.no_shrink)
        return _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _sim_request(rng: random.Random, model: str) -> dict[str, Any]:
    functions = FUNCTIONS[model]
    f = functions[rng.randrange(len(functions))]
    request: dict[str, Any] = {"f": f}
    if model == "kv":
        request["key"] = ("a", "b")[rng.randrange(2)]
    if f in VALUED:
        request["value"] = rng.randint(0, 2)
    if f == "cas":
        request["expected"] = (None, 0, 1, 2)[rng.randrange(4)]
    return request


def _sim_events(rng: random.Random, model: str, processes: int, per_process: int) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for process in range(processes):
        clock = rng.randint(0, 3)
        for step in range(per_process):
            call = clock + rng.randint(0, 2)
            lin = call + rng.randint(0, 2)
            ret = lin + rng.randint(0, 2)
            row = {"id": f"p{process}-{step}", "process": f"p{process}", "call": call, "return": ret, "lin": lin}
            events.append({**row, **_sim_request(rng, model)})
            clock = ret + 1
    return events


def _inject(rng: random.Random, events: list[dict[str, Any]], fault: str) -> bool:
    if fault == "crash" and events:
        events[rng.randrange(len(events))]["return"] = None
        return True
    readers = [event for event in events if event["f"] in READS]
    if fault not in ("phantom", "stale") or not readers:
        return False
    target = readers[rng.randrange(len(readers))]
    target["output"] = "phantom" if fault == "phantom" else (None, 0, 1, 2)[rng.randrange(4)]
    return True


def simulate(seed: int, model: str, processes: int, per_process: int, fault: str) -> tuple[dict[str, Any], bool]:
    assert model in MODELS and fault in FAULTS
    assert 1 <= processes <= 8 and 0 <= per_process <= 16
    rng = random.Random(seed)
    events = _sim_events(rng, model, processes, per_process)
    writers = [event["id"] for event in events if event["f"] in WRITING]
    lost = writers[rng.randrange(len(writers))] if fault == "lost" and writers else None
    state: State = None if model == "register" else ()
    for event in sorted(events, key=lambda row: (row["lin"], row["id"])):
        op = Op(event["id"], event["process"], event["f"], event.get("key"), event.get("value"),
                event.get("expected"), None, event["call"], event["return"])
        if op.f in OBSERVING:
            event["output"] = _observe(model, state, op)
        if op.op_id != lost:
            state = _transition(model, state, op)
    injected = _inject(rng, events, fault) or lost is not None
    ops = [{key: value for key, value in event.items() if key != "lin"} for event in events]
    return {"model": model, "init": None if model == "register" else {}, "ops": ops}, injected


def _valid_order(model: str, init: State, ops: Sequence[Op], order: Sequence[int]) -> bool:
    for later, index in enumerate(order):
        ret = ops[index].ret
        if ret is not None and any(ret < ops[earlier].call for earlier in order[:later]):
            return False
    state = init
    for index in order:
        accepted, state = _apply(model, state, ops[index])
        if not accepted:
            return False
    return True


def _brute_force(model: str, init: State, ops: tuple[Op, ...]) -> bool:
    assert len(ops) <= BRUTE_FORCE_MAX_OPS
    completed = tuple(index for index, op in enumerate(ops) if op.ret is not None)
    pending = tuple(index for index, op in enumerate(ops) if op.ret is None)
    for subset in range(1 << len(pending)):
        chosen = completed + tuple(index for bit, index in enumerate(pending) if subset >> bit & 1)
        if any(_valid_order(model, init, ops, order) for order in itertools.permutations(chosen)):
            return True
    return False


def _complete_order(history: History, order: Sequence[int]) -> bool:
    completed = {index for index, op in enumerate(history.ops) if op.ret is not None}
    return completed <= set(order) and _valid_order(history.model, history.init, history.ops, order)


def _dst_small(seed: int) -> None:
    model, fault = MODELS[seed % 2], FAULTS[seed // 2 % len(FAULTS)]
    doc, injected = simulate(seed, model, 2 + seed % 2, 1 + seed // 10 % 2, fault)
    history = parse_history(doc, None)
    result = search(history.model, history.init, history.ops, DEFAULT_MAX_STEPS)
    expected = _brute_force(history.model, history.init, history.ops)
    assert result.verdict == ("ok" if expected else "violation"), seed
    assert expected or fault not in ("none", "crash"), seed
    assert not (fault == "phantom" and injected and expected), seed
    if expected:
        assert _complete_order(history, result.order), seed
        return
    ops, _, minimal = shrink(history.model, history.init, history.ops, DEFAULT_MAX_STEPS, DEFAULT_MAX_SHRINK)
    assert minimal and not _brute_force(history.model, history.init, ops), seed
    for index in range(len(ops)):
        assert _brute_force(history.model, history.init, ops[:index] + ops[index + 1 :]), seed
    positions = [history.ops.index(op) for op in ops]
    assert positions == sorted(positions), seed


def _dst_large(seed: int) -> None:
    model, fault = MODELS[seed % 2], FAULTS[seed % len(FAULTS)]
    doc, injected = simulate(seed, model, 3, 5, fault)
    history = parse_history(doc, None)
    assert parse_history(history_json(history), None) == history
    report = check_history(history, DEFAULT_MAX_STEPS, DEFAULT_MAX_SHRINK, True)
    assert canon(report) == canon(check_history(parse_history(doc, None), DEFAULT_MAX_STEPS, DEFAULT_MAX_SHRINK, True))
    assert report["verdict"] != "unknown" and report["ops"] == 15, seed
    if report["verdict"] == "ok":
        index_of = {op.op_id: index for index, op in enumerate(history.ops)}
        assert _complete_order(history, [index_of[op_id] for op_id in report["linearization"]]), seed
        assert not (fault == "phantom" and injected), seed
        return
    assert fault not in ("none", "crash") and report["minimal"], seed
    counterexample = parse_history(report["counterexample"], None)
    assert len(counterexample.ops) == report["counterexample_ops"] <= len(history.ops)
    assert search(model, counterexample.init, counterexample.ops, DEFAULT_MAX_STEPS).verdict == "violation"
    for index in range(len(counterexample.ops)):
        smaller = counterexample.ops[:index] + counterexample.ops[index + 1 :]
        assert search(model, counterexample.init, smaller, DEFAULT_MAX_STEPS).verdict == "ok", seed
    assert len(counterexample.ops) == 1 or all(op.output != "phantom" for op in counterexample.ops), seed


def _row(op_id: str, process: str, f: str, span: tuple[int, int | None], **fields: Any) -> dict[str, Any]:
    return {"id": op_id, "process": process, "f": f, "call": span[0], "return": span[1], **fields}


REGRESSIONS: tuple[tuple[str, dict[str, Any], str, int], ...] = (
    ("stale-read", {"ops": [_row("w1", "p1", "write", (0, 1), value=1), _row("r1", "p2", "read", (2, 3), output=None)]},
     "violation", 2),
    ("new-old-inversion", {"ops": [_row("w1", "p1", "write", (0, 10), value=1),
                                   _row("r1", "p2", "read", (1, 2), output=1),
                                   _row("r2", "p3", "read", (3, 4), output=None)]}, "violation", 1),
    ("concurrent-ok", {"ops": [_row("w1", "p1", "write", (0, 10), value=1),
                               _row("r1", "p2", "read", (1, 2), output=None),
                               _row("r2", "p2", "read", (3, 4), output=1)]}, "ok", 0),
    ("double-cas", {"init": 0, "ops": [_row("c1", "p1", "cas", (0, 1), expected=0, value=1, output=True),
                                       _row("c2", "p2", "cas", (2, 3), expected=0, value=2, output=True)]}, "violation", 2),
    ("pending-write-ok", {"ops": [_row("w1", "p1", "write", (0, None), value=1),
                                  _row("r1", "p2", "read", (5, 6), output=1)]}, "ok", 0),
    ("kv-cross-key", {"model": "kv", "ops": [_row("w1", "p1", "put", (0, 1), key="a", value=1),
                                             _row("r1", "p2", "get", (2, 3), key="b", output=1)]}, "violation", 1),
    ("kv-delete-stale", {"model": "kv", "init": {"a": 1},
                         "ops": [_row("d1", "p1", "delete", (0, 1), key="a"),
                                 _row("r1", "p2", "get", (2, 3), key="a", output=1)]}, "violation", 2),
    ("empty", {"ops": []}, "ok", 0),
)


def _dst_regressions() -> None:
    for name, doc, verdict, size in REGRESSIONS:
        history = parse_history(doc, None)
        report = check_history(history, DEFAULT_MAX_STEPS, DEFAULT_MAX_SHRINK, True)
        assert report["verdict"] == verdict and report["counterexample_ops"] == size, name
        assert report["minimal"] == (verdict == "violation"), name
    budget = check_history(parse_history(REGRESSIONS[0][1], None), 1, DEFAULT_MAX_SHRINK, True)
    assert budget["verdict"] == "unknown" and budget["steps"] == 1 and budget["counterexample"] is None
    starved = check_history(parse_history(REGRESSIONS[1][1], None), DEFAULT_MAX_STEPS, 1, True)
    assert starved["verdict"] == "violation" and starved["shrink_checks"] == 1 and not starved["minimal"]
    broken: list[Any] = [{"ops": [row]} for row in (
        _row("a", "p", "read", (4, 3), output=1), _row("a", "p", "write", (0, 1), value=True),
        _row("a", "p", "put", (0, 1), value=1), _row("a", "p", "cas", (0, 1), expected=0, value=1, output=1),
        _row("a", "p", "read", (0, 1)))]
    broken += [
        {"ops": [_row("a", "p", "read", (0, 1), output=1)] * 2}, {"model": "kv", "init": [], "ops": []},
        {"model": "kv", "ops": [_row("a", "p", "get", (0, 1), output=1)]}, {"model": "queue", "ops": []}, [],
        {"ops": [_row(f"o{n}", "p", "read", (n, None)) for n in range(MAX_OPS + 1)]},
    ]
    for doc in broken:
        try:
            parse_history(doc, None)
        except ValueError:
            continue
        raise AssertionError(f"accepted malformed history {canon(doc)}")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path) -> None:
    bad, good, broken = root / "bad.json", root / "good.json", root / "broken.json"
    bad.write_text(canon(REGRESSIONS[0][1]) + "\n", encoding="utf-8")
    good.write_text(canon(simulate(7, "register", 2, 3, "none")[0]) + "\n", encoding="utf-8")
    broken.write_text("{", encoding="utf-8")
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--max-steps" in output and errors == ""
    code, output, errors = _capture(lambda: main((str(good), "--json", "--strict")))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    assert json.loads(output)["verdict"] == "ok"
    code, output, errors = _capture(lambda: main((str(bad), "--json", "--strict")))
    assert code == 1 and errors == "" and json.loads(output)["counterexample_ops"] == 2
    code, output, errors = _capture(lambda: main((str(bad),)))
    assert code == 0 and errors == "" and "counterexample: ops=2 minimal=true" in output
    code, output, errors = _capture(lambda: main((str(bad), "--max-steps", "1", "--strict")))
    assert code == 1 and "verdict=unknown" in output
    target = root / "nested" / "report.json"
    code, output, errors = _capture(lambda: main((str(bad), "--json", "--no-shrink", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["shrink_checks"] == 0 and not written["minimal"] and written["counterexample_ops"] == 2
    usage = (
        (), (str(root / "missing.json"),), (str(broken),), (str(good), "--max-steps", "0"),
        (str(good), "--max-shrink-checks", "x"), (str(good), "--model", "queue"), (str(good), "--model", "kv"),
    )
    for argv in usage:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args((str(good),))
    assert args.max_steps == DEFAULT_MAX_STEPS and args.max_shrink_checks == DEFAULT_MAX_SHRINK
    assert args.model is None and args.out is None and not (args.strict or args.json or args.no_shrink)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in range(160):
        _dst_small(seed)
    for seed in range(30):
        _dst_large(seed)
    _dst_regressions()
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
