from __future__ import annotations

import argparse
import json
import random
from collections.abc import Iterator, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from itertools import islice
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
MAX_FILES = 256
MAX_CALLS = 200_000
MAX_LINES = 200_000
MAX_FILE_BYTES = 64 << 20
MAX_LINE_BYTES = 4 << 20
MAX_NAME_CHARS = 512
EFFORTS = frozenset({"off", "minimal", "low", "medium", "high", "xhigh", "max", "auto"})


@dataclass(frozen=True)
class Call:
    run: str
    seat: str
    call_id: str
    requested_model: str | None
    served_model: str | None
    fallback: bool
    source: str
    line: int


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.model_substitution",
        description="Audit per-call model identity; never infer served IDs from run configuration.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--events", type=Path, help=(
        "JSONL file or directory of files; each row is a call with run, seat, call_id, "
        "requested_model, served_model, optional fallback boolean. Read in filename then line order."
    ))
    source.add_argument("--run-dir", type=Path, help="native repo_suites run with summary.json and stdout logs")
    parser.add_argument("--strict", action="store_true", help="exit 1 on confounded or unmeasured runs")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write report to this file instead of stdout")
    return parser


def _name(value: Any, field: str) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_NAME_CHARS or any(
        char.isspace() or not char.isprintable() for char in value
    ):
        raise ValueError(f"{field} must be a nonempty identifier of at most {MAX_NAME_CHARS} characters")
    return value


def _model(value: Any, field: str) -> str | None:
    if value is None or value == "" or value == "unknown":
        return None
    return _name(value, field)


def _object(raw: bytes, location: str) -> dict[str, Any]:
    try:
        row = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{location}: invalid JSON") from exc
    if not isinstance(row, dict):
        raise ValueError(f"{location}: expected a JSON object")
    return row


def _rows(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    total = 0
    with path.open("rb") as handle:
        for line in range(1, MAX_LINES + 2):
            raw = handle.readline(MAX_LINE_BYTES + 1)
            if not raw:
                return
            total += len(raw)
            if line > MAX_LINES or total > MAX_FILE_BYTES or len(raw) > MAX_LINE_BYTES:
                raise ValueError(f"{path}:{line}: input exceeds audit limits")
            if raw.strip():
                yield line, _object(raw, f"{path}:{line}")
    raise AssertionError("unreachable")


def _event_files(path: Path) -> list[Path]:
    if path.is_file() and not path.is_symlink():
        return [path]
    if not path.is_dir() or path.is_symlink():
        raise ValueError(f"expected a JSONL file or directory: {path}")
    files = sorted(islice(path.glob("*.jsonl"), MAX_FILES + 1))
    if not 0 < len(files) <= MAX_FILES or any(not p.is_file() or p.is_symlink() for p in files):
        raise ValueError(f"expected 1 to {MAX_FILES} regular JSONL files: {path}")
    return files


def _call(row: Mapping[str, Any], path: Path, line: int) -> Call:
    try:
        fallback = row.get("fallback", False)
        if type(fallback) is not bool:
            raise ValueError("fallback must be a boolean")
        return Call(
            _name(row.get("run", path.stem), "run"),
            _name(row.get("seat", "main"), "seat"),
            _name(row.get("call_id", f"line:{line}"), "call_id"),
            _model(row.get("requested_model"), "requested_model"),
            _model(row.get("served_model"), "served_model"),
            fallback, str(path), line,
        )
    except ValueError as exc:
        raise ValueError(f"{path}:{line}: {exc}") from exc


def _load_events(files: Sequence[Path]) -> Iterator[Call]:
    assert 0 < len(files) <= MAX_FILES
    for path in files:
        for line, row in _rows(path):
            yield _call(row, path, line)


def _summary(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError(f"expected a regular summary file: {path}")
    with path.open("rb") as handle:
        raw = handle.read(MAX_LINE_BYTES + 1)
    if len(raw) > MAX_LINE_BYTES:
        raise ValueError(f"{path}: summary exceeds audit limits")
    return _object(raw, str(path))


def _native_requested(value: Any) -> str | None:
    model = _model(value, "requested_model")
    if model is None:
        return None
    base, sep, suffix = model.rpartition(":")
    return base if base and sep and suffix in EFFORTS else model


def _native_served(message: Mapping[str, Any]) -> str | None:
    model = _model(message.get("model"), "model")
    provider = _model(message.get("provider"), "provider")
    if model is None or provider is None:
        return None
    return _name(f"{provider}/{model}", "served_model")


def _native_calls(path: Path, run: str, seat: str, requested: str | None) -> Iterator[Call]:
    if not path.is_file():
        return
    if path.is_symlink():
        raise ValueError(f"expected a regular stdout log: {path}")
    for line, row in _rows(path):
        message = row.get("message")
        if row.get("type") != "message_end" or not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        served = _native_served(message)
        declared = row.get("resolvedModelIsFallback") is True or message.get("resolvedModelIsFallback") is True
        yield Call(run, seat, f"line:{line}", requested, served, declared, str(path), line)


def _native_sources(directory: Path, summary: Mapping[str, Any]) -> dict[str, str | None]:
    seats = summary.get("seats")
    configured = summary.get("seat_models")
    if not isinstance(seats, dict) or not isinstance(configured, dict):
        raise ValueError("summary requires seats and seat_models objects")
    if max(len(seats), len(configured)) > MAX_FILES:
        raise ValueError("too many native seats")
    models: dict[str, str | None] = {}
    for raw_seat, outcome in (seats or configured).items():
        seat = _name(raw_seat, "seat")
        if Path(seat).name != seat or seat in (".", ".."):
            raise ValueError("seat must be a filename component")
        model = outcome.get("model") if isinstance(outcome, dict) else outcome if not seats else None
        models[seat] = _native_requested(model if model is not None else configured.get(seat))
    logs = sorted(islice(directory.glob("*.stdout.log"), MAX_FILES + 1))
    if len(logs) > MAX_FILES:
        raise ValueError("too many native stdout logs")
    for log in logs:
        seat = _name(log.name.removesuffix(".stdout.log"), "seat")
        if seat not in models:
            models[seat] = _native_requested(configured.get(seat))
    if not 0 < len(models) <= MAX_FILES:
        raise ValueError("expected at least one native seat")
    return models


def _native_report(directory: Path) -> dict[str, Any]:
    summary = _summary(directory / "summary.json")
    run = _name(summary.get("run_id") or summary.get("label") or directory.name, "run")
    models = _native_sources(directory, summary)
    calls: list[Call] = []
    missing: list[tuple[str, str]] = []
    for seat, model in sorted(models.items()):
        path = directory / f"{seat}.stdout.log"
        if model is not None and model.startswith("agy:"):
            missing.append((run, seat))
            continue
        start = len(calls)
        for call in _native_calls(path, run, seat, model):
            if len(calls) >= MAX_CALLS:
                raise ValueError("too many calls")
            calls.append(call)
        if len(calls) == start:
            missing.append((run, seat))
    return audit_calls(calls, missing)


def _new_run(run: str) -> dict[str, Any]:
    return {"run": run, "call_count": 0, "matched_calls": 0, "mismatched_calls": 0,
            "silent_fallbacks": 0, "declared_fallbacks": 0, "model_switches": 0,
            "unmeasured_calls": 0, "missing_seats": [], "confounded": False}


def _annotate(call: Call, previous: Call | None, run: dict[str, Any]) -> dict[str, Any]:
    flags = []
    run["call_count"] += 1
    if call.requested_model is None or call.served_model is None:
        flags.append("unmeasured")
        run["unmeasured_calls"] += 1
    elif call.requested_model != call.served_model:
        flags.append("model_mismatch")
        run["mismatched_calls"] += 1
        if not call.fallback:
            flags.append("silent_fallback")
            run["silent_fallbacks"] += 1
    else:
        run["matched_calls"] += 1
    if call.fallback:
        flags.append("declared_fallback")
        run["declared_fallbacks"] += 1
    if previous is not None and call.served_model is not None and previous.served_model != call.served_model:
        flags.append("model_switch")
        run["model_switches"] += 1
    if any(flag != "unmeasured" for flag in flags):
        run["confounded"] = True
    return {"run": call.run, "seat": call.seat, "call_id": call.call_id,
            "requested_model": call.requested_model, "served_model": call.served_model,
            "previous_served_model": previous.served_model if previous else None,
            "source": call.source, "line": call.line, "flags": flags}


def audit_calls(calls: Sequence[Call], missing: Sequence[tuple[str, str]] = ()) -> dict[str, Any]:
    assert len(calls) <= MAX_CALLS and len(missing) <= MAX_FILES
    if not calls and not missing:
        raise ValueError("no call evidence found")
    runs: dict[str, dict[str, Any]] = {}
    previous: dict[tuple[str, str], Call] = {}
    details = []
    for call in calls:
        if call.run not in runs:
            runs[call.run] = _new_run(call.run)
        key = (call.run, call.seat)
        details.append(_annotate(call, previous.get(key), runs[call.run]))
        if call.served_model is not None:
            previous[key] = call
    for run, seat in sorted(set(missing)):
        if run not in runs:
            runs[run] = _new_run(run)
        runs[run]["missing_seats"].append(seat)
    rows = [runs[key] for key in sorted(runs)]
    for row in rows:
        assert row["call_count"] == row["matched_calls"] + row["mismatched_calls"] + row["unmeasured_calls"]
        row["status"] = "confounded" if row["confounded"] else (
            "unmeasured" if row["unmeasured_calls"] or row["missing_seats"] else "clean"
        )
    confounded = sum(row["confounded"] for row in rows)
    incomplete = sum(bool(row["unmeasured_calls"] or row["missing_seats"]) for row in rows)
    totals = {key: sum(row[key] for row in rows) for key in (
        "matched_calls", "mismatched_calls", "silent_fallbacks", "declared_fallbacks", "model_switches", "unmeasured_calls"
    )}
    assert confounded <= len(rows) and incomplete <= len(rows)
    return {"schema": SCHEMA, "ok": confounded == incomplete == 0, "run_count": len(rows),
            "call_count": len(details), "confounded_runs": confounded, "unmeasured_runs": incomplete,
            **totals, "runs": rows, "calls": details}


def _event_report(files: Sequence[Path]) -> dict[str, Any]:
    calls = list(islice(_load_events(files), MAX_CALLS + 1))
    if len(calls) > MAX_CALLS:
        raise ValueError("too many calls")
    return audit_calls(calls)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Model substitution: {report['confounded_runs']} confounded / {report['run_count']} runs; "
             f"{report['unmeasured_runs']} with missing evidence",
             f"Calls: {report['call_count']}; mismatches: {report['mismatched_calls']}; "
             f"silent fallbacks: {report['silent_fallbacks']}; model switches: {report['model_switches']}"]
    for row in report["runs"]:
        lines.append(f"{row['status'].upper()} {row['run']}: {row['call_count']} calls, "
                     f"{row['unmeasured_calls']} unmeasured, missing seats: {', '.join(row['missing_seats']) or '-'}")
    for call in report["calls"]:
        if call["flags"]:
            lines.append(f"  {call['run']}/{call['seat']} {call['source']}:{call['line']} "
                         f"{call['requested_model']} -> {call['served_model']}: {', '.join(call['flags'])}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.events is not None:
            files = _event_files(args.events)
            if args.out is not None and args.out.resolve() in {path.resolve() for path in files}:
                raise ValueError("--out must not overwrite input evidence")
            report = _event_report(files)
        else:
            output = args.out.resolve() if args.out is not None else None
            if output is not None and output.parent == args.run_dir.resolve() and (
                output.name == "summary.json" or output.name.endswith(".stdout.log")
            ):
                raise ValueError("--out must not overwrite input evidence")
            report = _native_report(args.run_dir)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _write_rows(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_events(root: Path) -> None:
    path = root / "calls.jsonl"
    rng = random.Random(20261207)
    rows: list[dict[str, Any]] = [
        {"run": run, "seat": seat, "call_id": str(index), "requested_model": model, "served_model": model}
        for run in ("control", "fault") for seat, model in (("writer", "p/a"), ("reviewer", "p/b"))
        for index in range(12)
    ]
    _write_rows(path, rows)
    baseline = _event_report([path])
    assert baseline["ok"] and baseline["call_count"] == baseline["matched_calls"] == 48
    assert baseline["model_switches"] == 0
    first = 25 + rng.randrange(8)
    rows[first]["served_model"] = "p/fallback"
    rows[36]["served_model"] = "p/explicit"
    rows[36]["fallback"] = True
    rows[47]["requested_model"] = None
    _write_rows(path, rows)
    report = _event_report([path])
    assert not report["ok"] and report["confounded_runs"] == 1 and report["unmeasured_runs"] == 1
    assert report["mismatched_calls"] == 2 and report["silent_fallbacks"] == 1
    assert report["declared_fallbacks"] == 1 and report["model_switches"] == 3
    assert report["unmeasured_calls"] == 1 and report["matched_calls"] == 45
    assert [row["status"] for row in report["runs"]] == ["clean", "confounded"]
    assert report["calls"][first]["flags"] == ["model_mismatch", "silent_fallback", "model_switch"]
    assert report["calls"][first + 1]["flags"] == ["model_switch"]
    assert report["calls"][36]["flags"] == ["model_mismatch", "declared_fallback"]
    assert report == _event_report([path])


def _dst_switch(root: Path) -> None:
    path = root / "switch.jsonl"
    rows = [{"requested_model": model, "served_model": model} for model in ("a", None, "b", "b")]
    _write_rows(path, rows)
    report = _event_report([path])
    assert report["confounded_runs"] == 1 and report["model_switches"] == 1
    assert report["silent_fallbacks"] == report["mismatched_calls"] == 0
    assert report["calls"][2]["previous_served_model"] == "a"
    _write_rows(path, [{"requested_model": "a"}])
    report = _event_report([path])
    assert report["runs"][0]["status"] == "unmeasured" and not report["ok"]
    assert report["confounded_runs"] == 0


def _dst_native(root: Path) -> None:
    directory = root / "native"
    directory.mkdir(exist_ok=True)
    summary = {"run_id": "native", "seat_models": {"solo": "p/a:high", "writer": "p/a:high", "reviewer": "p/b"},
               "seats": {"writer": {"model": "p/a:high"}, "reviewer": {"model": "p/b"}}}
    (directory / "summary.json").write_text(canon(summary), encoding="utf-8")
    for seat, model in (("writer", "a"), ("reviewer", "b")):
        event = {"type": "message_end", "message": {"role": "assistant", "provider": "p", "model": model}}
        _write_rows(directory / f"{seat}.stdout.log", [event, {"type": "agent_end", "messages": [event["message"]]}])
    report = _native_report(directory)
    assert report["ok"] and report["call_count"] == 2 and report["model_switches"] == 0
    (directory / "reviewer.stdout.log").write_text("", encoding="utf-8")
    report = _native_report(directory)
    assert not report["ok"] and report["runs"][0]["missing_seats"] == ["reviewer"]
    event = {"type": "message_end", "message": {"role": "assistant", "provider": "p", "model": "wrong"}}
    _write_rows(directory / "reviewer.stdout.log", [event])
    report = _native_report(directory)
    assert report["confounded_runs"] == 1 and report["silent_fallbacks"] == 1
    assert _capture(("--run-dir", str(directory), "--strict"))[0] == 1


def _dst_cli(root: Path) -> None:
    code, text, errors = _capture(("--help",))
    assert code == 0 and "--events" in text and "--strict" in text and not errors
    path = root / "clean.jsonl"
    _write_rows(path, [{"requested_model": "p/a", "served_model": "p/a"}])
    argv = ("--events", str(path), "--json", "--strict")
    code, text, errors = _capture(argv)
    assert code == 0 and not errors and json.loads(text)["ok"]
    target = root / "nested" / "report.json"
    assert _capture((*argv, "--out", str(target))) == (0, "", "")
    assert target.read_text(encoding="utf-8") == text == canon(json.loads(text)) + "\n"
    _write_rows(path, [{"requested_model": "p/a", "served_model": "p/b"}])
    assert _capture(argv)[0] == 1
    assert _capture(argv[:-1])[0] == 0
    directory = root / "batch"
    directory.mkdir(exist_ok=True)
    _write_rows(directory / "b.jsonl", [{"run": "same", "requested_model": "b", "served_model": "b"}])
    _write_rows(directory / "a.jsonl", [{"run": "same", "requested_model": "a", "served_model": "a"}])
    code, text, errors = _capture(("--events", str(directory), "--json", "--strict"))
    assert code == 1 and not errors and json.loads(text)["model_switches"] == 1
    assert _capture((*argv, "--out", str(path)))[0] == 2
    for raw in ("{", "[]", '{"fallback": "false"}', '{"served_model": 12}'):
        path.write_text(raw, encoding="utf-8")
        code, text, errors = _capture(argv)
        assert code == 2 and not text and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_events(root)
    _dst_switch(root)
    _dst_native(root)
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
