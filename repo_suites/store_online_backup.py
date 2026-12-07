from __future__ import annotations

import argparse
import errno
import hashlib
import json
import math
import os
import random
import sqlite3
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA = 1
DEFAULT_PAGES_PER_STEP = 256
DEFAULT_MAX_STEPS = 100_000
DEFAULT_MAX_ERRORS = 16
DEFAULT_SLEEP_SECONDS = 0.05
MAX_PAGES_PER_STEP = 1_000_000
MAX_STEPS = 10_000_000
MAX_ERRORS = 100
HASH_CHUNK = 1 << 20
MAGIC = b"SQLite format 3\x00"
SIDECARS = ("-wal", "-shm", "-journal")
DST_SEEDS = (3, 17, 2026, 90210)
TEXT_KEYS = (
    "ok", "published", "stage", "source", "dest", "steps", "restarts", "pages", "page_size",
    "bytes", "sha256", "tables", "schema_version", "elapsed_ms",
)


class BackupAborted(Exception):
    pass


def _no_step_fault(step: int) -> None:
    assert step > 0


def _no_verify_fault(path: Path) -> None:
    assert path.is_file()


@dataclass(frozen=True)
class Options:
    pages_per_step: int = DEFAULT_PAGES_PER_STEP
    max_steps: int = DEFAULT_MAX_STEPS
    max_errors: int = DEFAULT_MAX_ERRORS
    overwrite: bool = False
    sleep_seconds: float = DEFAULT_SLEEP_SECONDS


@dataclass(frozen=True)
class Hooks:
    on_step: Callable[[int], None] = _no_step_fault
    before_verify: Callable[[Path], None] = _no_verify_fault
    publish: Callable[[Path, Path], None] = os.replace
    clock: Callable[[], float] = time.monotonic


DEFAULT_OPTIONS = Options()
DEFAULT_HOOKS = Hooks()


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    assert 0 < low <= high

    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_online_backup",
        description="Back up a live warehouse with the SQLite backup API and publish the "
        "standalone copy only after it passes an integrity check.",
    )
    parser.add_argument("--db", required=True, type=Path, help="live warehouse database")
    parser.add_argument("--dest", required=True, type=Path, help="published backup path")
    parser.add_argument("--pages-per-step", type=_bounded_int(1, MAX_PAGES_PER_STEP),
                        default=DEFAULT_PAGES_PER_STEP)
    parser.add_argument("--max-steps", type=_bounded_int(1, MAX_STEPS), default=DEFAULT_MAX_STEPS)
    parser.add_argument("--max-errors", type=_bounded_int(1, MAX_ERRORS), default=DEFAULT_MAX_ERRORS)
    parser.add_argument("--overwrite", action="store_true", help="replace an existing backup")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the copy is published")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _check_options(options: Options) -> None:
    assert 1 <= options.pages_per_step <= MAX_PAGES_PER_STEP
    assert 1 <= options.max_steps <= MAX_STEPS
    assert 1 <= options.max_errors <= MAX_ERRORS
    assert math.isfinite(options.sleep_seconds) and options.sleep_seconds >= 0


def _with_sidecars(path: Path) -> tuple[Path, ...]:
    return tuple(Path(f"{path}{suffix}") for suffix in ("", *SIDECARS))


def _validate(source: Path, dest: Path, overwrite: bool) -> None:
    if not source.is_file():
        raise ValueError(f"source database not found: {source}")
    target = dest.resolve()
    if target in _with_sidecars(source.resolve()):
        raise ValueError("destination must differ from the source database and its sidecars")
    if target.is_dir():
        raise ValueError(f"destination is a directory: {dest}")
    if target.exists() and not overwrite:
        raise ValueError(f"destination exists: {dest}; pass --overwrite to replace it")
    stale = [path for path in _with_sidecars(target)[1:] if path.exists()]
    if stale:
        raise ValueError(f"destination has a stale sidecar {stale[0]}; refusing to publish under it")


def _empty_report(source: Path, dest: Path) -> dict[str, Any]:
    return {
        "schema": SCHEMA, "source": str(source), "dest": str(dest), "ok": False,
        "published": False, "stage": "copy", "error": "", "problems": [], "steps": 0,
        "restarts": 0, "pages": 0, "page_size": 0, "bytes": 0, "sha256": "", "tables": 0,
        "schema_version": "", "elapsed_ms": 0.0,
    }


def _open_source(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _copy(source: Path, partial: Path, options: Options, hooks: Hooks,
          report: dict[str, Any]) -> None:
    last = [-1]

    def progress(status: int, remaining: int, total: int) -> None:
        assert remaining >= 0 and total >= 0
        report["steps"] += 1
        if 0 <= last[0] < remaining:
            report["restarts"] += 1
        last[0] = remaining
        report["pages"] = total
        if remaining > 0 and report["steps"] >= options.max_steps:
            raise BackupAborted(
                f"step budget of {options.max_steps} exhausted with {remaining} of {total} pages left"
            )
        hooks.on_step(report["steps"])

    with closing(_open_source(source)) as src, closing(sqlite3.connect(partial)) as dst:
        src.backup(dst, pages=options.pages_per_step, progress=progress,
                   sleep=options.sleep_seconds)
        mode = dst.execute("PRAGMA journal_mode=DELETE").fetchone()
    if mode is None or mode[0] != "delete":
        raise BackupAborted("copy cannot leave WAL mode")
    assert last[0] == 0 and report["steps"] <= options.max_steps


def _fsync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sha256(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = path.stat().st_size
    total = 0
    with path.open("rb") as handle:
        for _ in range(size // HASH_CHUNK + 2):
            chunk = handle.read(HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    assert total == size
    return digest.hexdigest(), total


def _header_problems(path: Path) -> list[str]:
    with path.open("rb") as handle:
        head = handle.read(100)
    if len(head) < 100 or head[:16] != MAGIC:
        return ["header: not a SQLite 3 database"]
    if head[18] != 1 or head[19] != 1:
        return ["header: copy still requires a WAL sidecar"]
    return []


def _sqlite_facts(path: Path, max_errors: int) -> dict[str, Any]:
    assert 1 <= max_errors <= MAX_ERRORS
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        rows = conn.execute(f"PRAGMA integrity_check({max_errors})").fetchall()
        problems = [f"integrity: {row[0]}" for row in rows if row[0] != "ok"]
        violations = conn.execute("PRAGMA foreign_key_check").fetchmany(max_errors)
        problems.extend(f"foreign_key: {row[0]} rowid {row[1]}" for row in violations)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        tables = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='table'").fetchone()[0]
        has_meta = conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='meta'"
        ).fetchone()
        row = None if has_meta is None else conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
    size = path.stat().st_size
    version = "" if row is None else str(row[0])
    if mode != "delete":
        problems.append(f"journal: mode {mode} is not standalone")
    if pages * page_size != size:
        problems.append(f"size: {size} bytes != {pages} pages x {page_size} bytes")
    if version != str(store.SCHEMA_VERSION):
        problems.append(f"warehouse: schema_version {version or 'missing'} != {store.SCHEMA_VERSION}")
    return {"problems": problems[:max_errors], "pages": pages, "page_size": page_size,
            "tables": tables, "schema_version": version}


def _verify(path: Path, max_errors: int) -> dict[str, Any]:
    try:
        problems = _header_problems(path)
        if problems:
            return {"problems": problems}
        facts = _sqlite_facts(path, max_errors)
        if not facts["problems"]:
            facts["sha256"], facts["bytes"] = _sha256(path)
    except (sqlite3.Error, OSError) as exc:
        return {"problems": [f"sqlite: {type(exc).__name__}: {exc}"]}
    return facts


def _failure(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _attempt(source: Path, partial: Path, dest: Path, options: Options, hooks: Hooks,
             report: dict[str, Any]) -> None:
    try:
        _copy(source, partial, options, hooks, report)
        _fsync(partial)
    except (sqlite3.Error, OSError, BackupAborted) as exc:
        report["error"] = _failure(exc)
        return
    report["stage"] = "verify"
    hooks.before_verify(partial)
    report.update(_verify(partial, options.max_errors))
    if report["problems"]:
        return
    report["stage"] = "publish"
    try:
        hooks.publish(partial, dest)
    except OSError as exc:
        report["error"] = _failure(exc)
        return
    report["published"] = True
    report["stage"] = "sync"
    try:
        _fsync(dest.parent)
    except OSError as exc:
        report["error"] = _failure(exc)
        return
    report["stage"] = "done"
    report["ok"] = True


def backup_warehouse(source: Path, dest: Path, options: Options = DEFAULT_OPTIONS,
                     hooks: Hooks = DEFAULT_HOOKS) -> dict[str, Any]:
    assert isinstance(source, Path) and isinstance(dest, Path)
    _check_options(options)
    _validate(source, dest, options.overwrite)
    dest.parent.mkdir(parents=True, exist_ok=True)
    report = _empty_report(source, dest)
    started = hooks.clock()
    descriptor, raw = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".partial", dir=dest.parent)
    os.close(descriptor)
    partial = Path(raw)
    try:
        _attempt(source, partial, dest, options, hooks, report)
    finally:
        for path in _with_sidecars(partial):
            path.unlink(missing_ok=True)
    elapsed = (hooks.clock() - started) * 1000.0
    assert math.isfinite(elapsed) and elapsed >= 0
    report["elapsed_ms"] = round(elapsed, 3)
    assert report["ok"] == (report["stage"] == "done")
    assert report["published"] or not report["ok"]
    assert report["ok"] or report["error"] or report["problems"]
    return report


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"{key}={report[key]}" for key in TEXT_KEYS]
    if report["error"]:
        lines.append(f"error={report['error']}")
    lines.extend(f"problem={problem}" for problem in report["problems"])
    return "\n".join(lines)


def _protect_out(args: argparse.Namespace) -> None:
    if args.out is None:
        return
    target = args.out.resolve()
    if target in (*_with_sidecars(args.db.resolve()), *_with_sidecars(args.dest.resolve())):
        raise ValueError("--out cannot overwrite the source, the destination, or their sidecars")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    options = Options(args.pages_per_step, args.max_steps, args.max_errors, args.overwrite)
    try:
        _protect_out(args)
        report = backup_warehouse(args.db, args.dest, options)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_hooks(**faults: Any) -> Hooks:
    ticks = iter((5.0, 5.25))
    return replace(Hooks(clock=lambda: next(ticks)), **faults)


def _dst_warehouse(path: Path, rng: random.Random) -> None:
    runs = rng.randint(30, 60)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        with conn:
            store._init_db(conn)
            conn.executemany(
                "INSERT INTO runs(run_key,label,task,mode,reward,tokens_in) VALUES (?,?,?,?,?,?)",
                [(f"run-{i}", f"label-{i % 5}", f"task-{rng.randrange(8)}",
                  rng.choice(("team", "solo")), rng.random(), rng.randrange(10**6))
                 for i in range(runs)],
            )
            conn.executemany(
                "INSERT INTO events(run_key,seq,ts,kind,detail_json) VALUES (?,?,?,?,?)",
                [(f"run-{i % runs}", i, float(i), "push", "x" * rng.randrange(50, 400))
                 for i in range(runs * 4)],
            )


def _dst_write(writer: sqlite3.Connection) -> None:
    with writer:
        writer.execute(
            "INSERT INTO events(run_key,seq,ts,kind) "
            "SELECT 'late', COALESCE(MAX(seq), 0) + 1, 0, 'push' FROM events WHERE run_key='late'"
        )


def _dst_digest(path: Path) -> str:
    with closing(sqlite3.connect(path)) as conn:
        rows = [conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in ("meta", "runs", "events")]
    return hashlib.sha256(repr(rows).encode("utf-8")).hexdigest()


def _dst_clean_dir(directory: Path, dest: Path) -> None:
    assert not [path for path in directory.iterdir() if ".partial" in path.name]
    assert not any(path.exists() for path in _with_sidecars(dest)[1:])


def _dst_clean(source: Path, dest: Path, pages: int) -> dict[str, Any]:
    report = backup_warehouse(source, dest, Options(pages_per_step=pages), _dst_hooks())
    assert report["ok"] and report["published"] and report["stage"] == "done"
    assert not report["problems"] and not report["error"] and report["restarts"] == 0
    assert report["steps"] == math.ceil(report["pages"] / pages) and report["elapsed_ms"] == 250.0
    assert (report["sha256"], report["bytes"]) == _sha256(dest)
    assert report["schema_version"] == str(store.SCHEMA_VERSION) and report["tables"] > 0
    assert dest.read_bytes()[18:20] == b"\x01\x01"
    assert _dst_digest(dest) == _dst_digest(source)
    _dst_clean_dir(dest.parent, dest)
    twin = dest.with_name("twin.db")
    again = backup_warehouse(source, twin, Options(pages_per_step=pages), _dst_hooks())
    assert {**again, "dest": report["dest"]} == report
    twin.unlink()
    return report


def _dst_concurrent(source: Path, dest: Path, rng: random.Random) -> None:
    write_at = rng.randint(2, 4)
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA synchronous=OFF")

        def on_step(step: int) -> None:
            if step == write_at:
                _dst_write(writer)

        options = Options(pages_per_step=1, overwrite=True)
        report = backup_warehouse(source, dest, options, _dst_hooks(on_step=on_step))
    assert report["ok"] and report["restarts"] == 1 and report["steps"] > report["pages"]
    assert _dst_digest(dest) == _dst_digest(source)
    _dst_clean_dir(dest.parent, dest)


def _dst_storm(source: Path, dest: Path, rng: random.Random) -> None:
    before = dest.read_bytes()
    budget = rng.randint(8, 16)
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA synchronous=OFF")
        options = Options(pages_per_step=1, max_steps=budget, overwrite=True)
        hooks = _dst_hooks(on_step=lambda step: _dst_write(writer))
        report = backup_warehouse(source, dest, options, hooks)
    assert not report["ok"] and not report["published"] and report["stage"] == "copy"
    assert report["steps"] == budget and "step budget" in report["error"]
    assert dest.read_bytes() == before
    _dst_clean_dir(dest.parent, dest)


def _dst_tear(rng: random.Random) -> Callable[[Path], None]:
    def tear(path: Path) -> None:
        data = bytearray(path.read_bytes())
        page_size = int.from_bytes(data[16:18], "big")
        page = rng.randrange(2, len(data) // page_size + 1)
        offset = (page - 1) * page_size
        data[offset:offset + 8] = b"\xff" * 8
        path.write_bytes(bytes(data))

    return tear


def _dst_wal_header(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[18:20] = b"\x02\x02"
    path.write_bytes(bytes(data))


def _dst_truncate(rng: random.Random) -> Callable[[Path], None]:
    def truncate(path: Path) -> None:
        size = path.stat().st_size
        os.truncate(path, size - 4096 * rng.randint(1, 3))

    return truncate


def _dst_rename_fault(partial: Path, dest: Path) -> None:
    assert partial.is_file() and partial.parent == dest.parent
    raise OSError(errno.EIO, "injected rename failure")


def _dst_faults(source: Path, dest: Path, rng: random.Random) -> None:
    before = dest.read_bytes()
    faults = (
        ("verify", {"before_verify": _dst_tear(rng)}),
        ("verify", {"before_verify": _dst_wal_header}),
        ("verify", {"before_verify": _dst_truncate(rng)}),
        ("publish", {"publish": _dst_rename_fault}),
    )
    for stage, fault in rng.sample(faults, len(faults)):
        options = Options(pages_per_step=rng.choice((1, 4, 64)), overwrite=True)
        report = backup_warehouse(source, dest, options, _dst_hooks(**fault))
        assert not report["ok"] and not report["published"] and report["stage"] == stage
        assert bool(report["problems"]) == (stage == "verify")
        assert ("injected" in report["error"]) == (stage == "publish")
        assert dest.read_bytes() == before
        _dst_clean_dir(dest.parent, dest)


def _dst_bad_sources(base: Path, rng: random.Random) -> tuple[Path, Path]:
    foreign = base / "foreign.db"
    with closing(sqlite3.connect(foreign)) as conn, conn:
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', '999')")
    garbage = base / "garbage.db"
    garbage.write_bytes(rng.randbytes(8192))
    dest = base / "rejected" / "copy.db"
    report = backup_warehouse(foreign, dest, DEFAULT_OPTIONS, _dst_hooks())
    assert report["stage"] == "verify" and not dest.exists()
    assert any("schema_version 999" in problem for problem in report["problems"])
    report = backup_warehouse(garbage, dest, DEFAULT_OPTIONS, _dst_hooks())
    assert report["stage"] == "copy" and "DatabaseError" in report["error"] and not dest.exists()
    _dst_clean_dir(dest.parent, dest)
    return foreign, garbage


def _dst_refusals(source: Path, dest: Path, base: Path) -> None:
    stale = Path(f"{dest}-journal")
    cases = (
        (base / "missing.db", base / "fresh.db", False, "not found"),
        (source, source, True, "must differ"),
        (source, Path(f"{source}-wal"), True, "must differ"),
        (source, dest, False, "--overwrite"),
        (source, base, True, "directory"),
        (source, dest, True, "stale sidecar"),
    )
    for index, (src, target, overwrite, message) in enumerate(cases):
        if index == len(cases) - 1:
            stale.write_bytes(b"")
        try:
            backup_warehouse(src, target, Options(overwrite=overwrite), _dst_hooks())
        except ValueError as exc:
            assert message in str(exc), (message, exc)
        else:
            raise AssertionError(f"expected refusal: {message}")
    stale.unlink()
    _dst_clean_dir(dest.parent, dest)


def _dst_cli(source: Path, foreign: Path, base: Path) -> None:
    code, output, errors = _dst_capture(lambda: main(["--help"]))
    assert code == 0 and "--pages-per-step" in output and "--strict" in output and not errors
    dest = base / "cli" / "copy.db"
    args = ["--db", str(source), "--dest", str(dest), "--pages-per-step", "3"]
    code, output, errors = _dst_capture(lambda: main([*args, "--json", "--strict"]))
    report = json.loads(output)
    assert code == 0 and not errors and output == canon(report) + "\n" and report["ok"]
    target = base / "cli" / "nested" / "report.txt"
    code, output, errors = _dst_capture(
        lambda: main([*args, "--overwrite", "--out", str(target)])
    )
    assert (code, output, errors) == (0, "", "") and "ok=True" in target.read_text(encoding="utf-8")
    rejected = ["--db", str(foreign), "--dest", str(base / "cli" / "foreign.db"), "--json"]
    assert _dst_capture(lambda: main([*rejected, "--strict"]))[0] == 1
    code, output, errors = _dst_capture(lambda: main(rejected))
    assert code == 0 and not errors and "schema_version" in output
    for invalid in ([], args, [*args, "--overwrite", "--out", str(dest)],
                    [*args, "--overwrite", "--pages-per-step", "0"],
                    [*args, "--overwrite", "--max-steps", "x"],
                    [*args, "--overwrite", "--max-errors", str(MAX_ERRORS + 1)]):
        code, output, errors = _dst_capture(lambda invalid=invalid: main(invalid))
        assert code == 2 and not output and "error:" in errors and "Traceback" not in errors
    _dst_clean_dir(dest.parent, dest)


def _dst_seed(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    base = root / f"seed-{seed}"
    base.mkdir()
    source = base / "live.db"
    _dst_warehouse(source, rng)
    dest = base / "backups" / "warehouse.db"
    _dst_clean(source, dest, rng.choice((1, 2, 3, 5)))
    _dst_concurrent(source, dest, rng)
    _dst_storm(source, dest, rng)
    _dst_faults(source, dest, rng)
    _dst_refusals(source, dest, base)
    foreign, _ = _dst_bad_sources(base, rng)
    if seed == DST_SEEDS[0]:
        _dst_cli(source, foreign, base)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in DST_SEEDS:
        _dst_seed(root, seed)
    args = build_parser().parse_args(["--db", "a.db", "--dest", "b.db"])
    assert args.pages_per_step == DEFAULT_PAGES_PER_STEP and args.max_steps == DEFAULT_MAX_STEPS
    assert args.max_errors == DEFAULT_MAX_ERRORS and args.out is None
    assert not (args.overwrite or args.strict or args.json)


if __name__ == "__main__":
    raise SystemExit(main())
