from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import GENESIS, canon, make_row, sha256_text

SCHEMA = 1
KINDS = ("native", "harbor")
ORDERS = ("forward", "reverse")
LABEL_SCHEMES = ("shared", "distinct")
VERDICTS = (("pass", 1.0), ("fail", 0.0))
DEFAULT_TASK = "api"
DEFAULT_SEED = 7
MAX_SEED = (1 << 31) - 1
MAX_EVENTS = 8
MAX_ROWS = 64
DST_SEEDS = (0, 7, 4242, MAX_SEED)
TASK_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
Ingest = Callable[[Path, Path], object]


def _task_name(raw: str) -> str:
    if not TASK_RE.fullmatch(raw):
        raise argparse.ArgumentTypeError("must match [a-z0-9][a-z0-9_-]{0,63}")
    return raw


def _seed(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer in [0, {MAX_SEED}]") from exc
    if not 0 <= value <= MAX_SEED:
        raise argparse.ArgumentTypeError(f"must be an integer in [0, {MAX_SEED}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_run_key_isolation",
        description=(
            "Ingest two run IDs with the same task and seed but opposite verdicts into a fresh store "
            "in both orders, reopen it read-only, and check that both verdicts survive."
        ),
    )
    parser.add_argument("--task", type=_task_name, default=DEFAULT_TASK)
    parser.add_argument("--seed", type=_seed, default=DEFAULT_SEED)
    parser.add_argument("--kind", choices=(*KINDS, "all"), default="all")
    parser.add_argument("--labels", choices=LABEL_SCHEMES, default="shared")
    parser.add_argument("--work", type=Path)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def run_ids(task: str, seed: int) -> dict[str, str]:
    assert TASK_RE.fullmatch(task) and 0 <= seed <= MAX_SEED
    ids = {verdict: f"{task}-seed{seed}-{sha256_text(f'{task}|{seed}|{verdict}')[:12]}" for verdict, _ in VERDICTS}
    assert len(set(ids.values())) == len(VERDICTS)
    return ids


def _wal_lines(task: str, seed: int) -> list[str]:
    rng = random.Random(f"{task}|{seed}")
    steps = rng.randint(1, MAX_EVENTS - 2)
    entries: list[tuple[str, str | None, dict[str, Any]]] = [
        ("world_started", None, {"task": task, "mode": "solo", "seats": ["solo"], "seed": seed}),
        *(("task_done", "solo", {"step": index}) for index in range(steps)),
        ("world_closed", None, {}),
    ]
    assert len(entries) <= MAX_EVENTS
    lines: list[str] = []
    prev, now = GENESIS, 1.0
    for seq, (kind, seat, data) in enumerate(entries, start=1):
        now += rng.randint(1, 120) / 8
        row = make_row(prev, seq, now, kind, seat, data)
        prev = row["entry_hash"]
        lines.append(canon(row))
    return lines


def _label(kind: str, scheme: str, task: str, seed: int, verdict: str) -> str:
    assert kind in KINDS and scheme in LABEL_SCHEMES
    base = f"{task}__seed{seed}" if kind == "harbor" else f"{task}-seed-{seed}"
    return base if scheme == "shared" else f"{base}-{verdict}"


def _write_native(target: Path, task: str, seed: int, run_id: str, reward: float, label: str) -> None:
    target.mkdir(parents=True)
    (target / "events.jsonl").write_text("\n".join(_wal_lines(task, seed)) + "\n", encoding="utf-8")
    summary = {"label": label, "run_id": run_id, "task": task, "mode": "solo", "reward": reward, "seed": seed}
    (target / "summary.json").write_text(canon(summary) + "\n", encoding="utf-8")


def _write_harbor(target: Path, task: str, seed: int, run_id: str, reward: float, label: str) -> None:
    trial = target / label
    (trial / "agent").mkdir(parents=True)
    result = {
        "id": run_id, "task_name": task, "trial_name": label, "seed": seed,
        "verifier_result": {"rewards": {"reward": reward}},
    }
    (trial / "result.json").write_text(canon(result) + "\n", encoding="utf-8")
    trajectory = {"steps": [{"step_id": 1, "source": "user", "message": f"solve {task} with seed {seed}"}]}
    (trial / "agent" / "trajectory.json").write_text(canon(trajectory) + "\n", encoding="utf-8")


def _write_fixtures(case_root: Path, kind: str, scheme: str, task: str, seed: int) -> dict[str, Path]:
    ids = run_ids(task, seed)
    writer = _write_native if kind == "native" else _write_harbor
    targets: dict[str, Path] = {}
    for verdict, reward in VERDICTS:
        target = case_root / f"run-{verdict}"
        writer(target, task, seed, ids[verdict], reward, _label(kind, scheme, task, seed, verdict))
        targets[verdict] = target
    return targets


def _verdict(reward: object) -> str:
    if reward == 1.0:
        return "pass"
    if reward == 0.0:
        return "fail"
    return "unknown"


def reopen_verdicts(db: Path) -> dict[str, str]:
    result = store.query_sql(db, "SELECT run_id, reward FROM runs ORDER BY run_id", limit=MAX_ROWS)
    if result["truncated"]:
        raise ValueError(f"store holds more than {MAX_ROWS} runs")
    observed: dict[str, str] = {}
    for run_id, reward in result["rows"]:
        observed[str(run_id)] = _verdict(reward)
    return observed


def _compare(prefix: str, expected: Mapping[str, str], observed: Mapping[str, str]) -> list[str]:
    findings: list[str] = []
    for run_id, verdict in sorted(expected.items()):
        if run_id not in observed:
            findings.append(f"{prefix}: verdict_lost run={run_id} expected={verdict}")
        elif observed[run_id] != verdict:
            findings.append(f"{prefix}: verdict_flipped run={run_id} expected={verdict} observed={observed[run_id]}")
    findings.extend(
        f"{prefix}: unexpected_run run={run_id} observed={observed[run_id]}"
        for run_id in sorted(observed) if run_id not in expected
    )
    return findings


def _ingest_sequence(
    db: Path, targets: Mapping[str, Path], ids: Mapping[str, str], sequence: Sequence[str], ingest: Ingest, prefix: str,
) -> list[str]:
    for step, verdict in enumerate(sequence, start=1):
        try:
            ingest(db, targets[verdict])
        except (OSError, ValueError, sqlite3.Error) as exc:
            return [f"{prefix}: ingest_error step={step} run={ids[verdict]} error={type(exc).__name__}"]
    return []


def _probe_case(case_root: Path, kind: str, order: str, scheme: str, task: str, seed: int, ingest: Ingest) -> dict[str, Any]:
    assert kind in KINDS and order in ORDERS
    case_root.mkdir(parents=True)
    targets = _write_fixtures(case_root, kind, scheme, task, seed)
    ids = run_ids(task, seed)
    names = [verdict for verdict, _ in VERDICTS]
    sequence = names if order == "forward" else names[::-1]
    db = case_root / "store.db"
    prefix = f"{kind}/{order}"
    findings = _ingest_sequence(db, targets, ids, sequence, ingest, prefix)
    observed: dict[str, str] = {}
    try:
        observed = reopen_verdicts(db)
    except (OSError, ValueError, sqlite3.Error) as exc:
        findings.append(f"{prefix}: reopen_error error={type(exc).__name__}")
    expected = {ids[verdict]: verdict for verdict in names}
    findings.extend(_compare(prefix, expected, observed))
    return {
        "kind": kind, "order": order, "ingested": [ids[verdict] for verdict in sequence],
        "expected": expected, "observed": observed, "findings": findings,
    }


def _survivors(observed: Mapping[str, str]) -> str:
    return ",".join(sorted(observed.values())) or "none"


def build_report(
    work: Path, task: str, seed: int, kinds: Sequence[str], scheme: str, ingest: Ingest | None = None,
) -> dict[str, Any]:
    assert isinstance(work, Path) and scheme in LABEL_SCHEMES
    assert 0 < len(kinds) <= len(KINDS) and set(kinds) <= set(KINDS)
    chosen = _store_ingest if ingest is None else ingest
    cases: list[dict[str, Any]] = []
    findings: list[str] = []
    for kind in kinds:
        by_order: dict[str, dict[str, str]] = {}
        for order in ORDERS:
            case = _probe_case(work / kind / order, kind, order, scheme, task, seed, chosen)
            cases.append(case)
            findings.extend(case["findings"])
            by_order[order] = case["observed"]
        forward, reverse = by_order["forward"], by_order["reverse"]
        if forward != reverse:
            findings.append(f"{kind}: order_dependent forward={_survivors(forward)} reverse={_survivors(reverse)}")
    return {
        "schema": SCHEMA, "task": task, "seed": seed, "labels": scheme, "kinds": list(kinds),
        "run_ids": run_ids(task, seed), "cases": cases, "findings": findings, "ok": not findings,
    }


def _store_ingest(db: Path, target: Path) -> None:
    store.ingest_path(db, target)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"store run key isolation: task={report['task']} seed={report['seed']} labels={report['labels']} "
        f"ok={str(report['ok']).lower()} findings={len(report['findings'])}"
    ]
    for case in report["cases"]:
        lost = sum(run_id not in case["observed"] for run_id in case["expected"])
        lines.append(
            f"case kind={case['kind']} order={case['order']} ingested={','.join(case['ingested'])} "
            f"survivors={_survivors(case['observed'])} lost={lost}"
        )
    lines.extend(f"finding {finding}" for finding in report["findings"])
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def _prepare_work(work: Path) -> None:
    if work.exists() and (not work.is_dir() or any(work.iterdir())):
        raise ValueError(f"work directory must be absent or empty: {work}")
    work.mkdir(parents=True, exist_ok=True)


def _execute(args: argparse.Namespace, ingest: Ingest | None) -> int:
    kinds = KINDS if args.kind == "all" else (args.kind,)
    if args.work is not None:
        _prepare_work(args.work)
        return _emit(args, build_report(args.work, args.task, args.seed, kinds, args.labels, ingest))
    with tempfile.TemporaryDirectory(prefix="repo-suites-run-key-") as raw:
        report = build_report(Path(raw), args.task, args.seed, kinds, args.labels, ingest)
    return _emit(args, report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, None)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def fixture_record(target: Path) -> tuple[str, str, float]:
    summary = target / "summary.json"
    if summary.is_file():
        data = json.loads(summary.read_text(encoding="utf-8"))
        return str(data["run_id"]), str(data["label"]), float(data["reward"])
    trials = sorted(child for child in target.iterdir() if (child / "result.json").is_file())
    assert len(trials) == 1, trials
    data = json.loads((trials[0] / "result.json").read_text(encoding="utf-8"))
    return str(data["id"]), str(data["trial_name"]), float(data["verifier_result"]["rewards"]["reward"])


def _keyed_ingest(by_label: bool) -> Ingest:
    def ingest(db: Path, target: Path) -> None:
        run_id, label, reward = fixture_record(target)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS runs(run_key TEXT PRIMARY KEY, run_id TEXT, reward REAL)")
            conn.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?)", (label if by_label else run_id, run_id, reward))
    return ingest


def _flip_after(inner: Ingest, run_id: str) -> Ingest:
    def ingest(db: Path, target: Path) -> None:
        inner(db, target)
        if fixture_record(target)[0] == run_id:
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("UPDATE runs SET reward = 1.0 - reward WHERE run_id=?", (run_id,))
    return ingest


def _fail_on(inner: Ingest, step: int) -> Ingest:
    assert step >= 1
    calls = [0]

    def ingest(db: Path, target: Path) -> None:
        calls[0] += 1
        if calls[0] == step:
            raise sqlite3.OperationalError("database is locked")
        inner(db, target)
    return ingest


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _assert_consistent(report: Mapping[str, Any]) -> None:
    assert report["ok"] == (not report["findings"])
    assert report["run_ids"] == run_ids(report["task"], report["seed"])
    observed_by: dict[tuple[str, str], Mapping[str, str]] = {}
    for case in report["cases"]:
        expected, observed = case["expected"], case["observed"]
        assert set(expected) == set(report["run_ids"].values())
        assert (not case["findings"]) == (observed == expected)
        assert set(case["findings"]) <= set(report["findings"])
        observed_by[(case["kind"], case["order"])] = observed
    for kind in report["kinds"]:
        dependent = any(finding.startswith(f"{kind}: order_dependent") for finding in report["findings"])
        assert dependent == (observed_by[(kind, "forward")] != observed_by[(kind, "reverse")])


def _dst_reference(root: Path) -> None:
    for seed in DST_SEEDS:
        ids = run_ids(DEFAULT_TASK, seed)
        isolated = build_report(root / f"iso-{seed}", DEFAULT_TASK, seed, KINDS, "shared", _keyed_ingest(False))
        _assert_consistent(isolated)
        assert isolated["ok"] and len(isolated["cases"]) == len(KINDS) * len(ORDERS)
        collided = build_report(root / f"collide-{seed}", DEFAULT_TASK, seed, KINDS, "shared", _keyed_ingest(True))
        _assert_consistent(collided)
        assert not collided["ok"]
        assert sum(": verdict_lost " in finding for finding in collided["findings"]) == len(KINDS) * len(ORDERS)
        for case in collided["cases"]:
            survivor = case["ingested"][-1]
            assert case["observed"] == {survivor: case["expected"][survivor]}
        for kind in KINDS:
            assert f"{kind}: order_dependent forward=fail reverse=pass" in collided["findings"]
        apart = build_report(root / f"apart-{seed}", DEFAULT_TASK, seed, KINDS, "distinct", _keyed_ingest(True))
        assert apart["ok"] and apart["run_ids"] == ids
        _assert_consistent(apart)


def _dst_real(root: Path) -> None:
    first = build_report(root / "first", "queue", 11, KINDS, "distinct")
    second = build_report(root / "second", "queue", 11, KINDS, "distinct")
    assert canon(first) == canon(second)
    assert first["ok"], first["findings"]
    _assert_consistent(first)
    shared = build_report(root / "shared", "queue", 11, KINDS, "shared")
    _assert_consistent(shared)
    for case in shared["cases"]:
        assert set(case["observed"]) <= set(case["expected"])
        assert case["observed"], case


def _dst_faults(root: Path) -> None:
    ids = run_ids(DEFAULT_TASK, DEFAULT_SEED)
    flipped = build_report(root / "flip", DEFAULT_TASK, DEFAULT_SEED, KINDS, "distinct", _flip_after(_store_ingest, ids["pass"]))
    _assert_consistent(flipped)
    assert len(flipped["findings"]) == len(KINDS) * len(ORDERS)
    assert all(f"verdict_flipped run={ids['pass']} expected=pass observed=fail" in item for item in flipped["findings"])
    broken = build_report(root / "broken", DEFAULT_TASK, DEFAULT_SEED, ("native",), "distinct", _fail_on(_store_ingest, 2))
    _assert_consistent(broken)
    assert broken["findings"] == [
        f"native/forward: ingest_error step=2 run={ids['fail']} error=OperationalError",
        f"native/forward: verdict_lost run={ids['fail']} expected=fail",
        "native: order_dependent forward=pass reverse=fail,pass",
    ]
    empty = build_report(root / "empty", DEFAULT_TASK, DEFAULT_SEED, ("harbor",), "distinct", _fail_on(_keyed_ingest(False), 1))
    _assert_consistent(empty)
    assert empty["findings"][:2] == [
        f"harbor/forward: ingest_error step=1 run={ids['pass']} error=OperationalError",
        "harbor/forward: reopen_error error=OperationalError",
    ]
    lost = sorted(f"harbor/forward: verdict_lost run={ids[verdict]} expected={verdict}" for verdict, _ in VERDICTS)
    assert empty["findings"][2:] == [*lost, "harbor: order_dependent forward=none reverse=fail,pass"]


def _dst_cli_errors(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--labels" in output and errors == ""
    occupied = root / "occupied"
    occupied.mkdir(parents=True)
    (occupied / "keep").write_text("x", encoding="utf-8")
    invalid = (
        ("--seed", "-1"), ("--seed", "x"), ("--seed", str(MAX_SEED + 1)), ("--task", "Bad Task"),
        ("--task", ""), ("--kind", "other"), ("--labels", "other"), ("--work", str(occupied)),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors and "Traceback" not in errors, argv
    assert (occupied / "keep").read_text(encoding="utf-8") == "x"


def _dst_cli(root: Path) -> None:
    _dst_cli_errors(root)
    code, output, errors = _capture(lambda: main(("--labels", "distinct", "--kind", "harbor", "--strict", "--json")))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    assert json.loads(output)["ok"] and json.loads(output)["kinds"] == ["harbor"]
    code, output, errors = _capture(lambda: main(("--json", "--seed", "3")))
    report = json.loads(output)
    assert code == 0 and errors == "" and report["seed"] == 3
    _assert_consistent(report)
    code, _, errors = _capture(lambda: main(("--json", "--seed", "3", "--strict")))
    assert code == int(not report["ok"]) and errors == ""
    strict = build_parser().parse_args(("--strict", "--json"))
    assert _capture(lambda: _execute(strict, _keyed_ingest(True)))[0] == 1
    assert _capture(lambda: _execute(strict, _keyed_ingest(False)))[0] == 0
    target = root / "nested" / "isolation.json"
    work = root / "work"
    argv = ("--json", "--seed", "3", "--out", str(target), "--work", str(work))
    code, output, errors = _capture(lambda: main(argv))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    assert (work / "native" / "forward" / "store.db").is_file()
    code, output, errors = _capture(lambda: main(("--labels", "distinct", "--kind", "native")))
    assert code == 0 and errors == "" and output.startswith("store run key isolation: task=api seed=7")
    assert "ok=true findings=0" in output and output.count("\ncase kind=native") == len(ORDERS)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_reference(root / "reference")
    _dst_real(root / "real")
    _dst_faults(root / "faults")
    _dst_cli(root / "cli")
    defaults = build_parser().parse_args(())
    assert defaults.task == DEFAULT_TASK and defaults.seed == DEFAULT_SEED
    assert defaults.kind == "all" and defaults.labels == "shared"
    assert defaults.work is None and defaults.out is None
    assert not defaults.strict and not defaults.json


if __name__ == "__main__":
    raise SystemExit(main())
