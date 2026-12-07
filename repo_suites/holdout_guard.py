from __future__ import annotations

import argparse
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from .rt_common import canon

SCHEMA, BOUND, DEFAULT_MAX_OVERFIT = 1, 1.0, 0.0
KINDS = ("prompt", "config", "report")
COUNT_KINDS = frozenset(("prompt", "config"))
RATE_SOURCES = ("auto", "report", "all")
ALLOWED_FIELDS = frozenset(("schema", "dev", "holdout", "iterations"))
REQUIRED_FIELDS = frozenset(("dev", "holdout", "iterations"))
TRIAL_FIELDS = frozenset(("name", "passed", "measured"))
ITERATION_FIELDS = frozenset(("id", "kind", "tuning", "tasks"))
ITERATION_REQUIRED = frozenset(("id", "kind", "tasks"))
MAX_TASKS, MAX_ITERATIONS, MAX_TRIALS, MAX_FILE_BYTES = 512, 4_096, 100_000, 4 << 20
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")
Trial = tuple[str, int, int]


class Iteration(NamedTuple):
    iteration_id: str
    kind: str
    tuning: bool
    tasks: tuple[Trial, ...]


class Tally:
    def __init__(self) -> None:
        self.prompt = 0
        self.config = 0
        self.tuning = 0
        self.passed = 0
        self.measured = 0
        self.ids: list[str] = []


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.holdout_guard",
        description="Count holdout prompt and config evaluations, flag tuning use, and bound adaptive overfitting.",
    )
    parser.add_argument("--split", required=True, type=Path, help="declared dev, holdout, and iteration log")
    parser.add_argument("--rate-source", choices=RATE_SOURCES, default="auto")
    parser.add_argument("--max-overfit", type=float, default=DEFAULT_MAX_OVERFIT)
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the split is clean")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _round_unit(value: float) -> float:
    assert math.isfinite(value) and -BOUND <= value <= BOUND
    rounded = round(float(value), 12)
    assert math.isfinite(rounded) and -BOUND <= rounded <= BOUND
    return rounded


def _rate(name: str, value: float | None) -> float | None:
    if value is None:
        return None
    if type(value) is bool or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be a finite rate or none")
    number = float(value)
    if not 0.0 <= number <= 1.0:
        raise ValueError(f"{name} must be between 0 and 1")
    return number


def _whole(name: str, value: int, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer from {low} to {high}")
    return value


def estimate_overfit(
    dev_rate: float | None, holdout_rate: float | None, tuning_iterations: int,
    flagged_tasks: int, holdout_tasks: int, holdout_measured: int,
) -> dict[str, float | None]:
    dev, hold = _rate("dev_rate", dev_rate), _rate("holdout_rate", holdout_rate)
    touches = _whole("tuning_iterations", tuning_iterations, 0, MAX_ITERATIONS)
    flagged = _whole("flagged_tasks", flagged_tasks, 0, MAX_TASKS)
    holdout_count = _whole("holdout_tasks", holdout_tasks, 1, MAX_TASKS)
    measured = _whole("holdout_measured", holdout_measured, 0, MAX_TRIALS)
    if flagged > holdout_count:
        raise ValueError("flagged_tasks exceeds holdout_tasks")
    if (flagged == 0) != (touches == 0):
        raise ValueError("tuning_iterations and flagged_tasks disagree")
    reuse = _round_unit(flagged / holdout_count)
    gap = None if dev is None or hold is None else _round_unit(dev - hold)
    positive = None if gap is None else _round_unit(max(0.0, gap))
    if touches == 0:
        optimism: float | None = 0.0
    elif measured == 0:
        optimism = None
    else:
        optimism = _round_unit(min(BOUND, math.sqrt(math.log(2 * touches) / (2 * measured))))
    if positive is None or optimism is None:
        concealed: float | None = None
        estimate: float | None = None
    else:
        concealed = _round_unit(min(BOUND - positive, reuse * optimism))
        estimate = _round_unit(min(BOUND, max(0.0, positive + concealed)))
    assert estimate is None or 0.0 <= estimate <= BOUND
    return {
        "gap": gap, "positive_gap": positive, "optimism": optimism, "concealed": concealed,
        "reuse": reuse, "adaptive_overfit": estimate,
    }


def _read_object(path: Path) -> dict[str, Any]:
    assert isinstance(path, Path)
    if path.is_symlink():
        raise ValueError(f"symlink is not a split file: {path}")
    if not path.is_file():
        raise ValueError(f"not a regular split file: {path}")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"split file exceeds size limit: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON split file: {path}") from exc
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


def _label(value: object, label: str) -> str:
    if not isinstance(value, str) or _NAME.fullmatch(value) is None:
        raise ValueError(f"invalid {label}")
    return value


def _names(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_TASKS:
        raise ValueError(f"{label} must be a list of 1 to {MAX_TASKS} tasks")
    names = tuple(_label(item, label) for item in value)
    if len(set(names)) != len(names):
        raise ValueError(f"duplicate {label} task")
    return names


def _iterations(value: object, known: frozenset[str]) -> tuple[Iteration, ...]:
    if not isinstance(value, list) or len(value) > MAX_ITERATIONS:
        raise ValueError(f"iterations must be a list of at most {MAX_ITERATIONS}")
    seen: set[str] = set()
    parsed: list[Iteration] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("invalid iteration")
        keys = set(item)
        if len(item) > len(ITERATION_FIELDS) or not keys <= ITERATION_FIELDS or not keys >= ITERATION_REQUIRED:
            raise ValueError("invalid iteration")
        iteration_id = _label(item["id"], "iteration")
        if iteration_id in seen:
            raise ValueError(f"duplicate iteration: {iteration_id}")
        seen.add(iteration_id)
        kind = item["kind"]
        if kind not in KINDS:
            raise ValueError(f"unknown iteration kind: {kind}")
        raw_tasks = item["tasks"]
        if not isinstance(raw_tasks, list) or len(raw_tasks) > MAX_TASKS:
            raise ValueError("invalid iteration tasks")
        used: set[str] = set()
        trials: list[Trial] = []
        for raw in raw_tasks:
            if not isinstance(raw, dict) or set(raw) != TRIAL_FIELDS:
                raise ValueError("invalid task outcome")
            name = _label(raw["name"], "task")
            if name not in known:
                raise ValueError(f"unknown task: {name}")
            if name in used:
                raise ValueError("duplicate task")
            used.add(name)
            passed, measured = raw["passed"], raw["measured"]
            if type(passed) is not int or type(measured) is not int or not 0 <= measured <= MAX_TRIALS or passed < 0:
                raise ValueError("invalid task outcome")
            if passed > measured:
                raise ValueError("passed exceeds measured")
            trials.append((name, passed, measured))
        tuning = item.get("tuning", kind in COUNT_KINDS)
        if type(tuning) is not bool:
            raise ValueError("tuning must be a boolean")
        parsed.append(Iteration(iteration_id, str(kind), tuning, tuple(trials)))
        assert len(parsed) <= MAX_ITERATIONS
    assert len(parsed) == len(seen)
    return tuple(parsed)


def load_split(path: Path) -> tuple[tuple[str, ...], tuple[str, ...], tuple[Iteration, ...]]:
    payload = _read_object(path)
    keys = set(payload)
    if len(payload) > len(ALLOWED_FIELDS) or not keys <= ALLOWED_FIELDS or not keys >= REQUIRED_FIELDS:
        raise ValueError("split object has unknown or missing fields")
    schema = payload.get("schema", SCHEMA)
    if type(schema) is not int or schema != SCHEMA:
        raise ValueError("unsupported schema")
    dev, holdout = _names(payload["dev"], "dev"), _names(payload["holdout"], "holdout")
    if set(dev) & set(holdout):
        raise ValueError("dev and holdout overlap")
    return dev, holdout, _iterations(payload["iterations"], frozenset((*dev, *holdout)))


def _selected(iterations: Sequence[Iteration], source: str) -> tuple[tuple[Iteration, ...], str]:
    if source not in RATE_SOURCES:
        raise ValueError(f"unknown rate source: {source}")
    if source == "all":
        return tuple(iterations), "all"
    reports = tuple(item for item in iterations if not item.tuning)
    if source == "report" or reports:
        return reports, "report"
    return tuple(iterations), "all"


def _collect(
    dev: Sequence[str], holdout: Sequence[str], iterations: Sequence[Iteration], selected: Sequence[Iteration],
) -> tuple[dict[str, int], tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    rows = {name: Tally() for name in (*dev, *holdout)}
    assert len(rows) == len(dev) + len(holdout) <= MAX_TASKS * 2
    rate_ids, holdout_names = {item.iteration_id for item in selected}, frozenset(holdout)
    counts = {"iterations": len(iterations), "prompt": 0, "config": 0, "report": 0, "tuning": 0, "tuning_holdout": 0}
    for iteration in iterations:
        counts[iteration.kind] += 1
        counts["tuning"] += int(iteration.tuning)
        touched = False
        for name, passed, measured in iteration.tasks:
            tally = rows[name]
            if iteration.kind == "prompt":
                tally.prompt += 1
            elif iteration.kind == "config":
                tally.config += 1
            else:
                assert iteration.kind == "report"
            if iteration.tuning:
                tally.tuning += 1
                tally.ids.append(iteration.iteration_id)
                touched = touched or name in holdout_names
            if iteration.iteration_id not in rate_ids:
                continue
            if tally.measured > MAX_TRIALS - measured:
                raise ValueError("measured trials exceed limit")
            tally.passed += passed
            tally.measured += measured
        counts["tuning_holdout"] += int(touched)
        assert counts["tuning_holdout"] <= MAX_ITERATIONS
    assert counts["prompt"] + counts["config"] + counts["report"] == counts["iterations"]
    finished = []
    for name, holdout_task in (*((item, False) for item in dev), *((item, True) for item in holdout)):
        tally = rows[name]
        assert len(tally.ids) == tally.tuning and 0 <= tally.passed <= tally.measured <= MAX_TRIALS
        finished.append({
            "task": name, "prompt_iterations": tally.prompt, "config_iterations": tally.config,
            "evaluations": tally.prompt + tally.config, "tuning_iterations": tally.tuning,
            "tuning_ids": list(tally.ids), "tuning_used": tally.tuning > 0,
            "flagged": holdout_task and tally.tuning > 0, "passed": tally.passed,
            "measured": tally.measured,
            "pass_rate": None if tally.measured == 0 else _round_unit(tally.passed / tally.measured),
        })
    return counts, tuple(finished[:len(dev)]), tuple(finished[len(dev):])


def _macro(rows: Sequence[Mapping[str, Any]]) -> tuple[float | None, int, int, int, int]:
    passed = measured = measured_tasks = 0
    total = 0.0
    for row in rows:
        row_passed, row_measured = row["passed"], row["measured"]
        assert type(row_passed) is int and type(row_measured) is int
        passed += row_passed
        measured += row_measured
        if row_measured:
            measured_tasks += 1
            total += row_passed / row_measured
        assert measured <= MAX_TRIALS * MAX_TASKS
    rate = None if measured_tasks == 0 else _round_unit(total / measured_tasks)
    assert 0 <= measured_tasks <= len(rows) <= MAX_TASKS
    return rate, len(rows), measured_tasks, passed, measured


def _findings(rows: Sequence[Mapping[str, Any]], estimate: float | None, ceiling: float) -> list[str]:
    findings = [
        f"holdout task {row['task']} used by {row['tuning_iterations']} tuning iteration(s)"
        for row in rows if row["flagged"] is True
    ]
    assert len(findings) <= MAX_TASKS
    if estimate is None:
        findings.append("adaptive overfit is unmeasured")
    elif estimate > ceiling:
        findings.append(f"adaptive overfit {estimate} exceeds {ceiling}")
    assert len(findings) <= MAX_TASKS + 2
    return findings


def _ceiling(value: float) -> float:
    if type(value) is bool or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError("max_overfit must be a finite number from 0 to 1")
    number = float(value)
    if not 0.0 <= number <= 1.0:
        raise ValueError("max_overfit must be a finite number from 0 to 1")
    return number


def _status(estimate: float | None, ceiling: float, flagged: int) -> str:
    assert flagged >= 0 and 0.0 <= ceiling <= BOUND
    if estimate is None:
        return "unmeasured"
    if flagged:
        return "flagged"
    if estimate > ceiling:
        return "overfit"
    return "clean"


def build_report(
    path: Path, *, max_overfit: float = DEFAULT_MAX_OVERFIT, rate_source: str = "auto",
) -> dict[str, Any]:
    assert isinstance(path, Path)
    ceiling = _ceiling(max_overfit)
    dev, holdout, iterations = load_split(path)
    selected, used_source = _selected(iterations, rate_source)
    counts, dev_rows, holdout_rows = _collect(dev, holdout, iterations, selected)
    dev_rate, *dev_rest = _macro(dev_rows)
    hold_rate, *hold_rest = _macro(holdout_rows)
    flagged = tuple(str(row["task"]) for row in holdout_rows if row["flagged"] is True)
    fitted = estimate_overfit(dev_rate, hold_rate, counts["tuning_holdout"], len(flagged), len(holdout_rows), hold_rest[3])
    estimate = fitted["adaptive_overfit"]
    status = _status(estimate, ceiling, len(flagged))
    report = {
        "schema": SCHEMA, "ok": status == "clean", "status": status, "max_overfit": ceiling,
        "rate_source": used_source, "bound": BOUND, "split": {"dev": list(dev), "holdout": list(holdout)},
        "counts": counts,
        "dev": {"tasks": dev_rest[0], "measured_tasks": dev_rest[1], "passed": dev_rest[2], "measured": dev_rest[3], "pass_rate": dev_rate},
        "holdout": {"tasks": hold_rest[0], "measured_tasks": hold_rest[1], "passed": hold_rest[2], "measured": hold_rest[3], "pass_rate": hold_rate},
        "gap": fitted["gap"], "positive_gap": fitted["positive_gap"], "optimism": fitted["optimism"],
        "concealed": fitted["concealed"], "reuse": fitted["reuse"], "adaptive_overfit": estimate,
        "flagged_count": len(flagged), "flagged_tasks": list(flagged),
        "holdout_tasks": [dict(row) for row in holdout_rows],
        "findings": _findings(holdout_rows, estimate, ceiling),
    }
    assert report["ok"] is (status == "clean") and report["flagged_count"] == len(flagged)
    assert estimate is None or 0.0 <= estimate <= BOUND
    return report


def _shown(value: object) -> str:
    if value is None:
        return "none"
    if type(value) is bool:
        return "yes" if value else "no"
    if type(value) is float:
        return format(value, ".12g")
    return str(value)


def format_text(report: Mapping[str, Any]) -> str:
    counts = report["counts"]
    lines = [
        f"holdout guard schema={report['schema']} ok={_shown(report['ok'])} status={report['status']} "
        f"rate_source={report['rate_source']}",
        f"iterations={counts['iterations']} prompt={counts['prompt']} config={counts['config']} "
        f"report={counts['report']} tuning={counts['tuning']} tuning_holdout={counts['tuning_holdout']}",
        f"dev_pass_rate={_shown(report['dev']['pass_rate'])} holdout_pass_rate={_shown(report['holdout']['pass_rate'])} "
        f"gap={_shown(report['gap'])} positive_gap={_shown(report['positive_gap'])}",
        f"reuse={_shown(report['reuse'])} optimism={_shown(report['optimism'])} "
        f"adaptive_overfit={_shown(report['adaptive_overfit'])} bound={_shown(report['bound'])} "
        f"max_overfit={_shown(report['max_overfit'])} flagged={report['flagged_count']}",
    ]
    for row in report["holdout_tasks"]:
        mark = "FLAG" if row["flagged"] is True else "holdout"
        lines.append(
            f"{mark} task={row['task']} prompt={row['prompt_iterations']} config={row['config_iterations']} "
            f"evaluations={row['evaluations']} tuning={row['tuning_iterations']} pass_rate={_shown(row['pass_rate'])}"
        )
        assert len(lines) <= MAX_TASKS + 8
    lines.extend(f"finding: {finding}" for finding in report["findings"])
    assert len(lines) <= MAX_TASKS * 2 + 8
    lines.append("adaptive_overfit = positive_gap + min(1 - positive_gap, reuse * sqrt(ln(2T) / (2n))); bound is 1")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.split, max_overfit=args.max_overfit, rate_source=args.rate_source)
        return _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _write(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _step(
    iteration_id: str, kind: str, tasks: Sequence[tuple[str, int, int]], tuning: object | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": iteration_id, "kind": kind,
        "tasks": [{"name": name, "passed": passed, "measured": measured} for name, passed, measured in tasks],
    }
    if tuning is not None:
        payload["tuning"] = tuning
    return payload


def _pack(
    iterations: Sequence[Mapping[str, Any]], dev: Sequence[str] = ("api", "cache"),
    holdout: Sequence[str] = ("lease", "saga"),
) -> dict[str, Any]:
    return {"schema": SCHEMA, "dev": list(dev), "holdout": list(holdout), "iterations": list(iterations)}


def _raises(path: Path, fragment: str) -> None:
    try:
        build_report(path)
    except ValueError as exc:
        assert fragment in str(exc)
        return
    raise AssertionError(fragment)


def _hold(report: Mapping[str, Any], task: str) -> Mapping[str, Any]:
    matches = [row for row in report["holdout_tasks"] if row["task"] == task]
    assert len(matches) == 1
    return matches[0]


def _dst_estimator() -> None:
    assert estimate_overfit(1.0, 1.0, 0, 0, 2, 4)["adaptive_overfit"] == 0.0
    gap = estimate_overfit(1.0, 0.5, 0, 0, 2, 4)
    optimism = round(min(1.0, math.sqrt(math.log(2) / 8)), 12)
    expected = round(min(1.0, 0.5 + round(min(0.5, 0.5 * optimism), 12)), 12)
    reused = estimate_overfit(1.0, 0.5, 1, 1, 2, 4)
    assert gap["adaptive_overfit"] == 0.5 and reused["adaptive_overfit"] == expected and 0.5 < expected <= 1.0
    hidden = estimate_overfit(0.5, 0.5, 1, 2, 2, 1)
    assert hidden["positive_gap"] == 0.0 and hidden["adaptive_overfit"] == round(math.sqrt(math.log(2) / 2), 12)
    assert estimate_overfit(0.25, 0.75, 0, 0, 1, 2)["gap"] == -0.5
    assert estimate_overfit(1.0, 0.0, 4, 1, 1, 1)["adaptive_overfit"] == 1.0
    assert estimate_overfit(None, 0.5, 0, 0, 1, 0)["adaptive_overfit"] is None
    caller: Callable[..., dict[str, float | None]] = estimate_overfit
    for args in ((1.5, 0.0, 0, 0, 1, 0), (0.0, 0.0, 1, 0, 1, 1), (True, 0.0, 0, 0, 1, 0), (0.0, 0.0, 0, 0, 0, 0)):
        try:
            caller(*args)
        except ValueError:
            continue
        raise AssertionError(args)


def _dst_reports(root: Path) -> None:
    dev = (("api", 1, 1), ("cache", 1, 1))
    hold = (("lease", 1, 2), ("saga", 1, 2))
    clean_path = root / "clean.json"
    _write(clean_path, _pack((_step("prompt-0", "prompt", dev), _step("report", "report", (*dev, ("lease", 1, 1), ("saga", 1, 1))))))
    clean = build_report(clean_path)
    assert clean["ok"] is True and clean["status"] == "clean" and clean["adaptive_overfit"] == 0.0
    assert clean["rate_source"] == "report" and _hold(clean, "lease")["evaluations"] == 0
    assert canon(clean) == canon(build_report(clean_path))
    reused_path = root / "reused.json"
    _write(reused_path, _pack((
        _step("prompt-0", "prompt", (*dev, ("lease", 0, 1))),
        _step("config-1", "config", (("saga", 1, 1),)),
        _step("report", "report", (*dev, *hold)),
    )))
    reused = build_report(reused_path)
    lease, saga = _hold(reused, "lease"), _hold(reused, "saga")
    assert (lease["prompt_iterations"], lease["config_iterations"], lease["evaluations"], lease["flagged"]) == (1, 0, 1, True)
    assert (saga["prompt_iterations"], saga["config_iterations"], saga["evaluations"], saga["flagged"]) == (0, 1, 1, True)
    assert reused["flagged_tasks"] == ["lease", "saga"] and reused["positive_gap"] == 0.5
    assert reused["adaptive_overfit"] == estimate_overfit(1.0, 0.5, 2, 2, 2, 4)["adaptive_overfit"]
    assert reused["adaptive_overfit"] > reused["positive_gap"]
    mixed = build_report(reused_path, rate_source="all")
    assert mixed["rate_source"] == "all" and _hold(mixed, "lease")["pass_rate"] != lease["pass_rate"]
    frozen_path = root / "frozen.json"
    _write(frozen_path, _pack((
        _step("prompt-frozen", "prompt", (*dev, ("lease", 0, 1)), tuning=False),
        _step("sneak", "report", (*dev, ("saga", 1, 1)), tuning=True),
    )))
    frozen = build_report(frozen_path, rate_source="report")
    assert _hold(frozen, "lease")["evaluations"] == 1 and _hold(frozen, "lease")["flagged"] is False
    assert _hold(frozen, "saga")["evaluations"] == 0 and _hold(frozen, "saga")["flagged"] is True
    assert frozen["status"] == "flagged" and build_report(frozen_path)["rate_source"] == "report"
    gap_path = root / "gap.json"
    _write(gap_path, _pack((
        _step("prompt-0", "prompt", (("api", 0, 1),)),
        _step("report", "report", (("api", 1, 1), ("lease", 0, 1))),
    ), dev=("api",), holdout=("lease",)))
    gap = build_report(gap_path)
    assert gap["adaptive_overfit"] == 1.0 and gap["status"] == "overfit" and gap["flagged_count"] == 0
    assert build_report(gap_path, max_overfit=1)["ok"] is True
    empty = root / "empty-report.json"
    _write(empty, _pack((_step("prompt-0", "prompt", (("api", 1, 1),)),)))
    assert build_report(empty, rate_source="report")["status"] == "unmeasured"
    assert build_report(empty)["rate_source"] == "all"


def _dst_faults(root: Path, clean: Path) -> None:
    base = _pack((_step("prompt-0", "prompt", (("api", 1, 1),)),))
    cases: tuple[tuple[str, dict[str, Any]], ...] = (
        ("overlap", {**base, "holdout": ["api"]}),
        ("unsupported schema", {**base, "schema": 2}),
        ("unknown iteration kind", _pack((_step("prompt-0", "tune", ()),))),
        ("tuning must be a boolean", _pack((_step("prompt-0", "prompt", (), tuning=1),))),
        ("passed exceeds measured", _pack((_step("prompt-0", "prompt", (("api", 2, 1),)),))),
    )
    for index, (fragment, payload) in enumerate(cases):
        path = root / "faults" / f"{index}.json"
        _write(path, payload)
        _raises(path, fragment)
    raw = bytearray(clean.read_bytes())
    raw[min(8, len(raw) - 1)] = ord("?")
    (root / "corrupted.json").write_bytes(raw)
    _raises(root / "corrupted.json", "invalid JSON")
    (root / "not-file.json").mkdir()
    _raises(root / "not-file.json", "not a regular split file")
    link = root / "link.json"
    link.symlink_to(clean)
    _raises(link, "symlink")
    (root / "huge.json").write_bytes(b"{" + b" " * MAX_FILE_BYTES)
    _raises(root / "huge.json", "exceeds size limit")
    _write(root / "overflow.json", _pack((
        _step("a", "report", (("lease", MAX_TRIALS, MAX_TRIALS),)),
        _step("b", "report", (("lease", 1, 1),)),
    ), dev=("api",), holdout=("lease",)))
    _raises(root / "overflow.json", "measured trials exceed limit")


def _dst_cli(root: Path, clean: Path, reused: Path, gap: Path) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and errors == ""
    for flag in ("--json", "--strict", "--out", "--split", "--max-overfit", "--rate-source"):
        assert flag in output
    code, output, errors = _capture(lambda: main(["--split", str(clean), "--json"]))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    target = root / "nested" / "guard.json"
    code, output, errors = _capture(lambda: main(["--split", str(clean), "--json", "--out", str(target)]))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"
    code, output, errors = _capture(lambda: main(["--split", str(reused), "--strict", "--json"]))
    assert code == 1 and errors == "" and json.loads(output)["status"] == "flagged"
    code, _, errors = _capture(lambda: main(["--split", str(reused), "--json"]))
    assert code == 0 and errors == ""
    code, output, errors = _capture(lambda: main(["--split", str(gap), "--max-overfit", "1", "--strict"]))
    assert code == 0 and "status=clean" in output and "adaptive_overfit=1" in output
    code, output, errors = _capture(lambda: main(["--split", str(gap), "--strict"]))
    assert code == 1 and "status=overfit" in output and "FLAG" not in output
    bad = (
        (), ("--split",), ("--split", str(clean), "--max-overfit", "nan"),
        ("--split", str(clean), "--max-overfit", "1.1"), ("--split", str(clean), "--rate-source", "peek"),
        ("--split", str(root / "missing.json")), ("--nope",),
    )
    for argv in bad:
        code, output, errors = _capture(lambda argv=argv: main(list(argv)))
        assert code == 2 and output == "" and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_estimator()
    _dst_reports(root)
    _dst_faults(root, root / "clean.json")
    _dst_cli(root, root / "clean.json", root / "reused.json", root / "gap.json")
    args = build_parser().parse_args(["--split", "unused.json"])
    assert args.split == Path("unused.json") and args.rate_source == "auto" and args.out is None
    assert args.max_overfit == DEFAULT_MAX_OVERFIT and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
