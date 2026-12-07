from __future__ import annotations

import argparse
import errno
import fcntl
import itertools
import json
import os
import random
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any

from . import analyze, rt_common, wal_verify
from .rt_common import canon

SCHEMA = 1
OPS = ("quarantine", "release")
UNSETTLED = ("pending", "blocked", "failed")
HELD_DIR = "held"
LEDGER_NAME = "ledger.jsonl"
MAX_RUNS = 5000
MAX_RELEASES = 256
MAX_REASON_CHARS = 500
MAX_NAME_CHARS = 255
MAX_LEDGER_BYTES = 64 << 20
MAX_SIM_STEPS = 64
_INTENT_KEYS = frozenset(("op", "run", "reasons", "fingerprint"))
Entry = dict[str, Any]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.quarantine",
        description="Move runs that fail integrity checks out of the aggregated runs directory.")
    parser.add_argument("--runs-dir", type=Path, required=True, help="directory whose child runs feed aggregates")
    parser.add_argument("--quarantine-dir", type=Path, help="ledger and held runs (default: <runs-dir>.quarantine)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="plan only; this is the default")
    mode.add_argument("--apply", action="store_true", help="finish an interrupted move, then move runs and append to the ledger")
    parser.add_argument("--release", action="append", default=[], metavar="RUN", help="return a quarantined run to the runs directory")
    parser.add_argument("--reason", default="", help="operator reason recorded for --release")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a failing run stays aggregated or a problem exists")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


class _Disk:
    def sync(self, fd: int) -> None:
        os.fsync(fd)

    def sync_dir(self, directory: Path) -> None:
        fd = os.open(directory, os.O_RDONLY)
        try:
            self.sync(fd)
        finally:
            os.close(fd)

    def append(self, fd: int, data: bytes) -> None:
        if os.write(fd, data) != len(data):
            raise OSError(errno.EIO, "short ledger write")
        self.sync(fd)

    def rename(self, source: Path, target: Path) -> None:
        os.rename(source, target)
        self.sync_dir(source.parent)
        self.sync_dir(target.parent)


@dataclass
class _Session:
    runs_dir: Path
    held_dir: Path
    ledger: Path
    disk: _Disk
    clock: Callable[[], float]
    fd: int | None = None
    torn: int = 0
    rows: int = 0
    head: str = rt_common.GENESIS
    held: dict[str, Entry] = field(default_factory=dict)
    waivers: dict[str, str] = field(default_factory=dict)
    pending: Entry | None = None


def _valid_name(name: Any) -> bool:
    return (isinstance(name, str) and 0 < len(name) <= MAX_NAME_CHARS
            and name not in (".", "..") and "/" not in name and "\0" not in name)


def _fold(session: _Session, row: Mapping[str, Any]) -> None:
    kind, data, intent = row["kind"], row["data"], session.pending
    legal = False
    if kind == "intent":
        name, op = data.get("run"), data.get("op")
        legal = (intent is None and data.keys() == _INTENT_KEYS and op in OPS and _valid_name(name)
                 and isinstance(data["reasons"], list) and isinstance(data["fingerprint"], str)
                 and (name in session.held) == (op == "release"))
        session.pending = dict(row)
    elif kind in ("commit", "abort") and intent is not None:
        keys = {"intent"} if kind == "commit" else {"intent", "detail"}
        legal = data.keys() == keys and type(data["intent"]) is int and data["intent"] == intent["seq"]
        session.pending = None
        name, op = intent["data"]["run"], intent["data"]["op"]
        if legal and kind == "commit" and op == "quarantine":
            session.held[name] = {"seq": intent["seq"], "reasons": intent["data"]["reasons"]}
            session.waivers.pop(name, None)
        elif legal and kind == "commit":
            del session.held[name]
            session.waivers[name] = intent["data"]["fingerprint"]
    if not legal:
        raise ValueError(f"row {row['seq']} is not a valid {kind} entry")
    session.rows, session.head = row["seq"], row["entry_hash"]


def _read_ledger(session: _Session) -> int:
    path = session.ledger
    if not wal_verify._present(path):
        return 0
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_LEDGER_BYTES:
        raise ValueError(f"ledger is not a regular file of at most {MAX_LEDGER_BYTES} bytes: {path}")
    lines = path.read_bytes().split(b"\n")
    session.torn = len(lines.pop())
    if len(lines) > rt_common.MAX_ROWS:
        raise ValueError(f"ledger exceeds {rt_common.MAX_ROWS} rows: {path}")
    for seq, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
            if not rt_common.check_row(row, seq, session.head):
                raise ValueError("hash chain mismatch")
            _fold(session, row)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"ledger is corrupt at line {seq}: {exc}: {path}") from exc
    assert session.rows == len(lines)
    return sum(len(line) + 1 for line in lines)


def _default_home(runs_dir: Path) -> Path:
    return runs_dir.parent / (runs_dir.name + ".quarantine")


def _open(runs_dir: Path, quarantine_dir: Path | None, apply: bool, disk: _Disk, clock: Callable[[], float]) -> _Session:
    runs = runs_dir.resolve()
    if not runs.is_dir():
        raise ValueError(f"runs directory not found: {runs_dir}")
    home = (_default_home(runs) if quarantine_dir is None else quarantine_dir).resolve()
    if home == runs or runs in home.parents or home in runs.parents:
        raise ValueError("quarantine directory and runs directory must not contain each other")
    session = _Session(runs, home / HELD_DIR, home / LEDGER_NAME, disk, clock)
    if not apply:
        _read_ledger(session)
        return session
    session.held_dir.mkdir(parents=True, exist_ok=True)
    if session.held_dir.stat().st_dev != runs.stat().st_dev:
        raise ValueError("quarantine directory must be on the same filesystem as the runs directory")
    fd = os.open(session.ledger, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        valid = _read_ledger(session)
        if session.torn:
            os.ftruncate(fd, valid)
            disk.sync(fd)
        disk.sync_dir(home)
    except BaseException as exc:
        os.close(fd)
        if isinstance(exc, BlockingIOError):
            raise ValueError("another quarantine process holds the ledger lock") from exc
        raise
    session.fd = fd
    return session


def _append(session: _Session, kind: str, data: Mapping[str, Any]) -> Entry:
    assert session.fd is not None and kind in ("intent", "commit", "abort")
    if session.rows >= rt_common.MAX_ROWS:
        raise ValueError(f"ledger exceeds {rt_common.MAX_ROWS} rows")
    row = rt_common.make_row(session.head, session.rows + 1, session.clock(), kind, None, data)
    session.disk.append(session.fd, (canon(row) + "\n").encode("utf-8"))
    _fold(session, row)
    assert session.rows == row["seq"] and session.head == row["entry_hash"]
    return row


def _settle(session: _Session, intent: Mapping[str, Any]) -> str:
    name, quarantine = intent["data"]["run"], intent["data"]["op"] == "quarantine"
    active, held = session.runs_dir / name, session.held_dir / name
    source, target = (active, held) if quarantine else (held, active)
    there, here = wal_verify._present(source), wal_verify._present(target)
    detail = ("source and destination both exist" if there else "run directory is missing") if there == here else ""
    if there and not here:
        try:
            session.disk.rename(source, target)
        except OSError as exc:
            detail = f"rename failed: {wal_verify._error_text(exc)}"[:MAX_REASON_CHARS]
    if detail:
        _append(session, "abort", {"intent": intent["seq"], "detail": detail})
        return "failed"
    _append(session, "commit", {"intent": intent["seq"]})
    return "quarantined" if quarantine else "released"


def _children(directory: Path) -> list[os.DirEntry[str]]:
    with os.scandir(directory) as scan:
        entries = sorted(scan, key=lambda entry: entry.name)
    if len(entries) > wal_verify.MAX_DIRECTORY_ENTRIES:
        raise ValueError(f"directory exceeds {wal_verify.MAX_DIRECTORY_ENTRIES} entries: {directory}")
    return entries


def _inspect(run_dir: Path) -> tuple[list[dict[str, str]], str]:
    head, _, issues = wal_verify._local_verification(run_dir)
    reasons = [{"code": issue["code"], "detail": issue["detail"][:MAX_REASON_CHARS]} for issue in issues]
    return reasons, rt_common.sha256_text(canon({"head": head, "reasons": reasons}))


def _transition(session: _Session, op: str, name: str, reasons: list[dict[str, str]], fingerprint: str, apply: bool) -> Entry:
    entry = {"run": name, "op": op, "reasons": reasons, "fingerprint": fingerprint, "status": "planned"}
    target = (session.held_dir if op == "quarantine" else session.runs_dir) / name
    if wal_verify._present(target) or (op == "quarantine" and name in session.held):
        entry["status"] = "blocked"
    elif apply:
        data = {key: entry[key] for key in sorted(_INTENT_KEYS)}
        entry["status"] = _settle(session, _append(session, "intent", data))
    return entry


def _scan(session: _Session, apply: bool) -> dict[str, Any]:
    children = _children(session.runs_dir)
    names = [entry.name for entry in children if entry.is_dir(follow_symlinks=False) and any(
        wal_verify._present(Path(entry.path) / marker) for marker in sorted(wal_verify._MARKERS))]
    if len(names) > MAX_RUNS:
        raise ValueError(f"runs directory exceeds {MAX_RUNS} runs")
    entries: list[Entry] = []
    waived: list[str] = []
    for name in names:
        reasons, fingerprint = _inspect(session.runs_dir / name)
        if reasons and session.waivers.get(name) == fingerprint:
            waived.append(name)
        elif reasons:
            entries.append(_transition(session, "quarantine", name, reasons, fingerprint, apply))
    return {"checked": len(names), "ignored": len(children) - len(names),
            "clean": len(names) - len(waived) - len(entries), "waived": waived, "entries": entries}


def _release(session: _Session, names: Sequence[str], reason: str, apply: bool) -> dict[str, Any]:
    unique = list(dict.fromkeys(names))
    absent = [name for name in unique if name not in session.held]
    if absent:
        raise ValueError(f"run is not quarantined: {', '.join(absent)}")
    reasons = [{"code": "operator", "detail": reason}]
    entries = [_transition(session, "release", name, reasons, _inspect(session.held_dir / name)[1], apply)
               for name in unique]
    return {"checked": 0, "ignored": 0, "clean": 0, "waived": [], "entries": entries}


def _report(session: _Session, apply: bool, action: str, recovered: list[Entry], scan: Mapping[str, Any]) -> dict[str, Any]:
    entries = scan["entries"]
    problems = []
    if session.torn and session.fd is None:
        problems.append(f"ledger has a torn tail of {session.torn} bytes; --apply repairs it")
    problems.extend(f"{entry['op']} {entry['status']}: {entry['run']}"
                    for entry in (*recovered, *entries) if entry["status"] in UNSETTLED)
    present = {entry.name for entry in _children(session.held_dir)} if session.held_dir.is_dir() else set()
    busy = set() if session.pending is None else {session.pending["data"]["run"]}
    problems.extend(f"held run is missing from quarantine: {name}" for name in sorted(set(session.held) - present - busy))
    problems.extend(f"untracked entry in quarantine: {name}" for name in sorted(present - set(session.held) - busy))
    unisolated = sum(entry["op"] == "quarantine" and entry["status"] != "quarantined" for entry in entries)
    assert unisolated <= len(entries) <= MAX_RUNS
    return {
        "schema": SCHEMA, "mode": "apply" if apply else "dry-run", "action": action,
        "runs_dir": str(session.runs_dir), "quarantine_dir": str(session.held_dir.parent),
        "ledger": str(session.ledger), "ledger_rows": session.rows, "ledger_head": session.head,
        "torn_tail_bytes": session.torn, "recovered": recovered, **scan, "unisolated": unisolated,
        "held": [{"run": name, **session.held[name]} for name in sorted(session.held)],
        "problems": problems, "ok": not problems and not unisolated,
    }


def run_quarantine(
    runs_dir: Path, quarantine_dir: Path | None = None, *, apply: bool = False, release: Sequence[str] = (),
    reason: str = "", clock: Callable[[], float] = time.time, disk: _Disk | None = None) -> dict[str, Any]:
    assert isinstance(runs_dir, Path) and type(apply) is bool
    text = " ".join(reason.split())
    if bool(release) != bool(text):
        raise ValueError("--release and --reason must be given together")
    if len(text) > MAX_REASON_CHARS or len(release) > MAX_RELEASES:
        raise ValueError(f"at most {MAX_RELEASES} releases and {MAX_REASON_CHARS} reason characters are allowed")
    invalid = [name for name in release if not _valid_name(name)]
    if invalid:
        raise ValueError(f"invalid run name: {invalid[0]!r}")
    session = _open(runs_dir, quarantine_dir, apply, _Disk() if disk is None else disk, clock)
    try:
        intent, recovered = session.pending, []
        if intent is not None:
            status = _settle(session, intent) if apply else "pending"
            recovered = [{"run": intent["data"]["run"], "op": intent["data"]["op"],
                          "intent": intent["seq"], "status": status}]
        assert session.pending is None or not apply
        scan = _release(session, release, text, apply) if release else _scan(session, apply)
        return _report(session, apply, "release" if release else "scan", recovered, scan)
    finally:
        if session.fd is not None:
            os.close(session.fd)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"mode={report['mode']} action={report['action']} ok={report['ok']} "
        f"checked={report['checked']} clean={report['clean']} waived={len(report['waived'])} "
        f"unisolated={report['unisolated']} held={len(report['held'])} ledger_rows={report['ledger_rows']}"
    ]
    for entry in (*report["recovered"], *report["entries"]):
        codes = ",".join(reason["code"] for reason in entry.get("reasons", ())) or "recovery"
        lines.append(f"{entry['op']} {entry['status']}: {entry['run']} [{codes}]")
    lines.extend(f"held: {item['run']} (ledger seq {item['seq']})" for item in report["held"])
    lines.extend(f"problem: {text}" for text in report["problems"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = run_quarantine(args.runs_dir, args.quarantine_dir, apply=args.apply, release=args.release, reason=args.reason)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(wal_verify._error_text(exc))
    return int(args.strict and not report["ok"])


GOOD = ("good-a", "good-b")
BAD = ("bad-chain", "bad-summary", "no-wal")


class _SimCrash(Exception):
    pass


class _SimDisk(_Disk):
    def __init__(self, crash_at: int = 0, variant: int = 0, deny_rename: bool = False,
                 rng: random.Random | None = None) -> None:
        assert crash_at >= 0 and variant in (0, 1, 2)
        self.crash_at, self.variant, self.deny_rename = crash_at, variant, deny_rename
        self.rng = random.Random(0) if rng is None else rng
        self.steps = 0

    def _due(self) -> bool:
        self.steps += 1
        return self.steps == self.crash_at

    def sync(self, fd: int) -> None:
        assert fd >= 0

    def append(self, fd: int, data: bytes) -> None:
        if self._due():
            os.write(fd, data[: (0, self.rng.randrange(1, len(data)), len(data))[self.variant]])
            raise _SimCrash
        os.write(fd, data)

    def rename(self, source: Path, target: Path) -> None:
        if self.deny_rename:
            raise OSError(errno.EACCES, "simulated rename denial")
        due = self._due()
        if not due or self.variant:
            os.rename(source, target)
        if due:
            raise _SimCrash


def _sim(disk: _Disk | None = None) -> dict[str, Any]:
    ticks = itertools.count(1_700_000_000)
    return {"apply": True, "clock": lambda: float(next(ticks)), "disk": disk or _SimDisk()}


def _dst_names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir()) if directory.is_dir() else []


def _dst_baseline(folder: Path, quarantined: bool) -> Path:
    runs = folder / "runs"
    prev, lines = rt_common.GENESIS, []
    for seq in (1, 2):
        row = rt_common.make_row(prev, seq, float(seq), "event", "seat", {"step": seq})
        prev = row["entry_hash"]
        lines.append(canon(row) + "\n")
    for name in (*GOOD, "bad-chain", "bad-summary"):
        text = "".join(lines).replace('"step":2', '"step":3' if name == "bad-chain" else '"step":2')
        (runs / name).mkdir(parents=True)
        (runs / name / "events.jsonl").write_text(text, encoding="utf-8")
    (runs / "bad-summary" / "summary.json").write_text("{bad", encoding="utf-8")
    (runs / "no-wal").mkdir()
    (runs / "no-wal" / "report.json").write_text("{}", encoding="utf-8")
    (runs / "notes").mkdir()
    (runs / "README.txt").write_text("not a run\n", encoding="utf-8")
    if quarantined:
        report = run_quarantine(runs, **_sim())
        assert report["ok"] and report["ledger_rows"] == 2 * len(BAD), report
    return runs


def _dst_raises(needle: str, *args: Any, **kwargs: Any) -> None:
    try:
        run_quarantine(*args, **kwargs)
    except ValueError as exc:
        assert needle in str(exc), exc
    else:
        raise AssertionError(f"expected ValueError containing {needle!r}")


def _dst_lifecycle(root: Path) -> None:
    runs = _dst_baseline(root / "happy", False)
    ledger, held = _default_home(runs) / LEDGER_NAME, _default_home(runs) / HELD_DIR
    assert [path.name for path in analyze.discover_runs(runs)] == ["bad-chain", "bad-summary", *GOOD]
    dry = run_quarantine(runs)
    assert not ledger.parent.exists() and dry["mode"] == "dry-run" and not dry["ok"]
    assert [(entry["run"], entry["status"]) for entry in dry["entries"]] == [(name, "planned") for name in BAD]
    assert [[reason["code"] for reason in entry["reasons"]] for entry in dry["entries"]] == [
        ["wal_corrupt"], ["invalid_summary"], ["missing_wal"]]
    assert (dry["checked"], dry["clean"], dry["ignored"], dry["unisolated"]) == (5, 2, 2, 3)
    done = run_quarantine(runs, **_sim())
    assert done["ok"] and done["unisolated"] == 0 and done["ledger_rows"] == 6
    assert [entry["status"] for entry in done["entries"]] == ["quarantined"] * 3
    assert [entry["fingerprint"] for entry in done["entries"]] == [entry["fingerprint"] for entry in dry["entries"]]
    assert [path.name for path in analyze.discover_runs(runs)] == list(GOOD) and _dst_names(held) == list(BAD)
    rows, error = rt_common.read_chain(ledger)
    assert not error and [row["kind"] for row in rows] == ["intent", "commit"] * 3
    before = ledger.read_bytes()
    again = run_quarantine(runs, **_sim())
    assert again["ok"] and not again["entries"] and ledger.read_bytes() == before
    assert [item["run"] for item in again["held"]] == list(BAD)
    assert (_default_home(_dst_baseline(root / "twin", True)) / LEDGER_NAME).read_bytes() == before
    wanted: dict[str, Any] = {"release": ["bad-summary"], "reason": "summary  reviewed by hand"}
    plan = run_quarantine(runs, **wanted)
    assert plan["ok"] and plan["entries"][0]["status"] == "planned"
    assert ledger.read_bytes() == before and not (runs / "bad-summary").exists()
    done = run_quarantine(runs, **_sim(), **wanted)
    assert done["ok"] and done["action"] == "release" and done["ledger_rows"] == 8
    assert done["entries"][0]["status"] == "released"
    assert done["entries"][0]["reasons"] == [{"code": "operator", "detail": "summary reviewed by hand"}]
    assert ledger.read_bytes().startswith(before) and (runs / "bad-summary").is_dir()
    assert [item["run"] for item in done["held"]] == ["bad-chain", "no-wal"]
    scan = run_quarantine(runs, **_sim())
    assert scan["ok"] and scan["waived"] == ["bad-summary"] and scan["ledger_rows"] == 8
    (runs / "bad-summary" / "report.json").write_text("{bad", encoding="utf-8")
    scan = run_quarantine(runs, **_sim())
    assert scan["ok"] and not scan["waived"] and scan["ledger_rows"] == 10
    assert [reason["code"] for reason in scan["entries"][0]["reasons"]] == ["invalid_summary", "invalid_report"]
    _dst_raises("not quarantined", runs, release=["good-a"], reason="x")
    _dst_raises("given together", runs, release=["bad-chain"])
    _dst_raises("given together", runs, reason="x")
    _dst_raises("invalid run name", runs, release=["../good-a"], reason="x")
    _dst_raises("must not contain", runs, runs / "inside")
    _dst_raises("not found", runs / "absent")
    assert ledger.read_bytes().startswith(before) and _dst_names(held) == list(BAD)


def _dst_converge(runs: Path, release: bool) -> None:
    ledger, held = _default_home(runs) / LEDGER_NAME, _default_home(runs) / HELD_DIR
    everything = sorted([*_dst_names(runs), *_dst_names(held)])
    assert everything == sorted([*GOOD, *BAD, "README.txt", "notes"]), everything
    crashed = ledger.read_bytes() if ledger.exists() else b""
    durable = crashed[: crashed.rfind(b"\n") + 1]
    dry = run_quarantine(runs)
    assert dry["torn_tail_bytes"] == len(crashed) - len(durable)
    assert (ledger.read_bytes() if ledger.exists() else b"") == crashed
    final = run_quarantine(runs, **_sim())
    assert final["ok"] and not final["problems"] and final["unisolated"] == 0, final
    assert final["torn_tail_bytes"] == dry["torn_tail_bytes"] and ledger.read_bytes().startswith(durable)
    rows, error = rt_common.read_chain(ledger)
    assert not error and len(rows) == final["ledger_rows"]
    released = "bad-summary" in _dst_names(runs)
    intended = any(row["kind"] == "intent" and row["data"]["op"] == "release" for row in rows)
    assert released == (release and intended)
    expected = [name for name in BAD if not (released and name == "bad-summary")]
    assert _dst_names(held) == expected == [item["run"] for item in final["held"]]
    assert final["waived"] == (["bad-summary"] if released else [])
    assert len(analyze.discover_runs(runs)) == len(GOOD) + released


def _dst_sweep(root: Path, rng: random.Random, release: bool) -> int:
    wanted: dict[str, Any] = {"release": ["bad-summary"], "reason": "sweep"} if release else {}
    crashes = 0
    for step in range(1, MAX_SIM_STEPS):
        for variant in range(3):
            runs = _dst_baseline(root / f"sweep-{int(release)}-{step}-{variant}", release)
            crashed = False
            try:
                run_quarantine(runs, **_sim(_SimDisk(step, variant, rng=rng)), **wanted)
            except _SimCrash:
                crashed = True
            _dst_converge(runs, release)
            if not crashed:
                return crashes
            crashes += 1
    raise AssertionError("crash sweep did not terminate")


def _dst_faults(root: Path) -> None:
    runs = _dst_baseline(root / "faults", False)
    home = _default_home(runs)
    ledger = home / LEDGER_NAME
    denied = run_quarantine(runs, **_sim(_SimDisk(deny_rename=True)))
    assert not denied["ok"] and denied["unisolated"] == 3 and not _dst_names(home / HELD_DIR)
    assert denied["problems"] == [f"quarantine failed: {name}" for name in BAD]
    rows, error = rt_common.read_chain(ledger)
    assert not error and [row["kind"] for row in rows] == ["intent", "abort"] * 3
    fd = os.open(ledger, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _dst_raises("ledger lock", runs, **_sim())
    finally:
        os.close(fd)
    (home / HELD_DIR / "bad-chain").mkdir()
    blocked = run_quarantine(runs, **_sim())
    assert [entry["status"] for entry in blocked["entries"]] == ["blocked", "quarantined", "quarantined"]
    assert not blocked["ok"] and blocked["unisolated"] == 1 and blocked["problems"] == [
        "quarantine blocked: bad-chain", "untracked entry in quarantine: bad-chain"]
    (home / HELD_DIR / "no-wal").rename(home / "gone")
    assert "held run is missing from quarantine: no-wal" in run_quarantine(runs)["problems"]
    intact = ledger.read_bytes()
    ledger.write_bytes(intact.replace(b'"kind":"intent"', b'"kind":"Intent"', 1))
    tampered = ledger.read_bytes()
    _dst_raises("corrupt at line 1", runs)
    _dst_raises("corrupt at line 1", runs, **_sim())
    assert ledger.read_bytes() == tampered != intact


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path) -> None:
    runs = _dst_baseline(root / "cli", False)
    vault = root / "cli" / "vault"
    base = ("--runs-dir", str(runs), "--quarantine-dir", str(vault))
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--quarantine-dir", "--release", "--strict", "--out"))
    usage = ((), (*base, "--apply", "--dry-run"), (*base, "--release", "no-wal"), (*base, "--reason", "x"),
             ("--runs-dir", str(runs / "absent")), (*base[:3], str(runs / "inside")))
    for argv in usage:
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = _capture((*base, "--json", "--strict"))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    assert report["mode"] == "dry-run" and report["unisolated"] == 3 and not report["ok"]
    assert _capture((*base, "--json", "--strict", "--dry-run")) == (1, output, "")
    assert _capture((*base, "--json")) == (0, output, "") and not vault.exists()
    target = root / "cli" / "nested" / "report.json"
    assert _capture((*base, "--apply", "--json", "--strict", "--out", str(target))) == (0, "", "")
    report = json.loads(target.read_text(encoding="utf-8"))
    assert report["ok"] and report["mode"] == "apply" and _dst_names(vault / HELD_DIR) == list(BAD)
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _capture(
        (*base, "--release", "no-wal", "--reason", "operator checked", "--apply", "--json"))
    assert code == 0 and errors == "" and json.loads(output)["entries"][0]["status"] == "released"
    code, output, errors = _capture((*base, "--strict"))
    assert code == 0 and errors == "" and output.startswith("mode=dry-run action=scan ok=True ")
    assert "waived=1" in output and "held: bad-chain (ledger seq 1)" in output


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    args = build_parser().parse_args(("--runs-dir", str(root)))
    assert args.quarantine_dir is None and args.out is None and args.release == [] and args.reason == ""
    assert not (args.apply or args.dry_run or args.strict or args.json)
    _dst_lifecycle(root)
    rng = random.Random(20261207)
    assert _dst_sweep(root, rng, release=False) == 3 * 3 * len(BAD)
    assert _dst_sweep(root, rng, release=True) == 3 * 3
    _dst_faults(root)
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
