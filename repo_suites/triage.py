from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import blame, doctor, economics, health, store
from .rt_common import canon

MAX_TRIAGE_RUNS = 100_000
MAX_FAILURE_ITEMS = 10
_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
_CATEGORY_RANK = {
    "db_issue": 0,
    "impossible": 1,
    "high_variance": 2,
    "high_friction": 3,
    "saturated": 4,
    "dominated_mode": 5,
}
_RECOMMENDATIONS = {
    "impossible": "Inspect task solvability and verifier behavior; no measured run passed.",
    "high_variance": "Re-run paired seeds and investigate nondeterminism before comparing modes.",
    "high_friction": "Inspect ownership and startup claims; reduce coordination friction.",
    "saturated": "Replace or harden this task; the current suite is saturated.",
}


def _action(severity: str, category: str, target: str, metric: str, recommendation: str) -> dict[str, Any]:
    assert severity in _SEVERITY_RANK and category in _CATEGORY_RANK
    assert target and metric and recommendation
    return {
        "severity": severity,
        "category": category,
        "target": target,
        "metric": metric,
        "recommendation": recommendation,
    }


def _health_actions(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    actions = []
    severities = {"impossible": "high", "high_friction": "high", "high_variance": "medium", "saturated": "low"}
    for task, row in sorted(report["tasks"].items()):
        statuses = set(row["statuses"])
        metric = (
            f"pass_rate={row['pass_rate']:.4f};runs={row['run_count']};"
            f"variance={row['variance_score']:.4f};"
            f"friction={row['ownership_rate'] + row['friction_rate']:.4f}"
        )
        for category in ("impossible", "high_variance", "high_friction", "saturated"):
            if category in statuses:
                actions.append(_action(
                    severities[category], category, task, metric, _RECOMMENDATIONS[category]
                ))
    assert all(action["category"] != "db_issue" for action in actions)
    return actions


def _number(value: Any) -> str:
    assert value is None or isinstance(value, (int, float))
    return "undefined" if value is None else f"{float(value):.4f}"


def _build_actions(
    health_report: Mapping[str, Any], economics_report: Mapping[str, Any], doctor_report: Mapping[str, Any]
) -> list[dict[str, Any]]:
    actions = []
    if not doctor_report["healthy"]:
        actions.append(_action(
            "high", "db_issue", str(doctor_report["db"]),
            f"findings={doctor_report['findings_total']}",
            "Repair store integrity findings before comparing runs.",
        ))
    actions.extend(_health_actions(health_report))
    for mode, row in sorted(economics_report["modes"]["configs"].items()):
        if row["dominated"]:
            dominators = ",".join(row["dominated_by"])
            metric = (
                f"pass_rate={row['pass_rate']:.4f};tokens_per_pass={_number(row['tokens_per_pass'])};"
                f"median_sec={_number(row['median_sec'])}"
            )
            actions.append(_action(
                "medium", "dominated_mode", mode, metric,
                f"Prefer {dominators}; they dominate this mode on quality and cost.",
            ))
    actions.sort(key=lambda item: (
        _SEVERITY_RANK[item["severity"]], _CATEGORY_RANK[item["category"]],
        item["target"], item["metric"], item["recommendation"],
    ))
    assert all(set(item) == {"severity", "category", "target", "metric", "recommendation"} for item in actions)
    return actions


def _string_list(raw: Any, run_key: str, column: str) -> list[str]:
    value = json.loads(raw or "[]")
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"invalid {column} for run {run_key}")
    return value


def _ranked_counts(counts: Counter[str]) -> list[dict[str, Any]]:
    assert all(isinstance(name, str) and type(count) is int and count > 0 for name, count in counts.items())
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:MAX_FAILURE_ITEMS]
    return [{"name": name, "count": count} for name, count in ranked]


def _failure_counts(db_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    flags: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT run_key,flags_json,failures_json FROM runs ORDER BY run_key LIMIT ?",
            (MAX_TRIAGE_RUNS + 1,),
        )
        for index, (run_key, flags_json, failures_json) in enumerate(rows):
            if index >= MAX_TRIAGE_RUNS:
                raise ValueError(f"triage exceeds {MAX_TRIAGE_RUNS} runs")
            assert isinstance(run_key, str) and run_key
            flags.update(_string_list(flags_json, run_key, "flags_json"))
            failures.update(_string_list(failures_json, run_key, "failures_json"))
    return _ranked_counts(flags), _ranked_counts(failures)


def build_triage(db_path: Path, runs_dir: Path | None = None, top: int = 10) -> dict[str, Any]:
    assert isinstance(db_path, Path) and (runs_dir is None or isinstance(runs_dir, Path))
    if type(top) is not int or not 0 < top <= 100:
        raise ValueError("top must be an integer between 1 and 100")
    health_report = health.suite_health(db_path)
    economics_report = economics.compute_economics(db_path)
    doctor_report = doctor.run_doctor(db_path)
    top_flags, top_failures = _failure_counts(db_path)
    blame_report = blame.blame_target(runs_dir) if runs_dir is not None else None
    actions = _build_actions(health_report, economics_report, doctor_report)[:top]
    report = {
        "db": str(db_path),
        "runs_dir": str(runs_dir) if runs_dir is not None else None,
        "top": top,
        "health": health_report,
        "economics": economics_report,
        "doctor": doctor_report,
        "top_flags": top_flags,
        "top_failures": top_failures,
        "blame": blame_report,
        "actions": actions,
    }
    assert len(actions) <= top and len(top_flags) <= MAX_FAILURE_ITEMS
    assert len(top_failures) <= MAX_FAILURE_ITEMS and (blame_report is None) == (runs_dir is None)
    return report


def _md(value: Any) -> str:
    return " ".join(str(value).split()).replace("|", "\\|")


def _count_section(lines: list[str], title: str, rows: Sequence[Mapping[str, Any]]) -> None:
    assert len(rows) <= MAX_FAILURE_ITEMS
    lines.extend(["", f"## {title}", "", "| Name | Count |", "| --- | ---: |"])
    if rows:
        lines.extend(f"| {_md(row['name'])} | {row['count']} |" for row in rows)
    else:
        lines.append("| none | 0 |")


def format_triage_md(report: Mapping[str, Any]) -> str:
    assert isinstance(report, Mapping) and isinstance(report["actions"], Sequence)
    summary = report["health"]["summary"]
    lines = [
        "# Triage", "",
        f"Database: `{_md(report['db'])}`",
        f"Tasks: {summary['task_count']}; runs: {summary['run_count']}; "
        f"doctor findings: {report['doctor']['findings_total']}.", "",
        "## Actions", "",
        "| Severity | Category | Target | Metric | Recommendation |",
        "| --- | --- | --- | --- | --- |",
    ]
    for action in report["actions"]:
        lines.append(
            f"| {action['severity']} | {action['category']} | {_md(action['target'])} "
            f"| {_md(action['metric'])} | {_md(action['recommendation'])} |"
        )
    if not report["actions"]:
        lines.append("| none | none | none | none | No action required. |")
    _count_section(lines, "Top failure flags", report["top_flags"])
    _count_section(lines, "Top failures", report["top_failures"])
    if report["blame"] is not None:
        lines.extend(["", "## Native blame", "", "| Category | Runs |", "| --- | ---: |"])
        for category, count in report["blame"]["category_counts"].items():
            lines.append(f"| {_md(category)} | {count} |")
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify triage")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--runs", type=Path)
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report = build_triage(args.db, args.runs, args.top)
        text = canon(report) if args.json else format_triage_md(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 0


def _insert_run(
    conn: sqlite3.Connection, task: str, mode: str, index: int, reward: int,
    flags: Sequence[str] = (), failures: Sequence[str] = (),
) -> None:
    assert task and mode in ("team", "solo") and 0 <= index < 5 and reward in (0, 1)
    key = f"{task}-{mode}-{index}"
    conn.execute(
        "INSERT INTO runs(run_key,label,task,mode,reward,wall_seconds,tokens_in,tokens_out,"
        "flags_json,failures_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (key, key, task, mode, float(reward), 20.0 if mode == "team" else 10.0,
         100 if mode == "team" else 50, 0, canon(list(flags)), canon(list(failures))),
    )


def _seed_dst(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        store._init_db(conn)
        for mode in ("team", "solo"):
            for index in range(5):
                _insert_run(conn, "saturated", mode, index, 1)
                flags = (("startup_claim_friction",) if mode == "team" else ())
                if mode == "team" and index < 2:
                    flags = (*flags, "ownership_violation")
                _insert_run(conn, "friction", mode, index, 0, flags, ("check_failed:integration",))
                reward = int(index % 2 == 0)
                failures = () if reward else ("check_failed:flaky",)
                _insert_run(conn, "variance", mode, index, reward, (), failures)


def _native_dst(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    blame._write_native_run(
        root, "native", 0.0, ("check_failed:native",), ("seat-a",),
        (("task_done", "seat-a", {"id": "task-a"}),),
        {"seat-a": (("python -m pytest", True, 10, 5),)}, 1,
    )
    return root


def _expect_invalid(db_path: Path) -> None:
    for top in (0, 101, True):
        try:
            build_triage(db_path, top=top)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid top accepted: {top}")
    for argv in ([], ["--db", str(db_path), "--top", "0"],
                 ["--db", str(db_path), "--top", "bad"],
                 ["--db", str(db_path.parent / "absent.db")]):
        with redirect_stderr(StringIO()):
            try:
                main(argv)
            except SystemExit as exc:
                assert exc.code == 2
            else:
                raise AssertionError(f"invalid arguments accepted: {argv}")


def _check_cli(db_path: Path, native: Path, root: Path) -> None:
    expected = build_triage(db_path, native, 3)
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db_path), "--runs", str(native), "--top", "3"]) == 0
    assert output.getvalue() == format_triage_md(expected) + "\n"
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db_path), "--runs", str(native), "--top", "3", "--json"]) == 0
    assert json.loads(output.getvalue()) == expected
    destination = root / "nested" / "triage.json"
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db_path), "--top", "2", "--json", "--out", str(destination)]) == 0
    assert output.getvalue() == ""
    assert destination.read_text(encoding="utf-8") == canon(build_triage(db_path, top=2)) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "triage.db"
    _seed_dst(db_path)
    report = build_triage(db_path)
    assert report == build_triage(db_path) and report["blame"] is None
    assert [action["category"] for action in report["actions"]] == [
        "impossible", "high_friction", "high_variance", "dominated_mode", "saturated",
    ]
    assert report["actions"][0]["target"] == "friction"
    assert report["actions"][-1]["severity"] == "low"
    assert report["top_flags"] == [
        {"name": "startup_claim_friction", "count": 5}, {"name": "ownership_violation", "count": 2},
    ]
    assert report["top_failures"][0] == {"name": "check_failed:integration", "count": 10}
    assert build_triage(db_path, top=2)["actions"] == report["actions"][:2]
    native = _native_dst(root / "native-runs")
    with_native = build_triage(db_path, native)
    assert with_native["blame"]["run_count"] == 1
    assert with_native["blame"]["runs"][0]["category"] == "check_failed:native"
    assert "check_failed:native" in format_triage_md(with_native)
    _check_cli(db_path, native, root)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE runs SET label='saturated-solo-0' WHERE run_key='saturated-team-0'")
    dirty = build_triage(db_path)
    assert dirty["doctor"]["duplicate_labels"] == 1
    assert dirty["actions"][0]["category"] == "db_issue"
    _expect_invalid(db_path)


if __name__ == "__main__":
    raise SystemExit(main())
