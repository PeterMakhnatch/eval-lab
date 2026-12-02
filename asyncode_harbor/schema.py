from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath

PROTOCOLS = ("single", "serial_specialists", "async_private", "caid_manager", "async_manager")
ISOLATION_PROFILES = ("seats-shared", "strict-separate")
_INDEX = "manifests/release/v0.4/task_index.json"
_REGISTRY = "configs/evaluation/protocol_registry.v2.json"
_IMAGES = "configs/environments/official_task_images.v0.4.json"

@dataclass(frozen=True)
class Assignment:
    agent_id: str
    role: str
    subproblem_id: str
    writable_paths: tuple[str, ...]
    primary_test_targets: tuple[str, ...]

@dataclass(frozen=True)
class DependencyPoint:
    dependency_id: str
    producer_subproblem: str
    consumer_subproblem: str
    dependency_type: str
    contract: str
    integrated_probe_tests: tuple[str, ...]

@dataclass(frozen=True)
class Budget:
    tokens: int
    turns: int
    tests: int
    wall_clock_seconds: int
    manager_tokens: int | None = None
    manager_turns: int | None = None
    manager_event_turns: int | None = None
    manager_active_seconds_total: int | None = None

@dataclass(frozen=True)
class Scenario:
    protocol: str
    scenario_id: str
    execution_mode: str
    information_profile: str
    communication_condition: str
    concurrent_execution: bool
    integration_policy: str
    message_delivery_policy: str
    assignments: tuple[Assignment, ...]
    dependencies: tuple[DependencyPoint, ...]
    budget: Budget
    profile_id: str
    execution_profile: str
    policy: str

@dataclass(frozen=True)
class Task:
    task_id: str
    source_task_id: str
    repository: str
    problem_statement: str
    evaluator_command: tuple[str, ...]
    test_targets: tuple[str, ...]
    image: str
    runtime_root: str
    scenarios: tuple[Scenario, ...]
    fixture: bool = False

    def scenario(self, protocol: str) -> Scenario:
        for scenario in self.scenarios:
            if scenario.protocol == protocol:
                return scenario
        raise ValueError(f"unknown protocol {protocol!r} for task {self.task_id}")

@dataclass(frozen=True)
class Catalog:
    release: str
    source_dir: str
    tasks: tuple[Task, ...]

    def select(self, task_id: str | None = None) -> Task:
        if not self.tasks:
            raise ValueError("catalog has no tasks")
        if task_id is None:
            return sorted(self.tasks, key=lambda task: task.task_id)[0]
        for task in self.tasks:
            if task.task_id == task_id:
                return task
        raise ValueError(f"unknown task_id {task_id!r}")

def _text(record: dict, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"required nonempty string: {key}")
    return value

def _positive(record: dict, key: str) -> int:
    value = record.get(key)
    if type(value) is not int or value <= 0:
        raise ValueError(f"required positive integer: {key}")
    return value

def _strings(record: dict, key: str) -> tuple[str, ...]:
    value = record.get(key)
    if not isinstance(value, list) or not value:
        raise ValueError(f"required nonempty string list: {key}")
    if any(not isinstance(item, str) or not item for item in value):
        raise ValueError(f"invalid string list: {key}")
    return tuple(value)

def _read_json(root: Path, relative: str) -> dict:
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise ValueError("artifact path must be a safe relative POSIX path")
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or str(path) != relative:
        raise ValueError(f"unsafe artifact path: {relative!r}")
    artifact = root.joinpath(*path.parts)
    try:
        artifact.resolve().relative_to(root)
    except (OSError, ValueError) as error:
        raise ValueError(f"artifact escapes source directory: {relative}") from error
    if not artifact.is_file():
        raise ValueError(f"missing artifact: {relative}")
    try:
        value = json.loads(artifact.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read JSON artifact {relative}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"JSON artifact must contain an object: {relative}")
    return value

def _assignments(raw: dict) -> tuple[Assignment, ...]:
    records = raw.get("assignments")
    if not isinstance(records, list) or not records:
        raise ValueError("scenario requires assignments")
    assignments = tuple(Assignment(
        _text(item, "agent_id"), _text(item, "role"), _text(item, "subproblem_id"),
        _strings(item, "writable_paths"), _strings(item, "primary_test_targets")
    ) for item in records)
    identifiers = [item.agent_id for item in assignments]
    if len(set(identifiers)) != len(identifiers) or "main" in identifiers or "manager" in identifiers:
        raise ValueError("scenario agent IDs must be unique specialist IDs")
    return assignments

def _dependencies(raw: dict, metrics: dict, scenario_id: str) -> tuple[DependencyPoint, ...]:
    records = metrics.get("dependency_points")
    if records is None:
        records = raw.get("dependency_annotations")
    if not isinstance(records, list):
        raise ValueError("scenario requires dependency annotations")
    result = []
    for position, item in enumerate(records, 1):
        dependency_id = item.get("dependency_id", f"{scenario_id}.dependency-{position:02d}")
        contract = item.get("contract_summary", item.get("description"))
        probes = item.get("integrated_probe_tests", [])
        if not isinstance(dependency_id, str) or not dependency_id:
            raise ValueError("dependency requires a stable ID")
        if not isinstance(contract, str) or not contract or not isinstance(probes, list):
            raise ValueError("dependency requires a contract and probe list")
        if any(not isinstance(probe, str) or not probe for probe in probes):
            raise ValueError("dependency probes must be strings")
        result.append(DependencyPoint(
            dependency_id, _text(item, "producer_subproblem"), _text(item, "consumer_subproblem"),
            _text(item, "dependency_type"), contract, tuple(probes)
        ))
    if len({item.dependency_id for item in result}) != len(result):
        raise ValueError(f"duplicate dependency IDs in {scenario_id}")
    return tuple(result)

def _validate_scenario(scenario: Scenario, agent_count: int) -> None:
    expected = 1 if scenario.protocol == "single" else agent_count
    if len(scenario.assignments) != expected or agent_count != len(scenario.assignments):
        raise ValueError(f"assignment count mismatch in {scenario.scenario_id}")
    if scenario.protocol == "single" and scenario.concurrent_execution:
        raise ValueError("single protocol cannot execute concurrently")
    if scenario.protocol == "serial_specialists" and scenario.concurrent_execution:
        raise ValueError("serial protocol cannot execute concurrently")
    if scenario.protocol in ("async_private", "caid_manager") and not scenario.concurrent_execution:
        raise ValueError("asynchronous protocols require concurrent execution")
    budget = scenario.budget
    manager = (budget.manager_tokens, budget.manager_turns, budget.manager_event_turns,
               budget.manager_active_seconds_total)
    if scenario.protocol == "async_manager":
        if any(type(value) is not int or value <= 0 for value in manager):
            raise ValueError("async manager requires positive manager budgets")
    elif any(value is not None for value in manager):
        raise ValueError("only async manager may have manager budgets")

def _scenario(protocol: str, meta: dict, raw: dict, metrics: dict,
              registry: dict, profiles: dict) -> Scenario:
    profile_path = _text(registry[protocol], "execution_profile")
    profile = profiles[profile_path]
    concurrent = raw.get("concurrent_execution")
    if type(concurrent) is not bool:
        raise ValueError("concurrent_execution must be Boolean")
    scenario = Scenario(
        protocol, _text(meta, "scenario_id"), _text(raw, "execution_mode"),
        _text(raw, "information_profile"), _text(raw, "communication_condition"),
        concurrent, _text(raw, "integration_policy"),
        _text(raw, "message_delivery_policy"), _assignments(raw),
        _dependencies(raw, metrics, _text(meta, "scenario_id")),
        Budget(_positive(raw, "token_budget_per_agent"), _positive(raw, "step_budget_per_agent"),
               _positive(raw, "test_budget_per_agent"), _positive(raw, "wall_clock_budget_seconds")),
        _text(profile, "profile_id"), profile_path, registry[protocol].get("policy", protocol)
    )
    if scenario.execution_mode != _text(meta, "execution_mode"):
        raise ValueError("execution mode differs between index and scenario")
    if scenario.communication_condition != _text(meta, "communication_condition"):
        raise ValueError("communication condition differs between index and scenario")
    if scenario.concurrent_execution != meta.get("concurrent_execution"):
        raise ValueError("concurrency differs between index and scenario")
    _validate_scenario(scenario, _positive(meta, "agent_count"))
    return scenario

def _async_manager(source: Scenario, registry: dict, profiles: dict) -> Scenario:
    entry = registry["async_manager"]
    profile_path = _text(entry, "execution_profile")
    profile = profiles[profile_path]
    manager = profile.get("manager_budget")
    semantics = profile.get("iteration_semantics")
    protocol = profile.get("protocols", {}).get("async_manager", {})
    if not isinstance(manager, dict) or not isinstance(semantics, dict) or not isinstance(protocol, dict):
        raise ValueError("v4 profile requires async manager budgets")
    event_turns = _positive(semantics, "async_manager_event_limit")
    if event_turns != _positive(protocol, "manager_max_iterations"):
        raise ValueError("async manager event budget mismatch")
    budget = replace(source.budget, manager_tokens=_positive(manager, "manager_max_tokens_total"),
        manager_turns=_positive(manager, "manager_max_iterations_total"), manager_event_turns=event_turns,
        manager_active_seconds_total=_positive(manager, "manager_max_active_seconds_total"))
    scenario_id = source.scenario_id.replace(".async-message.", ".async-manager.")
    if scenario_id == source.scenario_id:
        scenario_id = f"{source.scenario_id}.async-manager"
    result = replace(source, protocol="async_manager", scenario_id=scenario_id, budget=budget,
        profile_id=_text(profile, "profile_id"), execution_profile=profile_path,
        policy=_text(entry, "policy"))
    _validate_scenario(result, len(result.assignments))
    return result

def _load_task(root: Path, entry: dict, registry: dict, profiles: dict, images: dict) -> Task:
    artifacts = entry.get("artifacts")
    if not isinstance(artifacts, dict):
        raise ValueError("task index entry requires artifacts")
    raw_task = _read_json(root, _text(artifacts.get("task", {}), "path"))
    raw_scenarios = _read_json(root, _text(artifacts.get("scenarios", {}), "path"))
    metrics = _read_json(root, _text(artifacts.get("metrics", {}), "path"))
    source_task_id = _text(entry, "source_task_id")
    if _text(raw_task, "task_id") != source_task_id or _text(raw_scenarios, "task_id") != source_task_id:
        raise ValueError(f"source task ID mismatch: {source_task_id}")
    records = raw_scenarios.get("scenarios")
    if not isinstance(records, list):
        raise ValueError(f"scenario artifact requires a list: {source_task_id}")
    by_id = {_text(item, "scenario_id"): item for item in records}
    if len(by_id) != len(records):
        raise ValueError(f"duplicate source scenarios: {source_task_id}")
    scenarios = []
    protocol_meta = entry.get("protocols", {})
    for protocol in PROTOCOLS[:4]:
        meta = protocol_meta.get(protocol, {})
        source_id = _text(meta, "source_scenario_id")
        if source_id not in by_id:
            raise ValueError(f"missing source scenario: {source_id}")
        scenarios.append(_scenario(protocol, meta, by_id[source_id], metrics, registry, profiles))
    scenarios.append(_async_manager(scenarios[3], registry, profiles))
    points = metrics.get("dependency_points", [])
    if len(points) != _positive(entry, "dependency_point_count"):
        raise ValueError(f"dependency count mismatch: {source_task_id}")
    image = images.get(_text(entry, "task_id"))
    if image is None or _text(image, "source_task_id") != source_task_id:
        raise ValueError(f"missing or mismatched image: {source_task_id}")
    if _text(image, "status") != "published":
        raise ValueError(f"unpublished image: {source_task_id}")
    digest = _text(image, "digest")
    runtime_root = image.get("runtime_root", "/workspace")
    if len(digest) != 71 or not digest.startswith("sha256:"):
        raise ValueError(f"invalid image digest: {source_task_id}")
    if not isinstance(runtime_root, str) or not runtime_root.startswith("/"):
        raise ValueError(f"invalid runtime root: {source_task_id}")
    return Task(_text(entry, "task_id"), source_task_id, _text(entry, "repository"),
        _text(raw_task, "problem_statement"), _strings(raw_task, "evaluator_command"),
        _strings(raw_task, "test_targets"), f"{_text(image, 'image')}@{digest}", runtime_root, tuple(scenarios))

def load_source(source_dir: str | Path) -> Catalog:
    root = Path(source_dir).expanduser().resolve()
    index = _read_json(root, _INDEX)
    registry_document = _read_json(root, _REGISTRY)
    registry = registry_document.get("protocols")
    if not isinstance(registry, dict) or set(registry) != set(PROTOCOLS):
        raise ValueError("protocol registry must contain exactly the five supported protocols")
    if registry["async_manager"].get("scenario_source_protocol") != "caid_manager":
        raise ValueError("async manager must clone caid_manager")
    profiles = {_text(item, "execution_profile"): _read_json(root, _text(item, "execution_profile"))
                for item in registry.values()}
    image_records = _read_json(root, _IMAGES).get("records")
    entries = index.get("tasks")
    if not isinstance(image_records, list) or not isinstance(entries, list):
        raise ValueError("task index and image records must be lists")
    images = {_text(item, "task_id"): item for item in image_records}
    if len(images) != len(image_records):
        raise ValueError("duplicate image task IDs")
    tasks = tuple(_load_task(root, entry, registry, profiles, images) for entry in entries)
    if len(tasks) != 19 or len(tasks) != _positive(index, "task_count"):
        raise ValueError("release must contain exactly 19 tasks")
    if len({task.task_id for task in tasks}) != len(tasks) or set(images) != {task.task_id for task in tasks}:
        raise ValueError("task IDs and image records must correspond uniquely")
    if sum(len(task.scenarios[:4]) for task in tasks) != _positive(index, "scenario_count"):
        raise ValueError("base scenario count mismatch")
    if sum(len(task.scenarios) for task in tasks) != _positive(index, "total_protocol_condition_count"):
        raise ValueError("total protocol condition count mismatch")
    dependencies = sum(len(task.scenario("single").dependencies) for task in tasks)
    if dependencies != _positive(index, "dependency_point_count"):
        raise ValueError("release dependency count mismatch")
    return Catalog(_text(index, "release_version"), str(root), tasks)

def fixture_catalog() -> Catalog:
    specialists = (
        Assignment("marker_agent", "marker", "marker", ("result.txt",), ("result.txt",)),
        Assignment("test_agent", "test", "marker_test", ("verification.txt",), ("result.txt",))
    )
    dependency = DependencyPoint("fixture.marker.contract", "marker", "marker_test", "file_contract",
        "result.txt contains exactly resolved", ("result.txt",))
    modes = {
        "single": ("iterative_single", "complete-task", "not_applicable", False),
        "serial_specialists": ("serial_specialists", "private-workspace", "completed_artifact_handoff", False),
        "async_private": ("async_private", "private-workspace", "none_in_flight", True),
        "caid_manager": ("async_message", "private-workspace", "structured_message_and_artifact", True)
    }
    scenarios = []
    for protocol in PROTOCOLS[:4]:
        mode, information, communication, concurrent = modes[protocol]
        assignments = (Assignment("integrator", "solo", "full_task", ("result.txt", "verification.txt"),
                                  ("result.txt",)),) if protocol == "single" else specialists
        scenarios.append(Scenario(protocol, f"fixture.marker.{protocol}", mode, information, communication,
            concurrent, "Integrate final artifacts before evaluation", "Apply the protocol message policy",
            assignments, (dependency,), Budget(4000, 12, 4, 600), "fixture-v2", "fixture/v2", protocol))
    manager = replace(scenarios[3], protocol="async_manager", scenario_id="fixture.marker.async_manager",
        budget=replace(scenarios[3].budget, manager_tokens=16000, manager_turns=24,
                       manager_event_turns=8, manager_active_seconds_total=1200),
        profile_id="fixture-v4", execution_profile="fixture/v4", policy="async-manager-online-v2-budgeted")
    scenarios.append(manager)
    task = Task("fixture:marker", "fixture:marker", "fixture/marker",
        "Replace the initial pending contents of result.txt with exactly resolved.",
        ("python", "-c", "from pathlib import Path; assert Path('result.txt').read_text().strip() == 'resolved'"),
        ("result.txt",), "python:3.12-alpine@sha256:" + "0" * 64, "/workspace", tuple(scenarios), True)
    return Catalog("fixture-v1", "<fixture>", (task,))

def load_catalog(source_dir: str | Path | None = None, fixture_sample: bool = False) -> Catalog:
    if fixture_sample == (source_dir is not None):
        raise ValueError("select exactly one of source_dir or fixture_sample")
    if fixture_sample:
        return fixture_catalog()
    assert source_dir is not None
    return load_source(source_dir)

def catalog_summary(catalog: Catalog) -> dict:
    tasks = sorted(catalog.tasks, key=lambda task: task.task_id)
    return {
        "release": catalog.release, "source_dir": catalog.source_dir, "task_count": len(tasks),
        "protocols": list(PROTOCOLS), "scenario_count": sum(len(task.scenarios) for task in tasks),
        "dependency_point_count": sum(len(task.scenario("single").dependencies) for task in tasks),
        "tasks": [{"task_id": task.task_id, "source_task_id": task.source_task_id,
                   "repository": task.repository, "fixture": task.fixture,
                   "scenario_count": len(task.scenarios)} for task in tasks]
    }

def seat_assignments(scenario: Scenario) -> tuple[Assignment, ...]:
    if scenario.protocol not in ("caid_manager", "async_manager"):
        return scenario.assignments
    return scenario.assignments + (Assignment("manager", "manager", "manager", (), ()),)

def bundle_payload(task: Task, scenario: Scenario) -> dict:
    if scenario not in task.scenarios:
        raise ValueError("scenario does not belong to task")
    task_data = {key: value for key, value in asdict(task).items() if key != "scenarios"}
    scenario_data = asdict(scenario)
    if scenario.concurrent_execution:
        scenario_data["assignments"] = sorted(
            scenario_data["assignments"],
            key=lambda item: (item["agent_id"], item["subproblem_id"], item["role"]),
        )
    return json.loads(json.dumps({"schema_version": "asyncode-harbor-config-v1", "task": task_data,
                                  "scenario": scenario_data}, allow_nan=False))
