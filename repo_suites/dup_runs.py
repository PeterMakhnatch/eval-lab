from __future__ import annotations

import argparse
import json
import math
import sqlite3
import tempfile
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 10_000
MAX_SEATS = 64
MAX_METADATA_BYTES = 4 << 20
SPEC_FIELDS = ("spec_digest", "spec_sha256", "spec_fingerprint", "spec")
HARNESS_FIELDS = ("harness_fingerprint", "harness_digest", "harness_sha256")
Identity = tuple[str, str, str, int | str, tuple[tuple[str, str], ...], str]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.dup_runs",
        description="Report repeated stored run identities and their measured repeat spend.",
    )
    parser.add_argument("--db", required=True, type=Path, help="repo_suites store database")
    parser.add_argument("--task", help="restrict to a task")
    parser.add_argument("--mode", help="restrict to a mode")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on duplicates or unclassified runs")
    parser.add_argument("--out", type=Path, help="write the report instead of printing it")
    return parser


def _load_rows(
    db: Path, task: str | None, mode: str | None,
) -> tuple[list[sqlite3.Row], dict[str, dict[str, str | None]]]:
    assert isinstance(db, Path)
    with closing(store._readonly(db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        where = "WHERE (? IS NULL OR task=?) AND (? IS NULL OR mode=?)"
        args = (task, task, mode, mode)
        rows = conn.execute(
            "SELECT run_key,label,task,mode,reward,tokens_in,tokens_out,wall_seconds,"
            f"path,ingested_at FROM runs {where} ORDER BY ingested_at,run_key LIMIT ?",
            (*args, MAX_RUNS + 1),
        ).fetchall()
        if len(rows) > MAX_RUNS:
            raise ValueError(f"run limit exceeded: {MAX_RUNS}; restrict by task or mode")
        seats = conn.execute(
            "SELECT s.run_key,s.seat,s.model FROM seats s JOIN runs r ON s.run_key=r.run_key "
            f"{where} ORDER BY s.run_key,s.seat LIMIT ?",
            (*args, MAX_RUNS * MAX_SEATS + 1),
        ).fetchall()
    if len(seats) > MAX_RUNS * MAX_SEATS:
        raise ValueError("seat row limit exceeded")
    rosters: dict[str, dict[str, str | None]] = defaultdict(dict)
    for key, seat, model in seats:
        roster = rosters[key]
        if len(roster) >= MAX_SEATS:
            raise ValueError(f"seat limit exceeded for {key}")
        roster[seat] = model
    return rows, rosters


def _metadata_file(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError(f"symlink metadata: {path.name}")
    if not path.is_file():
        return {}
    with path.open("rb") as stream:
        raw = stream.read(MAX_METADATA_BYTES + 1)
    if len(raw) > MAX_METADATA_BYTES:
        raise ValueError(f"metadata size limit exceeded: {path.name}")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"expected object metadata: {path.name}")
    return data


def _metadata(path: str) -> list[Mapping[str, Any]]:
    if not isinstance(path, str) or not path:
        raise ValueError("missing run path")
    directory = Path(path)
    sources: list[Mapping[str, Any]] = []
    for name in ("summary.json", "result.json", "config.json"):
        data = _metadata_file(directory / name)
        sources.append(data)
        config = data.get("config")
        if isinstance(config, dict):
            sources.append(config)
    return sources


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _identity_value(sources: Sequence[Mapping[str, Any]], fields: Sequence[str], name: str) -> Any:
    values = [source[field] for source in sources for field in fields if source.get(field) is not None]
    if not values:
        raise ValueError(f"missing {name}")
    if any(not (_text(value) or (name == "seed" and type(value) is int)) for value in values):
        raise ValueError(f"invalid {name}")
    if any(type(value) is not type(values[0]) or value != values[0] for value in values):
        raise ValueError(f"conflicting {name}")
    return values[0]


def _models(
    sources: Sequence[Mapping[str, Any]], stored: Mapping[str, str | None],
) -> tuple[tuple[str, str], ...]:
    declared = [source["seat_models"] for source in sources if "seat_models" in source]
    if declared and any(value != declared[0] for value in declared):
        raise ValueError("conflicting model rosters")
    roster = declared[0] if declared else stored
    if not isinstance(roster, Mapping) or not 0 < len(roster) <= MAX_SEATS:
        raise ValueError("missing or invalid model roster")
    models: list[tuple[str, str]] = []
    for seat, model in roster.items():
        if not isinstance(seat, str) or not isinstance(model, str):
            raise ValueError("missing or invalid seat/model")
        if not _text(seat) or not _text(model) or model == "unknown":
            raise ValueError("missing or invalid seat/model")
        if seat in stored and stored[seat] is not None and stored[seat] != model:
            raise ValueError("conflicting stored model roster")
        models.append((seat, model))
    return tuple(sorted(models))


def _identity(row: sqlite3.Row, stored: Mapping[str, str | None]) -> Identity:
    task, mode = row["task"], row["mode"]
    if not _text(task) or not _text(mode):
        raise ValueError("missing task or mode")
    sources = _metadata(row["path"])
    spec = _identity_value(sources, SPEC_FIELDS, "spec fingerprint")
    seed = _identity_value(sources, ("seed",), "seed")
    harness = _identity_value(sources, HARNESS_FIELDS, "harness fingerprint")
    models = _models(sources, stored)
    return task, mode, spec, seed, models, harness


def _nonnegative(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _run(row: sqlite3.Row) -> dict[str, Any]:
    reward = row["reward"]
    if not _nonnegative(reward) or reward > 1:
        reward = None
    spend = {}
    for field in ("tokens_in", "tokens_out", "wall_seconds"):
        value = row[field]
        valid = _nonnegative(value) and (field == "wall_seconds" or type(value) is int)
        spend[field] = value if valid else None
    return {"run_key": row["run_key"], "label": row["label"], "reward": reward, **spend}


def _spend(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    totals: dict[str, Any] = {"runs": len(runs)}
    for field in ("tokens_in", "tokens_out", "wall_seconds"):
        measured = [row[field] for row in runs if row[field] is not None]
        total = sum(measured)
        if field == "wall_seconds" and not math.isfinite(total):
            raise ValueError("wall-clock total overflow")
        totals[field] = total
        totals[f"missing_{field}"] = len(runs) - len(measured)
    totals["tokens_total"] = totals["tokens_in"] + totals["tokens_out"]
    return totals


def _group(identity: Identity, runs: list[dict[str, Any]]) -> dict[str, Any]:
    assert 2 <= len(runs) <= MAX_RUNS
    task, mode, spec, seed, models, harness = identity
    counts = Counter(run["reward"] for run in runs if run["reward"] is not None)
    unknown = len(runs) - sum(counts.values())
    agreement = "disagree" if len(counts) > 1 else "unknown" if unknown else "agree"
    return {
        "task": task, "mode": mode, "spec": spec, "seed": seed,
        "seat_models": dict(models), "harness_fingerprint": harness,
        "run_count": len(runs), "verdict_agreement": agreement,
        "verdict_counts": [{"reward": value, "count": count} for value, count in sorted(counts.items())],
        "unknown_verdicts": unknown, "baseline_run_key": runs[0]["run_key"],
        "runs": runs, "duplicated_spend": _spend(runs[1:]),
    }


def build_report(db: Path, task: str | None = None, mode: str | None = None) -> dict[str, Any]:
    rows, rosters = _load_rows(db, task, mode)
    groups: dict[Identity, list[dict[str, Any]]] = defaultdict(list)
    unclassified = []
    for row in rows:
        key = row["run_key"]
        try:
            identity = _identity(row, rosters.get(key, {}))
        except (OSError, ValueError, UnicodeError) as exc:
            unclassified.append({"run_key": key, "label": row["label"], "reason": str(exc)})
            continue
        groups[identity].append(_run(row))
    duplicates = [_group(identity, runs) for identity, runs in groups.items() if len(runs) > 1]
    duplicates.sort(key=lambda group: canon([group[field] for field in (
        "task", "mode", "spec", "seed", "seat_models", "harness_fingerprint",
    )]))
    repeated = [run for group in duplicates for run in group["runs"][1:]]
    classified = len(rows) - len(unclassified)
    assert classified == sum(len(runs) for runs in groups.values())
    return {
        "schema": SCHEMA, "ok": not duplicates and not unclassified,
        "run_count": len(rows), "classified_runs": classified,
        "unique_identities": len(groups), "duplicate_groups": len(duplicates),
        "duplicate_runs": len(repeated), "verdict_agreement": dict(sorted(Counter(
            group["verdict_agreement"] for group in duplicates
        ).items())),
        "baseline_policy": "lowest stored ingested_at per identity (run_key breaks ties)",
        "spend_policy": "sum measured values of subsequent runs; missing values excluded; wall seconds are additive",
        "duplicated_spend": _spend(repeated), "groups": duplicates, "unclassified": unclassified,
    }


def format_text(report: Mapping[str, Any]) -> str:
    spend = report["duplicated_spend"]
    lines = [
        f"runs={report['run_count']} classified={report['classified_runs']} "
        f"duplicate_groups={report['duplicate_groups']} duplicate_runs={report['duplicate_runs']} "
        f"unclassified={len(report['unclassified'])}",
        f"duplicated_spend={canon(spend)}",
        f"baseline: {report['baseline_policy']}",
        f"estimate: {report['spend_policy']}",
    ]
    for group in report["groups"]:
        lines.append(
            f"task={group['task']} mode={group['mode']} spec={group['spec']} seed={canon(group['seed'])} "
            f"models={canon(group['seat_models'])} harness={group['harness_fingerprint']} "
            f"runs={group['run_count']} verdicts={group['verdict_agreement']} "
            f"baseline={group['baseline_run_key']} duplicated_spend={canon(group['duplicated_spend'])}"
        )
        lines.extend(f"  run={run['run_key']} label={run['label']} reward={run['reward']}" for run in group["runs"])
    lines.extend(f"unclassified run={row['run_key']}: {row['reason']}" for row in report["unclassified"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None and (args.out.resolve() == args.db.resolve() or (
            args.out.exists() and args.db.exists() and args.out.samefile(args.db)
        )):
            raise ValueError("output must not overwrite the store database")
        report = build_report(args.db, args.task, args.mode)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _fixture(
    conn: sqlite3.Connection, root: Path, key: str, order: int,
    metadata: Mapping[str, Any], reward: float | None = 1.0,
    spend: tuple[int | None, int | None, float | None] = (10, 2, 0.5),
    roster: tuple[tuple[str, str], ...] = (("writer", "m1"), ("reviewer", "m2")),
) -> Path:
    directory = root / key
    directory.mkdir()
    (directory / "summary.json").write_text(canon(metadata), encoding="utf-8")
    conn.execute(
        "INSERT INTO runs(run_key,label,task,mode,reward,tokens_in,tokens_out,wall_seconds,path,ingested_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (key, key, "task", "team", reward, *spend, str(directory), order),
    )
    conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES(?,?,?)", (
        (key, seat, model) for seat, model in roster
    ))
    return directory


def _dst_groups(db: Path, root: Path) -> None:
    identity = {"spec_digest": "spec-a", "seed": 7, "harness_fingerprint": "h1"}
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        _fixture(conn, root, "z-first", 1, identity, spend=(1000, 200, 10))
        _fixture(conn, root, "a-second", 2, identity, spend=(20, 3, 1.5))
        _fixture(conn, root, "b-third", 3, identity, spend=(30, 4, 2.5), reward=0.0)
        _fixture(conn, root, "other-seed", 4, {**identity, "seed": 8})
        _fixture(conn, root, "other-spec", 5, {**identity, "spec_digest": "spec-b"})
        _fixture(conn, root, "other-harness", 6, {**identity, "harness_fingerprint": "h2"})
        _fixture(conn, root, "other-model", 7, identity, roster=(("writer", "m2"), ("reviewer", "m1")))
        _fixture(conn, root, "agree-a", 8, {**identity, "seed": 9})
        _fixture(conn, root, "agree-b", 9, {**identity, "seed": 9}, spend=(5, 1, 0.25))
    report = build_report(db)
    assert report == build_report(db)
    assert report["run_count"] == report["classified_runs"] == 9
    assert report["unique_identities"] == 6 and report["duplicate_runs"] == 3
    assert report["duplicate_groups"] == 2
    assert report["verdict_agreement"] == {"agree": 1, "disagree": 1}
    mixed = next(group for group in report["groups"] if group["seed"] == 7)
    assert mixed["baseline_run_key"] == "z-first"
    assert mixed["verdict_counts"] == [{"reward": 0.0, "count": 1}, {"reward": 1.0, "count": 2}]
    assert report["duplicated_spend"] == {
        "runs": 3, "tokens_in": 55, "tokens_out": 8, "tokens_total": 63,
        "wall_seconds": 4.25, "missing_tokens_in": 0, "missing_tokens_out": 0, "missing_wall_seconds": 0,
    }


def _dst_faults(db: Path, root: Path) -> None:
    identity = {"spec_digest": "spec-a", "seed": 0, "harness_fingerprint": "h1"}
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        _fixture(conn, root, "first", 1, identity)
        _fixture(conn, root, "missing-metrics", 2, identity, None, (None, -1, None))
        _fixture(conn, root, "missing-seed", 3, {"spec_digest": "spec-a", "harness_fingerprint": "h1"})
        broken = _fixture(conn, root, "broken", 4, identity)
        (broken / "summary.json").write_text("{", encoding="utf-8")
        _fixture(conn, root, "conflict", 5, {**identity, "spec_sha256": "other"})
        _fixture(conn, root, "unknown-model", 6, identity, roster=(("writer", "unknown"),))
        _fixture(conn, root, "wrong-seed-type", 7, {**identity, "seed": True})
    report = build_report(db)
    assert report["classified_runs"] == 2 and report["duplicate_runs"] == 1
    assert len(report["unclassified"]) == 5 and not report["ok"]
    assert report["groups"][0]["verdict_agreement"] == "unknown"
    assert report["groups"][0]["unknown_verdicts"] == 1
    spend = report["duplicated_spend"]
    assert spend["tokens_total"] == spend["wall_seconds"] == 0
    assert spend["missing_tokens_in"] == spend["missing_tokens_out"] == spend["missing_wall_seconds"] == 1
    assert {row["run_key"] for row in report["unclassified"]} == {
        "missing-seed", "broken", "conflict", "unknown-model", "wrong-seed-type",
    }


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(db: Path, root: Path) -> None:
    before = db.read_bytes()
    args = ("--db", str(db))
    code, stdout, stderr = _capture((*args, "--json"))
    assert code == 0 and not stderr and stdout == canon(build_report(db)) + "\n"
    code, text, stderr = _capture((*args, "--strict"))
    assert code == 1 and not stderr and "duplicate_groups=2" in text and "verdicts=disagree" in text
    target = root / "nested" / "report.json"
    assert _capture((*args, "--json", "--out", str(target))) == (0, "", "")
    assert target.read_text(encoding="utf-8") == stdout
    for filtered in (("--task", "absent"), ("--mode", "solo")):
        code, text, stderr = _capture((*args, *filtered, "--strict", "--json"))
        assert code == 0 and not stderr and json.loads(text)["run_count"] == 0
    code, text, stderr = _capture(("--help",))
    assert code == 0 and not stderr and "--strict" in text and "--db" in text
    for invalid in ((), ("--db", str(root / "missing.db")), (*args, "--out", str(db))):
        code, text, stderr = _capture(invalid)
        assert code == 2 and not text and "error:" in stderr
    assert db.read_bytes() == before
    assert not (root / "missing.db").exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dup-runs-", dir=root) as raw:
        work = Path(raw)
        clean, faults = work / "clean", work / "faults"
        clean.mkdir()
        faults.mkdir()
        db = clean / "runs.db"
        _dst_groups(db, clean)
        _dst_cli(db, clean)
        _dst_faults(faults / "runs.db", faults)


if __name__ == "__main__":
    raise SystemExit(main())
