from __future__ import annotations

import argparse
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

MAX_PRUNE_RUNS = 100_000
_RUN_TABLES = ("records", "seats", "events", "audits", "runs")
_IN_KEYS = "run_key IN (SELECT value FROM json_each(?))"
_KEPT = "NOT EXISTS (SELECT 1 FROM json_each(?) WHERE value=records.run_key)"
_FTS_KEYS = f"rowid IN (SELECT rowid FROM records WHERE {_IN_KEYS})"
_ORPHAN_FINDINGS = ("orphan_seats", "orphan_records", "orphan_events", "orphan_audits", "orphan_prefixes", "fts_mismatch_count")


def _validate(keep_latest: int | None, flags: Sequence[Any]) -> None:
    if keep_latest is not None and (type(keep_latest) is not int or not 0 < keep_latest <= MAX_PRUNE_RUNS):
        raise ValueError(f"keep_latest must be an integer in 1..{MAX_PRUNE_RUNS}")
    if not all(type(flag) is bool for flag in flags):
        raise ValueError("prune flags must be booleans")
    if keep_latest is None and not flags[0] and not flags[1]:
        raise ValueError("select at least one rule: --keep-latest, --dedup-labels, or --drop-missing")


def _ordered_runs(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    rows = conn.execute(
        "SELECT run_key,label,path FROM runs ORDER BY COALESCE(ingested_at,0.0) DESC, rowid DESC LIMIT ?",
        (MAX_PRUNE_RUNS + 1,),
    ).fetchall()
    if len(rows) > MAX_PRUNE_RUNS:
        raise ValueError(f"prune supports at most {MAX_PRUNE_RUNS} runs")
    if any(type(row[0]) is not str for row in rows):
        raise ValueError("runs table holds a run_key that is not text")
    assert len({row[0] for row in rows}) == len(rows)
    return rows


def _select(rows: Sequence[tuple[Any, ...]], rules: Mapping[str, Any]) -> list[dict[str, Any]]:
    keep_latest = rules["keep_latest"]
    seen: set[Any] = set()
    candidates = []
    for index, (key, label, path) in enumerate(rows):
        reasons = []
        if keep_latest is not None and index >= keep_latest:
            reasons.append("keep_latest")
        if rules["deduplicate_labels"] and label is not None and label in seen:
            reasons.append("dedup_labels")
        if rules["drop_missing_paths"] and path and not Path(str(path)).exists():
            reasons.append("drop_missing")
        if label is not None:
            seen.add(label)
        if reasons:
            candidates.append({"run_key": key, "label": label, "path": path, "reasons": reasons})
    assert len(candidates) <= len(rows)
    return candidates


def _stored_bytes(conn: sqlite3.Connection, excluded: str | None) -> int:
    if excluded is None:
        row = conn.execute(
            "SELECT (SELECT COALESCE(SUM(bytes),0) FROM prefixes)"
            "+(SELECT COALESCE(SUM(length(CAST(suffix_text AS BLOB))),0) FROM records)"
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT (SELECT COALESCE(SUM(bytes),0) FROM prefixes WHERE digest IN "
            f"(SELECT prefix_digest FROM records WHERE {_KEPT}))"
            f"+(SELECT COALESCE(SUM(length(CAST(suffix_text AS BLOB))),0) FROM records WHERE {_KEPT})",
            (excluded, excluded),
        ).fetchone()
    assert row is not None and type(row[0]) is int and row[0] >= 0
    return row[0]


def _row_counts(conn: sqlite3.Connection, keys_json: str) -> dict[str, int]:
    counts = {"records_fts": conn.execute(f"SELECT COUNT(*) FROM records_fts WHERE {_FTS_KEYS}", (keys_json,)).fetchone()[0]}
    for table in _RUN_TABLES:
        counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {_IN_KEYS}", (keys_json,)).fetchone()[0]
    assert all(type(value) is int and value >= 0 for value in counts.values())
    return counts


def _plan(conn: sqlite3.Connection, db_path: Path, rules: Mapping[str, Any]) -> dict[str, Any]:
    rows = _ordered_runs(conn)
    candidates = _select(rows, rules)
    keys_json = canon([item["run_key"] for item in candidates])
    labels = {str(item["label"]) for item in candidates if item["label"] is not None}
    bytes_before = _stored_bytes(conn, None)
    projected = _stored_bytes(conn, keys_json)
    assert projected <= bytes_before
    return {
        "db": str(db_path),
        "mode": "apply" if rules["apply"] else "dry-run",
        "applied": False,
        "rules": {key: rules[key] for key in ("keep_latest", "deduplicate_labels", "drop_missing_paths")},
        "runs_before": len(rows),
        "candidate_count": len(candidates),
        "candidate_runs": candidates,
        "remaining_runs": len(rows) - len(candidates),
        "would_delete_labels": sorted(labels),
        "rows": _row_counts(conn, keys_json),
        "bytes_before": bytes_before,
        "bytes_after": projected,
        "bytes_saved": bytes_before - projected,
        "keys_json": keys_json,
    }


def _delete(conn: sqlite3.Connection, plan: Mapping[str, Any]) -> int:
    keys_json = plan["keys_json"]
    conn.execute(f"DELETE FROM records_fts WHERE {_FTS_KEYS}", (keys_json,))
    for table in _RUN_TABLES:
        conn.execute(f"DELETE FROM {table} WHERE {_IN_KEYS}", (keys_json,))
    store._recount_storage(conn)
    assert all(value == 0 for value in _row_counts(conn, keys_json).values())
    remaining = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    assert remaining == plan["remaining_runs"]
    bytes_after = _stored_bytes(conn, None)
    assert bytes_after == plan["bytes_after"] and bytes_after <= plan["bytes_before"]
    return bytes_after


def prune_store(
    db_path: Path,
    keep_latest: int | None = None,
    deduplicate_labels: bool = False,
    drop_missing_paths: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    _validate(keep_latest, (deduplicate_labels, drop_missing_paths, apply))
    if not db_path.is_file():
        raise ValueError(f"store database not found: {db_path}")
    rules = {"keep_latest": keep_latest, "deduplicate_labels": deduplicate_labels,
             "drop_missing_paths": drop_missing_paths, "apply": apply}
    if apply:
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            plan = _plan(conn, db_path, rules)
            _delete(conn, plan)
        plan["applied"] = True
    else:
        with closing(store._readonly(db_path)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            plan = _plan(conn, db_path, rules)
    del plan["keys_json"]
    assert plan["remaining_runs"] + plan["candidate_count"] == plan["runs_before"]
    return plan


def format_prune_md(report: Mapping[str, Any]) -> str:
    rules = report["rules"]
    keep = "all" if rules["keep_latest"] is None else str(rules["keep_latest"])
    lines = [
        "## Store prune",
        "",
        f"Database: `{report['db']}`",
        f"Mode: **{report['mode']}**; candidates: {report['candidate_count']} of {report['runs_before']} runs; "
        f"remaining: {report['remaining_runs']}.",
        f"Rules: keep latest {keep}; dedup labels {'yes' if rules['deduplicate_labels'] else 'no'}; "
        f"drop missing paths {'yes' if rules['drop_missing_paths'] else 'no'}.",
        "",
        "### Candidates",
        "",
    ]
    if report["candidate_runs"]:
        lines.extend(["| Run key | Label | Reasons |", "| --- | --- | --- |"])
        lines.extend(
            f"| {item['run_key']} | {item['label']} | {', '.join(item['reasons'])} |"
            for item in report["candidate_runs"]
        )
    else:
        lines.append("No runs match the selected rules.")
    lines.extend(["", "### Rows", "", "| Table | Rows |", "| --- | ---: |"])
    lines.extend(f"| {table} | {count} |" for table, count in report["rows"].items())
    lines.extend(["", "### Storage", "", "| Bytes before | Bytes after | Bytes saved |", "| ---: | ---: | ---: |",
                  f"| {report['bytes_before']} | {report['bytes_after']} | {report['bytes_saved']} |"])
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites store prune")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--keep-latest", type=int)
    parser.add_argument("--dedup-labels", action="store_true")
    parser.add_argument("--drop-missing", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        report = prune_store(args.db, args.keep_latest, args.dedup_labels, args.drop_missing, args.apply)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    text = canon(report) if args.json else format_prune_md(report)
    try:
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
    except OSError as exc:
        parser.error(str(exc))
    return 0


_SEED_RUNS = (("r1", "a", 1.0, "present"), ("r2", "a", 2.0, "missing"), ("r3", "b", 3.0, "present"),
              ("r4", "c", None, None), ("r5", "b", 3.0, "present"))


def _seed(db_path: Path, root: Path) -> None:
    (root / "present-run").mkdir(exist_ok=True)
    db_path.unlink(missing_ok=True)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT INTO prefixes(digest,text,bytes) VALUES (?,?,?)",
                         (("shared", "shared prefix ", 14), ("only-r2", "unique ", 7)))
        for key, label, ingested_at, where in _SEED_RUNS:
            path = None if where is None else str(root / f"{where}-run")
            conn.execute(
                "INSERT INTO runs(run_key,label,task,mode,reward,flags_json,failures_json,raw_trace_bytes,"
                "stored_trace_bytes,ingested_at,path) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (key, label, "alpha", "team", 1.0, "[]", "[]", 100, 0, ingested_at, path),
            )
            conn.execute("INSERT INTO seats(run_key,seat,phases_json) VALUES (?,?,?)", (key, "s0", "[]"))
            conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?)", (key, 1, 1.0, 0.0, "s0", "act", "{}"))
            conn.execute("INSERT INTO audits VALUES (?,?,?,?,?,?,?,?)", (key, "judge", "pass", 1, 1, 0, "ok", "[]"))
            digest = "only-r2" if key == "r2" else "shared"
            rowid = conn.execute(
                "INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?)",
                (key, "0001", "tool", "trace", "s0", digest, f"body-{key}", 0, "edit"),
            ).lastrowid
            conn.execute(
                "INSERT INTO records_fts(rowid,run_key,label,at,kind,seat,content) VALUES (?,?,?,?,?,?,?)",
                (rowid, key, label, "0001", "tool", "s0", f"{digest} body-{key}"),
            )
        store._recount_storage(conn)


def _keys(db_path: Path, table: str = "runs") -> list[str]:
    column = "digest" if table == "prefixes" else "run_key"
    with closing(store._readonly(db_path)) as conn:
        return [row[0] for row in conn.execute(f"SELECT DISTINCT {column} FROM {table} ORDER BY 1")]


def _check_no_orphans(db_path: Path, duplicate_labels: int) -> None:
    from . import doctor

    report = doctor.run_doctor(db_path)
    assert all(report[name] == 0 for name in _ORPHAN_FINDINGS), report
    assert report["bad_json_rows"] == 0 and report["quick_check"] == "ok"
    assert report["duplicate_labels"] == duplicate_labels
    assert report["healthy"] is (duplicate_labels == 0)


def _check_dedup(root: Path) -> None:
    db = root / "dedup.db"
    _seed(db, root)
    _check_no_orphans(db, 2)
    before = db.read_bytes()
    dry = prune_store(db, deduplicate_labels=True)
    assert db.read_bytes() == before and dry["mode"] == "dry-run" and dry["applied"] is False
    assert [item["run_key"] for item in dry["candidate_runs"]] == ["r3", "r1"]
    assert dry["would_delete_labels"] == ["a", "b"] and dry["remaining_runs"] == 3 and dry["runs_before"] == 5
    assert dry["rows"] == {"records_fts": 2, "records": 2, "seats": 2, "events": 2, "audits": 2, "runs": 2}
    assert (dry["bytes_before"], dry["bytes_after"], dry["bytes_saved"]) == (56, 42, 14)
    _check_no_orphans(db, 2)
    applied = prune_store(db, deduplicate_labels=True, apply=True)
    assert applied["applied"] is True and applied["mode"] == "apply"
    assert {k: v for k, v in applied.items() if k not in ("mode", "applied")} == {
        k: v for k, v in dry.items() if k not in ("mode", "applied")}
    assert _keys(db) == ["r2", "r4", "r5"] and _keys(db, "seats") == ["r2", "r4", "r5"]
    assert _keys(db, "prefixes") == ["only-r2", "shared"]
    _check_no_orphans(db, 0)
    again = prune_store(db, deduplicate_labels=True, apply=True)
    assert again["candidate_count"] == 0 and again["bytes_saved"] == 0 and again["bytes_after"] == 42


def _check_keep_and_missing(root: Path) -> None:
    db = root / "keep.db"
    _seed(db, root)
    report = prune_store(db, keep_latest=2, apply=True)
    assert [item["run_key"] for item in report["candidate_runs"]] == ["r2", "r1", "r4"]
    assert report["would_delete_labels"] == ["a", "c"] and report["bytes_after"] == 28
    assert _keys(db) == ["r3", "r5"] and _keys(db, "prefixes") == ["shared"]
    _check_no_orphans(db, 1)
    _seed(db, root)
    report = prune_store(db, drop_missing_paths=True, apply=True)
    assert report["candidate_runs"] == [
        {"run_key": "r2", "label": "a", "path": str(root / "missing-run"), "reasons": ["drop_missing"]}]
    assert _keys(db) == ["r1", "r3", "r4", "r5"] and _keys(db, "prefixes") == ["shared"]
    _check_no_orphans(db, 1)
    _seed(db, root)
    report = prune_store(db, keep_latest=3, deduplicate_labels=True)
    assert [(item["run_key"], item["reasons"]) for item in report["candidate_runs"]] == [
        ("r3", ["dedup_labels"]), ("r1", ["keep_latest", "dedup_labels"]), ("r4", ["keep_latest"])]
    report = prune_store(db, keep_latest=4, drop_missing_paths=True, apply=True)
    assert [(item["run_key"], item["reasons"]) for item in report["candidate_runs"]] == [
        ("r2", ["drop_missing"]), ("r4", ["keep_latest"])]
    _check_no_orphans(db, 1)


def _expect_usage_error(argv: list[str]) -> None:
    with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
        try:
            main(argv)
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError(f"expected usage error: {argv}")
    assert out.getvalue() == "" and "error:" in err.getvalue()


def _check_invalid(root: Path) -> None:
    db = root / "invalid.db"
    _seed(db, root)
    cases: tuple[dict[str, Any], ...] = ({}, {"keep_latest": 0}, {"keep_latest": True}, {"keep_latest": MAX_PRUNE_RUNS + 1},
                                         {"deduplicate_labels": 1}, {"deduplicate_labels": True, "apply": "yes"})
    for kwargs in cases:
        try:
            prune_store(db, **kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError: {kwargs}")
    missing = root / "absent.db"
    for argv in ([], ["--db", str(db)], ["--db", str(db), "--keep-latest", "0"],
                 ["--db", str(db), "--keep-latest", "x"], ["--db", str(missing), "--apply", "--dedup-labels"]):
        _expect_usage_error(argv)
    assert not missing.exists() and _keys(db) == ["r1", "r2", "r3", "r4", "r5"]


def _check_cli(root: Path) -> None:
    db = root / "cli.db"
    _seed(db, root)
    rendered = format_prune_md(prune_store(db, keep_latest=4))
    assert rendered.startswith("## Store prune\n") and "| r4 | c | keep_latest |" in rendered
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db), "--keep-latest", "4"]) == 0
    assert output.getvalue() == rendered + "\n"
    expected = canon(prune_store(db, deduplicate_labels=True))
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db), "--dedup-labels", "--json"]) == 0
    assert output.getvalue() == expected + "\n"
    out = root / "nested" / "prune.json"
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db), "--dedup-labels", "--drop-missing", "--apply", "--json", "--out", str(out)]) == 0
    written = out.read_text(encoding="utf-8")
    assert output.getvalue() == "" and '"applied":true' in written and '"candidate_count":3' in written
    assert _keys(db) == ["r4", "r5"]
    _check_no_orphans(db, 0)
    empty = format_prune_md(prune_store(db, deduplicate_labels=True))
    assert "No runs match the selected rules." in empty


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _check_dedup(root)
    _check_keep_and_missing(root)
    _check_invalid(root)
    _check_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
