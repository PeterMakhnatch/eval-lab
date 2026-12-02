from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from campaign import cli
from campaign.sim_spend import Checks

MUTATIONS = {
    "economics-cli-halt-ignored": "economics-cli-sentinel-halt-status",
    "economics-cli-unpriced-cleared": "economics-cli-incomplete-evidence",
    "economics-cli-hostile-unescaped": "economics-cli-html-escaped",
}
_HOSTILE = '<script>not_a_script</script> <img data-probe="marker"> &'
_SCHEMA = "campaign-economics-report/v1"


@dataclass(frozen=True)
class _Call:
    code: int
    out: str
    err: str

    def report(self) -> dict[str, Any]:
        try:
            decoded = json.loads(self.out)
        except ValueError:
            return {}
        return decoded if isinstance(decoded, dict) else {}


def _call(source: Path, *extra: str, json_output: bool = True) -> _Call:
    out, err = io.StringIO(), io.StringIO()
    args = ["economics", str(source), *extra]
    if json_output:
        args.append("--json")
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(args)
        except SystemExit as error:
            code = error.code if isinstance(error.code, int) else -1
    return _Call(code, out.getvalue(), err.getvalue())


def _write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=True), encoding="utf-8")


def _fingerprint(path: Path) -> tuple[bytes, int, int, int]:
    stat = path.stat()
    return path.read_bytes(), stat.st_ino, stat.st_mode, stat.st_mtime_ns


def _snapshot(root: Path) -> dict[str, tuple[bytes, int, int, int]]:
    paths = list(islice(root.rglob("*"), 128))
    assert len(paths) < 128
    return {str(path.relative_to(root)): _fingerprint(path) for path in paths if path.is_file()}


def _cell(task: str, arm: str, arm_class: str, wave: int, cost: int | None,
          passes: int = 2) -> dict[str, Any]:
    return {"task_id": task, "arm_id": arm, "arm_class": arm_class, "wave": wave,
            "trials": 4, "passes": passes, "cost_usd": cost}


def _bundle(scale: int, team_cost: int | None, *, hostile: bool = False) -> dict[str, Any]:
    alpha, team = (_HOSTILE, "candidate " + _HOSTILE) if hostile else ("alpha", "team")
    records = [
        _cell(alpha, "solo", "solo", 1, 4 * scale),
        _cell("beta", "solo", "solo", 1, 4 * scale),
        _cell(alpha, team, "team", 2, team_cost),
        _cell("beta", team, "team", 2, 4 * scale if team_cost != 6 * scale else 6 * scale),
    ]
    return {"records": records, "human_costs": {alpha: 5 * scale, "beta": scale}}


def _check_report(run: Checks, result: _Call, status: int, verdict: str) -> dict[str, Any]:
    report = result.report()
    run.check(result.code == status and not result.err, "economics-cli-exact-status",
              f"expected {status}, got {result.code}: {result.err[:300]}")
    run.check(report.get("schema") == _SCHEMA, "economics-cli-report-schema", repr(report.keys()))
    run.check(report.get("solo_class") == "solo" and report.get("verdict") == verdict,
              "economics-cli-verdict", f"expected {verdict}, got {report.get('verdict')}")
    return report


def _check_numeric(run: Checks, report: dict[str, Any], scale: int, verdict: str) -> None:
    gain = verdict == "FRONTIER_GAIN"
    incomplete = verdict == "INCOMPLETE_EVIDENCE"
    first = scale if gain else 2 * scale
    counts = {"tasks": 2, "arms": 2, "records": 4, "unpriced_cells": int(incomplete),
              "infeasible_cells": 0, "missing_cells": 0}
    run.check(report.get("counts") == counts, "economics-cli-counts", repr(report.get("counts")))
    run.check(report.get("reasons") == (["unpriced-cells"] if incomplete else [])
              and report.get("incomplete_cost_coverage") is incomplete,
              "economics-cli-incomplete-evidence", repr(report.get("reasons")))
    expected = {"solved_tasks": 2, "mean_lm_cost_of_pass_usd": (first + 2 * scale) / 2,
                "mean_grounded_cost_of_pass_usd": (first + scale) / 2,
                "human_savings_usd": 5 * scale - first, "beats_human_tasks": 1}
    run.check(report.get("summary") == expected, "economics-cli-summary-economics", repr(report.get("summary")))
    rows = {row["task_id"]: row for row in report.get("frontier", [])}
    alpha, beta = rows.get("alpha", {}), rows.get("beta", {})
    run.check(alpha.get("lm_cost_of_pass_usd") == first and alpha.get("grounded_cost_of_pass_usd") == first
              and alpha.get("winner_arm_id") == ("team" if gain else "solo")
              and beta.get("lm_cost_of_pass_usd") == 2 * scale and beta.get("grounded_cost_of_pass_usd") == scale,
              "economics-cli-task-frontiers", repr(rows))
    cells = {(row["task_id"], row["arm_id"]): row for row in report.get("cells", [])}
    solo, team = cells.get(("alpha", "solo"), {}), cells.get(("alpha", "team"), {})
    candidate_cost = None if incomplete else 2 * scale if gain else 6 * scale if verdict == "NO_ECONOMIC_GAIN" else 4 * scale
    candidate_cop = None if candidate_cost is None else candidate_cost / 2
    run.check(solo.get("passes") == 2 and solo.get("trials") == 4 and solo.get("pass_rate") == 0.5
              and solo.get("mean_cost_usd") == scale and solo.get("cost_of_pass_usd") == 2 * scale
              and team.get("cost_usd") == candidate_cost and team.get("unpriced") is incomplete
              and team.get("cost_of_pass_usd") == candidate_cop,
              "economics-cli-cost-denominators", repr((solo, team)))
    waves = report.get("waves", [])
    run.check([(row["wave"], row["frontier_usd"], row["gain_usd"]) for row in waves]
              == [(1, [2 * scale, scale], [3 * scale, 0]), (2, [first, scale], [2 * scale - first, 0])],
              "economics-cli-wave-frontier", repr(waves))
    counters = {row["arm_class"]: row for row in report.get("counterfactuals", [])}
    run.check(counters.get("team", {}).get("penalty_usd") == [2 * scale - first, 0]
              and report.get("gain_classes") == (["team"] if gain else []),
              "economics-cli-class-counterfactual", repr(counters))


def _csp(run: Checks, document: str) -> None:
    match = re.search(r'<meta\b[^>]*http-equiv="Content-Security-Policy"[^>]*content="([^"]+)"', document)
    policy = html.unescape(match.group(1)) if match else ""
    directives = {part.strip().split()[0]: part.strip().split()[1:] for part in policy.split(";") if part.strip()}
    valid = directives.get("default-src") == ["'none'"] and "'unsafe-inline'" not in policy
    for tag in ("script", "style"):
        bodies = re.findall(rf"<{tag}>(.*?)</{tag}>", document, re.DOTALL)
        digest = base64.b64encode(hashlib.sha256(bodies[0].encode()).digest()).decode() if len(bodies) == 1 else ""
        valid &= bool(digest) and directives.get(f"{tag}-src") == [f"'sha256-{digest}'"]
        valid &= len(re.findall(rf"<{tag}(?:\s|>)", document)) == 1
    valid &= not re.search(r'<[^>]+\s(?:on\w+|style)\s*=', document, re.IGNORECASE)
    run.check(valid, "economics-cli-html-hashed-csp", policy)


def _check_html(run: Checks, path: Path, verdict: str, *, hostile: bool = False) -> None:
    document = path.read_text(encoding="utf-8") if path.is_file() else ""
    run.check(f'data-schema="{_SCHEMA}"' in document and f'data-verdict="{verdict}"' in document
              and 'id="frontier"' in document and 'id="waves"' in document,
              "economics-cli-html-evidence", f"html chars {len(document)}")
    _csp(run, document)
    if hostile:
        escaped = html.escape(_HOSTILE, quote=True)
        run.check(escaped in document and _HOSTILE not in document and "<img data-probe=" not in document
                  and '<script>not_a_script</script>' not in document,
                  "economics-cli-html-escaped", f"html chars {len(document)}")


def _verdicts(run: Checks, rng: Random, root: Path, scale: int) -> None:
    for verdict, cost, status in (("FRONTIER_GAIN", 2 * scale, 0), ("PARITY", 4 * scale, 0),
                                  ("NO_ECONOMIC_GAIN", 6 * scale, 1), ("INCOMPLETE_EVIDENCE", None, 1)):
        run.step = f"economics/verdict/{verdict}"
        bundle = _bundle(scale, cost)
        rng.shuffle(bundle["records"])
        source = root / f"{verdict}.json"
        _write(source, bundle)
        source.chmod(0o444)
        before = _fingerprint(source)
        result = _call(source)
        report = _check_report(run, result, status, verdict)
        _check_numeric(run, report, scale, verdict)
        run.check(report.get("sentinel") is None and report.get("reliability") is None,
                  "economics-cli-absent-optionals", verdict)
        run.check(_fingerprint(source) == before, "economics-cli-input-unchanged", source.name)
        shuffled = root / f"{verdict}-reordered.json"
        bundle["records"].reverse()
        _write(shuffled, bundle)
        repeated = _call(shuffled)
        run.check(result.out == repeated.out and result.code == repeated.code,
                  "economics-cli-report-deterministic", verdict)


def _edge_cells(run: Checks, root: Path, scale: int) -> None:
    run.step = "economics/missing-and-infeasible"
    source = root / "edge.json"
    bundle = _bundle(scale, 2 * scale)
    bundle["records"] = [
        _cell("alpha", "solo", "solo", 1, 4 * scale, passes=0),
        _cell("beta", "solo", "solo", 1, 4 * scale),
        _cell("alpha", "team", "team", 2, None),
    ]
    _write(source, bundle)
    result = _call(source)
    report = _check_report(run, result, 1, "INCOMPLETE_EVIDENCE")
    counts = report.get("counts", {})
    run.check((counts.get("missing_cells"), counts.get("infeasible_cells"), counts.get("unpriced_cells")) == (1, 1, 1),
              "economics-cli-incomplete-cell-types", repr(counts))
    alpha = next((row for row in report.get("frontier", []) if row.get("task_id") == "alpha"), {})
    run.check(alpha.get("winner_arm_id") is None and alpha.get("lm_cost_of_pass_usd") is None
              and alpha.get("grounded_cost_of_pass_usd") == 5 * scale
              and report.get("reasons") == ["missing-cells", "unpriced-cells"],
              "economics-cli-human-fallback", repr(alpha))
    unique_solo = _bundle(scale, 2 * scale)
    for row in unique_solo["records"]:
        if row["arm_class"] == "solo":
            row["arm_class"] = "local"
    _write(source, unique_solo)
    result = _call(source, "--solo-class", "local")
    report = result.report()
    run.check(result.code == 0 and report.get("solo_class") == "local" and report.get("verdict") == "FRONTIER_GAIN",
              "economics-cli-custom-solo-class", f"code {result.code}, verdict {report.get('verdict')}")


def _check_reliability(run: Checks, report: dict[str, Any]) -> None:
    reliability = report.get("reliability", {})
    expected = {"task_count": 2, "measured_count": 4, "pass_count": 3, "unmeasured_count": 2, "pass_rate": 0.75}
    run.check(all(reliability.get(key) == value for key, value in expected.items()),
              "economics-cli-reliability-denominators", repr(reliability))
    rows = [(row.get("k"), row.get("pass_at", {}).get("point"), row.get("pass_pow", {}).get("point"))
            for row in reliability.get("rows", [])]
    run.check(rows == [(1, 0.75, 0.75), (2, 1.0, 0.5)], "economics-cli-reliability-cohorts", repr(rows))
    variance = reliability.get("variance", {})
    run.check((variance.get("grand_mean"), variance.get("within_var"), variance.get("between_var"))
              == (0.75, 0.25, 0.0), "economics-cli-rerun-variance", repr(variance))


def _sentinel_bundle(scale: int) -> dict[str, Any]:
    bundle = _bundle(scale, 2 * scale)
    bundle["spans"] = [{"span_id": "span-1", "trial_id": "trial-1", "seat_id": "lead", "phase": "agent_turn",
                        "check_name": "turn", "start_ms": 0, "end_ms": 10, "attempt": 1,
                        "cost_usd": 4, "tokens": 20}]
    bundle["policy"] = {"max_check_ms": 100, "max_phase_ms": 100, "max_wall_gap_ms": 100,
                         "max_retries_per_check": 2, "max_seat_turn_skew": 5,
                         "max_campaign_usd": 4, "allow_unpriced_spend": False}
    bundle["attempt_matrix"] = {"alpha": [1, None, 0], "beta": [None, 1, 1]}
    return bundle


def _check_optional(run: Checks, root: Path, scale: int) -> None:
    run.step = "economics/sentinel-and-reliability"
    path, page = root / "optional.json", root / "optional.html"
    bundle = _sentinel_bundle(scale)
    for limit, sentinel_verdict, status in ((4, "continue", 0), (3, "halt_campaign", 1)):
        bundle["policy"]["max_campaign_usd"] = limit
        _write(path, bundle)
        result = _call(path, "--html", str(page))
        report = result.report()
        sentinel = report.get("sentinel", {})
        run.check(result.code == status and report.get("verdict") == "FRONTIER_GAIN"
                  and sentinel.get("verdict") == sentinel_verdict,
                  "economics-cli-sentinel-halt-status", f"code {result.code}, sentinel {sentinel}")
        run.check(sentinel.get("known_cost_usd") == 4 and sentinel.get("span_count") == 1
                  and sentinel.get("unpriced_span_count") == 0,
                  "economics-cli-sentinel-spend", repr(sentinel))
        _check_reliability(run, report)
        _check_html(run, page, "FRONTIER_GAIN")
        document = page.read_text(encoding="utf-8") if page.is_file() else ""
        run.check('id="sentinel"' in document and f'data-verdict="{sentinel_verdict}"' in document
                  and 'id="reliability"' in document,
                  "economics-cli-optional-html", sentinel_verdict)
    bundle.pop("spans")
    bundle.pop("policy")
    bundle["attempt_matrix"] = {"alpha": [None, None], "beta": [None, None]}
    _write(path, bundle)
    report = _check_report(run, _call(path), 0, "FRONTIER_GAIN")
    summary = report.get("reliability", {})
    rows = summary.get("rows", [])
    run.check(summary.get("measured_count") == 0 and summary.get("unmeasured_count") == 4
              and summary.get("pass_rate") is None and len(rows) == 2
              and all(row.get("pass_at", {}).get("point") is None and row.get("pass_pow", {}).get("point") is None
                      for row in rows),
              "economics-cli-reliability-unmeasured", repr(summary))
    bundle["attempt_matrix"] = {"alpha": [1], "beta": [0]}
    _write(path, bundle)
    result = _call(path)
    run.check(result.code == 0 and "reliability" not in result.report(),
              "economics-cli-singletons-not-repeats", repr(result.code))


def _bad(run: Checks, source: Path, destination: Path | None = None) -> None:
    result = _call(source) if destination is None else _call(source, "--html", str(destination))
    run.check(result.code == 3 and bool(result.err.strip()) and not result.report() and "Traceback" not in result.err,
              "economics-cli-bad-input-status", f"{source.name}: {result.code}, {result.err[:300]}")


def _check_bad_inputs(run: Checks, root: Path, scale: int) -> None:
    good = _bundle(scale, 2 * scale)
    source, destination = root / "malformed.json", root / "preserved.html"
    destination.write_bytes(b"previous report")
    before = _fingerprint(destination)
    run.step = "economics/bad-inputs"
    encoded = json.dumps(good)
    malformed = ("{", "[]", "null", "{}", '{"records":[],"records":[]}',
                 encoded.replace('"passes": 2', '"passes": 2,"passes": 1', 1),
                 encoded.replace('"passes": 2', '"passes": true', 1),
                 encoded.replace('"cost_usd":', '"unexpected":', 1),
                 encoded.replace(f'"cost_usd": {4 * scale}', '"cost_usd": NaN', 1),
                 json.dumps({**good, "records": [*good["records"], good["records"][0]]}),
                 json.dumps({**good, "human_costs": {"unknown-task": 1}}),
                 json.dumps({**good, "policy": {}}), json.dumps({**good, "spans": []}),
                 json.dumps({**good, "attempt_matrix": {"alpha": [True, 1]}}),
                 json.dumps({**good, "attempt_matrix": {"alpha": {"reward": 1}}}))
    for index, text in enumerate(malformed):
        source.write_text(text, encoding="utf-8")
        snapshot = _fingerprint(source)
        run.step = f"economics/bad-input/{index}"
        _bad(run, source, destination)
        run.check(_fingerprint(source) == snapshot and _fingerprint(destination) == before,
                  "economics-cli-invalid-publish-preserved", str(index))
    _bad(run, root / "absent.json", destination)
    source.write_bytes(b"\xff")
    _bad(run, source, destination)
    run.check(_fingerprint(destination) == before, "economics-cli-invalid-publish-preserved", source.name)


def _check_publication(run: Checks, root: Path, scale: int) -> None:
    source, page = root / "hostile.json", root / "report.html"
    _write(source, _bundle(scale, 2 * scale, hostile=True))
    source.chmod(0o444)
    before = _fingerprint(source)
    run.step = "economics/html-publication"
    result = _call(source, "--html", str(page))
    _check_report(run, result, 0, "FRONTIER_GAIN")
    _check_html(run, page, "FRONTIER_GAIN", hostile=True)
    if not page.is_file():
        return
    initial = page.read_bytes()
    repeated = _call(source, "--html", str(page))
    run.check(result.out == repeated.out and page.read_bytes() == initial,
              "economics-cli-html-deterministic", page.name)
    text = _call(source, json_output=False)
    run.check(text.code == 0 and "FRONTIER_GAIN" in text.out and not text.err
              and "Cost-of-Pass USD" in text.out and "Gain vs solo USD" in text.out
              and re.search(rf"^team\s+{1.5 * scale:g}\s+{0.5 * scale:g}\s+2/2\s+GAIN$", text.out, re.M) is not None,
              "economics-cli-text-gain-table", repr(text))
    page_before, names_before = _fingerprint(page), set(root.iterdir())
    with patch("campaign._economics_io.os.replace", side_effect=OSError("simulated publish failure")) as publish:
        _bad(run, source, page)
        run.check(publish.call_count == 1, "economics-cli-publish-boundary", str(publish.call_count))
        absent = root / "unpublished.html"
        _bad(run, source, absent)
        run.check(not absent.exists(), "economics-cli-failed-publish-not-created", absent.name)
    run.check(_fingerprint(page) == page_before and set(root.iterdir()) == names_before,
              "economics-cli-failed-publish-preserved", page.name)
    run.step = "economics/path-collisions"
    alias = root / "source-hardlink.html"
    os.link(source, alias)
    link = root / "source-symlink.json"
    link.symlink_to(source)
    out_link = root / "output-symlink.html"
    out_link.symlink_to(page)
    directory_link = root / "linked-dir"
    directory_link.symlink_to(root, target_is_directory=True)
    for candidate in (source, alias, out_link, directory_link / "report.html", root):
        _bad(run, source, candidate)
    for candidate in (link, directory_link / source.name):
        _bad(run, candidate, page)
    run.check(_fingerprint(source) == before and _fingerprint(alias) == before and _fingerprint(page) == page_before
              and link.is_symlink() and out_link.is_symlink(), "economics-cli-read-only-inputs", source.name)


def _raw_trial(root: Path, arm: str, index: int, cost: float | None, reward: int | None,
               *, seat_costs: list[float] | None = None) -> None:
    name = f"alpha__{index:02d}"
    trial = root / "output" / arm / name
    _write(trial / "config.json", {"trial_name": name, "task": {"path": "tasks/alpha"}})
    result: dict[str, Any] = {"trial_name": name, "task_name": "alpha", "agent_result": {"cost_usd": cost},
                              "verifier_result": None if reward is None else {"rewards": {"reward": reward}}}
    if seat_costs is not None:
        result["seat_results"] = [{"seat": str(index), "agent_result": {"cost_usd": amount}}
                                  for index, amount in enumerate(seat_costs)]
    _write(trial / "result.json", result)
    if reward is not None:
        _write(trial / "verifier" / "reward.json", {"reward": reward})


def _check_raw(run: Checks, root: Path, scale: int) -> None:
    run.step = "economics/raw-directory"
    _raw_trial(root, "solo", 1, float(scale), 1)
    _raw_trial(root, "solo", 2, None, 0)
    _raw_trial(root, "team", 1, float(scale), 1, seat_costs=[scale / 2, scale / 2])
    _raw_trial(root, "team", 2, float(scale), 1, seat_costs=[scale / 2, scale / 2])
    for arm in ("solo", "team"):
        folder = root / "output" / arm
        _write(folder / "config.json", {"job_name": arm, "tasks": [{"path": "tasks/alpha"}]})
        _write(folder / "result.json", {"n_total_trials": 2, "stats": {"cost_usd": 9999}})
    missing = _check_report(run, _call(root), 1, "INCOMPLETE_EVIDENCE")
    solo = next((row for row in missing.get("cells", []) if row.get("arm_id") == "solo"), {})
    run.check(solo.get("cost_usd") == scale and solo.get("cost_of_pass_usd") is None
              and solo.get("cost_complete") is False and "unpriced-cells" in missing.get("reasons", []),
              "economics-cli-raw-unpriced-attempt", repr(solo))
    ledger = root / "spend-ledger.jsonl"
    ledger.write_text(json.dumps({"event": "settle", "campaign": "fixture", "arm": "solo", "actual": {
        "recorded_usd": 4 * scale, "trials": 2, "seats_without_cost": 0, "unreadable_results": 0,
        "unknown_trials": 0}}) + "\n", encoding="utf-8")
    before = _snapshot(root)
    page = root.parent / "raw-report.html"
    result = _call(root, "--html", str(page))
    report = _check_report(run, result, 0, "FRONTIER_GAIN")
    cells = {row["arm_id"]: row for row in report.get("cells", [])}
    values = {arm: (row["trials"], row["passes"], row["cost_usd"], row["cost_of_pass_usd"])
              for arm, row in cells.items()}
    run.check(values == {"solo": (2, 1, 4 * scale, 4 * scale), "team": (2, 2, 2 * scale, scale)},
              "economics-cli-raw-cost-attribution", repr(values))
    by_arm = report.get("reliability", {}).get("by_arm", {})
    expected_rows = {"solo": [(1, 0.5, 0.5), (2, 1.0, 0.0)], "team": [(1, 1.0, 1.0), (2, 1.0, 1.0)]}
    rows = {arm: [(row.get("k"), row.get("pass_at", {}).get("point"), row.get("pass_pow", {}).get("point"))
                  for row in body.get("rows", [])] for arm, body in by_arm.items()}
    run.check(rows == expected_rows, "economics-cli-raw-reliability", repr(rows))
    _check_html(run, page, "FRONTIER_GAIN")
    _bad(run, root, root / "new-report.html")
    _bad(run, root, root / "output/team/alpha__01/result.json")
    run.check(_snapshot(root) == before, "economics-cli-raw-read-only", str(root))
    _raw_trial(root, "team", 3, float(scale), None)
    result = _call(root)
    report = _check_report(run, result, 1, "INCOMPLETE_EVIDENCE")
    run.check("unmeasured-trials" in report.get("reasons", []), "economics-cli-raw-unmeasured", repr(report.get("reasons")))
    team = next((row for row in report.get("cells", []) if row.get("arm_id") == "team"), {})
    run.check(team.get("trials") == 2 and team.get("passes") == 2,
              "economics-cli-raw-measured-denominator", repr(team))
    if page.is_file():
        _raw_bad(run, root, page, ledger)


def _raw_bad(run: Checks, root: Path, page: Path, ledger: Path) -> None:
    run.step = "economics/raw-bad-evidence"
    page_before = _fingerprint(page)
    ledger_body = ledger.read_bytes()
    ledger.write_bytes(b'{"event":"settle","arm":"solo","actual_usd":1,"actual_usd":2}\n')
    _bad(run, root, page)
    ledger.write_bytes(ledger_body)
    link = root / "output/team/alpha__03/linked-result.json"
    link.symlink_to(page)
    _bad(run, root, page)
    run.check(_fingerprint(page) == page_before and link.is_symlink(),
              "economics-cli-raw-invalid-preserved", page.name)


def _check_matrix(run: Checks, root: Path) -> None:
    run.step = "economics/paired-matrix"
    arms = [("solo", "S1", "solo-x3", 3), ("silent", "S0k", "indep-3", 2), ("team", "Sk", "team-3", 1)]
    _write(root / "matrix.json", {"arms": [{"name": arm, "role": role, "tasks": f"/supply/{cond}"}
                                           for arm, role, cond, _ in arms]})
    page = root.parent / "matrix.html"
    empty = _check_report(run, _call(root, "--html", str(page)), 1, "INCOMPLETE_EVIDENCE")
    run.check("missing-arms" in empty.get("reasons", []) and empty.get("counts", {}).get("arms") == 3,
              "economics-cli-planned-arms-unmeasured", repr(empty.get("counts")))
    for arm, _, condition, price in arms:
        task = f"family__{condition}__i01"
        path = root / "output" / arm / f"{task}__01"
        _write(path / "config.json", {"trial_name": path.name, "task": {"path": f"/supply/{condition}/{task}"}})
        _write(path / "result.json", {"trial_name": path.name, "reward": 0.9999995, "cost_usd": price})
    paired = _check_report(run, _call(root), 0, "FRONTIER_GAIN")
    rows = [(r["task_id"], r["winner_arm_id"], r["lm_cost_of_pass_usd"]) for r in paired.get("frontier", [])]
    run.check(rows == [("family-i01", "team", 1)] and paired.get("counts", {}).get("missing_cells") == 0,
              "economics-cli-paired-matrix", repr(rows))


@contextmanager
def _inject(mutation: str | None) -> Iterator[None]:
    from campaign import cost_of_pass, economics_cli

    if mutation is None:
        yield
        return
    if mutation == "economics-cli-halt-ignored":
        original = economics_cli.report_status

        def ignore_halt(report: dict[str, Any]) -> int:
            return original({key: value for key, value in report.items() if key != "sentinel"})

        with patch.object(economics_cli, "report_status", ignore_halt):
            yield
        return
    if mutation == "economics-cli-unpriced-cleared":
        with patch.object(cost_of_pass, "_priced_cost", lambda cost, complete: cost or 0.0):
            yield
        return
    assert mutation == "economics-cli-hostile-unescaped"
    with patch("campaign._economics_html._e", lambda value, limit=256: str(value)):
        yield


def exercise_economics_cli(run: Checks, seed: int, root: Path, mutation: str | None = None) -> None:
    assert seed >= 0 and (mutation is None or mutation in MUTATIONS)
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    rng = Random(seed ^ 0xEC010C5)
    scale = rng.randint(1, 16)
    with _inject(mutation):
        if mutation == "economics-cli-halt-ignored":
            _check_optional(run, root, scale)
            return
        if mutation == "economics-cli-unpriced-cleared":
            _verdicts(run, rng, root, scale)
            return
        if mutation == "economics-cli-hostile-unescaped":
            _check_publication(run, root, scale)
            return
        _verdicts(run, rng, root, scale)
        _edge_cells(run, root, scale)
        _check_optional(run, root, scale)
        _check_bad_inputs(run, root, scale)
        _check_publication(run, root, scale)
        _check_raw(run, root / "harbor", scale)
        _check_matrix(run, root / "matrix")
