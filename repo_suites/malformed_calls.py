from __future__ import annotations

import argparse
import json
import math
import random
from collections.abc import Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import harbor_import, tool_usage, trace_audit
from .rt_common import canon

CLASSES = ("missing", "unknown", "wrong_type", "unparseable")
UNVALIDATED = "unvalidated"
MAX_FILES = 256
MAX_STREAMS = 256
MAX_BYTES = 64 << 20
MAX_NODES = 100_000
MAX_CALLS = 400_000
MAX_FIELDS = 4096
TYPES = ("object", "array", "string", "integer", "number", "boolean", "null")
UNSUPPORTED = ("$ref", "$dynamicRef", "anyOf", "oneOf", "allOf", "not", "if", "then", "else",
               "patternProperties", "dependentSchemas", "dependentRequired", "prefixItems", "contains",
               "unevaluatedProperties", "unevaluatedItems")
ABSENT = object()
Schemas = dict[str, dict[str, Any]]
Call = tuple[str, Any]
Step = tuple[int, str, list[Call], Schemas]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.malformed_calls",
        description="Audit recorded ATIF and native tool arguments against declared structural schemas.",
        epilog="Checks required fields, declared names and JSON types, including nested objects and arrays. "
               "Declared properties are closed unless additionalProperties permits extras. "
               "Rates exclude unvalidated calls; steps lost count distinct agent steps with malformed calls, "
               "not proven execution failures. Positions are 1-based agent-step ordinals.",
    )
    parser.add_argument("paths", nargs="+", type=Path, help="trajectory JSON, native stdout log, or run directories")
    parser.add_argument("--schema", type=Path, help="fallback tool definitions JSON (list or name-to-schema mapping)")
    parser.add_argument("--model", help="select this recorded model")
    parser.add_argument("--tool", help="select this tool")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 for malformed or unvalidated calls")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _bounded_list(value: Any, limit: int, label: str) -> list[Any]:
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f"expected at most {limit} {label}")
    return value


def _reject_constant(raw: str) -> Any:
    raise ValueError(f"invalid JSON constant: {raw}")


def _read_text(path: Path) -> str:
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError(f"input exceeds {MAX_BYTES} bytes: {path}")
    return raw.decode("utf-8")


def _read_json(path: Path) -> Any:
    return json.loads(_read_text(path), parse_constant=_reject_constant)


def _schema_types(schema: dict[str, Any]) -> tuple[str, ...]:
    raw = schema.get("type")
    if raw is None:
        return ("object",) if "properties" in schema or "required" in schema else ()
    types = (raw,) if isinstance(raw, str) else tuple(_bounded_list(raw, len(TYPES), "types"))
    if not types or any(not isinstance(kind, str) or kind not in TYPES for kind in types):
        raise ValueError("invalid schema type")
    return types


def _check_schema(root: Any) -> dict[str, Any]:
    queue = [root]
    for index in range(MAX_NODES):
        if index == len(queue):
            assert isinstance(root, dict)
            return root
        node = queue[index]
        if not isinstance(node, dict) or any(key in node for key in UNSUPPORTED):
            raise ValueError("unsupported structural argument schema")
        _schema_types(node)
        properties = node.get("properties", {})
        if not isinstance(properties, dict) or len(properties) > MAX_FIELDS:
            raise ValueError("invalid schema properties")
        required = _bounded_list(node.get("required", []), MAX_FIELDS, "required fields")
        if any(not isinstance(key, str) for key in required):
            raise ValueError("invalid required field")
        queue.extend(properties.values())
        if "items" in node:
            queue.append(node["items"])
        extra = node.get("additionalProperties", True)
        if not isinstance(extra, bool):
            queue.append(extra)
        if len(queue) > MAX_NODES:
            break
    raise ValueError("argument schema node limit exceeded")


def _definitions(raw: Any) -> Schemas:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        if len(raw) > MAX_FIELDS:
            raise ValueError("too many tool definitions")
        return {name: _check_schema(schema) for name, schema in raw.items()}
    result: Schemas = {}
    for item in _bounded_list(raw, MAX_FIELDS, "tool definitions"):
        definition = _mapping(item)
        definition = _mapping(definition.get("function")) or definition
        name = definition.get("name")
        if not isinstance(name, str) or not name or name in result:
            raise ValueError("missing or duplicate tool definition name")
        schema = definition.get("parameters", definition.get("input_schema", definition.get("inputSchema")))
        if schema is not None:
            result[name] = _check_schema(schema)
    return result


def _declared(agent: dict[str, Any], fallback: Schemas) -> Schemas:
    raw = agent.get("tool_definitions", agent.get("tools"))
    return {**fallback, **_definitions(raw)}


def _matches(value: Any, kind: str) -> bool:
    if kind == "integer":
        return type(value) is int or (type(value) is float and math.isfinite(value) and value.is_integer())
    if kind == "number":
        return type(value) is int or (type(value) is float and math.isfinite(value))
    expected = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
    assert kind in expected
    return type(value) is expected[kind]


def _object_children(value: dict[str, Any], schema: dict[str, Any], faults: set[str]) -> list[tuple[Any, Any]]:
    if len(value) > MAX_FIELDS:
        raise ValueError("argument object field limit exceeded")
    properties = schema.get("properties", {})
    if any(key not in value for key in schema.get("required", [])):
        faults.add("missing")
    extra = schema.get("additionalProperties", "properties" not in schema)
    children = []
    for name, argument in value.items():
        if name in properties:
            children.append((argument, properties[name]))
        elif extra is False:
            faults.add("unknown")
        elif isinstance(extra, dict):
            children.append((argument, extra))
    return children


def classify_arguments(arguments: Any, schema: dict[str, Any] | None) -> frozenset[str]:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            return frozenset(("unparseable",))
    if arguments is ABSENT:
        arguments = {}
    if not isinstance(arguments, dict):
        return frozenset(("wrong_type",))
    if schema is None:
        return frozenset((UNVALIDATED,))
    faults: set[str] = set()
    queue = [(arguments, schema)]
    for index in range(MAX_NODES):
        if index == len(queue):
            return frozenset(faults)
        value, node = queue[index]
        types = _schema_types(node)
        if types and not any(_matches(value, kind) for kind in types):
            faults.add("wrong_type")
        elif isinstance(value, dict):
            queue.extend(_object_children(value, node, faults))
        elif isinstance(value, list) and "items" in node:
            if len(value) > MAX_NODES - len(queue):
                break
            queue.extend((item, node["items"]) for item in value)
        if len(queue) > MAX_NODES:
            break
    raise ValueError("argument validation node limit exceeded")


def _call(raw: Any) -> Call:
    if not isinstance(raw, dict):
        return "(unnamed)", "{"
    function = _mapping(raw.get("function")) or raw
    name = function.get("function_name", function.get("name", function.get("toolName")))
    return str(name or "(unnamed)"), function.get("arguments", function.get("args", function.get("input", ABSENT)))


def _model(agent: dict[str, Any], default: str) -> str:
    return str(agent.get("model_name") or agent.get("model") or default)


def _atif_streams(root: dict[str, Any], fallback: Schemas, default: str) -> Iterator[Step]:
    queue = [root]
    for index in range(MAX_STREAMS):
        if index == len(queue):
            return
        traj = queue[index]
        agent = _mapping(traj.get("agent"))
        model = _model(agent, default)
        schemas = _declared(agent, fallback)
        position = 0
        for raw in _bounded_list(traj.get("steps"), trace_audit.MAX_STEPS, "trajectory steps"):
            if not isinstance(raw, dict):
                raise ValueError("invalid trajectory step")
            if raw.get("source") in ("user", "system"):
                continue
            position += 1
            calls = _bounded_list(raw.get("tool_calls") or [], MAX_FIELDS, "step calls")
            if calls:
                yield position, model, [_call(call) for call in calls], schemas
        subs = traj.get("subagent_trajectories") or []
        if isinstance(subs, dict):
            subs = list(subs.values())
        for sub in _bounded_list(subs, MAX_STREAMS, "subagent trajectories"):
            if not isinstance(sub, dict) or len(queue) == MAX_STREAMS:
                raise ValueError("invalid or excessive subagent trajectories")
            queue.append(sub)


def _native_message(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [part for part in _bounded_list(content, MAX_FIELDS, "message parts")
            if isinstance(part, dict) and part.get("type") in ("toolCall", "tool_use")]


def _native_stream(path: Path, schemas: Schemas, model: str) -> Iterator[Step]:
    position = 0
    calls: list[Call] = []
    seen: set[str] = set()
    for index, line in enumerate(StringIO(_read_text(path)), 1):
        if index > trace_audit.MAX_LOG_LINES:
            raise ValueError("native log line limit exceeded")
        if not line.strip().startswith("{"):
            continue
        event = _mapping(json.loads(line, parse_constant=_reject_constant))
        kind = event.get("type")
        message = _mapping(event.get("message"))
        if kind == "message_end" and message.get("role") == "assistant":
            if calls:
                yield position, model, calls, schemas
            position += 1
            model = _model(message, model)
            calls = []
            for part in _native_message(message):
                calls.append(_call(part))
                if part.get("id"):
                    seen.add(str(part["id"]))
        elif kind == "tool_execution_start":
            key = str(event.get("toolCallId") or "")
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            position = max(1, position)
            calls.append(_call(event))
            if len(calls) > MAX_FIELDS:
                raise ValueError("native step call limit exceeded")
        if len(seen) > MAX_CALLS:
            raise ValueError("native call ID limit exceeded")
    if calls:
        yield position, model, calls, schemas


def _discover(paths: Sequence[Path]) -> list[Path]:
    if not 0 < len(paths) <= MAX_FILES:
        raise ValueError("invalid number of input paths")
    found: set[Path] = set()
    for path in paths:
        if path.is_file():
            found.add(path.resolve())
        else:
            for run, kind in tool_usage.discover_runs((path,)):
                if kind == "harbor":
                    found.add((run / "agent" / "trajectory.json").resolve())
                else:
                    found.update(log.resolve() for log in run.glob("*.stdout.log") if log.is_file())
        if len(found) > MAX_FILES:
            raise ValueError("input file limit exceeded")
    if not found:
        raise ValueError("no recorded tool call sources found")
    return sorted(found)


def _steps(path: Path, fallback: Schemas) -> Iterator[Step]:
    if path.suffix == ".json":
        traj = _read_json(path)
        if not isinstance(traj, dict):
            raise ValueError(f"expected trajectory object: {path}")
        result_path = path.parent.parent / "result.json"
        result = _read_json(result_path) if path.parent.name == "agent" and result_path.is_file() else {}
        default = harbor_import._extract_model(_mapping(result), traj)
        yield from _atif_streams(traj, fallback, default)
    else:
        summary_path = path.parent / "summary.json"
        summary = _mapping(_read_json(summary_path)) if summary_path.is_file() else {}
        seat = path.name.removesuffix(".stdout.log").removesuffix(".pass2")
        model = str(_mapping(summary.get("seat_models")).get(seat) or "unknown")
        yield from _native_stream(path, _declared(summary, fallback), model)


def _bucket() -> dict[str, Any]:
    return {"calls": 0, "malformed_calls": 0, "unvalidated_calls": 0, "steps_lost": 0,
            "calls_by_class": dict.fromkeys(CLASSES, 0), "steps_lost_by_class": dict.fromkeys(CLASSES, 0)}


def _record(bucket: dict[str, Any], classes: frozenset[str]) -> None:
    bucket["calls"] += 1
    if UNVALIDATED in classes:
        bucket["unvalidated_calls"] += 1
    elif classes:
        bucket["malformed_calls"] += 1
        for kind in classes:
            bucket["calls_by_class"][kind] += 1


def _lost(bucket: dict[str, Any], classes: set[str]) -> None:
    bucket["steps_lost"] += int(bool(classes))
    for kind in classes:
        bucket["steps_lost_by_class"][kind] += 1


def _finish(bucket: dict[str, Any]) -> dict[str, Any]:
    measured = bucket["calls"] - bucket["unvalidated_calls"]
    assert 0 <= bucket["steps_lost"] <= bucket["malformed_calls"] <= measured
    for kind in CLASSES:
        assert 0 <= bucket["steps_lost_by_class"][kind] <= bucket["calls_by_class"][kind] <= bucket["malformed_calls"]
    return {**bucket, "validated_calls": measured,
            "malformed_call_rate": bucket["malformed_calls"] / measured if measured else None}


def _record_step(report: dict[str, Any], step: Step, model_filter: str | None, tool_filter: str | None) -> None:
    position, model, calls, schemas = step
    if model_filter is not None and model != model_filter:
        return
    affected: dict[tuple[str, str], set[str]] = {}
    for tool, arguments in calls:
        if tool_filter is not None and tool != tool_filter:
            continue
        classes = classify_arguments(arguments, schemas.get(tool))
        _record(report["overall"], classes)
        faults = set(classes).difference((UNVALIDATED,))
        for dimension, key in (("by_tool", tool), ("by_model", model), ("by_step_position", str(position))):
            rows = report[dimension]
            if key not in rows:
                rows[key] = _bucket()
            _record(rows[key], classes)
            if (dimension, key) not in affected:
                affected[dimension, key] = set()
            affected[dimension, key].update(faults)
        if report["overall"]["calls"] > MAX_CALLS:
            raise ValueError("total call limit exceeded")
    overall: set[str] = set()
    for (dimension, key), faults in affected.items():
        _lost(report[dimension][key], faults)
        overall.update(faults)
    _lost(report["overall"], overall)


def build_report(paths: Sequence[Path], schemas: Schemas | None = None, *,
                 model: str | None = None, tool: str | None = None) -> dict[str, Any]:
    files = _discover(paths)
    report: dict[str, Any] = {"overall": _bucket(), "by_tool": {}, "by_model": {}, "by_step_position": {}}
    fallback = schemas or {}
    for file in files:
        for step in _steps(file, fallback):
            _record_step(report, step, model, tool)
    report["overall"] = _finish(report["overall"])
    for dimension in ("by_tool", "by_model", "by_step_position"):
        rows = report[dimension]
        assert sum(row["calls"] for row in rows.values()) == report["overall"]["calls"]
        report[dimension] = {key: _finish(row) for key, row in sorted(rows.items())}
    overall = report["overall"]
    return {"schema_version": 1, "source_count": len(files), "ok": not (overall["malformed_calls"] or overall["unvalidated_calls"]), **report}


def _text_row(label: str, row: dict[str, Any]) -> str:
    rate = row["malformed_call_rate"]
    rate_text = "unmeasured" if rate is None else f"{rate:.2%}"
    classes = " ".join(f"{kind}={row['calls_by_class'][kind]}/{row['steps_lost_by_class'][kind]}" for kind in CLASSES)
    return (f"{label}: calls={row['calls']} unvalidated={row['unvalidated_calls']} malformed={row['malformed_calls']} "
            f"rate={rate_text} steps_lost={row['steps_lost']} {classes}")


def format_text(report: dict[str, Any]) -> str:
    lines = ["Malformed tool calls (class counts: calls / distinct affected steps)", _text_row("overall", report["overall"])]
    for dimension in ("by_tool", "by_model", "by_step_position"):
        lines.append(dimension)
        rows: dict[str, Any] = report[dimension]
        keys = sorted(rows, key=int) if dimension == "by_step_position" else sorted(rows)
        lines.extend(_text_row(key, rows[key]) for key in keys)
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        schemas = _definitions(_read_json(args.schema)) if args.schema is not None else {}
        report = build_report(args.paths, schemas, model=args.model, tool=args.tool)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        else:
            print(text, end="")
        return int(args.strict and not report["ok"])
    except (ValueError, OSError, RecursionError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _dst_schema() -> dict[str, Any]:
    return {"type": "object", "required": ["path"], "properties": {
        "path": {"type": "string"}, "limit": {"type": "integer"},
        "options": {"type": "object", "properties": {"tags": {"type": "array", "items": {"type": "string"}}}},
    }}


def _dst_trace(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    cases = [("read", {"path": "a"}, ()), ("read", '{}', ("missing",)),
             ("read", {"path": "a", "junk": 1}, ("unknown",)), ("read", {"path": True}, ("wrong_type",)),
             ("read", '{', ("unparseable",)), ("read", {"junk": 1, "limit": False}, ("missing", "unknown", "wrong_type")),
             ("read", {"path": "a", "options": {"tags": [1]}}, ("wrong_type",)), ("other", {}, (UNVALIDATED,))]
    rng.shuffle(cases)
    groups = (cases[:4], cases[4:])
    steps = [{"source": "user"}, {"source": "agent"}]
    for group in groups:
        steps.append({"source": "agent", "tool_calls": [{"function_name": name, "arguments": args} for name, args, _ in group]})
    trace = {"agent": {"model_name": "alpha", "tool_definitions": [{"name": "read", "parameters": _dst_schema()}]}, "steps": steps}
    path = root / "trajectory.json"
    path.write_text(canon(trace), encoding="utf-8")
    report = build_report([path])
    overall = report["overall"]
    assert overall["calls"] == 8 and overall["validated_calls"] == 7 and overall["malformed_calls"] == 6
    assert overall["unvalidated_calls"] == 1 and overall["malformed_call_rate"] == 6 / 7
    assert overall["steps_lost"] == 2 and report["by_model"]["alpha"] == overall
    for kind in CLASSES:
        assert overall["calls_by_class"][kind] == sum(kind in faults for _, _, faults in cases)
        assert overall["steps_lost_by_class"][kind] == sum(any(kind in faults for _, _, faults in group) for group in groups)
    assert set(report["by_step_position"]) == {"2", "3"}
    assert report["by_tool"]["other"]["malformed_call_rate"] is None
    assert build_report([path, path]) == report


def _dst_models(root: Path) -> None:
    trial = root / "job" / "trial"
    agent_dir = trial / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    call = {"source": "agent", "tool_calls": [{"function_name": "read", "arguments": {"path": "a"}}]}
    changed = {"type": "object", "properties": {"path": {"type": "integer"}}, "required": ["path"]}
    sub = {"agent": {"model_name": "beta", "tools": [{"type": "function", "function": {
        "name": "read", "parameters": changed}}]}, "steps": [call]}
    traj = {"agent": {"tool_definitions": [{"name": "read", "input_schema": _dst_schema()}]},
            "steps": [call], "subagent_trajectories": {"worker": sub}}
    (agent_dir / "trajectory.json").write_text(canon(traj), encoding="utf-8")
    (trial / "result.json").write_text(canon({"agent_info": {"model_info": {"name": "alpha"}}}), encoding="utf-8")
    report = build_report([trial.parent, trial])
    assert report["source_count"] == 1 and report["overall"]["calls"] == 2
    assert report["overall"]["malformed_call_rate"] == 0.5
    assert report["by_model"]["alpha"]["malformed_call_rate"] == 0
    assert report["by_model"]["beta"]["malformed_call_rate"] == 1
    assert report["by_tool"]["read"] == report["overall"] == report["by_step_position"]["1"]
    filtered = build_report([trial], model="alpha")
    assert filtered["ok"] and filtered["overall"]["calls"] == 1


def _capture(argv: list[str]) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_cli(root: Path) -> None:
    schema = root / "schema.json"
    schema.write_text(canon({"read": _dst_schema()}), encoding="utf-8")
    log = root / "seat.stdout.log"
    events = [{"type": "message_end", "message": {"role": "assistant", "model": "beta", "content": [
        {"type": "toolCall", "id": "c1", "name": "read", "arguments": {"path": "a"}}]}},
        {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "read", "args": {"path": "a"}}]
    log.write_text("\n".join(map(canon, events)) + "\n", encoding="utf-8")
    args = [str(log), "--schema", str(schema), "--model", "beta", "--tool", "read", "--json"]
    code, text, err = _capture([*args, "--strict"])
    report = json.loads(text)
    assert code == 0 and not err and report["ok"] and report["overall"]["calls"] == 1
    assert report["overall"]["malformed_call_rate"] == 0 and report["overall"]["steps_lost"] == 0
    code, text, _ = _capture([str(root / "trajectory.json"), "--json", "--strict"])
    assert code == 1 and not json.loads(text)["ok"]
    code, text, _ = _capture([str(root / "trajectory.json")])
    assert code == 0 and "steps_lost=2" in text
    target = root / "out" / "report.json"
    code, text, err = _capture([*args, "--out", str(target)])
    assert code == 0 and not text and not err and target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, text, _ = _capture(["--help"])
    assert code == 0 and "--schema" in text and "--strict" in text
    assert _capture([str(root / "missing")])[0] == 2
    assert _capture([str(log), "--strict"])[0] == 1


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in range(16):
        _dst_trace(root, seed)
    _dst_models(root)
    schema = _dst_schema()
    assert classify_arguments({"path": "a", "limit": 1.0}, schema) == frozenset()
    assert classify_arguments({"path": "a", "limit": True}, schema) == {"wrong_type"}
    assert classify_arguments("[1]", schema) == {"wrong_type"}
    assert classify_arguments("{\"path\": NaN}", schema) == {"unparseable"}
    assert classify_arguments(ABSENT, schema) == {"missing"}
    assert classify_arguments({"path": "a", "extra": 1}, {**schema, "additionalProperties": True}) == frozenset()
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
