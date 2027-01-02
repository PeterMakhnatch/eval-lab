from __future__ import annotations

import argparse
import contextlib
import itertools
import json
import math
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

from shorthanded import play, records
from shorthanded.plan import RULES, Plan, PlanError, parse_plan, plan_json, protocol, rule_text

PROGRAM = "python3 -m shorthanded"
DESCRIPTION = (
    "What does a team of coding agents lose when 1 seat stops, "
    "and which claim rule gets the work back?")
JOB_PARTS = 24
MAX_FILE_BYTES = 1_000_000
MAX_ERROR_LINES = 20
MAX_ENTRIES = records.MAX_RECORDS
DEMO_MODEL = "scripted seats (no model)"
IGNORED_KEYS = ("seed", "drop_per_mille")
NOTE_HEAD = "Hub note (not part of the rule text):"
LEASE_NOTE = (
    "The hub ends a claim only when another seat claims the part. "
    "Until then, the old holder can still push.")


class UsageError(ValueError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise UsageError(" ".join(message.split()))


def _parser() -> argparse.ArgumentParser:
    top = _Parser(
        prog=PROGRAM, description=DESCRIPTION,
        epilog="With no command: play the scripted controls.", allow_abbrev=False)
    top.add_argument("--json", action="store_true", help="print the controls as JSON")
    sub = top.add_subparsers(dest="command", metavar="COMMAND", parser_class=_Parser)
    sub.add_parser("protocol", help="list the 12 runs of the protocol", allow_abbrev=False)
    commands = (
        ("plan", "check 1 plan file and print its rule text", "FILE"),
        ("play", "play 1 plan with scripted seats", "FILE"),
        ("demo", "write 12 synthetic records to a new folder", "DIR"),
        ("read", "make model rows from record files", "DIR"))
    for name, text, operand in commands:
        child = sub.add_parser(name, help=text, description=text, allow_abbrev=False)
        child.add_argument("path", metavar=operand, type=Path)
        if name == "read":
            child.add_argument(
                "--json", action="store_true", default=argparse.SUPPRESS,
                help="print the rows as JSON")
    return top


def _shown(text: object) -> str:
    found = str(text)
    return found if found.isprintable() else repr(found)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a key is in an object 2 times")
    return found


def _refuse_number(text: str) -> NoReturn:
    raise ValueError(f"{text[:20]} is not a finite number")


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        _refuse_number(text)
    return value


def _check_file(path: Path) -> None:
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError) as error:
        raise UsageError(f"{_shown(path)}: no such file") from error
    except OSError as error:
        raise UsageError(f"{_shown(path)}: cannot read: {error.strerror}") from error
    if not stat.S_ISREG(mode):
        raise UsageError(f"{_shown(path)}: not a regular file")


def _load(path: Path) -> object:
    _check_file(path)
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise UsageError(f"{_shown(path)}: larger than {MAX_FILE_BYTES} bytes")
        assert len(data) <= MAX_FILE_BYTES
        return json.loads(
            data.decode("utf-8"), object_pairs_hook=_unique,
            parse_constant=_refuse_number, parse_float=_finite)
    except OSError as error:
        raise UsageError(f"{_shown(path)}: cannot read: {error.strerror}") from error
    except (ValueError, RecursionError) as error:
        if isinstance(error, UsageError):
            raise
        raise UsageError(f"{_shown(path)}: not valid JSON: {_shown(error)}") from error


def _columns(lines: list[list[str]]) -> str:
    assert lines and all(len(line) == len(lines[0]) for line in lines)
    widths = [max(len(line[column]) for line in lines) for column in range(len(lines[0]))]
    return "\n".join(
        "  ".join(text.ljust(width) for text, width in zip(line, widths, strict=True)).rstrip()
        for line in lines)


def _per_fault(cells: list[dict[str, Any]], key: str) -> str:
    assert cells
    return ", ".join(f"{cell[key]} ({str(cell['column']).split()[0].lower()})" for cell in cells)


def _writers_line(found: list[dict[str, Any]]) -> str:
    assert found
    shown = [
        f"{str(row['rule']).lower()} {_per_fault(row['cells'], 'written_twice')}"
        for row in found if any(cell["written_twice"] for cell in row["cells"])]
    if not shown:
        text = "Parts with more than 1 writer: every rule 0."
    else:
        rest = "; every other rule 0." if len(shown) < len(found) else "."
        text = f"Parts with more than 1 writer: {'; '.join(shown)}{rest}"
    counts = [cell.get("writers_max") for row in found for cell in row["cells"]]
    known = [count for count in counts if isinstance(count, int)]
    if len(known) == len(counts):
        text += f" Largest writer count for 1 part: {max(known)}."
    return text


def _refused_line(found: list[dict[str, Any]]) -> str:
    fixed = [row for row in found if row["rule"] == "Fixed shares"]
    assert len(fixed) == 1
    return f"Fixed shares, refused claims: {_per_fault(fixed[0]['cells'], 'refused')}."


def _no_fault_line(found: list[dict[str, Any]]) -> str:
    results = {str(row["no_fault"]) for row in found}
    if len(results) == 1:
        return f"With no fault, every rule finishes {results.pop()}."
    return "With no fault: " + "; ".join(f"{row['rule']} {row['no_fault']}" for row in found) + "."


def _controls(as_json: bool) -> int:
    found: list[dict[str, Any]] = play.controls()
    actual = tuple(
        (str(row["rule"]), *(str(cell["text"]) for cell in row["cells"])) for row in found)
    assert all(len(line) == 1 + len(play.CONTROL_FAULTS) for line in actual)
    if as_json:
        print(json.dumps(found, indent=2))
    else:
        print("Scripted controls: 4 seats, 24 parts, no model. "
              "Seat beta fails 25 s after its first push.")
        print("Each cell: unfinished parts of beta that the team still finishes.\n")
        print(_columns([["Rule", *play.CONTROL_FAULTS], *(list(line) for line in actual)]))
        print(f"\n{_no_fault_line(found)}\n{_refused_line(found)}")
        print("These controls check the rules. They do not measure a model.")
        print(_writers_line(found))
    if actual == play.EXPECTED_CONTROLS:
        return 0
    print("The result differs from the expected table:", file=sys.stderr)
    for got, wanted in itertools.zip_longest(actual, play.EXPECTED_CONTROLS):
        if got != wanted:
            print(f"  expected {wanted}, got {got}", file=sys.stderr)
    return 1


def _rule_name(plan: Plan) -> str:
    assert plan.rule in RULES
    if plan.rule != "lease":
        return {"none": "fixed shares", "lock": "locks", "free": "no claims"}[plan.rule]
    if plan.quiet_sec:
        name = (f"two signals, {plan.beat_sec} s heartbeat, "
                f"{plan.lease_sec} s and {plan.quiet_sec} s")
    elif plan.beat_sec:
        name = f"heartbeat leases of {plan.lease_sec} s"
    else:
        name = f"leases of {plan.lease_sec} s"
    return name if plan.sweep else f"{name}, no sweep"


def _fault_name(plan: Plan) -> tuple[str, str]:
    names = []
    for fault in plan.faults:
        if fault.kind == "pause":
            names.append(f"pause of {fault.pause_sec:g} s")
        elif fault.kind == "restart":
            names.append(f"restart after {fault.restart_after_sec:g} s")
        else:
            names.append(fault.kind)
    return ", ".join(names) or "no fault", ", ".join(fault.seat for fault in plan.faults) or "-"


def _protocol() -> int:
    lines = [["Run", "Title", "Rule", "Fault", "Seat"]]
    for number, (title, plan) in enumerate(protocol(), 1):
        lines.append([str(number), title, _rule_name(plan), *_fault_name(plan)])
    print(_columns(lines))
    return 0


def _plan(path: Path) -> int:
    plan = parse_plan(_load(path))
    print(json.dumps(plan_json(plan), indent=2, sort_keys=True))
    text = rule_text(plan, JOB_PARTS)
    if text:
        print(f"\nRule text for {JOB_PARTS} parts:\n\n{text}")
    else:
        print("\nRule text: none. Fixed shares add no text to the task.")
    if plan.rule == "lease":
        print(f"\n{NOTE_HEAD}\n\n{LEASE_NOTE}")
    return 0


def _play(path: Path) -> int:
    plan = parse_plan(_load(path))
    try:
        found = play.play(plan)
    except play.PlayLimit as error:
        raise UsageError(str(error)) from error
    assert set(found.recovered) <= set(found.open_parts)
    print(f"Scripted seats, no model. Rule: {_rule_name(plan)}.")
    ignored = [key for key in IGNORED_KEYS if getattr(plan, key) != 0]
    if ignored:
        print(f"Ignored by play: {' and '.join(ignored)}. Scripted seats send no messages.")
    print(f"Parts finished: {len(found.finished)}/{found.parts}")
    if found.fault_s is None:
        print("Fault: none happened.")
    else:
        print(f"Fault: {', '.join(found.victims)}, first at {found.fault_s:g} s.")
        whose = "its share at the fault" if len(found.victims) == 1 else (
            "their shares, each at its own fault")
        print(f"Unfinished parts of {whose}: {len(found.open_parts)}, "
              f"finished later {len(found.recovered)}.")
        when = "at the fault" if len(found.victims) == 1 else "each at its own fault"
        comma = "" if len(found.victims) == 1 else ","
        print(f"Unfinished parts held{comma} {when}, from all shares: {len(found.held)}")
    print(f"Parts with more than 1 writer: {len(found.written_twice)}")
    print(f"Claims that ended: {found.expired}")
    print(f"Refused hub calls: {found.refused}")
    if found.done_s is not None:
        print(f"Last part finished: {found.done_s:g} s")
    print(f"Last seat stopped: {found.end_s:g} s")
    return 0


def _demo(path: Path) -> int:
    if os.path.lexists(path):
        raise UsageError(f"{_shown(path)}: exists already, give a new folder name")
    made = []
    for number, (_, plan) in enumerate(protocol(), 1):
        label = f"demo-{number:02d}"
        made.append((label, play.record(label, plan, play.play(plan), DEMO_MODEL)))
    assert len(made) == len(protocol())
    try:
        path.mkdir()
        for label, item in made:
            body = json.dumps(item, indent=1, sort_keys=True) + "\n"
            (path / f"{label}.json").write_text(body, encoding="utf-8")
    except OSError as error:
        raise UsageError(f"{_shown(path)}: cannot write: {error.strerror}") from error
    print(f"Wrote {len(made)} records of scripted seats, no model, to {_shown(path)}")
    return 0


def _listing(path: Path) -> tuple[list[Path], list[str]]:
    files: list[Path] = []
    links: list[str] = []
    try:
        with os.scandir(path) as entries:
            for number, entry in enumerate(entries):
                if number >= MAX_ENTRIES:
                    raise UsageError(f"{_shown(path)}: more than {MAX_ENTRIES} entries")
                if not entry.name.endswith(".json"):
                    continue
                if entry.is_symlink():
                    links.append(f"{_shown(path / entry.name)}: symbolic link, not read")
                else:
                    files.append(path / entry.name)
    except (FileNotFoundError, NotADirectoryError) as error:
        raise UsageError(f"{_shown(path)}: not a folder") from error
    except OSError as error:
        raise UsageError(f"{_shown(path)}: cannot read: {error.strerror}") from error
    assert len(files) + len(links) <= MAX_ENTRIES
    return sorted(files), sorted(links)


def _read_files(path: Path) -> tuple[list[records.Record], list[str], list[str]]:
    files, problems = _listing(path)
    if not files and not problems:
        raise UsageError(f"{_shown(path)}: no .json files")
    found: list[records.Record] = []
    labels: set[str] = set()
    refused: list[str] = []
    for file in files:
        try:
            record = records.parse_record(_load(file))
        except UsageError as error:
            problems.append(str(error))
            continue
        except records.RecordError as error:
            problems.append(f"{_shown(file)}: {error}")
            continue
        if record.label in labels:
            problems.append(f"{_shown(file)}: label: {record.label} is in 2 files")
            continue
        labels.add(record.label)
        found.append(record)
        if record.refusal:
            refused.append(f"read: {_shown(file)}: plan refused: {record.refusal}")
    assert len(refused) <= len(found) == len(labels)
    return found, problems, refused


def _extra_lines(result: list[dict[str, Any]]) -> list[str]:
    assert len(result) <= records.MAX_RECORDS
    return [
        f"read: extra run {label} is not counted. "
        f"Run {cell['labels'][0]} fills protocol run {number}."
        for row in result
        for number, cell in enumerate(row["cells"], 1)
        for label in cell["extra_labels"]]


def _warn(lines: list[str], rest: str) -> None:
    assert rest
    for line in lines[:MAX_ERROR_LINES]:
        print(line, file=sys.stderr)
    if len(lines) > MAX_ERROR_LINES:
        print(f"read: {len(lines) - MAX_ERROR_LINES} more {rest}", file=sys.stderr)


def _read(path: Path, as_json: bool) -> int:
    found, problems, refused = _read_files(path)
    result, skipped = records.rows(found)
    assert len(result) <= len(found)
    skipped["invalid"] = len(problems)
    if as_json:
        print(json.dumps({"rows": result, "skipped": skipped}, indent=2))
    else:
        print(records.table(result, skipped))
    _warn(_extra_lines(result), "extra runs")
    _warn(refused, "records with a refused plan")
    _warn([f"read: {problem}" for problem in problems], "invalid files")
    if problems:
        return 2
    complete = result and all(row["runs_present"] == row["runs_needed"] for row in result)
    return 0 if complete else 3


def _run(args: argparse.Namespace) -> int:
    if args.command is None:
        return _controls(args.json)
    if args.command == "read":
        return _read(args.path, args.json)
    if args.json:
        raise UsageError("--json works only with read or with no command")
    if args.command == "protocol":
        return _protocol()
    handlers = {"plan": _plan, "play": _play, "demo": _demo}
    return handlers[args.command](args.path)


def _dispatch(argv: list[str] | None) -> int:
    command = "shorthanded"
    try:
        args = _parser().parse_args(argv)
        command = args.command or command
        return _run(args)
    except (UsageError, PlanError) as error:
        print(f"{command}: {error}", file=sys.stderr)
        return 2


def _drop_output(sink: int) -> None:
    assert sink >= 0
    for stream in (sys.stdout, sys.stderr):
        try:
            number = stream.fileno()
        except (OSError, ValueError):
            continue
        os.dup2(sink, number)


def _exit_code(run: Callable[[], int]) -> int:
    try:
        return run()
    except SystemExit as stop:
        if stop.code is None:
            return 0
        return stop.code if type(stop.code) is int else 2


def guarded(run: Callable[[], int]) -> int:
    with open(os.devnull, "w", encoding="utf-8") as sink:
        out, err = sys.stdout or sink, sys.stderr or sink
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = _exit_code(run)
                sys.stdout.flush()
                sys.stderr.flush()
            except BrokenPipeError:
                _drop_output(sink.fileno())
                return 0
    assert isinstance(code, int)
    return code


def main(argv: list[str] | None = None) -> int:
    return guarded(lambda: _dispatch(argv))
