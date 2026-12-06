from __future__ import annotations

import argparse
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from html import escape
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

MAX_AUDIT_ROWS = 100_000


def _new_run(run_key: str, label: str, task: str, mode: str, reward: float) -> dict[str, Any]:
    assert run_key and label and task and mode
    return {
        "run_key": run_key,
        "label": label,
        "task": task,
        "mode": mode,
        "reward": reward,
        "total": 0,
        "accepted": 0,
        "rejected": 0,
        "verified_count": 0,
        "rejected_count": 0,
        "judges": {},
    }


def _load_audits(
    db_path: Path, judge_filter: str | None
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], int, int]:
    by_judge: dict[str, dict[str, Any]] = {}
    by_run: dict[str, dict[str, Any]] = {}
    total = accepted_total = 0
    sql = (
        "SELECT r.run_key,r.label,r.task,r.mode,r.reward,a.judge,a.verdict,a.accepted,"
        "a.verified_count,a.rejected_count FROM audits a JOIN runs r ON r.run_key=a.run_key "
    )
    params: tuple[Any, ...] = (MAX_AUDIT_ROWS + 1,)
    if judge_filter is not None:
        sql += "WHERE a.judge=? "
        params = (judge_filter, MAX_AUDIT_ROWS + 1)
    sql += "ORDER BY r.label,r.run_key,a.judge LIMIT ?"
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        rows = conn.execute(sql, params)
        for index, row in enumerate(rows):
            if index >= MAX_AUDIT_ROWS:
                raise ValueError(f"audit digest exceeds {MAX_AUDIT_ROWS} rows")
            run_key, label, task, mode, reward, judge, verdict, accepted, verified, rejected = row
            assert all(isinstance(value, str) and value for value in (run_key, label, task, mode, judge, verdict))
            assert reward is not None and accepted in (0, 1)
            verified = int(verified)
            rejected = int(rejected)
            assert verified >= 0 and rejected >= 0
            total += 1
            accepted_total += int(accepted)
            stats = by_judge.setdefault(judge, {
                "total": 0, "accepted": 0, "verified_citations": 0, "rejected_citations": 0,
            })
            stats["total"] += 1
            stats["accepted"] += int(accepted)
            stats["verified_citations"] += verified
            stats["rejected_citations"] += rejected
            run = by_run.setdefault(
                run_key, _new_run(run_key, label, task, mode, float(reward))
            )
            assert judge not in run["judges"]
            run["total"] += 1
            run["accepted"] += int(accepted)
            run["rejected"] += 1 - int(accepted)
            run["verified_count"] += verified
            run["rejected_count"] += rejected
            run["judges"][judge] = {
                "verdict": verdict,
                "accepted": int(accepted),
                "verified_count": verified,
                "rejected_count": rejected,
            }
    assert 0 <= accepted_total <= total <= MAX_AUDIT_ROWS
    return by_judge, by_run, total, accepted_total


def build_audit_digest(
    db_path: Path, judge_filter: str | None = None, limit: int = 25
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if type(limit) is not int or not 0 < limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    if judge_filter is not None and (not isinstance(judge_filter, str) or not judge_filter.strip()):
        raise ValueError("judge_filter must be a non-empty string")
    by_judge, by_run, total, accepted = _load_audits(db_path, judge_filter)
    for stats in by_judge.values():
        citations = stats["verified_citations"] + stats["rejected_citations"]
        stats["citation_precision"] = round(stats["verified_citations"] / citations, 4) if citations else 0.0
        assert 0.0 <= stats["citation_precision"] <= 1.0
    multi = [run for run in by_run.values() if len(run["judges"]) >= 2]
    disagreements = []
    for run in sorted(multi, key=lambda item: (item["label"], item["run_key"])):
        judges = list(run["judges"].values())
        if len({item["verdict"] for item in judges}) > 1 or len({item["accepted"] for item in judges}) > 1:
            disagreements.append(run)
    top_rejected = [
        run for run in by_run.values() if run["rejected_count"] > 0 or run["accepted"] == 0
    ]
    top_rejected.sort(
        key=lambda item: (-item["rejected_count"], item["accepted"], item["label"], item["run_key"])
    )
    assert len(disagreements) <= len(multi) <= len(by_run)
    return {
        "db": str(db_path),
        "judge_filter": judge_filter,
        "limit": limit,
        "total_audits": total,
        "accepted": accepted,
        "rejected": total - accepted,
        "by_judge": dict(sorted(by_judge.items())),
        "multi_judge_runs": len(multi),
        "disagreements": disagreements,
        "top_rejected": top_rejected[:limit],
    }


def _md_cell(value: Any) -> str:
    return (
        escape(str(value))
        .replace("\\", "&#92;")
        .replace("|", "&#124;")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _judge_summary(run: Mapping[str, Any]) -> str:
    return ", ".join(
        f"{judge}: {item['verdict']}, accepted={item['accepted']}"
        for judge, item in sorted(run["judges"].items())
    )


def format_audit_digest_md(report: Mapping[str, Any]) -> str:
    assert report["total_audits"] >= 0 and report["accepted"] >= 0
    lines = [
        "## Audit digest",
        "",
        f"Audits: {report['total_audits']}; accepted: {report['accepted']}; rejected: {report['rejected']}.",
        f"Multi-judge runs: {report['multi_judge_runs']}; disagreements: {len(report['disagreements'])}.",
        "",
        "| Judge | Audits | Accepted | Verified citations | Rejected citations | Citation precision |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for judge, stats in report["by_judge"].items():
        lines.append(
            f"| `{_md_cell(judge)}` | {stats['total']} | {stats['accepted']} | "
            f"{stats['verified_citations']} | {stats['rejected_citations']} | "
            f"{stats['citation_precision']:.1%} |"
        )
    lines.extend([
        "", "### Disagreements", "",
        "| Run | Task | Mode | Reward | Judges |", "| --- | --- | --- | ---: | --- |",
    ])
    for run in report["disagreements"]:
        lines.append(
            f"| `{_md_cell(run['label'])}` | {_md_cell(run['task'])} | {_md_cell(run['mode'])} | "
            f"{run['reward']:.4g} | {_md_cell(_judge_summary(run))} |"
        )
    lines.extend([
        "", "### Top rejected", "",
        "| Run | Task | Mode | Reward | Audits | Accepted | Rejected citations |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: |",
    ])
    for run in report["top_rejected"]:
        lines.append(
            f"| `{_md_cell(run['label'])}` | {_md_cell(run['task'])} | {_md_cell(run['mode'])} | "
            f"{run['reward']:.4g} | {run['total']} | {run['accepted']} | {run['rejected_count']} |"
        )
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.audit_digest")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--judge")
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        report = build_audit_digest(args.db, args.judge, args.limit)
        rendered = canon(report) if args.json else format_audit_digest_md(report)
        if args.out is not None:
            args.out.write_text(rendered + "\n", encoding="utf-8")
        else:
            print(rendered)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 0


def _insert_dst_run(conn: sqlite3.Connection, label: str, task: str, mode: str, reward: int) -> None:
    assert label and task and mode and reward in (0, 1)
    conn.execute(
        "INSERT INTO runs(run_key,label,task,mode,reward) VALUES (?,?,?,?,?)",
        (label, label, task, mode, float(reward)),
    )


def _insert_dst_audit(
    conn: sqlite3.Connection, label: str, judge: str, verdict: str, accepted: int,
    verified: int, rejected: int,
) -> None:
    assert label and judge and verdict and accepted in (0, 1) and verified >= 0 and rejected >= 0
    conn.execute(
        "INSERT INTO audits(run_key,judge,verdict,accepted,verified_count,rejected_count) "
        "VALUES (?,?,?,?,?,?)",
        (label, judge, verdict, accepted, verified, rejected),
    )


def _seed_dst(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        store._init_db(conn)
        for label, task, mode, reward in (
            ("run-a", "api", "team", 1),
            ("run-b", "queue", "solo", 0),
            ("run-c", "cache", "silent", 0),
            ("run-d", "webhook", "team", 0),
        ):
            _insert_dst_run(conn, label, task, mode, reward)
        for audit in (
            ("run-a", "alpha", "pass", 1, 2, 0),
            ("run-a", "beta", "pass", 1, 1, 0),
            ("run-b", "alpha", "reject", 0, 1, 2),
            ("run-b", "beta", "pass", 1, 0, 1),
            ("run-c", "alpha", "review", 0, 0, 1),
            ("run-c", "beta", "review", 1, 2, 0),
            ("run-d", "alpha", "reject", 0, 0, 1),
        ):
            _insert_dst_audit(conn, *audit)


def _expect_invalid(db_path: Path, judge_filter: str | None, limit: int) -> None:
    try:
        build_audit_digest(db_path, judge_filter, limit)
    except ValueError:
        return
    raise AssertionError((judge_filter, limit))


def _expect_cli_invalid(db_path: Path, option: str, value: str) -> None:
    with redirect_stderr(StringIO()):
        try:
            main(["--db", str(db_path), option, value])
        except SystemExit as exc:
            assert exc.code == 2
            return
    raise AssertionError((option, value))


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    empty_path = root / "empty.db"
    with closing(sqlite3.connect(empty_path)) as conn, conn:
        store._init_db(conn)
    empty = build_audit_digest(empty_path)
    assert empty["total_audits"] == empty["accepted"] == empty["rejected"] == 0
    assert empty["by_judge"] == {} and empty["multi_judge_runs"] == 0
    assert empty["disagreements"] == empty["top_rejected"] == []
    db_path = root / "audits.db"
    _seed_dst(db_path)
    report = build_audit_digest(db_path, limit=2)
    assert (report["total_audits"], report["accepted"], report["rejected"]) == (7, 4, 3)
    assert report["multi_judge_runs"] == 3 and len(report["disagreements"]) == 2
    assert [run["label"] for run in report["disagreements"]] == ["run-b", "run-c"]
    assert report["by_judge"]["alpha"] == {
        "total": 4, "accepted": 1, "verified_citations": 3,
        "rejected_citations": 4, "citation_precision": 0.4286,
    }
    assert report["by_judge"]["beta"]["citation_precision"] == 0.75
    assert [run["label"] for run in report["top_rejected"]] == ["run-b", "run-d"]
    filtered = build_audit_digest(db_path, "alpha")
    assert filtered["total_audits"] == 4 and filtered["accepted"] == 1
    assert list(filtered["by_judge"]) == ["alpha"]
    assert filtered["multi_judge_runs"] == 0 and filtered["disagreements"] == []
    rendered = format_audit_digest_md(report)
    assert rendered.startswith("## Audit digest\n") and "### Top rejected" in rendered
    out_path = root / "digest.json"
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db_path), "--limit", "2", "--json", "--out", str(out_path)]) == 0
    assert output.getvalue() == "" and out_path.read_text(encoding="utf-8") == canon(report) + "\n"
    for judge_filter, limit in ((None, 0), (None, 201), ("", 25), (" ", 25)):
        _expect_invalid(db_path, judge_filter, limit)
    _expect_cli_invalid(db_path, "--limit", "0")
    _expect_cli_invalid(db_path, "--judge", "")


if __name__ == "__main__":
    raise SystemExit(main())
