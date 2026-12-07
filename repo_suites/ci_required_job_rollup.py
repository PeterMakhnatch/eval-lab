from __future__ import annotations

import argparse
import io
import json
import os
import random
import sys
import tempfile
from collections.abc import Collection, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_INPUTS = 64
MAX_INPUT_BYTES = 16 << 20
MAX_JOBS = 20_000
MAX_RUNS = 2_000
MAX_REQUIRED = 256
MAX_NAME_CHARS = 512
MAX_ATTEMPT = 10_000
CONCLUSIONS = {
    "success": "success", "failure": "failed", "failed": "failed", "timed_out": "failed",
    "cancelled": "cancelled", "canceled": "cancelled", "skipped": "skipped",
}
SEVERITY = ("success", "unknown", "pending", "skipped", "cancelled", "failed")
FLAG_RESULTS = frozenset(("failed", "cancelled", "skipped"))
UNRESOLVED_RESULTS = frozenset(("missing", "pending", "unknown"))
RUN_STATUSES = ("ok", "flagged", "unverified", "not-green")
MODEL_SEEDS = 60
MODEL_REQUIRED = ("build", "test", "lint")
MODEL_BAD = ("failure", "cancelled", "skipped", "timed_out")
MODEL_UNRESOLVED = (None, "neutral", "absent")
BASE = ("--gate", "gate", "--required", "build", "--required", "lint")


@dataclass(frozen=True)
class Job:
    run_id: str
    name: str
    attempt: int
    result: str
    workflow: str


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.ci_required_job_rollup",
        description=(
            "Flag workflow runs whose gate job is green while the latest result of an "
            "explicitly required job in the same run is failed, cancelled or skipped. "
            "A run whose gate or required job has no completed result is unverified."
        ),
    )
    parser.add_argument("inputs", type=Path, nargs="+", metavar="JOBS_JSON", help="job records with name, run_id, run_attempt and conclusion (GitHub Actions jobs API shape)")
    parser.add_argument("--gate", required=True, metavar="NAME", help="name of the gate job")
    parser.add_argument("--required", action="append", required=True, metavar="NAME", help="name of a job the gate requires; repeat for each job")
    parser.add_argument("--matrix", action="store_true", help="let a required NAME that has no exact match cover its 'NAME (...)' matrix legs")
    parser.add_argument("--workflow", metavar="NAME", help="check only runs of this workflow")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any run is flagged or unverified, or if no run was checked")
    parser.add_argument("--out", type=Path, help="write the result here instead of stdout")
    return parser


def _text_field(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_NAME_CHARS:
        raise ValueError(f"{label} must be a nonempty string of at most {MAX_NAME_CHARS} characters")
    return value


def _run_identity(value: Any, label: str) -> str:
    if type(value) is int and value >= 0:
        return str(value)
    if type(value) is not str:
        raise ValueError(f"{label}: run_id must be a nonnegative integer or a nonempty string")
    return _text_field(value, f"{label}: run_id")


def _parse_job(raw: Any, inherited_run: Any, label: str) -> Job:
    if not isinstance(raw, dict):
        raise ValueError(f"{label}: expected a job object")
    name = _text_field(raw.get("name"), f"{label}: name")
    run_id = _run_identity(raw.get("run_id", inherited_run), label)
    attempt = raw.get("run_attempt", 1)
    if type(attempt) is not int or not 1 <= attempt <= MAX_ATTEMPT:
        raise ValueError(f"{label}: run_attempt must be an integer from 1 to {MAX_ATTEMPT}")
    conclusion = raw.get("conclusion")
    if conclusion is not None and not isinstance(conclusion, str):
        raise ValueError(f"{label}: conclusion must be a string or null")
    workflow = raw.get("workflow_name")
    if workflow is not None and not isinstance(workflow, str):
        raise ValueError(f"{label}: workflow_name must be a string or null")
    result = "pending" if conclusion is None else CONCLUSIONS.get(conclusion.strip().lower(), "unknown")
    assert result in SEVERITY
    return Job(run_id, name, attempt, result, workflow or "")


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite number {token}")


def _read_document(path: Path) -> Any:
    with path.open("rb") as stream:
        data = stream.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError(f"{path}: input exceeds {MAX_INPUT_BYTES} bytes")
    try:
        return json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{path}: malformed JSON: {exc}") from exc


def _records(document: Any, label: str) -> list[tuple[Any, Any]]:
    if isinstance(document, dict):
        items = [document]
    elif isinstance(document, list):
        items = document
    else:
        raise ValueError(f"{label}: expected a JSON object or array")
    if len(items) > MAX_JOBS:
        raise ValueError(f"{label}: more than {MAX_JOBS} records")
    records: list[tuple[Any, Any]] = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("jobs"), list):
            records.extend((item.get("run_id"), raw) for raw in item["jobs"])
        else:
            records.append((None, item))
        if len(records) > MAX_JOBS:
            raise ValueError(f"{label}: more than {MAX_JOBS} job records")
    return records


def load_jobs(paths: Sequence[Path]) -> list[Job]:
    if not 0 < len(paths) <= MAX_INPUTS:
        raise ValueError(f"expected 1 to {MAX_INPUTS} input files")
    jobs: list[Job] = []
    for path in paths:
        records = _records(_read_document(path), str(path))
        jobs.extend(
            _parse_job(raw, inherited, f"{path}: job {index}")
            for index, (inherited, raw) in enumerate(records)
        )
        if len(jobs) > MAX_JOBS:
            raise ValueError(f"more than {MAX_JOBS} job records in total")
    return jobs


def _rollup(records: Sequence[Job], green_wins: bool) -> tuple[str, int]:
    assert records
    attempt = max(job.attempt for job in records)
    results = {job.result for job in records if job.attempt == attempt}
    assert results and results <= set(SEVERITY)
    if green_wins and "success" in results:
        return "success", attempt
    return max(results, key=SEVERITY.index), attempt


def _matched_names(required: str, names: Collection[str], matrix: bool) -> list[str]:
    if required in names:
        return [required]
    if not matrix:
        return []
    prefix = required + " ("
    return sorted(name for name in names if name.startswith(prefix) and name.endswith(")"))


def _required_row(required: str, by_name: Mapping[str, Sequence[Job]], matrix: bool) -> dict[str, Any]:
    legs: list[dict[str, Any]] = []
    for name in _matched_names(required, by_name.keys(), matrix):
        result, attempt = _rollup(by_name[name], False)
        legs.append({"name": name, "result": result, "attempt": attempt})
    worst = max((leg["result"] for leg in legs), key=SEVERITY.index, default="missing")
    return {"name": required, "result": worst, "jobs": legs}


def _run_row(
    run_id: str, jobs: Sequence[Job], gate: str, required: Sequence[str], matrix: bool
) -> dict[str, Any]:
    by_name: dict[str, list[Job]] = {}
    for job in jobs:
        assert job.run_id == run_id
        by_name.setdefault(job.name, []).append(job)
    workflows = sorted({job.workflow for job in jobs if job.workflow})
    if len(workflows) > 1:
        raise ValueError(f"run {run_id} names several workflows: {', '.join(workflows)}")
    gate_result, gate_attempt = _rollup(by_name[gate], True) if gate in by_name else ("missing", None)
    rows = [_required_row(name, by_name, matrix) for name in required]
    bad = [row["name"] for row in rows if row["result"] in FLAG_RESULTS]
    unresolved = [row["name"] for row in rows if row["result"] in UNRESOLVED_RESULTS]
    if gate_result == "success":
        status = "flagged" if bad else "unverified" if unresolved else "ok"
    else:
        status = "not-green" if gate_result in FLAG_RESULTS else "unverified"
    assert status in RUN_STATUSES
    return {
        "run_id": run_id, "workflow": workflows[0] if workflows else None, "status": status,
        "gate_result": gate_result, "gate_attempt": gate_attempt,
        "required": rows, "bad": bad, "unresolved": unresolved,
    }


def _run_order(run_id: str) -> tuple[int, int, str]:
    if run_id.isascii() and run_id.isdigit():
        return 0, int(run_id), run_id
    return 1, 0, run_id


def build_report(
    jobs: Sequence[Job], gate: str, required: Sequence[str], *,
    matrix: bool = False, workflow: str | None = None,
) -> dict[str, Any]:
    names = list(dict.fromkeys(required))
    if not gate or not names or not all(names):
        raise ValueError("the gate job and at least one required job need nonempty names")
    if len(names) > MAX_REQUIRED:
        raise ValueError(f"at most {MAX_REQUIRED} required jobs may be named")
    if gate in names:
        raise ValueError(f"the gate job {gate} cannot be one of its own required jobs")
    assert len(jobs) <= MAX_JOBS
    by_run: dict[str, list[Job]] = {}
    for job in jobs:
        by_run.setdefault(job.run_id, []).append(job)
    if len(by_run) > MAX_RUNS:
        raise ValueError(f"more than {MAX_RUNS} workflow runs")
    rows = [
        _run_row(run_id, by_run[run_id], gate, names, matrix)
        for run_id in sorted(by_run, key=_run_order)
    ]
    runs = [row for row in rows if workflow is None or row["workflow"] == workflow]
    counts = {status: sum(row["status"] == status for row in runs) for status in RUN_STATUSES}
    assert sum(counts.values()) == len(runs) <= len(rows)
    return {
        "schema": SCHEMA,
        "ok": bool(runs) and not counts["flagged"] and not counts["unverified"],
        "gate": gate, "required": names, "matrix": matrix, "workflow": workflow,
        "jobs_read": len(jobs), "runs_checked": len(runs), "runs_flagged": counts["flagged"],
        "runs_unverified": counts["unverified"], "runs_not_green": counts["not-green"],
        "runs": runs,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"ci required job rollup: ok={report['ok']} gate={report['gate']} "
        f"runs_checked={report['runs_checked']} runs_flagged={report['runs_flagged']} "
        f"runs_unverified={report['runs_unverified']} runs_not_green={report['runs_not_green']}"
    ]
    for row in report["runs"]:
        attempt = "" if row["gate_attempt"] is None else f"@{row['gate_attempt']}"
        lines.append(
            f"{row['status'].upper()} run={row['run_id']} workflow={row['workflow'] or '-'} "
            f"gate={row['gate_result']}{attempt}"
        )
        for item in row["required"]:
            legs = ", ".join(
                f"{leg['name']}@{leg['attempt']}={leg['result']}" for leg in item["jobs"]
            )
            lines.append(f"  {item['result']}: {item['name']} [{legs or 'no matching job'}]")
    return "\n".join(lines)


def _check_destination(out: Path, inputs: Sequence[Path]) -> None:
    exists = out.exists()
    if exists and not out.is_file():
        raise ValueError("--out must name a regular file")
    destination = os.path.realpath(out)
    for path in inputs[:MAX_INPUTS]:
        if os.path.realpath(path) == destination or (exists and path.is_file() and out.samefile(path)):
            raise ValueError("--out must not overwrite an input file")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None:
            _check_destination(args.out, args.inputs)
        report = build_report(
            load_jobs(args.inputs), args.gate, args.required,
            matrix=args.matrix, workflow=args.workflow,
        )
        text = (canon(report) if args.json else format_text(report)) + "\n"
        data = text.encode("utf-8")
        if args.out is None:
            sys.stdout.write(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_bytes(data)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _invoke(args: Sequence[str | Path], expected_code: int) -> str:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main([str(arg) for arg in args])
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    assert code == expected_code, (args, code, stderr.getvalue())
    assert bool(stderr.getvalue()) == (code == 2), stderr.getvalue()
    assert code != 2 or not stdout.getvalue()
    return stdout.getvalue()


def _record(
    run_id: int | str, name: str, conclusion: str | None, attempt: int = 1, workflow: str = "ci"
) -> dict[str, Any]:
    return {
        "run_id": run_id, "name": name, "conclusion": conclusion, "run_attempt": attempt,
        "status": "completed" if conclusion else "in_progress", "workflow_name": workflow,
    }


def _write(path: Path, value: Any) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _jobs(records: Sequence[Mapping[str, Any]]) -> list[Job]:
    return [_parse_job(raw, None, "dst") for raw in records]


def _dst_happy(work: Path) -> Path:
    clean = _write(work / "clean.json", {"total_count": 5, "jobs": [
        _record(101, "build", "failure", 1), _record(101, "build", "success", 2),
        _record(101, "lint", "success"), _record(101, "gate", "failure", 1),
        _record(101, "gate", "success", 2),
    ]})
    text = _invoke([*BASE, "--json", "--strict", clean], 0)
    report = json.loads(text)
    assert text == canon(report) + "\n" and report["ok"] and report["schema"] == SCHEMA
    assert (report["runs_checked"], report["runs_flagged"], report["runs_unverified"]) == (1, 0, 0)
    assert report["jobs_read"] == 5 and report["required"] == ["build", "lint"]
    row = report["runs"][0]
    assert (row["run_id"], row["workflow"], row["status"]) == ("101", "ci", "ok")
    assert (row["gate_result"], row["gate_attempt"]) == ("success", 2)
    assert row["required"][0] == {
        "name": "build", "result": "success",
        "jobs": [{"name": "build", "result": "success", "attempt": 2}],
    }
    assert not row["bad"] and not row["unresolved"]
    lines = _invoke([*BASE, "--strict", clean], 0).splitlines()
    assert lines[1:3] == ["OK run=101 workflow=ci gate=success@2", "  success: build [build@2=success]"]
    return clean


def _dst_flags(work: Path) -> Path:
    cases = (
        ("failure", "failed"), ("skipped", "skipped"), ("timed_out", "failed"),
        ("FAILED", "failed"), ("canceled", "cancelled"), ("cancelled", "cancelled"),
    )
    flagged = work / "flagged.json"
    for conclusion, expected in cases:
        _write(flagged, [
            _record(101, "build", "success", 1), _record(101, "build", conclusion, 2),
            _record(101, "lint", "success"), _record(101, "gate", "success", 2),
            _record(102, "build", "success"), _record(102, "lint", "success"),
            _record(102, "gate", "success"), _record(103, "build", "failure"),
            _record(103, "lint", "skipped"), _record(103, "gate", "failure"),
        ])
        text = _invoke([*BASE, "--json", "--strict", flagged], 1)
        assert text == _invoke([*BASE, "--json", flagged], 0)
        report = json.loads(text)
        statuses = [(row["run_id"], row["status"]) for row in report["runs"]]
        assert statuses == [("101", "flagged"), ("102", "ok"), ("103", "not-green")]
        assert not report["ok"] and (report["runs_flagged"], report["runs_not_green"]) == (1, 1)
        first = report["runs"][0]
        assert first["bad"] == ["build"] and first["required"][0]["result"] == expected
        assert first["required"][0]["jobs"] == [{"name": "build", "result": expected, "attempt": 2}]
        assert report["runs"][2]["bad"] == ["build", "lint"]
    text = _invoke([*BASE, "--strict", flagged], 1)
    assert "FLAGGED run=101 workflow=ci gate=success@2" in text
    assert "  cancelled: build [build@2=cancelled]" in text
    assert "NOT-GREEN run=103 workflow=ci gate=failed@1" in text
    return flagged


def _dst_unverified(work: Path) -> None:
    path = work / "unverified.json"
    green = [_record(7, "gate", "success"), _record(7, "lint", "success")]
    cases = (
        ("missing", green),
        ("pending", [*green, _record(7, "build", "success", 1), _record(7, "build", None, 2)]),
        ("unknown", [*green, _record(7, "build", "neutral")]),
    )
    for result, records in cases:
        report = json.loads(_invoke([*BASE, "--json", "--strict", _write(path, records)], 1))
        row = report["runs"][0]
        assert row["status"] == "unverified" and row["unresolved"] == ["build"] and not row["bad"]
        assert row["required"][0]["result"] == result and report["runs_unverified"] == 1
    assert "  missing: build [no matching job]" in _invoke([*BASE, _write(path, green)], 0)
    needs = [_record(7, "build", "failure"), _record(7, "lint", "success")]
    rerun = [_record(7, "gate", "success", 1), _record(7, "gate", None, 2)]
    for gate_records, gate_result in (([], "missing"), (rerun, "pending")):
        _write(path, [*needs, *gate_records])
        report = json.loads(_invoke([*BASE, "--json", "--strict", path], 1))
        row = report["runs"][0]
        assert (row["status"], row["gate_result"], row["bad"]) == ("unverified", gate_result, ["build"])
    _write(path, {"total_count": 0, "jobs": []})
    report = json.loads(_invoke([*BASE, "--json", "--strict", path], 1))
    assert not report["ok"] and report["runs_checked"] == 0 and report["runs"] == []
    assert _invoke([*BASE, "--json", path], 0)


def _dst_matrix() -> None:
    needs = ("build", "lint")
    legs = _jobs([
        _record(1, "gate", "success"), _record(1, "lint", "success"),
        _record(1, "build (3.11)", "success"), _record(1, "build (3.12)", "skipped"),
        _record(1, "build-docs (x)", "failure"), _record(1, "build (open", "failure"),
    ])
    exact = build_report(legs, "gate", needs)["runs"][0]
    assert exact["status"] == "unverified" and exact["unresolved"] == ["build"]
    loose = build_report(legs, "gate", needs, matrix=True)["runs"][0]
    assert loose["status"] == "flagged" and loose["bad"] == ["build"]
    assert [leg["name"] for leg in loose["required"][0]["jobs"]] == ["build (3.11)", "build (3.12)"]
    pinned = build_report([*legs, *_jobs([_record(1, "build", "success")])], "gate", needs, matrix=True)
    assert pinned["ok"] and len(pinned["runs"][0]["required"][0]["jobs"]) == 1
    twins = _jobs([
        _record(1, "gate", "success"), _record(1, "gate", "failure"), _record(1, "lint", "success"),
        _record(1, "build", "success"), _record(1, "build", "cancelled"),
    ])
    row = build_report(twins, "gate", (*needs, "build"))["runs"][0]
    assert (row["status"], row["gate_result"], row["bad"]) == ("flagged", "success", ["build"])
    assert len(row["required"]) == 2


def _dst_shapes(work: Path) -> None:
    pages = _write(work / "pages.json", [
        {"run_id": 9, "jobs": [
            {"name": "build", "conclusion": "cancelled"},
            {"name": "gate", "conclusion": "success", "run_id": "9"},
        ]},
        {"jobs": [_record("9", "lint", "success")]},
        _record("nightly-a", "gate", "success", workflow="docs"),
    ])
    report = json.loads(_invoke([*BASE, "--json", pages], 0))
    rows = [(row["run_id"], row["status"], row["workflow"]) for row in report["runs"]]
    assert rows == [("9", "flagged", "ci"), ("nightly-a", "unverified", "docs")]
    assert report["jobs_read"] == 4 and report["workflow"] is None
    ci = json.loads(_invoke([*BASE, "--json", "--strict", "--workflow", "ci", pages], 1))
    assert ci["runs_checked"] == ci["runs_flagged"] == 1 and ci["runs_unverified"] == 0
    docs = json.loads(_invoke([*BASE, "--json", "--strict", "--workflow", "docs", pages], 1))
    assert docs["runs_checked"] == docs["runs_unverified"] == 1 and docs["runs_flagged"] == 0
    none = json.loads(_invoke([*BASE, "--json", "--strict", "--workflow", "release", pages], 1))
    assert none["runs_checked"] == 0 and not none["ok"] and none["workflow"] == "release"
    split = (
        _write(work / "split-a.json", [_record(9, "gate", "success"), _record(9, "lint", "success")]),
        _write(work / "split-b.json", _record(9, "build", "success")),
    )
    assert json.loads(_invoke([*BASE, "--json", "--strict", *split], 0))["ok"]
    assert json.loads(_invoke([*BASE, "--json", "--strict", "--matrix", *split], 0))["matrix"]


def _model_run(rng: random.Random, run_id: int) -> tuple[list[dict[str, Any]], str]:
    latest: dict[str, str | None] = {
        "gate": rng.choice(("success", "success", "success", "failure", "cancelled", "skipped", None, "absent")),
        "docs": rng.choice(("success", "failure", "cancelled", "skipped")),
    }
    for name in MODEL_REQUIRED:
        latest[name] = rng.choice(("success",) * 6 + MODEL_BAD + MODEL_UNRESOLVED)
    records: list[dict[str, Any]] = []
    for name, conclusion in latest.items():
        if conclusion == "absent":
            continue
        final = rng.randint(1, 3)
        for attempt in range(1, final):
            if rng.random() < 0.7:
                earlier = rng.choice(("success", "failure", "cancelled", "skipped", None))
                records.append(_record(run_id, name, earlier, attempt))
        records.append(_record(run_id, name, conclusion, final))
    needed = [latest[name] for name in MODEL_REQUIRED]
    if latest["gate"] != "success":
        return records, "not-green" if latest["gate"] in MODEL_BAD else "unverified"
    if any(item in MODEL_BAD for item in needed):
        return records, "flagged"
    return records, "unverified" if any(item in MODEL_UNRESOLVED for item in needed) else "ok"


def _dst_model(seed: int) -> set[str]:
    rng = random.Random(seed)
    records: list[dict[str, Any]] = []
    expected: dict[str, str] = {}
    for run_id in rng.sample(range(1, 50), rng.randint(1, 4)):
        rows, status = _model_run(rng, run_id)
        records.extend(rows)
        expected[str(run_id)] = status
    rng.shuffle(records)
    jobs = _jobs(records)
    report = build_report(jobs, "gate", MODEL_REQUIRED)
    assert {row["run_id"]: row["status"] for row in report["runs"]} == expected, seed
    assert [row["run_id"] for row in report["runs"]] == sorted(expected, key=int), seed
    assert report["ok"] is all(status in ("ok", "not-green") for status in expected.values()), seed
    rng.shuffle(jobs)
    assert canon(build_report(jobs, "gate", MODEL_REQUIRED)) == canon(report), seed
    return set(expected.values())


def _fault_documents(data: bytes, rng: random.Random) -> list[bytes]:
    good = json.loads(data)["jobs"][0]
    mutations = (
        ("run_attempt", True), ("run_attempt", 0), ("run_attempt", "2"), ("run_attempt", 1.0),
        ("run_attempt", MAX_ATTEMPT + 1), ("name", ""), ("name", 5), ("name", None),
        ("name", "n" * (MAX_NAME_CHARS + 1)), ("conclusion", 3), ("run_id", None), ("run_id", True),
        ("run_id", 1.5), ("run_id", -1), ("run_id", ""), ("workflow_name", 9),
    )
    documents = [
        data[: rng.randrange(1, len(data))], b"\xff\xfe" + data, b"7", b"", b'["job"]',
        b'{"jobs": [{"name": "a", "run_id": NaN}]}', b"[" * 100_000,
        json.dumps([{key: value for key, value in good.items() if key != "run_id"}]).encode(),
        json.dumps([_record(1, "gate", "success"), _record(1, "build", "success", workflow="docs")]).encode(),
    ]
    documents.extend(json.dumps([{**good, key: value}]).encode() for key, value in mutations)
    return documents


def _dst_faults(work: Path, clean: Path, flagged: Path) -> None:
    out = work / "fault-out.json"
    broken = work / "broken.json"
    data = clean.read_bytes()
    for document in _fault_documents(data, random.Random(20261207)):
        broken.write_bytes(document)
        _invoke([*BASE, "--json", "--out", out, broken], 2)
    usage: tuple[list[str | Path], ...] = (
        [*BASE, work / "absent.json"], [*BASE, work], [*BASE, *([clean] * (MAX_INPUTS + 1))],
        ["--gate", "build", "--required", "build", clean], ["--gate", "", "--required", "build", clean],
        ["--gate", "gate", "--required", "", clean], ["--gate", "gate", clean],
        ["--required", "build", clean], [*BASE], [*BASE, "--unknown", clean], [],
    )
    for argv in usage:
        _invoke([*argv, "--out", out], 2)
    module = sys.modules[__name__]
    injected = (
        patch.object(module, "MAX_INPUT_BYTES", len(data) - 1),
        patch.object(module, "MAX_JOBS", 4),
        patch.object(module, "MAX_REQUIRED", 1),
        patch.object(Path, "open", side_effect=PermissionError("injected read fault")),
        patch.object(Path, "write_bytes", side_effect=OSError("injected write fault")),
    )
    for fault in injected:
        with fault:
            _invoke([*BASE, "--out", out, clean], 2)
    with patch.object(module, "MAX_RUNS", 2):
        _invoke([*BASE, "--out", out, flagged], 2)
    assert not out.exists()
    _invoke([*BASE, "--out", work, clean], 2)
    _invoke([*BASE, "--out", clean, clean], 2)
    assert clean.read_bytes() == data
    assert json.loads(_invoke([*BASE, "--json", "--strict", clean], 0))["ok"]


def _dst_cli(work: Path, clean: Path, flagged: Path) -> None:
    help_text = _invoke(["--help"], 0)
    flags = ("--gate", "--required", "--matrix", "--workflow", "--json", "--strict", "--out")
    assert all(flag in help_text for flag in flags)
    args = build_parser().parse_args(["jobs.json", "--gate", "gate", "--required", "build"])
    assert args.inputs == [Path("jobs.json")] and args.gate == "gate" and args.required == ["build"]
    assert not (args.json or args.strict or args.matrix)
    assert args.out is None and args.workflow is None
    target = work / "nested" / "rollup.json"
    argv = [*BASE, "--json", "--strict", flagged]
    assert _invoke([*argv, "--out", target], 1) == ""
    assert target.read_text(encoding="utf-8") == _invoke(argv, 1)
    assert _invoke([*BASE, "--out", target, clean], 0) == ""
    assert target.read_text(encoding="utf-8") == _invoke([*BASE, clean], 0)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ci-rollup-dst-", dir=root) as raw:
        work = Path(raw)
        clean = _dst_happy(work)
        flagged = _dst_flags(work)
        _dst_unverified(work)
        _dst_matrix()
        _dst_shapes(work)
        seen: set[str] = set()
        for seed in range(MODEL_SEEDS):
            seen |= _dst_model(seed)
        assert seen == set(RUN_STATUSES), seen
        _dst_faults(work, clean, flagged)
        _dst_cli(work, clean, flagged)


if __name__ == "__main__":
    raise SystemExit(main())
