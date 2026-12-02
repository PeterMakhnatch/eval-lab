from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
from itertools import islice
from pathlib import Path
from random import Random
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from worldwatch.preflight import run_preflight

from .builder import generate_bundle
from .schema import PROTOCOLS, Task, seat_assignments
from .sim import _tree_sha256

if TYPE_CHECKING:
    from .sim import _Report

_HTTP_TIMEOUT_SECONDS = 5
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_BODY_BYTES = 65536
_MAX_TREE_ENTRIES = 512
_TAMPERS = (
    "mutated-payload", "deleted-line", "reordered-seq", "broken-prev-hash",
    "truncated-line", "duplicated-line", "replayed-line",
)
_EXTRA_AGENT = "review_agent"


def _load_hub(task_dir: Path) -> Any:
    path = task_dir / "environment" / "hub" / "async_hub.py"
    assert path.is_file()
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("_asyncode_adversarial_hub", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _request(url: str, payload: bytes | None = None, token: str | None = None) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(url, data=payload, method="GET" if payload is None else "POST")
    if payload is not None:
        request.add_header("Content-Type", "application/json")
    if token is not None:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT_SECONDS) as response:
            body = response.read(_MAX_RESPONSE_BYTES + 1)
            status = response.status
    except urllib.error.HTTPError as exc:
        body = exc.read(_MAX_RESPONSE_BYTES + 1)
        status = exc.code
    assert len(body) <= _MAX_RESPONSE_BYTES
    parsed = json.loads(body.decode("utf-8"))
    assert isinstance(parsed, dict)
    return status, parsed


def _message_payload(sender: str, recipient: str, content: str) -> bytes:
    return json.dumps(
        {"sender": sender, "recipient": recipient, "content": content},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")


def _optional_bytes(path: Path) -> bytes:
    if not path.exists():
        return b""
    with path.open("rb") as stream:
        data = stream.read(_MAX_RESPONSE_BYTES + 1)
    assert len(data) <= _MAX_RESPONSE_BYTES
    return data


def _snapshot(server: Any) -> tuple[bytes, bytes, str, frozenset[str], bool]:
    state = server.state
    assert len(state.messages) <= 4096 and len(state.completed) <= 64
    return (
        _optional_bytes(state.events_path), _optional_bytes(state.checkpoints_path),
        json.dumps(state.messages, sort_keys=True), frozenset(state.completed), state.closed,
    )


@contextmanager
def _running_hub(
    hub: Any, task_dir: Path, log_dir: Path, seats: list[str]
) -> Iterator[tuple[Any, str, dict[str, str]]]:
    assert 1 <= len(seats) <= 64 and len(seats) == len(set(seats))
    server = hub.create_server("127.0.0.1", 0, task_dir / "environment" / "task.json", log_dir)
    tokens = {seat: "token-" + seat for seat in seats}
    server.state.tokens = {token: seat for seat, token in tokens.items()}
    server.state.tokens["token-unknown"] = "unknown"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        thread.start()
        yield server, base, tokens
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=_HTTP_TIMEOUT_SECONDS)
    assert not thread.is_alive()


def _deliver(
    report: _Report, label: str, base: str, tokens: dict[str, str], sender: str, recipient: str, nonce: int
) -> None:
    content = f"{label}-{nonce:016x}"
    status, reply = _request(base + "/send", _message_payload(sender, recipient, content), tokens[sender])
    event = reply.get("event", {})
    delivered = status == 200 and event.get("sender") == sender and event.get("recipient") == recipient
    report.check(delivered and event.get("content") == content, f"{label}-accepted", reply)
    inbox_status, inbox = _request(base + f"/inbox?seat={recipient}", token=tokens[recipient])
    messages = inbox.get("messages", [])
    assert isinstance(messages, list) and len(messages) <= 4096
    contents = [item.get("content") for item in messages if isinstance(item, dict)]
    report.check(inbox_status == 200 and contents.count(content) == 1, f"{label}-delivered", inbox)


def _denied_send(
    report: _Report, label: str, server: Any, base: str, token: str | None,
    sender: str, recipient: str, wanted_status: int, wanted_error: str,
) -> None:
    before = _snapshot(server)
    payload = _message_payload(sender, recipient, label)
    status, reply = _request(base + "/send", payload, token)
    refused = status == wanted_status and reply.get("error") == wanted_error
    report.check(refused, label, {"status": status, "reply": reply})
    report.check(_snapshot(server) == before, f"{label}-state-unchanged", reply)


def _denied_raw(
    report: _Report, label: str, server: Any, base: str, path: str,
    payload: bytes, token: str | None, wanted_status: int, wanted_error: str,
) -> None:
    before = _snapshot(server)
    status, reply = _request(base + path, payload, token)
    refused = status == wanted_status and reply.get("error") == wanted_error
    report.check(refused, label, {"status": status, "reply": reply})
    report.check(_snapshot(server) == before, f"{label}-state-unchanged", reply)


def _complete(
    report: _Report, label: str, base: str, tokens: dict[str, str], seat: str
) -> None:
    payload = json.dumps({"agent_id": seat, "completed": True, "dependency_results": {}}).encode("utf-8")
    status, reply = _request(base + "/checkpoint", payload, tokens[seat])
    report.check(status == 200 and "checkpoint" in reply, f"{label}-checkpoint", reply)


def _silent_topology(
    report: _Report, protocol: str, task: Task, server: Any, base: str, tokens: dict[str, str]
) -> None:
    assignments = task.scenario(protocol).assignments
    sender = assignments[0].agent_id
    peer = assignments[1].agent_id if len(assignments) > 1 else "test_agent"
    _denied_send(report, f"{protocol}-peer-403", server, base, tokens[sender], sender, peer, 403, "message forbidden")
    reverse = peer if peer in tokens else sender
    _denied_send(report, f"{protocol}-reverse-403", server, base, tokens[reverse], reverse, sender, 403, "message forbidden")


def _serial_topology(
    report: _Report, server: Any, base: str, tokens: dict[str, str], rng: Random
) -> None:
    producer, consumer, later = "marker_agent", "test_agent", _EXTRA_AGENT
    label = "serial_specialists"
    _denied_send(report, f"{label}-incomplete-403", server, base, tokens[producer], producer, consumer, 403, "message forbidden")
    _complete(report, label, base, tokens, producer)
    _denied_send(report, f"{label}-non-next-403", server, base, tokens[producer], producer, later, 403, "message forbidden")
    _deliver(report, f"{label}-next", base, tokens, producer, consumer, rng.getrandbits(64))
    _denied_send(report, f"{label}-reverse-403", server, base, tokens[consumer], consumer, producer, 403, "message forbidden")
    _complete(report, label, base, tokens, consumer)
    _deliver(report, f"{label}-later-next", base, tokens, consumer, later, rng.getrandbits(64))
    _denied_send(report, f"{label}-later-reverse-403", server, base, tokens[later], later, consumer, 403, "message forbidden")


def _manager_topology(
    report: _Report, protocol: str, task: Task, server: Any, base: str, tokens: dict[str, str], rng: Random
) -> None:
    scenario = task.scenario(protocol)
    specialists = [item.agent_id for item in scenario.assignments]
    managers = [item.agent_id for item in seat_assignments(scenario) if item.agent_id not in specialists]
    assert len(specialists) >= 2 and len(managers) == 1
    first, second, manager = specialists[0], specialists[1], managers[0]
    _deliver(report, f"{protocol}-specialist-manager", base, tokens, first, manager, rng.getrandbits(64))
    _deliver(report, f"{protocol}-manager-specialist", base, tokens, manager, first, rng.getrandbits(64))
    _denied_send(report, f"{protocol}-peer-403", server, base, tokens[first], first, second, 403, "message forbidden")
    _denied_send(report, f"{protocol}-reverse-peer-403", server, base, tokens[second], second, first, 403, "message forbidden")
    _denied_send(report, f"{protocol}-unknown-recipient-403", server, base, tokens[manager], manager, "unknown", 403, "message forbidden")


def _auth_faults(
    report: _Report, task: Task, server: Any, base: str, tokens: dict[str, str], rng: Random
) -> None:
    specialists = [item.agent_id for item in task.scenario("async_manager").assignments]
    recipient, other, manager = specialists[0], specialists[1], "manager"
    _deliver(report, "auth-valid-baseline", base, tokens, manager, recipient, rng.getrandbits(64))
    for label, token in (("missing-bearer", None), ("wrong-bearer", "token-wrong")):
        _denied_send(report, f"auth-{label}-401", server, base, token, manager, recipient, 401, "bad_token")
    _denied_send(report, "auth-forged-sender-403", server, base, tokens[manager], other, manager, 403, "seat_mismatch")
    before = _snapshot(server)
    status, reply = _request(base + f"/inbox?seat={recipient}", token=tokens[other])
    report.check(status == 403 and reply.get("error") == "seat_mismatch", "auth-cross-seat-inbox-403", reply)
    report.check(_snapshot(server) == before, "auth-cross-seat-inbox-state-unchanged", reply)
    _denied_send(report, "auth-unknown-seat-403", server, base, "token-unknown", "unknown", manager, 403, "message forbidden")


def _fixture_post(
    hub: Any, server: Any, payload: bytes, authorization: str | None, length: int,
) -> tuple[int, dict[str, Any]]:
    assert 0 < len(payload) <= _MAX_BODY_BYTES + 1 and 0 < length <= _MAX_BODY_BYTES + 1
    handler = hub.Handler.__new__(hub.Handler)
    handler.server = server
    handler.path = "/send"
    handler.headers = {"Content-Length": str(length), "Content-Type": "application/json"}
    if authorization is not None:
        handler.headers["Authorization"] = authorization
    handler.rfile = BytesIO(payload)
    replies: list[tuple[int, dict[str, Any]]] = []
    handler.reply = lambda status, body: replies.append((status, body))
    handler.do_POST()
    assert len(replies) == 1
    return replies[0]


def _input_faults(report: _Report, hub: Any, server: Any, rng: Random) -> None:
    payload = _message_payload("manager", "marker_agent", f"boundary-{rng.getrandbits(64):016x}")
    limit_body = payload.ljust(_MAX_BODY_BYTES)
    auth = "Bearer fixture-manager"
    status, reply = _fixture_post(hub, server, limit_body, auth, len(limit_body))
    report.check(status == 200 and "event" in reply, "input-exact-body-limit-accepted", status)
    invalid_utf8 = payload.replace(b"boundary-", b"\xff", 1)
    cases = (
        ("auth-absent", payload, None, len(payload), 401, "bad_token"),
        ("auth-bare-token", payload, "fixture-manager", len(payload), 401, "bad_token"),
        ("auth-wrong-scheme", payload, "Basic fixture-manager", len(payload), 401, "bad_token"),
        ("auth-empty-bearer", payload, "Bearer ", len(payload), 401, "bad_token"),
        ("auth-other-seat", payload, "Bearer fixture-peer", len(payload), 403, "seat_mismatch"),
        ("body-limit-plus-one", limit_body + b" ", auth, _MAX_BODY_BYTES + 1, 413, "body limit"),
        ("body-short-read", payload, auth, len(payload) + 1, 400, "short body"),
        ("body-invalid-utf8", invalid_utf8, auth, len(invalid_utf8), 400, "invalid JSON"),
    )
    for step, (label, data, header, length, wanted, error) in enumerate(cases, 1):
        before = _snapshot(server)
        status, reply = _fixture_post(hub, server, data, header, length)
        detail = {"step": step, "status": status, "error": reply.get("error")}
        report.check(status == wanted and reply.get("error") == error, f"input-{label}-rejected", detail)
        report.check(_snapshot(server) == before, f"input-{label}-state-unchanged", detail)


def _message_retry(report: _Report, hub: Any, server: Any, rng: Random) -> None:
    nonce = rng.getrandbits(64)
    for step, identifier in enumerate((nonce, nonce ^ 1, nonce), 1):
        message = {"sender": "manager", "recipient": "marker_agent", "content": "retry", "nonce": f"{identifier:016x}"}
        payload = json.dumps(message, sort_keys=True).encode("utf-8")
        before = _snapshot(server)
        count = len(server.state.messages)
        status, reply = _fixture_post(hub, server, payload, "Bearer fixture-manager", len(payload))
        added = len(server.state.messages) - count
        detail = {"step": step, "status": status, "messages_added": added, "nonce": message["nonce"]}
        if step < 3:
            accepted = status == 200 and "event" in reply and added == 1
            if not report.check(accepted, "fresh-nonce-delivered", detail):
                return
        else:
            unchanged = _snapshot(server) == before
            detail["state_unchanged"] = unchanged
            report.check(400 <= status < 500 and unchanged, "duplicate-nonce-rejected-without-write", detail)


def _close_and_body_faults(
    report: _Report, server: Any, base: str, tokens: dict[str, str]
) -> None:
    manager = "manager"
    _denied_raw(report, "json-malformed-400", server, base, "/send", b'{"sender":', tokens[manager], 400, "invalid JSON")
    oversized = b"{" + b" " * (_MAX_BODY_BYTES + 1) + b"}"
    _denied_raw(report, "json-oversized-413", server, base, "/send", oversized, tokens[manager], 413, "body limit")
    status, reply = _request(base + "/admin/close", b"")
    report.check(status == 200 and reply.get("closed") is True, "close-first-200", reply)
    _denied_raw(report, "close-repeat-410", server, base, "/admin/close", b"", None, 410, "closed")
    _denied_send(report, "close-send-410", server, base, tokens[manager], manager, "marker_agent", 410, "closed")
    checkpoint = json.dumps({"agent_id": manager, "completed": True, "dependency_results": {}}).encode("utf-8")
    _denied_raw(report, "close-checkpoint-410", server, base, "/checkpoint", checkpoint, tokens[manager], 410, "closed")
    health_status, health = _request(base + "/health")
    healthy = health_status == 200 and health.get("ok") is True and health.get("closed") is True
    report.check(healthy, "close-health-200", health)


def _augment_serial(task_dir: Path) -> None:
    path = task_dir / "environment" / "task.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    scenario = config["scenario"]
    scenario["assignments"].append({
        "agent_id": _EXTRA_AGENT, "role": "reviewer", "subproblem_id": "review",
        "writable_paths": ["review.txt"], "primary_test_targets": ["result.txt"],
    })
    scenario["dependencies"].append({
        "dependency_id": "fixture.review.contract", "producer_subproblem": "marker_test",
        "consumer_subproblem": "review", "dependency_type": "file_contract",
        "contract": "verification.txt is complete", "integrated_probe_tests": ["result.txt"],
    })
    path.write_text(json.dumps(config, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def _mutate_record(name: str, lines: list[str], rng: Random) -> int:
    assert 3 <= len(lines) < 4096
    if name == "mutated-payload":
        candidates = [index for index, line in enumerate(lines) if json.loads(line).get("type") == "message"]
        assert candidates
        index = rng.choice(candidates)
        event = json.loads(lines[index])
        event["content"] += "-mutated"
        lines[index] = json.dumps(event, sort_keys=True, separators=(",", ":"))
    elif name == "deleted-line":
        index = rng.randrange(1, len(lines) - 1)
        del lines[index]
    elif name == "reordered-seq":
        index = rng.randrange(len(lines) - 1)
        lines[index], lines[index + 1] = lines[index + 1], lines[index]
    elif name == "broken-prev-hash":
        index = rng.randrange(1, len(lines))
        event = json.loads(lines[index])
        event["prev_hash"] = "0" * 64 if event["prev_hash"] != "0" * 64 else "1" * 64
        lines[index] = json.dumps(event, sort_keys=True, separators=(",", ":"))
    elif name == "truncated-line":
        index = rng.randrange(len(lines))
        lines[index] = lines[index][:rng.randrange(1, len(lines[index]))]
    elif name == "duplicated-line":
        index = rng.randrange(len(lines))
        lines.insert(index + 1, lines[index])
    else:
        assert name == "replayed-line"
        index = rng.randrange(len(lines) - 1)
        lines.append(lines[index])
    return index + 1


def _tamper_chain(report: _Report, hub: Any, path: Path, rng: Random) -> None:
    original = _optional_bytes(path)
    assert original.endswith(b"\n")
    clean_lines = original.decode("utf-8").splitlines()
    report.check(hub.verify_event_chain(path), "tamper-clean-chain-valid")
    for step, name in enumerate(_TAMPERS, 1):
        lines = clean_lines.copy()
        seq = _mutate_record(name, lines, rng)
        detail = {"step": step, "source_seq": seq}
        try:
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            report.check(not hub.verify_event_chain(path), f"tamper-{name}-rejected", detail)
        finally:
            path.write_bytes(original)
        report.check(hub.verify_event_chain(path), f"tamper-{name}-restore-valid", detail)


def _strict_isolation(report: _Report, task_dir: Path) -> None:
    label = f"strict-{task_dir.name}"
    paths = list(islice(task_dir.rglob("*"), _MAX_TREE_ENTRIES + 1))
    assert len(paths) <= _MAX_TREE_ENTRIES
    symlinks = [path for path in paths if path.is_symlink()]
    bytecode = [path for path in paths if path.suffix in (".pyc", ".pyo") or path.name == "__pycache__"]
    report.check(not symlinks, f"{label}-zero-symlinks", [path.relative_to(task_dir) for path in symlinks])
    report.check(not bytecode, f"{label}-zero-bytecode", [path.relative_to(task_dir) for path in bytecode])
    clean, clean_status = run_preflight([str(task_dir)], policy="strict-isolation")
    report.audits += 1
    passed = clean_status == 0 and clean["passed"] and clean["tasks_checked"] == clean["tasks_passed"] == 1
    if not report.check(passed, f"{label}-clean-preflight", clean["findings"]) or symlinks:
        return
    task_toml = task_dir / "task.toml"
    original = task_toml.read_bytes()
    closed_network = b'network_mode = "no-network"'
    assert closed_network in original
    try:
        task_toml.write_bytes(original.replace(closed_network, b'network_mode = "public"', 1))
        negative, status = run_preflight([str(task_dir)], policy="strict-isolation")
        report.audits += 1
        findings = negative["findings"]
        assert len(findings) <= _MAX_TREE_ENTRIES
        codes = [item["code"] for item in findings]
        caught = status == 1 and negative["tasks_failed"] == 1 and "strict-agent-network-open" in codes
        report.check(caught and not negative["passed"], f"{label}-network-mutation-detected", codes)
    finally:
        task_toml.write_bytes(original)


def _bundle_orders(report: _Report, task: Task, protocol: str, clean_dir: Path, root: Path, rng: Random) -> None:
    assert len(task.scenarios) == len(PROTOCOLS) == 5
    expected = _tree_sha256(clean_dir)
    reverse = task.scenarios[::-1]
    shuffled = list(task.scenarios)
    rng.shuffle(shuffled)
    if tuple(shuffled) in (task.scenarios, reverse):
        shuffled[0], shuffled[1] = shuffled[1], shuffled[0]
    assert tuple(shuffled) not in (task.scenarios, reverse)
    variants = [
        ("scenarios-reversed", replace(task, scenarios=reverse)),
        ("scenarios-shuffled", replace(task, scenarios=tuple(shuffled))),
    ]
    scenario = task.scenario(protocol)
    if scenario.concurrent_execution:
        assert len(scenario.assignments) == 2
        swapped = replace(scenario, assignments=scenario.assignments[::-1])
        variants.append(("roster-swapped", replace(task, scenarios=tuple(
            swapped if item.protocol == protocol else item for item in task.scenarios
        ))))
    for step, (label, reordered) in enumerate(variants, 1):
        assert reordered != task
        destination = root / "bundle-orders" / protocol / label
        generate_bundle(reordered, protocol, "strict-separate", destination)
        report.bundles += 1
        actual = _tree_sha256(destination)
        detail = {"step": step, "expected": expected, "actual": actual}
        matches = report.check(actual == expected, f"bundle-input-order-{protocol}-{label}", detail)
        report.deterministic_bundles += int(matches)


def _exercise_protocol(report: _Report, task: Task, protocol: str, root: Path, rng: Random) -> None:
    task_dir = root / protocol
    generate_bundle(task, protocol, "strict-separate", task_dir)
    report.bundles += 1
    _bundle_orders(report, task, protocol, task_dir, root, rng)
    _strict_isolation(report, task_dir)
    if protocol == "serial_specialists":
        _augment_serial(task_dir)
    hub = _load_hub(task_dir)
    if protocol == "async_manager":
        fixture = SimpleNamespace(state=hub.HubState(task_dir / "environment" / "task.json", root / "input-log"))
        fixture.state.tokens = {"fixture-manager": "manager", "fixture-peer": "test_agent"}
        _input_faults(report, hub, fixture, rng)
        _message_retry(report, hub, fixture, rng)
    seats = [item.agent_id for item in seat_assignments(task.scenario(protocol))]
    if protocol == "serial_specialists":
        seats.append(_EXTRA_AGENT)
    with _running_hub(hub, task_dir, root / "logs" / protocol, seats) as (server, base, tokens):
        if protocol in ("single", "async_private"):
            _silent_topology(report, protocol, task, server, base, tokens)
        elif protocol == "serial_specialists":
            _serial_topology(report, server, base, tokens, rng)
        else:
            _manager_topology(report, protocol, task, server, base, tokens, rng)
        if protocol == "async_manager":
            _auth_faults(report, task, server, base, tokens, rng)
            _close_and_body_faults(report, server, base, tokens)
    if protocol == "async_manager":
        _tamper_chain(report, hub, root / "logs" / protocol / "events.jsonl", rng)


def exercise_adversarial(report: _Report, task: Task, root: Path, rng: Random) -> None:
    assert len(PROTOCOLS) == 5 and not root.exists()
    root.mkdir(parents=True)
    for protocol in rng.sample(PROTOCOLS, len(PROTOCOLS)):
        _exercise_protocol(report, task, protocol, root, rng)
