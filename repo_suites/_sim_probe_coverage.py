from __future__ import annotations

import json
import random
import sqlite3
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from . import probe_coverage as pc
from . import verify_report as report

SEEDS = (26121901, 26121902, 26121903)
CASES = ("positive", "empty", "timeout", "missing", "legacy", "unknown", "contradiction",
         "count_mismatch", "row_mismatch", "wrong_flag", "negative", "no_score", "team")


def _arrange(directory: Path, fault: str, mode: str) -> None:
    timed = fault in ("timeout", "no_score", "contradiction")
    summary = dict(orchestration_mode=mode, seats={"falsifier": {"timed_out": timed}})
    details: pc.Row = dict(probes_total=0, probes_failed=0, probes=[])
    if fault in ("positive", "contradiction", "row_mismatch", "team"):
        details.update(probes_total=1, probes_failed=1, probes=[{"rc": 1, "passed": fault == "row_mismatch"}])
    elif timed:
        details.update(falsifier_timed_out=True)
    elif fault == "legacy":
        details.pop("probes_total")
    elif fault == "negative":
        details.update(probes_total=-1)
    elif fault == "wrong_flag":
        details.update(falsifier_timed_out=0)
    elif fault == "count_mismatch":
        details.update(probes_total=1)
    directory.mkdir()
    (directory / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    if fault != "missing":
        (directory / "falsifier_findings.json").write_text(
            "{" if fault == "unknown" else json.dumps(details), encoding="utf-8")


def _walk(root: Path, seed: int) -> None:
    target = pc.MODES[seed % len(pc.MODES)]
    db = root / "db"
    root.mkdir(parents=True)
    order = list(CASES)
    random.Random(seed).shuffle(order)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE runs(run_key TEXT, label TEXT, task TEXT, mode TEXT, reward REAL, path TEXT)")
        expected = pc.empty()
        for index, fault in enumerate(order):
            mode = "team" if fault == "team" else target
            reward = None if fault == "no_score" else (0.998 if fault == "empty" else 1)
            _arrange(root / fault, fault, mode)
            conn.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)", (str(index), fault, "task", mode, reward, fault))
            conn.commit()
            if mode == target:
                expected["runs"] += 1
                state = {"positive": "reported", "timeout": "timed_out_zero", "no_score": "timed_out_zero",
                         "empty": "other_zero"}.get(fault, "unknown")
                expected[state] += 1
                expected["passed_zero"] += fault == "timeout"
                expected["passed_timeout"] += fault == "timeout"
                expected["passed_unknown"] += state == "unknown"
            data = report.build_report(db)
            overall = data["by_task"]["overall"]
            assert overall[target]["probe_coverage"] == expected, (seed, fault)
            assert overall["team"]["probe_coverage"] == pc.empty()
            assert data["run_count"] == index + 1
    rendered = report.render_html(data)
    assert rendered.count("Falsifier coverage</h2>") == 1 and "Pass with 0" in rendered
    assert "| " + target + " | 12 | 1 | 2 | 1 | 8 | 1 | 1 | 8 |" in report._markdown(data)
    assert report.build_report(db) == data and not data["probe_coverage_complete"]
    for prefix, status in (("positive", 0), ("timeout", 1), ("missing", 1), ("team", 1), ("absent", 1), ("", 1)):
        out, err = StringIO(), StringIO()
        args = ["--db", str(db), "--runs-root", str(root), "--format", "json", "--label-prefix", prefix]
        with redirect_stdout(out), redirect_stderr(err):
            assert report.main([*args, "--require-probes"]) == status
        assert json.loads(out.getvalue())["probe_coverage_complete"] == (status == 0)
        assert ("Incomplete probe coverage" in err.getvalue()) == bool(status)


def _aliases(root: Path, seed: int) -> None:
    root.mkdir(parents=True)
    db = root / "db"
    target = pc.MODES[seed % len(pc.MODES)]
    mode = "team" if target == "team-falsify" else "solo"
    _arrange(root / "one", "positive", target)
    _arrange(root / "two", "positive", target)
    first = root / "one" / "summary.json"
    second = root / "two" / "summary.json"
    before = first.read_bytes()
    valid = json.loads(before)
    order = ["direct", "copied", "adjacent", "reused", "metadata", "missing", "lost", "wrong_id", "qualified"]
    random.Random(seed).shuffle(order)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE runs(run_key TEXT, label TEXT, task TEXT, mode TEXT, reward REAL, path TEXT, run_id TEXT)")
        conn.execute("INSERT INTO runs VALUES ('first','one','task',?,1,'one',NULL)", (mode,))
        for fault in order:
            conn.execute("DELETE FROM runs WHERE run_key='next'")
            first.write_bytes(before)
            second.write_bytes(before)
            label, path, rid = "two", "two", None
            if fault in ("adjacent", "lost", "qualified"):
                path = "absent"
            if fault in ("adjacent", "copied", "reused"):
                label = "one"
            if fault == "reused":
                path = "one"
            if fault == "copied":
                path = str((root / "other" / "one").resolve())
            if fault == "metadata":
                second.write_text(json.dumps({**valid, "run_key":"unrelated"}))
            if fault == "missing":
                second.unlink()
            if fault in ("wrong_id", "qualified"):
                rid = "qualified"
                second.write_text(json.dumps({**valid, "run_id":rid if fault == "qualified" else "wrong"}))
            second_mode = mode if fault in ("missing", "lost") else target
            conn.execute("INSERT INTO runs VALUES ('next',?,'task',?,1,?,?)", (label, second_mode, path, rid))
            conn.commit()
            data = report.build_report(db, runs_root=root)
            coverage = data["by_task"]["overall"][target]["probe_coverage"]
            valid_pair = fault in ("direct", "qualified")
            assert data["probe_coverage_complete"] == valid_pair, (seed, fault)
            assert data["probe_coverage_unresolved"] == (0 if valid_pair else 2 if fault == "reused" else 1)
            assert coverage["reported"] == (2 if valid_pair else 0 if fault == "reused" else 1)
            assert ("Could not attribute" in report.render_html(data)) != valid_pair
            assert ("Could not attribute" in report._markdown(data)) != valid_pair
            assert data["run_count"] == 2 and first.read_bytes() == before


def simulate(root: Path) -> None:
    for seed in SEEDS:
        _walk(root / str(seed), seed)
        _aliases(root / f"claim-{seed}", seed)
