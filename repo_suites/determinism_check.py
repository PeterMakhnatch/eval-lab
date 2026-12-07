from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import builder
from .rt_common import GENESIS, MAX_ROWS, canon, check_row, make_row

SCHEMA = 1
DEFAULT_SEEDS = (3,)
MAX_SEEDS = 64
MAX_TASKS = 128
MAX_FIELDS = 32
MAX_ERROR_CHARS = 600
CONTROLS = ("policy", "oracle")
RUN_NAMES = ("a", "b")
STATUSES = ("deterministic", "diverged", "error")
STEP_FIELDS = ("ts", "kind", "seat")
Rows = list[dict[str, Any]]
Runner = Callable[[int, str, Path], Rows]
Plan = Callable[[Path, Sequence[str] | None, str], tuple[tuple[str, ...], Runner]]
Entry = tuple[float, str, str | None, dict[str, Any]]
DST_TASKS = ("alpha", "beta")
DST_SEATS = ("backend", "client")
DST_KINDS = ("claim", "push", "send", "task_done")
DST_FAULTS = {
    "data": ["data.wallclock"], "ts": ["ts"], "seat": ["seat"], "kind": ["kind"],
    "short": ["length"], "long": ["length"],
}
DST_ERRORS = ("crash", "chain")


def _seed(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        raise argparse.ArgumentTypeError("must be a nonnegative integer of at most 18 digits")
    return int(raw)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.determinism_check",
        description="Run every seed twice and report the first step whose WAL hash differs.",
    )
    parser.add_argument("--seed", type=_seed, action="append", help="fault seed, repeatable (default: 3)")
    parser.add_argument("--task", action="append", help="suite name, repeatable (default: all suites)")
    parser.add_argument("--control", choices=CONTROLS, default=CONTROLS[0])
    parser.add_argument("--fail-fast", action="store_true", help="stop after the first case that is not deterministic")
    parser.add_argument(
        "--keep-dir", type=Path,
        help="absent or empty directory that keeps both runs as runs/seed-N/TASK/{a,b}",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every case is deterministic")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _chain_error(rows: Sequence[Any]) -> str:
    if not rows:
        return "empty WAL"
    if len(rows) > MAX_ROWS:
        return "too many steps"
    prev = GENESIS
    for seq, row in enumerate(rows, start=1):
        if not check_row(row, seq, prev):
            return f"invalid chain at step {seq}"
        prev = row["entry_hash"]
    return ""


def _changed_fields(row_a: Mapping[str, Any] | None, row_b: Mapping[str, Any] | None) -> list[str]:
    if row_a is None or row_b is None:
        return ["length"]
    fields = [name for name in STEP_FIELDS if canon(row_a[name]) != canon(row_b[name])]
    data_a, data_b = row_a["data"], row_b["data"]
    fields.extend(
        f"data.{key}"
        for key in sorted(set(data_a) | set(data_b))
        if key not in data_a or key not in data_b or canon(data_a[key]) != canon(data_b[key])
    )
    return fields[:MAX_FIELDS]


def _step_view(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    return None if row is None else {name: row[name] for name in STEP_FIELDS}


def first_divergence(
    rows_a: Sequence[Mapping[str, Any]], rows_b: Sequence[Mapping[str, Any]]
) -> dict[str, Any] | None:
    assert len(rows_a) <= MAX_ROWS and len(rows_b) <= MAX_ROWS
    shared = min(len(rows_a), len(rows_b))
    index = next(
        (at for at in range(shared) if rows_a[at]["entry_hash"] != rows_b[at]["entry_hash"]), shared
    )
    if index == len(rows_a) == len(rows_b):
        return None
    row_a = rows_a[index] if index < len(rows_a) else None
    row_b = rows_b[index] if index < len(rows_b) else None
    fields = _changed_fields(row_a, row_b)
    assert fields, "a step hash differs but no step field does"
    return {
        "step": index + 1,
        "hash_a": None if row_a is None else row_a["entry_hash"],
        "hash_b": None if row_b is None else row_b["entry_hash"],
        "last_common_hash": rows_a[index - 1]["entry_hash"] if index else GENESIS,
        "fields": fields,
        "a": _step_view(row_a),
        "b": _step_view(row_b),
    }


def _run_once(runner: Runner, seed: int, task: str, run_root: Path) -> tuple[Rows, str]:
    try:
        rows = runner(seed, task, run_root)
    except Exception as exc:
        text = " ".join(f"{type(exc).__name__}: {exc}".split())
        for prefix in (str(run_root.resolve()), str(run_root)):
            text = text.replace(prefix, "<run>")
        return [], text[:MAX_ERROR_CHARS]
    return rows, _chain_error(rows)


def check_case(runner: Runner, seed: int, task: str, root: Path) -> dict[str, Any]:
    assert seed >= 0 and task and task == Path(task).name
    case: dict[str, Any] = {
        "seed": seed, "task": task, "status": "error",
        "steps_a": None, "steps_b": None, "head_a": None, "head_b": None,
        "divergence": None, "error": None,
    }
    runs: list[Rows] = []
    for name in RUN_NAMES:
        rows, error = _run_once(runner, seed, task, root / f"seed-{seed}" / task / name)
        if error:
            case["error"] = f"run {name}: {error}"
            return case
        case[f"steps_{name}"] = len(rows)
        case[f"head_{name}"] = rows[-1]["entry_hash"]
        runs.append(rows)
    divergence = first_divergence(runs[0], runs[1])
    assert (divergence is None) == (case["head_a"] == case["head_b"])
    case["divergence"] = divergence
    case["status"] = "deterministic" if divergence is None else "diverged"
    return case


def check_seeds(
    runner: Runner, seeds: Sequence[int], tasks: Sequence[str], root: Path,
    control: str = CONTROLS[0], *, fail_fast: bool = False,
) -> dict[str, Any]:
    assert isinstance(root, Path) and control in CONTROLS
    assert 0 < len(seeds) <= MAX_SEEDS and len(set(seeds)) == len(seeds)
    assert 0 < len(tasks) <= MAX_TASKS and len(set(tasks)) == len(tasks)
    pairs = [(seed, task) for seed in seeds for task in tasks]
    cases: list[dict[str, Any]] = []
    for seed, task in pairs:
        cases.append(check_case(runner, seed, task, root))
        if fail_fast and cases[-1]["status"] != "deterministic":
            break
    counts = {status: sum(case["status"] == status for case in cases) for status in STATUSES}
    assert sum(counts.values()) == len(cases) <= len(pairs)
    first = next((case for case in cases if case["status"] == "diverged"), None)
    return {
        "schema": SCHEMA,
        "ok": counts["deterministic"] == len(pairs),
        "control": control,
        "seeds": list(seeds),
        "tasks": list(tasks),
        "planned": len(pairs),
        "checked": len(cases),
        "deterministic": counts["deterministic"],
        "diverged": counts["diverged"],
        "errors": counts["error"],
        "first_divergence": None if first is None else {
            "seed": first["seed"], "task": first["task"],
            **{key: first["divergence"][key] for key in ("step", "hash_a", "hash_b")},
        },
        "cases": cases,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = ["Repo suites determinism check"]
    for case in report["cases"]:
        head = f"seed={case['seed']} task={case['task']} control={report['control']}"
        divergence = case["divergence"]
        if case["status"] == "deterministic":
            lines.append(f"PASS {head} steps={case['steps_a']} head={case['head_a']}")
        elif divergence is None:
            lines.append(f"ERROR {head} {case['error']}")
        else:
            lines.append(
                f"DIVERGED {head} step={divergence['step']} hash_a={divergence['hash_a']} "
                f"hash_b={divergence['hash_b']} fields={','.join(divergence['fields'])}"
            )
            lines.append(f"  last_common_hash={divergence['last_common_hash']}")
            for name in RUN_NAMES:
                view = divergence[name]
                shown = "absent" if view is None else " ".join(f"{key}={view[key]}" for key in STEP_FIELDS)
                lines.append(f"  {name}: {shown}")
    for key in ("ok", "planned", "checked", "deterministic", "diverged", "errors"):
        lines.append(f"{key}={report[key]}")
    return "\n".join(lines) + "\n"


def _world_runner(out: Path, control: str) -> Runner:
    from . import sim
    from ._sim_policies_ext import load_gold, solve_seat
    from .controls import World, run_policies

    assert control in CONTROLS

    def run(seed: int, task: str, run_root: Path) -> Rows:
        scenario = sim.SCENARIOS[task]
        world = World(out / task, run_root, fault_seed=seed)
        world.start()
        try:
            if control == "oracle":
                for seat in scenario.order:
                    solve_seat(world, seat)
            else:
                label = "naive" if scenario.naive else "literal_policy"
                rng = random.Random(f"{seed}|{task}|{label}")
                run_policies(world, scenario.policies(world, load_gold(world)), rng)
            status, _ = world.close()
            if status != 200:
                raise RuntimeError(f"hub close returned {status}")
        finally:
            world.stop()
        return world.rows()

    return run


def _world_plan(root: Path, tasks: Sequence[str] | None, control: str) -> tuple[tuple[str, ...], Runner]:
    from . import sim

    known = tuple(sim.SCENARIOS)
    assert 0 < len(known) <= MAX_TASKS
    chosen = tuple(dict.fromkeys(tasks)) if tasks else known
    for task in chosen:
        if task not in sim.SCENARIOS:
            raise ValueError(f"unknown task: {task}; expected one of {', '.join(sorted(known))}")
    contents = tuple(content for content in builder.all_contents() if content.name in chosen)
    assert len(contents) == len(chosen)
    out = root / "suites"
    builder.generate(out, modes=("team",), contents=contents)
    return chosen, _world_runner(out, control)


@contextmanager
def _workspace(keep_dir: Path | None) -> Iterator[Path]:
    if keep_dir is None:
        with tempfile.TemporaryDirectory(prefix="rs-determinism-") as raw:
            yield Path(raw)
        return
    if keep_dir.is_symlink() or (keep_dir.exists() and not keep_dir.is_dir()):
        raise ValueError(f"--keep-dir is not a directory: {keep_dir}")
    if keep_dir.is_dir() and any(keep_dir.iterdir()):
        raise ValueError(f"--keep-dir must be absent or empty: {keep_dir}")
    keep_dir.mkdir(parents=True, exist_ok=True)
    yield keep_dir


def _run(argv: Sequence[str] | None, plan: Plan) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        seeds = tuple(dict.fromkeys(args.seed or DEFAULT_SEEDS))
        if len(seeds) > MAX_SEEDS:
            raise ValueError(f"at most {MAX_SEEDS} distinct seeds are allowed")
        with _workspace(args.keep_dir) as root:
            tasks, runner = plan(root, args.task, args.control)
            report = check_seeds(
                runner, seeds, tasks, root / "runs", args.control, fail_fast=args.fail_fast
            )
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    return _run(argv, _world_plan)


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_entries(seed: int, task: str, steps: int) -> list[Entry]:
    assert 2 <= steps <= 64
    rng = random.Random(f"{seed}|{task}")
    entries: list[Entry] = [(0.0, "world_started", None, {"task": task, "seats": list(DST_SEATS)})]
    for index in range(1, steps - 1):
        seat = DST_SEATS[rng.randrange(len(DST_SEATS))]
        kind = DST_KINDS[rng.randrange(len(DST_KINDS))]
        entries.append((float(index), kind, seat, {"n": rng.randrange(1000)}))
    refs = {"refs/heads/main": f"{rng.getrandbits(160):040x}"}
    entries.append((float(steps - 1), "world_closed", None, {"refs": refs}))
    return entries


def _dst_chain(entries: Sequence[Entry]) -> Rows:
    rows: Rows = []
    prev = GENESIS
    for seq, (ts, kind, seat, data) in enumerate(entries, start=1):
        row = make_row(prev, seq, ts, kind, seat, data)
        prev = row["entry_hash"]
        rows.append(row)
    return rows


def _dst_fault(entries: list[Entry], fault: str, at: int) -> list[Entry]:
    assert fault in DST_FAULTS and 1 <= at <= len(entries)
    if fault == "short":
        return entries[: at - 1]
    if fault == "long":
        return [*entries, (entries[-1][0] + 1.0, "late_write", None, {})]
    ts, kind, seat, data = entries[at - 1]
    changed: dict[str, Entry] = {
        "data": (ts, kind, seat, {**data, "wallclock": at}),
        "ts": (ts + 0.5, kind, seat, data),
        "seat": (ts, kind, "intruder", data),
        "kind": (ts, "fault", seat, data),
    }
    return [*entries[: at - 1], changed[fault], *entries[at:]]


def _dst_runner(steps: int, fault: str = "", at: int = 0) -> Runner:
    assert fault == "" or fault in DST_FAULTS or fault in DST_ERRORS

    def run(seed: int, task: str, run_root: Path) -> Rows:
        entries = _dst_entries(seed, task, steps)
        if not fault or run_root.name != RUN_NAMES[1]:
            return _dst_chain(entries)
        if fault == "crash":
            raise RuntimeError(f"hub exited before becoming ready in {run_root}")
        if fault == "chain":
            rows = _dst_chain(entries)
            rows[at - 1]["entry_hash"] = "f" * 64
            return rows
        return _dst_chain(_dst_fault(entries, fault, at))

    return run


def _dst_plan(fault: str = "", at: int = 0, seen: list[Path] | None = None) -> Plan:
    def plan(root: Path, tasks: Sequence[str] | None, control: str) -> tuple[tuple[str, ...], Runner]:
        assert root.is_dir() and control in CONTROLS
        if seen is not None:
            seen.append(root)
        return tuple(tasks or DST_TASKS), _dst_runner(9, fault, at)

    return plan


def _dst_clean(root: Path) -> None:
    seeds = (3, 17)
    runner = _dst_runner(12)
    first = check_seeds(runner, seeds, DST_TASKS, root / "first")
    second = check_seeds(runner, seeds, DST_TASKS, root / "second")
    assert canon(first) == canon(second)
    assert first["ok"] and first["planned"] == first["checked"] == first["deterministic"] == 4
    assert first["diverged"] == first["errors"] == 0 and first["first_divergence"] is None
    cases = first["cases"]
    assert [(case["seed"], case["task"]) for case in cases] == [
        (seed, task) for seed in seeds for task in DST_TASKS
    ]
    assert all(case["steps_a"] == case["steps_b"] == 12 for case in cases)
    assert all(case["head_a"] == case["head_b"] and case["divergence"] is None for case in cases)
    assert len({case["head_a"] for case in cases}) == 4
    integer = _dst_chain([(0.0, "push", "backend", {"n": 1})])
    floating = _dst_chain([(0.0, "push", "backend", {"n": 1.0})])
    typed = first_divergence(integer, floating)
    assert typed is not None and typed["step"] == 1 and typed["fields"] == ["data.n"]
    assert typed["last_common_hash"] == GENESIS and first_divergence(integer, integer) is None


def _dst_expect(case: Mapping[str, Any], clean: Rows, fault: str, at: int) -> None:
    steps = len(clean)
    assert case["steps_a"] == steps and case["head_a"] == clean[-1]["entry_hash"]
    if fault in DST_ERRORS:
        crash = "RuntimeError: hub exited before becoming ready in <run>"
        expected = crash if fault == "crash" else f"invalid chain at step {at}"
        assert case["status"] == "error" and case["error"] == f"run b: {expected}"
        assert case["divergence"] is None and case["head_b"] is None and case["steps_b"] is None
        return
    step = steps + 1 if fault == "long" else at
    divergence = case["divergence"]
    assert case["status"] == "diverged" and case["error"] is None and divergence is not None
    assert divergence["step"] == step and divergence["fields"] == DST_FAULTS[fault]
    assert divergence["last_common_hash"] == (clean[step - 2]["entry_hash"] if step > 1 else GENESIS)
    assert divergence["hash_a"] == (clean[step - 1]["entry_hash"] if step <= steps else None)
    assert divergence["hash_a"] != divergence["hash_b"] and case["head_a"] != case["head_b"]
    assert (divergence["a"] is None) == (divergence["hash_a"] is None) == (fault == "long")
    assert (divergence["b"] is None) == (divergence["hash_b"] is None) == (fault == "short")
    lengths = {"short": at - 1, "long": steps + 1}
    assert case["steps_b"] == lengths.get(fault, steps)


def _dst_faults(root: Path) -> None:
    rng = random.Random("repo-suites-determinism-check")
    names = (*DST_FAULTS, *DST_ERRORS)
    for index in range(64):
        fault = names[index % len(names)]
        steps = rng.randrange(3, 40)
        at = rng.randrange(2 if fault == "short" else 1, steps + 1)
        seed = rng.randrange(1000)
        case = check_case(_dst_runner(steps, fault, at), seed, "alpha", root / f"fault-{index}")
        _dst_expect(case, _dst_chain(_dst_entries(seed, "alpha", steps)), fault, at)
    calls: list[str] = []

    def broken(seed: int, task: str, run_root: Path) -> Rows:
        calls.append(run_root.name)
        raise OSError(f"disk full after seed {seed} task {task}")

    case = check_case(broken, 3, "alpha", root / "broken")
    assert calls == ["a"] and case["status"] == "error" and case["steps_a"] is None
    assert case["error"] == "run a: OSError: disk full after seed 3 task alpha"
    empty = check_case(lambda seed, task, run_root: [], 3, "alpha", root / "empty")
    assert empty["status"] == "error" and empty["error"] == "run a: empty WAL"


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--seed", "--task", "--json", "--strict", "--out"))
    usage_errors = (
        ("--seed", "-1"), ("--seed", "x"), ("--control", "nop"), ("--task",),
        ("--task", "not-a-real-suite"),
    )
    for argv in usage_errors:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    many = [value for seed in range(MAX_SEEDS + 1) for value in ("--seed", str(seed))]
    code, output, errors = _capture(lambda: _run(many, _dst_plan()))
    assert code == 2 and output == "" and "distinct seeds" in errors
    target = root / "nested" / "report.json"
    argv = ("--seed", "3", "--seed", "17", "--seed", "3", "--task", "alpha", "--json", "--strict")
    code, output, errors = _capture(lambda: _run((*argv, "--out", str(target)), _dst_plan()))
    report = json.loads(output)
    assert code == 0 and errors == "" and report["ok"] and report["schema"] == SCHEMA
    assert report["seeds"] == [3, 17] and report["tasks"] == ["alpha"] and report["checked"] == 2
    assert output == canon(report) + "\n" == target.read_text(encoding="utf-8")
    code, text, errors = _capture(lambda: _run((), _dst_plan()))
    assert code == 0 and errors == "" and text.endswith("deterministic=2\ndiverged=0\nerrors=0\n")
    assert text.startswith("Repo suites determinism check\nPASS seed=3 task=alpha control=policy steps=9")
    keep = root / "keep"
    seen: list[Path] = []
    code, _, errors = _capture(lambda: _run(("--keep-dir", str(keep)), _dst_plan(seen=seen)))
    assert code == 0 and errors == "" and seen == [keep] and keep.is_dir()
    (keep / "stale").write_text("", encoding="utf-8")
    code, output, errors = _capture(lambda: _run(("--keep-dir", str(keep)), _dst_plan(seen=seen)))
    assert code == 2 and output == "" and "absent or empty" in errors and seen == [keep]
    task = builder.all_contents()[0].name
    tasks, runner = _world_plan(root / "plan", [task, task], "oracle")
    assert tasks == (task,) and callable(runner)
    assert (root / "plan" / "suites" / task / "environment/hub/hub_config.json").is_file()


def _dst_cli_faults() -> None:
    plan = _dst_plan("data", 4)
    code, output, errors = _capture(lambda: _run(("--json", "--strict"), plan))
    report = json.loads(output)
    assert code == 1 and errors == "" and not report["ok"]
    assert report["planned"] == report["checked"] == report["diverged"] == 2
    first = report["first_divergence"]
    divergence = report["cases"][0]["divergence"]
    assert first == {
        "seed": 3, "task": "alpha", "step": 4,
        "hash_a": divergence["hash_a"], "hash_b": divergence["hash_b"],
    }
    assert len(first["hash_a"]) == len(first["hash_b"]) == 64 and first["hash_a"] != first["hash_b"]
    code, again, errors = _capture(lambda: _run(("--json",), plan))
    assert code == 0 and errors == "" and again == output
    argv = ("--strict", "--fail-fast", "--control", "oracle")
    code, text, errors = _capture(lambda: _run(argv, plan))
    assert code == 1 and errors == "" and "planned=2\nchecked=1\n" in text
    line = (
        f"DIVERGED seed=3 task=alpha control=oracle step=4 hash_a={first['hash_a']} "
        f"hash_b={first['hash_b']} fields=data.wallclock\n"
        f"  last_common_hash={divergence['last_common_hash']}\n  a: ts=3.0 kind="
    )
    assert line in text and "PASS" not in text
    code, text, errors = _capture(lambda: _run(("--strict", "--task", "beta"), _dst_plan("short", 5)))
    assert code == 1 and errors == "" and " step=5 " in text and "hash_b=None fields=length" in text
    assert "\n  b: absent\n" in text
    code, output, errors = _capture(lambda: _run(("--json", "--strict"), _dst_plan("crash")))
    report = json.loads(output)
    assert code == 1 and errors == "" and not report["ok"] and report["errors"] == 2
    assert report["first_divergence"] is None and report["diverged"] == 0
    code, text, errors = _capture(lambda: _run((), _dst_plan("chain", 2)))
    assert code == 0 and errors == "" and "ERROR seed=3 task=alpha control=policy run b: invalid chain at step 2" in text


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-determinism-dst-", dir=root) as raw:
        work = Path(raw)
        _dst_clean(work / "clean")
        _dst_faults(work / "faults")
        _dst_cli(work / "cli")
        _dst_cli_faults()
    args = build_parser().parse_args(())
    assert args.seed is None and args.task is None and args.control == CONTROLS[0]
    assert args.keep_dir is None and args.out is None
    assert not args.fail_fast and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
