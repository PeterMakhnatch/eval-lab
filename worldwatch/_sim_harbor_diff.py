from __future__ import annotations

import base64
import hashlib
import json
import os
from html.parser import HTMLParser
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from worldwatch._render_github import (
    _md_cell,
    render_audit_github,
    render_compare_github,
    render_pace,
    render_pace_github,
)
from worldwatch._sim_cases import SimRun
from worldwatch._sim_cooper_audit import _write_cooper_trial
from worldwatch.compare import run_diff, run_pace
from worldwatch.model import InputError
from worldwatch.sim_fixture import encode_jsonl, write_bespoke_trial, write_olam_trial

_STEP = "s11/diff-and-pace"
_DELTAS = ("cost_per_success_delta_usd", "token_delta", "reward_per_usd_delta")
_HOSTILE = '|pipe\r\ncell\ud800\\$7 <mark>"&'


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _write_diff_trial(arm: Path, index: int, reward: float, cost: float | None, tokens: int) -> None:
    name = f"probe__shared__i{index:02d}"
    trial = arm / name
    write_olam_trial(trial, trial_name=name, seats=("p1",), reward=reward, cost_per_seat=cost or 0.0)
    config_path = trial / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["task"] = {"path": f"/sim/{name}", "name": name}
    _write_json(config_path, config)
    row: dict[str, Any] = {"status": 200, "total_tokens": tokens}
    if cost is not None:
        row["usd"] = cost
    (trial / "proxy-usage.jsonl").write_bytes(encode_jsonl([row]))


def _check_cost_edges(run: SimRun, root: Path, rng: Random) -> None:
    unit = rng.choice((0.125, 0.25, 0.5))
    lost = rng.randrange(2)
    arms = ("priced", "partial", "missing", "failed_a", "failed_b")
    for index in range(2):
        for n, arm in enumerate(arms, start=1):
            unpriced = arm == "missing" or (arm == "partial" and index == lost)
            reward = 0.0 if arm.startswith("failed") else 1.0
            _write_diff_trial(root / arm, index, reward, None if unpriced else n * unit, n * 100)
    report, code = run_diff([f"{arm}={root / arm}" for arm in arms], seed=run.seed)
    rows = {row["arm"]: row for row in report["arms"]}
    pairs = {(p["arm_a"], p["arm_b"]): p for p in report["pairs"]}
    priced = rows["priced"]
    run.require(
        _STEP, "priced-control-measured", code == 0 and priced["cost_per_success_usd"] == unit
        and all(row["measured"] == 2 for row in rows.values()),
    )
    failed = pairs["failed_a", "failed_b"]
    run.require(
        _STEP, "zero-success-has-no-cost-per-success",
        all(rows[name]["binary_pass_rate"] == 0 and rows[name]["cost_per_success_usd"] is None
            for name in ("failed_a", "failed_b"))
        and failed["cost_per_success_delta_usd"] is None and failed["reward_per_usd_delta"] == 0
        and failed["cost_delta_usd"] == -unit and failed["token_delta"] == -100,
        repr(tuple(failed[key] for key in _DELTAS)),
    )
    for n, name in enumerate(("partial", "missing"), start=1):
        row, pair = rows[name], pairs["priced", name]
        cost_values = {key: row[key] for key in ("cost_per_success_usd", "reward_per_usd")}
        deltas = {key: pair[key] for key in (
            "cost_per_success_delta_usd", "reward_per_usd_delta", "cost_delta_usd", "total_cost_delta_usd",
        )}
        run.require(
            _STEP, f"{name}-cost-preserves-outcomes",
            row["binary_pass_rate"] == 1 and pair["n_paired"] == 2 and pair["token_delta"] == -100 * n,
        )
        run.require(
            _STEP, f"{name}-cost-no-forged-efficiency",
            all(v is None for v in cost_values.values()) and all(v is None for v in deltas.values()),
            f"priced_trials={2 - n}/2; expected null; arm={cost_values}; pair={deltas}",
        )
    run.record("diff_cost_fault", [unit, lost])


def _check_diff_symmetry(run: SimRun, targets: list[str], left: Path, pair: dict[str, Any]) -> None:
    swapped, swap_code = run_diff(targets[::-1], seed=run.seed)
    same, self_code = run_diff([f"first={left}", f"second={left}"], seed=run.seed)
    reverse, identity = swapped["pairs"][0], same["pairs"][0]
    a, b, c = (tuple(p[key] for key in _DELTAS) for p in (pair, reverse, identity))
    run.require(
        _STEP, "arm-swap-negates-deltas",
        swap_code == 0 and reverse["n_paired"] == 2 and reverse["arm_a"] == pair["arm_b"]
        and all(x is not None and x != 0 and y == -x for x, y in zip(a, b, strict=True)),
        f"{_DELTAS}: forward={a}, reverse={b}",
    )
    run.require(
        _STEP, "self-diff-zero-deltas",
        self_code == 0 and identity["n_paired"] == 2 and c == (0, 0, 0), f"{_DELTAS}: self={c}",
    )


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.cells: list[str] = []
        self.policies: list[str] = []
        self.scripts: list[str] = []
        self.external_script = False
        self.in_cell = self.in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "meta" and (values.get("http-equiv") or "").lower() == "content-security-policy":
            self.policies.append(values.get("content") or "")
        elif tag == "td":
            self.in_cell = True
            self.cells.append("")
        elif tag == "script" and values.get("type") != "application/json":
            self.in_script = True
            self.external_script |= "src" in values
            self.scripts.append("")

    def handle_data(self, data: str) -> None:
        if self.in_cell:
            self.cells[-1] += data
        if self.in_script:
            self.scripts[-1] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "td":
            self.in_cell = False
        elif tag == "script":
            self.in_script = False


def _check_rendered(run: SimRun, command: str, prefix: str, markdown: str, html: str) -> None:
    run.require(
        _STEP, f"{command}-hostile-markdown-cell",
        f"{prefix}\\|pipe cell\ufffd$7 " in markdown and "\\$" not in markdown
        and "\r" not in markdown and "\ud800" not in markdown,
    )
    page = _Page()
    page.feed(html)
    page.close()
    cells = [" ".join(cell.split()) for cell in page.cells if cell.startswith(prefix + "|")]
    expected = f'{prefix}|pipe cell\ufffd$7 <mark>"&'
    run.require(
        _STEP, f"{command}-hostile-html-cell",
        any(cell.replace("\\$", "$") == expected for cell in cells) and "<mark>" not in html,
    )
    run.require(
        _STEP, f"{command}-html-no-literal-backslash-dollar",
        all("\\$" not in cell for cell in page.cells), f"first hostile cell={cells[:1]!r}",
    )
    sources = [
        directive.split() for policy in page.policies for directive in policy.split(";")
        if directive.strip().startswith("script-src ")
    ]
    hashes = [
        "'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode("ascii") + "'"
        for script in page.scripts
    ]
    run.require(
        _STEP, f"{command}-script-csp-hash-only",
        len(page.policies) == 1 and bool(hashes) and not page.external_script
        and sources == [["script-src", *hashes]], f"sources={sources}, expected={hashes}",
    )


def _check_html_symlink(run: SimRun, command: str, root: Path, targets: list[str]) -> None:
    sentinel = root.parent / f"{command}-outside"
    payload = b"outside-sentinel\n"
    sentinel.write_bytes(payload)
    link = root / "linked.html"
    link.symlink_to(sentinel)
    refused = False
    try:
        runner = run_diff if command == "diff" else run_pace
        runner(targets, html_path=link, seed=run.seed)
    except InputError as exc:
        refused = "symlink" in str(exc).lower()
    intact = sentinel.is_file() and sentinel.read_bytes() == payload
    run.require(
        _STEP, f"{command}-html-symlink-refused", refused and intact and link.is_symlink(),
        f"refused={refused}, sentinel_intact={intact}, link_intact={link.is_symlink()}",
    )


def _check_two_arm_diff(run: SimRun, root: Path) -> dict[str, Any]:
    left, right = root / "left", root / "right"
    for index, reward in ((1, 1.0), (2, 0.0)):
        _write_diff_trial(left, index, reward, 0.10, 100)
        _write_diff_trial(right, index, 1.0, 0.40, 200)
    html_path = root / "diff.html"
    label = "left" + _HOSTILE
    targets = [f"{label}={left}", f"right={right}"]
    report, code = run_diff(targets, html_path=html_path, seed=run.seed)
    arms = {arm["arm"]: arm for arm in report["arms"]}
    left_arm = arms[label]
    pair = report["pairs"][0]
    expected_left = (
        left_arm["cost_per_success_usd"] == 0.2 and left_arm["cost_per_reward_usd"] == 0.2
        and left_arm["reward_per_usd"] == 5.0 and left_arm["success_per_100_usd"] == 500.0
        and left_arm["tokens_per_success"] == 200.0
    )
    expected_pair = (
        pair["cost_ratio"] == 0.25 and pair["cost_per_success_delta_usd"] == -0.2
        and pair["cost_per_success_ratio"] == 0.5 and pair["reward_per_usd_delta"] == 2.5
        and pair["token_delta"] == -100.0
    )
    markdown = render_compare_github(report)
    html = html_path.read_text(encoding="utf-8")
    run.require(_STEP, "two-arm-diff", code == 0 and report["command"] == "diff" and report["triad"] is None and pair["n_paired"] == 2)
    run.require(_STEP, "per-usd-hand-values", expected_left and expected_pair, str({"left": left_arm, "pair": pair}))
    _check_diff_symmetry(run, targets, left, pair)
    _check_rendered(run, "diff", "left", markdown, html)
    _check_html_symlink(run, "diff", root, targets)
    run.require(_STEP, "diff-html", "Harbor Diff" in html and "$/Success" in html and "frame-ancestors" not in html)
    cell = _md_cell("a|b\r\nc\ud800\\$1")
    run.require(_STEP, "markdown-cell-sanitized", cell == "a\\|b c\ufffd$1")
    return {"cost_ratio": pair["cost_ratio"], "token_delta": pair["token_delta"]}


def _retitle_cooper(trial: Path, mode: str, hash7: str) -> None:
    slug = f"repo/django__django-1042-{mode}-{hash7}"
    result_path = trial / "result.json"
    config_path = trial / "config.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    config = json.loads(config_path.read_text(encoding="utf-8"))
    result["task_name"] = slug
    result["trial_name"] = slug
    config["task"] = {"path": slug, "name": slug}
    config["trial_name"] = slug
    result["config"] = config
    _write_json(result_path, result)
    _write_json(config_path, config)


def _write_cooper_flat(root: Path, rng: Random) -> dict[str, Path]:
    trials = {}
    for mode, fixture_mode, hash7 in (("solo", "solo", "abcdefg"), ("silent", "silent", "b2c3d4e"), ("talk", "talk_clean", "c3d4e5f")):
        trial = _write_cooper_trial(root, fixture_mode, rng)
        _retitle_cooper(trial, mode, hash7)
        trials[mode] = trial
    return trials


def _check_cooper_pace(run: SimRun, root: Path, rng: Random) -> dict[str, Any]:
    trials = _write_cooper_flat(root / "flat", rng)
    split_report, split_code = run_diff([str(root / "flat")], seed=run.seed)
    labels = {arm["arm"] for arm in split_report["arms"]}
    roles = (split_report.get("triad") or {}).get("roles") or {}
    pairs_ok = all(pair["pairing_mode"] == "family_instance" and pair["n_paired"] == 1 for pair in split_report["pairs"])
    run.require(
        _STEP, "flat-cooper-mode-split",
        split_code == 0 and labels == {"solo", "silent", "talk"} and pairs_ok
        and roles == {"S1": "solo", "S0k": "silent", "Sk": "talk", "Sk_guard": None},
        str({"labels": labels, "roles": roles, "pairs": split_report["pairs"]}),
    )
    html_path = root / "pace.html"
    targets = [f"solo{_HOSTILE}={trials['solo']}", f"silent={trials['silent']}", f"talk={trials['talk']}"]
    pace_report, pace_code = run_pace(targets, html_path=html_path, seed=run.seed)
    html = html_path.read_text(encoding="utf-8")
    github = render_pace_github(pace_report)
    plain = render_pace(pace_report)
    run.require(_STEP, "three-arm-cooper-pace", pace_code == 0 and pace_report["command"] == "pace" and pace_report["triad"]["Sk"]["arm"] == "talk")
    run.require(_STEP, "pace-html", "Harbor PACE Analysis" in html and "frame-ancestors" not in html)
    run.require(_STEP, "pace-renderers", "Coordination Gain (Sk - S0k)" in github and "Headcount (S0k - S1)" in plain and "\\$" not in github + plain)
    _check_rendered(run, "pace", "solo", github, html)
    _check_html_symlink(run, "pace", root, targets)
    return {"split_arms": sorted(labels), "pairing": split_report["pairs"][0]["pairing_mode"]}


def _write_bespoke_arm(root: Path, label: str, suffix: str, reward: float) -> Path:
    arm = root / label
    trial = arm / f"{label}-i01"
    slots = ("agent-0",) if label == "solo" else ("agent-0", "agent-1")
    write_bespoke_trial(trial, trial_name=f"{label}-i01", slots=slots, facings=tuple(f"face-{idx}" for idx in range(len(slots))), reward=reward)
    task_path = f"/sim/demo-i01-{suffix}/task"
    config_path = trial / "config.json"
    result_path = trial / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    config = dict(result["config"])
    config["task"]["path"] = task_path
    result["config"] = config
    _write_json(config_path, config)
    _write_json(result_path, result)
    return arm


def _ordered_pace(root: Path, seed: int, reverse: bool) -> tuple[dict[str, Any], int, bytes, set[tuple[str, ...]]]:
    native_scan = os.scandir
    root = root.resolve()
    orders: set[tuple[str, ...]] = set()

    def scan(path: Any) -> Any:
        if path != root:
            return native_scan(path)
        with native_scan(path) as entries:
            rows = sorted(entries, key=lambda entry: entry.name, reverse=reverse)
        orders.add(tuple(entry.name for entry in rows))
        return iter(rows)

    destination = root.parent / "ordered-pace.html"
    with patch.object(os, "scandir", scan):
        report, code = run_pace([str(root)], split=True, seed=seed, html_path=destination)
    return report, code, destination.read_bytes(), orders


def _check_pace_order(run: SimRun, root: Path, labels: tuple[str, ...]) -> dict[str, Any]:
    first, code, html, forward = _ordered_pace(root, run.seed, False)
    second, other_code, other_html, backward = _ordered_pace(root, run.seed, True)
    order = tuple(sorted(labels))
    run.require(
        _STEP, f"pace-{len(labels)}-arms-reversed-directory-enumeration",
        forward == {order} and backward == {order[::-1]} and code == other_code == 0
        and json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
        and render_pace_github(first) == render_pace_github(second) and html == other_html,
        f"forward={sorted(forward)}, backward={sorted(backward)}, html_equal={html == other_html}",
    )
    return first


def _check_bespoke_guard(run: SimRun, root: Path) -> None:
    labels = ("solo", "silent", "talk", "guard")
    for label, suffix, reward in zip(labels, ("solo", "silent", "team", "guard"), (0.4, 0.5, 0.8, 0.9), strict=True):
        _write_bespoke_arm(root, label, suffix, reward)
        if label not in ("talk", "guard"):
            continue
        guard = label == "guard"
        report = _check_pace_order(run, root, labels if guard else labels[:3])
        triad = report["triad"]
        roles = {"S1": "solo", "S0k": "silent", "Sk": "talk", "Sk_guard": "guard" if guard else None}
        run.require(
            _STEP, "four-arm-bespoke-guard" if guard else "three-arm-bespoke-no-guard",
            triad["roles"] == roles and triad["guard_delta"] == (0.1 if guard else None)
            and (triad["Sk_guard"] is not None) == guard
            and triad["headcount_delta"] == 0.1 and triad["coordination_delta"] == 0.3
            and len(report["pairs"]) == (6 if guard else 3) and all(p["n_paired"] == 1 for p in report["pairs"]),
            f"roles={triad['roles']}, guard_delta={triad['guard_delta']}",
        )
    for names, paths, invariant, reason in (
        (("solo", "silent", "guard"), ("solo", "silent", "guard"), "incomplete-triad-rejected", "missing: Sk"),
        (("solo", "silent", "talk", "talk"), labels, "duplicate-explicit-pace-label-rejected", "label"),
    ):
        targets = [f"{name}={root / path}" for name, path in zip(names, paths, strict=True)]
        try:
            _, code = run_pace(targets, seed=run.seed)
        except InputError as exc:
            detail = str(exc).replace(str(root.resolve()), "<root>")
            run.require(_STEP, invariant, reason.lower() in detail.lower(), detail)
        else:
            run.require(_STEP, invariant, False, f"accepted {names} on {paths}; exit={code}")


def _check_audit_github(run: SimRun) -> None:
    report = {
        "verdict": "WARN", "counts": {"error": 0, "warn": 1, "note": 0},
        "arms": [{"arm": "a|b", "total_trials": 1, "measured": 1, "unmeasured": 0, "unmeasured_rate": 0.0, "mean_measured_reward": 1.0, "formats": {"olam": 1}}],
        "findings": [{"severity": "warn", "code": "cost", "arm": "a|b", "message": "cost \\$1\r\nnext"}],
        "detectors": {"detector_names": [], "summary": {}}, "trials": [],
    }
    markdown = render_audit_github(report)
    run.require(_STEP, "audit-github-safe", "a\\|b" in markdown and "cost $1 next" in markdown and "\\$" not in markdown)


def exercise_s11_diff_and_pace(run: SimRun, root: Path, rng: Random) -> None:
    run.scenarios += 1
    root.mkdir(parents=True, exist_ok=True)
    diff = _check_two_arm_diff(run, root / "two_arm")
    _check_cost_edges(run, root / "cost_edges", rng)
    cooper = _check_cooper_pace(run, root / "cooper", rng)
    _check_bespoke_guard(run, root / "bespoke")
    _check_audit_github(run)
    run.record("s11_diff_pace", {"diff": diff, "cooper": cooper})
