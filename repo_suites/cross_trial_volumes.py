from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

SCHEMA = 1
MAX_CONTAINERS = 1024
MAX_MOUNTS = 256
MAX_CONFLICTS = 8192
MAX_FOCUS = 64
MAX_JSON_BYTES = 16 * 1024 * 1024
DOCKER_TIMEOUT_SECONDS = 30
INSPECT_BATCH = 64
DEFAULT_TRIAL_LABEL = "com.docker.compose.project"
PS_ARGV = ("docker", "ps", "--all", "--no-trunc", "--quiet", "--last", str(MAX_CONTAINERS + 1))
DST_SEEDS = tuple(range(16))

type Docker = Callable[[Sequence[str]], bytes]


class Mount(NamedTuple):
    volume: str
    driver: str
    trial: str
    container: str
    path: str
    rw: bool


class MountRow(TypedDict):
    container: str
    path: str
    rw: bool


class Side(TypedDict):
    trial: str
    writable: bool
    mounts: list[MountRow]


class Conflict(TypedDict):
    volume: str
    driver: str
    sides: list[Side]


class Report(TypedDict):
    schema: int
    ok: bool
    trial_label: str
    focus: list[str]
    absent_trials: list[str]
    containers: int
    unlabeled_containers: int
    trials: int
    volumes: int
    shared_volumes: int
    read_only_pairs: int
    conflicts: list[Conflict]


class Inventory(NamedTuple):
    containers: int
    unlabeled: int
    trials: frozenset[str]
    volumes: dict[str, dict[str, list[Mount]]]


def _nonempty(raw: str) -> str:
    if not raw or len(raw) > 256 or not raw.isprintable():
        raise argparse.ArgumentTypeError("must be a nonempty printable string of at most 256 characters")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.cross_trial_volumes",
        description="Find Docker volumes mounted by containers of two trials when either trial can write.",
        epilog="Read-only snapshot of the selected Docker context. Read-only sharing is counted but not reported.",
        allow_abbrev=False,
    )
    parser.add_argument("--containers-json", type=Path, metavar="FILE",
                        help="read a saved docker container inspect array instead of querying Docker")
    parser.add_argument("--trial-label", type=_nonempty, default=DEFAULT_TRIAL_LABEL,
                        help=f"container label that names the trial (default: {DEFAULT_TRIAL_LABEL})")
    parser.add_argument("--trial", type=_nonempty, action="append", default=[], metavar="NAME",
                        help="only report pairs that include this trial; repeatable")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any writable cross-trial volume exists")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--out", type=Path, metavar="FILE", help="write the report to this file instead of stdout")
    return parser


def _mapping(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be a JSON object")
    return value


def _text(value: object, field: str, limit: int = 4096) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= limit or "\x00" in value:
        raise ValueError(f"invalid {field}")
    return value


def _mount(raw: object, trial: str, container: str) -> Mount | None:
    item = _mapping(raw, f"{container} mount")
    if _text(item.get("Type"), f"{container} mount Type", 64) != "volume":
        return None
    rw = item.get("RW")
    if not isinstance(rw, bool):
        raise ValueError(f"{container}: volume mount RW must be a boolean")
    volume = _text(item.get("Name"), f"{container} volume Name", 256)
    path = _text(item.get("Destination"), f"{container} mount Destination")
    driver = _text(item.get("Driver") or "local", f"{container} volume Driver", 256)
    return Mount(volume, driver, trial, container, path, rw)


def _container(entry: object, label: str) -> tuple[str, str | None, list[Mount]]:
    container = _mapping(entry, "container inspect entry")
    container_id = container.get("Id")
    if not isinstance(container_id, str) or re.fullmatch(r"[0-9a-f]{64}", container_id) is None:
        raise ValueError("container inspect entry has an invalid Id")
    name = _text(container.get("Name"), f"{container_id[:12]} Name", 256).removeprefix("/") or container_id[:12]
    config = _mapping(container.get("Config"), f"{name} Config")
    labels = config.get("Labels")
    labels = {} if labels is None else _mapping(labels, f"{name} labels")
    raw_mounts = container.get("Mounts")
    raw_mounts = [] if raw_mounts is None else raw_mounts
    if not isinstance(raw_mounts, list) or len(raw_mounts) > MAX_MOUNTS:
        raise ValueError(f"{name}: expected a Mounts array of at most {MAX_MOUNTS} entries")
    if labels.get(label) is None:
        return container_id, None, []
    trial = _text(labels[label], f"{name} trial label", 256)
    mounts = [mount for mount in (_mount(raw, trial, name) for raw in raw_mounts) if mount is not None]
    return container_id, trial, mounts


def _collect(inventory: object, label: str) -> Inventory:
    if not isinstance(inventory, list) or len(inventory) > MAX_CONTAINERS:
        raise ValueError(f"expected an inspect array of at most {MAX_CONTAINERS} containers")
    seen: set[str] = set()
    trials: set[str] = set()
    unlabeled = 0
    volumes: dict[str, dict[str, list[Mount]]] = {}
    for entry in inventory:
        container_id, trial, mounts = _container(entry, label)
        if container_id in seen:
            raise ValueError(f"duplicate container Id {container_id[:12]}")
        seen.add(container_id)
        if trial is None:
            unlabeled += 1
            continue
        trials.add(trial)
        for mount in mounts:
            volumes.setdefault(mount.volume, {}).setdefault(mount.trial, []).append(mount)
    assert unlabeled <= len(seen) and len(trials) <= len(seen) - unlabeled
    return Inventory(len(seen), unlabeled, frozenset(trials), volumes)


def _side(trial: str, mounts: Sequence[Mount]) -> Side:
    assert mounts and all(mount.trial == trial for mount in mounts)
    rows: list[MountRow] = [{"container": m.container, "path": m.path, "rw": m.rw} for m in mounts]
    rows.sort(key=lambda row: (row["container"], row["path"], row["rw"]))
    return {"trial": trial, "writable": any(mount.rw for mount in mounts), "mounts": rows}


def _volume_pairs(
    volume: str, by_trial: Mapping[str, Sequence[Mount]], focus: frozenset[str]
) -> tuple[list[Conflict], int]:
    drivers = sorted({mount.driver for mounts in by_trial.values() for mount in mounts})
    if len(drivers) != 1:
        raise ValueError(f"volume {volume} reports conflicting drivers {', '.join(drivers)}")
    sides = [_side(trial, by_trial[trial]) for trial in sorted(by_trial)]
    conflicts: list[Conflict] = []
    read_only = 0
    for index, left in enumerate(sides):
        for right in sides[index + 1:]:
            if focus and left["trial"] not in focus and right["trial"] not in focus:
                continue
            if not (left["writable"] or right["writable"]):
                read_only += 1
                continue
            if len(conflicts) >= MAX_CONFLICTS:
                raise ValueError(f"too many cross-trial volume conflicts (limit {MAX_CONFLICTS})")
            conflicts.append({"volume": volume, "driver": drivers[0], "sides": [left, right]})
    return conflicts, read_only


def build_report(inventory: object, label: str, focus: Sequence[str] = ()) -> Report:
    if len(focus) > MAX_FOCUS:
        raise ValueError(f"at most {MAX_FOCUS} --trial values are supported")
    wanted = frozenset(focus)
    collected = _collect(inventory, label)
    conflicts: list[Conflict] = []
    read_only = 0
    for volume in sorted(collected.volumes):
        found, excluded = _volume_pairs(volume, collected.volumes[volume], wanted)
        if len(conflicts) + len(found) > MAX_CONFLICTS:
            raise ValueError(f"too many cross-trial volume conflicts (limit {MAX_CONFLICTS})")
        conflicts.extend(found)
        read_only += excluded
    conflicts.sort(key=lambda c: (c["volume"], c["sides"][0]["trial"], c["sides"][1]["trial"]))
    assert all(c["sides"][0]["trial"] < c["sides"][1]["trial"] for c in conflicts)
    assert all(c["sides"][0]["writable"] or c["sides"][1]["writable"] for c in conflicts)
    shared = sum(1 for by_trial in collected.volumes.values() if len(by_trial) > 1)
    return {
        "schema": SCHEMA, "ok": not conflicts, "trial_label": label,
        "focus": sorted(wanted), "absent_trials": sorted(wanted - collected.trials),
        "containers": collected.containers, "unlabeled_containers": collected.unlabeled,
        "trials": len(collected.trials), "volumes": len(collected.volumes), "shared_volumes": shared,
        "read_only_pairs": read_only, "conflicts": conflicts,
    }


def _docker(argv: Sequence[str]) -> bytes:
    assert len(argv) >= 3 and argv[0] == "docker"
    label = " ".join(argv[:3])
    try:
        done = subprocess.run(
            list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=DOCKER_TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"{label} timed out") from None
    except OSError:
        raise ValueError(f"cannot run {label}") from None
    if done.returncode != 0:
        raise ValueError(f"{label} exited with status {done.returncode}")
    if len(done.stdout) > MAX_JSON_BYTES:
        raise ValueError(f"{label} output exceeds size limit")
    return done.stdout


def _decode_json(data: bytes, source: str) -> object:
    if len(data) > MAX_JSON_BYTES:
        raise ValueError(f"{source} exceeds size limit")
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise ValueError(f"{source} contains invalid JSON") from None


def _read_json(path: Path) -> object:
    if not path.is_file():
        raise ValueError(f"expected a regular JSON file: {path}")
    with path.open("rb") as stream:
        data = stream.read(MAX_JSON_BYTES + 1)
    return _decode_json(data, f"JSON file {path}")


def _container_ids(docker: Docker) -> list[str]:
    raw = docker(PS_ARGV)
    if len(raw) > (MAX_CONTAINERS + 1) * 65:
        raise ValueError("docker ps exceeds container limit")
    try:
        ids = raw.decode("ascii").split()
    except UnicodeError:
        raise ValueError("docker ps returned invalid IDs") from None
    if len(ids) > MAX_CONTAINERS:
        raise ValueError(f"more than {MAX_CONTAINERS} containers")
    if any(re.fullmatch(r"[0-9a-f]{64}", cid) is None for cid in ids) or len(set(ids)) != len(ids):
        raise ValueError("docker ps returned invalid or duplicate IDs")
    return ids


def _live_inventory(docker: Docker) -> list[object]:
    ids = _container_ids(docker)
    inventory: list[object] = []
    total = 0
    for start in range(0, len(ids), INSPECT_BATCH):
        batch = ids[start:start + INSPECT_BATCH]
        data = docker(("docker", "container", "inspect", *batch))
        total += len(data)
        if total > MAX_JSON_BYTES:
            raise ValueError("docker container inspect exceeds inventory size limit")
        rows = _decode_json(data, "docker container inspect")
        if not isinstance(rows, list) or len(rows) != len(batch):
            raise ValueError("docker container inspect returned incomplete results")
        returned = {row.get("Id") if isinstance(row, dict) else None for row in rows}
        if returned != set(batch):
            raise ValueError("docker container inspect returned unexpected or duplicate IDs")
        inventory.extend(rows)
    assert len(inventory) == len(ids)
    return inventory


def _side_text(side: Side) -> str:
    access = "writes" if side["writable"] else "reads"
    paths = ", ".join(f"{m['container']}:{m['path']} ({'rw' if m['rw'] else 'ro'})" for m in side["mounts"])
    return f"trial {side['trial']} {access} {paths}"


def format_text(report: Report) -> str:
    lines = [
        f"Cross-trial volumes: {report['containers']} container(s), {report['trials']} trial(s), "
        f"{report['volumes']} volume(s), {report['shared_volumes']} shared, "
        f"{len(report['conflicts'])} writable conflict(s), "
        f"{report['read_only_pairs']} read-only pair(s) excluded."
    ]
    if report["absent_trials"]:
        lines.append(f"Trials not found: {', '.join(report['absent_trials'])}")
    for conflict in report["conflicts"]:
        left, right = conflict["sides"]
        lines.append(f"volume {conflict['volume']} ({conflict['driver']}): {_side_text(left)} | {_side_text(right)}")
    return "\n".join(lines)


def _run(argv: Sequence[str] | None, docker: Docker) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        inventory = _live_inventory(docker) if args.containers_json is None else _read_json(args.containers_json)
        report = build_report(inventory, args.trial_label, tuple(args.trial))
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    return _run(argv, _docker)


def _capture(argv: Sequence[str], docker: Docker) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = _run(argv, docker)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _never_docker(argv: Sequence[str]) -> bytes:
    raise AssertionError(f"unexpected Docker call {argv}")


def _dst_container(index: int, name: str, trial: str | None, mounts: Sequence[tuple[str, str, bool]]) -> dict[str, Any]:
    labels = {} if trial is None else {DEFAULT_TRIAL_LABEL: trial, "unrelated": "x"}
    rows: list[dict[str, Any]] = [
        {"Type": "volume", "Name": volume, "Destination": path, "RW": rw, "Driver": "local"}
        for volume, path, rw in mounts
    ]
    rows.append({"Type": "bind", "Source": f"/host/{name}", "Destination": "/src", "RW": True})
    return {"Id": f"{index + 1:064x}", "Name": "/" + name, "Config": {"Labels": labels}, "Mounts": rows}


def _dst_fixture() -> list[dict[str, Any]]:
    return [
        _dst_container(0, "alpha-app", "alpha", (("shared-cache", "/data", True), ("ro-ref", "/ref", False),
                                                 ("private-a", "/state", True))),
        _dst_container(1, "alpha-sidecar", "alpha", (("private-a", "/state", False),)),
        _dst_container(2, "beta-app", "beta", (("shared-cache", "/srv/cache", False), ("ro-ref", "/mnt/ref", False))),
        _dst_container(3, "beta-worker", "beta", (("shared-cache", "/cache", True),)),
        _dst_container(4, "gamma-app", "gamma", (("ro-ref", "/ref", False), ("shared-cache", "/readonly", False))),
        _dst_container(5, "stray", None, (("shared-cache", "/x", True), ("ro-ref", "/y", True))),
    ]


def _dst_fixture_report(root: Path, inventory: list[dict[str, Any]]) -> None:
    source = root / "fixture.json"
    source.write_text(json.dumps(inventory), encoding="utf-8")
    code, raw, errors = _capture(("--containers-json", str(source), "--json"), _never_docker)
    assert code == 0 and errors == "" and raw == canon(json.loads(raw)) + "\n"
    report = json.loads(raw)
    assert (report["containers"], report["unlabeled_containers"], report["trials"]) == (6, 1, 3)
    assert (report["volumes"], report["shared_volumes"], report["read_only_pairs"]) == (3, 2, 3)
    pairs = [(c["volume"], c["sides"][0]["trial"], c["sides"][1]["trial"]) for c in report["conflicts"]]
    assert pairs == [("shared-cache", "alpha", "beta"), ("shared-cache", "alpha", "gamma"),
                     ("shared-cache", "beta", "gamma")]
    assert report["conflicts"][0] == {"volume": "shared-cache", "driver": "local", "sides": [
        {"trial": "alpha", "writable": True, "mounts": [{"container": "alpha-app", "path": "/data", "rw": True}]},
        {"trial": "beta", "writable": True, "mounts": [{"container": "beta-app", "path": "/srv/cache", "rw": False},
                                                       {"container": "beta-worker", "path": "/cache", "rw": True}]},
    ]}
    assert report["conflicts"][2]["sides"][1]["writable"] is False and not report["ok"]
    inventory.reverse()
    source.write_text(json.dumps(inventory), encoding="utf-8")
    assert _capture(("--containers-json", str(source), "--json", "--strict"), _never_docker) == (1, raw, "")
    code, text, errors = _capture(("--containers-json", str(source)), _never_docker)
    assert code == 0 and errors == "" and "ro-ref" not in text and "private-a" not in text
    assert all(path in text for path in ("alpha-app:/data (rw)", "beta-app:/srv/cache (ro)", "gamma-app:/readonly (ro)"))


def _dst_focus_and_flags(root: Path, inventory: list[dict[str, Any]]) -> None:
    source = root / "focus.json"
    source.write_text(json.dumps(inventory), encoding="utf-8")
    base = ("--containers-json", str(source), "--json")
    code, raw, errors = _capture((*base, "--trial", "gamma"), _never_docker)
    report = json.loads(raw)
    assert code == 0 and errors == "" and report["focus"] == ["gamma"] and report["read_only_pairs"] == 2
    assert all("gamma" in (c["sides"][0]["trial"], c["sides"][1]["trial"]) for c in report["conflicts"])
    assert len(report["conflicts"]) == 2
    code, raw, errors = _capture((*base, "--trial", "delta", "--strict"), _never_docker)
    report = json.loads(raw)
    assert code == 0 and report["ok"] and report["absent_trials"] == ["delta"] and report["read_only_pairs"] == 0
    code, text, _ = _capture(("--containers-json", str(source), "--trial", "delta"), _never_docker)
    assert code == 0 and "Trials not found: delta" in text
    target = root / "nested" / "report.json"
    code, out, errors = _capture((*base, "--strict", "--out", str(target)), _never_docker)
    written = target.read_text(encoding="utf-8")
    assert code == 1 and out == "" and errors == "" and written == canon(json.loads(written)) + "\n"
    code, raw, _ = _capture((*base, "--trial-label", "unrelated", "--strict"), _never_docker)
    report = json.loads(raw)
    assert code == 0 and report["trials"] == 1 and report["unlabeled_containers"] == 1
    for container in inventory:
        for mount in container["Mounts"]:
            mount["RW"] = mount["Type"] == "bind" or mount.get("Name") == "private-a"
    source.write_text(json.dumps(inventory), encoding="utf-8")
    code, raw, _ = _capture((*base, "--strict"), _never_docker)
    report = json.loads(raw)
    assert code == 0 and report["ok"] and report["conflicts"] == [] and report["read_only_pairs"] == 6


def _dst_oracle(inventory: Sequence[Mapping[str, Any]], label: str) -> tuple[dict[tuple[str, str, str], list[Side]], int]:
    table: dict[str, dict[str, list[MountRow]]] = {}
    for container in inventory:
        trial = container["Config"]["Labels"].get(label)
        mounts = [m for m in container["Mounts"] if m["Type"] == "volume"]
        for mount in mounts if trial is not None else []:
            row: MountRow = {"container": container["Name"][1:], "path": mount["Destination"], "rw": mount["RW"]}
            table.setdefault(mount["Name"], {}).setdefault(trial, []).append(row)
    expected: dict[tuple[str, str, str], list[Side]] = {}
    read_only = 0
    for volume, by_trial in table.items():
        for left in by_trial:
            for right in by_trial:
                sides: list[Side] = [{"trial": t, "writable": any(r["rw"] for r in by_trial[t]),
                                      "mounts": sorted(by_trial[t], key=lambda r: (r["container"], r["path"], r["rw"]))}
                                     for t in (left, right)]
                if left < right and (sides[0]["writable"] or sides[1]["writable"]):
                    expected[(volume, left, right)] = sides
                read_only += int(left < right and not (sides[0]["writable"] or sides[1]["writable"]))
    return expected, read_only


def _dst_random_inventory(rng: random.Random) -> list[dict[str, Any]]:
    trials = [f"t{index}" for index in range(rng.randint(1, 5))]
    volumes = [f"v{index}" for index in range(rng.randint(1, 6))]
    inventory = []
    for index in range(rng.randint(0, 14)):
        trial = rng.choice([*trials, None])
        picks = rng.sample(volumes, rng.randint(0, len(volumes)))
        mounts = [(volume, f"/m/{volume}/{rng.randrange(3)}", rng.random() < 0.3) for volume in picks]
        inventory.append(_dst_container(index, f"c{index}", trial, mounts))
    return inventory


def _dst_seeded(seed: int) -> None:
    rng = random.Random(seed)
    inventory = _dst_random_inventory(rng)
    report = build_report(inventory, DEFAULT_TRIAL_LABEL)
    expected, read_only = _dst_oracle(inventory, DEFAULT_TRIAL_LABEL)
    found = {(c["volume"], c["sides"][0]["trial"], c["sides"][1]["trial"]): c["sides"] for c in report["conflicts"]}
    assert found == expected, seed
    assert report["read_only_pairs"] == read_only and report["ok"] == (not expected)
    rng.shuffle(inventory)
    assert canon(build_report(inventory, DEFAULT_TRIAL_LABEL)) == canon(report), seed
    if report["conflicts"]:
        focus = report["conflicts"][0]["sides"][0]["trial"]
        focused = build_report(inventory, DEFAULT_TRIAL_LABEL, (focus,))
        assert all(focus in (c["sides"][0]["trial"], c["sides"][1]["trial"]) for c in focused["conflicts"])
        assert 0 < len(focused["conflicts"]) <= len(report["conflicts"])


def _dst_fake_docker(inventory: Sequence[Mapping[str, Any]], fault: str, calls: list[int]) -> Docker:
    def docker(argv: Sequence[str]) -> bytes:
        calls.append(len(argv))
        if tuple(argv) == PS_ARGV:
            if fault == "ps-fail":
                raise ValueError("docker ps exited with status 1")
            ids = [c["Id"] for c in inventory] + (["not-an-id"] if fault == "bad-id" else [])
            return "".join(f"{cid}\n" for cid in ids).encode()
        assert tuple(argv[:3]) == ("docker", "container", "inspect") and len(argv) - 3 <= INSPECT_BATCH
        rows = [c for c in inventory if c["Id"] in argv[3:]]
        rows = {"vanished": rows[1:], "duplicate": rows[:1] + rows[:-1]}.get(fault, rows[::-1])
        return b"{not json" if fault == "garbage" else json.dumps(rows).encode()

    return docker


def _dst_live(root: Path, inventory: list[dict[str, Any]]) -> None:
    source = root / "live.json"
    source.write_text(json.dumps(inventory), encoding="utf-8")
    expected = _capture(("--containers-json", str(source), "--json"), _never_docker)
    calls: list[int] = []
    assert _capture(("--json",), _dst_fake_docker(inventory, "ok", calls)) == expected
    assert len(calls) == 2 and calls[0] == len(PS_ARGV)
    many = inventory + [_dst_container(index, f"idle-{index}", None, ()) for index in range(10, 80)]
    calls.clear()
    code, raw, _ = _capture(("--json",), _dst_fake_docker(many, "ok", calls))
    assert code == 0 and len(calls) == 3 and json.loads(raw)["unlabeled_containers"] == 71
    for fault, reason in (("ps-fail", "status 1"), ("bad-id", "invalid or duplicate IDs"),
                          ("vanished", "incomplete results"), ("duplicate", "unexpected or duplicate"),
                          ("garbage", "invalid JSON")):
        code, out, errors = _capture(("--json", "--strict"), _dst_fake_docker(inventory, fault, []))
        assert code == 2 and out == "" and reason in errors, fault
    code, raw, _ = _capture(("--json",), _dst_fake_docker([], "ok", []))
    assert code == 0 and json.loads(raw)["containers"] == 0 and json.loads(raw)["ok"]


def _dst_bad_inputs(root: Path) -> None:
    good = _dst_fixture()
    rw_text = [dict(good[0], Mounts=[{"Type": "volume", "Name": "v", "Destination": "/d", "RW": "yes"}])]
    other_driver = [good[0], dict(good[2], Mounts=[{"Type": "volume", "Name": "shared-cache", "Destination": "/d",
                                                    "RW": False, "Driver": "nfs"}])]
    cases: tuple[tuple[str, str], ...] = (
        ("{not json", "invalid JSON"),
        ("{}", "inspect array"),
        (json.dumps(rw_text), "RW must be a boolean"),
        (json.dumps([good[0], good[0]]), "duplicate container Id"),
        (json.dumps(other_driver), "conflicting drivers"),
        (json.dumps([dict(good[0], Id="XYZ")]), "invalid Id"),
        (json.dumps([dict(good[0], Mounts={})]), "Mounts array"),
        (json.dumps([{"Id": f"{i + 1:064x}"} for i in range(MAX_CONTAINERS + 1)]), "at most 1024"),
    )
    for index, (payload, reason) in enumerate(cases):
        path = root / f"bad-{index}.json"
        path.write_text(payload, encoding="utf-8")
        code, out, errors = _capture(("--containers-json", str(path), "--json"), _never_docker)
        assert code == 2 and out == "" and reason in errors, reason
    code, out, errors = _capture(("--containers-json", str(root / "absent.json")), _never_docker)
    assert code == 2 and out == "" and "regular JSON file" in errors
    for argv in (("--trial", ""), ("--trial-label", ""), ("--containers-json",), ("--bogus",)):
        code, out, errors = _capture(argv, _never_docker)
        assert code == 2 and out == "" and "error:" in errors, argv
    focus = tuple(item for index in range(MAX_FOCUS + 1) for item in ("--trial", f"t{index}"))
    code, out, errors = _capture(("--containers-json", str(root / "bad-1.json"), *focus), _never_docker)
    assert code == 2 and "at most 64" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, text, errors = _capture(("--help",), _never_docker)
    assert code == 0 and errors == ""
    assert all(flag in text for flag in ("--containers-json", "--trial-label", "--trial", "--strict", "--json", "--out"))
    args = build_parser().parse_args(())
    assert args.containers_json is None and args.out is None and args.trial == []
    assert args.trial_label == DEFAULT_TRIAL_LABEL and not args.strict and not args.json
    _dst_fixture_report(root, _dst_fixture())
    _dst_focus_and_flags(root, _dst_fixture())
    _dst_live(root, _dst_fixture())
    _dst_bad_inputs(root)
    for seed in DST_SEEDS:
        _dst_seeded(seed)


if __name__ == "__main__":
    raise SystemExit(main())
