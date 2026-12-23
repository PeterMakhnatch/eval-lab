from __future__ import annotations

import contextlib
import io
import json
import shutil
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import (
    _audit_runs,
    _sim_batch_status,
    _sim_runner,
    _sim_runner_signals,
    _sim_supervisor,
    _sim_temp_folder,
    analyze,
    audit,
    blame,
    builder,
    cli_parity,
    compare,
    cost_forecast,
    coverage_matrix,
    doctor,
    economics,
    eval_snapshot,
    export_data,
    failure_taxonomy,
    flaky,
    handoff_audit,
    harbor_export,
    health,
    index_verify,
    matrix,
    message_impact,
    message_report,
    monitor,
    outliers,
    prompt_budget,
    prune,
    regrade,
    regrade_at,
    regressions,
    retention_plan,
    review_impact,
    review_report,
    review_trace,
    sandbox_audit,
    seed_audit,
    sla_report,
    spec,
    store,
    suite_linter,
    trace_audit,
    trace_report,
    triage,
    verifier_archive,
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


def _check_harness_logs(root: Path) -> None:
    claude = [{"type": "system", "subtype": "init"},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "Running the tests."},
                                                             {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "./seat-sh 'python3 -m unittest'"}}]}},
              {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "FAILED (failures=1)", "is_error": True}]}},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "All tests pass."}]}},
              {"type": "result", "subtype": "success", "result": "All tests pass."}]
    codex = [{"type": "thread.started"}, {"type": "item.completed", "item": {"type": "reasoning", "text": "plan"}},
             {"type": "item.completed", "item": {"type": "command_execution", "command": "bash -lc \"./seat-sh 'rs push -m x'\"",
                                                 "aggregated_output": "pushed", "exit_code": 0}},
             {"type": "item.completed", "item": {"type": "agent_message", "text": "Done."}}]
    kinds, logs = {}, root / "harness_logs"
    logs.mkdir(parents=True, exist_ok=True)
    for name, events in (("claude", claude), ("codex", codex)):
        (logs / f"{name}.stdout.log").write_text("\n".join(canon(item) for item in events) + "\n", encoding="utf-8")
        steps = trace_audit.parse_seat_log(logs / f"{name}.stdout.log")["steps"]
        kinds[name] = [(step["kind"], step["phase"], step["is_error"]) for step in steps]
    assert kinds["claude"] == [("assistant", "other", False), ("tool", "test", True), ("assistant", "other", False)], kinds
    assert kinds["codex"] == [("tool", "coord", False), ("assistant", "other", False)], kinds


def _check_trace_audit(root: Path) -> None:
    _check_harness_logs(root)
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
    for content in builder.all_contents():
        for mode in ("solo", "team", "review-loop"):
            if (base := "team" if mode == "team" else "solo") not in content.modes:
                continue
            seats = spec.seats_for(content, base)
            models = runner._mode_models(mode, seats, runner._scripted_specs(mode, []))
            assert set(models.values()) == {"swarm:scripted"}, (content.name, mode, models)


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
    rows = [{"task": name, "findings": found, "hidden_keys_checked": 2, "waived_fixture_keys": []}
            for name, found in (("a", []), ("b", [{"check": "leak", "key": "k"}]))]
    quiet = audit._text_report({"tasks": rows, "lint_findings": [], "seed_findings": [], "total_findings": 1})
    assert "ok a" not in quiet and "FAIL b findings=1" in quiet and "1/2 tasks clean, 4 hidden keys" in quiet, quiet


def _check_probe_agreement(root: Path) -> None:
    from . import probe_agreement

    probe_agreement.run_dst(root)


PROCESS_CHECKS: tuple[tuple[str, Callable[[Path], None]], ...] = (
    ("temp_folder", _sim_temp_folder.run_dst),
    ("supervisor", _sim_supervisor.run_dst),
)
PLATFORM_CHECKS: tuple[tuple[str, Callable[[Path], None]], ...] = (
    ("trace_audit", _check_trace_audit),
    ("monitor", _check_monitor),
    ("store_runner", _check_store_and_runner),
    ("recorded_options", _sim_runner.run_dst),
    ("runner_signals", _sim_runner_signals.run_dst),
    ("harbor_import", _check_harbor_import),
    ("compare", compare.run_dst),
    ("blame", blame.run_dst),
    ("economics", economics.run_dst),
    ("view", view.run_dst),
    ("audit_runs", _audit_runs.run_dst),
    ("health", health.run_dst),
    ("harbor_export", harbor_export.run_dst),
    ("matrix", matrix.run_dst),
    ("export_data", export_data.run_dst),
    ("doctor", doctor.run_dst),
    ("triage", triage.run_dst),
    ("prune", prune.run_dst),
    ("regrade", regrade.run_dst),
    ("regrade_at", regrade_at.run_dst),
    ("handoff_audit", handoff_audit.run_dst),
    ("review_impact", review_impact.run_dst),
    ("review_report", review_report.run_dst),
    ("review_trace", review_trace.run_dst),
    ("message_impact", message_impact.run_dst),
    ("message_report", message_report.run_dst),
    ("batch_status", _sim_batch_status.run_dst),
    ("trace_report", trace_report.run_dst),
    ("verifier_archive", verifier_archive.run_dst),
    ("regressions", regressions.run_dst),
    ("cli_parity", cli_parity.run_dst),
    ("outliers", outliers.run_dst),
    ("flaky", flaky.run_dst),
    ("wal_verify", wal_verify.run_dst),
    ("sla_report", sla_report.run_dst),
    ("probe_agreement", _check_probe_agreement),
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
)


def start_checks(pool: ThreadPoolExecutor, root: Path, guard: Guard) -> list[Future[tuple[list[dict[str, Any]], int]]]:
    return [pool.submit(lambda label=label, check=check: (guard(label, lambda: check(root / label)), 0)) for label, check in PROCESS_CHECKS]


def check_platform(root: Path, guard: Guard) -> list[dict[str, Any]]:
    labels = [label for label, _ in (*PROCESS_CHECKS, *PLATFORM_CHECKS)]
    assert len(set(labels)) == len(labels), labels
    failures: list[dict[str, Any]] = []
    for label, check in PLATFORM_CHECKS:
        target = root / label
        failures.extend(guard(label, lambda check=check, target=target: check(target)))
    assert len(failures) <= len(PLATFORM_CHECKS), failures
    return failures
