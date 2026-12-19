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


def _cli(path: Path, checkpoints: Path, as_json: bool) -> str:
    parser = argparse.ArgumentParser()
    debt.configure(parser)
    flags = [str(path), "--checkpoints", str(checkpoints)] + (["--json"] if as_json else [])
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
    _faults(rng, path, checks, base)
