from __future__ import annotations

import hashlib
import json
import shutil
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random
from typing import Any

from worldwatch._io import discover_trials
from worldwatch._sim_cases import SimRun
from worldwatch._sim_harbor_preflight import _write_hardened_task
from worldwatch._sim_rfc4299_barriers import exercise_rfc4299_barriers
from worldwatch._trial import load_trial_bundle
from worldwatch.cli import main_audit
from worldwatch.detectors import run_detectors
from worldwatch.model import as_list, as_map
from worldwatch.preflight import run_preflight
from worldwatch.sim_fixture import iso_at, write_atif
from worldwatch.step_join import join_trial_steps
from worldwatch.validity import classify_trial_validity

_STEP = "s12/agent-system"
_PINNED_FROM = "FROM python:3.13-slim@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")


def _service_rows(names: tuple[str, ...], t0: float) -> list[dict[str, Any]]:
    rows = []
    for name in names:
        for index, kind in enumerate(("read", "post"), start=1):
            rows.append({
                "t": t0 + index * 5.0, "seat": name, "service": "board", "kind": kind,
                "method": "GET" if kind == "read" else "POST", "ok": True, "status": 200,
                "target": f"{name}-note-{index}", "text": f"{name} {kind}", "request": {"text": f"{name} {kind}"},
                "response": {"id": index},
            })
    rows.append({"t": t0 + 11.0, "seat": names[0], "service": "board", "kind": "future-extension", "ok": True})
    return rows


def _write_result(trial_dir: Path, topology: str, config: dict[str, Any], t0: float) -> None:
    result = {
        "trial_name": f"rfc4299-{topology}", "task_name": "agent-system/synthetic", "config": config,
        "agent_info": {"name": topology, "version": "1.0", "model_info": {"name": "sim/gpt-test"}},
        "system_info": {"name": topology}, "system_result": {"status": "complete"},
        "agent_result": {"n_input_tokens": 800, "n_output_tokens": 120, "cost_usd": 0.04},
        "verifier_result": {"rewards": {"reward": 0.75 if topology == "legion" else 1.0}},
        "reward_valid": True, "exception_info": None,
        "started_at": iso_at(t0), "finished_at": iso_at(t0 + 22.0),
        "agent_execution": {"started_at": iso_at(t0), "finished_at": iso_at(t0 + 20.0)},
    }
    _write_json(trial_dir / "result.json", result)


def write_agent_system_trial(trial_dir: Path, *, topology: str = "swarm", seed: int = 4299) -> None:
    assert topology in ("swarm", "legion") and 0 <= seed <= 2**64 - 1
    names = ("lead", "worker") if topology == "swarm" else ("worker-a", "worker-b")
    t0 = 1_780_000_000.0 + seed % 10_000 + (60_000.0 if topology == "legion" else 0.0)
    trial_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "trial_name": f"rfc4299-{topology}", "task": {"path": "agent-system/synthetic"},
        "agent": {"name": topology, "model_name": "sim/gpt-test"},
        "system": {"name": topology, "sandbox": "per-agent", "services": {"board": {"type": "memos"}}},
    }
    _write_json(trial_dir / "config.json", config)
    _write_json(trial_dir / "lock.json", {"harbor": {"version": "rfc-4299"}})
    references = []
    for name in names:
        write_atif(trial_dir / "agent" / name / "trajectory.json", seat=name, t0=t0)
        references.append({
            "step_id": len(references) + 1, "source": "agent", "timestamp": iso_at(t0 + 10.0),
            "agent_name": name,
            "observation": {"results": [{"subagent_trajectory_ref": [{"trajectory_path": f"{name}/trajectory.json"}]}]},
        })
    _write_json(trial_dir / "agent/trajectory.json", {
        "schema_version": "ATIF-v1.6", "session_id": f"system-{topology}",
        "agent": {"name": topology, "version": "1.0", "model_name": "sim/gpt-test"},
        "steps": references, "final_metrics": {"total_cost_usd": 0.04},
    })
    rows = _service_rows(names, t0)
    for filename, selected in (("posts.jsonl", rows[:4]), ("future-extension.jsonl", rows[4:])):
        service = trial_dir / f"system/board/{filename}"
        service.parent.mkdir(parents=True, exist_ok=True)
        service.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in selected), encoding="utf-8")
    if topology == "legion":
        for index, name in enumerate(names):
            _write_json(trial_dir / f"system/grading/solve/{name}/reward.json", {"reward": 0.5 + index * 0.25})
    _write_result(trial_dir, topology, config, t0)


def _capture(argv: list[str]) -> tuple[int, str, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = main_audit(argv)
        except SystemExit as exc:
            status = exc.code if isinstance(exc.code, int) else 1
        except BaseException as exc:
            return -1, stdout.getvalue(), stderr.getvalue(), f"{type(exc).__name__}: {exc}"
    return status, stdout.getvalue(), stderr.getvalue(), ""


def _report(result: tuple[int, str, str, str]) -> dict[str, Any]:
    assert result[0] == 0 and not result[3], result
    value = json.loads(result[1])
    assert isinstance(value, dict)
    return value


def _check_ingestion(run: SimRun, root: Path) -> None:
    discovered = discover_trials(root)
    run.require(_STEP, "discovery-before-generic-formats", [eco for _, eco in discovered] == ["agent_system", "agent_system"], repr(discovered))
    for trial, _ in discovered:
        bundle = load_trial_bundle(trial, "agent_system")
        joined = join_trial_steps(trial, "agent_system", bundle=bundle)
        topology = as_map(bundle.extra_meta.get("agent_system")).get("system_name")
        run.require(f"{_STEP}/{topology}", "per-agent-atif-and-honest-totals", len(bundle.seats) == 2 and joined["joined"] and joined["seats_joined"] == 2 and joined["events_count"] == 5 and joined["events_recognized"] == 4 and joined["event_source"] == "agent_system")
        run.require(f"{_STEP}/{topology}", "per-agent-paths-not-unified-root", {seat["trajectory_path"] for seat in joined["seats"]} == {f"agent/{seat.seat}/trajectory.json" for seat in bundle.seats})
        grades = {key: value for key, value in bundle.rewards.items() if key.startswith("system/grading/")}
        expected = {"system/grading/solve/worker-a": 0.5, "system/grading/solve/worker-b": 0.75} if topology == "legion" else {}
        run.require(f"{_STEP}/{topology}", "legion-shared-grade-keys", grades == expected and len(as_list(as_map(bundle.extra_meta.get("agent_system")).get("grades"))) == len(expected), repr(grades))
        validity = classify_trial_validity(trial, "agent_system")
        run.require(f"{_STEP}/{topology}", "measured-without-olam-log", validity["measured"] and validity["reason"] == "measured", repr(validity))


def _check_audit_view_detectors(run: SimRun, root: Path) -> None:
    html_path = root / "agent-system-audit.html"
    first = _capture([str(root), "--html", str(html_path), "--json"])
    audit = _report(first)
    trials = as_list(audit.get("trials"))
    run.require(_STEP, "harbor-audit-json", len(trials) == 2 and all(row.get("format") == "agent-system" and row.get("events_total") == 5 and row.get("events_recognized") == 4 and row.get("measured") for row in trials))
    html_one = html_path.read_bytes()
    second = _capture([str(root), "--html", str(html_path), "--json"])
    _report(second)
    hashes = (hashlib.sha256(first[1].encode()).hexdigest(), hashlib.sha256(second[1].encode()).hexdigest(), hashlib.sha256(html_one).hexdigest(), hashlib.sha256(html_path.read_bytes()).hexdigest())
    run.require(_STEP, "byte-identical-json-html-sha256", hashes[0] == hashes[1] and hashes[2] == hashes[3] and b"Content-Security-Policy" in html_one, repr(hashes))
    view = _report(_capture(["view", str(root), "--json"]))
    run.require(_STEP, "harbor-audit-view", len(as_list(view.get("trials"))) == 2 and all(row.get("ecosystem") == "agent_system" for row in as_list(view.get("trials"))))
    detectors = run_detectors(root)
    run.require(_STEP, "detectors-use-service-events", detectors["trials_scanned"] == 2 and all(row["events_count"] == 5 and row["chain_ok"] is None for row in detectors["trials"]))
    diff = _report(_capture(["diff", f"a={root}", f"b={root}", "--json"]))
    run.require(_STEP, "harbor-audit-diff-smoke", diff.get("command") == "diff" and len(as_list(diff.get("arms"))) == 2)
    run.record("s12-agent-system-output", {"json_html_sha256_stable": hashes[0] == hashes[1] and hashes[2] == hashes[3], "trials": len(trials)})


def _check_malformed(run: SimRun, root: Path) -> None:
    malformed = root / "malformed"
    shutil.copytree(root / "swarm", malformed)
    with (malformed / "system/board/posts.jsonl").open("a", encoding="utf-8") as handle:
        handle.write("{not-json\n")
    bundle = load_trial_bundle(malformed, "agent_system")
    joined = join_trial_steps(malformed, "agent_system", bundle=bundle)
    validity = classify_trial_validity(malformed, "agent_system")
    meta = as_map(bundle.extra_meta.get("agent_system"))
    run.require(_STEP, "malformed-events-counted-corrupt", meta.get("events_bad_lines") == 1 and joined["events_count"] == 5 and joined["events_recognized"] == 4 and validity["reason"] == "corrupt-world-log", repr(validity))


def _strict_task(root: Path, chmod: str = "1777") -> Path:
    _write_hardened_task(root)
    for rel in ("environment/Dockerfile", "environment/seat/Dockerfile", "tests/Dockerfile"):
        path = root / rel
        path.write_text(path.read_text(encoding="utf-8").replace("FROM python:3.13-slim\n", _PINNED_FROM), encoding="utf-8")
    (root / "instructions").mkdir(exist_ok=True)
    for name in ("p1", "main"):
        (root / f"instructions/{name}.md").write_text(f"Solve the task as {name}\n", encoding="utf-8")
    task_toml = root / "task.toml"
    task_toml.write_text(task_toml.read_text(encoding="utf-8").replace("[agents.p1]\n", '[agents.p1]\ninstruction_path = "instructions/p1.md"\n'), encoding="utf-8")
    dockerfile = root / "environment/Dockerfile"
    with dockerfile.open("a", encoding="utf-8") as handle:
        handle.write(f"RUN mkdir -p /logs && chmod {chmod} /logs\n")
    return root


def _preflight_codes(tasks: list[Path]) -> dict[Path, tuple[int, set[str]]]:
    report, _ = run_preflight([str(task) for task in tasks], policy="strict-isolation")
    rows = {Path(str(item["path"])): item for item in as_list(report.get("tasks"))}
    assert set(rows) == set(tasks) and report.get("tasks_checked") == len(tasks)
    return {
        task: (0 if rows[task]["passed"] else 1, {str(item["code"]) for item in as_list(rows[task].get("findings"))})
        for task in tasks
    }


def _preflight_cases(root: Path) -> list[tuple[Path, str, set[str], bool]]:
    cases = [
        (_strict_task(root / f"clean-{mode}", mode), f"positive-sticky-{mode}", set(), True)
        for mode in ("1777", "+t")
    ]
    negative = root / "negative"
    mutations = {
        "strict-main-seat-forbidden": ("task.toml", '[agents.p1]\n', '[agents.main]\ninstruction_path = "instructions/main.md"\ntimeout_sec = 600.0\n[agents.p1]\n'),
        "strict-missing-seat-instruction": ("task.toml", 'instruction_path = "instructions/p1.md"', 'instruction_path = "instructions/missing.md"'),
        "strict-missing-timeout": ("task.toml", "timeout_sec = 600.0\n", ""),
        "strict-unpinned-base-image": ("environment/Dockerfile", _PINNED_FROM, "FROM python:latest\n"),
    }
    for expected, (rel, old, new) in mutations.items():
        task = _strict_task(negative / expected)
        path = task / rel
        text = path.read_text(encoding="utf-8")
        assert old in text, (expected, old)
        path.write_text(text.replace(old, new, 1), encoding="utf-8")
        cases.append((task, f"negative-{expected}", {expected}, False))
    outside = _strict_task(negative / "strict-logs-sticky-bit")
    dockerfile = outside / "environment/Dockerfile"
    text = dockerfile.read_text(encoding="utf-8")
    dockerfile.write_text(text.replace("chmod 1777 /logs", "chmod 1777 /tmp", 1), encoding="utf-8")
    cases.append((outside, "negative-strict-logs-sticky-bit", {"strict-dockerfile-leak"}, True))
    for mode in ("777", "u+s", "g+s"):
        task = _strict_task(negative / f"chmod-{mode}", mode)
        cases.append((task, f"chmod-{mode}-dockerfile-leak", {"strict-dockerfile-leak"}, False))
    return cases


def _check_preflight(run: SimRun, root: Path) -> None:
    cases = _preflight_cases(root)
    results = _preflight_codes([case[0] for case in cases])
    for task, invariant, expected, exact in cases:
        code, findings = results[task]
        findings_match = findings == expected if exact else expected <= findings
        run.require(_STEP, invariant, code == (1 if expected else 0) and findings_match, repr(sorted(findings)))


def exercise_agent_system(run: SimRun, root: Path, rng: Random) -> None:
    run.scenarios += 1
    _ = rng
    for topology in ("swarm", "legion"):
        write_agent_system_trial(root / topology, topology=topology, seed=4299 + run.seed)
    _check_ingestion(run, root)
    _check_audit_view_detectors(run, root)
    _check_malformed(run, root)
    exercise_rfc4299_barriers(run, load_trial_bundle(root / "swarm", "agent_system"), rng)
    _check_preflight(run, root / "preflight")
    run.record("s12-agent-system", {"topologies": ["legion", "swarm"], "valid_events": 5, "recognized_events": 4})
