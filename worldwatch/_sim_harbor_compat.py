from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from random import Random
from string import ascii_letters, digits
from typing import Any

from worldwatch._sim_cases import SimRun
from worldwatch.sim_fixture import iso_at, write_olam_trial

_STEP = "harbor-compat"
_SCHEMA = "worldwatch-harbor-compat/v1"
Capture = Callable[[list[str]], tuple[int, str, str, str]]
_ALIAS_FIELDS = (
    ("trial", "rollout"),
    ("trial_name", "rollout_name"),
    ("environment", "sandbox"),
    ("environment_type", "sandbox_type"),
    ("n_attempts", "n_samples"),
)


def _write(path: Path, value: dict[str, Any] | list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")), encoding="utf-8")


def _read(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _rename_aliases(value: dict[str, Any], mode: str) -> None:
    assert mode in ("v1", "v2", "dual")
    for old, new in _ALIAS_FIELDS:
        if old in value and mode != "v1":
            value[new] = value[old] if mode == "dual" else value.pop(old)


def _trajectory(trial: Path, seat: str) -> Path:
    return trial / "seats" / seat / "agent" / "trajectory.json"


def _write_job(job: Path, mode: str, name: str, seats: tuple[str, str], reward: float) -> Path:
    trial = job / ("rollouts" if mode == "v2" else "trials") / name
    t0 = 1_770_000_000.0
    write_olam_trial(trial, trial_name=name, seats=seats, reward=reward, t0=t0)
    meta: dict[str, Any] = {
        "trial": {"name": name},
        "trial_name": name,
        "environment": {"type": "docker"},
        "environment_type": "docker",
        "n_attempts": 1,
    }
    _rename_aliases(meta, mode)
    _write(job / "config.json", meta)
    cfg_path, res_path = trial / "config.json", trial / "result.json"
    cfg, result = _read(cfg_path), _read(res_path)
    _rename_aliases(cfg, mode)
    _rename_aliases(result, mode)
    _rename_aliases(result["config"], mode)
    if mode == "v2":
        result.pop("agent_execution")
        result["sandbox_setup"] = {"started_at": iso_at(t0), "finished_at": iso_at(t0 + 4)}
        for index, seat_result in enumerate(result["seat_results"]):
            seat_result.pop("agent_execution")
            seat_result["sandbox_setup"] = {
                "started_at": iso_at(t0 + index),
                "finished_at": iso_at(t0 + index + 2),
            }
    _write(cfg_path, cfg)
    _write(res_path, result)
    if mode == "v2":
        for seat in seats:
            path = _trajectory(trial, seat)
            traj = _read(path)
            traj["schema_version"] = "ATIF-v2.0"
            traj["seat"] = seat
            for step in traj["steps"]:
                assert len(traj["steps"]) == 2
                step["extra"] = {"worldwatch_compat": {"source": step.pop("source")}}
                step.update(sender=seat, recipient="agent", visibility="private", sandbox_id=f"box-{seat}")
            _write(path, traj)
    return trial


def _entry_state(root: Path, entry: Path) -> tuple[Any, ...]:
    st = entry.lstat()
    if entry.is_symlink():
        content: bytes | str | None = os.readlink(entry)
    elif entry.is_file():
        assert st.st_size < 1_000_000
        content = entry.read_bytes()
    else:
        assert entry.is_dir()
        content = None
    return (entry.relative_to(root).as_posix(), st.st_mode, st.st_mtime_ns, content)


def _snapshot(root: Path) -> tuple[tuple[Any, ...], ...]:
    items = [_entry_state(root, root)]
    if root.is_dir() and not root.is_symlink():
        for current, dirs, files in os.walk(root, followlinks=False):
            base = Path(current)
            assert len(items) < 512 and len(dirs) + len(files) < 128
            items.extend(_entry_state(root, base / name) for name in sorted(dirs + files))
    return tuple(sorted(items))


def _codes(report: dict[str, Any]) -> set[str]:
    findings = report.get("findings", [])
    assert isinstance(findings, list) and len(findings) < 256
    return {finding["code"] for finding in findings if isinstance(finding, dict) and "code" in finding}


def _capture_json(run: SimRun, case: str, path: Path, capture: Capture, strict: bool = False) -> tuple[int, str, dict[str, Any]]:
    argv = ["compat-check", str(path), "--json"]
    if strict:
        argv.append("--strict")
    before = _snapshot(path)
    status, stdout, stderr, exc = capture(argv)
    run.require(_STEP, f"{case}-read-only", _snapshot(path) == before)
    run.require(_STEP, f"{case}-no-stderr-or-exception", not stderr and not exc)
    try:
        report = json.loads(stdout)
    except ValueError:
        report = None
    run.require(_STEP, f"{case}-json-object", isinstance(report, dict))
    if not isinstance(report, dict):
        return status, stdout, {}
    run.require(_STEP, f"{case}-schema", report.get("schema") == _SCHEMA)
    run.require(_STEP, f"{case}-target", report.get("target") == str(path))
    run.require(_STEP, f"{case}-checked-files", isinstance(report.get("checked_files"), int) and report["checked_files"] > 0)
    findings = report.get("findings")
    structured = isinstance(findings, list) and all(
        isinstance(f, dict) and all(isinstance(f.get(k), str) for k in ("code", "severity", "path"))
        for f in findings
    )
    run.require(_STEP, f"{case}-findings-shape", structured)
    if structured:
        keys = [(f["path"], f["code"], f.get("detail", "")) for f in findings]
        run.require(_STEP, f"{case}-sorted-findings", keys == sorted(keys))
    return status, stdout, report


def _require_status(run: SimRun, case: str, status: int, report: dict[str, Any], expected: str, required_codes: set[str], strict: bool = False) -> None:
    intrinsic = int(expected == "incompatible")
    process = int(intrinsic != 0 or (strict and expected == "warn"))
    codes = _codes(report)
    run.require(_STEP, f"{case}-process-exit", status == process, str(status))
    run.require(_STEP, f"{case}-report-status", report.get("status") == expected, str(report.get("status")))
    run.require(_STEP, f"{case}-intrinsic-exit", report.get("exit_code") == intrinsic)
    run.require(_STEP, f"{case}-required-findings", required_codes <= codes, str(sorted(codes)))
    if expected == "ok":
        run.require(_STEP, f"{case}-no-findings", not codes, str(sorted(codes)))
    elif expected == "warn":
        run.require(_STEP, f"{case}-warnings-only", all(f.get("severity") == "warn" for f in report.get("findings", [])))
    else:
        matching = {f["code"] for f in report.get("findings", []) if f.get("severity") == "error"}
        run.require(_STEP, f"{case}-error-findings", required_codes <= matching, str(sorted(matching)))


def _audit(run: SimRun, case: str, path: Path, capture: Capture, expected: str, required_codes: set[str] | None = None) -> dict[str, Any]:
    status, stdout, report = _capture_json(run, case, path, capture)
    _require_status(run, case, status, report, expected, required_codes or set())
    replay_status, replay_stdout, replay = _capture_json(run, f"{case}-replay", path, capture)
    run.require(_STEP, f"{case}-deterministic-report-bytes", replay_status == status and replay_stdout == stdout and replay == report)
    return report


def _assert_mapping(run: SimRun, case: str, report: dict[str, Any], harbor: str, atif: str) -> None:
    run.require(_STEP, f"{case}-harbor-version", report.get("detected_harbor_versions") == [harbor])
    run.require(_STEP, f"{case}-atif-version", report.get("detected_atif_versions") == [atif])
    summary = report.get("mapping_summary", {})
    aliases = summary.get("aliases", {})
    fields = summary.get("fields", {})
    trajectories = summary.get("trajectories", {})
    for old, new in _ALIAS_FIELDS:
        key = f"{old} <-> {new}"
        run.require(_STEP, f"{case}-alias-{old}", aliases.get(key, 0) >= 1)
    run.require(_STEP, f"{case}-alias-directory", aliases.get("trials/ <-> rollouts/", 0) >= 1)
    run.require(_STEP, f"{case}-two-trajectories", trajectories.get(atif) == 2)
    run.require(_STEP, f"{case}-extension", summary.get("extension") == "extra.worldwatch_compat")
    for field in ("seat", "under_test", "model_info"):
        run.require(_STEP, f"{case}-preserved-{field}", fields.get(field, 0) >= 2)
    step_fields = ("source", "tool_calls", "observation") if atif == "v1" else (
        "sender", "recipient", "visibility", "sandbox_id", "tool_calls", "observation",
    )
    for field in step_fields:
        run.require(_STEP, f"{case}-preserved-{field}", fields.get(field, 0) >= 4)


def _require_step_digests(run: SimRun, case: str, report: dict[str, Any], trial: Path, seats: tuple[str, str], atif: str) -> None:
    expected: dict[str, list[Any]] = {}
    step_fields = ("source", "tool_calls", "observation") if atif == "v1" else (
        "sender", "recipient", "visibility", "sandbox_id", "tool_calls", "observation",
    )
    for seat in sorted(seats):
        steps = _read(_trajectory(trial, seat))["steps"]
        assert len(steps) == 2
        for step in steps:
            for field in step_fields:
                expected.setdefault(field, []).append(step[field])
            if atif == "v2":
                expected.setdefault("source", []).append(step["extra"]["worldwatch_compat"]["source"])
            expected.setdefault("v1.source", []).append("agent")
            expected.setdefault("v2.sender", []).append(seat)
    actual = report.get("mapping_summary", {}).get("field_digests", {})
    for field, values in expected.items():
        encoded = "".join(json.dumps(v, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n" for v in values)
        digest = hashlib.sha256(encoded.encode("ascii")).hexdigest()
        run.require(_STEP, f"{case}-preserved-content-{field}", actual.get(field) == digest)


def _check_modes(run: SimRun, root: Path, capture: Capture, name: str, seats: tuple[str, str], reward: float) -> dict[str, Any]:
    old, new, dual = root / "old", root / "new", root / "dual"
    old_trial = _write_job(old, "v1", name, seats, reward)
    new_trial = _write_job(new, "v2", name, seats, reward)
    _write_job(dual, "dual", name, seats, reward)
    old_report = _audit(run, "old", old, capture, "ok")
    new_report = _audit(run, "new", new, capture, "ok")
    dual_report = _audit(run, "dual", dual, capture, "warn", {"mixed-schema-job"})
    _assert_mapping(run, "old", old_report, "0.24-0.26", "v1")
    _assert_mapping(run, "new", new_report, "1.0", "v2")
    _require_step_digests(run, "old", old_report, old_trial, seats, "v1")
    _require_step_digests(run, "new", new_report, new_trial, seats, "v2")
    run.require(_STEP, "dual-both-harbor-versions", dual_report.get("detected_harbor_versions") == ["0.24-0.26", "1.0"])
    normal, normal_stdout, normal_report = _capture_json(run, "dual-normal", dual, capture)
    strict, strict_stdout, strict_report = _capture_json(run, "dual-strict", dual, capture, strict=True)
    _require_status(run, "dual-strict", strict, strict_report, "warn", {"mixed-schema-job"}, strict=True)
    run.require(_STEP, "strict-process-policy-only", normal == 0 and normal_stdout == strict_stdout and normal_report == strict_report == dual_report)
    clean_strict, _, clean_report = _capture_json(run, "old-strict", old, capture, strict=True)
    _require_status(run, "old-strict", clean_strict, clean_report, "ok", set(), strict=True)
    run.require(_STEP, "clean-strict-preserves-report", clean_report == old_report)
    for case, target, expected_exit in (("old", old, 0), ("dual", dual, 0), ("dual-strict", dual, 1)):
        argv = ["compat-check", str(target)] + (["--strict"] if case == "dual-strict" else [])
        before = _snapshot(target)
        status, stdout, stderr, exc = capture(argv)
        run.require(_STEP, f"{case}-human-exit", status == expected_exit and not stderr and not exc)
        run.require(_STEP, f"{case}-human-report", bool(stdout.strip()) and not stdout.lstrip().startswith("{"))
        run.require(_STEP, f"{case}-human-read-only", _snapshot(target) == before)
        if target == dual:
            run.require(_STEP, f"{case}-human-finding", "mixed-schema-job" in stdout)
    return {"old": old_report, "new": new_report, "dual": dual_report}


def _check_mutants(run: SimRun, root: Path, capture: Capture, rng: Random, name: str, seats: tuple[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    reports: dict[str, Any] = {}
    choices: dict[str, str] = {}
    alias = root / "alias-conflict"
    shutil.copytree(root / "dual", alias)
    config = _read(alias / "config.json")
    key, value = rng.choice((("rollout_name", name + "-other"), ("n_samples", 2), ("sandbox_type", "other")))
    choices["alias"] = key
    config[key] = value
    _write(alias / "config.json", config)
    reports["alias"] = _audit(run, "alias-conflict", alias, capture, "incompatible", {"lossy-alias-conflict"})
    strict_status, _, strict_report = _capture_json(run, "alias-conflict-strict", alias, capture, strict=True)
    _require_status(run, "alias-conflict-strict", strict_status, strict_report, "incompatible", {"lossy-alias-conflict"}, strict=True)
    run.require(_STEP, "strict-does-not-mask-conflict", strict_report == reports["alias"])
    missing = root / "missing-trajectory"
    shutil.copytree(root / "old", missing)
    missing_seat = rng.choice(seats)
    choices["missing"] = missing_seat
    _trajectory(missing / "trials" / name, missing_seat).unlink()
    reports["missing"] = _audit(run, "missing-trajectory", missing, capture, "incompatible", {"dropped-seat-lineage"})
    identity = root / "missing-identity"
    shutil.copytree(root / "new", identity)
    identity_seat = rng.choice(seats)
    choices["identity"] = identity_seat
    path = _trajectory(identity / "rollouts" / name, identity_seat)
    traj = _read(path)
    del traj["seat"]
    _write(path, traj)
    reports["identity"] = _audit(run, "missing-v2-identity", identity, capture, "incompatible", {"dropped-seat-lineage"})
    visibility = root / "visibility-conflict"
    shutil.copytree(root / "new", visibility)
    visibility_seat = rng.choice(seats)
    choices["visibility"] = visibility_seat
    path = _trajectory(visibility / "rollouts" / name, visibility_seat)
    traj = _read(path)
    step = rng.randrange(len(traj["steps"]))
    choices["visibility_step"] = str(step)
    traj["steps"][step]["extra"]["worldwatch_compat"]["visibility"] = "public"
    _write(path, traj)
    reports["visibility"] = _audit(run, "private-visibility-conflict", visibility, capture, "incompatible", {"lossy-alias-conflict"})
    return reports, choices


def _check_unknown_and_tasks(run: SimRun, root: Path, capture: Capture, name: str, seat: str) -> dict[str, Any]:
    unknown = root / "unknown"
    shutil.copytree(root / "old", unknown)
    path = _trajectory(unknown / "trials" / name, seat)
    traj = _read(path)
    traj["schema_version"] = "ATIF-v99.0"
    _write(path, traj)
    report = _audit(run, "unknown-version", unknown, capture, "incompatible", {"unsupported-schema-version"})
    tasks: dict[str, Any] = {"unknown": report}
    for label, section, harbor in (("task-old", "environment", "0.24-0.26"), ("task-new", "sandbox", "1.0")):
        task = root / label
        task.mkdir()
        (task / "task.toml").write_text(
            f'[metadata]\nname = "compat-task"\n[{section}]\nbuild_timeout_sec = 120.0\n', encoding="utf-8",
        )
        target = task / "task.toml" if section == "sandbox" else task
        task_report = _audit(run, label, target, capture, "ok")
        run.require(_STEP, f"{label}-version", task_report.get("detected_harbor_versions") == [harbor])
        tasks[label] = task_report
    dual_task = root / "task-dual" / "task.toml"
    dual_task.parent.mkdir()
    dual_task.write_text("[environment]\nbuild_timeout_sec = 120.0\n[sandbox]\nbuild_timeout_sec = 120.0\n", encoding="utf-8")
    tasks["task-dual"] = _audit(run, "task-dual", dual_task, capture, "warn", {"mixed-schema-job"})
    return tasks


def _check_symlinks(run: SimRun, root: Path, capture: Capture) -> dict[str, Any]:
    outside = root / "outside"
    _write(outside / "config.json", {"rollout_name": "unrelated", "n_samples": 1})
    _write(outside / "trial" / "result.json", {"rollout_name": "unrelated"})
    reports = {}
    for label, destination in (("file-link", outside / "config.json"), ("directory-link", outside / "trial")):
        job = root / label
        _write(job / "config.json", {"trial_name": "inside", "n_attempts": 1})
        link = job / "result.json" if label == "file-link" else job / "trials" / "escaped"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(destination, target_is_directory=destination.is_dir())
        before = _snapshot(outside)
        reports[label] = _audit(run, label, job, capture, "incompatible", {"symlink-escape"})
        run.require(_STEP, f"{label}-outside-unchanged", _snapshot(outside) == before)
        run.require(_STEP, f"{label}-outside-schema-not-read", reports[label].get("detected_harbor_versions") == ["0.24-0.26"])
    return reports


def _check_malformed_and_secret(run: SimRun, root: Path, rng: Random, capture: Capture) -> dict[str, Any]:
    reports: dict[str, Any] = {}
    for label, raw, expected_code in (
        ("duplicate", '{"trial_name":"one","trial_name":"two"}', "duplicate-json-key"),
        ("nonfinite", '{"trial_name":"one","reward":NaN}', "nonfinite-json-number"),
        ("overflow", '{"trial_name":"one","reward":1e999}', "nonfinite-json-number"),
    ):
        target = root / label
        target.mkdir()
        (target / "config.json").write_text(raw, encoding="utf-8")
        reports[label] = _audit(run, label, target, capture, "incompatible", {expected_code})
    token = "sk-" + "".join(rng.choice(ascii_letters + digits) for _ in range(48))
    gh_token = "ghp_" + "".join(rng.choice(ascii_letters + digits) for _ in range(36))
    safe = root / "credential-reference"
    _write(safe / "config.json", {"environment": {"env": {"OPENAI_API_KEY": "${OPENAI_API_KEY}"}}})
    reports["credential-reference"] = _audit(run, "credential-reference", safe, capture, "ok")
    leaked = root / "credential-inline"
    _write(leaked / "config.json", {"environment": {"env": {"OPENAI_API_KEY": token, "GITHUB_TOKEN": gh_token}}})
    reports["credential-inline"] = _audit(run, "credential-inline", leaked, capture, "incompatible", {"inline-secret"})
    for fmt in ([], ["--json"]):
        before = _snapshot(leaked)
        status, stdout, stderr, exc = capture(["compat-check", str(leaked), *fmt])
        label = "json" if fmt else "human"
        run.require(_STEP, f"secret-{label}-exit", status == 1 and not exc)
        run.require(_STEP, f"secret-{label}-redacted", all(secret not in text for secret in (token, gh_token) for text in (stdout, stderr, exc)))
        run.require(_STEP, f"secret-{label}-read-only", _snapshot(leaked) == before)
    return reports


def _check_direct_trajectories(run: SimRun, root: Path, capture: Capture, seat: str) -> dict[str, Any]:
    step = {
        "step_id": 1,
        "tool_calls": [{"tool_call_id": "c1", "function_name": "bash", "arguments": {"cmd": "echo ok"}}],
        "observation": {"results": [{"source_call_id": "c1", "content": "ok"}]},
    }
    bare = root / "standalone" / "bare.json"
    modern = root / "standalone" / "modern.json"
    _write(bare, [step])
    routed = dict(step, sender=seat, recipient="tool", visibility="private", sandbox_id=f"box-{seat}")
    _write(modern, {
        "schema_version": "ATIF-v2.0",
        "session_id": f"sess-{seat}",
        "seat": seat,
        "agent": {"name": "terminus-2", "version": "1.0.0"},
        "steps": [routed],
    })
    reports = {}
    for label, target, family, fields in (
        ("bare-v1", bare, "v1", ("tool_calls", "observation")),
        ("standalone-v2", modern, "v2", ("sender", "recipient", "visibility", "sandbox_id", "tool_calls", "observation")),
    ):
        report = _audit(run, label, target, capture, "ok")
        run.require(_STEP, f"{label}-detected", report.get("detected_atif_versions") == [family])
        run.require(_STEP, f"{label}-no-harbor-signals", report.get("detected_harbor_versions") == [])
        summary = report.get("mapping_summary", {})
        run.require(_STEP, f"{label}-single-trajectory", summary.get("trajectories") == {family: 1})
        expected_fields = {field: routed[field] for field in fields}
        if family == "v2":
            expected_fields.update({"v1.source": "agent", "v2.sender": seat})
        for field, value in expected_fields.items():
            content = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n"
            expected = hashlib.sha256(content.encode("ascii")).hexdigest()
            run.require(_STEP, f"{label}-preserved-{field}", summary.get("field_digests", {}).get(field) == expected)
        reports[label] = report
    return reports


def _check_layout_regressions(run: SimRun, root: Path, capture: Capture, seat: str, name: str) -> dict[str, Any]:
    flat = root / "flat-trial"
    write_olam_trial(flat, trial_name=name, seats=(seat,))
    (flat / "agent").mkdir()
    shutil.move(_trajectory(flat, seat), flat / "agent" / "trajectory.json")
    shutil.rmtree(flat / "seats")
    reports = {"flat": _audit(run, "single-seat-flat-trial", flat, capture, "ok")}
    run.require(_STEP, "flat-trial-v1-trajectory", reports["flat"].get("detected_atif_versions") == ["v1"])

    sidecar = root / "valid-sidecar"
    _write(sidecar / "config.json", {"trial_name": name})
    (sidecar / "stats.json").write_text("3.5", encoding="utf-8")
    (sidecar / "metadata.json").write_text('["note", {"score": 1}]', encoding="utf-8")
    reports["sidecar"] = _audit(run, "ordinary-json-sidecar", sidecar, capture, "ok")
    run.require(_STEP, "ordinary-json-sidecars-checked", reports["sidecar"].get("checked_files") == 3)
    bad = root / "invalid-sidecar"
    shutil.copytree(sidecar, bad)
    (bad / "stats.json").write_text('{"score": 1, "score": 2}', encoding="utf-8")
    reports["bad-sidecar"] = _audit(run, "duplicate-sidecar-key", bad, capture, "incompatible", {"duplicate-json-key"})
    run.require(_STEP, "duplicate-sidecar-finding-location", any(
        f.get("path") == "stats.json" and f.get("code") == "duplicate-json-key" for f in reports["bad-sidecar"].get("findings", [])
    ))

    nested = root / "nested-dual"
    _write(nested / "config.json", {"trial": {"trial_name": name}, "rollout": {"rollout_name": name}})
    reports["nested-dual"] = _audit(run, "nested-dual-equal", nested, capture, "warn", {"mixed-schema-job"})
    run.require(_STEP, "nested-dual-only-mixed-warning", _codes(reports["nested-dual"]) == {"mixed-schema-job"})
    conflict = root / "nested-conflict"
    _write(conflict / "config.json", {"trial": {"trial_name": name}, "rollout": {"rollout_name": name + "-other"}})
    reports["nested-conflict"] = _audit(run, "nested-dual-conflict", conflict, capture, "incompatible", {"lossy-alias-conflict"})
    return reports


def _canonical_evidence(report: dict[str, Any], root: Path) -> dict[str, Any]:
    findings = report.get("findings", [])
    normalized = []
    for f in findings:
        path = str(f.get("path", ""))
        path = "." if path == str(root) else path.replace(str(root) + os.sep, "")
        normalized.append((f.get("code"), f.get("severity"), path))
    return {
        "versions": [report.get("detected_harbor_versions"), report.get("detected_atif_versions")],
        "status": report.get("status"),
        "exit_code": report.get("exit_code"),
        "checked_files": report.get("checked_files"),
        "mapping_summary": report.get("mapping_summary"),
        "findings": normalized,
    }


def exercise_harbor_compat(run: SimRun, root: Path, rng: Random, capture_cli: Capture) -> None:
    run.scenarios += 1
    suffix = rng.randrange(10_000, 99_999)
    name = f"job-{suffix}"
    seats = (f"amber-{rng.randrange(10, 99)}", f"brisk-{rng.randrange(10, 99)}")
    reward = rng.randrange(1, 100) / 100.0
    reports = _check_modes(run, root, capture_cli, name, seats, reward)
    mutants, choices = _check_mutants(run, root, capture_cli, rng, name, seats)
    reports.update(mutants)
    reports.update(_check_unknown_and_tasks(run, root, capture_cli, name, rng.choice(seats)))
    reports.update(_check_symlinks(run, root, capture_cli))
    reports.update(_check_malformed_and_secret(run, root, rng, capture_cli))
    reports.update(_check_direct_trajectories(run, root, capture_cli, rng.choice(seats)))
    reports.update(_check_layout_regressions(run, root, capture_cli, rng.choice(seats), name))
    before = _snapshot(root)
    missing = root / "never-created"
    status, stdout, stderr, exc = capture_cli(["compat-check", str(missing), "--json"])
    run.require(_STEP, "invalid-path-usage-exit", status == 3 and not stdout and bool(stderr) and not exc)
    run.require(_STEP, "invalid-path-read-only", _snapshot(root) == before)
    for target in (root / "old", root / "new", root / "dual"):
        run.require(_STEP, f"{target.name}-control-still-clean", capture_cli(["compat-check", str(target), "--json"])[0] == 0)
    run.record("harbor-compat", {
        "name": name, "seats": seats, "reward": reward, "mutant_choices": choices,
        "reports": {case: _canonical_evidence(report, root) for case, report in sorted(reports.items())},
    })
