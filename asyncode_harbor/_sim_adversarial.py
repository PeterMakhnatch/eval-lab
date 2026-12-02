from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from random import Random
from typing import TYPE_CHECKING, Any

from worldwatch.preflight import run_preflight

from .builder import generate_bundle
from .schema import PROTOCOLS, Task, seat_assignments

if TYPE_CHECKING:
    from .sim import _Report

_HTTP_TIMEOUT_SECONDS = 5
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_BODY_BYTES = 65536
_MAX_TREE_ENTRIES = 512
_TAMPERS = ("mutated-payload", "deleted-line", "reordered-seq", "broken-prev-hash", "truncated-line")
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
    return path.read_bytes() if path.exists() else b""


def _snapshot(server: Any) -> tuple[bytes, bytes, int, frozenset[str], bool]:
    state = server.state
    return (
        _optional_bytes(state.events_path), _optional_bytes(state.checkpoints_path),
        len(state.messages), frozenset(state.completed), state.closed,
    )


@contextmanager
def _running_hub(
    hub: Any, task_dir: Path, log_dir: Path, seats: list[str]
) -> Iterator[tuple[Any, str, dict[str, str]]]:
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


def _tamper_chain(report: _Report, hub: Any, path: Path, rng: Random) -> None:
    original = path.read_bytes()
    assert original.endswith(b"\n")
    report.check(hub.verify_event_chain(path), "tamper-clean-chain-valid")
    for name in _TAMPERS:
        lines = original.decode("utf-8").splitlines()
        assert 3 <= len(lines) <= 4096
        if name == "mutated-payload":
            candidates = [index for index, line in enumerate(lines) if json.loads(line).get("type") == "message"]
            assert candidates
            index = rng.choice(candidates)
            event = json.loads(lines[index])
            event["content"] += "-mutated"
            lines[index] = json.dumps(event, sort_keys=True, separators=(",", ":"))
        elif name == "deleted-line":
            del lines[rng.randrange(len(lines))]
        elif name == "reordered-seq":
            index = rng.randrange(len(lines) - 1)
            lines[index], lines[index + 1] = lines[index + 1], lines[index]
        elif name == "broken-prev-hash":
            index = 1 + rng.randrange(len(lines) - 1)
            event = json.loads(lines[index])
            event["prev_hash"] = "0" * 64 if event["prev_hash"] != "0" * 64 else "1" * 64
            lines[index] = json.dumps(event, sort_keys=True, separators=(",", ":"))
        else:
            index = rng.randrange(len(lines))
            lines[index] = lines[index][:-(1 + rng.randrange(len(lines[index]) - 1))]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        report.check(not hub.verify_event_chain(path), f"tamper-{name}-rejected")
        path.write_bytes(original)
        report.check(hub.verify_event_chain(path), f"tamper-{name}-restore-valid")


def _strict_isolation(report: _Report, task_dir: Path, root: Path) -> None:
    paths = list(task_dir.rglob("*"))
    assert len(paths) <= _MAX_TREE_ENTRIES
    symlinks = [path for path in paths if path.is_symlink()]
    bytecode = [path for path in paths if path.suffix in (".pyc", ".pyo") or path.name == "__pycache__"]
    report.check(not symlinks, "strict-clean-zero-symlinks", symlinks)
    report.check(not bytecode, "strict-clean-zero-bytecode", bytecode)
    clean, clean_status = run_preflight([str(task_dir)], policy="strict-isolation")
    report.check(clean_status == 0 and clean.get("passed") is True, "strict-clean-preflight", clean.get("findings"))
    mutant = root / "strict-network-mutant"
    shutil.copytree(task_dir, mutant)
    task_toml = mutant / "task.toml"
    original = task_toml.read_text(encoding="utf-8")
    assert 'network_mode = "no-network"' in original
    task_toml.write_text(original.replace('network_mode = "no-network"', 'network_mode = "public"', 1), encoding="utf-8")
    negative, negative_status = run_preflight([str(mutant)], policy="strict-isolation")
    findings = negative.get("findings", [])
    codes = {item.get("code") for item in findings if isinstance(item, dict)}
    caught = negative_status == 1 and negative.get("passed") is False and "strict-agent-network-open" in codes
    report.check(caught, "strict-network-mutation-detected", findings)


def _exercise_protocol(report: _Report, task: Task, protocol: str, root: Path, rng: Random) -> None:
    task_dir = root / protocol
    generate_bundle(task, protocol, "strict-separate", task_dir)
    report.bundles += 1
    if protocol == "serial_specialists":
        _augment_serial(task_dir)
    hub = _load_hub(task_dir)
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
        _strict_isolation(report, task_dir, root)


def exercise_adversarial(report: _Report, task: Task, root: Path, rng: Random) -> None:
    assert len(PROTOCOLS) == 5 and not root.exists()
    root.mkdir(parents=True)
    for protocol in rng.sample(PROTOCOLS, len(PROTOCOLS)):
        _exercise_protocol(report, task, protocol, root, rng)
