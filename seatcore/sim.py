from __future__ import annotations

import json
import math
import random
import sys
import tempfile
from pathlib import Path
from typing import Any

from seatcore._sim_adversarial import exercise_adversarial
from seatcore._sim_containment import check_containment_suite
from seatcore._sim_counterfactual import check_counterfactual_suite
from seatcore._sim_harness_config import check_harness_config
from seatcore._sim_safety_cassette import (
    SAFETY_CASSETTE_GROUPS,
    SAFETY_CASSETTE_SEEDS,
    exercise_safety_cassette,
)
from seatcore._sim_sampler_replay import check_sampler_replay_suite
from seatcore.agent_system import detect_agent_system_trial, load_agent_system_bundle
from seatcore.chain import (
    GENESIS_HASH,
    MAX_JSON_DEPTH,
    compute_entry_hash,
    compute_entry_hmac,
    match_entry_hash,
    parse_strict_json,
    verify_event_row_chain,
)
from seatcore.cooperbench import (
    anchor_cooperbench_epoch,
    detect_ecosystem,
    find_hunk_overlaps,
    infer_comms_mode,
    load_bespoke_holdout_messages,
    load_cooperbench_bundle,
    parse_unified_diff_hunks,
)
from seatcore.io import parse_iso_epoch, parse_jsonl_tolerant, read_regular_text
from seatcore.openrouter import fetch_openrouter_json, is_valid_api_token

_SEEDS = (17, 29, 43)


def _check_chain_scenarios() -> None:
    e1 = {"seq": 1, "kind": "msg", "seat": "p1", "prev_hash": GENESIS_HASH}
    e1["entry_hash"] = compute_entry_hash(e1)
    e1["hmac"] = compute_entry_hmac(e1["entry_hash"], "secret-k")
    mode, prev, has_mac, err = verify_event_row_chain(e1, 1, GENESIS_HASH, None, False, True, "secret-k")
    assert mode is True and prev == e1["entry_hash"] and has_mac is True and err is None
    tampered = dict(e1, kind="spoof")
    _, _, _, terr = verify_event_row_chain(tampered, 1, GENESIS_HASH, None, False, True, "secret-k")
    assert terr is not None and "mismatch" in terr
    matched, merr = match_entry_hash(
        {"seq": 1, "text": "\u2014", "prev_hash": GENESIS_HASH},
        compute_entry_hash({"seq": 1, "text": "\u2014", "prev_hash": GENESIS_HASH}, ensure_ascii=True),
    )
    assert matched is not None and merr is None


def _check_strict_json_guards() -> None:
    try:
        parse_strict_json('{"a": 1, "a": 2}')
    except ValueError:
        pass
    else:
        raise AssertionError("expected duplicate key rejection")
    try:
        parse_strict_json('{"x": NaN}')
    except ValueError:
        pass
    else:
        raise AssertionError("expected NaN rejection")
    deep: object = 1
    for _ in range(MAX_JSON_DEPTH + 2):
        deep = [deep]
    raw = json.dumps(deep)
    try:
        parse_strict_json(raw)
    except ValueError:
        pass
    else:
        raise AssertionError("expected depth bound error")


def _check_openrouter_token_validation() -> None:
    assert is_valid_api_token("sk-or-v1-abc123")
    assert not is_valid_api_token("")
    assert not is_valid_api_token("sk-or bad")
    assert not is_valid_api_token('sk-or"quote')
    data, err = fetch_openrouter_json("https://openrouter.ai/api/v1/credits", "bad token")
    assert data is None and err is not None and "invalid token format" in err


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _check_io_helpers(seed: int) -> None:
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as raw_dir:
        root = Path(raw_dir)
        path = root / "events.jsonl"
        values = [{"seq": index} for index in range(4)]
        rng.shuffle(values)
        lines = [json.dumps(value) for value in values]
        lines.extend(["not-json", "[]", ""])
        _write_text(path, "\n".join(lines))
        rows, bad_lines, error = parse_jsonl_tolerant(path, root=root)
        assert len(rows) == 4 and bad_lines == 2 and error is None
        empty = root / "empty.jsonl"
        empty.write_bytes(b"")
        assert parse_jsonl_tolerant(empty, root=root) == ([], 0, None)
        assert parse_jsonl_tolerant(root / "missing.jsonl", root=root) == ([], 0, "missing")
        utc = parse_iso_epoch("2026-11-29T05:58:40")
        zulu = parse_iso_epoch("2026-11-29T05:58:40Z")
        offset = parse_iso_epoch("2026-11-29T00:58:40-05:00")
        assert utc == zulu == offset
        assert parse_iso_epoch(True) is None
        assert parse_iso_epoch(math.nan) is None
        assert parse_iso_epoch(math.inf) is None
        assert parse_iso_epoch(1_795_931_920) == 1_795_931_920.0


def _make_marker_trials(root: Path) -> list[Path]:
    trials = [
        root / name
        for name in (
            "artifacts_events",
            "artifacts_messages",
            "attribution",
            "patches",
            "details",
            "task_name",
            "task_path",
            "manifest",
            "event",
        )
    ]
    for trial in trials:
        trial.mkdir()
    _write_text(trials[0] / "artifacts/logs/cooperbench/events.jsonl", "")
    _write_text(trials[1] / "artifacts/logs/cooperbench/messages.jsonl", "")
    _write_text(trials[2] / "verifier/seat-attribution.json", "{}")
    _write_text(trials[3] / "verifier/patches/agent1.patch", "")
    _write_text(trials[4] / "verifier/details.json", '{"merge_ok": true}')
    _write_text(trials[5] / "config.json", '{"task_name": "CooperBench-demo"}')
    _write_text(trials[6] / "config.json", '{"task": {"path": "/work/cooperbench/demo"}}')
    _write_text(trials[7] / "artifacts/manifest.json", '[{"source": "/logs/cooperbench/events.jsonl"}]')
    event = {"kind": "send", "data": {"id": "m1"}}
    _write_text(trials[8] / "verifier/events.jsonl", json.dumps(event))
    return trials


def _check_marker_routes(seed: int) -> None:
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as raw_dir:
        root = Path(raw_dir)
        trials = _make_marker_trials(root)
        rng.shuffle(trials)
        for trial in trials:
            assert detect_ecosystem(trial) == "cooperbench"
        olam = root / "olam"
        _write_text(olam / "verifier/events.jsonl", '{"kind": "send", "method": "x", "ok": true, "data": {}}')
        _write_text(olam / "verifier/details.json", '{"reward": 0}')
        _write_text(olam / "config.json", '{"task": {"path": "/work/olam/demo"}}')
        (olam / "seats/agent1").mkdir(parents=True)
        assert detect_ecosystem(olam) is None


def _check_empty_event_logs(seed: int) -> None:
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as raw_dir:
        root = Path(raw_dir)
        for name, seats, expected in (("silent", 2, "silent"), ("solo", 1, "solo")):
            trial = root / name
            _write_text(trial / "verifier/events.jsonl", "")
            _write_text(trial / "verifier/details.json", '{"merge_ok": true}')
            for seat in range(seats):
                (trial / f"seats/agent{seat + 1}").mkdir(parents=True)
            bundle = load_cooperbench_bundle(trial)
            assert bundle["events"] == [] and bundle["events_error"] is None
            assert bundle["events_bad_lines"] == 0 and bundle["comms_mode"] == expected
        assert infer_comms_mode(root, details={"comms_mode": "talk"}, n_seats=1, event_rows=[]) == "talk"
        rows = [{"kind": "send", "data": {"id": "x"}}]
        rng.shuffle(rows)
        assert infer_comms_mode(root, details={}, n_seats=2, event_rows=rows) == "talk"
        task_dir = root / "task"
        _write_text(task_dir / "task.toml", 'mode = "talk"\n')
        config = {"task": {"path": str(task_dir)}}
        assert infer_comms_mode(root, details={}, n_seats=2, event_rows=[], config_doc=config) == "talk"


def _check_epoch_anchors(seed: int) -> None:
    rng = random.Random(seed)
    events: list[dict[str, Any]] = [
        {"kind": "send", "t": 10.0, "data": {"id": "a"}},
        {"kind": "send", "t": 20.0, "data": {"id": "b"}},
        {"kind": "send", "t": 30.0, "data": {"id": "c"}},
    ]
    rng.shuffle(events)
    messages = {
        "a": {"timestamp": 1_010.0},
        "b": {"timestamp": 1_020.0},
        "c": {"timestamp": 9_999.0},
    }
    anchor, source = anchor_cooperbench_epoch(events, messages, 500.0)
    assert anchor == 1_000.0 and source == "messages_exact"
    ordered = sorted(events, key=lambda row: row["t"])
    epochs = [anchor + row["t"] for row in ordered]
    assert epochs == sorted(epochs) and epochs[1] - epochs[0] == 10.0
    assert anchor_cooperbench_epoch(events, {}, 500.0, {"agent1": [1_010.0]}) == (1_000.0, "atif_coop_steps")
    assert anchor_cooperbench_epoch(events, {}, 500.0) == (500.0, "execution_start")
    assert anchor_cooperbench_epoch(events, {}, None) == (None, "none")


def _check_diff_hunks(seed: int) -> None:
    rng = random.Random(seed)
    first = "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -10,3 +10,3 @@\n-old\n+new\n"
    second = "diff --git a/b.txt b/b.txt\n--- a/b.txt\n+++ b/b.txt\n@@ -2 +2 @@\n-old\n+new\n"
    new_file = "diff --git a/new.txt b/new.txt\n--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,2 @@\n+one\n+two\n"
    parts = [first, second, new_file]
    rng.shuffle(parts)
    parsed = parse_unified_diff_hunks("".join(parts))
    assert parsed == {"a.txt": ((10, 3),), "b.txt": ((2, 1),), "new.txt": ((0, 0),)}
    adjacent: dict[str, dict[str, tuple[tuple[int, int], ...]]] = {
        "a": {"a.txt": ((10, 3),)},
        "b": {"a.txt": ((13, 2),)},
    }
    assert find_hunk_overlaps(adjacent) == []
    overlap: dict[str, dict[str, tuple[tuple[int, int], ...]]] = {
        "b": {"a.txt": ((12, 1),)},
        "a": {"a.txt": ((10, 3),)},
    }
    assert find_hunk_overlaps(overlap) == [
        {"file": "a.txt", "seats": ["a", "b"], "ranges": [[10, 13], [12, 13]]}
    ]


def _check_holdout_messages(seed: int) -> None:
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as raw_dir:
        root = Path(raw_dir)
        _write_text(root / "artifacts/app/tools/holdout.py", "marker = True\n")
        rows = [
            {"wall": 2.0, "seat": "agent-2", "text": "second"},
            {"wall": math.nan, "seat": "agent-1"},
            {"wall": 1.0, "seat": "agent-1", "text": "first"},
            {"wall": math.inf, "seat": "agent-2"},
            {"wall": True, "seat": "agent-2"},
        ]
        rng.shuffle(rows)
        _write_text(root / "verifier/messages.jsonl", "\n".join(json.dumps(row) for row in rows))
        board = [{"event": "holdout_start", "ts": 100.0}]
        output = load_bespoke_holdout_messages(root, board, 500.0)
        assert [row["text"] for row in output] == ["first", "second"]
        assert [row["ts"] for row in output] == [101.0, 102.0]
        assert output[0]["sender_seat"] == "agent-1" and output[0]["source"] == "holdout_messages"
        (root / "artifacts/app/tools/holdout.py").unlink()
        assert load_bespoke_holdout_messages(root, [], 500.0) == []
        fallback = load_bespoke_holdout_messages(root, [{"event": "holdout_start"}], 500.0)
        assert [row["ts"] for row in fallback] == [501.0, 502.0]


def _check_agent_system(seed: int) -> None:
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as raw_dir:
        root = Path(raw_dir)
        for topology in ("swarm", "legion"):
            trial = root / topology
            names = ["worker-1", "worker-2"]
            rng.shuffle(names)
            refs = [{"trajectory_path": f"{name}/trajectory.json"} for name in names]
            refs.append({"trajectory_path": "../escape/trajectory.json"})
            unified = {"steps": [{"observation": {"results": [{"subagent_trajectory_ref": refs}]}}]}
            _write_text(trial / "agent/trajectory.json", json.dumps(unified))
            if topology == "legion":
                result = {"system_info": {"name": "legion"}, "system_result": {"agents": {}}}
                _write_text(trial / "result.json", json.dumps(result))
            else:
                assert detect_ecosystem(trial) == "agent_system"
            for name in names:
                _write_text(trial / f"agent/{name}/trajectory.json", '{"schema_version":"ATIF-v1.0","steps":[]}')
            post = {"username": names[0], "raw": "hello", "created_at": 1}
            _write_text(trial / "system/board/posts.jsonl", json.dumps(post))
            _write_text(trial / "system/board/unknown.jsonl", '{"value": 1}\nnot-json')
            outside = root / f"outside-{topology}.jsonl"
            _write_text(outside, '{"username":"escape","raw":"bad"}')
            (trial / "system/board/escape.jsonl").symlink_to(outside)
            rewards = {name: rng.random() for name in names}
            if topology == "legion":
                for name, reward in rewards.items():
                    path = trial / f"system/grading/step-1/{name}/reward.json"
                    _write_text(path, json.dumps({"reward": reward}))
            bundle = load_agent_system_bundle(trial)
            assert detect_agent_system_trial(trial) and detect_ecosystem(trial) == "agent_system"
            assert bundle["system_name"] == ("legion" if topology == "legion" else None)
            assert [agent["name"] for agent in bundle["agents"]] == ["worker-1", "worker-2"]
            assert all(agent["trajectory"] is not None and agent["error"] is None for agent in bundle["agents"])
            assert len(bundle["events"]) == 2 and bundle["events_bad_lines"] == 1
            assert sum(event["recognized"] for event in bundle["events"]) == 1
            assert any("symlink" in error for error in bundle["errors"])
            assert any("unsafe agent trajectory" in error for error in bundle["errors"])
            assert bundle == load_agent_system_bundle(trial)
            actual = {grade["worker"]: grade["reward"] for grade in bundle["grades"]}
            assert actual == (rewards if topology == "legion" else {})
            external = root / f"external-{topology}"
            external.mkdir()
            linked = root / f"linked-{topology}"
            (linked / "system").mkdir(parents=True)
            (linked / "system/chat").symlink_to(external, target_is_directory=True)
            assert not detect_agent_system_trial(linked)


def _check_symlink_fail_closed(seed: int) -> None:
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as raw_dir:
        root = Path(raw_dir)
        trial = root / "trial"
        outside = root / "outside"
        outside.mkdir()
        payload = outside / f"events-{rng.randrange(1000)}.jsonl"
        payload.write_text('{"kind": "send", "data": {}}\n', encoding="utf-8")
        linked_file = trial / "verifier/events.jsonl"
        linked_file.parent.mkdir(parents=True)
        linked_file.symlink_to(payload)
        rows, bad_lines, error = parse_jsonl_tolerant(linked_file, root=trial)
        assert rows == [] and bad_lines == 0 and error is not None and "symlink" in error
        linked_file.unlink()
        linked_dir = trial / "artifacts/logs/cooperbench"
        linked_dir.parent.mkdir(parents=True)
        linked_dir.symlink_to(outside, target_is_directory=True)
        linked_ancestor = linked_dir / payload.name
        text, ancestor_error = read_regular_text(linked_ancestor, root=trial)
        assert text is None and ancestor_error is not None and "symlink" in ancestor_error
        assert parse_jsonl_tolerant(linked_ancestor, root=trial)[2] is not None


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    assert not args or args == ["check"]
    _check_chain_scenarios()
    _check_strict_json_guards()
    _check_openrouter_token_validation()
    for seed in _SEEDS:
        _check_io_helpers(seed)
        _check_marker_routes(seed)
        _check_empty_event_logs(seed)
        _check_epoch_anchors(seed)
        _check_diff_hunks(seed)
        _check_holdout_messages(seed)
        _check_agent_system(seed)
        _check_symlink_fail_closed(seed)
        exercise_adversarial(seed)
    for seed in SAFETY_CASSETTE_SEEDS:
        exercise_safety_cassette(seed)
    check_counterfactual_suite()
    check_containment_suite()
    check_sampler_replay_suite()
    harness_summary = check_harness_config()
    print(
        "seatcore.sim check: 12 scenario groups passed; 9 new groups replayed on 3 seeds; "
        f"{SAFETY_CASSETTE_GROUPS} safety and cassette groups replayed on {len(SAFETY_CASSETTE_SEEDS)} seeds."
    )
    print(harness_summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
