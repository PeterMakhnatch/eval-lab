from __future__ import annotations

import argparse
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random

from tidegauge.commands import handoff_debt as debt

TASK = "example__project-38"
KIND = "post_failed_repair_edit"
SECRET = "private-message-do-not-copy"
Row = debt.Row


def _validation(state: str) -> Row:
    missing = state in "TM"
    passed = None if missing else state == "P"
    error = {"message": "Run timed out " + SECRET} if state == "T" else None
    summary = {"validation_passed": passed, "run_error": error, "ignored": SECRET}
    validation: Row = {"passed": passed, "backend": "swebench_official"}
    if state in "PFBE":
        report = {}
        for label, flags in (("submitted", "PFBE"), ("completed", "PF"), ("resolved", "P"),
                             ("unresolved", "F"), ("empty_patch", "B"), ("error", "E")):
            report[label + "_instances"] = int(state in flags)
            report[label + "_ids"] = [TASK] if state in flags else []
        validation["report"] = report
    return {"validation_passed": passed, "has_validation": not missing, "has_run_error": bool(error),
            "summary_json": json.dumps(summary), "validation_json": None if missing else json.dumps(validation)}


def _start(model: str, step: int, passed: bool) -> Row:
    return {"initial_run_id": f"{TASK}/{model}/initial", "instance_id": TASK, "predecessor": model,
            "step": step, "checkpoint_id": f"{KIND}_step_{step}", "checkpoint_kind": KIND, "validation_passed": passed}


def _initial(model: str, state: str) -> Row:
    identity = f"{TASK}/{model}/initial"
    return {"initial_run_id": identity, "instance_id": TASK, "predecessor": model, "role": "predecessor",
            "run_id": identity, "successor": None, "checkpoint_id": None, "checkpoint_kind": None,
            "handoff_view": None, "attempt": "initial", **_validation(state)}


def _quartet(start: Row, model: str, states: str, attempt: str = "r01") -> list[Row]:
    rows = []
    prefix = f"{TASK}/{start['predecessor']}_to_{model}/{start['checkpoint_id']}"
    for view, state in zip(debt.VIEWS, states, strict=True):
        if state != "-":
            rows.append({**start, "role": "takeover", "successor": model, "handoff_view": view, "attempt": attempt,
                         "run_id": f"{prefix}/{view}/{attempt}", **_validation(state)})
    return rows


def _encode(rows: list[Row]) -> bytes:
    return b"".join(json.dumps(row, sort_keys=True).encode() + b"\n" for row in rows)


def _cli(path: Path, checkpoints: Path, as_json: bool, *, continuity: bool = False) -> str:
    parser = argparse.ArgumentParser()
    debt.configure(parser)
    flags = [str(path), "--checkpoints", str(checkpoints)] + (["--json"] if as_json else [])
    if continuity:
        flags.append("--continuity")
    out = StringIO()
    with redirect_stdout(out):
        assert debt.run(parser.parse_args(flags)) == 0
    result = out.getvalue()
    assert SECRET not in result and str(path) not in result and TASK not in result
    return result


def _faults(rng: Random, path: Path, checks: Path, base: Row) -> None:
    report = json.loads(base["validation_json"])
    report["report"]["completed_ids"] = [SECRET]
    damaged = [dict(base, attempt="r02"), dict(base, initial_run_id=SECRET), dict(base, successor="gemma"),
               dict(base, validation_passed=0), dict(base, validation_json=json.dumps(report)),
               dict(base, checkpoint_kind="bad"), dict(base, handoff_view=SECRET), dict(base, has_run_error=True)]
    payloads = [_encode([r]) for r in damaged]
    payloads.append(_encode([{**base, "ignored": float("nan")}]))
    payloads.extend([_encode([base, base]), _encode([base, {**base, **_validation("P")}]),
                     b'{"role":1,"role":2}', b"\xff", b"x" * (debt.MAX_LINE + 1)])
    rng.shuffle(payloads)
    for raw in payloads:
        path.write_bytes(raw)
        try:
            debt.build(path, checks)
        except ValueError as error:
            assert SECRET not in str(error) and str(path) not in str(error)
        else:
            raise AssertionError("accepted bad identity or duplicate attempt")
    path.write_bytes(_encode([base]))
    checks.write_bytes(checks.read_bytes() * 2)
    try:
        debt.build(path, checks)
    except ValueError as error:
        assert "duplicate checkpoint" in str(error)
    else:
        raise AssertionError("accepted duplicate checkpoints")


def _scored(row: Row, same: bool, ftp: int, ptp: int, **changes: object) -> Row:
    summary = json.loads(row["summary_json"])
    summary.update(role="takeover", handoff_view=row["handoff_view"], official_resolved=row["validation_passed"],
                   final_diff_matches_checkpoint=same, fail_to_pass_success=ftp, fail_to_pass_total=7,
                   pass_to_pass_success=ptp, pass_to_pass_total=13)
    summary.update(changes)
    return dict(row, summary_json=json.dumps(summary))


def _broken_evidence(rng: Random, path: Path, checks: Path, start: Row, base: Row) -> None:
    bad = [{"fail_to_pass_success": True}, {"pass_to_pass_success": -1}, {"pass_to_pass_total": 1},
           {"final_diff_matches_checkpoint": 1}, {"official_resolved": True}, {"handoff_view": SECRET},
           {"fail_to_pass_total": None}, {"role": "predecessor"}]
    rng.shuffle(bad)
    cases = [_scored(base, False, 3, 4, **change) for change in bad]
    cases.extend([base, _scored(_quartet(start, "qwen", "P---")[0], False, 1, 2)])
    valid = _scored(base, False, 2, 3)
    checks.write_bytes(_encode([start]))
    for row, source in [*((r, checks) for r in cases), (valid, None), (valid, checks)]:
        path.write_bytes(_encode([row]))
        if row == valid:
            checks.write_bytes(_encode([_start(start["predecessor"], start["step"] + 1, False)]))
        try:
            debt.build(path, source, continuity=True)
        except ValueError as error:
            assert SECRET not in str(error) and str(path) not in str(error)
        else:
            raise AssertionError("accepted missing or contradictory continuity evidence")


def _reference_faults(rng: Random, path: Path, checks: Path, start: Row) -> None:
    checks.write_bytes(_encode([start]))
    quartet = _quartet(start, "qwen", "FFFF")
    targets = [_scored(row, False, 3, 4) for row in quartet]
    peer = _quartet(start, "gemma", "F---")[0]
    other = _quartet(start, "devstral", "-F--")[0]
    passing = _quartet(start, "devstral", "-P--")[0]
    options = [(_scored(other, True, 3, 5), "conflicting_reference_counts"),
               (_scored(other, True, 3, 4, fail_to_pass_total=9), "different_test_totals"),
               (_scored(other, True, 3, 0, pass_to_pass_total=0), "unusable_reference"),
               (_scored(passing, True, 7, 13), "reference_disagrees_with_start")]
    rng.shuffle(options)
    for ref, reason in options:
        rows = [*targets, _scored(peer, True, 3, 4), ref]
        rng.shuffle(rows)
        path.write_bytes(_encode(rows))
        data = debt.build(path, checks, continuity=True)["continuity"]
        assert data["excluded"] == {"other_view_missing": 2}
        assert data["changed_diff"]["unmeasured"] == {reason: 4} and data["changed_diff"]["compared"] == 0
    path.write_bytes(_encode([*targets, _scored(peer, True, 2, 5)]))
    measured = debt.build(path, checks, continuity=True)["continuity"]["changed_diff"]
    assert measured["matrix"]["more"]["fewer"] == measured["compared"] == 4
    path.write_bytes(_encode([*targets[1:], _scored(quartet[0], True, 3, 4), *_quartet(start, "devstral", "FFFF", "r02")]))
    unmeasured = debt.build(path, checks, continuity=True)["continuity"]
    assert unmeasured["changed_diff"]["unmeasured"] == {"no_reference": 3}
    assert unmeasured["matching_diff"]["unmeasured"] == {"no_reference": 1}
    assert unmeasured["excluded"] == {"repeat": 4}
    _broken_evidence(rng, path, checks, start, quartet[0])


def _continuity(rng: Random, path: Path, checks: Path) -> None:
    rows, starts = [], []
    offset = rng.randint(1, 1000)
    for ftp_delta in range(-1, 2):
        for ptp_delta in range(-1, 2):
            start = _start("qwen", offset + len(starts), False)
            starts.append(start)
            ftp, ptp = rng.randint(1, 5), rng.randint(2, 11)
            target, *peers = rng.sample(debt.MODELS, 3)
            for model in peers:
                rows.extend(_scored(r, True, ftp, ptp) for r in _quartet(start, model, "FFFF"))
            rows.extend(_scored(r, False, ftp + ftp_delta, ptp + ptp_delta) for r in _quartet(start, target, "FFFF"))
    checks.write_bytes(_encode(starts))
    path.write_bytes(_encode(rows))
    report = json.loads(_cli(path, checks, True, continuity=True))
    assert "Matching diff control" in _cli(path, checks, False, continuity=True)
    data = report.pop("continuity")
    assert report == debt.build(path, checks)
    assert data["rows"] == "fail_to_pass_success" and data["columns"] == "pass_to_pass_success"
    changed, matching = data["changed_diff"], data["matching_diff"]
    assert changed["compared"] == changed["multiple_references"] == 36 and changed["counts_differ"] == 32
    assert changed["matrix"] == {i: dict.fromkeys(debt.DIRECTIONS, 4) for i in debt.DIRECTIONS}
    assert matching["compared"] == matching["matrix"]["same"]["same"] == 72 and matching["counts_differ"] == 0
    rng.shuffle(rows)
    rng.shuffle(starts)
    checks.write_bytes(_encode(starts))
    path.write_bytes(_encode(rows))
    assert data == debt.build(path, checks, continuity=True)["continuity"]
    _reference_faults(rng, path, checks, starts[0])


def _selection(rng: Random, path: Path, checks: Path) -> None:
    a, b = _start("qwen", 4, False), _start("gemma", 5, True)
    checks.write_bytes(_encode([a, b]))
    base = [*_quartet(a, "qwen", "FFFP"), *_quartet(b, "qwen", "FPFF"),
            *_quartet(a, "qwen", "PFFF", "r02"), _initial("qwen", "F")]
    faults = list("BEMTN-")
    rng.shuffle(faults)
    for state in faults:
        extra = [*_quartet(a, "gemma", f"P{state}PF"), *_quartet(a, "devstral", f"PP{state}F")]
        rows = [*base, *extra]
        rng.shuffle(rows)
        path.write_bytes(_encode(rows))
        r = json.loads(_cli(path, checks, True))["attempts"]
        block = r["r01"]["strata"]["both_failed"]
        main = block["vs_repo"]["structured_notes"]
        pair = block["available_pairs"]["structured_notes"]
        assert main["paired"] == main["fail_to_pass"] == pair["fail_to_pass"] == 1
        assert main["pass_to_fail"] == 0 and pair["pass_to_fail"] == 2 and pair["paired"] == 3
        assert block["available_pairs"]["raw_trace"]["paired"] == 2
        assert block["available_pairs"]["summary_notes"]["paired"] == 2
        assert r["r02"]["available_pairs"] == r["r02"]["vs_repo"]
        assert r["r01"]["strata"]["checkpoint_pass"]["available_pairs"]["structured_notes"]["paired"] == 1
        assert "1/2 of 3" in _cli(path, checks, False)
        keep = [r for r in rows if r.get("successor") != "devstral"]
        path.write_bytes(_encode(keep))
        assert "1/1 of 2" in _cli(path, checks, False)
        path.write_bytes(_encode([*base, *_quartet(a, "devstral", f"PPF{state}")]))
        data = debt.build(path, checks)["attempts"]["r01"]["strata"]["both_failed"]
        assert data["available_pairs"]["structured_notes"] == main


def run_checks(seed: int, root: Path) -> None:
    rng = Random(seed)
    folder = root / f"handoff-debt-{seed}"
    folder.mkdir(parents=True)
    path, checks = folder / "runs.jsonl", folder / "checkpoints.jsonl"
    step = rng.randint(1, 1000)
    a, b = _start("qwen", step, False), _start("gemma", step, True)
    c, d = _start("qwen", step+1, True), _start("devstral", step, False)
    checks.write_bytes(_encode([a, b, c, d]))
    rows = [*_quartet(a, "qwen", "FPPF"), *_quartet(a, "gemma", "PFPP"), *_quartet(b, "qwen", "FFPP"),
            *_quartet(c, "qwen", "PPPF"), *_quartet(d, "qwen", "FPM-"), *_quartet(b, "gemma", "TNBE"),
            *_quartet(a, "qwen", "PFFF", "r03"), _initial("qwen", "F"), _initial("gemma", "P")]
    base = rows[0]
    path.write_bytes(_encode(rows))
    before = path.read_bytes(), checks.read_bytes()
    result = json.loads(_cli(path, checks, True))
    assert "r01" in _cli(path, checks, False)
    assert (path.read_bytes(), checks.read_bytes()) == before
    assert result["takeovers"] == {"attempted": 27, "completed": 22, "passed": 12, "failed": 10, "unknown": 5,
                                   "reasons": {"timeout": 1, "missing_validation": 1, "no_report": 1, "empty_patch": 1, "verifier_error": 1}}
    first = result["attempts"]["r01"]
    assert first["groups"] == 6 and first["complete"] == 4 and first["repo_passes"] == 2
    assert first["vs_repo"]["raw_trace"] == {"paired": 4, "fail_to_pass": 1, "pass_to_fail": 1, "pass_to_pass": 1, "fail_to_fail": 1}
    assert first["available_pairs"]["raw_trace"]["fail_to_pass"] == 2
    assert first["views"]["structured_notes"]["missing_view"] == result["missing_views"] == 1
    assert first["strata"]["both_failed"]["complete"] == 2 and first["strata"]["predecessor_unknown"]["groups"] == 1
    assert first["strata"]["checkpoint_pass"]["vs_repo"]["structured_notes"]["pass_to_fail"] == 1
    assert result["attempts"]["r03"]["vs_repo"]["raw_trace"]["pass_to_fail"] == 1
    rng.shuffle(rows)
    path.write_bytes(_encode(rows))
    assert result["attempts"] == debt.build(path, checks)["attempts"]
    assert "both_failed" not in debt.build(path)["attempts"]["r01"]["strata"]
    _selection(Random(seed), path, checks)
    _faults(rng, path, checks, base)
    _continuity(rng, path, checks)
