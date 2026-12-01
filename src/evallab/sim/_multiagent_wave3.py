from __future__ import annotations

import argparse
import json
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from evallab.evidence.seat_unified_bridge import analyze_unified_bridge, format_bridge_json
from evallab.seat_parser import register_parser
from evallab.sim.engine import Simulation
from worldwatch.sim_fixture import encode_jsonl, write_olam_trial


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _seat_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="evallab")
    register_parser(parser.add_subparsers(dest="cmd", required=True))
    return parser


def _invoke_seat(
    parser: argparse.ArgumentParser, argv: list[str], root: Path
) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    args = parser.parse_args(argv)
    with redirect_stdout(stdout), redirect_stderr(stderr):
        status = args.func(args, root)
    return int(status), stdout.getvalue(), stderr.getvalue()


def _clean_error(status: int, stdout: str, stderr: str) -> bool:
    return (
        status == 3
        and not stdout
        and len(stderr.splitlines()) == 1
        and "Traceback" not in stderr
    )


def _retarget_task(trial: Path, task_name: str, task_path: str) -> None:
    config_path = trial / "config.json"
    result_path = trial / "result.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    result = json.loads(result_path.read_text(encoding="utf-8"))
    config["task"] = {"name": task_name, "path": task_path}
    result["task_name"] = task_name
    result["config"] = config
    _write_json(config_path, config)
    _write_json(result_path, result)


def _write_compare_trial(
    arm: Path,
    index: int,
    reward: float,
    cost: float,
    tokens: int,
    *,
    stalled: bool = False,
    condition: str | None = None,
) -> Path:
    name = f"probe__{condition or 'shared'}__i{index:02d}"
    trial = arm / name
    write_olam_trial(
        trial,
        trial_name=name,
        seats=("p1",),
        reward=reward,
        cost_per_seat=cost,
        stalled_seat="p1" if stalled else None,
        duration_s=450.0 if stalled else 60.0,
    )
    _retarget_task(trial, name, f"/sim/{name}")
    (trial / "proxy-usage.jsonl").write_bytes(
        encode_jsonl([{"total_tokens": tokens, "usd": cost}])
    )
    return trial


def _write_wave3_task(task: Path) -> None:
    world = task / "environment" / "world"
    tests = task / "tests"
    world.mkdir(parents=True, exist_ok=True)
    tests.mkdir(parents=True, exist_ok=True)
    (world / "__init__.py").write_text("", encoding="utf-8")
    (world / "instance.json").write_text("{}\n", encoding="utf-8")
    (world / "helper.py").write_text("VALUE = 1.0\n", encoding="utf-8")
    (tests / "verify.py").write_text(
        "from helper import VALUE\n"
        "def score(rows, instance):\n"
        "    total = sum(float(row.get('request', {}).get('box', 0)) "
        "for row in rows if row.get('kind') == 'open' and row.get('ok'))\n"
        "    return {'reward': total * VALUE}\n",
        encoding="utf-8",
    )


def _open_event(epoch: float, box: int, text: str = "ok") -> dict[str, Any]:
    return {
        "t": epoch,
        "seat": "p1",
        "kind": "open",
        "method": "POST",
        "status": 200,
        "ok": True,
        "request": {"box": box},
        "response": {"box": box, "flag": True, "text": text},
    }


def _close_event(epoch: float) -> dict[str, Any]:
    return {
        "t": epoch,
        "seat": None,
        "kind": "admin.close",
        "method": "POST",
        "status": 200,
        "ok": True,
        "request": {},
        "response": {"closed": True},
    }


def _write_regrade_trial(
    job: Path, name: str, reward: float, events: list[dict[str, Any]] | None = None
) -> tuple[Path, list[dict[str, Any]]]:
    trial = job / name
    sealed = write_olam_trial(
        trial,
        trial_name=name,
        seats=("p1",),
        events=events,
        reward=reward,
        no_model=True,
    )
    _retarget_task(trial, "wave3_box", "wave3_box")
    return trial, sealed


def _write_regrade_job(root: Path, canary_secret: str) -> tuple[Path, Path]:
    job = root / "job"
    task = root / "tasks" / "wave3_box"
    _write_wave3_task(task)
    base = 1_770_000_000.0
    late_events = [_open_event(base, 1), _open_event(base + 1.0, 1), _close_event(base + 2.0)]
    match, sealed = _write_regrade_trial(job, "match_late", 2.0, late_events)
    collected = match / "artifacts" / "world" / "events.jsonl"
    collected.parent.mkdir(parents=True, exist_ok=True)
    collected.write_bytes(encode_jsonl(sealed[:1]))
    _write_regrade_trial(job, "mismatch", 0.5)
    tampered, _ = _write_regrade_trial(job, "tampered", 1.0)
    tampered_log = tampered / "verifier" / "events.jsonl"
    rows = [json.loads(line) for line in tampered_log.read_text(encoding="utf-8").splitlines()]
    rows[0]["response"]["flag"] = False
    tampered_log.write_bytes(encode_jsonl(rows))
    corrupt, _ = _write_regrade_trial(job, "corrupt_symlink", 1.0)
    verifier = corrupt / "verifier"
    (verifier / "events.jsonl").unlink()
    verifier.rmdir()
    outside = root / "outside" / "verifier"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "events.jsonl").write_text(f"{{corrupt {canary_secret}\n", encoding="utf-8")
    verifier.symlink_to(outside, target_is_directory=True)
    return job, task


def _check_regrade_report(sim: Simulation, report: dict[str, Any]) -> None:
    sim.require(report["trials"] == 4, "wave3_regrade_four_trials")
    sim.require(
        report["counts"] == {"corrupt-log": 1, "match": 2, "mismatch": 1},
        "wave3_regrade_status_counts",
    )
    sim.require(report["trials_with_late_actions"] == 1, "wave3_regrade_late_count")
    sim.require(
        report["chain_checked"] == 4 and report["chain_failures"] == 2,
        "wave3_regrade_chain_counts",
    )
    rows = {row["trial"]: row for row in report["rows"]}
    sim.require(len(rows["match_late"]["late_actions"]) == 1, "wave3_regrade_late_action")
    sim.require(rows["mismatch"]["differences"] != {}, "wave3_regrade_mismatch_delta")
    sim.require(
        rows["tampered"]["chain_ok"] is False and rows["tampered"]["chain_problem"],
        "wave3_regrade_tamper_detected",
    )
    sim.require(
        rows["corrupt_symlink"]["status"] == "corrupt-log"
        and "symlink" in rows["corrupt_symlink"]["reason"],
        "wave3_regrade_symlink_escape_rejected",
    )


def check_direct_regrade_invariants(sim: Simulation, root: Path, canary_secret: str) -> None:
    from muster.regrade import run_regrade

    sim.begin("direct_regrade")
    job, task = _write_regrade_job(root, canary_secret)
    original_run = subprocess.run
    muster_calls: list[str] = []

    def reject_muster(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        tokens = [cmd] if isinstance(cmd, str) else list(cmd)
        if any("muster" in str(token) for token in tokens):
            muster_calls.append(str(cmd))
            raise AssertionError("subprocess muster is forbidden")
        return original_run(cmd, *args, **kwargs)

    with patch("subprocess.run", new=reject_muster):
        first = run_regrade(job, task_root=task.parent)
        second = run_regrade(job, task_root=task.parent)
        bridge = analyze_unified_bridge(job, task_root=task.parent)
    sim.require(not muster_calls, "wave3_zero_subprocess_muster")
    sim.require(first == second, "wave3_regrade_deterministic")
    _check_regrade_report(sim, first)
    summary = bridge.muster_regrade
    sim.require(summary.available, "wave3_bridge_regrade_available")
    sim.require(
        summary.trials == first["trials"]
        and summary.counts == first["counts"]
        and summary.trials_with_late_actions == first["trials_with_late_actions"]
        and summary.chain_checked == first["chain_checked"]
        and summary.chain_failures == first["chain_failures"],
        "wave3_bridge_regrade_summary_parity",
    )
    direct_rows = {row["trial"]: row for row in first["rows"]}
    joined = {row.trial_name: row.muster_regrade for row in bridge.trials}
    sim.require(set(joined) == set(direct_rows), "wave3_bridge_regrade_row_coverage")
    for name, row in direct_rows.items():
        info = joined.get(name) or {}
        sim.require(info.get("status") == row["status"], f"wave3_bridge_status_{name}")
        sim.require(
            info.get("late_actions_count") == len(row["late_actions"]),
            f"wave3_bridge_late_parity_{name}",
        )
    bridge_json = format_bridge_json(bridge)
    direct_json = json.dumps(first, sort_keys=True)
    sim.require(canary_secret not in direct_json + bridge_json, "wave3_regrade_canary_absent")
    sim.require(
        "helper" not in sys.modules
        and not any(name.startswith("helper.") for name in sys.modules),
        "wave3_regrade_helper_module_absent",
    )


def _check_diff_formats(
    sim: Simulation, parser: argparse.ArgumentParser, root: Path, left: Path, right: Path
) -> None:
    targets = [f"left={left}", f"right={right}"]
    base = ["seat", "diff", *targets, "--seed", "0"]
    status, output, error = _invoke_seat(parser, [*base, "--json"], root)
    repeat = _invoke_seat(parser, [*base, "--json"], root)
    report = json.loads(output)
    sim.require(status == 0 and not error, "wave3_diff_json_exit")
    sim.require(report["seed"] == 0 and report["command"] == "diff", "wave3_diff_seed_zero")
    sim.require(report["pairs"][0]["n_paired"] == 2, "wave3_diff_paired_trials")
    sim.require((status, output, error) == repeat, "wave3_diff_json_deterministic")
    gh_status, github, gh_error = _invoke_seat(parser, [*base, "--github"], root)
    sim.require(
        gh_status == 0 and not gh_error and "## Harbor Diff" in github,
        "wave3_diff_github_render",
    )
    html_path = root / "diff.html"
    html_status, _, html_error = _invoke_seat(
        parser, [*base, "--json", "--html", str(html_path)], root
    )
    html = html_path.read_text(encoding="utf-8") if html_path.is_file() else ""
    sim.require(
        html_status == 0 and not html_error and "Harbor Diff" in html,
        "wave3_diff_html_written",
    )


def check_seat_diff_cli_invariants(sim: Simulation, root: Path) -> None:
    sim.begin("seat_diff_cli")
    paired = root / "paired"
    left, right = paired / "left", paired / "right"
    for index, reward in ((1, 1.0), (2, 0.0)):
        _write_compare_trial(left, index, reward, 0.10, 100)
        _write_compare_trial(right, index, 1.0, 0.40, 200)
    parser = _seat_parser()
    _check_diff_formats(sim, parser, root, left, right)
    flat = root / "flat"
    for index, reward in ((1, 1.0), (2, 0.0)):
        _write_compare_trial(flat, index, reward, 0.10, 100, condition="left")
        _write_compare_trial(flat, index, 1.0, 0.40, 200, condition="right")
    auto_status, auto_output, auto_error = _invoke_seat(
        parser, ["seat", "diff", str(flat), "--seed", "0", "--json"], root
    )
    auto = json.loads(auto_output)
    sim.require(
        auto_status == 0 and not auto_error and {arm["arm"] for arm in auto["arms"]} == {"left", "right"},
        "wave3_diff_single_dir_auto_split",
    )
    clean, bad = root / "attr_clean", root / "attr_bad"
    for index in range(1, 9):
        _write_compare_trial(clean, index, 0.5, 0.10, 100)
        _write_compare_trial(bad, index, 1.0, 0.10, 100, stalled=index <= 6)
    attr = _invoke_seat(
        parser,
        ["seat", "diff", f"clean={clean}", f"bad={bad}", "--seed", "0", "--json"],
        root,
    )
    attr_report = json.loads(attr[1])
    sim.require(
        attr[0] == 1
        and not attr[2]
        and attr_report["pairs"][0]["differential_attrition"] is True,
        "wave3_diff_differential_attrition_exit_one",
    )
    conflict = _invoke_seat(
        parser,
        ["seat", "diff", f"left={left}", f"right={right}", "--github", "--json"],
        root,
    )
    sim.require(_clean_error(*conflict), "wave3_diff_github_json_conflict_exit_three")
    missing = _invoke_seat(parser, ["seat", "diff", str(root / "missing"), "--json"], root)
    sim.require(_clean_error(*missing), "wave3_diff_input_error_exit_three")


def _write_pace_arms(root: Path) -> dict[str, Path]:
    definitions = (
        ("solo-x3", (1.0, 1.0, 0.0, 0.0, 0.0), 0.40, 100),
        ("indep-3", (1.0, 0.0, 0.0, 0.0, 0.0), 0.80, 300),
        ("team-3", (1.0, 1.0, 1.0, 1.0, 1.0), 0.75, 300),
        ("team-3-fenced", (1.0, 1.0, 1.0, 1.0, 1.0), 0.90, 360),
    )
    arms: dict[str, Path] = {}
    for label, rewards, cost, tokens in definitions:
        arm = root / label
        arms[label] = arm
        for index, reward in enumerate(rewards, start=1):
            _write_compare_trial(arm, index, reward, cost, tokens)
    return arms


def _check_pace_algebra(sim: Simulation, report: dict[str, Any]) -> None:
    triad = report["triad"]
    pace = triad["pace"]
    sim.require(
        triad["roles"]
        == {"S1": "solo-x3", "S0k": "indep-3", "Sk": "team-3", "Sk_guard": "team-3-fenced"},
        "wave3_pace_four_arm_roles",
    )
    sim.require(
        abs(triad["headcount_delta"] + 0.2) < 1e-9
        and abs(triad["coordination_delta"] - 0.8) < 1e-9
        and abs(triad["team_over_solo_delta"] - 0.6) < 1e-9
        and abs(triad["guard_delta"]) < 1e-9,
        "wave3_pace_algebraic_deltas",
    )
    sim.require(
        abs(triad["coordination_efficiency"] - 1.0) < 1e-9
        and abs(triad["coordination_share"] - 4.0 / 3.0) < 1e-6,
        "wave3_pace_coordination_ratios",
    )
    sim.require(
        pace["sk_vs_s1_cost_ratio"] == 0.75
        and pace["sk_vs_s1_token_ratio"] == 1.2
        and pace["sk_guard_vs_sk_cost_ratio"] == 1.2,
        "wave3_pace_priced_ratios",
    )


def check_seat_pace_cli_invariants(sim: Simulation, root: Path) -> None:
    sim.begin("seat_pace_cli")
    arms = _write_pace_arms(root)
    parser = _seat_parser()
    targets = [f"{label}={arms[label]}" for label in ("solo-x3", "indep-3", "team-3", "team-3-fenced")]
    base = ["seat", "pace", *targets, "--seed", "0"]
    html_path = root / "pace.html"
    status, output, error = _invoke_seat(
        parser, [*base, "--json", "--html", str(html_path)], root
    )
    repeat = _invoke_seat(parser, [*base, "--json", "--html", str(html_path)], root)
    report = json.loads(output)
    sim.require(status == 0 and not error and report["seed"] == 0, "wave3_pace_json_seed_zero")
    sim.require((status, output, error) == repeat, "wave3_pace_json_deterministic")
    _check_pace_algebra(sim, report)
    html = html_path.read_text(encoding="utf-8") if html_path.is_file() else ""
    sim.require("Harbor PACE Analysis" in html, "wave3_pace_html_written")
    gh_status, github, gh_error = _invoke_seat(parser, [*base, "--github"], root)
    sim.require(
        gh_status == 0 and not gh_error and "## Harbor PACE Analysis" in github,
        "wave3_pace_github_render",
    )
    incomplete_targets = [
        f"{label}={arms[label]}" for label in ("solo-x3", "team-3", "team-3-fenced")
    ]
    incomplete = _invoke_seat(
        parser, ["seat", "pace", *incomplete_targets, "--seed", "0", "--json"], root
    )
    sim.require(_clean_error(*incomplete), "wave3_pace_incomplete_triad_exit_three")
