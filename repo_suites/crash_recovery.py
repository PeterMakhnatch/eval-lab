from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sqlite3
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from . import rt_common, store, store_fsck
from .rt_common import canon, sha256_text

SCHEMA = 1
FAULTS = ("none", "cursor-first", "lost-journal")
PHASES = ("sql", "committed", "cursor")
REASONS = ("corrupt", "torn", "cursor", "diverged", "unhealthy", "resume_error")
CLOCK_BASE = 1_700_000_000.0
MAX_SEED = (1 << 31) - 1
MAX_RUNS = 16
MAX_STEPS = 100_000
MAX_STRIDE = 1_000_000
MAX_CACHE_PAGES = 1_000_000
MAX_FAILURES = 32
DEFAULT_SEED = 7
DEFAULT_RUNS = 3
DEFAULT_STRIDE = 64
DEFAULT_MAX_STEPS = 4096
DEFAULT_CACHE_PAGES = 8
EMPTY_STORE = "empty"
_KILL_MODEL_PRAGMAS = ("PRAGMA synchronous=OFF",)
_DUMP = (
    ("meta", "SELECT key, value FROM meta ORDER BY key"),
    ("runs", "SELECT rowid, * FROM runs ORDER BY rowid"),
    ("seats", "SELECT * FROM seats ORDER BY run_key, seat"),
    ("prefixes", "SELECT digest, text, bytes FROM prefixes ORDER BY digest"),
    ("records", """
        SELECT r.run_key, r.at, r.kind, r.source, r.seat, r.prefix_digest, r.suffix_text, r.is_error,
            r.phase, f.run_key, f.label, f.at, f.kind, f.seat, f.content
        FROM records r LEFT JOIN records_fts f ON f.rowid = r.rowid ORDER BY r.run_key, r.at
    """),
    ("records_fts", "SELECT COUNT(*) FROM records_fts"),
    ("events", "SELECT * FROM events ORDER BY run_key, seq"),
    ("audits", "SELECT * FROM audits ORDER BY run_key, judge"),
)


@dataclass(frozen=True)
class Config:
    seed: int = DEFAULT_SEED
    runs: int = DEFAULT_RUNS
    stride: int = DEFAULT_STRIDE
    max_steps: int = DEFAULT_MAX_STEPS
    cache_pages: int = DEFAULT_CACHE_PAGES
    fault: str = "none"

    def __post_init__(self) -> None:
        assert 0 <= self.seed <= MAX_SEED and 1 <= self.runs <= MAX_RUNS
        assert 1 <= self.stride <= MAX_STRIDE and 1 <= self.max_steps <= MAX_STEPS
        assert 1 <= self.cache_pages <= MAX_CACHE_PAGES and self.fault in FAULTS


@dataclass(frozen=True)
class Image:
    step: int
    phase: str
    item: int
    db: bytes
    journal: bytes | None
    cursor: bytes | None


def _bounded(low: int, high: int) -> Callable[[str], int]:
    assert low <= high

    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.crash_recovery",
        description="Kill the store ingest runner at every step of a seeded workload and check that resume converges.",
    )
    parser.add_argument("--seed", type=_bounded(0, MAX_SEED), default=DEFAULT_SEED)
    parser.add_argument("--runs", type=_bounded(1, MAX_RUNS), default=DEFAULT_RUNS, help="native runs in the workload")
    parser.add_argument("--stride", type=_bounded(1, MAX_STRIDE), default=DEFAULT_STRIDE,
                        help="SQLite VM instructions between crash points")
    parser.add_argument("--max-steps", type=_bounded(1, MAX_STEPS), default=DEFAULT_MAX_STEPS,
                        help="fail when the workload has more crash points")
    parser.add_argument("--cache-pages", type=_bounded(1, MAX_CACHE_PAGES), default=DEFAULT_CACHE_PAGES,
                        help="SQLite page cache; small values spill dirty pages before commit")
    parser.add_argument("--fault", choices=FAULTS, default="none", help="inject a runner or storage fault")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every crash point converges")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _write_run(path: Path, rng: random.Random, prefix: str) -> None:
    path.mkdir(parents=True)
    prev = rt_common.GENESIS
    lines = []
    kinds = ("world_started", *("task_done",) * rng.randint(1, 3), "world_closed")
    for seq, kind in enumerate(kinds, start=1):
        seat = "solo" if kind == "task_done" else None
        data = {"task": "crash", "mode": "solo", "seats": ["solo"], "nonce": rng.randrange(1 << 20)}
        row = rt_common.make_row(prev, seq, 10.0 + seq, kind, seat, data)
        prev = row["entry_hash"]
        lines.append(canon(row))
    (path / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    logs = [
        {"type": "message_end", "message": {"role": "assistant", "content": f"{prefix} step {rng.randrange(1 << 16)}"}}
        for _ in range(rng.randint(1, 4))
    ]
    (path / "solo.stdout.log").write_text("\n".join(map(canon, logs)) + "\n", encoding="utf-8")


def build_workload(root: Path, seed: int, runs: int) -> tuple[Path, ...]:
    assert isinstance(root, Path) and 1 <= runs <= MAX_RUNS
    rng = random.Random(seed)
    prefix = "Shared system prompt é " * 12 + str(seed)
    dirs = tuple(root / f"run-{index:02d}" for index in range(runs))
    for path in dirs:
        _write_run(path, rng, prefix)
    return (*dirs, dirs[0])


def read_cursor(data: bytes | None, limit: int) -> int:
    if data is None:
        return 0
    value = json.loads(data)
    if not isinstance(value, dict) or type(value.get("next")) is not int or not 0 <= value["next"] <= limit:
        raise ValueError("malformed runner cursor")
    return value["next"]


def _write_cursor(path: Path, value: int) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(canon({"next": value}) + "\n", encoding="utf-8")
    os.replace(temporary, path)


class _SimTime:
    def __init__(self) -> None:
        self.now = CLOCK_BASE

    def time(self) -> float:
        return self.now


@dataclass
class _Runner:
    db: Path
    cursor: Path
    items: tuple[Path, ...]
    fault: str
    clock: _SimTime
    hook: Callable[[str, int], None]
    item: int = 0


def _no_hook(phase: str, item: int) -> None:
    assert phase in PHASES and item >= 0


@contextmanager
def _patched_store(config: Config, clock: _SimTime, tick: Callable[[], int] | None) -> Iterator[None]:
    real = sqlite3.connect

    def connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real(database, *args, **kwargs)
        for pragma in (*_KILL_MODEL_PRAGMAS, f"PRAGMA cache_size={config.cache_pages}"):
            conn.execute(pragma)
        if tick is not None:
            conn.set_progress_handler(tick, config.stride)
        return conn

    with patch.object(store, "sqlite3", SimpleNamespace(connect=connect)), patch.object(store, "time", clock):
        yield


def _run(runner: _Runner, start: int) -> None:
    assert 0 <= start <= len(runner.items)
    for index in range(start, len(runner.items)):
        runner.item = index
        if runner.fault == "cursor-first":
            _write_cursor(runner.cursor, index + 1)
            runner.hook("cursor", index)
        runner.clock.now = CLOCK_BASE + index
        store.ingest_path(runner.db, runner.items[index])
        runner.hook("committed", index)
        if runner.fault != "cursor-first":
            _write_cursor(runner.cursor, index + 1)
            runner.hook("cursor", index)
    assert read_cursor(runner.cursor.read_bytes(), len(runner.items)) == len(runner.items)


def logical_digest(db: Path, anchor: Path) -> str | None:
    assert anchor.is_absolute()
    if not db.exists():
        return EMPTY_STORE
    try:
        with closing(sqlite3.connect(db)) as conn:
            if conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone() == (0,):
                return EMPTY_STORE
            parts = [[name, [list(row) for row in conn.execute(sql)]] for name, sql in _DUMP]
    except sqlite3.DatabaseError:
        return None
    return sha256_text(canon(parts).replace(str(anchor), "<root>"))


def _baseline(folder: Path, items: tuple[Path, ...], config: Config) -> tuple[list[str], bool]:
    folder.mkdir(parents=True)
    db = folder / "store.db"
    states = [EMPTY_STORE]

    def record(phase: str, item: int) -> None:
        if phase == "committed":
            digest = logical_digest(db, items[0].parent.parent)
            assert digest is not None and len(states) == item + 1
            states.append(digest)

    clock = _SimTime()
    with _patched_store(config, clock, None):
        _run(_Runner(db, folder / "cursor.json", items, config.fault, clock, record), 0)
    assert len(states) == len(items) + 1 and len(set(states)) == len(states)
    return states, store_fsck.check_store(db)["healthy"]


class _Capture:
    def __init__(self, db: Path, cursor: Path, max_steps: int) -> None:
        self.db, self.cursor, self.max_steps = db, cursor, max_steps
        self.steps = 0
        self.exhausted = False
        self.fd: int | None = None
        self.phases = dict.fromkeys(PHASES, 0)
        self.images: dict[str, Image] = {}

    def _read_db(self) -> bytes:
        if self.fd is None:
            if not self.db.exists():
                return b""
            self.fd = os.open(self.db, os.O_RDONLY)
        size = os.fstat(self.fd).st_size
        data = os.pread(self.fd, size, 0)
        assert len(data) == size
        return data

    def snap(self, phase: str, item: int) -> bool:
        assert phase in PHASES and item >= 0
        if self.steps >= self.max_steps:
            self.exhausted = True
            return False
        self.steps += 1
        self.phases[phase] += 1
        journal = Path(f"{self.db}-journal")
        image = Image(
            self.steps, phase, item, self._read_db(),
            journal.read_bytes() if journal.exists() else None,
            self.cursor.read_bytes() if self.cursor.exists() else None,
        )
        digest = hashlib.sha256(canon([phase, item]).encode())
        for part in (image.db, image.journal, image.cursor):
            digest.update(b"-" if part is None else len(part).to_bytes(8, "big") + part)
        self.images.setdefault(digest.hexdigest(), image)
        return True

    def boundary(self, phase: str, item: int) -> None:
        if not self.snap(phase, item):
            raise ValueError(f"crash points exceed --max-steps {self.max_steps}; raise --stride")

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _capture(folder: Path, items: tuple[Path, ...], config: Config) -> tuple[_Capture, str | None]:
    folder.mkdir(parents=True)
    db = folder / "store.db"
    capture = _Capture(db, folder / "cursor.json", config.max_steps)
    clock = _SimTime()
    runner = _Runner(db, capture.cursor, items, config.fault, clock, capture.boundary)
    try:
        with _patched_store(config, clock, lambda: 0 if capture.snap("sql", runner.item) else 1):
            _run(runner, 0)
    except sqlite3.OperationalError:
        if not capture.exhausted:
            raise
        raise ValueError(f"crash points exceed --max-steps {config.max_steps}; raise --stride") from None
    finally:
        capture.close()
    return capture, logical_digest(db, items[0].parent.parent)


def _materialize(image: Image, folder: Path, drop_journal: bool) -> tuple[Path, Path]:
    folder.mkdir(parents=True)
    db, cursor = folder / "store.db", folder / "cursor.json"
    db.write_bytes(image.db)
    if image.journal is not None and not drop_journal:
        Path(f"{db}-journal").write_bytes(image.journal)
    if image.cursor is not None:
        cursor.write_bytes(image.cursor)
    return db, cursor


def _resume(db: Path, cursor: Path, items: tuple[Path, ...], config: Config) -> tuple[str | None, bool]:
    start = read_cursor(cursor.read_bytes() if cursor.exists() else None, len(items))
    clock = _SimTime()
    with _patched_store(config, clock, None):
        _run(_Runner(db, cursor, items, config.fault, clock, _no_hook), start)
    return logical_digest(db, items[0].parent.parent), store_fsck.check_store(db)["healthy"]


@dataclass
class _Verdicts:
    states: list[str]
    items: tuple[Path, ...]
    config: Config
    memo: dict[str, tuple[str | None, bool] | None]
    pre: int = 0
    post: int = 0


def _verify(image: Image, folder: Path, verdicts: _Verdicts) -> str | None:
    states = verdicts.states
    db, cursor = _materialize(image, folder, verdicts.config.fault == "lost-journal")
    recovered = logical_digest(db, verdicts.items[0].parent.parent)
    if recovered is None:
        return "corrupt"
    if recovered not in (states[image.item], states[image.item + 1]):
        return "torn"
    verdicts.pre += recovered == states[image.item]
    verdicts.post += recovered == states[image.item + 1]
    position = read_cursor(cursor.read_bytes() if cursor.exists() else None, len(verdicts.items))
    if position not in (image.item, image.item + 1):
        return "cursor"
    key = hashlib.sha256(db.read_bytes()).hexdigest() + f":{position}"
    if key not in verdicts.memo:
        try:
            verdicts.memo[key] = _resume(db, cursor, verdicts.items, verdicts.config)
        except (sqlite3.Error, ValueError):
            verdicts.memo[key] = None
    outcome = verdicts.memo[key]
    if outcome is None:
        return "resume_error"
    if outcome[0] != states[-1]:
        return "diverged"
    return None if outcome[1] else "unhealthy"


def explore(config: Config, root: Path) -> dict[str, Any]:
    assert isinstance(root, Path) and root.is_dir()
    root = root.resolve()
    items = build_workload(root / "workload", config.seed, config.runs)
    states, healthy = _baseline(root / "baseline", items, config)
    capture, captured = _capture(root / "capture", items, config)
    assert captured == states[-1], "instrumentation changed the store"
    verdicts = _Verdicts(states, items, config, {})
    totals = dict.fromkeys(REASONS, 0)
    failures = []
    for index, image in enumerate(sorted(capture.images.values(), key=lambda row: row.step)):
        reason = _verify(image, root / "images" / f"{index:05d}", verdicts)
        if reason is not None:
            totals[reason] += 1
            if len(failures) < MAX_FAILURES:
                failures.append({"step": image.step, "phase": image.phase, "item": image.item, "reason": reason})
    failed = sum(totals.values())
    assert verdicts.pre + verdicts.post + totals["torn"] + totals["corrupt"] == len(capture.images)
    return {
        "schema": SCHEMA, "seed": config.seed, "runs": config.runs, "items": len(items),
        "stride": config.stride, "cache_pages": config.cache_pages, "fault": config.fault,
        "steps": capture.steps, "phases": capture.phases, "images": len(capture.images),
        "recovered_pre": verdicts.pre, "recovered_post": verdicts.post, "resumes": len(verdicts.memo),
        "baseline_healthy": healthy, "final_digest": states[-1], **totals, "failures_total": failed,
        "failures": failures, "ok": healthy and failed == 0 and capture.steps > 0,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"ok={report['ok']} seed={report['seed']} runs={report['runs']} fault={report['fault']} "
        f"steps={report['steps']} images={report['images']} resumes={report['resumes']}",
        f"recovered_pre={report['recovered_pre']} recovered_post={report['recovered_post']} "
        f"baseline_healthy={report['baseline_healthy']} final_digest={report['final_digest']}",
        " ".join(f"{reason}={report[reason]}" for reason in REASONS),
    ]
    lines.extend(
        f"step={row['step']} phase={row['phase']} item={row['item']} reason={row['reason']}"
        for row in report["failures"]
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = Config(args.seed, args.runs, args.stride, args.max_steps, args.cache_pages, args.fault)
    try:
        with tempfile.TemporaryDirectory(prefix="repo-suites-crash-") as raw:
            report = explore(config, Path(raw))
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _capture_main(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _scratch(root: Path, name: str) -> Path:
    path = root / name
    path.mkdir(parents=True)
    return path


def _dst_clean(root: Path) -> None:
    config = Config(runs=2, stride=96)
    report = explore(config, _scratch(root, "clean-a"))
    assert report["ok"] and report["failures_total"] == 0 and report["baseline_healthy"], report
    assert report["steps"] == sum(report["phases"].values()) >= report["images"] > 0
    assert report["phases"]["committed"] == report["phases"]["cursor"] == report["items"]
    assert report["recovered_pre"] > 0 and report["recovered_post"] > 0
    assert report["resumes"] >= report["items"] + 1
    assert canon(report) == canon(explore(config, _scratch(root, "clean-b")))
    other = explore(replace(config, seed=29, runs=1, stride=257), _scratch(root, "clean-c"))
    assert other["ok"] and other["final_digest"] != report["final_digest"], other


def _dst_faults(root: Path) -> None:
    config = Config(runs=2, stride=96)
    skipped = explore(replace(config, fault="cursor-first"), _scratch(root, "cursor-first"))
    assert not skipped["ok"] and skipped["diverged"] > 0, skipped
    assert skipped["torn"] == skipped["corrupt"] == skipped["resume_error"] == 0
    assert all(row["reason"] == "diverged" for row in skipped["failures"])
    lost = explore(replace(config, fault="lost-journal"), _scratch(root, "lost-journal"))
    assert not lost["ok"] and lost["torn"] + lost["corrupt"] > 0, lost
    assert lost["baseline_healthy"] and lost["final_digest"] == skipped["final_digest"]
    try:
        explore(replace(config, max_steps=3), _scratch(root, "budget"))
    except ValueError as exc:
        assert "--max-steps 3" in str(exc)
    else:
        raise AssertionError("step budget must fail closed")


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture_main(["--help"])
    assert code == 0 and "--fault" in output and "--strict" in output and errors == ""
    base = ["--runs", "1", "--stride", "128"]
    target = root / "nested" / "crash.json"
    assert _capture_main([*base, "--json", "--strict", "--out", str(target)]) == (0, "", "")
    text = target.read_text(encoding="utf-8")
    report = json.loads(text)
    assert report["ok"] and text == canon(report) + "\n"
    faulty = [*base, "--fault", "cursor-first"]
    code, output, errors = _capture_main([*faulty, "--json", "--strict"])
    assert code == 1 and errors == "" and not json.loads(output)["ok"]
    code, output, errors = _capture_main(faulty)
    assert code == 0 and errors == "" and output.startswith("ok=False ") and "reason=diverged" in output
    for invalid in (["--runs", "0"], ["--runs", "17"], ["--stride", "x"], ["--fault", "bogus"],
                    [*base, "--max-steps", "1"], ["--seed", "-1"]):
        code, output, errors = _capture_main(invalid)
        assert code == 2 and output == "" and "error:" in errors and "Traceback" not in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="crash-recovery-dst-", dir=root) as raw:
        scratch = Path(raw)
        _dst_clean(scratch)
        _dst_faults(scratch)
        _dst_cli(scratch)
    defaults = build_parser().parse_args([])
    assert Config(defaults.seed, defaults.runs, defaults.stride, defaults.max_steps,
                  defaults.cache_pages, defaults.fault) == Config()
    assert not defaults.strict and not defaults.json and defaults.out is None


if __name__ == "__main__":
    raise SystemExit(main())
