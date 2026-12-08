from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

MAX_RETENTION_RUNS = 100_000
MAX_DIRECTORY_ENTRIES = 1_000_000
_RUN_MARKERS = ("summary.json", "events.jsonl", "reward.json")
_REPEAT_SUFFIX = re.compile(r"-r[0-9]+$")


def _problem(message: str, issues: list[str], strict: bool) -> None:
    if strict:
        raise ValueError(message)
    issues.append(message)


def _read_json(path: Path, issues: list[str], strict: bool) -> Any:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return json.loads(path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _problem(f"invalid JSON metadata {path}: {exc}", issues, strict)
        return None


def _run_metadata(run_dir: Path, issues: list[str], strict: bool) -> tuple[dict[str, Any], float | None]:
    summary = _read_json(run_dir / "summary.json", issues, strict)
    if summary is None:
        summary = {}
    if not isinstance(summary, dict):
        _problem(f"summary must contain an object: {run_dir / 'summary.json'}", issues, strict)
        summary = {}
    raw_reward: Any = summary.get("reward")
    if raw_reward is None:
        raw_reward = _read_json(run_dir / "reward.json", issues, strict)
        if isinstance(raw_reward, dict):
            raw_reward = raw_reward.get("reward")
    if raw_reward is not None and (type(raw_reward) not in (int, float) or not 0.0 <= raw_reward <= 1.0):
        _problem(f"reward must be a number in [0, 1]: {run_dir}", issues, strict)
        raw_reward = None
    reward = float(raw_reward) if raw_reward is not None else None
    return summary, reward


def _load_db(db_path: Path) -> dict[str, dict[str, Any]]:
    if not db_path.is_file():
        raise ValueError(f"store database not found: {db_path}")
    with closing(store._readonly(db_path)) as conn:
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            "SELECT run_key,task,mode,reward,ingested_at,path FROM runs"
        ).fetchall()
        audit_rows = conn.execute("SELECT run_key,COUNT(*) FROM audits GROUP BY run_key").fetchall()
        seat_rows = conn.execute(
            "SELECT run_key,model FROM seats WHERE model IS NOT NULL ORDER BY run_key,seat"
        ).fetchall()
    if len(rows) > MAX_RETENTION_RUNS:
        raise ValueError(f"store contains more than {MAX_RETENTION_RUNS} runs")
    audits = {str(key): int(count) for key, count in audit_rows}
    models: dict[str, set[str]] = defaultdict(set)
    for key, model in seat_rows:
        if isinstance(model, str) and model:
            models[str(key)].add(model)
    selected: dict[str, dict[str, Any]] = {}
    ordered = sorted(rows, key=lambda row: (float(row[4] or 0.0), str(row[0])))
    for key, task, mode, reward, _, path in ordered:
        if not isinstance(path, str) or not path:
            continue
        selected[str(Path(path).resolve())] = {
            "task": task,
            "mode": mode,
            "reward": float(reward) if reward is not None else None,
            "model": "+".join(sorted(models[str(key)])),
            "audited": audits.get(str(key), 0) > 0,
        }
    return selected


def _discover_runs(runs_dir: Path) -> list[Path]:
    if not runs_dir.is_dir():
        raise ValueError(f"runs directory not found: {runs_dir}")
    runs = []
    for index, child in enumerate(runs_dir.iterdir()):
        if index >= MAX_RETENTION_RUNS:
            raise ValueError(f"runs directory entry limit exceeded: {MAX_RETENTION_RUNS}")
        if child.is_symlink() or not child.is_dir():
            continue
        if any((child / marker).is_file() and not (child / marker).is_symlink() for marker in _RUN_MARKERS):
            runs.append(child)
    return sorted(runs, key=lambda path: path.name)


def _directory_bytes(root: Path) -> int:
    total = 0
    entries_seen = 0
    pending = [root]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                entries_seen += 1
                if entries_seen > MAX_DIRECTORY_ENTRIES:
                    raise ValueError(f"directory entry limit exceeded under {root}")
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
    assert total >= 0
    return total


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _summary_model(summary: Mapping[str, Any]) -> str | None:
    raw = summary.get("seat_models")
    if isinstance(raw, dict):
        models = {value for value in raw.values() if isinstance(value, str) and value}
    else:
        models = set()
    seats = summary.get("seats")
    if isinstance(seats, dict):
        for seat in seats.values():
            if isinstance(seat, dict) and isinstance(seat.get("model"), str) and seat["model"]:
                models.add(seat["model"])
    return "+".join(sorted(models)) if models else None


def _fallback_cell(name: str) -> str:
    prefix = _REPEAT_SUFFIX.sub("", name)
    return f"prefix | {prefix}"


def _build_item(
    run_dir: Path,
    db_metadata: Mapping[str, Any],
    issues: list[str],
    strict: bool,
) -> dict[str, Any]:
    summary, reward = _run_metadata(run_dir, issues, strict)
    task = _text(summary.get("task")) or _text(db_metadata.get("task"))
    mode = _text(summary.get("mode")) or _text(summary.get("orchestration_mode"))
    mode = mode or _text(db_metadata.get("mode"))
    model = _summary_model(summary) or _text(db_metadata.get("model"))
    if reward is None:
        reward = db_metadata.get("reward")
    audited = bool(db_metadata.get("audited")) or summary.get("audited") is True
    cell = " | ".join((task, mode, model)) if task and mode and model else _fallback_cell(run_dir.name)
    return {
        "name": run_dir.name,
        "path": str(run_dir),
        "task": task,
        "mode": mode,
        "model": model,
        "cell": cell,
        "reward": reward,
        "passed": reward == 1.0,
        "audited": audited,
        "mtime_ns": run_dir.stat(follow_symlinks=False).st_mtime_ns,
        "bytes": _directory_bytes(run_dir),
    }


def _assign(items: list[dict[str, Any]], keep_per_cell: int, include_passing: bool) -> None:
    cells: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        cells[item["cell"]].append(item)
    for cell in sorted(cells):
        ordered = sorted(cells[cell], key=lambda item: (-item["mtime_ns"], item["name"]))
        for rank, item in enumerate(ordered):
            reasons = []
            if rank < keep_per_cell:
                reasons.append("newest")
            passing_pin = item["passed"] and not include_passing
            if passing_pin:
                reasons.append("passing")
            if item["audited"]:
                reasons.append("audited")
            item["pinned"] = passing_pin or item["audited"]
            item["disposition"] = "keep" if reasons else "reclaim_candidate"
            item["keep_reasons"] = reasons
    items.sort(key=lambda item: item["name"])


def plan_retention(
    runs_dir: Path,
    db_path: Path | None = None,
    keep_per_cell: int = 2,
    include_passing: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    assert isinstance(runs_dir, Path)
    assert db_path is None or isinstance(db_path, Path)
    if type(keep_per_cell) is not int or not 0 < keep_per_cell <= MAX_RETENTION_RUNS:
        raise ValueError(f"keep_per_cell must be an integer in 1..{MAX_RETENTION_RUNS}")
    if type(include_passing) is not bool or type(strict) is not bool:
        raise ValueError("include_passing and strict must be booleans")
    metadata = _load_db(db_path) if db_path is not None else {}
    issues: list[str] = []
    run_dirs = _discover_runs(runs_dir)
    items = [
        _build_item(path, metadata.get(str(path.resolve()), {}), issues, strict)
        for path in run_dirs
    ]
    _assign(items, keep_per_cell, include_passing)
    total = sum(item["bytes"] for item in items)
    keep = sum(item["bytes"] for item in items if item["disposition"] == "keep")
    reclaimable = total - keep
    kept_count = sum(item["disposition"] == "keep" for item in items)
    report = {
        "dry_run": True,
        "runs_dir": str(runs_dir),
        "db": str(db_path) if db_path is not None else None,
        "keep_per_cell": keep_per_cell,
        "include_passing": include_passing,
        "strict": strict,
        "run_count": len(items),
        "keep_count": kept_count,
        "reclaim_candidate_count": len(items) - kept_count,
        "total_bytes": total,
        "keep_bytes": keep,
        "reclaimable_bytes": reclaimable,
        "issues": issues,
        "items": items,
    }
    assert report["keep_count"] + report["reclaim_candidate_count"] == report["run_count"]
    assert report["keep_bytes"] + report["reclaimable_bytes"] == report["total_bytes"]
    return report


def _md(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", "\\n").replace("\r", "\\r")


def format_retention_md(report: Mapping[str, Any]) -> str:
    lines = [
        "# Retention plan",
        "",
        f"Runs directory: `{report['runs_dir']}`",
        f"Database: `{report['db'] or 'none'}`",
        "Dry run only; no files were deleted.",
        "",
        f"Runs: {report['run_count']}; keep: {report['keep_count']}; "
        f"reclaim candidates: {report['reclaim_candidate_count']}.",
        f"Total bytes: {report['total_bytes']}; keep bytes: {report['keep_bytes']}; "
        f"reclaimable bytes: {report['reclaimable_bytes']}.",
        "",
        "| Run | Cell | Bytes | Disposition | Keep reasons |",
        "| --- | --- | ---: | --- | --- |",
    ]
    for item in report["items"]:
        values = (
            item["name"],
            item["cell"],
            item["bytes"],
            item["disposition"],
            ", ".join(item["keep_reasons"]) or "-",
        )
        lines.append("| " + " | ".join(_md(value) for value in values) + " |")
    if report["issues"]:
        lines.extend(["", "## Metadata issues", ""])
        lines.extend(f"- {issue}" for issue in report["issues"])
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites store retention-plan")
    parser.add_argument("--runs-dir", required=True, type=Path)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--keep-per-cell", type=int, default=2)
    parser.add_argument(
        "--include-passing",
        action="store_true",
        help="allow passing runs outside the newest set to be reclaimed; audited runs stay pinned",
    )
    parser.add_argument("--strict", action="store_true", help="fail on malformed run metadata")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = plan_retention(
            args.runs_dir,
            args.db,
            args.keep_per_cell,
            args.include_passing,
            args.strict,
        )
        text = canon(report) if args.json else format_retention_md(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 0


_FIXTURES = (
    ("alpha-r1", "alpha", "team", "model-a", 0.0, 10, 100, False),
    ("alpha-r2", "alpha", "team", "model-a", 0.0, 20, 200, True),
    ("alpha-r3", "alpha", "team", "model-a", 1.0, 30, 300, False),
    ("alpha-r4", "alpha", "team", "model-a", 0.0, 40, 400, False),
    ("beta-r1", "beta", "solo", "model-b", 0.0, 50, 500, False),
)


def _seed_fixture(root: Path) -> tuple[Path, Path]:
    runs_dir = root / "runs"
    runs_dir.mkdir()
    db_path = root / "retention.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        store._init_db(conn)
        for name, task, mode, model, reward, size, mtime, audited in _FIXTURES:
            run_dir = runs_dir / name
            run_dir.mkdir()
            (run_dir / "events.jsonl").write_bytes(b"x" * size)
            os.utime(run_dir, (mtime, mtime))
            conn.execute(
                "INSERT INTO runs(run_key,label,task,mode,reward,ingested_at,path) VALUES (?,?,?,?,?,?,?)",
                (name, name, task, mode, reward, float(mtime), str(run_dir.resolve())),
            )
            conn.execute("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", (name, "seat", model))
            if audited:
                conn.execute(
                    "INSERT INTO audits(run_key,judge,verdict,accepted,verified_count,rejected_count,reason,citations_json) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (name, "judge", "pass", 1, 1, 0, "ok", "[]"),
                )
    return runs_dir, db_path


def _snapshot(root: Path) -> dict[str, tuple[Any, ...]]:
    result = {}
    for path in sorted(root.rglob("*")):
        relative = str(path.relative_to(root))
        stat = path.stat(follow_symlinks=False)
        if path.is_dir():
            result[relative] = ("dir", stat.st_mtime_ns)
        else:
            result[relative] = ("file", stat.st_mtime_ns, path.read_bytes())
    return result


def _check_plan(runs_dir: Path, db_path: Path) -> dict[str, Any]:
    report = plan_retention(runs_dir, db_path, keep_per_cell=1)
    assert (report["total_bytes"], report["keep_bytes"], report["reclaimable_bytes"]) == (150, 140, 10)
    by_name = {item["name"]: item for item in report["items"]}
    assert by_name["alpha-r1"]["disposition"] == "reclaim_candidate"
    assert by_name["alpha-r2"]["keep_reasons"] == ["audited"]
    assert by_name["alpha-r3"]["keep_reasons"] == ["passing"]
    assert by_name["alpha-r4"]["keep_reasons"] == ["newest"]
    included = plan_retention(runs_dir, db_path, keep_per_cell=1, include_passing=True)
    assert (included["keep_bytes"], included["reclaimable_bytes"]) == (110, 40)
    included_by_name = {item["name"]: item for item in included["items"]}
    assert included_by_name["alpha-r2"]["disposition"] == "keep"
    assert included_by_name["alpha-r3"]["disposition"] == "reclaim_candidate"
    keep_two = plan_retention(runs_dir, db_path, keep_per_cell=2, include_passing=True)
    assert (keep_two["keep_bytes"], keep_two["reclaimable_bytes"]) == (140, 10)
    assert canon(report) == canon(plan_retention(runs_dir, db_path, keep_per_cell=1))
    return report


def _check_cli(runs_dir: Path, db_path: Path, expected: Mapping[str, Any]) -> None:
    argv = ["--runs-dir", str(runs_dir), "--db", str(db_path), "--keep-per-cell", "1", "--json"]
    with redirect_stdout(StringIO()) as out:
        assert main(argv) == 0
    assert json.loads(out.getvalue()) == expected
    with redirect_stdout(StringIO()) as help_out:
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("--help did not exit")
    assert "--include-passing" in help_out.getvalue() and "--strict" in help_out.getvalue()
    with redirect_stderr(StringIO()):
        try:
            main(["--runs-dir", str(runs_dir), "--keep-per-cell", "0"])
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError("accepted keep_per_cell=0")


def _check_strict(root: Path) -> None:
    runs_dir = root / "strict-runs"
    run_dir = runs_dir / "broken-r2"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_bytes(b"event")
    (run_dir / "summary.json").write_text("{", encoding="utf-8")
    lenient = plan_retention(runs_dir)
    assert lenient["items"][0]["cell"] == "prefix | broken"
    assert len(lenient["issues"]) == 1
    try:
        plan_retention(runs_dir, strict=True)
    except ValueError as exc:
        assert "invalid JSON metadata" in str(exc)
    else:
        raise AssertionError("strict mode accepted malformed metadata")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    runs_dir, db_path = _seed_fixture(root)
    before = _snapshot(root)
    expected = _check_plan(runs_dir, db_path)
    _check_cli(runs_dir, db_path, expected)
    assert _snapshot(root) == before
    output = root / "reports" / "plan.json"
    with redirect_stdout(StringIO()) as out:
        assert main([
            "--runs-dir", str(runs_dir), "--db", str(db_path), "--keep-per-cell", "1",
            "--json", "--out", str(output),
        ]) == 0
    assert out.getvalue() == "" and json.loads(output.read_text(encoding="utf-8")) == expected
    _check_strict(root)


if __name__ == "__main__":
    raise SystemExit(main())
