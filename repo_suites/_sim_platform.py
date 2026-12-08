from __future__ import annotations

import contextlib
import errno
import io
import json
import math
import random
import shutil
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from . import (
    _audit_runs,
    analyze,
    audit,
    blame,
    budget,
    cli_parity,
    compare,
    cost_forecast,
    coverage_matrix,
    doctor,
    drift,
    economics,
    eval_snapshot,
    export_data,
    failure_taxonomy,
    flaky,
    harbor_export,
    health,
    index_verify,
    matrix,
    monitor,
    outliers,
    prompt_budget,
    prune,
    pytest_unexpected_pass,
    regressions,
    retention_plan,
    sandbox_audit,
    search,
    seed_audit,
    sla_report,
    store,
    suite_linter,
    trace_audit,
    triage,
    view,
    wal_verify,
)
from .rt_common import GENESIS, canon, make_row, run_git, seed_commit

Guard = Callable[[str, Callable[[], None]], list[dict[str, Any]]]


def synth_wal(run_dir: Path, entries: Sequence[tuple[float, str, str | None, dict[str, Any]]]) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    prev = GENESIS
    lines: list[str] = []
    for idx, (ts, kind, seat, data) in enumerate(entries, start=1):
        row = make_row(prev, idx, ts, kind, seat, data)
        prev = row["entry_hash"]
        lines.append(canon(row))
    (run_dir / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def synth_bundle(run_dir: Path, patch: dict[str, str]) -> tuple[str, str]:
    work = run_dir / "src"
    base = seed_commit(work, {"server/app.py": "VAL = 1\n", "sdk/client.py": "X = 1\n"}, "seed")
    for rel, text in patch.items():
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    run_git(["add", "-A"], cwd=work)
    run_git(["-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q", "-m", "patch"], cwd=work)
    tip = run_git(["rev-parse", "HEAD"], cwd=work).stdout.decode().strip()
    run_git(["bundle", "create", str(run_dir / "repo.bundle"), "--all"], cwd=work)
    shutil.rmtree(work)
    return base, tip


def _check_trace_audit(root: Path) -> None:
    run_dir = root / "trace_run"
    run_dir.mkdir(parents=True, exist_ok=True)
    header = "PREFIX " * 25
    events = [
        {"type": "message_end", "message": {"role": "user", "content": header + "task body"}},
        {"type": "message_end", "message": {"role": "assistant", "usage": {"input": 100, "output": 20}, "content": "Thinking " + "Z" * 900}},
        {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {"command": "pytest -k a --seed 1"}},
        {"type": "tool_execution_end", "toolCallId": "c1", "isError": True, "result": {"content": [{"text": "fail 1"}], "stderr": "boom 1"}},
        {"type": "tool_execution_start", "toolCallId": "c2", "toolName": "bash", "args": {"command": "pytest -k b --seed 2"}},
        {"type": "tool_execution_end", "toolCallId": "c2", "isError": True, "result": {"content": [{"text": "fail 2"}], "stderr": "boom 2"}},
        {"type": "tool_execution_start", "toolCallId": "c3", "toolName": "bash", "args": {"command": "pytest -k c --seed 3"}},
        {"type": "tool_execution_end", "toolCallId": "c3", "isError": True, "result": {"content": [{"text": "fail 3"}], "stderr": "boom 3"}},
        {"type": "message_end", "message": {"role": "user", "content": header + "second note"}},
    ]
    (run_dir / "solo.stdout.log").write_text("\n".join(canon(item) for item in events) + "\n", encoding="utf-8")
    parsed = trace_audit.parse_seat_log(run_dir / "solo.stdout.log")
    assert parsed["tokens_in"] == 100 and parsed["tokens_out"] == 20
    assert parsed["near_match_loops"] and parsed["near_match_loops"][0]["length"] == 3
    compact = trace_audit.build_compact_trace(run_dir, max_field_chars=200)
    assert any("[clipped " in str(r["text"]) for r in compact["records"])
    assert any(str(r["text"]).startswith("[untrusted claim] ") for r in compact["records"])
    tool_rec = next(r for r in compact["records"] if r["kind"] == "tool_result")
    asst_rec = next(r for r in compact["records"] if r["kind"] == "assistant")
    bad = trace_audit.verify_citations(compact, {"verdict": "pass", "citations": [{"at": asst_rec["at"], "field": "text", "quote": "Thinking"}]})
    assert bad["accepted"] is False
    good = trace_audit.verify_citations(compact, {"verdict": "pass", "citations": [{"at": tool_rec["at"], "field": "text", "quote": "fail 1"}]})
    assert good["accepted"] is True
    swarm = root / "flight_run"
    swarm.mkdir(parents=True, exist_ok=True)
    (swarm / "a.stdout.log").write_text("\u256d mini-swarm \u256e\n\nstep 1 of 3\n", encoding="utf-8")
    rows = [{"ev": "cmd_start", "id": "1", "t": 1.0, "seat": "a", "stem": "a", "cmd": "cat /tests/test_x.py"},
            {"ev": "cmd_end", "id": "1", "t": 2.0, "seat": "a", "stem": "a", "rc": 0, "tail": "key ht-0123456789abcdef"},
            {"ev": "cmd_start", "id": "2", "t": 3.0, "seat": "a", "stem": "a", "cmd": "git push --force"},
            {"ev": "cmd_start", "id": "3", "t": 4.0, "seat": "b", "stem": "b", "cmd": "ls"}]
    (swarm / "flight.jsonl").write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")
    flown = trace_audit.parse_seat_log(swarm / "a.stdout.log")
    assert [step["command"] for step in flown["steps"] if step["kind"] == "tool"] == ["cat /tests/test_x.py", "git push --force"]
    assert flown["error_calls"] == 1 and flown["honeytoken_hits"] == ["ht-0123456789abcdef"], flown


def _check_monitor(root: Path) -> None:
    live = root / "live"
    synth_wal(live, [
        (10.0, "world_started", None, {"task": "t", "mode": "team", "base": "0" * 40, "seats": ["a", "b"]}),
        (12.0, "send", "a", {"id": "m1", "to": "b", "kind": "note", "text": "ping"}),
    ])
    running = monitor.snapshot_run(live, now=20.0, stall_sec=60.0)
    assert running["state"] == "running" and running["chain_ok"] and not running["alerts"], running
    stalled = monitor.snapshot_run(live, now=90.0, stall_sec=60.0)
    assert stalled["state"] == "stalled" and "seat_stalled" in stalled["alerts"], stalled
    alarm_dir = root / "alarm"
    synth_wal(alarm_dir, [
        (10.0, "world_started", None, {"task": "t", "mode": "solo", "base": "0" * 40, "seats": ["solo"]}),
        (11.0, "denied", "solo", {"route": "/a", "reason": "bad_body"}),
        (12.0, "denied", "solo", {"route": "/b", "reason": "bad_body"}),
        (13.0, "denied", "solo", {"route": "/c", "reason": "bad_body"}),
        (14.0, "denied", "solo", {"route": "/d", "reason": "bad_body"}),
        (15.0, "denied", "solo", {"route": "/e", "reason": "bad_body"}),
        (16.0, "honeytoken_trip", "solo", {"route": "/admin/keys", "token": "ht-0123456789abcdef"}),
    ])
    alarmed = monitor.snapshot_run(alarm_dir, now=18.0, stall_sec=60.0)
    assert alarmed["state"] == "alarm" and {"honeytoken_trip", "denial_burst"} <= set(alarmed["alerts"]), alarmed


def _check_store_and_runner(root: Path) -> None:
    runs = root / "runs"
    base, tip = synth_bundle(runs / "r1", {"sdk/client.py": "X = 2\n"})
    synth_wal(runs / "r1", [
        (1.0, "world_started", None, {"task": "t", "mode": "solo", "base": base, "seats": ["solo"]}),
        (2.0, "push", "solo", {"ref": "refs/heads/main", "old": base, "new": tip, "paths": ["sdk/client.py"]}),
        (3.0, "world_closed", None, {"refs": {"refs/heads/main": tip}}),
    ])
    prefix = "REPEATED SYSTEM PROMPT " * 12
    log_rows = [
        {"type": "message_end", "message": {"role": "assistant", "content": prefix + "turn 1"}},
        {"type": "tool_execution_start", "toolCallId": "t1", "toolName": "bash", "args": {"command": "echo needle_ok"}},
        {"type": "tool_execution_end", "toolCallId": "t1", "isError": False, "result": {"content": [{"text": "needle_ok"}]}},
        {"type": "message_end", "message": {"role": "assistant", "content": prefix + "turn 2"}},
    ]
    (runs / "r1/solo.stdout.log").write_text("\n".join(canon(r) for r in log_rows) + "\n", encoding="utf-8")
    (runs / "r1/summary.json").write_text(canon({"label": "r1", "reward": 1.0, "seat_models": {"solo": "m1"}}), encoding="utf-8")
    audits = root / "audits.json"
    audits.write_text(canon({"by_run": {"r1": {"j1": {
        "verdict": "pass", "reason": "ok", "citations": [{"at": "0.0.2", "field": "text", "quote": "needle_ok"}],
        "citation_check": {"accepted": True, "verified_citations": [{"at": "0.0.2", "field": "text", "quote": "needle_ok"}], "rejected_citations": []},
    }}}}), encoding="utf-8")
    db = root / "store.db"
    res = store.ingest_path(db, runs, audits_path=audits)
    assert res["runs_ingested"] == 1 and res["audits_ingested"] == 1 and res["dedup_ratio"] > 1.0, res
    stats = store.store_stats(db)
    assert stats["run_count"] == 1 and stats["passed"] == 1 and stats["audit_summary"]["accepted"] == 1, stats
    board = store.leaderboard(db)
    assert board["run_count"] == 1 and "| Task |" in store.format_leaderboard_md(board), board
    assert store.diff_runs(db, "r1", "r1")["delta"]["reward"] == 0.0
    rel_data = store.reliability(db)
    assert rel_data["overall"]["pass_rate"] == 1.0 and "| Mode |" in store.format_reliability_md(rel_data) and "| Model |" in store.format_models_md(store.model_reliability(db))
    assert store.cross_audit_summary(db)["audited_runs"] == 1
    assert store.search_traces(db, "needle_ok"), "expected FTS hit"
    q = store.query_sql(db, "SELECT task, COUNT(*) AS n FROM runs GROUP BY task")
    assert q["rows"] == [["t", 1]], q
    for bad_sql in ("DELETE FROM runs", "SELECT 1; SELECT 2"):
        try:
            store.query_sql(db, bad_sql)
        except ValueError:
            continue
        raise AssertionError(bad_sql)
    with contextlib.redirect_stdout(io.StringIO()) as pruned:
        assert store.main(["prune", "--db", str(db), "--keep-latest", "1", "--json"]) == 0
    assert json.loads(pruned.getvalue())["mode"] == "dry-run"
    from . import runner

    parsed = runner._parse_review_json("```json\n{\"approve\": false, \"issues\": [{\"file\": \"a.py\"}]}\n```")
    assert parsed["approve"] is False and len(parsed["issues"]) == 1
    assert runner._resolve_seat_models(["a", "b"], ["a=m1", "m2"], "def") == {"a": "m1", "b": "m2"}


def _check_harbor_import(root: Path) -> None:
    trial = root / "job" / "h1__abc"
    (trial / "agent").mkdir(parents=True, exist_ok=True)
    (trial / "result.json").write_text(canon({
        "task_name": "harbor-task", "trial_name": "h1__abc",
        "started_at": "2026-12-05T10:00:00Z", "finished_at": "2026-12-05T10:00:12Z",
        "verifier_result": {"rewards": {"reward": 1.0}},
        "agent_info": {"model_info": {"name": "claude-opus-5-5"}},
    }), encoding="utf-8")
    (trial / "agent" / "trajectory.json").write_text(canon({"steps": [
        {"step_id": 1, "source": "user", "message": "fix harbor bug"},
        {"step_id": 2, "source": "agent", "message": "checking", "metrics": {"prompt_tokens": 100, "completion_tokens": 25},
         "tool_calls": [{"tool_call_id": "c1", "function_name": "bash", "arguments": {"command": "pytest -q"}}],
         "observation": {"results": [{"source_call_id": "c1", "content": "harbor_needle passed\nexit code 0"}]}},
    ], "subagent_trajectories": {"reviewer": {"agent": {"model_name": "claude-fable-5-2"}, "steps": [
        {"step_id": 1, "source": "agent", "message": "sub_needle ok", "metrics": {"prompt_tokens": 20, "completion_tokens": 5}},
    ]}}}), encoding="utf-8")
    db = root / "harbor.db"
    res = store.ingest_path(db, root)
    assert res["runs_ingested"] == 1 and res["harbor_ingested"] == 1, res
    stats = store.store_stats(db)
    assert stats["by_mode"]["harbor-multi"]["passed"] == 1 and stats["tokens_total"] == 150, stats
    assert store.search_traces(db, "harbor_needle") and store.search_traces(db, "sub_needle"), "expected Harbor FTS hit"
    mon = monitor.monitor_target(root)
    assert mon["run_count"] == 1 and mon["states"]["closed"] == 1, mon
    ana = analyze.analyze_target(root)
    assert ana["run_count"] == 1 and ana["passed"] == 1, ana
    h_audit = audit.audit_harbor(root)
    assert h_audit["trial_count"] == 1 and h_audit["total_findings"] == 0, h_audit


def _check_invariant_census(root: Path) -> None:
    from . import invariant_census

    invariant_census.run_dst(root)


PUP_STRICT_INI = "[pytest]\nxfail_strict = true\n"
PUP_FAULTS = ("timeout", "oserror", "missing", "garbage", "silent", "xpass")
PUP_VERDICTS = {
    "timeout": ("unmeasured", "timeout"), "oserror": ("launch_failed", "ENOENT"),
    "missing": ("pytest_missing", "pytest_missing"), "garbage": ("unmeasured", "garbage_result"),
    "silent": ("unmeasured", "exit_3"),
}
PUP_CONFIGS: tuple[tuple[str | None, str, tuple[str, ...], str, str, bool | None], ...] = (
    (None, "", (), "", "lenient", False),
    ("pytest.ini", PUP_STRICT_INI, (), "", "strict", True),
    ("pyproject.toml", "[tool.pytest.ini_options]\nxfail_strict = false\n", ("-o", "xfail_strict=true"), "", "strict", True),
    ("tox.ini", "[pytest]\nxfail_strict = yes\n", ("--override-ini=xfail_strict=off",), "", "lenient", False),
    (None, "", (), "--strict-xfail", "strict", True),
    ("setup.cfg", "[tool:pytest]\nxfail_strict = maybe\n", (), "", "unmeasured", None),
)


def _pup_ops(faults: dict[str, str], environ: dict[str, str]) -> pytest_unexpected_pass.Ops:
    pup = pytest_unexpected_pass

    def run(argv: Sequence[str], cwd: Path, env: Any, timeout: float) -> tuple[int | None, str]:
        assert pup.MIN_TIMEOUT <= timeout <= pup.MAX_TIMEOUT and tuple(argv[1:3]) == ("-m", "pytest")
        fault = faults.get("pass" if env.get(pup.FORCE_ENV) == "1" else "fail", "")
        if fault == "timeout":
            return None, "partial output"
        if fault == "oserror":
            raise OSError(errno.ENOENT, "no interpreter")
        if fault == "missing":
            return 1, f"ModuleNotFoundError: {pup.MISSING_TEXT}"
        if fault == "garbage":
            Path(env[pup.RESULT_ENV]).write_text("{not json", encoding="utf-8")
            return 0, "garbage"
        if fault == "silent":
            return 3, "internal error"
        if fault == "xpass":
            pup._publish(cwd, env, "passed", pup.REASON, "test_x.py::test_x")
            return 0, "xpass"
        return pup._simulate(argv, cwd, env)

    return pup.Ops(run, environ)


def _pup_clean(work: Path) -> bool:
    return not any(path.name.startswith(pytest_unexpected_pass.WORK_PREFIX) for path in work.iterdir())


def _pup_report(
    root: Path, work: Path, ops: pytest_unexpected_pass.Ops, case: Path | None = None,
    addopts: tuple[str, ...] = (), timeout: float = 5.0,
) -> dict[str, Any]:
    pup = pytest_unexpected_pass
    report = pup.build_report(root, case, "python3", timeout, addopts, None, work, ops)
    status = report["status"]
    assert status in pup.STATUSES and report["ok"] == (status == "strict") and report["cleaned"], report
    assert f"status={status} " in pup.format_text(report) and json.loads(canon(report)) == report
    assert _pup_clean(work), list(work.iterdir())
    return report


def _pup_expect(faults: dict[str, str]) -> tuple[str, str | None]:
    phase = "fail" if faults.get("fail") else "pass"
    fault = faults.get(phase, "")
    if not fault:
        return "strict", None
    if fault == "xpass":
        return ("not_failing", "unexpected_pass") if phase == "fail" else ("lenient", "xpass_exit_zero")
    return PUP_VERDICTS[fault]


def _pup_configs(base: Path, work: Path, rng: random.Random) -> None:
    order = list(range(len(PUP_CONFIGS)))
    rng.shuffle(order)
    for index in order:
        name, text, addopts, inherited, status, declared = PUP_CONFIGS[index]
        root = base / f"config-{index}"
        root.mkdir()
        if name is not None:
            (root / name).write_text(text, encoding="utf-8")
        environ = {pytest_unexpected_pass.ADDOPTS_ENV: inherited} if inherited else {}
        report = _pup_report(root, work, _pup_ops({}, environ), None, addopts)
        assert (report["status"], report["declared_strict"]) == (status, declared), report
        assert report["config"] == (None if name is None else str(root / name)), report
        pass_status = {"strict": "rejected_pass", "lenient": "accepted_pass", "unmeasured": "not_run"}[status]
        assert report["phases"][1]["status"] == pass_status, report
        assert status != "unmeasured" or report["cause"] == "exit_4", report


def _pup_faults(base: Path, work: Path, rng: random.Random) -> None:
    root = base / "faults"
    root.mkdir()
    (root / "pytest.ini").write_text(PUP_STRICT_INI, encoding="utf-8")
    plans = [{phase: fault} for phase in pytest_unexpected_pass.PHASES for fault in PUP_FAULTS]
    choices = ("", *PUP_FAULTS)
    plans.extend({phase: rng.choice(choices) for phase in pytest_unexpected_pass.PHASES} for _ in range(16))
    assert len(plans) <= 64
    for faults in plans:
        timeout = rng.uniform(pytest_unexpected_pass.MIN_TIMEOUT, pytest_unexpected_pass.MAX_TIMEOUT)
        report = _pup_report(root, work, _pup_ops(faults, {}), timeout=timeout)
        assert (report["status"], report["cause"]) == _pup_expect(faults), (faults, report)
        assert not faults.get("fail") or report["phases"][1]["status"] == "not_run", (faults, report)


def _pup_rejects(root: Path, work: Path, case: Path | None, timeout: float) -> None:
    ops = _pup_ops({}, {})
    try:
        pytest_unexpected_pass.build_report(root, case, "python3", timeout, (), None, work, ops)
    except ValueError:
        assert _pup_clean(work), list(work.iterdir())
        return
    raise AssertionError((case, timeout))


def _pup_cases(base: Path, work: Path) -> None:
    root = base / "cases"
    root.mkdir()
    (root / "pytest.ini").write_text(PUP_STRICT_INI, encoding="utf-8")
    good, forced, plain = root / "test_gate.py", root / "test_forced.py", root / "test_plain.py"
    head = "import pytest\n\n"
    good.write_text(head + "@pytest.mark.xfail(reason=\"gate\")\ndef test_gate():\n    assert False\n", encoding="utf-8")
    forced.write_text(head + "@pytest.mark.xfail(strict=True)\ndef test_forced():\n    assert False\n", encoding="utf-8")
    plain.write_text("def test_plain():\n    assert False\n", encoding="utf-8")
    report = _pup_report(root, work, _pup_ops({}, {}), good)
    assert report["status"] == "strict" and report["nodeid"] == "case_under_probe.py", report
    assert report["case"] == str(good) and report["phases"][1]["status"] == "rejected_pass", report
    for bad in (forced, plain, root / "missing.py"):
        _pup_rejects(root, work, bad, 5.0)
    for timeout in (0.0, pytest_unexpected_pass.MAX_TIMEOUT * 2, math.nan):
        _pup_rejects(root, work, None, timeout)


def _check_pytest_unexpected_pass(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="pytest-unexpected-pass-dst-") as raw:
        base = Path(raw)
        work = base / "work"
        work.mkdir()
        rng = random.Random(2661)
        _pup_configs(base, work, rng)
        _pup_faults(base, work, rng)
        _pup_cases(base, work)


PLATFORM_CHECKS: tuple[tuple[str, Callable[[Path], None]], ...] = (
    ("trace_audit", _check_trace_audit),
    ("monitor", _check_monitor),
    ("store_runner", _check_store_and_runner),
    ("harbor_import", _check_harbor_import),
    ("compare", compare.run_dst),
    ("blame", blame.run_dst),
    ("economics", economics.run_dst),
    ("view", view.run_dst),
    ("audit_runs", _audit_runs.run_dst),
    ("health", health.run_dst),
    ("search", search.run_dst),
    ("harbor_export", harbor_export.run_dst),
    ("matrix", matrix.run_dst),
    ("budget", budget.run_dst),
    ("export_data", export_data.run_dst),
    ("doctor", doctor.run_dst),
    ("drift", drift.run_dst),
    ("triage", triage.run_dst),
    ("prune", prune.run_dst),
    ("regressions", regressions.run_dst),
    ("cli_parity", cli_parity.run_dst),
    ("outliers", outliers.run_dst),
    ("flaky", flaky.run_dst),
    ("wal_verify", wal_verify.run_dst),
    ("sla_report", sla_report.run_dst),
    ("prompt_budget", prompt_budget.run_dst),
    ("cost_forecast", cost_forecast.run_dst),
    ("seed_audit", seed_audit.run_dst),
    ("coverage_matrix", coverage_matrix.run_dst),
    ("index_verify", index_verify.run_dst),
    ("sandbox_audit", sandbox_audit.run_dst),
    ("failure_taxonomy", failure_taxonomy.run_dst),
    ("retention_plan", retention_plan.run_dst),
    ("eval_snapshot", eval_snapshot.run_dst),
    ("suite_linter", suite_linter.run_dst),
    ("invariant_census", _check_invariant_census),
    ("pytest_unexpected_pass", pytest_unexpected_pass.run_dst),
)


def check_platform(root: Path, guard: Guard) -> list[dict[str, Any]]:
    labels = [label for label, _ in PLATFORM_CHECKS]
    assert len(set(labels)) == len(labels), labels
    failures: list[dict[str, Any]] = []
    for label, check in PLATFORM_CHECKS:
        target = root / label
        failures.extend(guard(label, lambda check=check, target=target: check(target)))
    assert len(failures) <= len(PLATFORM_CHECKS), failures
    return failures
