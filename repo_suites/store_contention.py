from __future__ import annotations

import argparse
import dataclasses
import json
import random
import re
import sys
import zlib
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon, sha256_text

SCHEMA = 1
DISCIPLINES = ("naive", "locked", "framed")
RETRIES = ("none", "immediate", "deferred")
FAULT_KINDS = ("torn", "lost-ack")
ANOMALY_KINDS = ("lose", "duplicate", "reorder", "interleave")
MAX_WRITERS = 8
MAX_READERS = 8
MAX_RECORDS = 32
MAX_READS = 8
MAX_CHUNK_BYTES = 64
MAX_FAULTS = 4
MAX_SCHEDULES = 10_000
MAX_ANOMALIES = 64
MAX_SEED_CHARS = 128
MAX_RECORD_BYTES = 40
EXCERPT_CHARS = 48
PAYLOAD = "abcdefghijklmnop"
RECORD_RE = re.compile(r"(w\d+\.\d+)\|[a-p]*\|([0-9a-f]{8})")
DEFAULT_SEED = "store-contention-v1"
DST_CASES: tuple[tuple[dict[str, Any], tuple[str, ...], tuple[str, ...]], ...] = (
    ({"fault_rate": 60, "max_faults": 3}, (), ANOMALY_KINDS),
    ({"discipline": "naive", "fault_rate": 0, "chunk_bytes": 4}, ("lose", "interleave"), ()),
    ({"discipline": "locked", "retry": "none", "faults": ("torn",), "fault_rate": 60},
     ("lose", "interleave"), ("duplicate",)),
    ({"discipline": "locked", "faults": ("lost-ack",), "fault_rate": 60},
     ("duplicate",), ("lose", "reorder", "interleave")),
    ({"retry": "deferred", "faults": ("torn",), "fault_rate": 60},
     ("reorder",), ("lose", "duplicate", "interleave")),
    ({"retry": "none", "faults": ("torn",), "fault_rate": 60},
     ("lose",), ("duplicate", "reorder", "interleave")),
    ({"discipline": "locked", "fault_rate": 0}, (), ANOMALY_KINDS),
)
REGRESSION_SEEDS: tuple[tuple[dict[str, Any], int, str, tuple[str, ...]], ...] = (
    ({"discipline": "locked"}, 3, "s00003-80dc14675d7d", ("lose", "duplicate", "interleave")),
    ({"discipline": "locked"}, 0, "s00000-9e477cb2227c", ("duplicate",)),
    ({"discipline": "naive", "retry": "deferred"}, 3, "s00003-595470008be5",
     ("lose", "reorder", "interleave")),
    ({"retry": "deferred", "faults": ("torn",), "fault_rate": 60}, 0, "s00000-a07e694670dd",
     ("reorder",)),
)


@dataclass(frozen=True)
class Config:
    writers: int = 3
    readers: int = 2
    records: int = 4
    reads: int = 2
    chunk_bytes: int = 8
    discipline: str = "framed"
    retry: str = "immediate"
    fault_rate: int = 25
    max_faults: int = 2
    faults: tuple[str, ...] = FAULT_KINDS
    seed: str = DEFAULT_SEED
    schedules: int = 200

    def __post_init__(self) -> None:
        assert 1 <= self.writers <= MAX_WRITERS and 0 <= self.readers <= MAX_READERS
        assert 1 <= self.records <= MAX_RECORDS and 0 <= self.reads <= MAX_READS
        assert 1 <= self.chunk_bytes <= MAX_CHUNK_BYTES
        assert self.discipline in DISCIPLINES and self.retry in RETRIES
        assert 0 <= self.fault_rate <= 100 and 0 <= self.max_faults <= MAX_FAULTS
        assert len(set(self.faults)) == len(self.faults) and set(self.faults) <= set(FAULT_KINDS)
        assert 0 < len(self.seed) <= MAX_SEED_CHARS and 1 <= self.schedules <= MAX_SCHEDULES


@dataclass
class Writer:
    index: int
    queue: deque[int]
    deferred: deque[int] = field(default_factory=deque)
    attempts: dict[int, int] = field(default_factory=dict)
    seq: int | None = None
    data: bytes = b""
    written: int = 0
    fault: str | None = None
    cut: int = 0
    done: bool = False


@dataclass
class World:
    config: Config
    rng: random.Random
    reads_left: list[int]
    views: list[list[str]]
    store: bytearray = field(default_factory=bytearray)
    lock: int | None = None
    faults_used: int = 0
    acked: set[str] = field(default_factory=set)
    trace: list[str] = field(default_factory=list)
    faults: list[dict[str, Any]] = field(default_factory=list)
    anomalies: set[tuple[str, str, str]] = field(default_factory=set)


def _key(writer: int, seq: int) -> str:
    return f"w{writer}.{seq}"


def encode_record(writer: int, seq: int) -> bytes:
    assert 0 <= writer < MAX_WRITERS and 0 <= seq < MAX_RECORDS
    head = f"{_key(writer, seq)}|{PAYLOAD[: 4 + (writer + seq) % 12]}"
    data = f"{head}|{zlib.crc32(head.encode('ascii')):08x}\n".encode("ascii")
    assert len(data) <= MAX_RECORD_BYTES
    return data


def parse_store(store: bytes | bytearray) -> tuple[list[str], list[str]]:
    valid: list[str] = []
    broken: list[str] = []
    for raw in bytes(store).split(b"\n")[:-1]:
        text = raw.decode("ascii", errors="replace")
        match = RECORD_RE.fullmatch(text)
        head = text.rpartition("|")[0]
        if match and int(match[2], 16) == zlib.crc32(head.encode("ascii")):
            valid.append(match[1])
        else:
            broken.append(text[:EXCERPT_CHARS])
    return valid, broken


def _chunk_count(size: int, chunk_bytes: int) -> int:
    assert size > 0 and chunk_bytes > 0
    return -(-size // chunk_bytes)


def _step_bound(config: Config) -> int:
    attempts = config.writers * config.records + config.max_faults
    chunks = _chunk_count(MAX_RECORD_BYTES, config.chunk_bytes)
    return attempts * (chunks + 2) + config.readers * config.reads + 1


def _note(world: World, kind: str, record: str, observer: str) -> None:
    assert kind in ANOMALY_KINDS and record and observer
    world.anomalies.add((kind, record, observer))


def _writer_ready(world: World, writer: Writer) -> bool:
    if writer.done:
        return False
    if writer.seq is not None or world.config.discipline == "naive":
        return True
    return world.lock is None


def _finish(world: World, writer: Writer, acked: bool) -> None:
    seq = writer.seq
    assert seq is not None
    if world.lock == writer.index:
        world.lock = None
    assert world.config.discipline == "naive" or world.lock is None
    if acked:
        world.acked.add(_key(writer.index, seq))
    elif world.config.retry == "immediate":
        writer.queue.appendleft(seq)
    elif world.config.retry == "deferred":
        writer.deferred.append(seq)
    writer.seq = None
    writer.done = not writer.queue and not writer.deferred


def _draw_fault(world: World, writer: Writer) -> None:
    config = world.config
    assert writer.seq is not None and writer.fault is None
    if world.faults_used >= config.max_faults or not config.faults:
        return
    if world.rng.randrange(100) >= config.fault_rate:
        return
    chunks = _chunk_count(len(writer.data), config.chunk_bytes)
    writer.fault = world.rng.choice(config.faults)
    writer.cut = world.rng.randrange(1, chunks) if writer.fault == "torn" and chunks > 1 else 0
    world.faults_used += 1
    world.faults.append({
        "writer": writer.index, "record": _key(writer.index, writer.seq),
        "kind": writer.fault, "cut": writer.cut, "step": len(world.trace),
    })


def _begin(world: World, writer: Writer) -> None:
    config = world.config
    seq = writer.queue.popleft() if writer.queue else writer.deferred.popleft()
    attempt = writer.attempts.get(seq, 0) + 1
    assert attempt <= config.max_faults + 1
    writer.attempts[seq] = attempt
    writer.seq, writer.written, writer.fault, writer.cut = seq, 0, None, 0
    writer.data = encode_record(writer.index, seq)
    if config.discipline != "naive":
        assert world.lock is None
        world.lock = writer.index
    if config.discipline == "framed":
        del world.store[world.store.rfind(b"\n") + 1:]
        if _key(writer.index, seq) in parse_store(world.store)[0]:
            world.trace.append(f"w{writer.index}=")
            _finish(world, writer, acked=True)
            return
    _draw_fault(world, writer)
    world.trace.append(f"w{writer.index}+")


def _write_step(world: World, writer: Writer) -> None:
    config = world.config
    chunks = _chunk_count(len(writer.data), config.chunk_bytes)
    assert writer.seq is not None and 0 <= writer.written < chunks
    if writer.fault == "torn" and writer.written == writer.cut:
        world.trace.append(f"w{writer.index}!t")
        _finish(world, writer, acked=False)
        return
    start = writer.written * config.chunk_bytes
    world.store += writer.data[start:start + config.chunk_bytes]
    writer.written += 1
    world.trace.append(f"w{writer.index}c")
    if writer.written < chunks:
        return
    if writer.fault == "lost-ack":
        world.trace.append(f"w{writer.index}!a")
        _finish(world, writer, acked=False)
        return
    _finish(world, writer, acked=True)


def _read_step(world: World, reader: int) -> None:
    assert world.reads_left[reader] > 0
    world.reads_left[reader] -= 1
    observer = f"r{reader}"
    valid, _ = parse_store(world.store)
    seen = set(valid)
    for key in sorted(world.acked - seen):
        _note(world, "lose", key, observer)
    previous = world.views[reader]
    if valid[:len(previous)] != previous:
        missing = sorted(set(previous) - seen)
        for key in missing:
            _note(world, "lose", key, observer)
        if not missing:
            _note(world, "reorder", previous[0], observer)
    world.views[reader] = valid
    world.trace.append(observer)


def _final_check(world: World) -> None:
    config = world.config
    valid, broken = parse_store(world.store)
    counts: dict[str, int] = {}
    last: dict[str, int] = {}
    for key in valid:
        counts[key] = counts.get(key, 0) + 1
        if counts[key] > 1:
            continue
        writer, _, seq = key.partition(".")
        if int(seq) < last.get(writer, -1):
            _note(world, "reorder", key, "final")
        last[writer] = max(last.get(writer, -1), int(seq))
    for writer in range(config.writers):
        for seq in range(config.records):
            key = _key(writer, seq)
            if key not in counts:
                _note(world, "lose", key, "final")
            elif counts[key] > 1:
                _note(world, "duplicate", key, "final")
    for text in broken:
        _note(world, "interleave", text or "<empty>", "final")


def _schedule_row(world: World, index: int) -> dict[str, Any]:
    trace = " ".join(world.trace)
    identity = {**dataclasses.asdict(world.config), "schedules": None}
    digest = sha256_text(f"{canon(identity)}|{index}|{trace}")
    anomalies = sorted(world.anomalies, key=lambda item: (ANOMALY_KINDS.index(item[0]), item))
    kinds = [kind for kind in ANOMALY_KINDS if any(item[0] == kind for item in anomalies)]
    return {
        "index": index,
        "name": f"s{index:05d}-{digest[:12]}",
        "kinds": kinds,
        "anomaly_count": len(anomalies),
        "anomalies": [
            {"kind": kind, "record": record, "observer": observer}
            for kind, record, observer in anomalies[:MAX_ANOMALIES]
        ],
        "faults": world.faults,
        "steps": len(world.trace),
        "trace": trace,
        "store_sha256": sha256_text(bytes(world.store).decode("ascii")),
    }


def run_schedule(config: Config, index: int) -> dict[str, Any]:
    assert 0 <= index < config.schedules
    world = World(
        config=config, rng=random.Random(f"{config.seed}:{index}"),
        reads_left=[config.reads] * config.readers, views=[[] for _ in range(config.readers)],
    )
    writers = [Writer(index=i, queue=deque(range(config.records))) for i in range(config.writers)]
    for _ in range(_step_bound(config)):
        actors = [("w", w.index) for w in writers if _writer_ready(world, w)]
        actors += [("r", r) for r, left in enumerate(world.reads_left) if left > 0]
        if not actors:
            break
        kind, actor = world.rng.choice(actors)
        if kind == "r":
            _read_step(world, actor)
        elif writers[actor].seq is None:
            _begin(world, writers[actor])
        else:
            _write_step(world, writers[actor])
    else:
        raise AssertionError("schedule exceeded its step bound")
    assert all(w.done for w in writers) and world.lock is None
    assert world.faults_used == len(world.faults) <= config.max_faults
    _final_check(world)
    return _schedule_row(world, index)


def build_report(config: Config, only: int | None = None) -> dict[str, Any]:
    if only is not None and not 0 <= only < config.schedules:
        raise ValueError(f"--only must be in [0, {config.schedules - 1}]")
    indices = range(config.schedules) if only is None else range(only, only + 1)
    rows = [run_schedule(config, index) for index in indices]
    losing = [row for row in rows if row["kinds"]]
    assert len({row["name"] for row in rows}) == len(rows)
    return {
        "schema": SCHEMA,
        "config": dataclasses.asdict(config),
        "only": only,
        "schedules_run": len(rows),
        "losing_count": len(losing),
        "schedules_by_kind": {
            kind: sum(kind in row["kinds"] for row in losing) for kind in ANOMALY_KINDS
        },
        "faults_injected": sum(len(row["faults"]) for row in rows),
        "run_sha256": sha256_text("\n".join(row["name"] for row in rows)),
        "ok": not losing,
        "losing": losing,
    }


def format_text(report: dict[str, Any]) -> str:
    config = report["config"]
    lines = [
        f"store-contention discipline={config['discipline']} retry={config['retry']} "
        f"writers={config['writers']} readers={config['readers']} records={config['records']} "
        f"schedules={report['schedules_run']} losing={report['losing_count']} "
        f"faults={report['faults_injected']} ok={str(report['ok']).lower()}"
    ]
    for row in report["losing"]:
        faults = ",".join(f"{f['record']}:{f['kind']}@{f['cut']}" for f in row["faults"]) or "none"
        first = row["anomalies"][0]
        lines.append(
            f"LOSES {row['name']} kinds={','.join(row['kinds'])} faults={faults} "
            f"first={first['kind']}:{first['record']}@{first['observer']}"
        )
    lines.append(" ".join(f"{kind}={report['schedules_by_kind'][kind]}" for kind in ANOMALY_KINDS))
    return "\n".join(lines) + "\n"


def _bounded(low: int, high: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]")
        return value

    return parse


def _fault_kinds(raw: str) -> tuple[str, ...]:
    if raw == "none":
        return ()
    kinds = tuple(part.strip() for part in raw.split(",")[: len(FAULT_KINDS) + 1])
    if not kinds or len(set(kinds)) != len(kinds) or not set(kinds) <= set(FAULT_KINDS):
        raise argparse.ArgumentTypeError(f"expected none or a subset of {','.join(FAULT_KINDS)}")
    return kinds


def _seed(raw: str) -> str:
    if not 0 < len(raw) <= MAX_SEED_CHARS or not raw.isprintable():
        raise argparse.ArgumentTypeError(f"must be 1..{MAX_SEED_CHARS} printable characters")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_contention",
        description="Drive simulated concurrent writers and readers against one store under "
        "seeded interleavings and partial-write faults; name each schedule that loses, "
        "duplicates, reorders or interleaves a record.",
    )
    defaults = Config()
    parser.add_argument("--writers", type=_bounded(1, MAX_WRITERS), default=defaults.writers)
    parser.add_argument("--readers", type=_bounded(0, MAX_READERS), default=defaults.readers)
    parser.add_argument("--records", type=_bounded(1, MAX_RECORDS), default=defaults.records)
    parser.add_argument("--reads", type=_bounded(0, MAX_READS), default=defaults.reads)
    parser.add_argument("--chunk-bytes", type=_bounded(1, MAX_CHUNK_BYTES), default=defaults.chunk_bytes)
    parser.add_argument("--discipline", choices=DISCIPLINES, default=defaults.discipline)
    parser.add_argument("--retry", choices=RETRIES, default=defaults.retry)
    parser.add_argument("--fault-rate", type=_bounded(0, 100), default=defaults.fault_rate)
    parser.add_argument("--max-faults", type=_bounded(0, MAX_FAULTS), default=defaults.max_faults)
    parser.add_argument("--faults", type=_fault_kinds, default=defaults.faults,
                        help="none or a comma list of torn,lost-ack")
    parser.add_argument("--seed", type=_seed, default=defaults.seed)
    parser.add_argument("--schedules", type=_bounded(1, MAX_SCHEDULES), default=defaults.schedules)
    parser.add_argument("--only", type=_bounded(0, MAX_SCHEDULES - 1), help="replay one schedule index")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any schedule loses")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _config_from(args: argparse.Namespace) -> Config:
    return Config(
        writers=args.writers, readers=args.readers, records=args.records, reads=args.reads,
        chunk_bytes=args.chunk_bytes, discipline=args.discipline, retry=args.retry,
        fault_rate=args.fault_rate, max_faults=args.max_faults, faults=args.faults,
        seed=args.seed, schedules=args.schedules,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(_config_from(args), args.only)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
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


def _dst_codec() -> None:
    first, second = encode_record(0, 0), encode_record(1, 2)
    assert parse_store(first + second) == (["w0.0", "w1.2"], [])
    assert parse_store(first + second[:5]) == (["w0.0"], [])
    assert parse_store(second[:5] + first) == ([], [(second[:5] + first[:-1]).decode("ascii")])
    flipped = bytearray(first)
    flipped[1] = ord("7")
    assert parse_store(flipped)[0] == []
    assert _chunk_count(MAX_RECORD_BYTES, 1) == MAX_RECORD_BYTES
    assert _chunk_count(MAX_RECORD_BYTES, MAX_CHUNK_BYTES) == 1
    assert max(len(encode_record(MAX_WRITERS - 1, seq)) for seq in range(MAX_RECORDS)) <= MAX_RECORD_BYTES


def _dst_row(config: Config, row: dict[str, Any]) -> None:
    assert row["kinds"] == [kind for kind in ANOMALY_KINDS if kind in row["kinds"]]
    assert {item["kind"] for item in row["anomalies"]} == set(row["kinds"])
    assert len(row["anomalies"]) == min(row["anomaly_count"], MAX_ANOMALIES)
    assert len(row["faults"]) <= config.max_faults
    assert all(fault["kind"] in config.faults for fault in row["faults"])
    assert config.fault_rate > 0 or not row["faults"]
    assert config.discipline != "framed" or "interleave" not in row["kinds"]
    assert run_schedule(config, row["index"]) == row


def _dst_cases() -> None:
    for overrides, required, forbidden in DST_CASES:
        config = Config(schedules=40, **overrides)
        report = build_report(config)
        assert canon(report) == canon(build_report(config))
        assert report["schedules_run"] == 40 and report["ok"] == (report["losing_count"] == 0)
        assert all(report["schedules_by_kind"][kind] > 0 for kind in required)
        assert all(report["schedules_by_kind"][kind] == 0 for kind in forbidden)
        assert config.fault_rate == 0 or report["faults_injected"] > 0
        for row in report["losing"]:
            _dst_row(config, row)
        if report["losing"]:
            replay = build_report(config, only=report["losing"][0]["index"])
            assert replay["losing"] == report["losing"][:1] and replay["schedules_run"] == 1
    for overrides, index, name, kinds in REGRESSION_SEEDS:
        row = run_schedule(Config(**overrides), index)
        assert row["name"] == name and tuple(row["kinds"]) == kinds, row["name"]


def _dst_cli_errors() -> None:
    for argv in (
        ("--writers", "0"), ("--fault-rate", "101"), ("--faults", "bogus"),
        ("--faults", "torn,torn"), ("--seed", ""), ("--discipline", "raft"),
        ("--schedules", "5", "--only", "7"), ("--chunk-bytes", "x"),
    ):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and "--discipline" in output and "--strict" in output


def _dst_cli(root: Path) -> None:
    _dst_cli_errors()
    target = root / "nested" / "contention.json"
    safe = ("--schedules", "20", "--fault-rate", "60", "--json", "--strict")
    code, output, errors = _capture(lambda: main((*safe, "--out", str(target))))
    report = json.loads(output)
    assert code == 0 and errors == "" and report["ok"] and report["faults_injected"] > 0
    assert output == canon(report) + "\n" == target.read_text(encoding="utf-8")
    lossy = ("--schedules", "20", "--discipline", "locked", "--faults", "torn", "--retry", "none")
    code, output, errors = _capture(lambda: main((*lossy, "--json", "--strict")))
    report = json.loads(output)
    assert code == 1 and errors == "" and not report["ok"] and report["losing_count"] > 0
    code, text, errors = _capture(lambda: main(lossy))
    assert code == 0 and errors == "" and text == format_text(report)
    assert text.count("\nLOSES s") == report["losing_count"]
    first = report["losing"][0]
    only = (*lossy, "--only", str(first["index"]), "--json")
    code, output, errors = _capture(lambda: main(only))
    assert code == 0 and errors == "" and json.loads(output)["losing"] == [first]
    code, output, errors = _capture(lambda: main(("--schedules", "3", "--faults", "none")))
    assert code == 0 and errors == "" and " faults=0 ok=true" in output
    args = build_parser().parse_args(())
    assert _config_from(args) == Config() and args.only is None and args.out is None
    assert not args.strict and not args.json


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_codec()
    _dst_cases()
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
