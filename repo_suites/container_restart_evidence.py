from __future__ import annotations

import argparse
import json
import random
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon, sha256_text

SCHEMA = 1
MAX_FILE_BYTES = 8 << 20
MAX_SNAPSHOTS = 64
MAX_CONTAINERS = 1024
MAX_RESTART_COUNT = 1_000_000
MAX_NAME_CHARS = 128
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
STATUSES = frozenset(("created", "running", "paused", "restarting", "removing", "exited", "dead"))
HEALTHS = frozenset(("none", "starting", "healthy", "unhealthy"))
HEALTHY_NOW = frozenset(("none", "healthy"))
NAME_EXTRA_CHARS = frozenset("._-")
HEX_CHARS = frozenset("0123456789abcdef")
NO_RESTART = "no_restart"
RESTART_HIDDEN = "restart_hidden_by_healthy"
RESTART_VISIBLE = "restart_visible"


@dataclass(frozen=True)
class Observation:
    container_id: str
    key: tuple[str, str] | None
    restart_count: int
    status: str
    health: str


def _is_name(raw: Any) -> bool:
    return (
        isinstance(raw, str)
        and 0 < len(raw) <= MAX_NAME_CHARS
        and raw.isascii()
        and raw[0].isalnum()
        and all(character.isalnum() or character in NAME_EXTRA_CHARS for character in raw)
    )


def _name(raw: str) -> str:
    if not _is_name(raw):
        raise argparse.ArgumentTypeError("must be a Compose project or service name")
    return raw


def _restart_limit(raw: str) -> int:
    message = f"must be an integer between 0 and {MAX_RESTART_COUNT}"
    try:
        value = int(raw, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not 0 <= value <= MAX_RESTART_COUNT:
        raise argparse.ArgumentTypeError(message)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.container_restart_evidence",
        description="Report Docker RestartCount by trial service from docker inspect snapshots.",
    )
    parser.add_argument(
        "snapshots", nargs="+", type=Path,
        help="docker inspect JSON arrays, oldest first; the last one gives the current state",
    )
    parser.add_argument("--trial", type=_name, help="report only this Compose project")
    parser.add_argument("--service", type=_name, help="report only this Compose service")
    parser.add_argument(
        "--max-restarts", type=_restart_limit, default=0,
        help="restarts allowed for each trial service",
    )
    parser.add_argument(
        "--strict", action="store_true", help="exit 1 when a trial service exceeds --max-restarts"
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _read_snapshot_bytes(path: Path) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"{path}: docker inspect snapshot exceeds {MAX_FILE_BYTES} bytes")
    return data


def _service_key(where: str, item: Mapping[str, Any]) -> tuple[str, str] | None:
    config = item.get("Config")
    if not isinstance(config, dict):
        raise ValueError(f"{where}: Config must be an object")
    labels = config.get("Labels")
    if labels is None:
        return None
    if not isinstance(labels, dict):
        raise ValueError(f"{where}: Config.Labels must be an object or null")
    trial, service = labels.get(PROJECT_LABEL), labels.get(SERVICE_LABEL)
    if trial is None and service is None:
        return None
    if not isinstance(trial, str) or not _is_name(trial):
        raise ValueError(f"{where}: invalid {PROJECT_LABEL} label")
    if not isinstance(service, str) or not _is_name(service):
        raise ValueError(f"{where}: invalid {SERVICE_LABEL} label")
    return trial, service


def _state(where: str, item: Mapping[str, Any]) -> tuple[str, str]:
    state = item.get("State")
    if not isinstance(state, dict):
        raise ValueError(f"{where}: State must be an object")
    status = state.get("Status")
    if not isinstance(status, str) or status not in STATUSES:
        raise ValueError(f"{where}: unknown State.Status")
    health = state.get("Health")
    if health is None:
        return status, "none"
    value = health.get("Status") if isinstance(health, dict) else None
    if not isinstance(value, str) or value not in HEALTHS:
        raise ValueError(f"{where}: unknown State.Health.Status")
    return status, value


def _observation(where: str, item: Any) -> Observation:
    if not isinstance(item, dict):
        raise ValueError(f"{where}: container must be an object")
    container_id = item.get("Id")
    if not isinstance(container_id, str) or len(container_id) != 64 or not HEX_CHARS.issuperset(container_id):
        raise ValueError(f"{where}: Id must be 64 lowercase hexadecimal characters")
    restart_count = item.get("RestartCount")
    if not isinstance(restart_count, int) or isinstance(restart_count, bool):
        raise ValueError(f"{where}: RestartCount must be an integer")
    if not 0 <= restart_count <= MAX_RESTART_COUNT:
        raise ValueError(f"{where}: RestartCount must be between 0 and {MAX_RESTART_COUNT}")
    status, health = _state(where, item)
    return Observation(container_id, _service_key(where, item), restart_count, status, health)


def read_snapshot(path: Path) -> list[Observation]:
    assert isinstance(path, Path)
    data = _read_snapshot_bytes(path)
    try:
        payload = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{path}: snapshot is not UTF-8 JSON") from exc
    if not isinstance(payload, list) or not 0 < len(payload) <= MAX_CONTAINERS:
        raise ValueError(f"{path}: expected a docker inspect array of 1 to {MAX_CONTAINERS} containers")
    observations = [_observation(f"{path}[{index}]", item) for index, item in enumerate(payload)]
    if len({observation.container_id for observation in observations}) != len(observations):
        raise ValueError(f"{path}: duplicate container Id")
    assert 0 < len(observations) <= MAX_CONTAINERS
    return observations


def _merge(batches: Sequence[Sequence[Observation]]) -> dict[str, tuple[Observation, int]]:
    assert 0 < len(batches) <= MAX_SNAPSHOTS
    containers: dict[str, tuple[Observation, int]] = {}
    for index, batch in enumerate(batches):
        assert 0 < len(batch) <= MAX_CONTAINERS
        for observation in batch:
            if observation.key is None:
                continue
            known = containers.get(observation.container_id)
            count = observation.restart_count
            if known is not None:
                if known[0].key != observation.key:
                    raise ValueError(
                        f"container {observation.container_id[:12]} changes trial service between snapshots"
                    )
                count = max(count, known[0].restart_count)
            containers[observation.container_id] = (replace(observation, restart_count=count), index)
    assert len(containers) <= MAX_SNAPSHOTS * MAX_CONTAINERS
    return containers


def _service_row(
    key: tuple[str, str], members: Sequence[tuple[Observation, int]], max_restarts: int
) -> dict[str, Any]:
    assert members and all(observation.key == key for observation, _ in members)
    latest = max(index for _, index in members)
    current = [observation for observation, index in members if index == latest]
    restart_count = sum(observation.restart_count for observation, _ in members)
    healthy = all(
        observation.status == "running" and observation.health in HEALTHY_NOW for observation in current
    )
    if restart_count == 0:
        classification = NO_RESTART
    else:
        classification = RESTART_HIDDEN if healthy else RESTART_VISIBLE
    return {
        "trial": key[0],
        "service": key[1],
        "restart_count": restart_count,
        "container_count": len(members),
        "current_container_count": len(current),
        "status": sorted({observation.status for observation in current}),
        "health": sorted({observation.health for observation in current}),
        "currently_healthy": healthy,
        "classification": classification,
        "over_limit": restart_count > max_restarts,
        "containers": [
            {
                "id": observation.container_id,
                "restart_count": observation.restart_count,
                "status": observation.status,
                "health": observation.health,
                "last_snapshot": index,
            }
            for observation, index in sorted(members, key=lambda member: member[0].container_id)
        ],
    }


def _summarize(
    rows: Sequence[Mapping[str, Any]],
    snapshots: Sequence[Path],
    batches: Sequence[Sequence[Observation]],
    max_restarts: int,
) -> dict[str, Any]:
    assert rows and len(snapshots) == len(batches)
    failures = [
        f"{row['trial']}/{row['service']}: restart_count {row['restart_count']} exceeds {max_restarts}"
        for row in rows
        if row["over_limit"]
    ]
    return {
        "schema": SCHEMA,
        "ok": not failures,
        "max_restarts": max_restarts,
        "snapshots": [
            {
                "path": str(path),
                "containers": len(batch),
                "unlabeled": sum(observation.key is None for observation in batch),
            }
            for path, batch in zip(snapshots, batches, strict=True)
        ],
        "trial_count": len({row["trial"] for row in rows}),
        "service_count": len(rows),
        "restart_count": sum(row["restart_count"] for row in rows),
        "restarted_services": sum(row["restart_count"] > 0 for row in rows),
        "hidden_restarts": sum(row["classification"] == RESTART_HIDDEN for row in rows),
        "services": list(rows),
        "failures": failures,
    }


def build_report(
    snapshots: Sequence[Path],
    max_restarts: int = 0,
    trial: str | None = None,
    service: str | None = None,
) -> dict[str, Any]:
    if not 0 < len(snapshots) <= MAX_SNAPSHOTS:
        raise ValueError(f"expected between 1 and {MAX_SNAPSHOTS} snapshots")
    if type(max_restarts) is not int or not 0 <= max_restarts <= MAX_RESTART_COUNT:
        raise ValueError(f"max restarts must be an integer between 0 and {MAX_RESTART_COUNT}")
    batches = [read_snapshot(path) for path in snapshots]
    groups: dict[tuple[str, str], list[tuple[Observation, int]]] = {}
    for member in _merge(batches).values():
        key = member[0].key
        assert key is not None
        if (trial is None or key[0] == trial) and (service is None or key[1] == service):
            groups.setdefault(key, []).append(member)
    if not groups:
        raise ValueError("no Compose service containers match the snapshots and filters")
    rows = [_service_row(key, groups[key], max_restarts) for key in sorted(groups)]
    report = _summarize(rows, snapshots, batches, max_restarts)
    assert report["restart_count"] >= report["restarted_services"] >= report["hidden_restarts"] >= 0
    return report


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} ok={str(report['ok']).lower()} "
        f"snapshots={len(report['snapshots'])} trials={report['trial_count']} "
        f"services={report['service_count']} restarted_services={report['restarted_services']} "
        f"hidden_restarts={report['hidden_restarts']} restart_count={report['restart_count']} "
        f"max_restarts={report['max_restarts']}"
    ]
    for row in report["services"]:
        lines.append(
            f"trial={row['trial']} service={row['service']} restart_count={row['restart_count']} "
            f"containers={row['container_count']} status={','.join(row['status'])} "
            f"health={','.join(row['health'])} classification={row['classification']} "
            f"over_limit={str(row['over_limit']).lower()}"
        )
    return "\n".join(lines)


def _validate_output(out: Path | None, snapshots: Sequence[Path]) -> None:
    if out is not None and out.resolve() in {path.resolve() for path in snapshots}:
        raise ValueError("--out must not overwrite an input snapshot")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        _validate_output(args.out, args.snapshots)
        report = build_report(args.snapshots, args.max_restarts, args.trial, args.service)
        rendered = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(rendered)
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _inspect(
    trial: str,
    service: str,
    restarts: Any,
    status: str = "running",
    health: str | None = "healthy",
    generation: int = 0,
) -> dict[str, Any]:
    state: dict[str, Any] = {"Status": status, "Running": status == "running"}
    if health is not None:
        state["Health"] = {"Status": health}
    return {
        "Id": sha256_text(f"{trial}/{service}/{generation}"),
        "Name": f"/{trial}-{service}-1",
        "RestartCount": restarts,
        "State": state,
        "Config": {"Labels": {PROJECT_LABEL: trial, SERVICE_LABEL: service}},
    }


def _write_snapshot(root: Path, name: str, payload: Any) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _rows(report: Mapping[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(row["trial"], row["service"]): row for row in report["services"]}


def _dst_hidden_restart(root: Path) -> Path:
    unlabeled = _inspect("host", "registry", 9)
    unlabeled["Config"]["Labels"] = None
    snapshot = _write_snapshot(root, "hidden.json", [
        _inspect("trial-a", "hub", 0),
        _inspect("trial-a", "seat", 3, health=None),
        _inspect("trial-a", "verifier", 1, status="restarting", health="unhealthy"),
        _inspect("trial-b", "seat", 0),
        unlabeled,
    ])
    report = build_report([snapshot])
    assert canon(report) == canon(build_report([snapshot]))
    rows = _rows(report)
    assert list(rows) == sorted(rows) and len(rows) == report["service_count"] == 4
    assert rows["trial-a", "hub"]["classification"] == NO_RESTART
    assert rows["trial-a", "seat"]["classification"] == RESTART_HIDDEN
    assert rows["trial-a", "seat"]["currently_healthy"] and rows["trial-a", "seat"]["over_limit"]
    assert rows["trial-a", "verifier"]["classification"] == RESTART_VISIBLE
    assert rows["trial-b", "seat"]["restart_count"] == 0 and not rows["trial-b", "seat"]["over_limit"]
    assert not report["ok"] and len(report["failures"]) == report["restarted_services"] == 2
    assert report["hidden_restarts"] == 1 and report["restart_count"] == 4
    assert report["trial_count"] == 2
    assert report["snapshots"] == [{"path": str(snapshot), "containers": 5, "unlabeled": 1}]
    allowed = build_report([snapshot], max_restarts=3)
    assert allowed["ok"] and allowed["hidden_restarts"] == 1 and not allowed["failures"]
    filtered = build_report([snapshot], trial="trial-b", service="seat")
    assert filtered["ok"] and list(_rows(filtered)) == [("trial-b", "seat")]
    for trial, service in (("trial-c", None), ("trial-b", "hub")):
        try:
            build_report([snapshot], trial=trial, service=service)
        except ValueError as exc:
            assert "no Compose service containers" in str(exc)
        else:
            raise AssertionError("unmatched filters must fail closed")
    return snapshot


def _dst_counter_reset(root: Path) -> None:
    before = _write_snapshot(root, "before.json", [
        _inspect("trial-a", "seat", 2, status="restarting", health="starting"),
        _inspect("trial-a", "hub", 1),
        _inspect("trial-a", "verifier", 0),
    ])
    after = _write_snapshot(root, "after.json", [
        _inspect("trial-a", "seat", 0),
        _inspect("trial-a", "hub", 0, generation=1),
        _inspect("trial-a", "verifier", 0),
    ])
    assert build_report([after])["ok"]
    report = build_report([before, after])
    rows = _rows(report)
    seat, hub = rows["trial-a", "seat"], rows["trial-a", "hub"]
    assert seat["restart_count"] == 2 and seat["container_count"] == 1
    assert seat["classification"] == RESTART_HIDDEN and seat["status"] == ["running"]
    assert hub["restart_count"] == 1 and hub["container_count"] == 2
    assert hub["current_container_count"] == 1 and hub["classification"] == RESTART_HIDDEN
    assert [item["last_snapshot"] for item in hub["containers"]] in ([0, 1], [1, 0])
    assert rows["trial-a", "verifier"]["classification"] == NO_RESTART
    assert not report["ok"] and report["hidden_restarts"] == 2 and report["restart_count"] == 3
    reverse = _rows(build_report([after, before]))
    assert {key: row["restart_count"] for key, row in reverse.items()} == {
        key: row["restart_count"] for key, row in rows.items()
    }
    assert reverse["trial-a", "seat"]["classification"] == RESTART_VISIBLE


def _expect_rejected(snapshots: Sequence[Path], fragment: str) -> None:
    try:
        build_report(snapshots)
    except ValueError as exc:
        assert fragment in str(exc), (fragment, str(exc))
    else:
        raise AssertionError(f"expected rejection: {fragment}")


def _mutated(mutate: Callable[[dict[str, Any]], Any]) -> list[dict[str, Any]]:
    item = _inspect("trial-a", "seat", 1)
    mutate(item)
    return [item]


def _dst_payload_faults(root: Path) -> None:
    labels = ("Config", "Labels")
    cases: tuple[tuple[Any, str], ...] = (
        (_mutated(lambda item: item.update(RestartCount=True)), "RestartCount must be an integer"),
        (_mutated(lambda item: item.update(RestartCount=1.0)), "RestartCount must be an integer"),
        (_mutated(lambda item: item.update(RestartCount="2")), "RestartCount must be an integer"),
        (_mutated(lambda item: item.pop("RestartCount")), "RestartCount must be an integer"),
        (_mutated(lambda item: item.update(RestartCount=-1)), "RestartCount must be between"),
        (_mutated(lambda item: item.update(RestartCount=MAX_RESTART_COUNT + 1)), "RestartCount must be between"),
        (_mutated(lambda item: item.update(Id=item["Id"].upper())), "Id must be 64"),
        (_mutated(lambda item: item.update(Id=item["Id"][:12])), "Id must be 64"),
        (_mutated(lambda item: item.pop("State")), "State must be an object"),
        (_mutated(lambda item: item["State"].update(Status="zombie")), "unknown State.Status"),
        (_mutated(lambda item: item["State"].update(Health={"Status": "fine"})), "unknown State.Health.Status"),
        (_mutated(lambda item: item["State"].update(Health="healthy")), "unknown State.Health.Status"),
        (_mutated(lambda item: item.pop("Config")), "Config must be an object"),
        (_mutated(lambda item: item["Config"].update(Labels=[])), "Config.Labels must be an object"),
        (_mutated(lambda item: item[labels[0]][labels[1]].pop(SERVICE_LABEL)), f"invalid {SERVICE_LABEL}"),
        (_mutated(lambda item: item[labels[0]][labels[1]].pop(PROJECT_LABEL)), f"invalid {PROJECT_LABEL}"),
        (_mutated(lambda item: item[labels[0]][labels[1]].update({SERVICE_LABEL: "a b"})), f"invalid {SERVICE_LABEL}"),
        (_mutated(lambda item: item[labels[0]][labels[1]].clear()), "no Compose service containers"),
        ([_inspect("trial-a", "seat", 0), _inspect("trial-a", "seat", 1)], "duplicate container Id"),
        (["container"], "container must be an object"),
        ([], "expected a docker inspect array"),
        ({"Id": "x"}, "expected a docker inspect array"),
    )
    assert len(cases) <= 64
    for index, (payload, fragment) in enumerate(cases):
        _expect_rejected([_write_snapshot(root, f"fault-{index}.json", payload)], fragment)
    first = _write_snapshot(root, "identity-before.json", [_inspect("trial-a", "seat", 0)])
    moved = _inspect("trial-a", "seat", 0)
    moved["Config"]["Labels"][SERVICE_LABEL] = "hub"
    second = _write_snapshot(root, "identity-after.json", [moved])
    _expect_rejected([first, second], "changes trial service between snapshots")
    _expect_rejected([], "expected between 1 and")
    _expect_rejected([first] * (MAX_SNAPSHOTS + 1), "expected between 1 and")


def _dst_byte_faults(root: Path, snapshot: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    data = snapshot.read_bytes()
    rng = random.Random(20261207)
    damaged = root / "damaged.json"
    for _ in range(16):
        damaged.write_bytes(data[: rng.randrange(len(data))])
        _expect_rejected([damaged], "snapshot is not UTF-8 JSON")
    for raw in (b"\xff\xfe[]", b"[" * 200_000, b"[1,]"):
        damaged.write_bytes(raw)
        _expect_rejected([damaged], "snapshot is not UTF-8 JSON")
    with patch(f"{__name__}.MAX_FILE_BYTES", len(data) - 1):
        _expect_rejected([snapshot], "docker inspect snapshot exceeds")
    with patch(f"{__name__}.MAX_FILE_BYTES", len(data)):
        assert build_report([snapshot])["service_count"] == 4
    out = root / "faulted" / "report.json"
    with patch(f"{__name__}._read_snapshot_bytes", side_effect=OSError("injected read fault")):
        code, output, errors = _capture(lambda: main((str(snapshot), "--json", "--out", str(out))))
    assert code == 2 and output == "" and "injected read fault" in errors and not out.exists()
    with patch.object(Path, "write_text", side_effect=OSError("injected write fault")):
        code, output, errors = _capture(lambda: main((str(snapshot), "--json", "--out", str(out))))
    assert code == 2 and output == "" and "injected write fault" in errors and not out.exists()


def _dst_seeded(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    snapshot_count = rng.randrange(1, 4)
    keys = [(f"trial-{trial}", f"svc-{service}") for trial in range(rng.randrange(1, 4))
            for service in range(rng.randrange(1, 4))]
    payloads: list[list[dict[str, Any]]] = [[] for _ in range(snapshot_count)]
    expected: dict[tuple[str, str], int] = {}
    healthy: dict[tuple[str, str], bool] = {}
    for key in keys:
        switch = rng.randrange(snapshot_count + 1)
        peaks = [0, 0]
        for index in range(snapshot_count):
            generation = int(index >= switch)
            count = rng.randrange(4)
            status = rng.choice(("running", "running", "restarting", "exited"))
            health = rng.choice((None, "healthy", "healthy", "starting", "unhealthy"))
            peaks[generation] = max(peaks[generation], count)
            payloads[index].append(_inspect(key[0], key[1], count, status, health, generation))
            healthy[key] = status == "running" and health in (None, "healthy")
        expected[key] = sum(peaks)
    paths = [_write_snapshot(root, f"seed-{seed}-{index}.json", payload)
             for index, payload in enumerate(payloads)]
    limit = rng.randrange(4)
    report = build_report(paths, max_restarts=limit)
    rows = _rows(report)
    assert {key: row["restart_count"] for key, row in rows.items()} == expected, seed
    assert report["restart_count"] == sum(expected.values()), seed
    assert report["ok"] == all(count <= limit for count in expected.values()), seed
    for key, row in rows.items():
        wanted = NO_RESTART if not expected[key] else RESTART_HIDDEN if healthy[key] else RESTART_VISIBLE
        assert row["classification"] == wanted and row["currently_healthy"] == healthy[key], seed
        assert row["current_container_count"] == 1 <= row["container_count"] <= 2, seed
    rng.shuffle(paths)
    shuffled = _rows(build_report(paths, max_restarts=limit))
    assert {key: row["restart_count"] for key, row in shuffled.items()} == expected, seed


def _dst_cli(root: Path, hidden: Path) -> None:
    clean = _write_snapshot(root, "clean.json", [_inspect("trial-a", "hub", 0)])
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and "--max-restarts" in output and "RestartCount" in output and errors == ""
    code, output, errors = _capture(lambda: main((str(clean), "--strict", "--json")))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    assert json.loads(output)["ok"]
    out = root / "reports" / "hidden.json"
    code, output, errors = _capture(lambda: main((str(hidden), "--strict", "--json", "--out", str(out))))
    assert code == 1 and errors == "" and output == out.read_text(encoding="utf-8")
    assert json.loads(output)["hidden_restarts"] == 1
    code, output, errors = _capture(lambda: main((str(hidden),)))
    assert code == 0 and errors == "" and output.startswith("schema=1 ok=false snapshots=1 ")
    assert f"trial=trial-a service=seat restart_count=3 containers=1 status=running health=none classification={RESTART_HIDDEN} over_limit=true\n" in output
    code, output, errors = _capture(lambda: main((str(hidden), "--strict", "--max-restarts", "3")))
    assert code == 0 and errors == "" and " ok=true " in output
    code, output, errors = _capture(lambda: main((str(hidden), "--strict", "--trial", "trial-b", "--service", "seat")))
    assert code == 0 and errors == "" and output.count("\n") == 2
    before = hidden.read_bytes()
    rejected: tuple[tuple[str, ...], ...] = (
        (),
        (str(root / "missing.json"),),
        (str(root),),
        (str(hidden), "--max-restarts", "-1"),
        (str(hidden), "--max-restarts", "many"),
        (str(hidden), "--trial", "bad name"),
        (str(hidden), "--trial", "trial-z"),
        (str(hidden), "--json", "--out", str(hidden)),
    )
    for argv in rejected:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    assert hidden.read_bytes() == before
    args = build_parser().parse_args((str(clean),))
    assert args.snapshots == [clean] and args.max_restarts == 0 and args.out is None
    assert args.trial is None and args.service is None and not args.strict and not args.json


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    hidden = _dst_hidden_restart(root / "hidden")
    _dst_counter_reset(root / "reset")
    _dst_payload_faults(root / "payload-faults")
    _dst_byte_faults(root / "byte-faults", hidden)
    for seed in range(24):
        _dst_seeded(root / "seeded", seed)
    _dst_cli(root / "cli", hidden)


if __name__ == "__main__":
    raise SystemExit(main())
