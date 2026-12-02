from __future__ import annotations

import copy
import hashlib
import http.client
import json
import os
import random
import threading
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from typing import Any
from unittest.mock import patch

from seatcore.agent_system import detect_agent_system_trial, load_agent_system_bundle

from ._sim_faults import SEATS, Scenario, SimRun
from .rfc4299 import REDACTED, export_agent_system_bundle, export_system_snapshot, redact_value
from .server import CoordConfig, CoordWorld, close_world, make_server
from .shakeout import VirtualClock

QUIET, TRIO, SYSTEM, SERVICE = CoordConfig(rate_capacity=0), SEATS[:3], "coordkit-sim", "board"
STREAM_FILES = ("commands.jsonl", "messages.jsonl", "posts.jsonl")
MAX_FILES, MAX_STRINGS, HTTP_TIMEOUT_SEC = 256, 1_000_000, 10
WORDS, READS = ("plan", "ship", "hold", "check"), ("/dms", "/notices", "/tasks?state=ready", "/rules")
HTTP_KINDS = (("msg", 200), ("msg", 400), ("dm", 200), ("dm", 401), ("tasks", 200), ("tasks", 409), ("tasks.claim-next", 200), ("claims.acquire", 200), ("tasks.complete", 200), ("inbox", 200))
BAD_NAMES: tuple[Any, ...] = ("", "grading", "snapshots", "Grading", "a/b", "a\\b", "..", "x..y", "a\x00b", ".", " pad ", 7, None)
BAD_REWARDS: tuple[Any, ...] = (float("nan"), float("inf"), float("-inf"), True, "1", None, 10**400)
BAD_GRADE_KEYS: tuple[Any, ...] = (("../x", "w"), ("s", "a/b"), ("s", ""), ("s", ".."), ("s\\t", "w"), ("s", "w\x00"), "sw", ("s",), ("s", 1))
Grades = dict[tuple[str, str], float]


def _world(rng: random.Random, root: Path) -> tuple[CoordWorld, VirtualClock, list[str]]:
    clock = VirtualClock()
    tokens = {f"tok-{rng.getrandbits(64):016x}": seat for seat in TRIO} | {f"alt.{rng.getrandbits(64):016x}": TRIO[0]}
    world = CoordWorld(tokens, root / "world.jsonl", config=QUIET, clock=clock)
    return world, clock, [*tokens, f'xs+({rng.getrandbits(48):012x})"\\[*]']


def _strings(value: Any) -> list[str]:
    out, stack = list[str](), [value]
    for _ in range(MAX_STRINGS):
        if not stack:
            break
        item = stack.pop()
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, Mapping):
            stack.extend(item)
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    assert not stack
    return out


def _holds(value: Any, secrets: Sequence[str]) -> bool:
    texts = _strings(value)
    return any(secret in text for secret in secrets for text in texts)


def _tree(root: Path) -> dict[str, bytes]:
    paths = sorted(islice(root.rglob("*"), MAX_FILES + 1))
    assert len(paths) <= MAX_FILES
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in paths if path.is_file()}


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _leaks(tree: Mapping[str, bytes], secrets: Sequence[str]) -> list[str]:
    found: list[str] = []
    for name, data in tree.items():
        documents = [json.loads(line) for line in data.decode("utf-8").split("\n") if line]
        if any(secret in name or secret.encode("utf-8") in data for secret in secrets) or _holds(documents, secrets):
            found.append(name)
    return found


def _refused(call: Callable[[], Any], errors: tuple[type[Exception], ...] = (ValueError,)) -> bool:
    try:
        call()
    except errors:
        return True
    return False


def _routed(world: CoordWorld) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {"commands": [], "messages": [], "posts": []}
    for event in world.events:
        kind = event["kind"]
        if kind == "msg":
            out["posts"].append(event)
        elif kind in ("dm", "world.notice"):
            out["messages"].append(event)
        elif kind.startswith(("tasks", "claims", "barriers", "reviews", "sagas")):
            out["commands"].append(event)
    return out


def _grades(rng: random.Random, world: CoordWorld) -> Grades:
    rewards: tuple[float, ...] = (0.0, 1.0, -0.5, 1, 1e-9, 12345.678, rng.random(), round(rng.random(), 3))
    return {(f"step-{index % 2}", worker): rng.choice(rewards) for index, worker in enumerate((*world.seats, "worker.x"))}


def _populate(run: SimRun, rng: random.Random, world: CoordWorld, clock: VirtualClock, secrets: Sequence[str], name: str) -> None:
    (a, b, c), order, tokens, used = rng.sample(world.seats, 3), rng.sample(list(secrets), len(secrets)), list(world.tokens), [0]

    def pick() -> str:
        used[0] += 1
        return order[used[0] % len(order)]

    def call(seat: str, method: str, path: str, body: Any = None, want: int = 200) -> dict[str, Any]:
        clock.advance(rng.choice((0.0, 0.25, 1.5)))
        status, out = world.dispatch(seat, method, path, body)
        run.require(f"{name}.walk", "walk_status_expected", status == want, f"{method} seat={seat} status={status} want={want} error={out.get('error')}")
        return out

    root_id, mid_id, leaf_id = f"root-{rng.randrange(10**6)}", f"mid-{rng.randrange(10**6)}", rng.choice(tokens)
    call(a, "POST", "/msg", {"text": f"plan {pick()} and {pick()}"})
    call(b, "POST", "/dm", {"to": a, "text": f"psst {pick()}"})
    call(a, "POST", "/tasks", {"tasks": [{"id": root_id, "title": f"root {pick()}"}, {"id": mid_id, "needs": [root_id], "title": pick()}, {"id": leaf_id, "needs": [mid_id]}]})
    lease = call(a, "POST", "/tasks/claim", {"task_id": root_id, "ttl_sec": 60})["task"]["lease_id"]
    call(a, "POST", "/tasks/renew", {"task_id": root_id, "lease_id": lease, "ttl_sec": 120})
    call(a, "POST", "/tasks/complete", {"task_id": root_id, "lease_id": lease, "result": {"note": pick(), pick(): [pick(), 1, None, True, 1.5]}})
    for seat in (b, c):
        task = call(seat, "POST", "/tasks/claim-next", {"from_actors": [a], "ttl_sec": 60})["task"]
        call(seat, "POST", "/tasks/complete", {"task_id": task["id"], "lease_id": task["lease_id"], "result": pick()})
    claim = call(c, "POST", "/claims/acquire", {"prefix": f"src/{rng.choice(tokens)}/x", "ttl_sec": 60})["claim"]
    call(b, "POST", "/claims/acquire", {"prefix": claim["prefix"]}, 409)
    call(c, "POST", "/claims/release", {"lease_id": claim["lease_id"]})
    run.require(f"{name}.walk", "notice_logged", world.add_notice(f"rotate {pick()}", kind="ops") is not None)
    call(b, "GET", f"/tasks/{rng.choice(tokens)}", None, 404)
    call(c, "GET", f"/msgs?since=0&trace={rng.choice(tokens)}")
    call(b, "POST", "/msg", {"text": 7}, 400)
    run.require(f"{name}.walk", "bad_token_unauthorized", world.handle("POST", "/dm", f"no-{pick()}", {"text": "x"}, "10.0.0.2")[0] == 401)
    for path in ("/inbox", "/tasks", "/claims"):
        call(rng.choice(world.seats), "GET", path)
    for _ in range(rng.randint(8, 24)):
        (seat, other), kind, text = rng.sample(world.seats, 2), rng.choice(("msg", "dm", "task", "read")), f"{rng.choice(WORDS)} {pick()}"
        if kind == "read":
            call(seat, "GET", rng.choice(READS))
        else:
            call(seat, "POST", {"msg": "/msg", "dm": "/dm", "task": "/tasks"}[kind], {"msg": {"text": text}, "dm": {"to": other, "text": text}, "task": {"title": text}}[kind])


def _redact_laws(run: SimRun, rng: random.Random, secrets: Sequence[str]) -> None:
    step = "determinism_and_redaction.redact"
    value = {"text": f"a {secrets[0]} b", secrets[1]: [secrets[2], 3, 2.5, True, None, (secrets[0] + secrets[1],)], "n": {"deep": [{"k": secrets[-1]}]}}
    frozen, clean = copy.deepcopy(value), redact_value(value, secrets)
    kept = clean[REDACTED][1:5]
    run.require(step, "redact_keeps_input", value == frozen)
    run.require(step, "redact_removes_secrets", not _holds(clean, secrets) and clean["text"] == f"a {REDACTED} b" and clean["n"] == {"deep": [{"k": REDACTED}]})
    run.require(step, "redact_keeps_scalars", kept == [3, 2.5, True, None] and [type(item) for item in kept] == [int, float, bool, type(None)])
    run.require(step, "redact_idempotent", redact_value(clean, secrets) == clean)
    run.require(step, "redact_longest_first", redact_value("tok-long tok", ["tok", "", "tok-long"]) == f"{REDACTED} {REDACTED}")
    run.require(step, "redact_covers_overlap", redact_value("abcabxyz!", ["abcab", "abxyz"]) == f"{REDACTED}!")
    run.require(step, "redact_key_collision_kept", redact_value({"s1": 1, "s2": 2}, ["s1", "s2"]) == {REDACTED: 1, f"{REDACTED}#2": 2})
    run.require(step, "redact_replacement_checked", redact_value(["ab"], ["b"], replacement="") == ["a"] and _refused(lambda: redact_value("x", ["DACT"])))
    run.require(step, "redact_bad_input_refused", _refused(lambda: redact_value("x", "abc"), (TypeError,)) and _refused(lambda: redact_value({"x": b"raw"}, secrets), (TypeError,)))
    depth, nested = rng.randint(2000, 4000), secrets[0]
    out: Any = nested
    for _ in range(depth):
        out = [out]
    out = redact_value(out, secrets)
    for _ in range(depth):
        out = out[0]
    run.require(step, "redact_deep_without_recursion", out == REDACTED)


def _compound_redaction(run: SimRun, rng: random.Random) -> None:
    step, marker = "determinism_and_redaction.redact", REDACTED
    short = f"s1-{rng.getrandbits(32):08x}"
    long = short + "_extra"
    value = {marker: 1, marker + "#2": 2, long: [{short: [long + short, "plain", marker]}], short: 4}
    expected = {marker: 1, marker + "#2": 2, marker + "#3": [{marker: [marker * 2, "plain", marker]}], marker + "#4": 4}
    frozen = copy.deepcopy(value)
    forms = [short, long, "", short]
    rng.shuffle(forms)
    for order in (forms, forms[::-1]):
        actual = redact_value(value, order)
        run.require(step, "compound_key_value_redaction", actual == expected and value == frozen, repr(actual))
    blanks = ["", " ", "\t", "\n", " \t\n"]
    padded = {" \t": ["", " ", "\n", "  keep\t" + long + "\n"]}
    expected_pad = {" \t": ["", " ", "\n", f"  keep\t{marker}\n"]}
    actual = redact_value(padded, [*blanks, short, long])
    run.require(step, "blank_secrets_ignored", actual == expected_pad, f"expected={expected_pad!r} actual={actual!r}")
    run.require(step, "replacement_boundary_rescrubbed", redact_value("ab!", ["b", "a_"], replacement="_") == "_!")
    run.require(step, "custom_replacement_refused", _refused(lambda: redact_value(value, [short], replacement="mask:" + long)))


def _fixture_state(case: Path) -> dict[str, str | bytes | None]:
    entries = list(islice(case.rglob("*"), MAX_FILES + 1))
    assert len(entries) <= MAX_FILES
    return {p.relative_to(case).as_posix(): str(p.readlink()) if p.is_symlink() else p.read_bytes() if p.is_file() else None for p in entries}


class _OutsideFixtureTarget(Exception):
    pass


def _atomic_refusal(run: SimRun, name: str, case: Path, call: Callable[[], Any]) -> None:
    before = _fixture_state(case)
    allowed, mkdir = case / "dest", Path.mkdir

    def guarded(operation: Callable[..., Any]) -> Callable[..., Any]:
        def invoke(path: Path, *args: Any, **kwargs: Any) -> Any:
            if not path.resolve().is_relative_to(allowed) and not (operation is mkdir and path.is_dir()):
                raise _OutsideFixtureTarget("mkdir" if operation is mkdir else "write_bytes")
            return operation(path, *args, **kwargs)
        return invoke

    with patch.object(Path, "mkdir", guarded(mkdir)), patch.object(Path, "write_bytes", guarded(Path.write_bytes)):
        try:
            outcome = "refused" if _refused(call) else "accepted"
        except _OutsideFixtureTarget as exc:
            outcome = f"fixture blocked out-of-target {exc}"
    after = _fixture_state(case)
    changed = sorted(path for path in before.keys() | after.keys() if path not in before or path not in after or before[path] != after[path])
    run.require("determinism_and_redaction.paths", name, outcome == "refused" and not changed, f"{outcome}; changed={changed}")


def _path_refusals(run: SimRun, rng: random.Random, world: CoordWorld, root: Path) -> None:
    cases = ["root_link", "ancestor_link", "parent_segment", "service_link", "late_file_link", "service_name"]
    for api, export in (("snapshot", export_system_snapshot), ("bundle", export_agent_system_bundle)):
        probes = cases if api == "snapshot" else [*cases, "system_name", "grade_step", "grade_worker"]
        for probe in rng.sample(probes, len(probes)):
            name = f"{api}_{probe}_atomic_refusal"
            case = root.resolve() / name
            dest, sink = case / "dest", case / "sink"
            sink.mkdir(parents=True)
            (sink / "canary").write_bytes(b"untouched")
            target, options = dest, dict[str, Any](service_name=SERVICE)
            if probe in ("root_link", "ancestor_link"):
                landing = sink / "empty"
                landing.mkdir()
                dest.symlink_to(landing, target_is_directory=True)
                target = dest if probe == "root_link" else dest / "trial"
            elif probe == "parent_segment":
                dest.mkdir()
                target = dest / ".." / "sink" / "trial"
            elif probe in ("service_link", "late_file_link"):
                link = dest / "system" / SERVICE
                if probe == "late_file_link":
                    link /= "posts.jsonl"
                link.parent.mkdir(parents=True)
                link.symlink_to(sink if probe == "service_link" else sink / "canary", target_is_directory=probe == "service_link")
            else:
                escape = str(sink) if rng.getrandbits(1) else "../sink"
                if probe in ("service_name", "system_name"):
                    options[probe] = escape
                else:
                    key = (escape, "worker") if probe == "grade_step" else ("step", escape)
                    options["grades"] = {("valid", "first"): 1.0, key: 0.0}
            _atomic_refusal(run, name, case, lambda export=export, target=target, options=options: export(world, target, **options))


def _rejections(run: SimRun, rng: random.Random, world: CoordWorld, root: Path) -> None:
    step, target, token = "determinism_and_redaction.reject", root / "refused", rng.choice(list(world.tokens))
    services = all(_refused(lambda bad=bad: export_system_snapshot(world, target, service_name=bad)) and _refused(lambda bad=bad: export_agent_system_bundle(world, target, service_name=bad)) for bad in BAD_NAMES)
    run.require(step, "unsafe_service_name_refused", services)
    run.require(step, "unsafe_system_name_refused", all(_refused(lambda bad=bad: export_agent_system_bundle(world, target, system_name=bad)) for bad in BAD_NAMES if bad not in ("grading", "snapshots", "Grading")))
    run.require(step, "non_finite_reward_refused", all(_refused(lambda bad=bad: export_agent_system_bundle(world, target, grades={("step", "worker"): bad})) for bad in BAD_REWARDS))
    run.require(step, "unsafe_grade_path_refused", all(_refused(lambda bad=bad: export_agent_system_bundle(world, target, grades={bad: 1.0})) for bad in BAD_GRADE_KEYS))
    run.require(step, "secret_in_path_refused", _refused(lambda: export_agent_system_bundle(world, target, extra_secrets=[rng.choice(world.seats)])) and _refused(lambda: export_agent_system_bundle(world, target, grades={(token, "w"): 1.0})))
    run.require(step, "string_secrets_refused", _refused(lambda: export_system_snapshot(world, target, extra_secrets="abc"), (TypeError,)))
    run.require(step, "used_trial_dir_refused", _refused(lambda: export_agent_system_bundle(world, root / "first")))
    run.require(step, "refusal_writes_nothing", not target.exists())


def _determinism_and_redaction(run: SimRun, rng: random.Random, root: Path) -> None:
    name, step, base = "determinism_and_redaction", "determinism_and_redaction.export", f"system/{SERVICE}/"
    world, clock, secrets = _world(rng, root)
    _populate(run, rng, world, clock, secrets, name)
    grades, before = _grades(rng, world), (world.seq, world.state_digest())
    out = [export_agent_system_bundle(world, root / tag, service_name=SERVICE, system_name=SYSTEM, grades=grades, extra_secrets=secrets[-1:]) for tag in ("first", "second")]
    first, second = _tree(root / "first"), _tree(root / "second")
    manifest = json.loads(first[f"{base}manifest.json"])
    run.require(step, "bundle_bytes_identical", bool(first) and first == second and out[0] == out[1])
    run.require(step, "manifest_digest_identical", _sha(first[f"{base}manifest.json"]) == _sha(second[f"{base}manifest.json"]) and manifest == out[0]["manifest"])
    files_ok = sorted(manifest["files"]) == list(STREAM_FILES) and all(manifest["files"][leaf] == _sha(first[base + leaf]) and manifest["byte_counts"][leaf] == len(first[base + leaf]) for leaf in STREAM_FILES)
    run.require(step, "manifest_matches_bytes", files_ok and out[0]["files"] == {path: _sha(data) for path, data in first.items()})
    run.require(step, "secrets_reach_the_log", all(_holds(world.events, [secret]) for secret in secrets))
    run.require(step, "no_secret_in_any_file", not (leaks := _leaks(first, secrets)), str(leaks))
    run.require(step, "redaction_marker_present", all(REDACTED.encode() in first[base + leaf] for leaf in STREAM_FILES))
    counts = {stream: len(events) for stream, events in _routed(world).items()}
    run.require(step, "event_counts_partition_log", manifest["event_counts"] == {**counts, "skipped": len(world.events) - sum(counts.values())} and min(counts.values()) > 0, str(manifest["event_counts"]))
    lines = {leaf: first[base + leaf].count(b"\n") for leaf in STREAM_FILES}
    run.require(step, "one_line_per_event", lines == {f"{stream}.jsonl": count for stream, count in counts.items()}, str(lines))
    snapshot = export_system_snapshot(world, root / "snap", service_name=SERVICE, extra_secrets=secrets[-1:])
    again = export_system_snapshot(world, root / "snap", service_name=SERVICE, extra_secrets=secrets[-1:])
    run.require(step, "snapshot_matches_bundle", snapshot == again == manifest and _tree(root / "snap") == {path: data for path, data in first.items() if path.startswith(base)})
    run.require(step, "export_reads_only", before == (world.seq, world.state_digest()) and manifest["world_state_digest"] == f"sha256:{before[1]}")
    _rejections(run, rng, world, root)
    _path_refusals(run, rng, world, root)
    _redact_laws(run, rng, secrets)
    _compound_redaction(run, rng)
    run.note([name, len(world.events), manifest["event_counts"], sorted(out[0]["files"].items())])


def _atif_ok(document: Any, want_steps: int) -> bool:
    agent, steps = (document.get("agent"), document.get("steps")) if isinstance(document, dict) else (None, None)
    if not isinstance(agent, dict) or not isinstance(steps, list) or document.get("schema_version") != "ATIF-v1.6" or len(steps) != want_steps:
        return False
    if not all(isinstance(agent.get(key), str) for key in ("name", "version")) or not all(isinstance(item, dict) for item in steps):
        return False
    for index, item in enumerate(steps, 1):
        calls, results = item.get("tool_calls", []), item.get("observation", {}).get("results", [])
        ids = {call.get("tool_call_id") for call in calls if isinstance(call.get("tool_call_id"), str) and isinstance(call.get("function_name"), str) and isinstance(call.get("arguments"), dict)}
        if item.get("step_id") != index or item.get("source") not in ("system", "agent") or not isinstance(item.get("message"), str) or len(ids) != len(calls):
            return False
        if any(result.get("source_call_id") not in (*ids, None) for result in results):
            return False
    return True


def _check_load(run: SimRun, step: str, world: CoordWorld, trial: Path, secrets: Sequence[str], grades: Grades) -> None:
    seats, bundle = sorted(world.seats), load_agent_system_bundle(trial)
    agents, events, own = bundle["agents"], bundle["events"], Counter(event["seat"] for event in world.events)
    run.require(step, "trial_detected", detect_agent_system_trial(trial) is True)
    run.require(step, "bundle_loads_clean", bundle["errors"] == [] and bundle["events_bad_lines"] == 0, str(bundle["errors"])[:300])
    run.require(step, "system_name_exact", bundle["system_name"] == SYSTEM)
    run.require(step, "agents_match_seats", [agent["name"] for agent in agents] == seats and all(agent["error"] is None and agent["trajectory_path"] == f"agent/{agent['name']}/trajectory.json" for agent in agents))
    run.require(step, "seat_trajectories_valid_atif", all(_atif_ok(agent["trajectory"], 1 + own[agent["name"]]) for agent in agents))
    lead = json.loads((trial / "agent/trajectory.json").read_text(encoding="utf-8"))
    refs = [result.get("subagent_trajectory_ref") for item in lead["steps"] for result in item["observation"]["results"]]
    run.require(step, "root_trajectory_refs_every_seat", _atif_ok(lead, len(seats)) and refs == [[{"trajectory_path": f"agent/{seat}/trajectory.json", "agent": seat}] for seat in world.seats])
    result = json.loads((trial / "result.json").read_text(encoding="utf-8"))
    want_result = {"system_info": {"name": SYSTEM, "version": "1"}, "system_result": {"agents": {seat: {"trajectory_path": f"agent/{seat}/trajectory.json"} for seat in seats}}}
    run.require(step, "result_names_every_seat", result == want_result)
    routed = _routed(world)
    want = [(stream, event["seat"] or ("system" if event["method"] == "INTERNAL" else None), event["ok"], event["method"], event["t"], "msg" if stream != "commands" else "read" if event["method"] == "GET" else "act") for stream in sorted(routed) for event in routed[stream]]
    got = [(event["kind"], event["seat"], event["ok"], event["method"], event["t"], event["role"]) for event in events]
    run.require(step, "events_match_log", got == want, f"got={len(got)} want={len(want)}")
    run.require(step, "events_recognized", all(event["recognized"] and event["service"] == SERVICE for event in events))
    run.require(step, "roles_msg_and_act", {"msg", "act"} <= {event["role"] for event in events})
    run.require(step, "grades_exact", [(grade["step"], grade["worker"], grade["reward"]) for grade in bundle["grades"]] == sorted((key[0], key[1], float(reward)) for key, reward in grades.items()))
    run.require(step, "loaded_bundle_has_no_secret", not _holds(bundle, secrets))


def _check_enumeration(run: SimRun, trial: Path) -> None:
    step, original_scan = "seatcore_roundtrip.enumeration", os.scandir

    def snapshot(reverse: bool) -> tuple[bytes, dict[Path, tuple[str, ...]]]:
        orders: dict[Path, tuple[str, ...]] = {}

        def entries(path: Path) -> list[os.DirEntry[str]]:
            assert len(orders) < MAX_FILES
            with original_scan(path) as stream:
                found = list(islice(stream, MAX_FILES + 1))
            assert len(found) <= MAX_FILES
            found.sort(key=lambda item: item.name, reverse=reverse)
            orders[path] = tuple(item.name for item in found)
            return found

        @contextmanager
        def scandir(path: Path) -> Iterator[Iterator[os.DirEntry[str]]]:
            yield iter(entries(path))

        def iterdir(path: Path) -> Iterator[Path]:
            return (path / item.name for item in entries(path))

        with patch.object(os, "scandir", scandir), patch.object(Path, "iterdir", iterdir):
            bundle = load_agent_system_bundle(trial)
        return json.dumps(bundle, allow_nan=False, separators=(",", ":")).encode("utf-8"), orders

    first, forward = snapshot(False)
    second, backward = snapshot(True)
    run.require(step, "directory_enumeration_reversed", any(len(names) > 1 for names in forward.values())
                and backward == {path: names[::-1] for path, names in forward.items()})
    run.require(step, "loaded_bundle_bytes_stable", first == second, f"ascending={_sha(first)} descending={_sha(second)}")


def _seatcore_roundtrip(run: SimRun, rng: random.Random, root: Path) -> None:
    name = "seatcore_roundtrip"
    world, clock, secrets = _world(rng, root)
    _populate(run, rng, world, clock, secrets, name)
    grades = _grades(rng, world)
    out = export_agent_system_bundle(world, root / "trial", service_name=SERVICE, system_name=SYSTEM, grades=grades, extra_secrets=secrets[-1:])
    _check_load(run, f"{name}.load", world, root / "trial", secrets, grades)
    _check_enumeration(run, root / "trial")
    run.note([name, len(world.events), out["manifest"]["event_counts"], len(grades)])


def _http_json(port: int, token: str, method: str, path: str, body: Any) -> tuple[int, dict[str, Any]]:
    link = http.client.HTTPConnection("127.0.0.1", port, timeout=HTTP_TIMEOUT_SEC)
    try:
        payload = None if body is None else json.dumps(body).encode("utf-8")
        link.request(method, path, body=payload, headers={"Authorization": f"Bearer {token}"} | ({} if payload is None else {"Content-Type": "application/json"}))
        reply = link.getresponse()
        parsed = json.loads(reply.read())
        return reply.status, parsed if isinstance(parsed, dict) else {}
    finally:
        link.close()


def _seat_client(port: int, seat: str, other: str, token: str, invalid_token: str, leak: str, gate: threading.Barrier, replies: list[tuple[str, Any]]) -> None:
    task: dict[str, Any] = {}
    job = {"id": f"job-{seat}", "title": f"job {token}"}
    script = (
        ("POST", "/msg", token, {"text": f"hello from {seat} {token}"}),
        ("POST", "/msg", token, {"text": ""}),
        ("POST", "/dm", token, {"to": other, "text": f"direct {leak}"}),
        ("POST", "/dm", invalid_token, {"to": other, "text": "hello"}),
        ("POST", "/tasks", token, job),
        ("POST", "/tasks", token, job),
        ("POST", "/tasks/claim-next", token, {"ttl_sec": 600}),
        ("POST", "/claims/acquire", token, {"prefix": f"src/{seat}/{token}", "ttl_sec": 600}),
        ("POST", "/tasks/complete", token, None),
        ("GET", "/inbox", token, None),
    )
    try:
        gate.wait(timeout=HTTP_TIMEOUT_SEC)
        for method, path, auth, body in script:
            sent = {"task_id": task.get("id"), "lease_id": task.get("lease_id"), "result": {"by": token}} if path == "/tasks/complete" else body
            status, out = _http_json(port, auth, method, path, sent)
            task = out["task"] if path == "/tasks/claim-next" and isinstance(out.get("task"), dict) else task
            replies.append((path.strip("/").replace("/", "."), status))
    except (OSError, ValueError, threading.BrokenBarrierError, http.client.HTTPException) as exc:
        replies.append(("error", type(exc).__name__))


def _http_streams(run: SimRun, step: str, world: CoordWorld, tree: dict[str, bytes], exported: dict[str, Any]) -> None:
    base, n = f"system/{SERVICE}/", len(world.seats)
    groups = {"commands": ("tasks", "tasks.claim-next", "claims.acquire", "tasks.complete"), "messages": ("dm",), "posts": ("msg",), "skipped": ("inbox", "admin.close")}
    counts = {"commands": 5 * n, "messages": 2 * n, "posts": 2 * n, "skipped": n + 1}
    partition = {stream: [event for event in world.events if event["kind"] in kinds] for stream, kinds in groups.items()}
    run.require(step, "http_partition_exact", {stream: len(events) for stream, events in partition.items()} == counts and sum(counts.values()) == len(world.events))
    fields = ("seq", "t", "seat", "kind", "method", "status", "ok")
    for stream in ("commands", "messages", "posts"):
        raw = tree.get(f"{base}{stream}.jsonl", b"")
        rows = [json.loads(line) for line in raw.splitlines()]
        want = [tuple(event[field] for field in fields) for event in partition[stream]]
        got = [tuple(row[field] for field in fields) for row in rows]
        run.require(step, f"http_{stream}_identity_order_status", got == want and raw.count(b"\n") == counts[stream])
        run.require(step, f"http_{stream}_redacted", REDACTED.encode() in raw)
    wanted_manifest = {
        "service": SERVICE, "world_state_digest": f"sha256:{world.state_digest()}",
        "event_counts": counts,
        "files": {leaf: _sha(tree[base + leaf]) for leaf in STREAM_FILES},
        "byte_counts": {leaf: len(tree[base + leaf]) for leaf in STREAM_FILES},
    }
    manifest = json.loads(tree[base + "manifest.json"])
    run.require(step, "http_manifest_exact", manifest == exported["manifest"] == wanted_manifest)
    paths = {base + leaf for leaf in (*STREAM_FILES, "manifest.json")} | {"agent/trajectory.json", "result.json"} | {f"agent/{seat}/trajectory.json" for seat in world.seats}
    run.require(step, "http_whole_tree_exact", set(tree) == paths and exported["files"] == {path: _sha(data) for path, data in tree.items()})


def _http_loopback_bundle(run: SimRun, rng: random.Random, root: Path) -> None:
    name, step = "http_loopback_bundle", "http_loopback_bundle.serve"
    world, _, secrets = _world(rng, root)
    invalid_token = f"invalid-{rng.getrandbits(64):016x}"
    secrets.append(invalid_token)
    seats, tokens = list(world.seats), {seat: rng.choice(sorted(token for token, owner in world.tokens.items() if owner == seat)) for seat in world.seats}
    server, gate, replies = make_server(world, 0, "127.0.0.1"), threading.Barrier(len(seats)), {seat: list[tuple[str, Any]]() for seat in seats}
    runner = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    clients = [threading.Thread(target=_seat_client, args=(server.server_port, seat, seats[(index + 1) % len(seats)], tokens[seat], invalid_token, " ".join(secrets[index::len(seats)]), gate, replies[seat]), daemon=True) for index, seat in enumerate(seats)]
    runner.start()
    try:
        for client in clients:
            client.start()
        for client in clients:
            client.join(timeout=3 * HTTP_TIMEOUT_SEC)
        closed = close_world(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        runner.join(timeout=HTTP_TIMEOUT_SEC)
    run.require(step, "http_requests_match_script", all(replies[seat] == list(HTTP_KINDS) for seat in seats), str(replies)[:300])
    run.require(step, "server_stopped_clean", closed.get("closed") is True and world.closed and not runner.is_alive() and not any(client.is_alive() for client in clients), str(closed)[:200])
    authorized = [(kind, status) for kind, status in HTTP_KINDS if status != 401]
    run.require(step, "log_keeps_seat_order", all([(event["kind"], event["status"]) for event in world.events if event["seat"] == seat] == authorized for seat in seats))
    anonymous = [(event["kind"], event["status"]) for event in world.events if event["seat"] is None]
    run.require(step, "log_keeps_anonymous_rejections_and_close", anonymous == [("dm", 401)] * len(seats) + [("admin.close", 200)])
    length = len(seats) * len(HTTP_KINDS) + 1
    run.require(step, "log_complete_and_status_exact", [event["seq"] for event in world.events] == list(range(1, length + 1)) and all(event["ok"] is (event["status"] == 200) for event in world.events))
    run.require(step, "secrets_reach_the_log", all(_holds(world.events, [secret]) for secret in secrets))
    out = [export_agent_system_bundle(world, root / tag, service_name=SERVICE, system_name=SYSTEM, extra_secrets=secrets[-2:]) for tag in ("trial", "again")]
    tree = _tree(root / "trial")
    run.require(step, "bundle_bytes_identical", bool(tree) and tree == _tree(root / "again") and out[0] == out[1])
    run.require(step, "no_secret_in_any_file", not (leaks := _leaks(tree, secrets)), str(leaks))
    _http_streams(run, step, world, tree, out[0])
    _check_load(run, f"{name}.load", world, root / "trial", secrets, {})
    run.note([name, sorted(Counter(event["kind"] for event in world.events).items()), out[0]["manifest"]["event_counts"]])


RFC4299_SCENARIOS: tuple[tuple[str, Scenario], ...] = (
    ("determinism_and_redaction", _determinism_and_redaction), ("seatcore_roundtrip", _seatcore_roundtrip), ("http_loopback_bundle", _http_loopback_bundle),
)
