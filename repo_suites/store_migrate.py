from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from .rt_common import canon, sha256_text

SCHEMA = 1
LATEST = 4
DEFAULT_LIMIT = 10_000
MAX_LIMIT = 100_000
MAX_SCAN = 1_000_000
MAX_RECORD_BYTES = 1 << 20
MARKER_NAME = ".store-migrate.json"
MARKER_KEYS = frozenset(("schema", "target", "chain_sha256", "last", "migrated"))
TMP_SUFFIX = ".migrate-tmp"
STATUSES = ("current", "planned", "migrated", "refused", "changed")
DST_SEEDS = (20261207, 11, 977)
DST_KINDS = ("v1", "v2", "v3", "v4", "bad_run", "bad_tokens", "bad_reward", "future", "zero", "garbage", "array", "no_version")
Record = dict[str, Any]
Built = dict[str, tuple[str, bytes, bytes, str]]


class Step(NamedTuple):
    source: int
    target: int
    name: str
    accepts: Callable[[Record], bool]
    upgrade: Callable[[Record], Record]


def _run_parts(record: Record) -> list[str] | None:
    run = record.get("run")
    if not isinstance(run, str):
        return None
    parts = run.split("/")
    return parts if len(parts) == 3 and all(parts) else None


def _is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _is_reward(value: Any) -> bool:
    return value is None or (type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1)


def _without(record: Record, *keys: str) -> Record:
    return {key: value for key, value in record.items() if key not in keys}


CHAIN = (
    Step(1, 2, "split-run-key",
         lambda record: _run_parts(record) is not None and not ({"task", "mode", "label"} & record.keys()),
         lambda record: {**_without(record, "run"), **dict(zip(("task", "mode", "label"), _run_parts(record) or (), strict=True))}),
    Step(2, 3, "nest-token-counts",
         lambda record: _is_count(record.get("tokens_in")) and _is_count(record.get("tokens_out")) and "tokens" not in record,
         lambda record: {**_without(record, "tokens_in", "tokens_out"), "tokens": {"in": record["tokens_in"], "out": record["tokens_out"]}}),
    Step(3, 4, "reward-status",
         lambda record: "reward" in record and _is_reward(record["reward"]) and "status" not in record,
         lambda record: {**record, "status": "unmeasured" if record["reward"] is None else "measured"}),
)


class FileIo:
    def __init__(self, durable: bool = True) -> None:
        self.durable = durable

    def _before(self, path: Path, data: bytes | None = None) -> None:
        assert path.name

    def _sync_dir(self, path: Path) -> None:
        if not self.durable:
            return
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def write(self, path: Path, data: bytes) -> None:
        self._before(path, data)
        with path.open("xb") as handle:
            handle.write(data)
            handle.flush()
            if self.durable:
                os.fsync(handle.fileno())

    def replace(self, source: Path, target: Path) -> None:
        self._before(target)
        os.replace(source, target)
        self._sync_dir(target.parent)

    def remove(self, path: Path) -> None:
        self._before(path)
        path.unlink()
        self._sync_dir(path.parent)


def _steps_to(target: int) -> tuple[Step, ...]:
    assert 1 <= target <= LATEST
    return tuple(step for step in CHAIN if step.target <= target)


def chain_sha(target: int) -> str:
    return sha256_text(canon([[step.source, step.target, step.name] for step in _steps_to(target)]))


def _walk(record: Any, target: int) -> tuple[Record | None, list[str], str]:
    if not isinstance(record, dict):
        return None, [], "record is not a JSON object"
    version = record.get("schema_version")
    if type(version) is not int:
        return None, [], "record has no integer schema_version"
    if version > target:
        return None, [], f"version {version} is newer than target {target}"
    current, names = record, []
    for _ in range(len(CHAIN) + 1):
        source = current["schema_version"]
        if source == target:
            return current, names, ""
        step = next((step for step in CHAIN if step.source == source), None)
        if step is None:
            return None, [], f"no migration step accepts version {source}"
        if not step.accepts(current):
            return None, [], f"step {step.name} refused version {source}"
        current = {**step.upgrade(current), "schema_version": step.target}
        names.append(step.name)
    raise AssertionError("migration chain did not terminate")


def _encode(value: Any) -> bytes:
    return (canon(value) + "\n").encode("utf-8")


def _decode(data: bytes) -> tuple[Any, str]:
    if len(data) > MAX_RECORD_BYTES:
        return None, f"record exceeds {MAX_RECORD_BYTES} bytes"
    try:
        return json.loads(data), ""
    except (ValueError, RecursionError):
        return None, "record is not valid JSON"


def _read_bounded(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(MAX_RECORD_BYTES + 1)


def _classify(name: str, data: bytes, target: int) -> tuple[dict[str, Any], bytes | None]:
    digest = hashlib.sha256(data).hexdigest()
    entry = {"file": name, "from": None, "status": "refused", "steps": [], "reason": "", "sha256": digest}
    record, reason = _decode(data)
    if isinstance(record, dict) and type(record.get("schema_version")) is int:
        entry["from"] = record["schema_version"]
    upgraded, steps, walk_reason = (None, [], reason) if reason else _walk(record, target)
    if upgraded is None:
        entry["reason"] = walk_reason
        return entry, None
    entry["steps"] = steps
    entry["status"] = "planned" if steps else "current"
    return entry, _encode(upgraded) if steps else None


def _scan(store: Path, limit: int) -> tuple[list[Path], list[Path]]:
    assert 1 <= limit <= MAX_LIMIT
    records, tmps = [], []
    for index, path in enumerate(store.iterdir()):
        if index >= MAX_SCAN:
            raise ValueError(f"store holds more than {MAX_SCAN} entries")
        if path.name.endswith(TMP_SUFFIX):
            tmps.append(path)
        elif path.name.endswith(".json") and not path.name.startswith("."):
            records.append(path)
    if len(records) > limit:
        raise ValueError(f"store holds more than {limit} record files")
    return sorted(records), sorted(tmps)


def _load_marker(store: Path, target: int) -> tuple[str | None, int] | None:
    path = store / MARKER_NAME
    if not path.exists():
        return None
    doc, reason = _decode(_read_bounded(path))
    if reason:
        raise ValueError(f"resume marker: {reason}")
    if not isinstance(doc, dict) or set(doc) != MARKER_KEYS or doc["schema"] != SCHEMA:
        raise ValueError("resume marker has an unknown format")
    if doc["target"] != target or doc["chain_sha256"] != chain_sha(target):
        raise ValueError("resume marker belongs to a different migration chain")
    migrated = doc["migrated"]
    if type(migrated) is not int or not 0 <= migrated <= MAX_LIMIT:
        raise ValueError("resume marker has an invalid migrated count")
    last = doc["last"]
    if last is None:
        return None, migrated
    if not isinstance(last, str) or Path(last).name != last or last.startswith(".") or not last.endswith(".json"):
        raise ValueError("resume marker names an invalid record file")
    path = store / last
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"resume marker names missing record {last}")
    record, _ = _decode(_read_bounded(path))
    version = record.get("schema_version") if isinstance(record, dict) else None
    if type(version) is not int or version != target:
        raise ValueError(f"resume marker names {last} but it is not at version {target}")
    return last, migrated


def _report(store: Path, plan: tuple[int, int, bool], entries: list[dict[str, Any]], marker: tuple[str | None, int] | None, stale_tmp: int) -> dict[str, Any]:
    target, limit, dry_run = plan
    counts = dict.fromkeys(STATUSES, 0)
    for entry in entries:
        counts[entry["status"]] += 1
    chain = [{"from": step.source, "to": step.target, "name": step.name} for step in _steps_to(target)]
    state = "absent" if marker is None else "present" if dry_run else "resumed"
    return {
        "schema": SCHEMA, "store": str(store), "target": target, "limit": limit, "dry_run": dry_run,
        "chain": chain, "chain_sha256": chain_sha(target), "marker": state, "stale_tmp": stale_tmp,
        "resumed_after": None if marker is None else marker[0],
        "records": entries, "totals": {"checked": len(entries), **counts},
    }


def plan_store(store: Path, target: int = LATEST, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    assert isinstance(store, Path) and 1 <= target <= LATEST and 1 <= limit <= MAX_LIMIT
    if not store.is_dir():
        raise ValueError(f"store is not a directory: {store}")
    marker = _load_marker(store, target)
    records, tmps = _scan(store, limit)
    entries: list[dict[str, Any]] = []
    for path in records:
        if path.is_symlink() or not path.is_file():
            entry = {**_classify(path.name, b"", target)[0], "reason": "record path is not a regular file"}
        else:
            entry, _ = _classify(path.name, _read_bounded(path), target)
        entries.append(entry)
    return _report(store, (target, limit, True), entries, marker, len(tmps))


def _write_atomic(io: FileIo, path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + TMP_SUFFIX)
    io.write(tmp, data)
    io.replace(tmp, path)


def _write_marker(store: Path, io: FileIo, target: int, last: str | None, migrated: int) -> None:
    doc = {"schema": SCHEMA, "target": target, "chain_sha256": chain_sha(target), "last": last, "migrated": migrated}
    _write_atomic(io, store / MARKER_NAME, _encode(doc))


def _apply_entry(store: Path, entry: dict[str, Any], target: int, io: FileIo) -> bool:
    path = store / entry["file"]
    if path.is_symlink() or not path.is_file():
        entry.update(status="changed", reason="record removed after planning")
        return False
    data = _read_bounded(path)
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        entry.update(status="changed", reason="record changed after planning")
        return False
    fresh, upgraded = _classify(entry["file"], data, target)
    assert fresh["status"] == "planned" and fresh["steps"] == entry["steps"] and upgraded is not None
    _write_atomic(io, path, upgraded)
    entry["status"] = "migrated"
    return True


def apply_plan(store: Path, plan: Mapping[str, Any], io: FileIo | None = None) -> dict[str, Any]:
    assert plan["schema"] == SCHEMA and plan["dry_run"] and plan["store"] == str(store)
    target, limit = plan["target"], plan["limit"]
    assert plan["chain_sha256"] == chain_sha(target)
    writer = FileIo() if io is None else io
    marker = _load_marker(store, target)
    _, tmps = _scan(store, limit)
    for tmp in tmps:
        writer.remove(tmp)
    entries: list[dict[str, Any]] = [dict(entry, steps=list(entry["steps"])) for entry in plan["records"]]
    pending = [entry for entry in entries if entry["status"] == "planned"]
    last, migrated = (None, 0) if marker is None else marker
    if pending and marker is None:
        _write_marker(store, writer, target, last, migrated)
    for entry in pending:
        if _apply_entry(store, entry, target, writer):
            last, migrated = entry["file"], migrated + 1
            _write_marker(store, writer, target, last, migrated)
    if pending or marker is not None:
        writer.remove(store / MARKER_NAME)
    return _report(store, (target, limit, False), entries, marker, len(tmps))


def migrate_store(store: Path, target: int = LATEST, limit: int = DEFAULT_LIMIT, io: FileIo | None = None) -> dict[str, Any]:
    return apply_plan(store, plan_store(store, target, limit), io)


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    assert low <= high

    def parse(raw: str) -> int:
        value = int(raw)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_migrate",
        description="Upgrade run-store records through the ordered chain of versioned migrations.",
    )
    parser.add_argument("--store", required=True, type=Path, help="directory of *.json run records")
    parser.add_argument("--to", type=_bounded_int(1, LATEST), default=LATEST, help="target schema version")
    parser.add_argument("--limit", type=_bounded_int(1, MAX_LIMIT), default=DEFAULT_LIMIT)
    parser.add_argument("--dry-run", action="store_true", help="print the plan without writing")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any record is refused or changed")
    parser.add_argument("--out", type=Path)
    return parser


def format_text(report: Mapping[str, Any]) -> str:
    totals = report["totals"]
    lines = [
        f"store-migrate to v{report['target']} dry_run={'yes' if report['dry_run'] else 'no'} "
        f"marker={report['marker']} stale_tmp={report['stale_tmp']}",
        " ".join(f"{key}={totals[key]}" for key in ("checked", *STATUSES)),
    ]
    for entry in report["records"]:
        if entry["status"] in ("refused", "changed"):
            lines.append(f"{entry['status']} {entry['file']}: {entry['reason']}")
    return "\n".join(lines)


def _failed(report: Mapping[str, Any]) -> bool:
    return report["totals"]["refused"] + report["totals"]["changed"] > 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = plan_store(args.store, args.to, args.limit)
        if not args.dry_run:
            report = apply_plan(args.store, report)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and _failed(report))


class _Crash(Exception):
    pass


class _FaultIo(FileIo):
    def __init__(self, budget: int, torn: bool) -> None:
        assert budget >= 0
        super().__init__(durable=False)
        self.budget, self.torn, self.used = budget, torn, 0

    def _before(self, path: Path, data: bytes | None = None) -> None:
        self.used += 1
        if self.used <= self.budget:
            return
        if self.torn and data is not None:
            path.write_bytes(data[: len(data) // 2])
        raise _Crash(path.name)


def _dst_versions(rng: random.Random) -> list[Record]:
    task, mode = rng.choice(("api", "queue", "lease")), rng.choice(("team", "solo"))
    label, reward = f"r{rng.randrange(1000)}", rng.choice((None, 0, 1, 0.25))
    tokens = {"in": rng.randrange(10_000), "out": rng.randrange(1000)}
    status = "unmeasured" if reward is None else "measured"
    v4 = {"schema_version": 4, "task": task, "mode": mode, "label": label, "tokens": tokens,
          "reward": reward, "status": status, "seat": rng.choice(("alice", "bob"))}
    v3 = {**_without(v4, "status"), "schema_version": 3}
    v2 = {**_without(v3, "tokens"), "schema_version": 2, "tokens_in": tokens["in"], "tokens_out": tokens["out"]}
    v1 = {**_without(v2, "task", "mode", "label"), "schema_version": 1, "run": f"{task}/{mode}/{label}"}
    return [v1, v2, v3, v4]


def _dst_record(rng: random.Random, kind: str) -> tuple[bytes, bytes, str]:
    v1, v2, v3, v4 = _dst_versions(rng)
    pick = {"v1": v1, "v2": v2, "v3": v3, "v4": v4, "future": {**v4, "schema_version": 9},
            "zero": {**v1, "schema_version": 0}, "no_version": {"run": v1["run"]},
            "bad_run": {**v1, "run": "api/team"}, "bad_tokens": {**v2, "tokens_in": -1},
            "bad_reward": {**v3, "reward": 2}, "array": [1]}
    raw = b"{not json" if kind == "garbage" else json.dumps(pick[kind], indent=2).encode()
    if kind in ("v1", "v2", "v3"):
        return raw, _encode(v4), "migrated"
    return raw, raw, "current" if kind == "v4" else "refused"


def _dst_build(seed: int, kinds_in: Sequence[str] = DST_KINDS, extra: int = 4) -> Built:
    rng = random.Random(seed)
    kinds = [*kinds_in, *(rng.choice(kinds_in) for _ in range(extra))]
    rng.shuffle(kinds)
    built: Built = {}
    for index, kind in enumerate(kinds):
        original, final, status = _dst_record(rng, kind)
        built[f"run-{index:03d}.json"] = (kind, original, final, status)
    return built


def _dst_write(store: Path, built: Built) -> dict[str, bytes]:
    store.mkdir(parents=True, exist_ok=True)
    for name, (_, original, _, _) in built.items():
        (store / name).write_bytes(original)
    return {name: row[1] for name, row in built.items()}


def _dst_tree(store: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(store.iterdir())}


def _dst_invariants(report: Mapping[str, Any]) -> None:
    entries, totals, target = report["records"], report["totals"], report["target"]
    assert [entry["file"] for entry in entries] == sorted(entry["file"] for entry in entries)
    assert totals["checked"] == len(entries) == sum(totals[status] for status in STATUSES)
    assert [row["to"] for row in report["chain"]] == list(range(2, target + 1))
    assert totals["migrated" if report["dry_run"] else "planned"] == 0
    for entry in entries:
        assert entry["status"] in STATUSES and bool(entry["reason"]) == (entry["status"] in ("refused", "changed"))
        if entry["status"] in ("planned", "migrated"):
            expected = [step.name for step in CHAIN if entry["from"] <= step.source < target]
            assert entry["steps"] == expected and expected
        elif entry["status"] == "current":
            assert entry["from"] == target and entry["steps"] == []


def _dst_happy(root: Path) -> None:
    for seed in DST_SEEDS:
        built = _dst_build(seed)
        store = root / f"happy-{seed}"
        originals = _dst_write(store, built)
        assert _dst_build(seed) == built
        plan = plan_store(store)
        _dst_invariants(plan)
        assert _dst_tree(store) == originals and plan["marker"] == "absent"
        assert canon(plan) == canon(plan_store(store))
        expected = {name: row[3] for name, row in built.items()}
        assert {entry["file"]: entry["status"] for entry in plan["records"]} == {
            name: "planned" if status == "migrated" else status for name, status in expected.items()}
        report = apply_plan(store, plan, FileIo(durable=seed == DST_SEEDS[0]))
        _dst_invariants(report)
        assert {entry["file"]: entry["status"] for entry in report["records"]} == expected
        finals = {name: row[2] for name, row in built.items()}
        assert _dst_tree(store) == finals
        again = migrate_store(store, io=FileIo(durable=False))
        assert again["totals"]["migrated"] == 0 and _dst_tree(store) == finals


def _dst_crash(root: Path) -> None:
    built = _dst_build(DST_SEEDS[1], ("v1", "v2", "v3", "v4", "bad_tokens", "garbage"), 0)
    finals = {name: row[2] for name, row in built.items()}
    counter = _FaultIo(budget=1 << 20, torn=False)
    _dst_write(root / "crash-ref", built)
    migrate_store(root / "crash-ref", io=counter)
    assert _dst_tree(root / "crash-ref") == finals and 0 < counter.used <= 1000
    rng = random.Random(DST_SEEDS[1])
    for budget in range(counter.used):
        store = root / f"crash-{budget:03d}"
        _dst_write(store, built)
        try:
            migrate_store(store, io=_FaultIo(budget, torn=rng.random() < 0.5))
            raise AssertionError(f"budget {budget} did not crash")
        except _Crash:
            pass
        tree = _dst_tree(store)
        assert MARKER_NAME not in tree or plan_store(store)["marker"] == "present"
        assert all(tree[name] in (row[1], row[2]) for name, row in built.items())
        assert all(name == MARKER_NAME or name.endswith(TMP_SUFFIX) for name in set(tree) - set(built))
        resumed = migrate_store(store, io=FileIo(durable=False))
        _dst_invariants(resumed)
        assert resumed["marker"] == ("resumed" if MARKER_NAME in tree else "absent")
        assert resumed["stale_tmp"] == sum(name.endswith(TMP_SUFFIX) for name in tree)
        assert _dst_tree(store) == finals


def _dst_marker_faults(root: Path) -> None:
    built = _dst_build(DST_SEEDS[2], ("v1", "v4", "future"), 0)
    first_v1 = next(name for name, row in built.items() if row[0] == "v1")
    good = {"schema": SCHEMA, "target": LATEST, "chain_sha256": chain_sha(LATEST), "last": None, "migrated": 0}
    cases = (
        b"{", _encode({**good, "chain_sha256": chain_sha(2)}), _encode({**good, "target": 3}),
        _encode({**good, "last": first_v1}), _encode({**good, "last": "../x.json"}),
        _encode({**good, "migrated": -1}), _encode({**good, "extra": 1}),
    )
    for index, marker in enumerate(cases):
        store = root / f"marker-{index}"
        originals = _dst_write(store, built)
        (store / MARKER_NAME).write_bytes(marker)
        for call in (lambda store=store: plan_store(store), lambda store=store: migrate_store(store)):
            try:
                call()
            except ValueError:
                continue
            raise AssertionError(f"marker case {index} accepted")
        assert _dst_tree(store) == {**originals, MARKER_NAME: marker}
        code, output, errors = _dst_capture(("--store", str(store)))
        assert code == 2 and output == "" and "resume marker" in errors


def _dst_changed(root: Path) -> None:
    built = _dst_build(DST_SEEDS[0], ("v1", "v2", "bad_run"), 0)
    store = root / "changed"
    _dst_write(store, built)
    plan = plan_store(store)
    planned = [entry["file"] for entry in plan["records"] if entry["status"] == "planned"]
    assert len(planned) >= 2
    mutated = _encode({"schema_version": LATEST, "note": "rewritten"})
    (store / planned[0]).write_bytes(mutated)
    (store / planned[1]).unlink()
    report = apply_plan(store, plan, FileIo(durable=False))
    _dst_invariants(report)
    by_file = {entry["file"]: entry for entry in report["records"]}
    assert by_file[planned[0]]["status"] == by_file[planned[1]]["status"] == "changed"
    assert "changed after planning" in by_file[planned[0]]["reason"]
    assert "removed after planning" in by_file[planned[1]]["reason"]
    assert (store / planned[0]).read_bytes() == mutated and not (store / planned[1]).exists()
    assert _failed(report) and MARKER_NAME not in _dst_tree(store)


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path) -> None:
    built = _dst_build(DST_SEEDS[2])
    store = root / "cli-store"
    originals = _dst_write(store, built)
    code, output, errors = _dst_capture(("--help",))
    assert code == 0 and "--dry-run" in output and "--strict" in output and errors == ""
    bad = (
        (), ("--store", str(root / "missing")), ("--store", str(store), "--to", "0"),
        ("--store", str(store), "--to", str(LATEST + 1)), ("--store", str(store), "--to", "x"),
        ("--store", str(store), "--limit", "0"), ("--store", str(store), "--limit", "1"),
    )
    for argv in bad:
        code, output, errors = _dst_capture(argv)
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = _dst_capture(("--store", str(store), "--dry-run", "--json"))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    assert json.loads(output)["dry_run"] and _dst_tree(store) == originals
    code, output, _ = _dst_capture(("--store", str(store), "--dry-run", "--strict"))
    assert code == 1 and "refused" in output and _dst_tree(store) == originals
    target = root / "nested" / "migrate.json"
    code, output, errors = _dst_capture(("--store", str(store), "--json", "--out", str(target)))
    assert code == 0 and output == "" and errors == ""
    written = target.read_text(encoding="utf-8")
    assert written == canon(json.loads(written)) + "\n" and not json.loads(written)["dry_run"]
    assert _dst_tree(store) == {name: row[2] for name, row in built.items()}
    clean = root / "cli-clean"
    _dst_write(clean, {name: row for name, row in built.items() if row[3] != "refused"})
    code, output, _ = _dst_capture(("--store", str(clean), "--strict", "--to", "2"))
    assert code == 1 and "newer than target 2" in output
    code, output, _ = _dst_capture(("--store", str(clean), "--strict"))
    assert code == 0 and "migrated=" in output and "refused=0" in output
    assert _dst_tree(clean) == {name: row[2] for name, row in built.items() if row[3] != "refused"}


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert [step.source for step in CHAIN] == list(range(1, LATEST)) and len({step.name for step in CHAIN}) == len(CHAIN)
    assert len({chain_sha(target) for target in range(1, LATEST + 1)}) == LATEST
    _dst_happy(root)
    _dst_crash(root)
    _dst_marker_faults(root)
    _dst_changed(root)
    _dst_cli(root)
    args = build_parser().parse_args(("--store", str(root)))
    assert args.to == LATEST and args.limit == DEFAULT_LIMIT
    assert not args.dry_run and not args.strict and not args.json and args.out is None


if __name__ == "__main__":
    raise SystemExit(main())
