from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple

from . import store, trace_audit
from .rt_common import canon

SCHEMA = 1
DEFAULT_MIN_SCORE, REORDER_CREDIT = 1.0, 0.5
MAX_RUNS, MAX_ROWS, MAX_LISTED = 10_000, 200_000, 32
MAX_PLAN_LINES, MAX_PLAN_STEPS, MAX_HEADER_CHARS, MAX_STEP_CHARS = 4_096, 64, 120, 240
MAX_TARGETS, MAX_MATCHES = 8, 8
HEADER_RE = re.compile(r"\bplan\b", re.IGNORECASE)
ITEM_RE = re.compile(r"^(\s*)(?:(\d{1,3})[.)]|[-*+])\s+(?:\[([ xX])\]\s+)?(\S.*)$")
QUOTED_RE = re.compile(r"`([^`\n]{1,120})`")
PATH_RE = re.compile(r"(?:[\w.-]+/)*[\w-]{2,}\.[A-Za-z]{1,5}\b|(?:[\w.-]+/){2,}[\w.-]*")
STEP_WORDS = {
    "coord": "claim push send notify message sync release handoff announce tell recv coordinate",
    "test": "test tests pytest unittest verify validate",
    "edit": "edit implement write add fix patch update modify refactor create change commit rename remove delete replace",
    "search": "read inspect search find grep look review explore list locate examine open investigate study",
}
WORD_PHASE = {word: phase for phase, words in STEP_WORDS.items() for word in words.split()}
PHASE_PATTERNS = (("coord", trace_audit.COORD_RE), ("edit", trace_audit.EDIT_RE), ("test", trace_audit.TEST_RE), ("search", trace_audit.SEARCH_RE))
STATUSES = ("in_order", "reordered", "skipped", "restated", "opaque")
SUMMED = ("step_count", *STATUSES, "action_count", "unplanned_actions", "unjudged_actions")
RULES = (
    "A plan is an assistant line that holds the word 'plan', followed by a numbered or bulleted list. "
    "A checked item ([x]) is not a step. Each plan covers the tool actions up to the next plan. A step matches an "
    "action of the same kind (coord, edit, test, search) that names one of the step's quoted or path targets, if the "
    "step has targets. A step with no known verb and no target is opaque, and a step that an adjacent plan restates "
    f"is scored once. The score is the harmonic mean of step coverage (a reordered step counts {REORDER_CREDIT}) "
    "and the share of planned actions. A run with no scored step is unmeasured."
)


class Record(NamedTuple):
    position: tuple[int, ...]
    at: str
    kind: str
    text: str


class Step(NamedTuple):
    text: str
    key: tuple[str, ...]
    phase: str
    targets: tuple[str, ...]


class Action(NamedTuple):
    at: str
    text: str
    phases: tuple[str, ...]
    clipped: bool


class Plan(NamedTuple):
    at: str
    steps: tuple[Step, ...]
    over: int
    actions: list[Action]


SeatKey = tuple[str, str]
StepKeys = frozenset[tuple[str, ...]]


def _score_arg(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1") from exc
    if not 0 <= value <= 1:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.plan_adherence",
        description="Align the plan steps that each seat declares with the tool actions in its stored trace.",
        epilog=RULES,
    )
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--run", help="select a run key or label (all runs by default)")
    parser.add_argument("--min-score", type=_score_arg, default=DEFAULT_MIN_SCORE,
                        help="lowest run adherence score that passes (0 to 1)")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 if a run scores below --min-score or is unmeasured")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _bounded_rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...], cap: int) -> list[tuple[Any, ...]]:
    assert 0 < cap <= MAX_ROWS
    rows = conn.execute(sql + " LIMIT ?", (*params, cap + 1)).fetchall()
    if len(rows) > cap:
        raise ValueError(f"scan exceeds {cap} rows; select a narrower warehouse or run")
    return rows


def _position(at: str) -> tuple[int, ...]:
    parts = at.split(".")
    if len(parts) != 3 or not all(part.isascii() and part.isdecimal() for part in parts):
        raise ValueError(f"invalid record position: {at!r}")
    return tuple(int(part) for part in parts)


def _load_records(conn: sqlite3.Connection, where: str, params: tuple[Any, ...]) -> dict[SeatKey, list[Record]]:
    rows = _bounded_rows(conn, """
        SELECT r.run_key, r.seat, r.at, r.kind, r.prefix_digest, p.text, r.suffix_text
        FROM records r JOIN runs u ON r.run_key=u.run_key
        LEFT JOIN prefixes p ON r.prefix_digest=p.digest
        WHERE r.kind IN ('assistant','tool_input')
        """ + where, params, MAX_ROWS)
    groups: dict[SeatKey, list[Record]] = defaultdict(list)
    for key, seat, at, kind, prefix, text, suffix in rows:
        if not all(isinstance(value, str) and value for value in (key, seat, at)):
            raise ValueError("invalid stored trajectory identity")
        if prefix is not None and not isinstance(text, str):
            raise ValueError(f"missing trace prefix at {key}:{at}")
        if not isinstance(suffix, str):
            raise ValueError(f"invalid trace suffix at {key}:{at}")
        groups[key, seat].append(Record(_position(at), at, kind, (text or "") + suffix))
    for records in groups.values():
        records.sort()
    return groups


def _step(raw: str) -> Step:
    text = "".join(ch if ch.isprintable() else " " for ch in raw[:MAX_STEP_CHARS]).strip()
    words = re.findall(r"[a-z]+", text.lower())
    phase = next((WORD_PHASE[word] for word in words if word in WORD_PHASE), "")
    found = [*QUOTED_RE.findall(text), *PATH_RE.findall(QUOTED_RE.sub(" ", text))]
    targets = dict.fromkeys(target.strip().removeprefix("./") for target in found)
    targets.pop("", None)
    key = tuple(re.findall(r"[a-z0-9]+", text.lower()))
    return Step(text, key, phase, tuple(targets)[:MAX_TARGETS])


def _plan_steps(text: str) -> tuple[tuple[Step, ...], int]:
    steps: list[Step] = []
    shape: tuple[int, bool] | None = None
    armed = False
    total = 0
    for line in text.removeprefix(trace_audit.UNTRUSTED).splitlines()[:MAX_PLAN_LINES]:
        match = ITEM_RE.match(line)
        found = (len(match[1]), match[2] is not None) if match else None
        if shape is None:
            if not line.strip():
                continue
            if not (armed and match):
                armed = len(line) <= MAX_HEADER_CHARS and HEADER_RE.search(line) is not None
                continue
            shape = found
        assert shape is not None
        if match and found == shape:
            if match[3] in (None, " "):
                total += 1
                if len(steps) < MAX_PLAN_STEPS:
                    steps.append(_step(match[4]))
        elif line.strip() and len(line) - len(line.lstrip()) <= shape[0]:
            break
    return tuple(steps), total - len(steps)


def _action(record: Record) -> Action:
    script = trace_audit._unwrap_command(record.text)
    starts: list[tuple[int, str]] = []
    for phase, pattern in PHASE_PATTERNS:
        for match in islice(pattern.finditer(script), MAX_MATCHES):
            if phase != "search" or not script[match.end():].lstrip().startswith(">"):
                starts.append((match.start(), phase))
                break
    phases = tuple(phase for _, phase in sorted(starts)) or ("other",)
    return Action(record.at, record.text, phases, "\n[clipped " in record.text)


def _fits(step: Step, action: Action, phase: str) -> bool:
    named = any(target in action.text for target in step.targets)
    if not step.phase:
        return named
    return step.phase == phase and (named or not step.targets or action.clipped)


def _align(steps: Sequence[Step],
           actions: Sequence[Action]) -> tuple[dict[int, int], dict[int, int], set[int]]:
    facets = [(index, phase) for index, action in enumerate(actions) for phase in action.phases]
    count, width = len(steps), len(facets)
    assert 0 < count <= MAX_PLAN_STEPS and width <= MAX_ROWS * len(PHASE_PATTERNS)
    fits = [bytes(_fits(step, actions[index], phase) for index, phase in facets) for step in steps]
    table = [bytearray(width + 1) for _ in range(count + 1)]
    for i in range(count - 1, -1, -1):
        row, below, fit = table[i], table[i + 1], fits[i]
        for j in range(width - 1, -1, -1):
            row[j] = max(below[j], row[j + 1], below[j + 1] + fit[j])
    ordered: dict[int, int] = {}
    used: set[int] = set()
    i = j = 0
    for _ in range(count + width):
        if i >= count or j >= width:
            break
        if fits[i][j] and table[i][j] == table[i + 1][j + 1] + 1:
            ordered[i] = facets[j][0]
            used.add(j)
            i, j = i + 1, j + 1
        elif table[i][j + 1] == table[i][j]:
            j += 1
        else:
            i += 1
    assert len(ordered) == table[0][0]
    late: dict[int, int] = {}
    planned = set(ordered.values())
    pending = [index for index in range(count) if index not in ordered]
    for j, (index, _) in enumerate(facets):
        if j in used:
            continue
        hit = next((step for step in pending if fits[step][j]), None)
        if hit is not None:
            late[hit] = index
            pending.remove(hit)
        if hit is not None or any(fit[j] for fit in fits):
            planned.add(index)
    return ordered, late, planned


def _plans(records: Sequence[Record]) -> tuple[list[Plan], int]:
    assert len(records) <= MAX_ROWS
    plans: list[Plan] = []
    preplan = 0
    for record in records:
        if record.kind == "assistant":
            steps, over = _plan_steps(record.text)
            if steps:
                plans.append(Plan(record.at, steps, over, []))
        elif plans:
            plans[-1].actions.append(_action(record))
        else:
            preplan += 1
    return plans, preplan


def _plan_report(plan: Plan, done: set[tuple[str, ...]], upcoming: StepKeys) -> dict[str, Any]:
    ordered, late, planned = _align(plan.steps, plan.actions)
    rows = []
    for index, step in enumerate(plan.steps):
        hit = ordered.get(index, late.get(index))
        status = ("in_order" if index in ordered else "reordered" if index in late
                  else "opaque" if not (step.phase or step.targets)
                  else "restated" if step.key in done or step.key in upcoming else "skipped")
        rows.append({"index": index + 1, "text": step.text, "phase": step.phase or None,
                     "targets": list(step.targets), "status": status,
                     "action_at": None if hit is None else plan.actions[hit].at})
    done.update(step.key for index, step in enumerate(plan.steps) if index in ordered or index in late)
    counts = {name: sum(row["status"] == name for row in rows) for name in STATUSES}
    measured = counts["in_order"] + counts["reordered"] + counts["skipped"] > 0
    stray = [action.at for index, action in enumerate(plan.actions) if measured and index not in planned]
    assert sum(counts.values()) == len(rows) and len(stray) <= len(plan.actions)
    return {
        "at": plan.at, "step_count": len(rows), "steps_over_limit": plan.over, **counts,
        "action_count": len(plan.actions) if measured else 0, "unplanned_actions": len(stray),
        "unjudged_actions": 0 if measured else len(plan.actions), "unplanned_at": stray[:MAX_LISTED], "steps": rows,
    }


def _totals(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    totals: dict[str, Any] = {name: sum(row[name] for row in rows) for name in SUMMED}
    scored = totals["in_order"] + totals["reordered"] + totals["skipped"]
    if not scored:
        return {**totals, "coverage": None, "precision": None, "score": None}
    coverage = (totals["in_order"] + REORDER_CREDIT * totals["reordered"]) / scored
    actions = totals["action_count"]
    precision = (actions - totals["unplanned_actions"]) / actions if actions else 0.0
    assert 0 <= coverage <= 1 and 0 <= precision <= 1
    both = coverage + precision
    score = 2 * coverage * precision / both if both else 0.0
    return {**totals, "coverage": round(coverage, 6), "precision": round(precision, 6),
            "score": round(score, 6)}


def _seat_report(seat: str, records: Sequence[Record]) -> dict[str, Any]:
    plans, preplan = _plans(records)
    done: set[tuple[str, ...]] = set()
    rows = []
    for index, plan in enumerate(plans):
        following = plans[index + 1].steps if index + 1 < len(plans) else ()
        rows.append(_plan_report(plan, done, frozenset(step.key for step in following)))
    report: dict[str, Any] = {"seat": seat, "plan_count": len(rows), **_totals(rows), "plans": rows}
    report["unjudged_actions"] += preplan
    return report


def _run_report(key: str, label: str | None, seats: Sequence[dict[str, Any]], min_score: float) -> dict[str, Any]:
    totals = _totals(seats)
    score = totals["score"]
    status = "unmeasured" if score is None else "below" if score < min_score else "ok"
    return {"run_key": key, "label": label, "status": status, "seat_count": len(seats),
            "plan_count": sum(seat["plan_count"] for seat in seats), **totals, "seats": list(seats)}


def build_report(db: Path, run: str | None = None, min_score: float = DEFAULT_MIN_SCORE) -> dict[str, Any]:
    assert isinstance(db, Path)
    if run == "":
        raise ValueError("run selector must not be empty")
    if not 0 <= min_score <= 1:
        raise ValueError("min-score must be a number from 0 to 1")
    where = " AND (u.run_key=? OR u.label=?)" if run is not None else ""
    params = (run, run) if run is not None else ()
    with closing(store._readonly(db)) as conn:
        conn.execute("BEGIN")
        runs = _bounded_rows(conn, "SELECT u.run_key,u.label FROM runs u WHERE 1=1" + where
                             + " ORDER BY u.run_key", params, MAX_RUNS)
        if run is not None and not runs:
            raise ValueError(f"unknown run: {run}")
        traces = _load_records(conn, where, params)
    seats: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (key, seat), records in sorted(traces.items()):
        seats[key].append(_seat_report(seat, records))
    rows = [_run_report(key, label, seats.get(key, []), min_score) for key, label in runs]
    tally = {name: sum(row["status"] == name for row in rows) for name in ("ok", "below", "unmeasured")}
    return {
        "schema": SCHEMA, "ok": bool(rows) and tally["ok"] == len(rows), "min_score": min_score,
        "reorder_credit": REORDER_CREDIT, "run_count": len(rows), "measured_count": tally["ok"] + tally["below"],
        "below_count": tally["below"], "unmeasured_count": tally["unmeasured"], "runs": rows,
    }


def _summary(row: Mapping[str, Any]) -> str:
    return " ".join(f"{name}={row[name]}" for name in ("score", "coverage", "precision", *SUMMED))


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"runs={report['run_count']} measured={report['measured_count']} "
             f"below={report['below_count']} unmeasured={report['unmeasured_count']} "
             f"min_score={report['min_score']}"]
    for run in report["runs"]:
        lines.append(f"{run['run_key']} label={run['label']} status={run['status']} "
                     f"seats={run['seat_count']} plans={run['plan_count']} {_summary(run)}")
        for seat in run["seats"]:
            lines.append(f"  seat={seat['seat']} plans={seat['plan_count']} {_summary(seat)}")
            for plan in seat["plans"]:
                for step in plan["steps"]:
                    if step["status"] in ("skipped", "reordered"):
                        lines.append(f"    {step['status']} plan={plan['at']} step={step['index']} "
                                     f"action={step['action_at'] or '-'} text={step['text']}")
                if plan["unplanned_actions"]:
                    lines.append(f"    unplanned plan={plan['at']} count={plan['unplanned_actions']} "
                                 f"at={','.join(plan['unplanned_at'])}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.db, args.run, args.min_score)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is None:
            print(text, end="")
        else:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the warehouse")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


_DST_DEEP = "pkg/" + "nested/" * 18
_DST_PATCH = "apply_patch <<'EOF'\n*** Update File: src/retry.py\nEOF"
_DST_WRITE = "python - <<'PY'\nopen('lib/a.py', 'w').write('x')\nPY"
Turns = tuple[tuple[str, tuple[str, ...]], ...]
_DST_STEADY: Turns = (
    (f"Plan:\n1. Claim `src/retry.py`\n2. Read `{_DST_DEEP}a.py`\n3. Read `{_DST_DEEP}b.py`\n"
     "4. Implement backoff in src/retry.py\n5. Run the unit tests\n6. Push the branch",
     ("rs claim src/retry.py", f"cat {_DST_DEEP}a.py", f"cat {_DST_DEEP}b.py")),
    ("Editing now.", (_DST_PATCH, "python -m unittest -q", "python -m unittest -q", "rs push")),
)
_DST_DRIFT: Turns = (
    ("My plan:\n- [ ] Read `src/queue.py`\n- [ ] Edit src/queue.py\n- [ ] Run the tests\n"
     "- [ ] Send a note to seat b\n- [ ] Tidy things up",
     ("ls -la", "sed -i s/a/b/ src/queue.py", "cat src/queue.py", "python -m pytest -q",
      "curl http://example.invalid")),
)
_DST_REPLAN: Turns = (
    ("Plan:\n1. Read the docs\n2. Fix `lib/a.py`\n3. Run tests", ("cat README.md",)),
    ("Updated plan:\n1. [x] Read the docs\n2. Fix `lib/a.py`\n3. Run tests\n4. Push",
     (_DST_WRITE, "python -m pytest", "git push origin HEAD")),
)
_DST_NO_PLAN: Turns = (("Looking around.", ("ls", "cat notes.txt")),)


def _dst_trace(seat: str, source_index: int, turns: Turns, rng: random.Random) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    source = f"{seat}.stdout.log"
    trace_audit._add_record(records, f"{source_index}.0.0", "prompt", source, seat, "Do the work", 800)
    for turn, (said, commands) in enumerate(turns, start=1):
        base = f"{source_index}.{turn}"
        trace_audit._add_record(records, f"{base}.0", "assistant", source, seat, trace_audit.UNTRUSTED + said, 800)
        for item, command in enumerate(commands):
            trace_audit._add_record(records, f"{base}.{2 * item + 1}", "tool_input", source, seat, command, 800)
            trace_audit._add_record(records, f"{base}.{2 * item + 2}", "tool_result", source, seat, "output", 800)
    prefixes = trace_audit._dedupe_prefixes(records)
    rng.shuffle(records)
    return {"records": records, "prefix_table": prefixes}


def _dst_seed(db: Path, seed: int, fault: bool) -> None:
    rng = random.Random(seed)
    traces = [(0, "steady", "a", _DST_STEADY)]
    if fault:
        traces += [(1, "drift", "a", _DST_DRIFT), (2, "drift", "b", _DST_NO_PLAN),
                   (3, "drift", "c", _DST_REPLAN), (4, "silent", "solo", _DST_NO_PLAN)]
    keys = ["steady", "drift", "silent", "empty"] if fault else ["steady"]
    rng.shuffle(keys)
    rng.shuffle(traces)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for key in keys:
            conn.execute("INSERT INTO runs(run_key,label) VALUES (?,?)", (key, f"{key}-label"))
        for index, key, seat, turns in traces:
            store._store_trace(conn, key, key, _dst_trace(seat, index, turns, rng))


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_expect(report: Mapping[str, Any]) -> None:
    assert not report["ok"] and report["run_count"] == 4 and report["measured_count"] == 2
    assert report["below_count"] == 1 and report["unmeasured_count"] == 2
    drift, empty, silent, steady = report["runs"]
    assert [run["status"] for run in report["runs"]] == ["below", "unmeasured", "unmeasured", "ok"]
    assert steady["score"] == steady["coverage"] == steady["precision"] == 1.0
    assert steady["in_order"] == steady["step_count"] == 6 and steady["action_count"] == 7
    assert empty["seat_count"] == 0 and silent["seat_count"] == 1 and silent["unjudged_actions"] == 2
    first, idle, replan = drift["seats"]
    statuses = [step["status"] for step in first["plans"][0]["steps"]]
    assert statuses == ["in_order", "reordered", "in_order", "skipped", "opaque"]
    assert first["plans"][0]["steps"][1]["action_at"].endswith(".1.3")
    assert [at[-4:] for at in first["plans"][0]["unplanned_at"]] == [".1.1", ".1.9"]
    assert first["coverage"] == 0.625 and first["precision"] == 0.6 and first["score"] == 0.612245
    assert idle["plan_count"] == 0 and idle["score"] is None and idle["unjudged_actions"] == 2
    assert replan["plan_count"] == 2 and replan["score"] == 1.0 and replan["restated"] == 2
    assert [plan["step_count"] for plan in replan["plans"]] == [3, 3]
    counts = tuple(drift[name] for name in SUMMED)
    assert counts == (11, 6, 1, 1, 2, 1, 9, 2, 2), counts
    coverage, precision = 6.5 / 8, 7 / 9
    assert drift["score"] == round(2 * coverage * precision / (coverage + precision), 6)


def _dst_cli(db: Path, root: Path, report: dict[str, Any]) -> None:
    base = ("--db", str(db), "--json")
    code, output, errors = _capture((*base, "--strict"))
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    code, output, errors = _capture(base)
    assert code == 0 and errors == "" and json.loads(output) == report
    target = root / "nested" / "adherence.json"
    code, output, errors = _capture((*base, "--out", str(target)))
    assert code == 0 and not output and not errors
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _capture(("--db", str(db), "--run", "drift-label"))
    assert code == 0 and not errors and "steady" not in output
    assert all(f"    {word} plan=" in output for word in ("skipped", "reordered", "unplanned"))
    code, output, errors = _capture((*base, "--run", "steady", "--strict"))
    assert code == 0 and not errors and json.loads(output)["ok"]
    code, output, errors = _capture((*base, "--run", "drift", "--min-score", "0.75", "--strict"))
    assert code == 0 and not errors and json.loads(output)["runs"][0]["status"] == "ok"
    code, output, errors = _capture((*base, "--run", "silent", "--min-score", "0", "--strict"))
    assert code == 1 and not errors and json.loads(output)["unmeasured_count"] == 1
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--min-score" in output and "harmonic mean" in output and not errors
    for extra in (("--min-score", "1.5"), ("--min-score", "nan"), ("--min-score", "x"),
                  ("--run", "missing"), ("--run", ""), ("--out", str(db))):
        code, output, errors = _capture((*base, *extra))
        assert code == 2 and not output and "error:" in errors, extra


def _dst_fault(db: Path, kind: int) -> None:
    statement, message = (
        ("DELETE FROM prefixes", "missing trace prefix"),
        ("UPDATE records SET at='1.x.2' WHERE run_key='silent' AND at LIKE '%.1.1'",
         "invalid record position"),
        ("DROP TABLE records", "no such table"),
    )[kind % 3]
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(statement)
        try:
            _bounded_rows(conn, "SELECT run_key FROM runs", (), 1)
        except ValueError as exc:
            assert "scan exceeds 1 rows" in str(exc)
        else:
            raise AssertionError("row bound must hold")
    code, output, errors = _capture(("--db", str(db), "--json"))
    assert code == 2 and not output and message in errors, errors


def _dst_parse() -> None:
    said = (trace_audit.UNTRUSTED + "Here is my plan:\n\n1. Read `./a.py`\n   - look at imports\n"
            "2. [x] Old step\n3. Tidy\x07 up\n\nThen I start.\n4. Not a step")
    steps, over = _plan_steps(said)
    assert [step.text for step in steps] == ["Read `./a.py`", "Tidy  up"] and over == 0
    assert steps[0].targets == ("a.py",) and steps[0].phase == "search"
    assert not steps[1].phase and not steps[1].targets
    assert _plan_steps("Summary:\n1. Read a.py") == ((), 0)
    assert _plan_steps("Plan:\n- [x] Read a.py\n- [X] Edit a.py") == ((), 0)
    steps, over = _plan_steps("Plan:\n" + "\n".join(f"- Read f{index}.py" for index in range(70)))
    assert len(steps) == MAX_PLAN_STEPS and over == 6
    for command, phases in (("cat > x.py <<'EOF'\nls\nEOF", ("edit",)),
                            ("python -m pytest -q | tail -3", ("test", "search")),
                            ("git commit -m x && git push", ("edit", "coord")),
                            ("curl http://example.invalid", ("other",))):
        assert _action(Record((0, 0, 0), "0.0.0", "tool_input", command)).phases == phases, command
    step = _step("Edit `z.py`")
    for command, expected in (("sed -i s/a/b/ q", False), ("sed -i s/a/b/ z.py", True),
                              ("sed -i s/a/b/ q\n[clipped 900 chars]\nend", True)):
        action = _action(Record((0, 0, 0), "0.0.0", "tool_input", command))
        assert _fits(step, action, "edit") is expected and not _fits(step, action, "test")


def _dst_longest_rise(order: Sequence[int]) -> int:
    best = [1] * len(order)
    for right in range(len(order)):
        for left in range(right):
            if order[left] < order[right]:
                best[right] = max(best[right], best[left] + 1)
    return max(best, default=0)


def _dst_random(rng: random.Random) -> None:
    count = rng.randrange(2, 9)
    done = rng.sample(range(count), rng.randrange(count + 1))
    noise = rng.randrange(4)
    commands = [f"cat f{index}.py" for index in done]
    for _ in range(noise):
        commands.insert(rng.randrange(len(commands) + 1), "curl http://example.invalid")
    said = "Plan:\n" + "\n".join(f"{index + 1}. Read `f{index}.py`" for index in range(count))
    records = [Record((0, 1, 0), "0.1.0", "assistant", said)]
    records += [Record((0, 1, item), f"0.1.{item}", "tool_input", command)
                for item, command in enumerate(commands, 1)]
    seat = _seat_report("s", records)
    rise = _dst_longest_rise(done)
    found = (seat["in_order"], seat["reordered"], seat["skipped"])
    assert found == (rise, len(done) - rise, count - len(done)), (done, commands, found)
    assert seat["unplanned_actions"] == noise and seat["action_count"] == len(commands)
    assert seat["restated"] == seat["opaque"] == seat["unjudged_actions"] == 0
    assert seat["score"] is not None and 0 <= seat["score"] <= 1
    assert (seat["score"] == 1.0) == (rise == count and not noise)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_parse()
    with TemporaryDirectory(prefix="plan-adherence-dst-", dir=root) as raw:
        local = Path(raw)
        clean = local / "clean.db"
        _dst_seed(clean, 17, False)
        assert build_report(clean)["ok"]
        assert _capture(("--db", str(clean), "--strict"))[0] == 0
        baseline = None
        for index, seed in enumerate((17, 53, 101)):
            rng = random.Random(seed)
            for _ in range(40):
                _dst_random(rng)
            db = local / f"fault-{seed}.db"
            _dst_seed(db, seed, True)
            report = build_report(db)
            _dst_expect(report)
            assert baseline is None or report == baseline
            baseline = report
            _dst_cli(db, local, report)
            _dst_fault(db, index)
        assert _capture(("--db", str(local / "missing.db")))[0] == 2


if __name__ == "__main__":
    raise SystemExit(main())
