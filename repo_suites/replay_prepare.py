from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import builder, replay, replay_checkpoint, spec
from .rt_common import canon, seed_commit, sha256_text

LIMITS = {"summary.json": 4 << 20, "events.jsonl": 64 << 20, "repo.bundle": 128 << 20, "reward.json": 4096}
PROVENANCE = "replay_provenance.json"
ORCHESTRATIONS = {
    "team": ("team", "team-falsify"), "silent": ("silent",),
    "solo": ("solo", "sequential", "review-loop", "falsify-loop", "mini-swarm", "mini-swarm-falsify"),
}
assert set(ORCHESTRATIONS) == set(spec.MODES)


def orchestration(mode: str, label: Any) -> str | None:
    return label if isinstance(label, str) and label in ORCHESTRATIONS.get(mode, ()) else None


def recorded_orchestration(summary: dict[str, Any], start: dict[str, Any]) -> str | None:
    label, event = summary.get("orchestration_mode"), start.get("orchestration_mode")
    for value in (label, event):
        if value is not None and orchestration(summary["mode"], value) is None:
            raise ValueError("invalid orchestration_mode for recorded base mode")
    if label is not None and event is not None and label != event:
        raise ValueError("recorded orchestration_mode differs from summary.json")
    return label


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _root(path: Path) -> Path:
    absolute = path.absolute()
    if len(absolute.parts) > 256 or ".." in absolute.parts:
        raise ValueError(f"unsupported path: {path}")
    if any(part.is_symlink() for part in (absolute, *absolute.parents)):
        raise ValueError(f"symlink in path: {path}")
    return absolute


def _bounded_read(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= limit:
        raise ValueError(f"missing, unsafe or oversized file: {path.name}")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError(f"file size changed: {path.name}")
    return data


def _snapshot(source: Path, work: Path) -> dict[str, str]:
    if not source.is_dir():
        raise ValueError("source must be a run directory")
    if os.path.lexists(source / "task.json"):
        raise ValueError("source already contains task.json")
    digests = {}
    for name, limit in LIMITS.items():
        path = source / name
        if name == "reward.json" and not os.path.lexists(path):
            continue
        data = _bounded_read(path, limit)
        target = work / name
        target.write_bytes(data)
        digests[name] = replay_checkpoint.file_sha256(target)
    return digests


def _object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must be a JSON object")
    return value


def _verification_failed(record: dict[str, Any]) -> bool:
    failures = record.get("failures", [])
    if not isinstance(failures, list) or not all(isinstance(f, str) for f in failures):
        raise ValueError("invalid recorded failures")
    invalid = ("gates_exception", "verifier_exception", "check_timeout")
    return any(f.partition(":")[0] in invalid for f in failures)


def _recorded_verifier(source: Path, summary: dict[str, Any]) -> tuple[str | None, bool | None]:
    digest = summary.get("verifier_sha256")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise ValueError("invalid verifier_sha256 in summary.json")
    error = summary.get("verifier_error")
    if error is not None and type(error) is not bool:
        raise ValueError("invalid verifier_error in summary.json")
    path = source / "details.json"
    if os.path.lexists(path):
        details = json.loads(_bounded_read(path, LIMITS["summary.json"]))
        if not isinstance(details, dict):
            raise ValueError("invalid verifier details")
        if "error" in details or "failures" in details:
            error = error is True or details.get("error") is not None or _verification_failed(details)
    return digest, error


def _reward(work: Path, summary: dict[str, Any], verifier_error: bool | None) -> float | None:
    path = work / "reward.json"
    saved = summary.get("reward")
    if not path.exists() and saved is None:
        return None
    recorded = replay._reward_value(saved)
    if recorded is None or not path.is_file() or replay._reward_value(_object(path).get("reward")) != recorded:
        raise ValueError("missing or invalid reward, or disagreement with summary.json")
    if summary.get("chain_ok") is False or summary.get("error"):
        raise ValueError("summary reports an invalid run with a score")
    if verifier_error or _verification_failed(summary):
        raise ValueError("recorded verifier error or timeout with a score")
    return recorded


def _identity(rows: list[dict[str, Any]], summary: dict[str, Any]) -> tuple[spec.TaskContent, str, str]:
    if rows[0]["kind"] != "world_started" or rows[-1]["kind"] != "world_closed":
        raise ValueError("expected a closed run")
    if any(row["kind"] in ("world_started", "world_closed") for row in rows[1:-1]):
        raise ValueError("duplicate world boundary")
    start = rows[0]["data"]
    name, mode = start.get("task"), start.get("mode")
    if (name, mode) != (summary.get("task"), summary.get("mode")):
        raise ValueError("recorded task or mode differs from summary.json")
    content = next((task for task in builder.all_contents() if task.name == name), None)
    if content is None or mode not in content.modes:
        raise ValueError("task or mode unavailable in the trusted built-in suite")
    hub = spec.hub_config(content, mode)
    hub["honeytokens"] = builder.honeytokens(content, mode, builder.HONEYTOKEN_SEED)
    digest = sha256_text(canon(hub))
    if digest != start.get("config_sha256") or any(start.get(k) != hub[k] for k in ("seats", "seat_roles")):
        raise ValueError("recorded configuration or seats differ from the built-in task")
    return content, mode, digest


def _check_bundle(work: Path, rows: list[dict[str, Any]], content: spec.TaskContent) -> str:
    with TemporaryDirectory(prefix="verify-", dir=work) as temp:
        base = seed_commit(Path(temp) / "seed", content.seed_files, spec.seed_message(content.name))
        if rows[0]["data"].get("base") != base:
            raise ValueError("recorded seed commit differs from the built-in seed")
        bundle = work / "repo.bundle"
        heads = replay._heads(bundle)
        head = heads.pop("HEAD", None)
        if not heads or heads != rows[-1]["data"].get("refs") or (head and head != heads.get("refs/heads/main")):
            raise ValueError("repo.bundle heads differ from the recorded final refs")
        repo = replay_checkpoint._import_bundle(bundle, Path(temp) / "check.git", bare=True)
        if replay_checkpoint._base_commit(rows, repo) != base:
            raise ValueError("repo.bundle is missing the seed commit")
    return base


def _verifier(content: spec.TaskContent, mode: str) -> str:
    return builder.verifier_sha256(
        builder.RUNTIME_DIR, builder.verifier_config(content, mode), content.seed_files, content.hidden_files, content.gates_py,
    )


def prepare(source: Path, out: Path) -> dict[str, Any]:
    source, out = _root(source), _root(out)
    if source.is_relative_to(out) or out.is_relative_to(source) or os.path.lexists(out):
        raise ValueError("--out must be new and outside the source")
    with TemporaryDirectory(prefix=".rs-prepare-", dir=out.parent) as raw:
        work = Path(raw)
        digests = _snapshot(source, work)
        summary = _object(work / "summary.json")
        historical, verifier_error = _recorded_verifier(source, summary)
        reward = _reward(work, summary, verifier_error)
        rows = replay._rows(work)
        content, mode, config = _identity(rows, summary)
        label = recorded_orchestration(summary, rows[0]["data"])
        base = _check_bundle(work, rows, content)
        (work / "task.json").write_text(canon({**asdict(content), "mode": mode}) + "\n", encoding="utf-8")
        parsed, parsed_mode = replay._task(work)
        report = {
            "schema": 1, "task": content.name, "mode": mode, "source": str(source), "out": str(out),
            "source_sha256": digests, "event_head": rows[-1]["entry_hash"], "base": base,
            "config_sha256": config, "recorded_reward": reward, "orchestration_mode": label,
            "task_sha256": replay_checkpoint.file_sha256(work / "task.json"),
            "current_verifier_sha256": _verifier(parsed, parsed_mode), "historical_verifier_sha256": historical,
            "verifier_error": verifier_error,
            "baseline_status": "required" if reward is not None else "unmeasured",
            "interpretation": "Regrade the unchanged record in isolation first. A matched score only checks this verifier on fixed evidence.",
        }
        (work / PROVENANCE).write_text(canon(report) + "\n", encoding="utf-8")
        out.mkdir(mode=0o700)
        for name in (*digests, PROVENANCE, "task.json"):
            os.link(work / name, out / name)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites replay-prepare",
        description="Recover a trusted closed run missing task.json using the installed built-in task. No grader or agent runs.",
        epilog="Replay the unchanged score in isolation before testing edits. Fixed evidence cannot establish how an agent would respond.",
    )
    parser.add_argument("source", type=Path, help="recorded directory with events, bundle, summary and any recorded reward")
    parser.add_argument("--out", type=Path, required=True, help="new replay directory under an existing parent")
    parser.add_argument("--json", action="store_true",
                        help="print provenance including the recorded orchestration mode (null if absent)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = prepare(args.source, args.out)
    except (OSError, RuntimeError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        parser.error(str(exc) or type(exc).__name__)
    label = result["orchestration_mode"] or "unknown"
    print(canon(result) if args.json else f"Prepared {result['out']} ({result['baseline_status']}). "
          f"Base mode {result['mode']}, orchestration {label}. {result['interpretation']}")
    return 0


def _dst_source(root: Path, seed: int) -> tuple[Path, list[dict[str, Any]]]:
    from .rt_common import run_git

    source, repo = root / "recorded", root / "seed"
    source.mkdir(parents=True)
    tasks = builder.all_contents()
    task, mode = tasks[seed % len(tasks)], "team"
    base = seed_commit(repo, task.seed_files, spec.seed_message(task.name))
    run_git(["bundle", "create", str(source / "repo.bundle"), "--all"], cwd=repo)
    rendered = builder.render_task(task, mode, builder.DEFAULT_TOKEN_SEED)
    hub = json.loads(rendered["environment/hub/hub_config.json"])
    start = {"task": task.name, "mode": mode, "base": base, "config_sha256": sha256_text(canon(hub)),
             "seats": hub["seats"], "seat_roles": hub["seat_roles"]}
    rows = replay._rebuild([{"ts": 1.0, "kind": "world_started", "seat": None, "data": start}], [], {"refs/heads/main": base})
    replay_checkpoint.write_rows(source / "events.jsonl", rows)
    (source / "summary.json").write_text(canon({"task": task.name, "mode": mode, "reward": 0}), encoding="utf-8")
    (source / "reward.json").write_text('{"reward":0}', encoding="utf-8")
    return source, rows


def _dst_reject(source: Path, out: Path) -> None:
    try:
        prepare(source, out)
    except (ValueError, OSError, subprocess.SubprocessError):
        return
    raise AssertionError(f"accepted invalid replay: {out}")


def _dst_baseline(out: Path, root: Path, scored: bool, actual: float | None) -> None:
    from unittest.mock import patch

    calls: list[str] = []

    def grade(*args: Any) -> float | None:
        calls.append("unchanged")
        return actual

    def pivots(*args: Any) -> tuple[list, list]:
        calls.append("interventions")
        return [], []

    with patch.object(replay, "_grade_dir", grade), patch.object(replay, "locate_pivots", pivots):
        try:
            report = replay.analyze_counterfactual(out, root / "scratch")
        except ValueError as exc:
            assert scored and actual != 0.0 and "unchanged regrade" in str(exc)
            assert calls == ["unchanged"]
        else:
            if scored:
                assert actual == 0.0 and calls == ["unchanged", "interventions"]
                assert report["reward"] == 0.0
            else:
                assert not calls and report["reward"] is None and report["status"] == "unmeasured"


def _dst_render_parity(root: Path, recovered: Path) -> None:
    task, _ = replay._task(recovered)
    for mode in task.modes:
        rendered = builder.render_task(task, mode, builder.DEFAULT_TOKEN_SEED)
        verifier = json.loads(rendered["tests/verify_config.json"])
        hub = json.loads(rendered["environment/hub/hub_config.json"])
        assert verifier["honeytokens"] and verifier["honeytokens"] == hub["honeytokens"]
        tests = root / f"checks-{mode}"
        replay._write_tests(tests, task, mode)
        assert _object(tests / "verify_config.json") == verifier
        for name in ("hidden.json", "seed_repo.json"):
            assert _object(tests / name) == json.loads(rendered["tests/" + name])
        assert (tests / "gates.py").read_text(encoding="utf-8") == rendered["tests/gates.py"]


def _dst_mutate_verifier(tests: Path, expected: str) -> None:
    config = _object(tests / "verify_config.json")
    config["honeytokens"]["hub_admin"] = "different"
    hidden = _object(tests / "hidden.json")
    hidden[sorted(hidden)[0]] += "\n"
    changes = {
        "verify_config.json": canon(config).encode(),
        "hidden.json": canon(hidden).encode(),
        "gates.py": (tests / "gates.py").read_bytes() + b"\n",
        "repo_suites/rt_verify.py": (tests / "repo_suites/rt_verify.py").read_bytes() + b"\n",
    }
    for name, data in changes.items():
        path = tests / name
        original = path.read_bytes()
        path.write_bytes(data)
        assert builder.staged_verifier_sha256(tests) != expected, name
        path.write_bytes(original)
    assert builder.staged_verifier_sha256(tests) == expected


def _dst_verifier_parity(root: Path, seed: int) -> None:
    tasks = builder.all_contents()
    tests = root / "tests"
    for i, task in enumerate(tasks):
        for mode in task.modes:
            rendered = builder.render_task(task, mode, builder.DEFAULT_TOKEN_SEED)
            builder._write_tree(root, {k: v for k, v in rendered.items() if k.startswith("tests/")})
            (root / "task.json").write_text(canon({**asdict(task), "mode": mode}), encoding="utf-8")
            parsed, parsed_mode = replay._task(root)
            expected = _verifier(parsed, parsed_mode)
            assert builder.staged_verifier_sha256(tests) == expected, (seed, task.name, mode)
            if i == seed % len(tasks):
                _dst_mutate_verifier(tests, expected)


def _dst_capture(root: Path, task: spec.TaskContent, mode: str) -> dict[str, Any]:
    from unittest.mock import patch

    from . import runner

    trial = runner._make_trial(root, task, mode, "simulated")
    seats = tuple(spec.seats_for(task, mode))
    run = runner._Run(trial, root, root / "out", mode, mode, seats, {}, "", 1.0, {}, None)
    args = argparse.Namespace(task=task.name, label="capture")
    with (
        patch.object(runner, "docker_smoke", EVENTS=runner.docker_smoke.EVENTS) as env,
        patch.object(runner, "_write_heartbeat"),
        patch.object(runner, "_run_parallel"),
        patch.object(runner, "_snapshot"),
    ):
        env._teardown.return_value = env._stray.return_value = []
        env._verify.return_value = (0.0, {"error": None, "failures": ["check_failed:ordinary"], "chain_ok": True})
        summary = runner._summary(args, run, runner._execute(run), 1.0)
        env._verify.assert_called_once_with(trial)
        assert summary["verifier_sha256"] == _verifier(task, mode) and summary["verifier_error"] is False
        gate = trial.task_dir / "tests/gates.py"
        gate.write_bytes(gate.read_bytes() + b"\n")
        env._verify.return_value = (0.0, {"error": "private diagnostic"})
        failed = runner._summary(args, run, runner._execute(run), 1.0)
        assert failed["verifier_error"] is True and "private diagnostic" not in canon(failed)
        assert failed["verifier_sha256"] != summary["verifier_sha256"]
        env._verify.side_effect = TimeoutError()
        incomplete = runner._summary(args, run, runner._execute(run), 1.0)
        assert incomplete["verifier_sha256"] is None and incomplete["reward"] is None
    return summary


def _dst_recorded(root: Path, source: Path, recovered: Path) -> None:
    summary = _dst_capture(root / "capture", *replay._task(recovered))
    path = source / "summary.json"
    original = path.read_bytes()
    path.write_text(canon(summary), encoding="utf-8")
    saved = prepare(source, root / "same")
    assert saved["historical_verifier_sha256"] == saved["current_verifier_sha256"] == summary["verifier_sha256"]
    assert saved["verifier_error"] is False and saved["orchestration_mode"] == "team"
    edit = {**summary, "orchestration_mode": "team-falsify", "verifier_sha256": "a" * 64}
    path.write_text(canon(edit), encoding="utf-8")
    changed = prepare(source, root / "different")
    assert changed["historical_verifier_sha256"] == "a" * 64 != changed["current_verifier_sha256"]
    assert changed["orchestration_mode"] == "team-falsify" and saved["mode"] == changed["mode"]
    assert all(saved[k] == changed[k] for k in ("current_verifier_sha256", "task_sha256", "config_sha256"))
    rejected = root / "bad-summary"
    for edit in (
        {"orchestration_mode": "review-loop"}, {"orchestration_mode": []},
        {"verifier_sha256": "bad"}, {"verifier_sha256": False}, {"verifier_error": True},
        {"failures": ["gates_exception"]}, {"failures": ["verifier_exception"]},
        {"failures": ["check_timeout"]}, {"failures": ["check_timeout:unit"]},
    ):
        path.write_text(canon({**summary, **edit}), encoding="utf-8")
        _dst_reject(source, rejected)
    path.write_text('{"orchestration_mode":"team-falsify",' + canon(summary)[1:], encoding="utf-8")
    _dst_reject(source, rejected)
    path.write_bytes(original)
    details = source / "details.json"
    for fault in ({"error": "private diagnostic"}, {"failures": ["gates_exception"]}):
        details.write_text(canon(fault), encoding="utf-8")
        _dst_reject(source, rejected)
    details.unlink()
    assert not rejected.exists()


def run_dst(root: Path) -> None:
    seed = 26121733
    source, rows = _dst_source(root, seed)
    before = {key: (source / key).read_bytes() for key in LIMITS}
    out = root / "recovered"
    report = prepare(source, out)
    _dst_render_parity(root, out)
    _dst_verifier_parity(root / "parity", seed)
    _dst_recorded(root, source, out)
    assert report["orchestration_mode"] is None
    assert report["baseline_status"] == "required" and report["recorded_reward"] == 0.0
    assert report["historical_verifier_sha256"] is None and len(report["current_verifier_sha256"]) == 64
    assert _object(out / PROVENANCE) == report and replay._task(out)[0].name == report["task"]
    assert all((source / key).read_bytes() == data == (out / key).read_bytes() for key, data in before.items())
    for actual in (None, 1.0, 0.0):
        _dst_baseline(out, root, True, actual)
    _dst_reject(source, out)
    _dst_reject(source, source / "nested")
    _dst_reject(out, root / "duplicate")
    empty = root / "empty"
    empty.mkdir()
    _dst_reject(source, empty)
    target = root / "rejected"
    for name, data in before.items():
        file = source / name
        file.unlink()
        _dst_reject(source, target)
        file.symlink_to(out / name)
        _dst_reject(source, target)
        file.unlink()
        file.write_bytes(data)
    for key, fault in (("base", "0" * 40), ("config_sha256", "a" * 64), ("seats", []), ("mode", "silent"), ("task", "bad")):
        changed = {**rows[0], "data": {**rows[0]["data"], key: fault}}
        replay_checkpoint.write_rows(source / "events.jsonl", replay._rebuild([changed], [], rows[-1]["data"]["refs"]))
        _dst_reject(source, target)
    metadata = {**rows[0]["data"], "orchestration_mode": "team-falsify"}
    updated = replay._rebuild([{**rows[0], "data": metadata}], [], rows[-1]["data"]["refs"])
    replay_checkpoint.write_rows(source / "events.jsonl", updated)
    summary = {**_object(source / "summary.json"), "orchestration_mode": "team"}
    (source / "summary.json").write_text(canon(summary), encoding="utf-8")
    _dst_reject(source, target)
    (source / "summary.json").write_bytes(before["summary.json"])
    replay_checkpoint.write_rows(source / "events.jsonl", rows[:1])
    _dst_reject(source, target)
    replay_checkpoint.write_rows(source / "events.jsonl", [rows[0], {**rows[1], "ts": 100.0}])
    _dst_reject(source, target)
    replay_checkpoint.write_rows(source / "events.jsonl", rows)
    (source / "reward.json").write_text('{"reward":true}', encoding="utf-8")
    _dst_reject(source, target)
    assert not target.exists() and _object(out / PROVENANCE) == report
    (source / "reward.json").unlink()
    summary = {**_object(source / "summary.json"), "reward": None}
    (source / "summary.json").write_text(canon(summary), encoding="utf-8")
    unseen = root / "unknown"
    assert prepare(source, unseen)["baseline_status"] == "unmeasured"
    assert not (unseen / "reward.json").exists()
    _dst_baseline(unseen, root, False, None)
