from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from html.parser import HTMLParser
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from evallab.evidence.seat_unified_bridge import (
    analyze_unified_bridge,
    format_bridge_json,
    render_bridge_html,
)
from evallab.seat_parser import register_parser
from evallab.sim.engine import Simulation
from worldwatch.sim_fixture import encode_jsonl, write_olam_trial

_MARKUP = "</script><wave3-marker onerror=\"'\">"
_CANARY = "OUTSIDE_WAVE3_COMPARE_3f942e"


class _ReportHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.policies: list[str] = []
        self.scripts: list[tuple[str, list[str]]] = []
        self.in_script = False
        self.unsafe_markup = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag == "meta" and (attr.get("http-equiv") or "").lower() == "content-security-policy":
            self.policies.append(attr.get("content") or "")
        if tag == "script":
            self.scripts.append((attr.get("type") or "", []))
            self.in_script = True
        if tag == "wave3-marker" or any(k.startswith("on") for k in attr) or (tag == "script" and "src" in attr):
            self.unsafe_markup = True

    def handle_data(self, data: str) -> None:
        if self.in_script:
            self.scripts[-1][1].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.in_script = False


def _check_html(sim: Simulation, html: bytes, report: dict[str, Any], secret: str) -> None:
    doc = _ReportHTML()
    doc.feed(html.decode("utf-8"))
    doc.close()
    sim.require(not doc.unsafe_markup and secret.encode() not in html, "wave3_html_contained")
    sim.require(len(doc.policies) == 1 and len(doc.scripts) == 2, "wave3_html_policy_and_scripts")
    embedded = ["".join(parts) for kind, parts in doc.scripts if kind == "application/json"]
    scripts = ["".join(parts) for kind, parts in doc.scripts if not kind]
    sim.require(len(embedded) == len(scripts) == 1, "wave3_html_one_report_one_script")
    sim.require(json.loads(embedded[0]) == report, "wave3_html_report_round_trip")
    digest = base64.b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode("ascii")
    directives = [directive.split() for directive in doc.policies[0].split(";") if directive.strip()]
    sim.require([d for d in directives if d[0] == "script-src"] == [["script-src", f"'sha256-{digest}'"]]
                and ["default-src", "'none'"] in directives, "wave3_html_script_hash")
    sim.note(unsafe_inline_directives=[d[0] for d in directives if "'unsafe-inline'" in d])
    sim.require("'unsafe-inline'" not in doc.policies[0].lower(), "wave3_html_no_unsafe_inline")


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
    with (
        redirect_stdout(stdout), redirect_stderr(stderr),
        patch("subprocess.run", side_effect=AssertionError("nested CLI")) as guard,
    ):
        try:
            args = parser.parse_args(argv)
            status = args.func(args, root)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            status = exc.code
        guard.assert_not_called()
    return int(status), stdout.getvalue(), stderr.getvalue()


def _clean_error(status: int, stdout: str, stderr: str, expected: int = 3) -> bool:
    return (
        status == expected
        and not stdout
        and bool(stderr.strip())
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
    reward: float | None,
    cost: float,
    tokens: int,
    *,
    silence: int = 0,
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
        stalled_seat="p1" if silence else None,
        duration_s=silence + 5.0 if silence else 60.0,
    )
    _retarget_task(trial, name + _MARKUP, f"/sim/{name}")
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
    _retarget_task(match, "wave3_box" + _MARKUP, "wave3_box")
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
    broken, _ = _write_regrade_trial(job, "broken_symlink", 1.0)
    log = broken / "verifier" / "events.jsonl"
    log.unlink()
    log.symlink_to(outside / "absent.jsonl")
    for name, text in (("torn", "{"), ("nonfinite", '{"seq":1,"kind":"open","t":NaN}')):
        trial, _ = _write_regrade_trial(job, name, 1.0)
        (trial / "verifier" / "events.jsonl").write_text(text + "\n", encoding="utf-8")
    return job, task


def _check_regrade_report(sim: Simulation, report: dict[str, Any]) -> None:
    sim.require(report["trials"] == 7, "wave3_regrade_trial_count")
    sim.require(
        report["counts"] == {"corrupt-log": 4, "match": 2, "mismatch": 1},
        "wave3_regrade_status_counts",
    )
    sim.require(report["trials_with_late_actions"] == 1, "wave3_regrade_late_count")
    sim.require(
        report["chain_checked"] == 7 and report["chain_failures"] == 5,
        "wave3_regrade_chain_counts",
    )
    rows = {row["trial"]: row for row in report["rows"]}
    for name in ("broken_symlink", "torn", "nonfinite"):
        sim.require(rows[name]["chain_ok"] is False and rows[name]["status"] == "corrupt-log",
                    f"wave3_regrade_corrupt_{name}")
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
    stdout, stderr = StringIO(), StringIO()
    with (
        redirect_stdout(stdout), redirect_stderr(stderr),
        patch("subprocess.run", side_effect=AssertionError("nested CLI")) as guard,
    ):
        first = run_regrade(job, task_root=task.parent)
        second = run_regrade(job, task_root=task.parent)
        bridge = analyze_unified_bridge(job, task_root=task.parent)
        guard.assert_not_called()
    sim.require(not stdout.getvalue() and not stderr.getvalue(), "wave3_direct_regrade_silent")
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
    _check_regrade_cli(sim, root, job, task, first, canary_secret)
    if (sim.seed // 3) % 2:
        sim.require(any(_MARKUP in (row.task_name or "") for row in bridge.trials), "wave3_bridge_hostile_task")
        html = render_bridge_html(bridge, title=_MARKUP).encode()
        sim.require(html == render_bridge_html(bridge, title=_MARKUP).encode(), "wave3_bridge_html_repeat")
        _check_html(sim, html, {**json.loads(bridge_json), "title": _MARKUP}, canary_secret)


def _check_regrade_cli(
    sim: Simulation, root: Path, job: Path, task: Path, report: dict[str, Any], secret: str
) -> None:
    from muster.cli import main

    base = ["regrade", str(job), "--task-root", str(task.parent), "--json"]
    for argv, expected in ((base, 1), (["regrade", str(root / "missing")], 3)):
        out, err = StringIO(), StringIO()
        with (redirect_stdout(out), redirect_stderr(err),
              patch("subprocess.run", side_effect=AssertionError("nested CLI")) as guard):
            code = main(argv)
            guard.assert_not_called()
        sim.require(secret not in out.getvalue() + err.getvalue(), "wave3_muster_cli_canary")
        if expected == 1:
            sim.require(code == 1 and not err.getvalue() and json.loads(out.getvalue()) == report,
                        "wave3_muster_cli_report")
        else:
            sim.require(_clean_error(code, out.getvalue(), err.getvalue()), "wave3_muster_cli_missing")
    if (sim.seed // 3) % 2 == 0:
        parser = _seat_parser()
        match = ["seat", "regrade", str(job / "match_late"), "--task-root", str(task.parent), "--json"]
        valid = _invoke_seat(parser, match, root)
        missing = _invoke_seat(parser, ["seat", "regrade", str(root / "missing")], root)
        invalid = _invoke_seat(parser, [*match, "--invalid-option"], root)
        damaged = [_invoke_seat(parser, ["seat", "regrade", str(job / name), "--json"], root)
                   for name in ("torn", "nonfinite")]
        sim.note(regrade_status=valid[0], unknown_command="invalid choice: 'regrade'" in valid[2])
        sim.require(valid[0] == 0 and not valid[2] and json.loads(valid[1])["counts"] == {"match": 1},
                    "wave3_seat_regrade_registered")
        sim.require(all(_clean_error(*result) for result in damaged), "wave3_seat_regrade_corrupt_input")
        sim.require(_clean_error(*missing) and _clean_error(*invalid, expected=2), "wave3_seat_regrade_errors")


def _compare_errors(
    sim: Simulation, parser: argparse.ArgumentParser, root: Path, base: list[str], trial: Path
) -> None:
    prefix = base[:2]
    targets = base[2:]
    canary = root / "outside.json"
    canary.write_text(json.dumps({"task_name": _CANARY}), encoding="utf-8")
    html, payload = root / "rejected.html", root / "rejected.json"
    outputs = ["--html", str(html), "--out", str(payload), "--json"]
    link = trial / "verifier" / "probe.json"
    link.symlink_to(canary)
    for broken in (False, True):
        if broken:
            canary.unlink()
        result = _invoke_seat(parser, [*base, *outputs], root)
        sim.require(_clean_error(*result) and "symlink" in result[2] and _CANARY not in result[2],
                    f"wave3_{prefix[1]}_link_{broken}")
        sim.require(not html.exists() and not payload.exists(), "wave3_rejected_no_outputs")
    link.unlink()
    invalid = root / "malformed"
    invalid.mkdir()
    for text in ("{", "NaN"):
        (invalid / "config.json").write_text(text, encoding="utf-8")
        sim.require(_clean_error(*_invoke_seat(parser, [*prefix, str(invalid), *targets[1:]], root)),
                    "wave3_invalid_arm")
    for tail in ([str(root / "missing"), *targets[1:]], [*targets, targets[0]], [*targets, "--github", "--json"]):
        sim.require(_clean_error(*_invoke_seat(parser, [*prefix, *tail], root)), "wave3_invalid_targets_or_options")


def _compare_formats(
    sim: Simulation, parser: argparse.ArgumentParser, root: Path, base: list[str]
) -> dict[str, Any]:
    command = base[1]
    title = "Harbor Diff" if command == "diff" else "Harbor PACE Analysis"
    gh_status, github, gh_error = _invoke_seat(parser, [*base, "--github"], root)
    sim.require(gh_status == 0 and not gh_error and title in github and _CANARY not in github,
                f"wave3_{command}_github")
    dest = root / f"{command}.html"
    mode = (sim.seed // 3) % 3
    argv = [*base, "--seed", "0", "--json", *(["--html", str(dest)] if mode == 0 else [])]
    first = _invoke_seat(parser, argv, root)
    sim.require(first[0] == 0 and not first[2] and _CANARY not in first[1], f"wave3_{command}_json")
    report = json.loads(first[1])
    sim.require(report["seed"] == 0 and report["command"] == command
                and any(_MARKUP in a["arm"] for a in report["arms"]), "wave3_compare_hostile_label")
    html = dest.read_bytes() if mode == 0 else b""
    if mode == 0:
        dest.unlink()
    sim.require(first == _invoke_seat(parser, argv, root), f"wave3_{command}_json_repeat")
    if mode == 0:
        sim.require(dest.read_bytes() == html, f"wave3_{command}_html_repeat")
        _check_html(sim, html, report, _CANARY)
    if mode == 1:
        failure = _invoke_seat(parser, [*base, "--alpha", "nan"], root)
        sim.note(usage_status=failure[0], usage_stderr_lines=len(failure[2].splitlines()), stdout_empty=not failure[1])
        sim.require(_clean_error(*failure, expected=2) and "--alpha" in failure[2], "wave3_usage_single_line")
    return report


def check_seat_diff_cli_invariants(sim: Simulation, root: Path) -> None:
    sim.begin("seat_diff_cli")
    paired = root / "paired"
    left, right = paired / "left", paired / "right"
    for arm in (left, right):
        for index, reward in enumerate((1.0, 0.0, None, float("inf"), float("nan")), 1):
            _write_compare_trial(arm, index, reward, 0.10, 100)
        corrupt = _write_compare_trial(arm, 6, 1.0, 0.10, 100)
        (corrupt / "result.json").write_text("{", encoding="utf-8")
    parser = _seat_parser()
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
        silence = (449, 450, 451, 451, 451, 451, 451, 0)[index - 1]
        _write_compare_trial(bad, index, 1.0, 0.10, 100, silence=silence)
    attr = _invoke_seat(
        parser,
        ["seat", "diff", f"clean={clean}", f"bad={bad}", "--stall-seconds", "450", "--json"],
        root,
    )
    attr_report = json.loads(attr[1])
    sim.require(
        attr[0] == 1
        and not attr[2]
        and attr_report["pairs"][0]["differential_attrition"] is True
        and attr_report["pairs"][0]["attrition_table"] == [[0, 8], [6, 2]]
        and next(a for a in attr_report["arms"] if a["arm"] == "bad")["attrition_by_reason"] == {"stalled-seat": 6},
        "wave3_diff_differential_attrition_exit_one",
    )
    base = ["seat", "diff", f"left{_MARKUP}={left}", f"right={right}"]
    _compare_errors(sim, parser, root, base, left / "probe__shared__i01")
    disjoint = ["seat", "diff", str(left / "probe__shared__i01"), str(right / "probe__shared__i02"), "--json"]
    code, output, error = _invoke_seat(parser, disjoint, root)
    sim.require(code == 1 and not error, "wave3_disjoint_exit")
    unmatched = json.loads(output)["pairs"][0]
    sim.require(unmatched["n_paired"] == 0 and unmatched["mean_delta"] is None, "wave3_disjoint_not_zero")
    report = _compare_formats(sim, parser, root, base)
    pair = report["pairs"][0]
    sim.require(pair["n_paired"] == 2 and pair["mean_a"] == pair["mean_b"] == 0.5
                and pair["mean_delta"] == pair["total_cost_delta_usd"] == 0.0
                and pair["cost_ratio"] == pair["sign_flip_p"] == pair["mcnemar_p"] == 1.0, "wave3_identical_arms")
    for arm in report["arms"]:
        sim.require(arm["attrition_by_reason"] == {"invalid-reward": 3, "unreadable-result": 1}
                    and arm["measured"] == 2 and arm["valid_reward_trials"] == 2, "wave3_missing_not_zero")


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
        == {"S1": "solo-x3", "S0k": "indep-3", "Sk": "team-3" + _MARKUP, "Sk_guard": "team-3-fenced"},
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
    targets = [f"{label + _MARKUP if label == 'team-3' else label}={path}" for label, path in arms.items()]
    base = ["seat", "pace", *targets]
    _compare_errors(sim, parser, root, base, arms["team-3"] / "probe__shared__i01")
    incomplete_targets = [
        f"{label}={arms[label]}" for label in ("solo-x3", "team-3", "team-3-fenced")
    ]
    incomplete = _invoke_seat(
        parser, ["seat", "pace", *incomplete_targets, "--seed", "0", "--json"], root
    )
    sim.require(_clean_error(*incomplete), "wave3_pace_incomplete_triad_exit_three")
    _check_pace_algebra(sim, _compare_formats(sim, parser, root, base))
    team = arms["team-3"]
    unpriced = sorted(team.glob("*/proxy-usage.jsonl"))
    sim.require(len(unpriced) == 5, "wave3_unpriced_trials")
    count = (1, 5)[(sim.seed // 9) % 2]
    for path in unpriced[:count]:
        path.write_bytes(encode_jsonl([{"status": 200, "total_tokens": 300, "usd": None}]))
    status, output, error = _invoke_seat(parser, [*base, "--json"], root)
    sim.require(status == 0 and not error, "wave3_unpriced_exit")
    partial = json.loads(output)
    row = next(arm for arm in partial["arms"] if arm["arm"] == "team-3" + _MARKUP)
    pace = partial["triad"]["pace"]
    sim.require(row["measured"] == 5 and pace["sk_vs_s1_token_ratio"] == 1.2, "wave3_unpriced_measured")
    sim.require(row["mean_measured_cost_usd"] == (0.75 if count == 1 else None)
                and pace["sk_vs_s1_cost_ratio"] == (0.75 if count == 1 else None)
                and pace["sk_guard_vs_sk_cost_ratio"] == (1.2 if count == 1 else None), "wave3_unpriced_not_zero")
    sim.note(unpriced_trials=count, reported_total_usd=row["total_cost_usd"])
    sim.require(row["total_cost_usd"] is None, "wave3_unknown_cost_not_in_total")
