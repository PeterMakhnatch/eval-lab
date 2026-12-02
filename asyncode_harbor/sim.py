from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import threading
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any

from asyncode_harbor._sim_dag import exercise_catalog, exercise_dag
from asyncode_harbor._sim_replan import exercise_replan
from asyncode_harbor.builder import generate_bundle, task_name
from asyncode_harbor.schema import fixture_catalog, load_catalog, seat_assignments

_SOURCE = Path("/Users/petermakhnatch/Developer/AsynCodeBench")
_PROTOCOLS = ("single", "serial_specialists", "async_private", "caid_manager", "async_manager")
_PROFILES = ("seats-shared", "strict-separate")
_REGRESSIONS = Path(__file__).with_name("sim_regressions.json")
_HARBOR_TASK_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*/[a-zA-Z0-9][a-zA-Z0-9._-]*")
_FIXED_SEEDS = (0,)
_MAX_REGRESSIONS = 512
_MAX_TASKS = 64
_MAX_ASSIGNMENTS = 64
_MAX_DEPENDENCIES = 64
_MAX_TREE_ENTRIES = 512
_MAX_FILE_BYTES = 16 * 1024 * 1024
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_DETAIL_CHARS = 6000
_AUDIT_TIMEOUT_SECONDS = 45
_HTTP_TIMEOUT_SECONDS = 5


class _Report:
    def __init__(self, seed: int) -> None:
        self.seed = seed
        self.checks = 0
        self.failures: list[dict[str, Any]] = []
        self.audits = 0
        self.bundles = 0
        self.deterministic_bundles = 0

    def check(self, condition: bool, invariant: str, detail: Any = "") -> bool:
        self.checks += 1
        if not condition:
            self.failures.append({
                "seed": self.seed,
                "invariant": invariant,
                "detail": str(detail)[:_MAX_DETAIL_CHARS],
            })
        return condition

    def summary(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "checks": self.checks,
            "audits": self.audits,
            "bundles": self.bundles,
            "deterministic_bundles": self.deterministic_bundles,
            "failures": self.failures,
        }


def _regression_seeds() -> list[int]:
    rows = json.loads(_REGRESSIONS.read_text(encoding="utf-8"))
    assert isinstance(rows, list) and len(rows) <= _MAX_REGRESSIONS
    seeds: list[int] = []
    for row in rows:
        value = row if type(row) is int else row.get("seed")
        assert type(value) is int and 0 <= value <= 2**64 - 1
        seeds.append(value)
    return seeds


def _tree_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    count = 0
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        count += 1
        assert count <= _MAX_TREE_ENTRIES
        relative = path.relative_to(root).as_posix().encode("utf-8")
        assert not path.is_symlink()
        if path.is_dir():
            digest.update(b"D" + len(relative).to_bytes(4, "big") + relative)
            continue
        assert path.is_file() and path.stat().st_size <= _MAX_FILE_BYTES
        payload = path.read_bytes()
        digest.update(b"F" + len(relative).to_bytes(4, "big") + relative)
        digest.update(len(payload).to_bytes(8, "big") + payload)
    return digest.hexdigest()


def _audit(report: _Report, executable: str | None, task_dir: Path, profile: str) -> None:
    policy = "standard" if profile == "seats-shared" else "strict-isolation"
    report.audits += 1
    if executable is None:
        report.check(False, "harbor-audit-available", "harbor-audit was not found on PATH")
        return
    argv = [executable, "preflight", str(task_dir), "--policy", policy, "--json"]
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=_AUDIT_TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        report.check(False, f"preflight-{policy}-completed", f"{type(exc).__name__}: {exc}")
        return
    parsed: Any = None
    parse_error = ""
    try:
        parsed = json.loads(proc.stdout)
    except (ValueError, TypeError) as exc:
        parse_error = f"{type(exc).__name__}: {exc}"
    detail = {
        "returncode": proc.returncode,
        "stdout": proc.stdout[-_MAX_DETAIL_CHARS:],
        "stderr": proc.stderr[-_MAX_DETAIL_CHARS:],
        "parse_error": parse_error,
    }
    report.check(proc.returncode == 0, f"preflight-{policy}-exit", detail)
    report.check(isinstance(parsed, dict), f"preflight-{policy}-json", detail)
    if isinstance(parsed, dict):
        report.check(
            parsed.get("passed") is True and parsed.get("policy") == policy,
            f"preflight-{policy}-passed", parsed,
        )


def _check_task_toml(report: _Report, task_dir: Path, profile: str, protocol: str) -> None:
    doc = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    label = f"{profile}-{protocol}"
    name = doc["task"]["name"]
    report.check(_HARBOR_TASK_NAME.fullmatch(name) is not None and ".." not in name, f"task-name-harbor-valid-{label}", name)
    seats = doc.get("agents", {})
    assert len(seats) <= _MAX_ASSIGNMENTS + 1
    report.check(bool(seats) and not any(seats.values()), f"seat-tables-empty-{label}", seats)
    instructions = [seat for seat in seats if not (task_dir / "instructions" / f"{seat}.md").is_file()]
    report.check(not instructions, f"seat-instructions-present-{label}", instructions)
    agent, verifier = doc["agent"], doc["verifier"]
    if profile == "strict-separate":
        isolated = (agent.get("network_mode") == "no-network" and verifier.get("network_mode") == "no-network"
                    and verifier.get("environment_mode") == "separate")
    else:
        isolated = agent.get("network_mode") == "public" and "environment_mode" not in verifier
    report.check(isolated, f"task-isolation-keys-{label}", {"agent": agent, "verifier": verifier})


def _load_hub(report: _Report, task_dir: Path) -> Any | None:
    path = task_dir / "environment" / "hub" / "async_hub.py"
    if not report.check(path.is_file(), "generated-hub-present", path):
        return None
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("_asyncode_sim_hub", path)
    if not report.check(spec is not None and spec.loader is not None, "generated-hub-loadable", path):
        return None
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _find_assignment(task: Any, protocol: str, subproblem_id: str) -> Any:
    scenario = task.scenario(protocol)
    matches = [a for a in scenario.assignments if a.subproblem_id == subproblem_id]
    assert len(matches) == 1
    return matches[0]


def _check_allowed_send(report: _Report, hub: Any, task: Any, protocol: str, task_dir: Path) -> None:
    scenario = task.scenario(protocol)
    config = json.loads((task_dir / "environment" / "task.json").read_text(encoding="utf-8"))
    assignments = scenario.assignments
    assert len(assignments) <= _MAX_ASSIGNMENTS
    senders = [a.agent_id for a in assignments]
    recipients = [*senders, "manager", "unknown"]
    if protocol in ("single", "async_private"):
        for sender in senders:
            for recipient in recipients:
                report.check(
                    not hub.allowed_send(config, sender, recipient, set(senders)),
                    f"{protocol}-silent-channel", f"{sender}->{recipient}",
                )
        return
    if protocol == "serial_specialists":
        dependencies = scenario.dependencies
        assert dependencies and len(dependencies) <= _MAX_DEPENDENCIES
        first = dependencies[0]
        producer = _find_assignment(task, protocol, first.producer_subproblem)
        consumer = _find_assignment(task, protocol, first.consumer_subproblem)
        args = (config, producer.agent_id, consumer.agent_id)
        report.check(not hub.allowed_send(*args, set()), "serial-handoff-requires-completion")
        report.check(hub.allowed_send(*args, {producer.agent_id}), "serial-next-handoff-allowed")
        report.check(
            not hub.allowed_send(config, consumer.agent_id, producer.agent_id, {consumer.agent_id}),
            "serial-reverse-handoff-rejected",
        )
        if len(dependencies) > 1:
            later = dependencies[1]
            later_consumer = _find_assignment(task, protocol, later.consumer_subproblem)
            report.check(
                not hub.allowed_send(config, producer.agent_id, later_consumer.agent_id, {producer.agent_id}),
                "serial-non-next-handoff-rejected",
            )
        return
    seats = seat_assignments(scenario)
    specialist_ids = {a.agent_id for a in assignments}
    manager = [a.agent_id for a in seats if a.agent_id not in specialist_ids]
    specialists = [a.agent_id for a in seats if a.agent_id in specialist_ids]
    if not report.check(len(manager) == 1 and len(specialists) >= 2, f"{protocol}-manager-seats", seats):
        return
    hub_manager = manager[0]
    first, second = specialists[:2]
    report.check(hub.allowed_send(config, first, hub_manager, set()), f"{protocol}-specialist-manager")
    report.check(hub.allowed_send(config, hub_manager, first, set()), f"{protocol}-manager-specialist")
    report.check(not hub.allowed_send(config, first, second, set()), f"{protocol}-peer-rejected")
    report.check(not hub.allowed_send(config, first, "unknown", set()), f"{protocol}-unknown-rejected")


def _check_chain(report: _Report, hub: Any, root: Path, rng: Random) -> None:
    log_dir = root / "chain"
    nonce = rng.getrandbits(64)
    first = hub.append_event(log_dir, {"type": "sim", "iteration": 0, "nonce": nonce})
    second = hub.append_event(log_dir, {"type": "sim", "iteration": 1, "nonce": nonce + 1})
    path = log_dir / "events.jsonl"
    report.check(first.get("seq") == 1 and second.get("seq") == 2, "chain-sequence", (first, second))
    report.check(second.get("prev_hash") == first.get("entry_hash"), "chain-previous-hash", (first, second))
    report.check(hub.verify_event_chain(path), "chain-valid")
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    altered = json.loads(lines[0])
    altered["nonce"] = nonce ^ 1
    path.write_text(json.dumps(altered, sort_keys=True) + "\n" + lines[1] + "\n", encoding="utf-8")
    report.check(not hub.verify_event_chain(path), "chain-tamper-rejected")


def _request(url: str, payload: bytes | None = None, token: str | None = None) -> tuple[int, str]:
    request = urllib.request.Request(url, data=payload, method="GET" if payload is None else "POST")
    if payload is not None:
        request.add_header("Content-Type", "application/json")
    if token is not None:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT_SECONDS) as response:
            body = response.read(_MAX_RESPONSE_BYTES + 1)
            assert len(body) <= _MAX_RESPONSE_BYTES
            return response.status, body.decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read(_MAX_RESPONSE_BYTES + 1)
        assert len(body) <= _MAX_RESPONSE_BYTES
        return exc.code, body.decode("utf-8")


def _check_http(report: _Report, hub: Any, task: Any, task_dir: Path, root: Path, rng: Random) -> None:
    scenario = task.scenario("async_manager")
    seats = seat_assignments(scenario)
    specialist_ids = {a.agent_id for a in scenario.assignments}
    managers = [a.agent_id for a in seats if a.agent_id not in specialist_ids]
    specialists = [a.agent_id for a in seats if a.agent_id in specialist_ids]
    if not report.check(len(managers) == 1 and len(specialists) >= 2, "http-manager-and-recipients", seats):
        return
    manager = managers[0]
    recipient, other = specialists[:2]
    nonce = f"private-{rng.getrandbits(64)}"
    message = json.dumps({"sender": manager, "recipient": recipient, "content": nonce}).encode()
    server = hub.create_server("127.0.0.1", 0, task_dir / "environment" / "task.json", root / "http-logs")
    tokens = {seat: "token-" + seat for seat in (manager, *specialists)}
    server.state.tokens = {token: seat for seat, token in tokens.items()}
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        thread.start()
        send_status, _ = _request(base + "/send", message, tokens[manager])
        report.check(send_status == 200, "http-private-send", send_status)
        inbox_status, inbox_body = _request(base + f"/inbox?seat={recipient}", token=tokens[recipient])
        other_status, other_body = _request(base + f"/inbox?seat={other}", token=tokens[other])
        leak_status, _ = _request(base + f"/inbox?seat={recipient}", token=tokens[other])
        report.check(inbox_status == 200 and nonce in inbox_body, "http-recipient-sees-message", inbox_body)
        report.check(other_status == 200 and nonce not in other_body, "http-other-cannot-see-message", other_body)
        report.check(leak_status == 403, "http-cross-seat-inbox-refused", leak_status)
        close_status, _ = _request(base + "/admin/close", b"")
        repeat_status, _ = _request(base + "/admin/close", b"")
        send_after_status, _ = _request(base + "/send", message, tokens[manager])
        health_status, health_body = _request(base + "/health")
        report.check(close_status == 200, "http-first-close-succeeds", close_status)
        report.check(repeat_status == 410, "http-repeated-close-410", repeat_status)
        report.check(send_after_status == 410, "http-post-close-send-410", send_after_status)
        report.check(health_status == 200, "http-health-after-close", health_body)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=_HTTP_TIMEOUT_SECONDS)
    report.check(not thread.is_alive(), "http-server-stopped")
    events = (root / "http-logs" / "events.jsonl").read_text(encoding="utf-8").splitlines()
    closes = [line for line in events[:256] if json.loads(line).get("type") == "close"]
    report.check(len(closes) == 1, "http-close-appended-once", closes)
    report.check(hub.verify_event_chain(root / "http-logs" / "events.jsonl"), "http-chain-valid")


def _check_ingestion(report: _Report) -> dict[str, int]:
    catalog = load_catalog(_SOURCE)
    report.check(len(catalog.tasks) == 19, "real-catalog-19-tasks", len(catalog.tasks))
    assert len(catalog.tasks) <= _MAX_TASKS
    scenarios = 0
    for task in catalog.tasks:
        report.check(len(task.scenarios) == len(_PROTOCOLS), "real-task-five-protocols", task.task_id)
        report.check({s.protocol for s in task.scenarios} == set(_PROTOCOLS), "real-task-protocol-set", task.task_id)
        budgets = {
            (s.budget.tokens, s.budget.turns, s.budget.tests, s.budget.wall_clock_seconds)
            for s in task.scenarios
        }
        report.check(len(budgets) == 1, "real-task-equal-pace-budgets", task.task_id)
        scenarios += len(task.scenarios)
    report.check(scenarios == 95, "real-catalog-95-scenarios", scenarios)
    names = {task_name(task, protocol, profile) for task in catalog.tasks for protocol in _PROTOCOLS for profile in _PROFILES}
    valid = all(_HARBOR_TASK_NAME.fullmatch(name) is not None and ".." not in name for name in names)
    expected = len(catalog.tasks) * len(_PROTOCOLS) * len(_PROFILES)
    report.check(valid and len(names) == expected, "real-task-names-harbor-valid-unique", sorted(names)[:3])
    return {"real_tasks": len(catalog.tasks), "real_scenarios": scenarios, **exercise_catalog(report, catalog.tasks)}


def _generate_and_check(report: _Report, root: Path, rng: Random) -> None:
    task = fixture_catalog().select()
    executable = shutil.which("harbor-audit")
    hashes: dict[tuple[str, str], str] = {}
    for pass_index in range(2):
        for profile in _PROFILES:
            for protocol in _PROTOCOLS:
                key = (profile, protocol)
                task_dir = root / f"pass-{pass_index}" / profile / protocol
                generate_bundle(task, protocol, profile, task_dir)
                report.bundles += 1
                digest = _tree_sha256(task_dir)
                if pass_index == 0:
                    hashes[key] = digest
                    _audit(report, executable, task_dir, profile)
                    _check_task_toml(report, task_dir, profile, protocol)
                    if profile == "seats-shared":
                        hub = _load_hub(report, task_dir)
                        if hub is not None:
                            _check_allowed_send(report, hub, task, protocol, task_dir)
                            if protocol == "async_manager":
                                _check_chain(report, hub, root / "runtime", rng)
                                _check_http(report, hub, task, task_dir, root / "runtime", rng)
                else:
                    report.check(hashes[key] == digest, f"determinism-{profile}-{protocol}", (hashes[key], digest))
                    report.deterministic_bundles += int(hashes[key] == digest)
                bytecode = [p for p in task_dir.rglob("*.pyc")]
                report.check(not bytecode, f"no-bytecode-{profile}-{protocol}", bytecode)


def _execute_seed(seed: int) -> dict[str, Any]:
    report = _Report(seed)
    rng = Random(seed)
    summary: dict[str, Any] = {}
    try:
        summary.update(_check_ingestion(report))
        with TemporaryDirectory(prefix="asyncode-harbor-sim-") as temporary:
            root = Path(temporary)
            _generate_and_check(report, root, rng)
            from asyncode_harbor._sim_adversarial import exercise_adversarial
            exercise_adversarial(report, fixture_catalog().select(), root / "adversarial", rng)
        summary.update(exercise_dag(report, fixture_catalog().select(), rng))
        summary.update(exercise_replan(report, fixture_catalog().select(), rng))
    except Exception as exc:
        report.check(False, "scenario-completed", f"{type(exc).__name__}: {exc}")
    summary.update(report.summary())
    summary["ok"] = not report.failures
    return summary


def run_sim() -> dict[str, Any]:
    sys.dont_write_bytecode = True
    seeds = list(dict.fromkeys([*_FIXED_SEEDS, *_regression_seeds()]))
    reports = [_execute_seed(seed) for seed in seeds]
    failures = sum((row["failures"] for row in reports), [])
    return {
        "ok": not failures,
        "seeds": seeds,
        "checks": sum(row["checks"] for row in reports),
        "audits": sum(row["audits"] for row in reports),
        "bundles": sum(row["bundles"] for row in reports),
        "deterministic_bundles": sum(row["deterministic_bundles"] for row in reports),
        "real_tasks": reports[0].get("real_tasks", 0) if reports else 0,
        "real_scenarios": reports[0].get("real_scenarios", 0) if reports else 0,
        "real_dag_cyclic": reports[0].get("real_dag_cyclic", 0) if reports else 0,
        "dag_runs": sum(row.get("dag_runs", 0) for row in reports),
        "dag_mutants": sum(row.get("dag_mutants", 0) for row in reports),
        "dag_mutants_caught": sum(row.get("dag_mutants_caught", 0) for row in reports),
        "replan_walks": sum(row.get("replan_walks", 0) for row in reports),
        "replan_faults": sum(row.get("replan_faults", 0) for row in reports),
        "replan_mutants": sum(row.get("replan_mutants", 0) for row in reports),
        "replan_mutants_caught": sum(row.get("replan_mutants_caught", 0) for row in reports),
        "failure_count": len(failures),
        "failures": failures,
        "seed_reports": reports,
    }


def main() -> int:
    report = run_sim()
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
