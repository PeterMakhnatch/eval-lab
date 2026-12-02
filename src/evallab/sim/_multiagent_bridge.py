from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from html.parser import HTMLParser
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from evallab.cli import run_cli
from evallab.evidence._bridge_helpers import _run_tidegauge_decompose
from evallab.evidence.seat_unified_bridge import (
    BRIDGE_SCHEMA,
    UnifiedBridgeReport,
    analyze_unified_bridge,
    format_bridge_json,
    render_bridge_html,
)
from evallab.sim.engine import Simulation
from evallab.sim.multiagent_gen import write_json
from worldwatch.model import InputError

type _Arms = tuple[Path, Path, Path]

_LITERAL = "</script> <bridge-probe> onerror= javascript: ' \" & \u2028\u2029 end"
_TITLE = f"Bridge {_LITERAL}"


@contextmanager
def _no_subprocess(sim: Simulation) -> Iterator[None]:
    with patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")) as run:
        try:
            yield
        finally:
            sim.require(run.call_count == 0, "bridge_zero_subprocess_calls")


class _BridgePage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.policy: list[str] = []
        self.blocks: dict[str, list[list[str]]] = {}
        self.capture: list[str] | None = None
        self.unsafe_markup = False
        self.external_link = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "meta" and (fields.get("http-equiv") or "").lower() == "content-security-policy":
            self.policy.append(fields.get("content") or "")
        for name, value in attrs:
            if name in ("src", "href") and value:
                url = value.strip().lower()
                self.external_link |= url.startswith(("http:", "https:", "//"))
                self.unsafe_markup |= url.startswith("javascript:")
            self.unsafe_markup |= name.startswith("on")
        self.unsafe_markup |= tag == "bridge-probe"
        kind = tag
        if fields.get("id") == "bridge-data":
            self.unsafe_markup |= tag != "script" or fields.get("type") != "application/json"
            kind = "data"
        if kind in ("script", "data", "title", "h1"):
            self.capture = []
            self.blocks.setdefault(kind, []).append(self.capture)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "title", "h1"):
            self.capture = None

    def handle_data(self, data: str) -> None:
        if self.capture is not None:
            self.capture.append(data)

    def only_text(self, sim: Simulation, kind: str) -> str:
        nodes = self.blocks.get(kind, [])
        sim.require(len(nodes) == 1, f"bridge_html_one_{kind}")
        return "".join(nodes[0])


def _reject_nonfinite(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _check_bridge_report_invariants(
    sim: Simulation,
    r1: UnifiedBridgeReport,
    j1: str,
    canary_secret: str,
) -> None:
    sim.require(r1.schema_version == BRIDGE_SCHEMA, "bridge_schema_version")
    sim.require(canary_secret not in j1, "bridge_symlink_isolation")
    parsed = json.loads(j1, parse_constant=_reject_nonfinite)
    sim.require(parsed.get("schema_version") == BRIDGE_SCHEMA, "bridge_json_roundtrip")
    sim.require(r1.n_trials == len(r1.trials) >= 1, "bridge_trials_nonempty")
    sim.require(r1.detectors.trials_scanned == r1.n_trials, "bridge_detectors_count_parity")
    sim.require(len(r1.detectors.detector_names) == 22, "bridge_22_detectors")
    sim.require(r1.validity.total_trials == r1.n_trials, "bridge_validity_count_parity")
    sim.require(
        r1.validity.measured + r1.validity.unmeasured == r1.validity.total_trials,
        "bridge_validity_partition",
    )
    sim.require(math.isfinite(r1.validity.unmeasured_rate), "bridge_validity_rate_finite")
    sim.require(r1.tidegauge_audit.available, "bridge_tidegauge_audit_available")
    if "olam_seats" in r1.ecosystems:
        sim.require(r1.muster_regrade.available, "bridge_olam_regrade_available")
    else:
        sim.require(not r1.muster_regrade.available, "bridge_bespoke_regrade_skipped")
    for tr in r1.trials:
        sim.require(bool(tr.trial_key and tr.trial_name), "bridge_trial_key_nonempty")
        sim.require(
            tr.validity_measured is not None and bool(tr.validity_reason),
            "bridge_trial_validity_joined",
        )
        sim.require(
            all(name in tr.detectors_counts for name in tr.detectors_triggered),
            "bridge_trial_detector_counts_consistent",
        )
    sim.require(len(r1.decompositions) == 1, "bridge_decompose_present")
    sim.require(r1.decompositions[0].tidegauge_decompose is not None, "bridge_tg_decomp_present")


def _check_bridge_html(sim: Simulation, html: str, report_json: str, canary_secret: str) -> None:
    page = _BridgePage()
    page.feed(html)
    page.close()
    sim.require(not page.external_link and not page.unsafe_markup, "bridge_html_inert_and_offline")
    sim.require(canary_secret not in html, "bridge_html_symlink_isolation")
    sim.require(page.only_text(sim, "title") == page.only_text(sim, "h1") == _TITLE, "bridge_html_title")
    payload = page.only_text(sim, "data")
    data = json.loads(payload, parse_constant=_reject_nonfinite)
    expected = json.loads(report_json, parse_constant=_reject_nonfinite)
    sim.require(data == {**expected, "title": _TITLE}, "bridge_html_complete_json_roundtrip")
    program = page.only_text(sim, "script")
    sim.require(bool(program.strip()), "bridge_html_program_present")
    digest = base64.b64encode(hashlib.sha256(program.encode()).digest()).decode("ascii")
    sim.require(len(page.policy) == 1, "bridge_html_one_csp")
    directives = [part.split() for part in page.policy[0].split(";") if part.strip()]
    sim.require(
        [d for d in directives if d[0] == "default-src"] == [["default-src", "'none'"]]
        and [d for d in directives if d[0].startswith("script-src")] == [["script-src", f"'sha256-{digest}'"]],
        "bridge_html_hash_only_script_policy",
    )


def _seat_cli(scratch: Path, *argv: str) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            status = run_cli(["seat", *argv], workspace=scratch)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            status = exc.code
    return status, out.getvalue(), err.getvalue()


def _check_cli_failure(
    sim: Simulation, scratch: Path, code: int, diagnostic: str, *argv: str
) -> None:
    dest = scratch / "failed-report.html"
    status, stdout, stderr = _seat_cli(scratch, *argv, "--json", "--html", str(dest))
    sim.require(status == code and not stdout, f"{argv[0]}_cli_error_status_{code}")
    sim.require(diagnostic in stderr and "Traceback" not in stderr, f"{argv[0]}_cli_clean_diagnostic")
    sim.require(not dest.exists(), f"{argv[0]}_cli_no_partial_html")


def _check_bridge_repeat(
    sim: Simulation, target: Path, arms: _Arms, scratch: Path, canary_secret: str
) -> UnifiedBridgeReport:
    solo, silent, team = arms
    report = analyze_unified_bridge(target, stall_seconds=120, decompositions=[("3-Arm", *arms)])
    expected = format_bridge_json(report)
    dest = scratch / "cli-bridge.html"
    status, stdout, stderr = _seat_cli(
        scratch, "bridge", str(target), "--json", "--html", str(dest), "--title", _TITLE,
        "--stall-seconds", "120", "--decompose", f"3-Arm={solo}", str(silent), str(team),
    )
    sim.require(status == 0 and not stderr, "bridge_cli_success")
    sim.require(stdout == expected + "\n", "bridge_json_byte_identical")
    html = render_bridge_html(report, title=_TITLE)
    sim.require(dest.read_bytes() == html.encode(), "bridge_html_byte_identical")
    _check_bridge_html(sim, html, expected, canary_secret)
    _check_bridge_report_invariants(sim, report, expected, canary_secret)
    return report


def _check_tidegauge_decompose_success(
    sim: Simulation,
    report: UnifiedBridgeReport,
    solo_dir: Path,
    silent_dir: Path,
    team_dir: Path,
) -> None:
    from tidegauge.commands import decompose

    parser = argparse.ArgumentParser(prog="tidegauge decompose")
    decompose.configure(parser)
    args = parser.parse_args([str(solo_dir), str(silent_dir), str(team_dir), "--json"])
    expected = decompose.build(decompose.load(args), args.metric, args.counting, args.level)
    actual, error = _run_tidegauge_decompose(solo_dir, silent_dir, team_dir)
    sim.require(error is None and actual == expected, "bridge_tg_decompose_build_parity")
    if actual is None:
        return
    sim.require(decompose.text(actual) == decompose.text(expected), "bridge_tg_decompose_text_parity")
    sim.require(
        report.decompositions[0].tidegauge_decompose == actual,
        "bridge_tg_decompose_report_parity",
    )
    output = StringIO()
    with redirect_stdout(output):
        status = decompose.run(args)
    sim.require(status == 0, "bridge_tg_decompose_cli_exit")
    cli_doc = json.loads(output.getvalue(), parse_constant=_reject_nonfinite)
    sim.require(cli_doc == actual, "bridge_tg_decompose_cli_parity")


def _check_input_errors(sim: Simulation, target: Path, arms: _Arms, unscored: Path, scratch: Path) -> None:
    solo, silent, _ = arms
    empty, missing = scratch / "empty-arm", scratch / "missing-arm"
    empty.mkdir()
    for arm, reason in (
        (missing, "not a directory"), (empty, "no Harbor trials"), (unscored, "no scored tasks"),
    ):
        if arm != unscored:
            try:
                analyze_unified_bridge(arm)
            except (ValueError, InputError) as exc:
                sim.require(reason in str(exc), f"bridge_{arm.name}_diagnostic")
            else:
                sim.require(False, f"bridge_{arm.name}_must_reject")
            _check_cli_failure(sim, scratch, 2, reason, "bridge", str(arm))
            audit_error = "target does not exist" if arm == missing else "no trials found"
            _check_cli_failure(sim, scratch, 3, audit_error, "audit", str(arm), "--fail-on", "none")
        try:
            analyze_unified_bridge(target, decompositions=[("invalid", solo, silent, arm)])
        except (ValueError, InputError) as exc:
            sim.require(reason in str(exc), f"bridge_decompose_{arm.name}_diagnostic")
        else:
            sim.require(False, f"bridge_decompose_{arm.name}_must_reject")
        _check_cli_failure(
            sim, scratch, 2, reason, "bridge", str(target), "--decompose", str(solo), str(silent), str(arm)
        )
    for arm in (missing, unscored):
        doc, error = _run_tidegauge_decompose(solo, silent, arm)
        sim.require(doc is None and bool(error and error.startswith("tidegauge.decompose: ")), "bridge_tg_arm_error")
    _check_cli_failure(sim, scratch, 2, "must be finite", "bridge", str(target), "--stall-seconds", "nan")
    _check_cli_failure(sim, scratch, 2, "invalid alpha", "audit", str(target), "--alpha", "1")


def _write_boundary_trials(root: Path, arms: _Arms) -> Path:
    unscored = root / "team" / "unscored"
    for index, trial in enumerate((*(arm / "trial" for arm in arms), unscored)):
        rewards = {
            "nan": math.nan, "inf": math.inf, "minus_inf": -math.inf,
            "bad": "0.5", "flag": False, "shape": [0.5],
        }
        if trial != unscored:
            rewards["reward"] = (index + 1) / 4
        costs = (0.125, math.nan) if trial != unscored else ("0.5", math.inf)
        write_json(trial / "result.json", {
            "trial_name": f"{trial.parent.name}-{trial.name} {_LITERAL}",
            "task_name": f"task {_LITERAL}",
            "verifier_result": {"rewards": rewards},
            "seat_results": [
                {"seat": f"p{n}", "agent_info": {"name": "synthetic-model"}, "agent_result": {"cost_usd": cost}}
                for n, cost in enumerate(costs)
            ],
        })
    return unscored


def _check_split(sim: Simulation, target: Path, labels: set[str]) -> UnifiedBridgeReport:
    normal = analyze_unified_bridge(target, include_regrade=False)
    split = analyze_unified_bridge(target, include_regrade=False, split_arms=True)
    sim.require(normal.tidegauge_split is None, "bridge_normal_split_absent")
    sim.require(
        normal.model_dump(exclude={"tidegauge_split"}) == split.model_dump(exclude={"tidegauge_split"}),
        "bridge_split_preserves_primary_report",
    )
    primary, sidecar = normal.tidegauge_audit, split.tidegauge_split
    sim.require(primary.available and primary.error is None and len(primary.arms) == 1, "bridge_primary_audit")
    sim.require(sidecar is not None and sidecar.available and sidecar.error is None, "bridge_split_audit")
    assert sidecar is not None
    sim.require(len(sidecar.arms) == len(labels) and {a["arm"] for a in sidecar.arms} == labels, "bridge_split_labels")
    for field in ("total_trials", "measured", "unmeasured"):
        sim.require(sum(a[field] for a in sidecar.arms) == primary.arms[0][field], f"bridge_split_{field}")
    sim.require(primary.arms[0]["total_trials"] == normal.n_trials, "bridge_primary_audit_trial_count")
    if len(labels) == 1:
        sim.require(sidecar == primary, "bridge_single_arm_split_parity")
    return normal


def _check_boundary_trials(sim: Simulation, scratch: Path, canary_secret: str) -> None:
    root = scratch / "bridge-arms"
    arms = root / "solo", root / "silent", root / "team"
    unscored = _write_boundary_trials(root, arms)
    baseline = _check_split(sim, root, {arm.name for arm in arms})
    sim.require(baseline.n_trials == 4, "bridge_boundary_fixture_discovery")
    _check_input_errors(sim, arms[0] / "trial", arms, unscored, scratch)
    canary = scratch / "outside-reward.json"
    write_json(canary, {"reward": 0.875, canary_secret: 0.5})
    verifier = unscored / "verifier"
    verifier.mkdir()
    (verifier / "reward.json").symlink_to(canary)
    (arms[0] / "config.json").symlink_to(scratch / "absent-config.json")
    _check_cli_failure(sim, scratch, 3, "symlink escapes target", "audit", str(unscored))
    _check_cli_failure(sim, scratch, 3, "broken or unsafe symlink", "audit", str(arms[0]))
    report = _check_bridge_repeat(sim, root, arms, scratch, canary_secret)
    sim.require(
        {row.trial_key for row in report.trials} == {row.trial_key for row in baseline.trials},
        "bridge_links_preserve_trial_population",
    )
    pair = report.decompositions[0]
    sim.require(canary_secret not in pair.model_dump_json(), "bridge_decompose_symlink_isolation")
    seat, tg = pair.seat_decompose, pair.tidegauge_decompose
    sim.require(seat["unscored_trials"]["team"] == 1, "bridge_decompose_unscored_excluded")
    assert tg is not None
    for name, delta in (("headcount", 0.25), ("coordination", 0.25), ("total", 0.5)):
        sim.require(seat["effects"][name]["difference"] == tg["effects"][name]["difference"] == delta,
                    f"bridge_decompose_effect_{name}")
    for trial in report.trials:
        path = Path(trial.trial_dir)
        sim.require(trial.trial_name == f"{path.parent.name}-{path.name} {_LITERAL}"
                    and trial.task_name == f"task {_LITERAL}", "bridge_literal_names_preserved")
        if path == unscored:
            sim.require(not trial.rewards and trial.reward is None and trial.known_cost_usd is None,
                        "bridge_missing_metrics_not_zero")
        else:
            reward = (arms.index(path.parent) + 1) / 4
            sim.require(trial.rewards == {"reward": reward} and trial.reward == reward, "bridge_finite_rewards_only")
            sim.require(trial.known_cost_usd == 0.125, "bridge_partial_known_cost")
        sim.require(trial.total_cost_usd is None and not trial.integrity["cost_complete"], "bridge_unknown_total")


def check_unified_bridge_invariants(
    sim: Simulation,
    tdir: Path,
    solo_dir: Path,
    silent_dir: Path,
    team_dir: Path,
    scratch: Path,
    canary_secret: str,
) -> None:
    sim.begin("unified_bridge", name=tdir.name)
    arms = solo_dir, silent_dir, team_dir
    with _no_subprocess(sim):
        report = _check_bridge_repeat(sim, tdir, arms, scratch, canary_secret)
        _check_tidegauge_decompose_success(sim, report, *arms)
        _check_boundary_trials(sim, scratch, canary_secret)


def check_direct_audit_invariants(sim: Simulation, target: Path) -> None:
    sim.begin("bridge_direct_worldwatch_audit")
    with _no_subprocess(sim):
        _check_split(sim, target, {target.name})


def check_seat_audit_cli_invariants(sim: Simulation, target: Path, scratch: Path) -> None:
    sim.begin("seat_audit_cli")
    html_path = scratch / "seat-audit.html"
    with _no_subprocess(sim):
        status, output, stderr = _seat_cli(
            scratch, "audit", str(target), "--json", "--html", str(html_path),
            "--fail-on", "none", "--stall-seconds", "120",
        )
        fail_status, fail_output, fail_err = _seat_cli(
            scratch, "audit", str(target), "--json", "--fail-on", "error", "--stall-seconds", "120",
        )
    sim.require(status == 0 and not stderr, "seat_audit_fail_on_none_exit")
    report = json.loads(output, parse_constant=_reject_nonfinite)
    sim.require(report.get("schema_version") == "harbor-audit/v1", "seat_audit_json_schema")
    sim.require(set(report.get("ecosystems") or {}) == {"cooperbench"}, "seat_audit_ecosystem")
    codes = {item.get("code") for item in report.get("findings") or []}
    sim.require("cooperbench-semantic-regression" in codes, "seat_audit_semantic_finding")
    html = html_path.read_text(encoding="utf-8")
    sim.require(
        "harbor-audit-data" in html and "Content-Security-Policy" in html,
        "seat_audit_html_written",
    )
    sim.require(fail_status == 1 and not fail_err, "seat_audit_fail_on_error_exit")
    sim.require(fail_output == output and report.get("worst") == "error", "seat_audit_fail_on_changes_only_exit")
