from __future__ import annotations

import argparse
import json
import os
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


def _root(path: Path) -> Path:
    absolute = path.absolute()
    if len(absolute.parts) > 256 or ".." in absolute.parts:
        raise ValueError(f"unsupported path: {path}")
    if any(part.is_symlink() for part in (absolute, *absolute.parents)):
        raise ValueError(f"symlink in path: {path}")
    return absolute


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
        if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= limit:
            raise ValueError(f"missing, unsafe or oversized file: {name}")
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
        if not 0 < len(data) <= limit:
            raise ValueError(f"file size changed: {name}")
        target = work / name
        target.write_bytes(data)
        digests[name] = replay_checkpoint.file_sha256(target)
    return digests


def _object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must be a JSON object")
    return value


def _reward(work: Path, summary: dict[str, Any]) -> float | None:
    path = work / "reward.json"
    saved = summary.get("reward")
    if not path.exists() and saved is None:
        return None
    recorded = replay._reward_value(saved)
    if recorded is None or not path.is_file() or replay._reward_value(_object(path).get("reward")) != recorded:
        raise ValueError("missing or invalid reward, or disagreement with summary.json")
    if summary.get("chain_ok") is False or summary.get("error"):
        raise ValueError("summary reports an invalid run with a score")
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
    modules = {name: replay_checkpoint.file_sha256(builder.RUNTIME_DIR / name) for name in builder.VERIFIER_MODULES}
    inputs = {"modules": modules, "config": builder.verifier_config(content, mode),
              "seed": content.seed_files, "hidden": content.hidden_files, "gates": content.gates_py}
    return sha256_text(canon(inputs))


def prepare(source: Path, out: Path) -> dict[str, Any]:
    source, out = _root(source), _root(out)
    if source.is_relative_to(out) or out.is_relative_to(source) or os.path.lexists(out):
        raise ValueError("--out must be new and outside the source")
    with TemporaryDirectory(prefix=".rs-prepare-", dir=out.parent) as raw:
        work = Path(raw)
        digests = _snapshot(source, work)
        summary = _object(work / "summary.json")
        reward = _reward(work, summary)
        rows = replay._rows(work)
        content, mode, config = _identity(rows, summary)
        base = _check_bundle(work, rows, content)
        (work / "task.json").write_text(canon({**asdict(content), "mode": mode}) + "\n", encoding="utf-8")
        parsed, parsed_mode = replay._task(work)
        report = {
            "schema": 1, "task": content.name, "mode": mode, "source": str(source), "out": str(out),
            "source_sha256": digests, "event_head": rows[-1]["entry_hash"], "base": base,
            "config_sha256": config, "recorded_reward": reward,
            "task_sha256": replay_checkpoint.file_sha256(work / "task.json"),
            "current_verifier_sha256": _verifier(parsed, parsed_mode), "historical_verifier_sha256": None,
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
    parser.add_argument("--json", action="store_true", help="print the provenance record as JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = prepare(args.source, args.out)
    except (OSError, RuntimeError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        parser.error(str(exc) or type(exc).__name__)
    print(canon(result) if args.json else f"Prepared {result['out']} ({result['baseline_status']}). {result['interpretation']}")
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


def run_dst(root: Path) -> None:
    seed = 26121733
    source, rows = _dst_source(root, seed)
    before = {key: (source / key).read_bytes() for key in LIMITS}
    out = root / "recovered"
    report = prepare(source, out)
    _dst_render_parity(root, out)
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
