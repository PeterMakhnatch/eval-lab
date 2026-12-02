from __future__ import annotations

import copy
import hashlib
import json
import os
import random
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from typing import Any
from unittest.mock import patch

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

_UNICODE = ("snowman-☃", "emoji-🙂", "cjk-漢字", "combining-é", "quote-\"-\\")
_UNSAFE_REFS = (
    "../escape/trajectory.json",
    "/escape/trajectory.json",
    "agent\\worker-a\\trajectory.json",
    "worker-a\x00/trajectory.json",
)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_json(path: Path, value: Any) -> None:
    _write_text(path, json.dumps(value, ensure_ascii=False, allow_nan=False))


def _expect_json_rejection(text: str) -> None:
    try:
        parse_strict_json(text)
    except ValueError:
        return
    raise AssertionError(f"strict JSON accepted adversarial input: {text[:80]!r}")


def _nested_duplicate(rng: random.Random) -> str:
    depth = rng.randrange(2, 10)
    duplicate_at = rng.randrange(depth)
    key = rng.choice(("duplicate", "重複", "🙂"))
    payload = json.dumps({"leaf": rng.randrange(1000)}, ensure_ascii=False)
    encoded_key = json.dumps(key, ensure_ascii=False)
    for level in range(depth):
        if level == duplicate_at:
            payload = "{" + encoded_key + ":0," + encoded_key + ":" + payload + "}"
        else:
            payload = '{"level":' + payload + "}"
    return payload


def _check_strict_json(rng: random.Random) -> None:
    for _ in range(32):
        _expect_json_rejection(_nested_duplicate(rng))
    for token in ("NaN", "Infinity", "-Infinity"):
        raw = token
        for _ in range(rng.randrange(8)):
            raw = "[" + raw + "]"
        _expect_json_rejection(raw)
    leaf = rng.choice(_UNICODE)
    value = {"value": leaf, "marker": "\ufeff"}
    raw = json.dumps(value, ensure_ascii=False)
    assert parse_strict_json(" \n" + raw + "\t\r") == value
    _expect_json_rejection(raw + " garbage")
    _expect_json_rejection(raw + "\n" + raw)
    _expect_json_rejection("\ufeff" + raw)

    for literal, escaped in (('"a"', r'"\u0061"'), ('"🙂"', r'"\ud83d\ude42"')):
        assert parse_strict_json("{" + escaped + ":0}") == {json.loads(literal): 0}
        for first, second in ((literal, escaped), (escaped, literal)):
            _expect_json_rejection("{" + first + ":0," + second + ":1}")

    array: Any = leaf
    obj: Any = leaf
    for _ in range(MAX_JSON_DEPTH):
        array = [array]
        obj = {"value": obj}
    for exact, excessive in ((array, [array]), (obj, {"value": obj})):
        assert parse_strict_json(json.dumps(exact, ensure_ascii=False)) == exact
        _expect_json_rejection(json.dumps(excessive, ensure_ascii=False))


def _make_chain(rng: random.Random) -> tuple[list[dict[str, Any]], str]:
    secret = f"secret-{rng.randrange(1_000_000)}"
    rows: list[dict[str, Any]] = []
    previous = GENESIS_HASH
    ascii_parity = rng.randrange(2)
    for seq in range(1, rng.randrange(4, 8) + 1):
        row: dict[str, Any] = {
            "seq": seq,
            "kind": "msg",
            "seat": f"seat-{seq}",
            "prev_hash": previous,
            "payload": {"text": rng.choice(_UNICODE) + "-é", "values": [seq, rng.random()]},
        }
        encoded = json.dumps(row, ensure_ascii=seq % 2 == ascii_parity, sort_keys=True, separators=(",", ":"))
        row["entry_hash"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        row["hmac"] = compute_entry_hmac(row["entry_hash"], secret)
        previous = row["entry_hash"]
        rows.append(row)
    return rows, secret


def _verify_rows(rows: list[dict[str, Any]], key: str | None) -> tuple[list[str], str]:
    assert 1 <= len(rows) <= 16
    mode: bool | None = None
    previous = GENESIS_HASH
    has_hmac = False
    errors: list[str] = []
    for expected, row in enumerate(rows, 1):
        mode, previous, has_hmac, error = verify_event_row_chain(
            row, expected, previous, mode, has_hmac, True, key
        )
        if error is not None:
            errors.append(error)
    return errors, previous


def _expect_chain_error(rows: list[dict[str, Any]], key: str, marker: str) -> None:
    errors, _ = _verify_rows(rows, key)
    assert any(marker in error for error in errors), (marker, errors)


def _check_first_row_boundaries(first: dict[str, Any], secret: str) -> None:
    for seq in (True, 0, -1):
        row = dict(first, seq=seq)
        row["entry_hash"] = compute_entry_hash(row)
        row["hmac"] = compute_entry_hmac(row["entry_hash"], secret)
        errors, previous = _verify_rows([row], secret)
        assert len(errors) == 1 and "expected int seq=1" in errors[0], (seq, errors)
        assert previous == GENESIS_HASH

    missing = dict(first)
    del missing["entry_hash"]
    for row in (missing, *(dict(first, entry_hash=value) for value in (None, 0, True, []))):
        errors, previous = _verify_rows([row], secret)
        assert len(errors) == 1 and "malformed prev_hash/entry_hash" in errors[0], errors
        assert previous == GENESIS_HASH

    assert _verify_rows([first], None) == ([], first["entry_hash"])
    errors, previous = _verify_rows([first], f"wrong-{secret}")
    assert len(errors) == 1 and "hmac verification failed" in errors[0], errors
    assert previous == GENESIS_HASH


def _check_empty_hmac_key(first: dict[str, Any], seed: int) -> None:
    invariant = f"chain.empty_hmac_key_reports_error seed={seed} seq=1"
    try:
        errors, previous = _verify_rows([first], "")
    except AssertionError as exc:
        raise AssertionError(f"{invariant}: verifier raised AssertionError for a valid signed row") from exc
    assert len(errors) == 1 and previous == GENESIS_HASH, (invariant, errors, previous)


def _check_chain(rows: list[dict[str, Any]], secret: str, rng: random.Random) -> None:
    errors, previous = _verify_rows(rows, secret)
    assert errors == [] and previous == rows[-1]["entry_hash"]
    for row in rows:
        for ensure_ascii in (False, True):
            digest = compute_entry_hash(row, ensure_ascii=ensure_ascii)
            matched, error = match_entry_hash(row, digest)
            assert matched == digest and error is None
    _check_first_row_boundaries(rows[0], secret)
    for parity in (0, 1):
        index = rng.randrange(parity, len(rows), 2)
        row = rows[index]
        payload = dict(row["payload"], text=row["payload"]["text"].removesuffix("é") + "é")
        tampered = dict(row, payload=payload)
        errors, previous = _verify_rows([*rows[:index], tampered], secret)
        assert errors == [f"line {index + 1}: entry_hash mismatch"] and previous == row["prev_hash"]
        matched, error = match_entry_hash(tampered, row["entry_hash"])
        assert matched is None and error == "entry_hash mismatch"
    deleted = copy.deepcopy(rows)
    del deleted[rng.randrange(len(rows) - 1)]
    _expect_chain_error(deleted, secret, "expected int seq")
    reordered = copy.deepcopy(rows)
    reordered[0], reordered[1] = reordered[1], reordered[0]
    _expect_chain_error(reordered, secret, "expected int seq")
    broken = copy.deepcopy(rows)
    broken_index = rng.randrange(len(rows))
    old_previous = broken[broken_index]["prev_hash"]
    broken[broken_index]["prev_hash"] = GENESIS_HASH if old_previous != GENESIS_HASH else "1" * 64
    _expect_chain_error(broken, secret, "prev_hash mismatch")
    missing = copy.deepcopy(rows)
    del missing[rng.randrange(len(rows))]["hmac"]
    _expect_chain_error(missing, secret, "hmac")


def _trajectory_root(references: list[dict[str, str]]) -> dict[str, Any]:
    return {"steps": [{"observation": {"results": [{"subagent_trajectory_ref": references}]}}]}


def _build_agent_case(base: Path, seed: int) -> dict[str, Any]:
    rng = random.Random(seed)
    trial = base / "trial"
    outside = base / "outside"
    outside.mkdir(parents=True)
    references = [
        {"trajectory_path": "worker-a/trajectory.json", "agent": "worker-a"},
        {"trajectory_path": "agent/worker-b/trajectory.json", "agent": "worker-b"},
        {"trajectory_path": "worker-c/trajectory.json", "agent": "worker-c"},
        {"trajectory_path": "worker-b/trajectory.json", "agent": "worker-a"},
    ]
    references.extend({"trajectory_path": raw} for raw in _UNSAFE_REFS)
    rng.shuffle(references)
    _write_json(trial / "agent/trajectory.json", _trajectory_root(references))
    result = {
        "system_info": {"name": "adversarial"},
        "system_result": {"agents": {"worker-a": {"trajectory_path": "agent/worker-a/trajectory.json"}}},
    }
    _write_json(trial / "result.json", result)
    _write_json(trial / "agent/worker-a/trajectory.json", {"schema_version": "ATIF-v1.0", "steps": []})
    outside_trajectory = outside / "trajectory.json"
    _write_json(outside_trajectory, {"schema_version": "ATIF-v1.0", "steps": [{"secret": "outside"}]})
    linked_trajectory = trial / "agent/worker-b/trajectory.json"
    linked_trajectory.parent.mkdir(parents=True, exist_ok=True)
    linked_trajectory.symlink_to(outside_trajectory)
    _write_text(trial / "agent/worker-c/trajectory.json", "[]")
    lines = [
        json.dumps({"username": "worker-a", "raw": "valid", "created_at": 1}),
        "not-json",
        "[]",
        "",
    ]
    rng.shuffle(lines)
    _write_text(trial / "system/board/posts.jsonl", "\n".join(lines))
    corrupt = trial / "system/board/corrupt.jsonl"
    corrupt.write_bytes(b"\xff\xfe")
    outside_events = outside / "events.jsonl"
    _write_text(outside_events, '{"username":"escape","raw":"outside"}\n')
    (trial / "system/board/escape.jsonl").symlink_to(outside_events)
    (trial / "system/linked").symlink_to(outside, target_is_directory=True)
    assert detect_agent_system_trial(trial)
    bundle = load_agent_system_bundle(trial)
    assert bundle == load_agent_system_bundle(trial)
    return bundle


def _assert_agent_case(bundle: dict[str, Any]) -> None:
    assert bundle["system_name"] == "adversarial"
    agents = {agent["name"]: agent for agent in bundle["agents"]}
    assert sorted(agents) == ["worker-a", "worker-b", "worker-c"]
    assert agents["worker-a"]["trajectory"] == {"schema_version": "ATIF-v1.0", "steps": []}
    assert agents["worker-a"]["error"] is None
    assert agents["worker-b"]["trajectory"] is None
    assert "symlink" in agents["worker-b"]["error"]
    assert agents["worker-c"]["trajectory"] is None
    assert "root is not a JSON object" in agents["worker-c"]["error"]
    assert bundle["events_bad_lines"] == 2
    assert len(bundle["events"]) == 1 and bundle["events"][0]["seat"] == "worker-a"
    errors = "\n".join(bundle["errors"])
    for marker in (
        "../escape/trajectory.json",
        "/escape/trajectory.json",
        "agent\\worker-a\\trajectory.json",
        "unsafe agent trajectory reference",
        "conflicting agent trajectory references for worker-a",
        "system/board/escape.jsonl: symlink",
        "system/linked: symlink",
        "corrupt.jsonl is not valid UTF-8",
    ):
        assert marker in errors, (marker, errors)


def _check_non_dict_roots(base: Path) -> None:
    trial = base / "trial"
    _write_text(trial / "agent/trajectory.json", "[]")
    _write_text(trial / "result.json", '"not-an-object"')
    _write_text(trial / "system/board/posts.jsonl", '{"username":"worker-a"}\n')
    assert detect_agent_system_trial(trial)
    bundle = load_agent_system_bundle(trial)
    assert bundle["agents"] == [] and len(bundle["events"]) == 1
    errors = "\n".join(bundle["errors"])
    assert "result.json: root is not a JSON object" in errors
    assert "agent/trajectory.json: trajectory.json: root is not a JSON object" in errors


def _check_cyclic_agents_and_link(base: Path, rng: random.Random) -> None:
    trial = base / "trial"
    agent_dir = trial / "agent"
    names = ["worker-a", "worker-b"]
    rng.shuffle(names)
    first, second = names
    refs = {name: {"agent": name, "trajectory_path": f"{name}/trajectory.json"} for name in names}
    trajectories = {first: _trajectory_root([refs[second]]), second: _trajectory_root([refs[first]])}
    _write_json(agent_dir / "trajectory.json", _trajectory_root(list(refs.values())))
    for name in names:
        _write_json(agent_dir / refs[name]["trajectory_path"], trajectories[name])
    assert detect_agent_system_trial(trial)
    bundle = load_agent_system_bundle(trial)
    assert not bundle["errors"], bundle["errors"]
    assert [(a["name"], a["trajectory"], a["error"]) for a in bundle["agents"]] == [
        (name, trajectories[name], None) for name in sorted(names)
    ]

    outside = agent_dir.rename(base / "external-agents")
    agent_dir.symlink_to(outside, target_is_directory=True)
    assert not detect_agent_system_trial(trial)
    _write_json(trial / "result.json", {"system_result": {"agents": {first: refs[first]}}})
    linked = load_agent_system_bundle(trial)
    only, = linked["agents"]
    assert only["name"] == first and only["trajectory"] is None and "symlink" in only["error"]
    rejected = {error.partition(":")[0] for error in linked["errors"] if "symlink" in error}
    assert rejected == {"agent/trajectory.json", f"agent/{first}/trajectory.json"}, linked["errors"]


def _load_reversed_bundle(trial: Path) -> dict[str, Any]:
    native_scandir, native_iterdir = os.scandir, Path.iterdir

    @contextmanager
    def reversed_scandir(path: Path) -> Iterator[Iterator[os.DirEntry[str]]]:
        with native_scandir(path) as entries:
            children = list(islice(entries, 17))
        assert len(children) <= 16
        yield reversed(children)

    def reversed_iterdir(path: Path) -> Iterator[Path]:
        with patch.object(os, "scandir", native_scandir):
            children = list(islice(native_iterdir(path), 17))
        assert len(children) <= 16
        return reversed(children)

    with patch.object(os, "scandir", reversed_scandir), patch.object(Path, "iterdir", reversed_iterdir):
        return load_agent_system_bundle(trial)


def _check_bundle_order_and_grades(base: Path, rng: random.Random) -> None:
    trial = base / "trial"
    events = [("board/posts.jsonl", "worker-a"), ("board/comments.jsonl", "worker-b"), ("chat/messages.jsonl", "worker-c")]
    rng.shuffle(events)
    for relative, seat in events:
        _write_json(trial / "system" / relative, {"username": seat})

    grading = trial / "system/grading"
    valid = {"step-1/worker-a": rng.randrange(1, 100), "step-2/worker-b": -rng.randrange(1, 100) / 8}
    invalid = {
        "step-1/nan": "NaN",
        "step-1/positive-inf": "Infinity",
        "step-2/negative-inf": "-Infinity",
        "step-2/boolean-true": "true",
        "step-2/boolean-false": "false",
    }
    rewards = [(name, str(reward)) for name, reward in valid.items()] + list(invalid.items())
    rng.shuffle(rewards)
    for name, token in rewards:
        _write_text(grading / name / "reward.json", f'{{"reward":{token}}}')
    outside = base / "outside.json"
    _write_json(outside, {"reward": 42})
    link = grading / "step-2/symlink/reward.json"
    link.parent.mkdir()
    link.symlink_to(outside)

    normal = load_agent_system_bundle(trial)
    assert normal["events_bad_lines"] == 0
    assert sorted(event["seat"] for event in normal["events"]) == ["worker-a", "worker-b", "worker-c"]
    assert [(g["path"], g["reward"]) for g in normal["grades"]] == [
        (f"system/grading/{name}/reward.json", reward) for name, reward in valid.items()
    ]
    expected = {f"system/grading/{name}/reward.json: missing finite reward" for name in invalid}
    expected.add(f"{link.relative_to(trial)}: symlink is not followed")
    assert set(normal["errors"]) == expected, normal["errors"]
    reordered = _load_reversed_bundle(trial)
    assert json.dumps(normal, allow_nan=False).encode("utf-8") == json.dumps(
        reordered, allow_nan=False
    ).encode("utf-8"), "bundle bytes changed under reversed directory enumeration"


def exercise_adversarial(seed: int) -> None:
    rng = random.Random(seed)
    rows, secret = _make_chain(rng)
    _check_chain(rows, secret, rng)
    _check_strict_json(rng)
    with tempfile.TemporaryDirectory() as raw_dir:
        root = Path(raw_dir)
        first = _build_agent_case(root / "first", seed)
        replay = _build_agent_case(root / "replay", seed)
        other = _build_agent_case(root / "other", seed + 1_000_003)
        assert first == replay == other
        _assert_agent_case(first)
        _check_non_dict_roots(root / "non-dict")
        _check_cyclic_agents_and_link(root / "cyclic", rng)
        _check_bundle_order_and_grades(root / "order", rng)
    _check_empty_hmac_key(rows[0], seed)
