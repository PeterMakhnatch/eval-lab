from __future__ import annotations

import argparse
import io
import json
import os
import random
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from ipaddress import IPv4Network, IPv6Network, ip_network
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

MAX_NETWORKS = 1024
MAX_POOLS = 1024
MAX_CONFLICTS = 8192
_MAX_JSON_BYTES = 16 * 1024 * 1024
_DOCKER_TIMEOUT_SECONDS = 30
_INSPECT_BATCH_SIZE = 64

type _Prefix = IPv4Network | IPv6Network
type _Owner = tuple[str, str, str]


class _Pool(NamedTuple):
    name: str
    subnet: _Prefix
    owner: _Owner | None


class _Conflict(TypedDict):
    compose_network: str
    compose_subnet: str
    docker_network: str
    docker_subnet: str


class _Report(TypedDict):
    ok: bool
    requested_subnets: int
    local_subnets: int
    conflicts: list[_Conflict]


def _mapping(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be a JSON object")
    return value


def _name(value: object, field: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or not value.isprintable():
        raise ValueError(f"invalid {field}")
    return value


def _owner(project: object, logical: object, physical: str) -> _Owner | None:
    if project is None or logical is None:
        return None
    return _name(project, "Compose project"), _name(logical, "Compose network"), physical


def _add_pools(pools: list[_Pool], name: str, owner: _Owner | None, entries: object, key: str) -> None:
    if not isinstance(entries, list) or len(entries) > MAX_POOLS:
        raise ValueError(f"{name}: expected at most {MAX_POOLS} IPAM config entries")
    for entry in entries:
        item = _mapping(entry, f"{name} IPAM config entry")
        if key not in item:
            continue
        raw = item[key]
        if not isinstance(raw, str) or len(raw) > 64 or "/" not in raw:
            raise ValueError(f"{name}: expected an IPAM subnet in CIDR notation")
        try:
            subnet = ip_network(raw)
        except ValueError as exc:
            raise ValueError(f"{name}: invalid IPAM subnet {raw!r}") from exc
        if len(pools) >= MAX_POOLS:
            raise ValueError(f"too many IPAM subnets (limit {MAX_POOLS})")
        pools.append(_Pool(name, subnet, owner))


def _requested(config: object) -> list[_Pool]:
    model = _mapping(config, "Compose config")
    networks = _mapping(model.get("networks", {}), "Compose networks")
    if len(networks) > MAX_NETWORKS:
        raise ValueError(f"too many Compose networks (limit {MAX_NETWORKS})")
    pools: list[_Pool] = []
    project = model.get("name")
    if project is not None:
        project = _name(project, "Compose project")
    for logical, value in networks.items():
        logical = _name(logical, "Compose network key")
        network = {} if value is None else _mapping(value, logical)
        external = network.get("external", False)
        if not isinstance(external, bool):
            raise ValueError(f"{logical}: expected resolved Compose external flag")
        if external or _name(network.get("driver", "bridge"), "Compose driver") != "bridge":
            continue
        ipam = _mapping(network.get("ipam", {}), f"{logical} IPAM")
        physical = _name(network.get("name", f"{project}_{logical}" if project else logical), "Docker network name")
        _add_pools(pools, logical, _owner(project, logical, physical), ipam.get("config", []), "subnet")
    return pools


def _local(inventory: object) -> list[_Pool]:
    if not isinstance(inventory, list) or len(inventory) > MAX_NETWORKS:
        raise ValueError(f"expected an inspect array of at most {MAX_NETWORKS} Docker networks")
    pools: list[_Pool] = []
    for entry in inventory:
        network = _mapping(entry, "Docker network inspect entry")
        if _name(network.get("Scope"), "Docker network scope") != "local":
            continue
        name = _name(network.get("Name"), "Docker network name")
        labels = network.get("Labels")
        labels = {} if labels is None else _mapping(labels, f"{name} labels")
        owner = _owner(labels.get("com.docker.compose.project"), labels.get("com.docker.compose.network"), name)
        ipam = _mapping(network.get("IPAM"), f"{name} IPAM")
        if "Config" not in ipam:
            raise ValueError(f"{name}: missing Docker IPAM.Config")
        entries = ipam["Config"]
        _add_pools(pools, name, owner, [] if entries is None else entries, "Subnet")
    return pools


def _overlaps(left: _Prefix, right: _Prefix) -> bool:
    if isinstance(left, IPv4Network):
        return isinstance(right, IPv4Network) and left.overlaps(right)
    return isinstance(right, IPv6Network) and left.overlaps(right)


def _compare(requested: Sequence[_Pool], local: Sequence[_Pool]) -> _Report:
    assert len(requested) <= MAX_POOLS and len(local) <= MAX_POOLS
    conflicts: list[_Conflict] = []
    for candidate in requested:
        for existing in local:
            if candidate.owner is not None and candidate.owner == existing.owner:
                continue
            if _overlaps(candidate.subnet, existing.subnet):
                if len(conflicts) >= MAX_CONFLICTS:
                    raise ValueError(f"too many subnet overlaps (limit {MAX_CONFLICTS})")
                conflicts.append({"compose_network": candidate.name, "compose_subnet": str(candidate.subnet),
                                  "docker_network": existing.name, "docker_subnet": str(existing.subnet)})
    conflicts.sort(key=lambda c: (c["compose_network"], c["compose_subnet"], c["docker_network"], c["docker_subnet"]))
    return {"ok": not conflicts, "requested_subnets": len(requested), "local_subnets": len(local), "conflicts": conflicts}


def _docker(argv: Sequence[str]) -> bytes:
    assert len(argv) >= 3 and argv[0] == "docker"
    label = " ".join(argv[:3]) if argv[1] == "network" else "docker compose config"
    deadline = time.monotonic() + _DOCKER_TIMEOUT_SECONDS
    data = bytearray()
    try:
        with subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True,
        ) as process:
            try:
                assert process.stdout is not None
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while len(data) <= _MAX_JSON_BYTES:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise ValueError(f"{label} timed out")
                        chunk = os.read(process.stdout.fileno(), min(65536, _MAX_JSON_BYTES + 1 - len(data)))
                        if not chunk:
                            break
                        data.extend(chunk)
                    else:
                        raise ValueError(f"{label} output exceeds size limit")
                status = process.wait(timeout=max(0, deadline - time.monotonic()))
                if status:
                    raise ValueError(f"{label} exited with status {status}")
                return bytes(data)
            finally:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
    except subprocess.TimeoutExpired:
        raise ValueError(f"{label} timed out") from None
    except OSError:
        raise ValueError(f"cannot run {label}") from None


def _decode_json(data: bytes, source: str) -> object:
    if len(data) > _MAX_JSON_BYTES:
        raise ValueError(f"{source} exceeds size limit")
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise ValueError(f"{source} contains invalid JSON") from None


def _read_json(path: Path) -> object:
    if not path.is_file():
        raise ValueError(f"expected a regular JSON file: {path}")
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_JSON_BYTES + 1)
    except OSError:
        raise ValueError(f"cannot read JSON file: {path}") from None
    return _decode_json(data, f"JSON file {path}")


def _compose(files: Sequence[Path], project: str | None, project_dir: Path | None = None) -> object:
    if len(files) > 64:
        raise ValueError("at most 64 Compose files are supported")
    argv = ["docker", "compose"]
    if project_dir is not None:
        argv.extend(("--project-directory", str(project_dir)))
    for path in files:
        argv.extend(("-f", str(path)))
    if project is not None:
        argv.extend(("-p", project))
    argv.extend(("config", "--format", "json"))
    return _decode_json(_docker(argv), "docker compose config")


def _inventory() -> object:
    ids_output = _docker(["docker", "network", "ls", "--quiet", "--no-trunc", "--filter", "scope=local"])
    if len(ids_output) > MAX_NETWORKS * 65:
        raise ValueError("docker network ls exceeds network limit")
    try:
        ids = ids_output.decode("ascii").splitlines()
    except UnicodeError:
        raise ValueError("docker network ls returned invalid IDs") from None
    if len(ids) > MAX_NETWORKS:
        raise ValueError("docker network ls exceeds network limit")
    if any(re.fullmatch(r"[0-9a-f]{64}", network_id) is None for network_id in ids) or len(set(ids)) != len(ids):
        raise ValueError("docker network ls returned invalid or duplicate IDs")
    inventory = []
    total_bytes = 0
    for start in range(0, len(ids), _INSPECT_BATCH_SIZE):
        batch = ids[start:start + _INSPECT_BATCH_SIZE]
        data = _docker(["docker", "network", "inspect", *batch])
        total_bytes += len(data)
        if total_bytes > _MAX_JSON_BYTES:
            raise ValueError("docker network inspect exceeds inventory size limit")
        rows = _decode_json(data, "docker network inspect")
        if not isinstance(rows, list) or len(rows) != len(batch):
            raise ValueError("docker network inspect returned incomplete results")
        remaining = set(batch)
        for row in rows:
            network_id = row.get("Id") if isinstance(row, dict) else None
            if not isinstance(network_id, str) or network_id not in remaining:
                raise ValueError("docker network inspect returned unexpected or duplicate IDs")
            remaining.remove(network_id)
        assert not remaining
        inventory.extend(rows)
    return inventory


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.compose_subnet_conflict", allow_abbrev=False,
        description="Check explicit Compose bridge subnets against local Docker network subnets before startup.",
        epilog="Read-only snapshot of the selected Docker context. A clean report does not reserve address space.",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("-f", "--compose", type=Path, action="append", default=[], metavar="FILE",
                        help="Compose file, repeat in merge order (default: Compose discovery)")
    source.add_argument("--compose-json", type=Path, metavar="FILE", help="read saved docker compose config --format json output")
    parser.add_argument("-p", "--project-name", help="use the same Compose project name as the trial")
    parser.add_argument("--project-directory", type=Path, help="use this working directory for Compose path resolution")
    parser.add_argument("--networks-json", type=Path, metavar="FILE", help="read a saved docker network inspect array instead of querying Docker")
    parser.add_argument("--strict", action="store_true", help="exit 1 for overlaps; inspection and input errors always exit 2")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--out", type=Path, metavar="FILE", help="also write the report to this file")
    return parser


def _format_text(report: _Report) -> str:
    if not report["requested_subnets"]:
        return "No explicit Compose bridge subnets to check; Docker networks were not inspected."
    lines = [f"{report['requested_subnets']} explicit Compose bridge subnet(s), {report['local_subnets']} local Docker subnet(s), "
             f"{len(report['conflicts'])} overlap(s)."]
    lines.extend(f"Compose {c['compose_network']} ({c['compose_subnet']}) overlaps Docker {c['docker_network']} ({c['docker_subnet']})"
                 for c in report["conflicts"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.compose_json is None:
            model = _compose(args.compose, args.project_name, args.project_directory)
        else:
            if args.project_name is not None or args.project_directory is not None:
                raise ValueError("a rendered --compose-json already has its project settings")
            model = _read_json(args.compose_json)
        requested = _requested(model)
        local = []
        if requested:
            inventory = _inventory() if args.networks_json is None else _read_json(args.networks_json)
            local = _local(inventory)
        report = _compare(requested, local)
        text = canon(report) if args.json else _format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        print(text)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_capture(argv: Sequence[str], docker: Callable[[Sequence[str]], bytes]) -> tuple[int, str, str]:
    from unittest.mock import patch

    stdout, stderr = io.StringIO(), io.StringIO()
    with patch.object(sys.modules[__name__], "_docker", docker), redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_networks(rng: random.Random) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, str]]]:
    base = f"10.{rng.randrange(1, 255)}"
    prefix = f"fd{rng.randrange(16, 256):02x}:{rng.randrange(1, 65536):x}"
    red, blue, adjacent, inside, outside = (f"{base}.{s}" for s in ("0.0/24", "2.0/24", "1.0/24", "0.128/25", "2.0/23"))
    v6, v6_adjacent, v6_outer = (f"{prefix}:{s}" for s in (":/64", ":1:0:0:0:0/64", ":/63"))

    def compose(name: str, *subnets: str, **options: Any) -> dict[str, Any]:
        return {"name": name, "ipam": {"config": [{"subnet": s} for s in subnets]}, **options}

    def local(name: str, *subnets: str, scope: str = "local", driver: str = "bridge", **labels: str) -> dict[str, Any]:
        return {"Id": f"{rng.getrandbits(256):064x}", "Name": name, "Scope": scope, "Driver": driver,
                "Labels": {f"com.docker.compose.{k}": v for k, v in labels.items()},
                "IPAM": {"Config": [{"Subnet": s} for s in subnets] or None}}

    config = {"name": "dst", "networks": {
        "red": compose("dst-shared", red, v6, driver="bridge"), "blue": compose("dst-blue", blue),
        "external": compose("external", red, external=True),
        "overlay": compose("dst-overlay", red, driver="overlay"), "default": compose("dst_default"),
    }}
    networks = [
        local("host", driver="host"),
        local("dst-shared", red, v6, blue, project="dst", network="red"),
        local("foreign", inside, v6_outer, project="dst", network="red"),
        local("other", outside, driver="macvlan"), local("bridge", red),
        local("dst-blue", blue, project="elsewhere", network="blue"),
        local("adjacent", adjacent, v6_adjacent), local("remote", red, scope="swarm"),
    ]
    rows = [dict(compose_network=key, compose_subnet=subnet, docker_network=name, docker_subnet=pool)
            for key, subnet, name, pool in (("blue", blue, "dst-blue", blue), ("blue", blue, "dst-shared", blue),
                                           ("blue", blue, "other", outside), ("red", red, "bridge", red),
                                           ("red", red, "foreign", inside), ("red", v6, "foreign", v6_outer))]
    rng.shuffle(networks)
    return config, networks, rows


def _dst_scenario(root: Path) -> None:
    rng = random.Random(0xC05E)
    config, records, rows = _dst_networks(rng)
    compose, inventory, out = (root / name for name in ("compose.json", "networks.json", "report.json"))
    first, second = root / "compose.yaml", root / "override.yaml"
    first.write_text("{}\n", encoding="utf-8")
    second.write_text("{}\n", encoding="utf-8")
    args = ("--compose-json", str(compose), "--networks-json", str(inventory), "--json")
    active = ("-f", str(first), "--compose", str(second), "-p", "dst", "--project-directory", str(root), "--json")
    calls: list[tuple[str, ...]] = []
    mode = "ok"

    def docker(argv: Sequence[str]) -> bytes:
        calls.append(tuple(argv))
        if tuple(argv[:2]) == ("docker", "compose"):
            assert tuple(argv[-3:]) == ("config", "--format", "json")
            assert [argv[i + 1] for i, flag in enumerate(argv) if flag == "-f"] == [str(first), str(second)]
            assert argv[argv.index("-p") + 1] == "dst" and argv[argv.index("--project-directory") + 1] == str(root)
            return json.dumps(config).encode()
        local = {r["Id"]: r for r in records if r["Scope"] == "local"}
        if tuple(argv[:3]) == ("docker", "network", "ls"):
            assert tuple(argv[3:]) == ("--quiet", "--no-trunc", "--filter", "scope=local")
            if mode == "unavailable":
                raise ValueError("Docker unavailable")
            return ("\n".join(local) + "\n").encode()
        assert tuple(argv[:3]) == ("docker", "network", "inspect")
        assert len(argv[3:]) == len(set(argv[3:])) and set(argv[3:]) == set(local)
        return json.dumps([local[i] for i in reversed(argv[3:])][int(mode == "race"):]).encode()

    def save() -> None:
        compose.write_text(json.dumps(config), encoding="utf-8")
        inventory.write_text(json.dumps(records), encoding="utf-8")

    save()
    code, raw, errors = _dst_capture((*args, "--out", str(out)), docker)
    assert code == 0 and not errors and not calls and out.read_bytes() == raw.encode()
    assert json.loads(raw) == {"ok": False, "requested_subnets": 3, "local_subnets": 10, "conflicts": rows}
    assert raw == canon(json.loads(raw)) + "\n"
    code, text, errors = _dst_capture((*args[:-1], "--strict"), docker)
    assert code == 1 and not errors and all(row["docker_subnet"] in text for row in rows)
    records.reverse()
    config["networks"] = dict(reversed(list(config["networks"].items())))
    save()
    assert _dst_capture((*args, "--strict"), docker) == (1, raw, "") and not calls
    assert _dst_capture(active, docker) == (0, raw, "")
    assert len(calls) == 3 and calls[0][1] == "compose"
    assert [c[1:3] for c in calls[1:]] == [("network", "ls"), ("network", "inspect")]
    for mode, reason in (("unavailable", "Docker unavailable"), ("race", "incomplete results")):
        code, text, errors = _dst_capture(active, docker)
        assert code == 2 and not text and reason in errors, mode
    mode = "ok"
    records[:] = [r for r in records if r["Name"] in ("adjacent", "dst-shared", "remote")]
    next(r for r in records if r["Name"] == "dst-shared")["IPAM"]["Config"].pop()
    save()
    code, clean, errors = _dst_capture((*args, "--strict"), docker)
    assert code == 0 and not errors and json.loads(clean) == {"ok": True, "requested_subnets": 3, "local_subnets": 4, "conflicts": []}
    inventory.write_text("not json", encoding="utf-8")
    for bad_args in (args, ("--compose-json", str(compose), "--networks-json", str(root / "absent"), "--json")):
        code, text, errors = _dst_capture(bad_args, docker)
        assert code == 2 and not text and errors
    config["networks"].pop("blue")
    config["networks"].pop("red")
    calls.clear()
    mode = "unavailable"
    code, text, errors = _dst_capture((*active, "--strict"), docker)
    assert code == 0 and not errors and len(calls) == 1
    assert json.loads(text) == {"ok": True, "requested_subnets": 0, "local_subnets": 0, "conflicts": []}


def _dst_invalid(root: Path, docker: Callable[[Sequence[str]], bytes]) -> None:
    config, inventory = root / "invalid-compose.json", root / "invalid-networks.json"
    args = ("--compose-json", str(config), "--networks-json", str(inventory), "--json")
    for left, right in (("bad/24", "10.0.0.0/8"), ("10.0.0.0/8", "bad/24")):
        config.write_text(canon({"networks": {"trial": {"ipam": {"config": [{"subnet": left}]}}}}), encoding="utf-8")
        inventory.write_text(canon([{"Name": "existing", "Scope": "local", "IPAM": {"Config": [{"Subnet": right}]}}]), encoding="utf-8")
        code, text, errors = _dst_capture(args, docker)
        assert code == 2 and not text and "invalid IPAM subnet" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)

    def never_docker(argv: Sequence[str]) -> bytes:
        raise AssertionError(argv)

    code, text, errors = _dst_capture(("--help",), never_docker)
    assert code == 0 and not errors and all(x in text for x in ("--compose-json", "--networks-json", "--out", "--strict", "--json"))
    with tempfile.TemporaryDirectory(dir=root) as directory:
        _dst_invalid(Path(directory), never_docker)
        _dst_scenario(Path(directory).resolve())


if __name__ == "__main__":
    raise SystemExit(main())
