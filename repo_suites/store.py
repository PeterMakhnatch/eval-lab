from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import re
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

from . import analyze, cas_store, harbor_import, rt_common, trace_audit
from ._store_fmt import format_leaderboard_md as format_leaderboard_md
from ._store_fmt import format_models_md as format_models_md
from ._store_fmt import format_reliability_md as format_reliability_md
from .rt_common import canon

MAINTENANCE = {"prune": "prune", "export": "export_data", "harbor-export": "harbor_export",
               "verify-index": "index_verify", "verify-wal": "wal_verify", "retention-plan": "retention_plan"}

SCHEMA_VERSION = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
    run_key TEXT PRIMARY KEY, label TEXT, run_id TEXT, task TEXT, mode TEXT, reward REAL,
    chain_ok INTEGER, wal_head TEXT, wall_seconds REAL, tokens_in INTEGER, tokens_out INTEGER,
    tool_calls INTEGER, near_match_loops INTEGER, flags_json TEXT, failures_json TEXT,
    raw_trace_bytes INTEGER, stored_trace_bytes INTEGER, ingested_at REAL, path TEXT);
CREATE INDEX IF NOT EXISTS runs_label ON runs(label);
CREATE TABLE IF NOT EXISTS seats(
    run_key TEXT, seat TEXT, model TEXT, pushes INTEGER, lines_added INTEGER, lines_removed INTEGER,
    denied_total INTEGER, handoff_wait_sec REAL, free_rider INTEGER, tokens_in INTEGER,
    tokens_out INTEGER, tool_calls INTEGER, error_calls INTEGER, near_match_loops INTEGER,
    phases_json TEXT, PRIMARY KEY(run_key, seat));
CREATE TABLE IF NOT EXISTS prefixes(digest TEXT PRIMARY KEY, text TEXT NOT NULL, bytes INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS records(
    run_key TEXT, at TEXT, kind TEXT, source TEXT, seat TEXT, prefix_digest TEXT, suffix_text TEXT,
    is_error INTEGER, phase TEXT, PRIMARY KEY(run_key, at));
CREATE INDEX IF NOT EXISTS records_prefix ON records(prefix_digest, run_key) WHERE prefix_digest IS NOT NULL;
CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
    run_key UNINDEXED, label UNINDEXED, at UNINDEXED, kind UNINDEXED, seat UNINDEXED, content);
CREATE TABLE IF NOT EXISTS events(
    run_key TEXT, seq INTEGER, ts REAL, offset_sec REAL, seat TEXT, kind TEXT, detail_json TEXT,
    PRIMARY KEY(run_key, seq));
CREATE TABLE IF NOT EXISTS audits(
    run_key TEXT, judge TEXT, verdict TEXT, accepted INTEGER, verified_count INTEGER,
    rejected_count INTEGER, reason TEXT, citations_json TEXT, PRIMARY KEY(run_key, judge))
"""
_RUN_FIELDS = (
    "run_key", "label", "run_id", "task", "mode", "reward", "chain_ok", "wal_head",
    "wall_seconds", "tokens_in", "tokens_out", "tool_calls", "near_match_loops", "flags_json",
    "failures_json", "raw_trace_bytes", "stored_trace_bytes", "ingested_at", "path",
)
_UPSERT_RUN = (
    f"INSERT INTO runs({','.join(_RUN_FIELDS)}) VALUES ({','.join(':' + k for k in _RUN_FIELDS)}) "
    "ON CONFLICT(run_key) DO UPDATE SET " + ",".join(f"{k}=excluded.{k}" for k in _RUN_FIELDS[1:])
)


def _init_db(conn: sqlite3.Connection) -> None:
    if cas_store.is_cas_db(conn):
        raise ValueError("CAS database; keep warehouse and CAS in separate files")
    conn.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    version, = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if version != str(SCHEMA_VERSION):
        raise ValueError(f"unsupported warehouse schema version: {version}")
    for statement in _SCHEMA.split(";"):
        conn.execute(statement)


def _readonly(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)


def _dedup_ratio(raw: int, stored: int) -> float:
    assert raw >= stored >= 0
    return round(raw / stored, 6) if stored else 1.0


def _insert_prefixes(conn: sqlite3.Connection, prefixes: dict[str, str]) -> tuple[dict[str, int], int]:
    sizes = {}
    inserted = 0
    for digest, text in prefixes.items():
        size = len(text.encode())
        sizes[digest] = size
        cursor = conn.execute("INSERT OR IGNORE INTO prefixes(digest,text,bytes) VALUES (?,?,?)", (digest, text, size))
        if cursor.rowcount:
            inserted += size
        elif conn.execute("SELECT text FROM prefixes WHERE digest=?", (digest,)).fetchone()[0] != text:
            raise ValueError(f"trace prefix digest collision: {digest}")
    return sizes, inserted


def _store_trace(conn: sqlite3.Connection, key: str, label: str, trace: dict[str, Any]) -> tuple[int, int]:
    prefixes = trace["prefix_table"]
    prefix_bytes, stored = _insert_prefixes(conn, prefixes)
    raw = 0
    for record in trace["records"]:
        text = record["text"]
        digest = text[5:17] if text.startswith("@ref:") and text[5:17] in prefixes else None
        suffix = text[17:] if digest else text
        size = len(suffix.encode())
        raw += size + (prefix_bytes[digest] if digest else 0)
        stored += size
        at, kind, seat = record["at"], record["kind"], record["seat"]
        rowid = conn.execute(
            "INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?)",
            (key, at, kind, record["source"], seat, digest, suffix, record.get("is_error", False), record.get("phase")),
        ).lastrowid
        conn.execute(
            "INSERT INTO records_fts(rowid,run_key,label,at,kind,seat,content) VALUES (?,?,?,?,?,?,?)",
            (rowid, key, label, at, kind, seat, prefixes[digest] + suffix if digest else suffix),
        )
    return raw, stored


def _clear_run(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM records_fts WHERE rowid IN (SELECT rowid FROM records WHERE run_key=?)", (key,))
    for table in ("records", "seats", "events"):
        conn.execute(f"DELETE FROM {table} WHERE run_key=?", (key,))


def _recount_storage(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM prefixes WHERE NOT EXISTS (SELECT 1 FROM records WHERE prefix_digest=digest)")
    conn.execute("""
        WITH owners AS (
            SELECT prefix_digest, MIN(runs.rowid) AS owner FROM records JOIN runs USING(run_key)
            WHERE prefix_digest IS NOT NULL GROUP BY prefix_digest
        ), charges AS MATERIALIZED (
            SELECT owner, SUM(bytes) AS size FROM owners JOIN prefixes ON digest=prefix_digest GROUP BY owner
        )
        UPDATE runs SET stored_trace_bytes = COALESCE((SELECT size FROM charges WHERE owner=runs.rowid),0)
            + (SELECT COALESCE(SUM(length(CAST(suffix_text AS BLOB))),0) FROM records WHERE run_key=runs.run_key)
    """)


def _store_seats(conn: sqlite3.Connection, key: str, report: dict[str, Any]) -> None:
    for seat, stats in report["seats"].items():
        conn.execute(
            "INSERT INTO seats VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, seat, report["seat_models"].get(seat), stats["pushes"], stats["lines_added"],
             stats["lines_removed"], stats["denied_total"], stats["handoff_wait_sec"], stats["free_rider"],
             stats["tokens_in"], stats["tokens_out"], stats["tool_calls"], stats["error_calls"],
             stats["near_match_loop_count"], canon(stats["phases"])),
        )


def _ingest_run(conn: sqlite3.Connection, run_dir: Path) -> bool:
    report = analyze.analyze_run(run_dir)
    trace = trace_audit.build_compact_trace(run_dir)
    path = run_dir / "events.jsonl"
    rows, _ = rt_common.read_chain(path) if path.is_file() else ([], "missing")
    head = rows[-1]["entry_hash"] if rows else ""
    label = report["label"]
    key = hashlib.sha256(f"{label}|{head}".encode()).hexdigest()[:24] if head else label
    existing = conn.execute("SELECT 1 FROM runs WHERE run_key=?", (key,)).fetchone() is not None
    if existing:
        _clear_run(conn, key)
    raw, stored = _store_trace(conn, key, label, trace)
    summary = analyze._read_optional_json(run_dir / "summary.json")
    conn.execute(_UPSERT_RUN, {
        **report, "run_key": key, "run_id": summary.get("run_id"), "wal_head": head,
        "near_match_loops": report["near_match_loop_count"], "flags_json": canon(report["flags"]),
        "failures_json": canon(report["failures"]), "raw_trace_bytes": raw, "stored_trace_bytes": stored,
        "ingested_at": time.time(),
    })
    _store_seats(conn, key, report)
    start = rows[0]["ts"] if rows else 0.0
    conn.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?)", (
        (key, row["seq"], row["ts"], row["ts"] - start, row["seat"], row["kind"], canon(row["data"]))
        for row in rows
    ))
    return existing


def _ingest_audits(conn: sqlite3.Connection, path: Path) -> int:
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or not isinstance(data.get("by_run"), dict):
        raise ValueError("audit JSON must contain a by_run mapping of labels to judges")
    count = 0
    for label, judges in data["by_run"].items():
        if not isinstance(judges, dict):
            raise ValueError(f"expected a judge mapping for {label}")
        for judge, item in judges.items():
            check = item["citation_check"]
            count += conn.execute(
                "INSERT OR REPLACE INTO audits SELECT run_key,?,?,?,?,?,?,? FROM runs WHERE label=?",
                (judge, item["verdict"], check["accepted"], len(check["verified_citations"]),
                 len(check["rejected_citations"]), item.get("reason", check.get("reason")),
                 canon(item["citations"]), label),
            ).rowcount
    return count


def _discover_native(target: Path) -> list[Path]:
    resolved = target.resolve()
    if not resolved.exists():
        return []
    if (resolved / "events.jsonl").is_file():
        return [resolved]
    if not resolved.is_dir():
        return []
    return [
        child
        for child in sorted(resolved.iterdir())
        if child.is_dir() and not child.is_symlink() and (child / "events.jsonl").is_file()
    ][: analyze.MAX_RUNS]


def _ingest_harbor_run(conn: sqlite3.Connection, trial_dir: Path) -> bool:
    report, trace = harbor_import.load_harbor_run(trial_dir)
    key = report["run_key"]
    existing = conn.execute("SELECT 1 FROM runs WHERE run_key=?", (key,)).fetchone() is not None
    if existing:
        _clear_run(conn, key)
    raw, stored = _store_trace(conn, key, report["label"], trace)
    conn.execute(_UPSERT_RUN, {
        **report, "wal_head": "", "near_match_loops": report["near_match_loop_count"],
        "flags_json": canon(report["flags"]), "failures_json": canon(report["failures"]),
        "raw_trace_bytes": raw, "stored_trace_bytes": stored, "ingested_at": time.time(),
    })
    _store_seats(conn, key, report)
    return existing


def ingest_path(db_path: Path, target: Path, audits_path: Path | None = None) -> dict[str, Any]:
    dirs = _discover_native(target)
    harbor_dirs = harbor_import.discover_harbor_trials(target)
    assert dirs or harbor_dirs, f"no repo_suites or Harbor runs found under {target}"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _init_db(conn)
        replaced = False
        for run_dir in dirs:
            replaced |= _ingest_run(conn, run_dir)
        for trial_dir in harbor_dirs:
            replaced |= _ingest_harbor_run(conn, trial_dir)
        if replaced:
            _recount_storage(conn)
        audits = _ingest_audits(conn, audits_path) if audits_path is not None else 0
        prefixes, = conn.execute("SELECT COUNT(*) FROM prefixes").fetchone()
        raw, stored = conn.execute("SELECT SUM(raw_trace_bytes),SUM(stored_trace_bytes) FROM runs").fetchone()
        return {"db": str(db_path), "runs_ingested": len(dirs) + len(harbor_dirs), "harbor_ingested": len(harbor_dirs),
                "audits_ingested": audits, "prefixes_total": prefixes, "dedup_ratio": _dedup_ratio(raw, stored)}


_FORBIDDEN_SQL = re.compile(
    r"\b(?:insert|update|delete|drop|alter|attach|detach|create|replace|vacuum|reindex|writable_schema)\b", re.I
)
_OBJECT_PRAGMAS = {
    "foreign_key_list", "index_info", "index_list", "index_xinfo", "integrity_check",
    "quick_check", "table_info", "table_list", "table_xinfo",
}
_VALUE_PRAGMAS = {
    "application_id", "cache_size", "collation_list", "compile_options", "data_version",
    "database_list", "encoding", "foreign_keys", "freelist_count", "function_list", "journal_mode",
    "module_list", "page_count", "page_size", "pragma_list", "query_only", "schema_version", "user_version",
}


def _validate_query(sql: str) -> None:
    match = re.match(r"\s*(select|with|pragma)\b", sql, re.I)
    if not match or ";" in sql or _FORBIDDEN_SQL.search(sql):
        raise ValueError("expected a single read-only SELECT, WITH, or PRAGMA without a semicolon")
    if match[1].lower() == "pragma":
        pragma = re.fullmatch(r"\s*pragma\s+(?:\w+\s*\.\s*)?(\w+)\s*(\([^()]*\))?\s*", sql, re.I)
        if not pragma or not (
            pragma[1].lower() in _OBJECT_PRAGMAS
            or (pragma[2] is None and pragma[1].lower() in _VALUE_PRAGMAS)
        ):
            raise ValueError("expected a read-only inspection PRAGMA")


def query_sql(db_path: Path, sql: str, limit: int = 500) -> dict[str, Any]:
    if type(limit) is not int or not 0 < limit <= 500:
        raise ValueError("query limit must be between 1 and 500")
    _validate_query(sql)
    with closing(_readonly(db_path)) as conn:
        conn.execute("PRAGMA query_only=ON")
        cursor = conn.execute(sql)
        columns = [column[0] for column in cursor.description]
        rows = cursor.fetchmany(limit + 1)
    return {"columns": columns, "rows": [list(row) for row in rows[:limit]], "truncated": len(rows) > limit}


def search_traces(db_path: Path, query: str, limit: int = 25) -> list[dict[str, Any]]:
    if type(limit) is not int or not 0 < limit <= 200:
        raise ValueError("search limit must be between 1 and 200")
    terms = " ".join(f'"{term[0]}"' for term in re.finditer(r"\w+", query))
    with closing(_readonly(db_path)) as conn:
        if not terms:
            return []
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT run_key,label,at,kind,seat,snippet(records_fts,5,'[',']','…',24) AS snippet
            FROM records_fts WHERE records_fts MATCH ? ORDER BY rank,rowid LIMIT ?
        """, (terms, limit))
        return [dict(row) for row in rows]


def _bucket(count: int, passed: int, tokens_in: int, tokens_out: int) -> dict[str, Any]:
    return {
        "run_count": count, "passed": passed, "pass_rate": passed / count if count else 0.0,
        "tokens_in": tokens_in, "tokens_out": tokens_out, "tokens_total": tokens_in + tokens_out,
    }


_RUN_METRICS = "COUNT(*), COUNT(CASE WHEN reward=1 THEN 1 END), COALESCE(SUM(tokens_in),0), COALESCE(SUM(tokens_out),0)"


def _by_model(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute("""
        SELECT COALESCE(model,'unknown'), COUNT(DISTINCT run_key),
               COUNT(DISTINCT CASE WHEN reward=1 THEN run_key END), SUM(seats.tokens_in), SUM(seats.tokens_out)
        FROM seats JOIN runs USING(run_key) GROUP BY COALESCE(model,'unknown')
    """)
    result = {}
    for model, count, passed, tokens_in, tokens_out in rows:
        result[model] = _bucket(count, passed, tokens_in, tokens_out)
        result[model]["tokens_per_pass"] = round((tokens_in + tokens_out) / passed) if passed else None
    return result


def _audit_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    by_judge: dict[str, Any] = {}
    total = accepted = 0
    for judge, verdict, n, ok in conn.execute(
        "SELECT judge,verdict,COUNT(*),SUM(accepted) FROM audits GROUP BY judge,verdict"
    ):
        stats = by_judge.setdefault(judge, {"total": 0, "accepted": 0, "by_verdict": {}})
        stats["total"] += n
        stats["accepted"] += ok
        stats["by_verdict"][verdict] = {"count": n, "accepted": ok}
        total += n
        accepted += ok
    return {"total": total, "accepted": accepted, "by_judge": by_judge}


def store_stats(db_path: Path) -> dict[str, Any]:
    with closing(_readonly(db_path)) as conn:
        conn.execute("BEGIN")
        count, passed, tokens_in, tokens_out, raw, stored = conn.execute(
            f"SELECT {_RUN_METRICS}, COALESCE(SUM(raw_trace_bytes),0), COALESCE(SUM(stored_trace_bytes),0) FROM runs"
        ).fetchone()
        result = _bucket(count, passed, tokens_in, tokens_out)
        result.update({
            "raw_trace_bytes": raw, "stored_trace_bytes": stored, "dedup_ratio": _dedup_ratio(raw, stored),
            "prefixes_count": conn.execute("SELECT COUNT(*) FROM prefixes").fetchone()[0],
            "flag_counts": dict(conn.execute("SELECT value,COUNT(*) FROM runs,json_each(flags_json) GROUP BY value")),
            "by_model": _by_model(conn), "audit_summary": _audit_summary(conn),
        })
        for field in ("task", "mode"):
            rows = conn.execute(f"SELECT {field},{_RUN_METRICS} FROM runs GROUP BY {field}")
            result[f"by_{field}"] = {key: _bucket(n, p, ti, to) for key, n, p, ti, to in rows}
        return result


def leaderboard(db_path: Path) -> dict[str, Any]:
    modes: dict[str, Any] = {}
    tasks: dict[str, dict[str, Any]] = {}
    total_runs = total_passed = 0
    with closing(_readonly(db_path)) as conn:
        for mode, runs, passed, avg_wall, tokens in conn.execute(
            "SELECT mode, COUNT(*), COALESCE(SUM(CASE WHEN reward=1 THEN 1 ELSE 0 END),0), "
            "COALESCE(ROUND(AVG(wall_seconds),1),0.0), COALESCE(SUM(tokens_in+tokens_out),0) "
            "FROM runs GROUP BY mode ORDER BY mode"
        ):
            total_runs += int(runs)
            total_passed += int(passed)
            modes[str(mode)] = {
                "runs": int(runs), "passed": int(passed),
                "pass_rate": round(passed / runs, 4) if runs else 0.0,
                "avg_wall": float(avg_wall), "tokens": int(tokens),
            }
        for task, mode, runs, passed, avg_wall, tokens in conn.execute(
            "SELECT task, mode, COUNT(*), COALESCE(SUM(CASE WHEN reward=1 THEN 1 ELSE 0 END),0), "
            "COALESCE(ROUND(AVG(wall_seconds),1),0.0), COALESCE(SUM(tokens_in+tokens_out),0) "
            "FROM runs GROUP BY task, mode ORDER BY task, mode"
        ):
            tasks.setdefault(str(task), {})[str(mode)] = {
                "runs": int(runs), "passed": int(passed),
                "avg_wall": float(avg_wall), "tokens": int(tokens),
            }
    return {"run_count": total_runs, "passed": total_passed, "modes": modes, "tasks": tasks}


def _load_run_summary(conn: sqlite3.Connection, label: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT run_key,label,task,mode,reward,chain_ok,wall_seconds,tokens_in,tokens_out,tool_calls,"
        "near_match_loops,flags_json,failures_json FROM runs WHERE label=? ORDER BY ingested_at DESC, rowid DESC LIMIT 1",
        (label,),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown run label: {label}")
    flags = json.loads(row[11] or "[]")
    failures = json.loads(row[12] or "[]")
    audits = conn.execute("SELECT COUNT(*),COALESCE(SUM(accepted),0) FROM audits WHERE run_key=?", (row[0],)).fetchone()
    seats = {
        r[0]: {"model": r[1], "pushes": r[2], "tokens_in": r[3], "tokens_out": r[4], "tool_calls": r[5]}
        for r in conn.execute("SELECT seat,model,pushes,tokens_in,tokens_out,tool_calls FROM seats WHERE run_key=?", (row[0],))
    }
    return {
        "run_key": row[0], "label": row[1], "task": row[2], "mode": row[3], "reward": _reward(row[4]),
        "chain_ok": bool(row[5]), "wall_seconds": round(float(row[6]), 2),
        "tokens_in": int(row[7]), "tokens_out": int(row[8]), "tokens_total": int(row[7]) + int(row[8]),
        "tool_calls": int(row[9]), "near_match_loops": int(row[10]), "flags": flags, "failures": failures,
        "audits": {"total": int(audits[0]), "accepted": int(audits[1])}, "seats": seats,
    }


def _reward(value: Any) -> float | None:
    return None if value is None else float(value)


def diff_runs(db_path: Path, label_a: str, label_b: str) -> dict[str, Any]:
    with closing(_readonly(db_path)) as conn:
        left = _load_run_summary(conn, label_a)
        right = _load_run_summary(conn, label_b)
    lf, rf = set(left["flags"]), set(right["flags"])
    delta = {
        "reward": None if None in (left["reward"], right["reward"]) else round(right["reward"] - left["reward"], 4),
        "wall_seconds": round(right["wall_seconds"] - left["wall_seconds"], 2),
        "tokens_total": right["tokens_total"] - left["tokens_total"],
        "tool_calls": right["tool_calls"] - left["tool_calls"],
        "near_match_loops": right["near_match_loops"] - left["near_match_loops"],
        "flags_added": sorted(rf - lf),
        "flags_removed": sorted(lf - rf),
    }
    return {"left": left, "right": right, "delta": delta}


def _reliability_row(passed: int, total: int, z: float = 1.96) -> dict[str, Any]:
    if total <= 0:
        return {"runs": 0, "passed": 0, "pass_rate": 0.0, "pass_at_2": 0.0, "ci_low": 0.0, "ci_high": 0.0}
    p = passed / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total) / denom
    pass2 = (1.0 - ((total - passed) * (total - passed - 1)) / (total * (total - 1))) if total >= 2 else p
    return {
        "runs": int(total), "passed": int(passed), "pass_rate": round(p, 4),
        "pass_at_2": round(pass2, 4), "ci_low": round(max(0.0, center - margin), 4),
        "ci_high": round(min(1.0, center + margin), 4),
    }


def reliability(db_path: Path) -> dict[str, Any]:
    modes: dict[str, dict[str, Any]] = {}
    task_modes: dict[str, dict[str, Any]] = {}
    total_runs = total_passed = 0
    with closing(_readonly(db_path)) as conn:
        for mode, runs, passed in conn.execute(
            "SELECT mode, COUNT(*), COALESCE(SUM(CASE WHEN reward=1 THEN 1 ELSE 0 END),0) FROM runs GROUP BY mode ORDER BY mode"
        ):
            r, p = int(runs), int(passed)
            total_runs += r
            total_passed += p
            modes[str(mode)] = _reliability_row(p, r)
        for task, mode, runs, passed in conn.execute(
            "SELECT task, mode, COUNT(*), COALESCE(SUM(CASE WHEN reward=1 THEN 1 ELSE 0 END),0) "
            "FROM runs GROUP BY task, mode ORDER BY task, mode"
        ):
            task_modes.setdefault(str(task), {})[str(mode)] = _reliability_row(int(passed), int(runs))
    return {"run_count": total_runs, "passed": total_passed, "overall": _reliability_row(total_passed, total_runs), "modes": modes, "task_modes": task_modes}


def cross_audit_summary(db_path: Path) -> dict[str, Any]:
    by_run: dict[str, dict[str, Any]] = {}
    by_judge: dict[str, dict[str, int]] = {}
    total_audits = accepted_audits = 0
    with closing(_readonly(db_path)) as conn:
        for rk, lbl, task, mode, reward, judge, verdict, acc, v_cnt, r_cnt in conn.execute(
            "SELECT r.run_key, r.label, r.task, r.mode, r.reward, a.judge, a.verdict, a.accepted, "
            "a.verified_count, a.rejected_count FROM audits a JOIN runs r ON r.run_key = a.run_key "
            "ORDER BY r.label, a.judge"
        ):
            total_audits += 1
            accepted_audits += int(acc)
            j = by_judge.setdefault(str(judge), {"total": 0, "accepted": 0, "verified_citations": 0, "rejected_citations": 0})
            j["total"] += 1
            j["accepted"] += int(acc)
            j["verified_citations"] += int(v_cnt)
            j["rejected_citations"] += int(r_cnt)
            entry = by_run.setdefault(str(rk), {"label": str(lbl), "task": str(task), "mode": str(mode), "reward": _reward(reward), "verdicts": {}})
            entry["verdicts"][str(judge)] = str(verdict)
    multi = [r for r in by_run.values() if len(r["verdicts"]) >= 2]
    agreed = sum(1 for r in multi if len(set(r["verdicts"].values())) == 1)
    disagreements = [r for r in multi if len(set(r["verdicts"].values())) > 1]
    return {
        "audited_runs": len(by_run), "total_audits": total_audits, "accepted_audits": accepted_audits,
        "multi_judge_runs": len(multi), "agreed_runs": agreed,
        "agreement_rate": round(agreed / len(multi), 4) if multi else 0.0,
        "judges": sorted(by_judge), "by_judge": by_judge, "disagreements": disagreements,
    }


def model_reliability(db_path: Path) -> dict[str, Any]:
    models: dict[str, dict[str, Any]] = {}
    with closing(_readonly(db_path)) as conn:
        for model, bucket in sorted(_by_model(conn).items()):
            row = _reliability_row(int(bucket["passed"]), int(bucket["run_count"]))
            row["tokens_total"] = int(bucket["tokens_total"])
            row["tokens_per_pass"] = int(bucket["tokens_per_pass"] or 0)
            models[model] = row
    return {"model_count": len(models), "models": models}


def main(argv: Sequence[str] | None = None) -> int:
    given = list(argv) if argv is not None else None
    if given and given[0] in MAINTENANCE:
        return importlib.import_module(f".{MAINTENANCE[given[0]]}", __package__).main(given[1:])
    parser = argparse.ArgumentParser(prog="python -m repo_suites store",
                                     epilog="maintenance: " + ", ".join(sorted(MAINTENANCE)))
    sub = parser.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser("ingest")
    ingest.add_argument("path", type=Path)
    ingest.add_argument("--audits", type=Path)
    ingest.add_argument("--cas-db", type=Path, default=None)
    ingest.add_argument("--cas-no-fts", action="store_true")
    query = sub.add_parser("query")
    query.add_argument("--sql", required=True)
    query.add_argument("--limit", type=int, default=500)
    search = sub.add_parser("search")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=25)
    board = sub.add_parser("leaderboard")
    board.add_argument("--markdown", action="store_true")
    diff = sub.add_parser("diff")
    diff.add_argument("left")
    diff.add_argument("right")
    rel = sub.add_parser("reliability")
    rel.add_argument("--markdown", action="store_true")
    models_cmd = sub.add_parser("models")
    models_cmd.add_argument("--markdown", action="store_true")
    cross = sub.add_parser("cross-audit")
    for command in (ingest, query, search, sub.add_parser("stats"), board, diff, rel, models_cmd, cross):
        command.add_argument("--db", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "ingest" and args.cas_no_fts and args.cas_db is None:
        parser.error("--cas-no-fts requires --cas-db")
    try:
        if args.command == "ingest":
            result = ingest_path(args.db, args.path, args.audits)
            if args.cas_db is not None:
                result["cas"] = cas_store.ingest_warehouse(args.cas_db, args.db, args.path, index_fts=not args.cas_no_fts)
        elif args.command == "query":
            result = query_sql(args.db, args.sql, args.limit)
        elif args.command == "search":
            result = search_traces(args.db, args.query, args.limit)
        elif args.command == "leaderboard":
            board_data = leaderboard(args.db)
            if args.markdown:
                print(format_leaderboard_md(board_data))
                return 0
            result = board_data
        elif args.command == "diff":
            result = diff_runs(args.db, args.left, args.right)
        elif args.command == "reliability":
            rel_data = reliability(args.db)
            if args.markdown:
                print(format_reliability_md(rel_data))
                return 0
            result = rel_data
        elif args.command == "models":
            m_data = model_reliability(args.db)
            if args.markdown:
                print(format_models_md(m_data))
                return 0
            result = m_data
        elif args.command == "cross-audit":
            result = cross_audit_summary(args.db)
        else:
            result = store_stats(args.db)
        print(json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False, default=bytes.hex))
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
