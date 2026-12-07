from __future__ import annotations

import argparse
import hashlib
import json
import random
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import rt_common, wal_verify
from .rt_common import canon

SCHEMA = 1
DEFAULT_INTERVAL = 64
DEFAULT_KEEP_TAIL = 16
DEFAULT_LIMIT = 5000
MAX_LIMIT = 100_000
MAX_SAVINGS_BYTES = 1 << 40
MAX_TREE_FILES = 10_000
WAL_NAMES = ("events.wal", "events.jsonl")
NO_SEAT = "<none>"
STATUSES = ("ok", "missing", "corrupt", "unreadable", "unstable")
DST_SEEDS = (20261206, 7, 4242)
DST_FAULTS = ("tamper", "prev_hash", "truncate", "missing", "unreadable", "unstable")
DST_KINDS = ("push", "claim", "message", "handoff")
DST_SEATS = ("alice", "bob", None)
Rows = list[dict[str, Any]]
Reader = Callable[[Path], tuple[Rows, str]]


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    assert 0 <= low <= high

    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.wal_compact",
        description="Plan WAL checkpoint compaction and byte savings without writing any WAL.",
    )
    parser.add_argument("--runs-dir", type=Path, required=True)
    parser.add_argument(
        "--interval", type=_bounded_int(1, rt_common.MAX_ROWS), default=DEFAULT_INTERVAL
    )
    parser.add_argument(
        "--keep-tail", type=_bounded_int(0, rt_common.MAX_ROWS), default=DEFAULT_KEEP_TAIL
    )
    parser.add_argument(
        "--min-savings-bytes", type=_bounded_int(0, MAX_SAVINGS_BYTES), default=0
    )
    parser.add_argument("--limit", type=_bounded_int(1, MAX_LIMIT), default=DEFAULT_LIMIT)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _empty_state() -> dict[str, Any]:
    return {"rows": 0, "last_seq": 0, "first_ts": None, "last_ts": None, "kinds": {}, "seats": {}}


def _fold(rows: Sequence[Mapping[str, Any]], start: Mapping[str, Any] | None = None) -> dict[str, Any]:
    state = _empty_state() if start is None else {
        **start, "kinds": dict(start["kinds"]), "seats": dict(start["seats"])
    }
    kinds: dict[str, int] = state["kinds"]
    seats: dict[str, int] = state["seats"]
    for row in rows:
        assert row["seq"] == state["last_seq"] + 1, row["seq"]
        state["rows"] += 1
        state["last_seq"] = row["seq"]
        if state["first_ts"] is None:
            state["first_ts"] = row["ts"]
        state["last_ts"] = row["ts"]
        kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
        seat = NO_SEAT if row["seat"] is None else row["seat"]
        seats[seat] = seats.get(seat, 0) + 1
    assert state["rows"] == state["last_seq"]
    return state


def _checkpoint_seq(rows: int, interval: int, keep_tail: int) -> int:
    assert rows >= 0 and interval >= 1 and keep_tail >= 0
    through = max(rows - keep_tail, 0) // interval * interval
    assert 0 <= through <= rows and through % interval == 0
    return through


def _wal_path(run_dir: Path) -> Path | None:
    for name in WAL_NAMES:
        path = run_dir / name
        if path.exists() or path.is_symlink():
            return path
    return None


def _scan(path: Path, rows: Sequence[Mapping[str, Any]], through: int) -> tuple[int, int, str]:
    assert 0 <= through <= len(rows) <= rt_common.MAX_ROWS
    digest = hashlib.sha256()
    total = head = 0
    with path.open("rb") as handle:
        for index in range(len(rows)):
            line = handle.readline(rt_common.MAX_ROW_BYTES + 1)
            if not line.endswith(b"\n"):
                raise ValueError(f"{path.name} changed during planning at line {index + 1}")
            total += len(line)
            if index < through:
                head += len(line)
                digest.update(line)
            if index + 1 == through and json.loads(line)["entry_hash"] != rows[index]["entry_hash"]:
                raise ValueError(f"{path.name} anchor changed during planning")
        if handle.read(1):
            raise ValueError(f"{path.name} grew during planning")
    assert head <= total
    return total, head, digest.hexdigest()


def _blank(label: str) -> dict[str, Any]:
    return {
        "run": label, "wal": "", "status": "ok", "detail": "", "rows": 0, "checkpoint_seq": 0,
        "tail_rows": 0, "anchor": "", "folded_sha256": "", "original_bytes": 0,
        "checkpoint_bytes": 0, "compacted_bytes": 0, "savings_bytes": 0, "savings_ratio": 0.0,
        "action": "skip", "reason": "unsafe",
    }


def _skip_reason(through: int, savings: int, min_savings: int) -> str:
    if through == 0:
        return "below_interval"
    if savings <= 0:
        return "no_gain"
    if savings < min_savings:
        return "below_min_savings"
    return ""


def _plan_fields(
    row: dict[str, Any], rows: Rows, through: int, scanned: tuple[int, int, str], min_savings: int
) -> dict[str, Any]:
    total, head_bytes, head_sha = scanned
    record_bytes = 0
    if through:
        state = _fold(rows[:through])
        record = {
            "kind": "checkpoint", "through_seq": through, "anchor": rows[through - 1]["entry_hash"],
            "folded_sha256": head_sha, "state": state,
        }
        record_bytes = len(canon(record).encode("utf-8")) + 1
        assert canon(_fold(rows[through:], state)) == canon(_fold(rows))
        assert through == len(rows) or rows[through]["prev_hash"] == record["anchor"]
        row.update(anchor=record["anchor"], folded_sha256=head_sha)
    savings = head_bytes - record_bytes
    reason = _skip_reason(through, savings, min_savings)
    planned = reason == ""
    kept = savings if planned else 0
    row.update(
        rows=len(rows), checkpoint_seq=through, tail_rows=len(rows) - through,
        original_bytes=total, checkpoint_bytes=record_bytes, compacted_bytes=total - kept,
        savings_bytes=kept, savings_ratio=round(kept / total, 6) if total else 0.0,
        action="compact" if planned else "skip", reason=reason,
    )
    assert row["compacted_bytes"] + row["savings_bytes"] == row["original_bytes"]
    return row


def _plan_run(
    run_dir: Path, label: str, options: Mapping[str, int], reader: Reader
) -> dict[str, Any]:
    row = _blank(label)
    path = _wal_path(run_dir)
    if path is None:
        row.update(status="missing", detail="events.wal and events.jsonl are absent")
        return row
    row["wal"] = path.name
    try:
        rows, error = reader(path)
    except (OSError, ValueError, RecursionError) as exc:
        row.update(status="unreadable", detail=str(exc) or type(exc).__name__)
        return row
    if error == "missing":
        row.update(status="missing", detail=f"{path.name} is not a regular file")
        return row
    if error:
        row.update(status="corrupt", detail=f"{path.name}: {error}")
        return row
    through = _checkpoint_seq(len(rows), options["interval"], options["keep_tail"])
    try:
        scanned = _scan(path, rows, through)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        row.update(status="unstable", detail=str(exc) or type(exc).__name__)
        return row
    return _plan_fields(row, rows, through, scanned, options["min_savings_bytes"])


def _label(root: Path, run_dir: Path) -> str:
    relative = run_dir.relative_to(root).as_posix()
    return relative if relative else "."


def _totals(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    original = sum(row["original_bytes"] for row in runs)
    savings = sum(row["savings_bytes"] for row in runs)
    totals: dict[str, Any] = {
        "checked": len(runs),
        "planned": sum(row["action"] == "compact" for row in runs),
        "original_bytes": original,
        "compacted_bytes": original - savings,
        "savings_bytes": savings,
        "savings_ratio": round(savings / original, 6) if original else 0.0,
    }
    for status in STATUSES:
        totals[f"{status}_count"] = sum(row["status"] == status for row in runs)
    assert sum(totals[f"{status}_count"] for status in STATUSES) == len(runs)
    assert 0 <= savings <= original
    return totals


def plan_runs(
    runs_dir: Path,
    interval: int = DEFAULT_INTERVAL,
    keep_tail: int = DEFAULT_KEEP_TAIL,
    min_savings_bytes: int = 0,
    limit: int = DEFAULT_LIMIT,
    reader: Reader = rt_common.read_chain,
) -> dict[str, Any]:
    assert isinstance(runs_dir, Path)
    for name, value, low in (
        ("interval", interval, 1), ("keep_tail", keep_tail, 0),
        ("min_savings_bytes", min_savings_bytes, 0), ("limit", limit, 1),
    ):
        if type(value) is not int or value < low:
            raise ValueError(f"{name} must be an integer of at least {low}")
    options = {"interval": interval, "keep_tail": keep_tail, "min_savings_bytes": min_savings_bytes}
    root = runs_dir.resolve()
    discovered = wal_verify._discover_runs(runs_dir, limit)
    runs = [_plan_run(run_dir, _label(root, run_dir), options, reader) for run_dir in discovered]
    runs.sort(key=lambda row: (-row["savings_bytes"], row["run"]))
    return {
        "schema": SCHEMA,
        "dry_run": True,
        "options": {**options, "limit": limit},
        "runs": runs,
        "totals": _totals(runs),
    }


def format_text(report: Mapping[str, Any]) -> str:
    totals = report["totals"]
    lines = [f"dry_run: {str(report['dry_run']).lower()}"]
    lines.extend(f"{key}: {totals[key]}" for key in sorted(totals))
    for row in report["runs"]:
        lines.append(
            f"{row['run']}: status={row['status']} action={row['action']} "
            f"reason={row['reason'] or 'none'} rows={row['rows']} "
            f"checkpoint_seq={row['checkpoint_seq']} savings_bytes={row['savings_bytes']} "
            f"detail={' '.join(row['detail'].split()) or 'none'}"
        )
    return "\n".join(lines)


def _failed(report: Mapping[str, Any]) -> bool:
    return report["totals"]["ok_count"] != report["totals"]["checked"]


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = plan_runs(
            args.runs_dir, args.interval, args.keep_tail, args.min_savings_bytes, args.limit
        )
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc) or type(exc).__name__)
    return int(args.strict and _failed(report))


def _dst_rows(rng: random.Random, count: int) -> Rows:
    assert 0 < count <= 1000
    rows: Rows = []
    prev = rt_common.GENESIS
    for seq in range(1, count + 1):
        data = {"v": rng.randrange(10**6), "note": "x" * rng.randrange(0, 120)}
        kind = DST_KINDS[rng.randrange(len(DST_KINDS))]
        seat = DST_SEATS[rng.randrange(len(DST_SEATS))]
        row = rt_common.make_row(prev, seq, seq + rng.random(), kind, seat, data)
        prev = row["entry_hash"]
        rows.append(row)
    return rows


def _dst_write(run_dir: Path, rows: Sequence[Mapping[str, Any]], name: str = "events.wal") -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / name
    path.write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _dst_tree(root: Path) -> dict[str, str]:
    files = sorted(path for path in root.rglob("*") if path.is_file())
    assert len(files) <= MAX_TREE_FILES
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in files}


def _dst_invariants(report: Mapping[str, Any]) -> None:
    options = report["options"]
    assert report["dry_run"] is True and report["schema"] == SCHEMA
    for row in report["runs"]:
        assert row["status"] in STATUSES
        assert row["compacted_bytes"] + row["savings_bytes"] == row["original_bytes"]
        assert row["checkpoint_seq"] + row["tail_rows"] == row["rows"]
        assert row["checkpoint_seq"] % options["interval"] == 0
        assert (row["action"] == "compact") == (row["reason"] == "")
        if row["action"] == "compact":
            assert row["status"] == "ok" and row["savings_bytes"] >= options["min_savings_bytes"]
            assert row["savings_bytes"] > 0 and row["tail_rows"] >= options["keep_tail"]
        else:
            assert row["savings_bytes"] == 0
    savings = [row["savings_bytes"] for row in report["runs"]]
    assert savings == sorted(savings, reverse=True)
    assert canon(report["totals"]) == canon(_totals(report["runs"]))


def _dst_happy_tree(root: Path, seed: int) -> dict[str, Rows]:
    rng = random.Random(seed)
    built = {"big": _dst_rows(rng, 200), "legacy": _dst_rows(rng, 80), "small": _dst_rows(rng, 5)}
    for name, rows in built.items():
        _dst_write(root / name, rows, "events.jsonl" if name == "legacy" else "events.wal")
    _dst_write(root / "tiny", [rt_common.make_row(rt_common.GENESIS, 1, 0.0, "k", None, {})])
    return built


def _dst_happy(root: Path) -> dict[str, Any]:
    built = _dst_happy_tree(root / "a", DST_SEEDS[0])
    _dst_happy_tree(root / "b", DST_SEEDS[0])
    before = _dst_tree(root / "a")
    report = plan_runs(root / "a", interval=32, keep_tail=8)
    assert _dst_tree(root / "a") == before
    assert canon(report) == canon(plan_runs(root / "b", interval=32, keep_tail=8))
    _dst_invariants(report)
    by_run = {row["run"]: row for row in report["runs"]}
    big = by_run["big"]
    assert report["runs"][0]["run"] == "big" and big["checkpoint_seq"] == 192
    assert big["anchor"] == built["big"][191]["entry_hash"] and big["tail_rows"] == 8
    assert big["original_bytes"] == (root / "a" / "big" / "events.wal").stat().st_size
    head = "".join(canon(row) + "\n" for row in built["big"][:192]).encode("utf-8")
    assert big["folded_sha256"] == hashlib.sha256(head).hexdigest()
    assert big["savings_bytes"] == len(head) - big["checkpoint_bytes"] > 0
    assert by_run["legacy"]["wal"] == "events.jsonl" and by_run["legacy"]["checkpoint_seq"] == 64
    assert by_run["small"]["reason"] == "below_interval"
    assert by_run["tiny"]["reason"] == "below_interval"
    tight = {row["run"]: row for row in plan_runs(root / "a", interval=1, keep_tail=0)["runs"]}
    assert tight["tiny"]["reason"] == "no_gain" and tight["tiny"]["checkpoint_seq"] == 1
    assert tight["big"]["checkpoint_seq"] == 200 and tight["big"]["tail_rows"] == 0
    greedy = plan_runs(root / "a", interval=32, keep_tail=8, min_savings_bytes=1 << 30)
    _dst_invariants(greedy)
    assert greedy["totals"]["planned"] == 0
    assert {row["reason"] for row in greedy["runs"]} == {"below_min_savings", "below_interval"}
    assert plan_runs(root / "a", limit=1)["totals"]["checked"] == 1
    assert _dst_tree(root / "a") == before
    return report


def _dst_fault_reader(failing: Path, unstable: Path) -> Reader:
    def read(path: Path) -> tuple[Rows, str]:
        if path.parent == failing:
            raise OSError("injected read fault")
        rows, error = rt_common.read_chain(path)
        if path.parent == unstable:
            path.write_bytes(path.read_bytes()[:-1])
        return rows, error

    return read


def _dst_apply_fault(run_dir: Path, fault: str, rows: Rows) -> None:
    if fault == "missing":
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "summary.json").write_text("{}", encoding="utf-8")
        return
    if fault == "tamper":
        rows[1]["data"]["v"] = -1
    if fault == "prev_hash":
        rows[1]["prev_hash"] = "f" * 64
        rows[1]["entry_hash"] = rt_common.entry_hash(rows[1])
    path = _dst_write(run_dir, rows)
    if fault == "truncate":
        path.write_bytes(path.read_bytes()[:-1])


def _dst_fault_tree(root: Path, seed: int) -> dict[str, Any]:
    rng = random.Random(seed)
    order = list(DST_FAULTS)
    rng.shuffle(order)
    _dst_write(root / "healthy", _dst_rows(rng, rng.randrange(40, 90)))
    for fault in order:
        _dst_apply_fault(root / fault, fault, _dst_rows(rng, rng.randrange(3, 30)))
    reader = _dst_fault_reader((root / "unreadable").resolve(), (root / "unstable").resolve())
    return plan_runs(root, interval=8, keep_tail=2, reader=reader)


def _dst_faults(root: Path) -> None:
    expected = {
        "healthy": "ok", "tamper": "corrupt", "prev_hash": "corrupt", "truncate": "corrupt",
        "missing": "missing", "unreadable": "unreadable", "unstable": "unstable",
    }
    for seed in DST_SEEDS:
        report = _dst_fault_tree(root / str(seed) / "a", seed)
        assert canon(report) == canon(_dst_fault_tree(root / str(seed) / "b", seed))
        _dst_invariants(report)
        statuses = {row["run"]: row["status"] for row in report["runs"]}
        assert statuses == expected, statuses
        totals = report["totals"]
        assert totals["planned"] == totals["ok_count"] == 1 and totals["corrupt_count"] == 3
        assert report["runs"][0]["run"] == "healthy" and report["runs"][0]["savings_bytes"] > 0
        details = {row["run"]: row["detail"] for row in report["runs"]}
        assert details["unreadable"] == "injected read fault"
        assert "changed during planning" in details["unstable"]
        assert details["tamper"] == "events.wal: line 2"


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, happy: Path, faulty: Path) -> None:
    code, output, errors = _dst_capture(("--help",))
    assert code == 0 and "--keep-tail" in output and errors == ""
    for argv in (
        (), ("--runs-dir", str(happy), "--interval", "0"),
        ("--runs-dir", str(happy), "--keep-tail", "-1"),
        ("--runs-dir", str(happy), "--limit", "abc"),
        ("--runs-dir", str(happy), "--min-savings-bytes", "nan"),
        ("--runs-dir", str(root / "absent")),
        ("--runs-dir", str(happy), "--out", str(happy)),
    ):
        code, output, errors = _dst_capture(argv)
        assert code == 2 and output == "" and "error:" in errors and "Traceback" not in errors
    flags = ("--runs-dir", str(happy), "--interval", "32", "--keep-tail", "8")
    code, output, errors = _dst_capture((*flags, "--json", "--strict"))
    assert code == 0 and errors == ""
    assert output == canon(plan_runs(happy, interval=32, keep_tail=8)) + "\n"
    code, output, errors = _dst_capture(flags)
    assert code == 0 and output.startswith("dry_run: true\n") and "big: status=ok" in output
    target = root / "nested" / "plan.json"
    code, output, errors = _dst_capture((*flags, "--json", "--out", str(target)))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_bytes())) + "\n"
    code, output, errors = _dst_capture(("--runs-dir", str(faulty)))
    assert code == 0 and "status=corrupt" in output
    code, output, errors = _dst_capture(("--runs-dir", str(faulty), "--strict", "--json"))
    assert code == 1 and errors == "" and json.loads(output)["totals"]["corrupt_count"] == 1
    try:
        plan_runs(happy, interval=0)
    except ValueError:
        return
    raise AssertionError("interval 0 accepted")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_happy(root / "happy")
    _dst_faults(root / "faults")
    faulty = root / "cli-faulty"
    rows = _dst_rows(random.Random(DST_SEEDS[1]), 12)
    _dst_apply_fault(faulty / "tamper", "tamper", rows)
    _dst_write(faulty / "good", _dst_rows(random.Random(DST_SEEDS[2]), 12))
    _dst_cli(root / "cli", root / "happy" / "a", faulty)


if __name__ == "__main__":
    raise SystemExit(main())
