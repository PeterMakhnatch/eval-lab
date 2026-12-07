from __future__ import annotations

import argparse
import ipaddress
import json
import random
import sys
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
WILDCARD = "0.0.0.0"
PROTOCOLS = ("tcp", "udp")
DEFAULT_NAMESPACE = "host"
DEFAULT_EPHEMERAL = (32768, 60999)
MAX_LISTENERS = 1024
MAX_NAME = 128
PLAN_KEYS = frozenset({"service", "namespace", "protocol", "address", "port", "reuseport"})
DST_SEEDS = (0, 1, 2, 3, 5, 8, 13, 21, 34, 55, 89, 144, 233, 377, 610, 987, 1597, 2584)
DST_SWEEP = 160


@dataclass(frozen=True)
class Listener:
    index: int
    service: str
    namespace: str
    protocol: str
    address: str
    port: int
    reuseport: bool


def _name(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_NAME or not value.isprintable():
        raise ValueError(f"{field} must be a printable string of 1 to {MAX_NAME} characters")
    return value


def _address(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("address must be an IPv4 address string")
    try:
        parsed = ipaddress.IPv4Address(value)
    except ValueError as exc:
        raise ValueError(f"address {value!r} is not an IPv4 address") from exc
    return str(parsed)


def _port(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 65535:
        raise ValueError(f"port {value!r} must be an integer from 0 to 65535")
    return value


def make_listener(index: int, raw: Any) -> Listener:
    assert 0 <= index < MAX_LISTENERS
    if not isinstance(raw, dict):
        raise ValueError(f"listener {index} must be an object")
    unknown = sorted(set(raw) - PLAN_KEYS)
    if unknown:
        raise ValueError(f"listener {index} has unknown keys: {', '.join(map(str, unknown))}")
    protocol = raw.get("protocol")
    if protocol not in PROTOCOLS:
        raise ValueError(f"listener {index} protocol must be tcp or udp")
    reuseport = raw.get("reuseport", False)
    if type(reuseport) is not bool:
        raise ValueError(f"listener {index} reuseport must be a boolean")
    return Listener(
        index=index,
        service=_name(raw.get("service"), "service"),
        namespace=_name(raw.get("namespace", DEFAULT_NAMESPACE), "namespace"),
        protocol=protocol,
        address=_address(raw.get("address")),
        port=_port(raw.get("port")),
        reuseport=reuseport,
    )


def parse_listen(spec: str) -> dict[str, Any]:
    owner, separator, target = spec.partition("=")
    service, at, namespace = owner.partition("@")
    protocol, slash, endpoint = target.partition("/")
    address, colon, port = endpoint.rpartition(":")
    reuseport = port.endswith("+reuseport")
    port = port.removesuffix("+reuseport")
    if not (separator and slash and colon and port.isdigit() and len(port) <= 5):
        raise ValueError(f"--listen {spec!r} must look like SERVICE[@NS]=PROTO/ADDRESS:PORT[+reuseport]")
    raw: dict[str, Any] = {"service": service, "protocol": protocol, "address": address, "port": int(port)}
    if at:
        raw["namespace"] = namespace
    if reuseport:
        raw["reuseport"] = True
    return raw


def load_plan(path: Path) -> list[Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: invalid plan JSON") from exc
    if not isinstance(data, dict) or set(data) != {"listeners"} or not isinstance(data["listeners"], list):
        raise ValueError(f"{path}: plan must be an object with only a listeners list")
    return data["listeners"]


def build_listeners(raws: Sequence[Any]) -> tuple[Listener, ...]:
    if not raws:
        raise ValueError("no listeners: pass --plan or --listen")
    if len(raws) > MAX_LISTENERS:
        raise ValueError(f"too many listeners: {len(raws)} > {MAX_LISTENERS}")
    listeners = tuple(make_listener(index, raw) for index, raw in enumerate(raws))
    assert [item.index for item in listeners] == list(range(len(raws)))
    return listeners


def _overlap(first: Listener, second: Listener) -> str | None:
    if first.address == second.address:
        return "same-address"
    if WILDCARD in (first.address, second.address):
        return "wildcard"
    return None


def _endpoint(item: Listener) -> dict[str, Any]:
    return {"index": item.index, "service": item.service, "address": item.address, "reuseport": item.reuseport}


def find_conflicts(listeners: Sequence[Listener]) -> list[dict[str, Any]]:
    assert len(listeners) <= MAX_LISTENERS
    groups: dict[tuple[str, str, int], list[Listener]] = {}
    for item in listeners:
        if item.port:
            groups.setdefault((item.namespace, item.protocol, item.port), []).append(item)
    conflicts: list[dict[str, Any]] = []
    for (namespace, protocol, port), members in sorted(groups.items()):
        for offset, first in enumerate(members):
            for second in members[offset + 1:]:
                reason = _overlap(first, second)
                if reason is None or (first.reuseport and second.reuseport):
                    continue
                conflicts.append({
                    "namespace": namespace, "protocol": protocol, "port": port, "reason": reason,
                    "first": _endpoint(first), "second": _endpoint(second),
                })
    assert len(conflicts) <= len(listeners) * len(listeners)
    return conflicts


def find_exhaustion(listeners: Sequence[Listener], low: int, high: int) -> list[dict[str, Any]]:
    assert 1 <= low <= high <= 65535
    occupied: dict[tuple[str, str], set[int]] = {}
    automatic: dict[tuple[str, str], list[Listener]] = {}
    for item in listeners:
        key = (item.namespace, item.protocol)
        if item.port == 0:
            automatic.setdefault(key, []).append(item)
        elif low <= item.port <= high:
            occupied.setdefault(key, set()).add(item.port)
    rows: list[dict[str, Any]] = []
    for key, members in sorted(automatic.items(), key=lambda pair: pair[0]):
        available = high - low + 1 - len(occupied.get(key, ()))
        assert available >= 0
        if len(members) > available:
            rows.append({
                "namespace": key[0], "protocol": key[1], "requested": len(members),
                "available": available, "services": sorted({item.service for item in members}),
            })
    return rows


def check(listeners: Sequence[Listener], ephemeral: tuple[int, int] = DEFAULT_EPHEMERAL) -> dict[str, Any]:
    low, high = ephemeral
    conflicts = find_conflicts(listeners)
    exhausted = find_exhaustion(listeners, low, high)
    return {
        "schema": SCHEMA,
        "ok": not conflicts and not exhausted,
        "listeners": len(listeners),
        "kernel_assigned": sum(1 for item in listeners if item.port == 0),
        "namespaces": sorted({item.namespace for item in listeners}),
        "ephemeral_range": [low, high],
        "conflicts": conflicts,
        "exhausted": exhausted,
    }


def format_text(report: dict[str, Any]) -> str:
    low, high = report["ephemeral_range"]
    lines = [
        f"port-bind-check ok={report['ok']} listeners={report['listeners']} "
        f"kernel_assigned={report['kernel_assigned']} conflicts={len(report['conflicts'])} "
        f"exhausted={len(report['exhausted'])} ephemeral={low}-{high}"
    ]
    for row in report["conflicts"]:
        first, second = row["first"], row["second"]
        lines.append(
            f"CONFLICT {row['protocol']}/{row['port']} netns={row['namespace']} ({row['reason']}): "
            f"{first['service']} on {first['address']} and {second['service']} on {second['address']}"
        )
    for row in report["exhausted"]:
        lines.append(
            f"EXHAUSTED {row['protocol']} netns={row['namespace']}: {row['requested']} kernel-assigned "
            f"ports > {row['available']} free ({', '.join(row['services'])})"
        )
    return "\n".join(lines) + "\n"


def _ephemeral(raw: str) -> tuple[int, int]:
    low, dash, high = raw.partition("-")
    if not (dash and low.isdigit() and high.isdigit() and len(low) <= 5 and len(high) <= 5):
        raise argparse.ArgumentTypeError("must look like LOW-HIGH")
    bounds = (int(low), int(high))
    if not 1 <= bounds[0] <= bounds[1] <= 65535:
        raise argparse.ArgumentTypeError("needs 1 <= LOW <= HIGH <= 65535")
    return bounds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.port_bind_check",
        description="Find planned exclusive IPv4 listeners that cannot bind together, per network namespace.",
    )
    parser.add_argument("--plan", type=Path, help="JSON file with a listeners list")
    parser.add_argument(
        "--listen", action="append", default=[], metavar="SPEC",
        help="SERVICE[@NS]=PROTO/ADDRESS:PORT[+reuseport]; port 0 asks the kernel",
    )
    parser.add_argument("--ephemeral-range", type=_ephemeral, default=DEFAULT_EPHEMERAL, metavar="LOW-HIGH")
    parser.add_argument("--strict", action="store_true", help="exit 1 on any conflict or exhaustion")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _report(args: argparse.Namespace) -> dict[str, Any]:
    raws: list[Any] = [] if args.plan is None else load_plan(args.plan)
    if len(args.listen) > MAX_LISTENERS:
        raise ValueError(f"too many --listen values: {len(args.listen)}")
    raws.extend(parse_listen(spec) for spec in args.listen)
    return check(build_listeners(raws), args.ephemeral_range)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = _report(args)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.out is None:
        sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _sim_blocked(table: dict[tuple[str, str, int], list[Listener]], item: Listener) -> bool:
    holders = table.get((item.namespace, item.protocol, item.port), [])
    assert len(holders) <= MAX_LISTENERS
    for holder in holders:
        shared = holder.reuseport and item.reuseport
        covers = holder.address == item.address or WILDCARD in (holder.address, item.address)
        if covers and not shared:
            return True
    return False


def _sim_autobind(
    table: dict[tuple[str, str, int], list[Listener]], item: Listener, low: int, high: int,
    rng: random.Random,
) -> int | None:
    span = high - low + 1
    start = rng.randrange(span)
    for step in range(span):
        candidate = low + (start + step) % span
        if (item.namespace, item.protocol, candidate) not in table:
            return candidate
    return None


def sim_kernel(
    listeners: Sequence[Listener], low: int, high: int, rng: random.Random
) -> tuple[dict[int, int], list[int]]:
    table: dict[tuple[str, str, int], list[Listener]] = {}
    bound: dict[int, int] = {}
    failed: list[int] = []
    fixed = [item for item in listeners if item.port]
    automatic = [item for item in listeners if not item.port]
    rng.shuffle(fixed)
    rng.shuffle(automatic)
    for item in fixed:
        if _sim_blocked(table, item):
            failed.append(item.index)
            continue
        table.setdefault((item.namespace, item.protocol, item.port), []).append(item)
        bound[item.index] = item.port
    for item in automatic:
        port = _sim_autobind(table, item, low, high, rng)
        if port is None:
            failed.append(item.index)
            continue
        table[(item.namespace, item.protocol, port)] = [item]
        bound[item.index] = port
    assert len(bound) + len(failed) == len(listeners)
    return bound, failed


def _sim_plan(rng: random.Random) -> tuple[list[dict[str, Any]], tuple[int, int]]:
    low = rng.choice((40000, 8079, 50000))
    ephemeral = (low, low + rng.randrange(1, 6))
    raws: list[dict[str, Any]] = []
    for index in range(rng.randrange(1, 14)):
        raw: dict[str, Any] = {
            "service": rng.choice(("hub", "api", "db", "seat-a", "seat-b")) + f"-{index}",
            "namespace": rng.choice(("host", "net-a", "net-b")),
            "protocol": rng.choice(PROTOCOLS),
            "address": rng.choice((WILDCARD, "127.0.0.1", "10.0.0.2")),
            "port": rng.choice((0, 0, 80, 8080, 8081, 5432, low)),
        }
        if rng.random() < 0.25:
            raw["reuseport"] = True
        raws.append(raw)
    return raws, ephemeral


def _dst_seed(seed: int) -> None:
    rng = random.Random(f"port-bind-check:{seed}")
    raws, ephemeral = _sim_plan(rng)
    listeners = build_listeners(raws)
    report = check(listeners, ephemeral)
    bound, failed = sim_kernel(listeners, *ephemeral, rng)
    pairs = {(row["first"]["index"], row["second"]["index"]) for row in report["conflicts"]}
    named = {index for pair in pairs for index in pair}
    fixed_failed = [index for index in failed if listeners[index].port]
    assert bool(fixed_failed) == bool(pairs), seed
    assert set(fixed_failed) <= named, seed
    assert all(first not in bound or second not in bound for first, second in pairs), seed
    for row in report["conflicts"]:
        first, second = listeners[row["first"]["index"]], listeners[row["second"]["index"]]
        assert first.namespace == second.namespace and first.protocol == second.protocol, seed
        assert first.port == second.port == row["port"] != 0, seed
        assert not (first.reuseport and second.reuseport), seed
    expected = {(row["namespace"], row["protocol"]): row["requested"] - row["available"] for row in report["exhausted"]}
    actual: dict[tuple[str, str], int] = {}
    for index in failed:
        item = listeners[index]
        if not item.port:
            actual[(item.namespace, item.protocol)] = actual.get((item.namespace, item.protocol), 0) + 1
    assert actual == expected, seed
    automatic: dict[tuple[str, str, int], int] = {}
    for index, port in bound.items():
        if not listeners[index].port:
            assert ephemeral[0] <= port <= ephemeral[1], seed
            key = (listeners[index].namespace, listeners[index].protocol, port)
            assert key not in automatic, seed
            automatic[key] = index
    assert report["ok"] == (not failed), seed
    assert canon(report) == canon(check(build_listeners(json.loads(canon(raws))), ephemeral)), seed


def _scenario(specs: Sequence[str], ephemeral: tuple[int, int] = DEFAULT_EPHEMERAL) -> dict[str, Any]:
    return check(build_listeners([parse_listen(spec) for spec in specs]), ephemeral)


def _dst_scenarios() -> None:
    wildcard = _scenario(("hub=tcp/0.0.0.0:8080", "api=tcp/127.0.0.1:8080"))
    assert not wildcard["ok"] and len(wildcard["conflicts"]) == 1
    row = wildcard["conflicts"][0]
    assert row["reason"] == "wildcard" and (row["first"]["service"], row["second"]["service"]) == ("hub", "api")
    text = format_text(wildcard)
    assert "hub on 0.0.0.0" in text and "api on 127.0.0.1" in text
    same = _scenario(("db=udp/10.0.0.2:5432", "cache=udp/10.0.0.2:5432"))
    assert same["conflicts"][0]["reason"] == "same-address"
    assert _scenario(("hub=tcp/127.0.0.1:80", "api=tcp/10.0.0.2:80"))["ok"]
    assert _scenario(("hub=tcp/0.0.0.0:53", "dns=udp/0.0.0.0:53"))["ok"]
    assert _scenario(("hub@seat-a=tcp/0.0.0.0:80", "hub@seat-b=tcp/0.0.0.0:80"))["ok"]
    assert not _scenario(("hub@seat-a=tcp/0.0.0.0:80", "api@seat-a=tcp/0.0.0.0:80"))["ok"]
    assert _scenario(("a=tcp/0.0.0.0:0", "b=tcp/0.0.0.0:0", "c=tcp/127.0.0.1:0"))["ok"]
    assert _scenario(("a=tcp/0.0.0.0:443+reuseport", "b=tcp/0.0.0.0:443+reuseport"))["ok"]
    assert not _scenario(("a=tcp/0.0.0.0:443+reuseport", "b=tcp/0.0.0.0:443"))["ok"]
    exhausted = _scenario(("a=udp/0.0.0.0:0", "b=udp/0.0.0.0:0", "c=udp/0.0.0.0:9001"), (9000, 9001))
    assert exhausted["exhausted"] == [{
        "namespace": "host", "protocol": "udp", "requested": 2, "available": 1, "services": ["a", "b"],
    }]
    assert _scenario(("a=udp/0.0.0.0:0", "b=tcp/0.0.0.0:0"), (9000, 9000))["ok"]
    assert parse_listen("x@n=tcp/1.2.3.4:5") == {
        "service": "x", "namespace": "n", "protocol": "tcp", "address": "1.2.3.4", "port": 5,
    }


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_faults(root: Path) -> None:
    good = {"service": "hub", "protocol": "tcp", "address": "0.0.0.0", "port": 80}
    bodies = (
        "{", '{"listeners": {}}', '{"listeners": [], "extra": 1}', '{"listeners": []}',
        json.dumps({"listeners": [{**good, "address": "::1"}]}),
        json.dumps({"listeners": [{**good, "address": "300.1.1.1"}]}),
        json.dumps({"listeners": [{**good, "port": 70000}]}),
        json.dumps({"listeners": [{**good, "port": True}]}),
        json.dumps({"listeners": [{**good, "protocol": "sctp"}]}),
        json.dumps({"listeners": [{**good, "service": ""}]}),
        json.dumps({"listeners": [{**good, "reuseport": "yes"}]}),
        json.dumps({"listeners": [{**good, "bogus": 1}]}),
        json.dumps({"listeners": [good] * (MAX_LISTENERS + 1)}),
        json.dumps({"listeners": [7]}),
    )
    for index, body in enumerate(bodies):
        path = root / f"fault-{index}.json"
        path.write_text(body, encoding="utf-8")
        code, output, errors = _capture(lambda path=path: main(["--plan", str(path)]))
        assert code == 2 and output == "" and "error:" in errors, body
    path = root / "fault-bytes.json"
    path.write_bytes(b"\xff\xfe")
    argvs = (
        ["--plan", str(path)], ["--plan", str(root / "missing.json")], [],
        ["--listen", "hub=tcp/0.0.0.0"], ["--listen", "hub=tcp/0.0.0.0:99999"],
        ["--listen", "=tcp/0.0.0.0:80"], ["--listen", "hub=tcp:0.0.0.0:80"],
        ["--listen", "a=tcp/0.0.0.0:1", "--ephemeral-range", "9-1"],
        ["--listen", "a=tcp/0.0.0.0:1", "--ephemeral-range", "0-10"],
        ["--listen", "a=tcp/0.0.0.0:1", "--out", str(root / "fault-0.json" / "report.txt")],
    )
    for argv in argvs:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and errors == "" and "--listen" in output and "--ephemeral-range" in output
    plan = root / "plan.json"
    plan.write_text(json.dumps({"listeners": [
        {"service": "hub", "protocol": "tcp", "address": "0.0.0.0", "port": 8080},
        {"service": "seat-a", "namespace": "net-a", "protocol": "tcp", "address": "0.0.0.0", "port": 8080},
    ]}), encoding="utf-8")
    clash = ["--plan", str(plan), "--listen", "api=tcp/127.0.0.1:8080", "--json"]
    code, output, errors = _capture(lambda: main(clash))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    assert [(row["first"]["service"], row["second"]["service"]) for row in report["conflicts"]] == [("hub", "api")]
    code, _, _ = _capture(lambda: main([*clash, "--strict"]))
    assert code == 1
    target = root / "nested" / "report.json"
    code, quiet, errors = _capture(lambda: main([*clash, "--strict", "--out", str(target)]))
    assert code == 1 and quiet == "" and errors == ""
    assert target.read_text(encoding="utf-8") == output
    clean = ["--plan", str(plan), "--listen", "api=udp/127.0.0.1:8080", "--strict"]
    code, text, errors = _capture(lambda: main(clean))
    assert code == 0 and errors == "" and text.startswith("port-bind-check ok=True")
    code, text, _ = _capture(lambda: main(["--listen", "a=tcp/0.0.0.0:0", "--listen", "b=tcp/0.0.0.0:0",
                                           "--ephemeral-range", "7000-7000", "--strict"]))
    assert code == 1 and "EXHAUSTED tcp netns=host" in text and "(a, b)" in text
    args = build_parser().parse_args([])
    assert args.plan is None and args.listen == [] and args.out is None
    assert args.ephemeral_range == DEFAULT_EPHEMERAL and not args.strict and not args.json


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_scenarios()
    for seed in (*DST_SEEDS, *range(10_000, 10_000 + DST_SWEEP)):
        _dst_seed(seed)
    _dst_faults(root)
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
