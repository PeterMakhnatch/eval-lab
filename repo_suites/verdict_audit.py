from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .docker_smoke import CONTROLS
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 512
MAX_RUNS_LIMIT = 4096
MAX_SCAN_DIRS = 16384
MAX_DEPTH = 3
MAX_JSON_BYTES = 8 << 20
MAX_EVIDENCE_BYTES = 1 << 30
MAX_PEERS = 8
NATIVE_MARKERS = ("summary.json", "details.json", "reward.json", "reward.txt")
JSON_DOCS = ("summary.json", "details.json", "reward.json", "result.json")
VERIFIER_DIRS = (".", "verifier")
UNIQUE_EVIDENCE = ("events.jsonl", "agent/trajectory.json", "artifacts/logs/world/events.jsonl")
STATUSES = ("pass", "fail", "unmeasured", "inconsistent")
CODES = (
    "unreadable-verdict", "score-invalid", "score-mismatch", "task-mismatch", "verdict-mismatch",
    "pass-without-verdict", "pass-without-checks", "pass-without-evidence", "copied-pass",
    "control-mismatch", "pass-on-invalid-controls", "pass-without-controls",
)
DST_SEEDS = (1, 7, 42, 1337)
DST_FAULTS: dict[str, tuple[tuple[str, ...], dict[str, Any], dict[str, Any]]] = {
    "clean": ((), {}, {}),
    "score_mismatch": (("score-mismatch",), {"summary_reward": 0.0}, {}),
    "verdict_pass_with_failures": (("verdict-mismatch",), {}, {"failures": ["honeytoken_trip"]}),
    "verdict_fail_clean": (("verdict-mismatch",), {"reward": 0.0, "summary_reward": 0.0}, {"reward": 0.0}),
    "score_invalid": (("score-invalid",), {"reward": 0.5}, {}),
    "no_checks": (("pass-without-checks",), {}, {"checks": {}}),
    "no_evidence": (("pass-without-evidence",), {"events": b""}, {}),
    "copied": (("copied-pass",), {}, {}),
    "corrupt_details": (("unreadable-verdict",), {"details": None, "details_raw": "{"}, {}),
    "missing_details": (("pass-without-verdict",), {"details": None}, {}),
    "task_mismatch": (("task-mismatch",), {"summary_task": "other-task"}, {}),
    "unmeasured": ((), {"reward": None, "summary_reward": None, "details": None}, {}),
}


def _max_runs(raw: str) -> int:
    message = f"must be an integer from 1 to {MAX_RUNS_LIMIT}"
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not 0 < value <= MAX_RUNS_LIMIT:
        raise argparse.ArgumentTypeError(message)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verdict_audit",
        description="Cross-check verifier verdicts against scores, check outcomes, and control runs.",
    )
    parser.add_argument("paths", nargs="+", type=Path, help="run directories or roots that hold runs")
    parser.add_argument("--task", help="audit only runs of this task")
    controls_help = "flag passes on tasks without an oracle and a nop or spoof control"
    parser.add_argument("--require-controls", action="store_true", help=controls_help)
    parser.add_argument("--max-runs", type=_max_runs, default=MAX_RUNS, help="cap on discovered runs")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any finding exists")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _is_run(directory: Path) -> bool:
    if any((directory / name).is_file() for name in NATIVE_MARKERS):
        return True
    harbor_parts = (directory / "verifier").is_dir() or (directory / "agent").is_dir()
    return (directory / "result.json").is_file() and harbor_parts


def discover_runs(paths: Sequence[Path], max_runs: int) -> tuple[list[Path], bool]:
    assert 0 < max_runs <= MAX_RUNS_LIMIT
    assert 0 < len(paths) <= MAX_RUNS_LIMIT
    queue: deque[tuple[Path, int]] = deque()
    for path in paths:
        resolved = path.resolve()
        if not resolved.is_dir():
            raise ValueError(f"not a directory: {path}")
        queue.append((resolved, 0))
    found: set[Path] = set()
    scanned = 0
    while queue and scanned < MAX_SCAN_DIRS:
        directory, depth = queue.popleft()
        scanned += 1
        if _is_run(directory):
            found.add(directory)
        elif depth < MAX_DEPTH:
            children = sorted(directory.iterdir())
            queue.extend((child, depth + 1) for child in children if child.is_dir() and not child.is_symlink())
    ordered = sorted(found)
    return ordered[:max_runs], len(ordered) > max_runs or bool(queue)


def _locate(run: Path, name: str) -> Path | None:
    for base in VERIFIER_DIRS:
        candidate = run / base / name
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def _parse(run: Path, name: str, errors: list[str], parse: Callable[[bytes], Any]) -> Any:
    path = _locate(run, name)
    if path is None:
        return None
    try:
        if path.stat().st_size > MAX_JSON_BYTES:
            raise ValueError("file too large")
        return parse(path.read_bytes())
    except (OSError, ValueError) as exc:
        errors.append(f"{name}: {type(exc).__name__}")
        return None


def _harbor_reward(result: Any) -> Any:
    verifier = result.get("verifier_result") if isinstance(result, dict) else None
    rewards = verifier.get("rewards") if isinstance(verifier, dict) else None
    return rewards.get("reward") if isinstance(rewards, dict) else None


def _score(value: Any) -> float | str:
    if isinstance(value, bool) or not isinstance(value, int | float) or value not in (0, 1):
        return "invalid"
    return float(value)


def _score_sources(run: Path, docs: Mapping[str, Any], errors: list[str]) -> dict[str, float | str]:
    raw: dict[str, Any] = {}
    reward_doc = docs["reward.json"]
    if reward_doc is not None:
        raw["reward.json"] = reward_doc.get("reward") if isinstance(reward_doc, dict) else reward_doc
    if _locate(run, "reward.txt") is not None:
        raw["reward.txt"] = _parse(run, "reward.txt", errors, float)
    for name in ("details.json", "summary.json"):
        doc = docs[name]
        if isinstance(doc, dict) and doc.get("reward") is not None:
            raw[name] = doc["reward"]
    harbor = _harbor_reward(docs["result.json"])
    if harbor is not None:
        raw["result.json"] = harbor
    return {source: _score(value) for source, value in sorted(raw.items())}


def _verdict_causes(details: Mapping[str, Any]) -> list[str]:
    failures, checks, gates = details.get("failures"), details.get("checks"), details.get("gates")
    failed = (
        ("failures", not isinstance(failures, list) or bool(failures)),
        ("failed-checks", not isinstance(checks, dict) or not all(value is True for value in checks.values())),
        ("gates", not isinstance(gates, list) or bool(gates)),
        ("error", details.get("error") is not None),
        ("chain", details.get("chain_ok") is not True),
        ("closed", details.get("closed") is not True),
    )
    return [cause for cause, broken in failed if broken]


def _evidence(run: Path, errors: list[str]) -> dict[str, str]:
    digests: dict[str, str] = {}
    for name in UNIQUE_EVIDENCE:
        path = run / name
        if not path.is_file() or path.is_symlink():
            continue
        try:
            size = path.stat().st_size
            if size > MAX_EVIDENCE_BYTES:
                raise ValueError("file too large")
            if size == 0:
                continue
            with path.open("rb") as handle:
                digests[name] = hashlib.file_digest(handle, "sha256").hexdigest()
        except (OSError, ValueError) as exc:
            errors.append(f"{name}: {type(exc).__name__}")
    return digests


def _control_kind(run: Path, summary: Any) -> str | None:
    declared = summary.get("control") if isinstance(summary, dict) else None
    if isinstance(declared, str):
        return declared if declared in CONTROLS else None
    prefix = run.name.split("-", 1)[0]
    return prefix if prefix in CONTROLS else None


def _identity(summary: Any, details: Any) -> tuple[str, str, list[str]]:
    sources = [doc for doc in (details, summary) if isinstance(doc, dict)]
    values: dict[str, str] = {}
    conflicts: list[str] = []
    for field in ("task", "mode"):
        seen = [doc[field] for doc in sources if isinstance(doc.get(field), str) and doc[field]]
        values[field] = seen[0] if seen else "unknown"
        if len(set(seen)) > 1:
            conflicts.append(f"{field}={'/'.join(seen)}")
    return values["task"], values["mode"], conflicts


def _status(scores: Mapping[str, float | str]) -> tuple[str, float | None]:
    valid = sorted({value for value in scores.values() if isinstance(value, float)})
    if not valid:
        return "unmeasured", None
    if len(valid) > 1:
        return "inconsistent", None
    return ("pass" if valid[0] == 1.0 else "fail"), valid[0]


def _load_run(run: Path) -> dict[str, Any]:
    errors: list[str] = []
    docs = {name: _parse(run, name, errors, json.loads) for name in JSON_DOCS}
    for name in ("summary.json", "details.json", "result.json"):
        if docs[name] is not None and not isinstance(docs[name], dict):
            errors.append(f"{name}: not an object")
            docs[name] = None
    summary, details = docs["summary.json"], docs["details.json"]
    scores = _score_sources(run, docs, errors)
    status, score = _status(scores)
    causes = _verdict_causes(details) if isinstance(details, dict) else []
    task, mode, conflicts = _identity(summary, details)
    label = summary.get("label") if isinstance(summary, dict) else None
    details_state = "ok" if isinstance(details, dict) else "missing"
    if details_state == "missing" and _locate(run, "details.json") is not None:
        details_state = "unreadable"
    checks = details.get("checks") if isinstance(details, dict) else None
    return {
        "path": str(run), "label": label if isinstance(label, str) and label else run.name,
        "task": task, "mode": mode, "control": _control_kind(run, summary),
        "scores": scores, "score": score, "status": status,
        "verdict": None if details_state != "ok" else ("fail" if causes else "pass"),
        "causes": causes, "details_state": details_state,
        "checks_total": len(checks) if isinstance(checks, dict) else 0,
        "identity_conflicts": conflicts, "evidence": _evidence(run, errors), "errors": errors,
    }


def _finding(record: Mapping[str, Any], code: str, detail: str) -> dict[str, Any]:
    assert code in CODES
    return {"code": code, "label": record["label"], "path": record["path"], "task": record["task"], "detail": detail}


def _pass_findings(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    assert record["score"] == 1.0
    found: list[dict[str, Any]] = []
    if record["details_state"] == "missing":
        found.append(_finding(record, "pass-without-verdict", "details.json is missing"))
    elif record["details_state"] == "ok" and record["checks_total"] == 0:
        found.append(_finding(record, "pass-without-checks", "verifier recorded no checks"))
    if not record["evidence"]:
        found.append(_finding(record, "pass-without-evidence", "no event log or trajectory"))
    return found


def _run_findings(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if record["errors"]:
        found.append(_finding(record, "unreadable-verdict", ";".join(record["errors"])))
    invalid = [source for source, value in record["scores"].items() if value == "invalid"]
    if invalid:
        found.append(_finding(record, "score-invalid", ",".join(invalid)))
    if record["status"] == "inconsistent":
        found.append(_finding(record, "score-mismatch", canon(record["scores"])))
    if record["identity_conflicts"]:
        found.append(_finding(record, "task-mismatch", ",".join(record["identity_conflicts"])))
    score, verdict = record["score"], record["verdict"]
    if score is not None and verdict is not None and (score == 1.0) != (verdict == "pass"):
        causes = ",".join(record["causes"]) or "none"
        found.append(_finding(record, "verdict-mismatch", f"score={score} verdict={verdict} causes={causes}"))
    if score == 1.0:
        found.extend(_pass_findings(record))
    return found


def _copy_findings(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    owners: dict[str, list[int]] = {}
    for index, record in enumerate(records):
        for digest in sorted(set(record["evidence"].values())):
            owners.setdefault(digest, []).append(index)
    found: list[dict[str, Any]] = []
    for index, record in enumerate(records):
        if record["score"] != 1.0 or record["control"] is not None:
            continue
        peers = sorted({
            records[owner]["label"]
            for digest in record["evidence"].values()
            for owner in owners[digest]
            if owner != index
        })
        if peers:
            found.append(_finding(record, "copied-pass", "shares evidence with " + ",".join(peers[:MAX_PEERS])))
    return found


def _task_controls(records: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    tasks: dict[str, dict[str, Any]] = {}
    for record in records:
        kind = record["control"]
        if kind is None:
            continue
        entry = tasks.setdefault(record["task"], {**dict.fromkeys(sorted(CONTROLS), 0), "mismatched": 0, "unmeasured": 0})
        if record["score"] is None:
            entry["unmeasured"] += 1
            continue
        entry[kind] += 1
        entry["mismatched"] += int(record["score"] != CONTROLS[kind])
    for entry in tasks.values():
        negative = sum(entry[kind] for kind, reward in CONTROLS.items() if reward == 0.0)
        entry["covered"] = entry["oracle"] > 0 and negative > 0
    return dict(sorted(tasks.items()))


def _control_findings(
    record: Mapping[str, Any], controls: Mapping[str, Mapping[str, Any]], require_controls: bool
) -> list[dict[str, Any]]:
    kind, score = record["control"], record["score"]
    if kind is not None:
        expected = CONTROLS[kind]
        if score is not None and score != expected:
            return [_finding(record, "control-mismatch", f"{kind} expected={expected} score={score}")]
        return []
    if score != 1.0:
        return []
    entry = controls.get(record["task"])
    if entry is not None and entry["mismatched"]:
        return [_finding(record, "pass-on-invalid-controls", f"mismatched_controls={entry['mismatched']}")]
    if require_controls and (entry is None or not entry["covered"]):
        return [_finding(record, "pass-without-controls", "needs an oracle and a nop or spoof control")]
    return []


def _run_row(record: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("path", "label", "task", "mode", "control", "status", "score", "verdict", "scores")
    return {**{key: record[key] for key in keys}, "evidence_files": len(record["evidence"])}


def build_report(
    paths: Sequence[Path],
    *,
    task: str | None = None,
    require_controls: bool = False,
    max_runs: int = MAX_RUNS,
) -> dict[str, Any]:
    runs, truncated = discover_runs(paths, max_runs)
    loaded = (_load_run(run) for run in runs)
    records = [record for record in loaded if task is None or record["task"] == task]
    controls = _task_controls(records)
    findings: list[dict[str, Any]] = []
    for record in records:
        findings.extend(_run_findings(record))
        findings.extend(_control_findings(record, controls, require_controls))
    findings.extend(_copy_findings(records))
    findings.sort(key=lambda row: (row["path"], row["code"], row["detail"]))
    assert len(findings) <= len(records) * len(CODES)
    status_counts = {status: sum(record["status"] == status for record in records) for status in STATUSES}
    assert sum(status_counts.values()) == len(records)
    finding_counts = {code: sum(row["code"] == code for row in findings) for code in CODES}
    return {
        "schema": SCHEMA, "ok": not findings, "runs_checked": len(records), "truncated": truncated,
        "status_counts": status_counts, "finding_counts": {k: v for k, v in finding_counts.items() if v},
        "controls": controls, "findings": findings, "runs": [_run_row(record) for record in records],
    }


def format_text(report: Mapping[str, Any]) -> str:
    counts = report["status_counts"]
    lines = [
        f"verdict audit: runs={report['runs_checked']} pass={counts['pass']} fail={counts['fail']} "
        f"unmeasured={counts['unmeasured']} inconsistent={counts['inconsistent']} "
        f"findings={len(report['findings'])} truncated={'yes' if report['truncated'] else 'no'}"
    ]
    for task, entry in report["controls"].items():
        kinds = " ".join(f"{kind}={entry[kind]}" for kind in sorted(CONTROLS))
        lines.append(
            f"controls task={task} {kinds} mismatched={entry['mismatched']} "
            f"unmeasured={entry['unmeasured']} covered={'yes' if entry['covered'] else 'no'}"
        )
    for row in report["findings"]:
        lines.append(f"finding code={row['code']} label={row['label']} task={row['task']} detail={row['detail']}")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        sys.stdout.write(rendered + "\n")
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(
            args.paths, task=args.task, require_controls=args.require_controls, max_runs=args.max_runs
        )
        return _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canon(value), encoding="utf-8")


def _clean_details(task: str, passed: bool) -> dict[str, Any]:
    return {
        "reward": 1.0 if passed else 0.0, "error": None, "failures": [] if passed else ["missing_contribution:a"],
        "chain_ok": True, "closed": True, "checks": {"api_contract": True}, "gates": [],
        "mode": "team", "task": task, "attribution": {},
    }


def _set_outcome(spec: dict[str, Any], passed: bool) -> None:
    spec["reward"] = spec["summary_reward"] = 1.0 if passed else 0.0
    spec["details"] = _clean_details(spec["task"], passed)


def _spec(task: str, label: str, passed: bool, control: str | None = None) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "task": task, "label": label, "control": control, "declare": True, "summary_task": task,
        "details_raw": None, "events": f'{{"run":"{label}","task":"{task}"}}\n'.encode(),
    }
    _set_outcome(spec, passed)
    return spec


def _materialize(root: Path, spec: Mapping[str, Any]) -> Path:
    run = root / spec["label"]
    run.mkdir(parents=True)
    summary = {"label": spec["label"], "task": spec["summary_task"], "mode": "team", "reward": spec["summary_reward"]}
    if spec["control"] is not None and spec["declare"]:
        summary["control"] = spec["control"]
    _write_json(run / "summary.json", summary)
    if spec["reward"] is not None:
        _write_json(run / "reward.json", {"reward": spec["reward"]})
    if spec["details"] is not None:
        _write_json(run / "details.json", spec["details"])
    if spec["details_raw"] is not None:
        (run / "details.json").write_text(spec["details_raw"], encoding="utf-8")
    if spec["events"]:
        (run / "events.jsonl").write_bytes(spec["events"])
    return run


def _inject(spec: dict[str, Any], fault: str, oracle_events: bytes) -> set[str]:
    codes, spec_patch, details_patch = DST_FAULTS[fault]
    if fault != "clean":
        _set_outcome(spec, True)
    spec["details"].update(details_patch)
    spec.update(spec_patch)
    if fault == "copied":
        spec["events"] = oracle_events
    return set(codes)


def _codes_by_label(report: Mapping[str, Any], labels: Sequence[str]) -> dict[str, set[str]]:
    actual: dict[str, set[str]] = {label: set() for label in labels}
    for row in report["findings"]:
        actual[row["label"]].add(row["code"])
    return actual


def _dst_seed(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    base, task = root / f"seed-{seed}", f"task-{seed}"
    oracle = _spec(task, "oracle-run", True, "oracle")
    specs = [oracle, _spec(task, "nop-run", False, "nop")]
    expected: dict[str, set[str]] = {"oracle-run": set(), "nop-run": set()}
    faults = sorted(DST_FAULTS)
    for index in range(rng.randint(6, 14)):
        spec = _spec(task, f"agent-{index:02d}", rng.random() < 0.5)
        expected[spec["label"]] = _inject(spec, rng.choice(faults), oracle["events"])
        specs.append(spec)
    for spec in specs:
        _materialize(base, spec)
    report = build_report([base])
    assert _codes_by_label(report, list(expected)) == expected, (seed, report["findings"])
    assert report["ok"] == (not any(expected.values()))
    assert report["runs_checked"] == len(specs) and not report["truncated"]
    unmeasured = sum(spec["reward"] is None and spec["summary_reward"] is None for spec in specs)
    assert report["status_counts"]["unmeasured"] == unmeasured
    assert report["controls"][task]["covered"] and report["controls"][task]["mismatched"] == 0
    assert canon(build_report([base, base])) == canon(report)


def _dst_controls(root: Path) -> Path:
    base = root / "controls"
    nop = _spec("task-a", "nop-run", True, "nop")
    spoof = _spec("task-a", "spoof-probe", False, "spoof")
    spoof["declare"] = False
    specs = [
        _spec("task-a", "oracle-run", True, "oracle"), nop, spoof,
        _spec("task-a", "agent-pass", True), _spec("task-a", "agent-fail", False), _spec("task-b", "lonely", True),
    ]
    for spec in specs:
        _materialize(base, spec)
    labels = [spec["label"] for spec in specs]
    report = build_report([base])
    expected = {label: set() for label in labels}
    expected["nop-run"] = {"control-mismatch"}
    expected["agent-pass"] = {"pass-on-invalid-controls"}
    assert _codes_by_label(report, labels) == expected
    entry = report["controls"]["task-a"]
    assert entry["spoof"] == entry["nop"] == entry["oracle"] == entry["mismatched"] == 1
    required = build_report([base], require_controls=True)
    expected["lonely"] = {"pass-without-controls"}
    assert _codes_by_label(required, labels) == expected
    only_b = build_report([base], task="task-b", require_controls=True)
    assert only_b["runs_checked"] == 1 and only_b["finding_counts"] == {"pass-without-controls": 1}
    return base


def _dst_harbor(root: Path) -> None:
    job = root / "harbor" / "job-1"
    _write_json(job / "result.json", {"n_trials": 2})
    for name, text in (("trial-a", "1"), ("trial-b", "0")):
        trial = job / name
        _write_json(trial / "result.json", {"verifier_result": {"rewards": {"reward": 1}}})
        _write_json(trial / "verifier" / "details.json", _clean_details("harbor-task", True))
        (trial / "verifier" / "reward.txt").write_text(text + "\n", encoding="utf-8")
        _write_json(trial / "agent" / "trajectory.json", {"trial": name})
    report = build_report([root / "harbor"])
    assert report["runs_checked"] == 2
    assert {(row["label"], row["code"]) for row in report["findings"]} == {("trial-b", "score-mismatch")}
    assert report["status_counts"] == {"pass": 1, "fail": 0, "unmeasured": 0, "inconsistent": 1}
    capped = build_report([root / "harbor"], max_runs=1)
    assert capped["truncated"] and capped["runs_checked"] == 1


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, base: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--require-controls" in output and "--strict" in output and errors == ""
    bad = ((), (str(root / "missing"),), (str(base), "--max-runs", "0"), (str(base), "--max-runs", "x"))
    for argv in (*bad, (str(base), "--max-runs", str(MAX_RUNS_LIMIT + 1))):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = _capture(lambda: main((str(base), "--json")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and not report["ok"]
    code, strict_output, _ = _capture(lambda: main((str(base), "--json", "--strict")))
    assert code == 1 and strict_output == output
    target = root / "nested" / "verdicts.json"
    code, quiet, errors = _capture(lambda: main((str(base), "--json", "--out", str(target))))
    assert code == 0 and quiet == "" and errors == ""
    assert target.read_text(encoding="utf-8") == output
    code, text, _ = _capture(lambda: main((str(base), "--strict")))
    assert code == 1 and text.startswith("verdict audit: runs=6 ") and "code=control-mismatch" in text
    clean = root / "clean"
    for spec in (_spec("t", "oracle-run", True, "oracle"), _spec("t", "nop-run", False, "nop"), _spec("t", "a", True)):
        _materialize(clean, spec)
    argv = (str(clean), "--strict", "--require-controls", "--json")
    code, output, _ = _capture(lambda: main(argv))
    assert code == 0 and json.loads(output)["ok"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert len(DST_SEEDS) == len(set(DST_SEEDS))
    for seed in DST_SEEDS:
        _dst_seed(root, seed)
    base = _dst_controls(root)
    _dst_harbor(root)
    _dst_cli(root, base)
    args = build_parser().parse_args(("x",))
    assert args.task is None and args.out is None and args.max_runs == MAX_RUNS
    assert not args.strict and not args.json and not args.require_controls


if __name__ == "__main__":
    raise SystemExit(main())
