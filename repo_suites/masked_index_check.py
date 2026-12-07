from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from .rt_common import SEED_EMAIL, SEED_NAME, canon, git_env, run_git

SCHEMA = 1
DEFAULT_TIMEOUT = 10.0
MAX_TIMEOUT = 60.0
MAX_SEATS = 64
DEFAULT_MAX_ENTRIES = 1_000_000
MAX_ENTRIES_CAP = 10_000_000
MAX_DEPTH = 256
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
ENTRY = re.compile(rb"([A-Za-z?]) ([0-7]{6}) ([0-9a-f]{40}|[0-9a-f]{64}) ([0-3])\t(.+)", re.DOTALL)
OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
REGULAR_MODES = frozenset(("100644", "100755"))
STATUSES = ("clean", "modified", "type_changed", "missing", "sparse_omitted", "unverifiable")
HIDDEN = frozenset(("modified", "type_changed", "missing", "unverifiable"))
REASONS = frozenset(("ok", "missing_dir", "not_a_worktree", "git_timeout", "git_unavailable", "config_unreadable",
                     "ls_files_failed", "malformed_listing", "index_too_large", "hash_failed"))
QUOTED = tuple(b"\\" + bytes((byte,)) if byte in (0x22, 0x5C) else b"\\%03o" % byte if byte < 0x20 or byte >= 0x7F
               else bytes((byte,)) for byte in range(256))
PENDING = "pending"
DST_SEEDS = tuple(range(40))

Completed = subprocess.CompletedProcess[bytes]
Runner = Callable[[Sequence[str], Path, Mapping[str, str], float, "bytes | None"], Completed]
Seat = tuple[str, Path]


class Entry(NamedTuple):
    path: bytes
    mode: str
    oid: str
    assume_unchanged: bool
    skip_worktree: bool


class Policy(NamedTuple):
    timeout: float = DEFAULT_TIMEOUT
    max_entries: int = DEFAULT_MAX_ENTRIES
    forbid_masks: bool = False
    forbid_sparse: bool = False


DEFAULT_POLICY = Policy()


def _bounded(cast: Callable[[str], float], high: float, name: str) -> Callable[[str], Any]:
    def parse(raw: str) -> Any:
        try:
            value = cast(raw)
        except ValueError:
            value = float("nan")
        if not 0 < value <= high:
            raise argparse.ArgumentTypeError(f"{name} must be a number in (0, {high}]")
        return value
    return parse


def _seat(raw: str) -> Seat:
    label, sep, directory = raw.partition("=")
    if not sep or not directory or LABEL.fullmatch(label) is None:
        raise argparse.ArgumentTypeError("seat must be LABEL=DIR with LABEL matching [A-Za-z0-9][A-Za-z0-9._-]*")
    return label, Path(directory).absolute()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.masked_index_check",
        description="Report seat checkout paths marked assume-unchanged or skip-worktree, and tell "
        "sparse omissions apart from hidden modifications, without changing the index.",
    )
    parser.add_argument("--seat", action="append", type=_seat, default=[], metavar="LABEL=DIR",
                        help="seat label and Git work directory; repeatable, default seat=CWD")
    parser.add_argument("--forbid-masks", action="store_true", help="fail every masked path, even clean ones")
    parser.add_argument("--forbid-sparse", action="store_true", help="fail skip-worktree paths that sparse checkout omits")
    parser.add_argument("--max-entries", type=_bounded(int, MAX_ENTRIES_CAP, "max entries"), default=DEFAULT_MAX_ENTRIES,
                        metavar="N", help=f"fail a seat whose index lists more entries, default {DEFAULT_MAX_ENTRIES}")
    parser.add_argument("--timeout", type=_bounded(float, MAX_TIMEOUT, "timeout"), default=DEFAULT_TIMEOUT,
                        metavar="SECONDS", help="timeout per Git command in (0, 60], default 10")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any seat fails")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _git(args: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float, data: bytes | None) -> Completed:
    return run_git(args, cwd=cwd, env=env, data=data, timeout=timeout, check=False)


def _git_env(env: Mapping[str, str]) -> dict[str, str]:
    return {**env, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}


def _call(
    runner: Runner, args: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float, data: bytes | None = None
) -> Completed | str:
    try:
        return runner(args, cwd, _git_env(env), timeout, data)
    except subprocess.TimeoutExpired:
        return "git_timeout"
    except OSError:
        return "git_unavailable"


def _valid_path(raw: bytes) -> bool:
    parts = raw.split(b"/")
    if not raw or raw.startswith(b"/") or b"\0" in raw or len(parts) > MAX_DEPTH:
        return False
    return all(part not in (b"", b".", b"..", b".git") for part in parts)


def _parse_listing(stdout: bytes, max_entries: int) -> tuple[list[Entry], int] | str:
    assert max_entries >= 1
    total = stdout.count(b"\0")
    if total > max_entries:
        return "index_too_large"
    if stdout and not stdout.endswith(b"\0"):
        return "malformed_listing"
    masked: list[Entry] = []
    for record in stdout.split(b"\0")[:total]:
        match = ENTRY.fullmatch(record)
        if match is None or not _valid_path(match[5]):
            return "malformed_listing"
        assume, skip = match[1].islower(), match[1].upper() == b"S"
        if match[4] == b"0" and (assume or skip):
            masked.append(Entry(match[5], match[2].decode(), match[3].decode(), assume, skip))
    assert len(masked) <= total
    return masked, total


def _blob_oid(data: bytes, width: int) -> str:
    assert width in (40, 64)
    return hashlib.new("sha1" if width == 40 else "sha256", b"blob %d\0" % len(data) + data).hexdigest()


def _quote(raw: bytes) -> bytes:
    return b'"' + b"".join(QUOTED[byte] for byte in raw) + b'"'


def _lstat(top: Path, raw: bytes) -> os.stat_result | None:
    parts = raw.split(b"/")
    assert 0 < len(parts) <= MAX_DEPTH
    current = os.fsencode(top)
    info: os.stat_result | None = None
    for index, part in enumerate(parts):
        current = current + b"/" + part
        try:
            info = os.lstat(current)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            return None
    return info


def _entry_status(top: Path, entry: Entry, sparse: bool) -> str:
    try:
        info = _lstat(top, entry.path)
    except OSError:
        return "unverifiable"
    if info is None:
        return "sparse_omitted" if entry.skip_worktree and sparse else "missing"
    if entry.mode in REGULAR_MODES:
        return PENDING if stat.S_ISREG(info.st_mode) else "type_changed"
    if entry.mode == "120000":
        if not stat.S_ISLNK(info.st_mode):
            return "type_changed"
        try:
            target = os.readlink(os.fsencode(top) + b"/" + entry.path)
        except OSError:
            return "unverifiable"
        return "clean" if _blob_oid(target, len(entry.oid)) == entry.oid else "modified"
    return "type_changed" if entry.mode == "160000" and not stat.S_ISDIR(info.st_mode) else "unverifiable"


def _hash_pending(top: Path, pending: Sequence[Entry], env: Mapping[str, str], policy: Policy, runner: Runner) -> list[str] | str:
    assert 0 < len(pending) <= policy.max_entries
    data = b"".join(_quote(entry.path) + b"\n" for entry in pending)
    result = _call(runner, ("hash-object", "--stdin-paths"), top, env, policy.timeout, data)
    if isinstance(result, str):
        return result
    lines = result.stdout.split(b"\n")
    if result.returncode != 0 or len(lines) != len(pending) + 1 or lines[-1]:
        return "hash_failed"
    oids = [line.decode("ascii", "replace") for line in lines[:-1]]
    if any(OID.fullmatch(oid) is None or len(oid) != len(entry.oid) for oid, entry in zip(oids, pending, strict=True)):
        return "hash_failed"
    return ["clean" if oid == entry.oid else "modified" for oid, entry in zip(oids, pending, strict=True)]


def _locate(directory: Path, env: Mapping[str, str], policy: Policy, runner: Runner) -> tuple[Path, bool] | str:
    if not directory.is_dir():
        return "missing_dir"
    result = _call(runner, ("rev-parse", "--show-toplevel"), directory, env, policy.timeout)
    if isinstance(result, str):
        return result
    stdout = result.stdout
    if result.returncode != 0 or not stdout.startswith(b"/") or not stdout.endswith(b"\n") or b"\0" in stdout:
        return "not_a_worktree"
    top = Path(os.fsdecode(stdout[:-1]))
    config = _call(runner, ("config", "--bool", "--get", "core.sparseCheckout"), top, env, policy.timeout)
    if isinstance(config, str):
        return config
    if config.returncode == 1 and not config.stdout:
        return top, False
    if config.returncode != 0 or config.stdout not in (b"true\n", b"false\n"):
        return "config_unreadable"
    return top, config.stdout == b"true\n"


def _fails(status: str, policy: Policy) -> bool:
    assert status in STATUSES
    return status in HIDDEN or policy.forbid_masks or (policy.forbid_sparse and status == "sparse_omitted")


def _path_row(entry: Entry, status: str, policy: Policy) -> dict[str, Any]:
    return {"path": entry.path.decode("utf-8", "backslashreplace"), "mode": entry.mode,
            "assume_unchanged": entry.assume_unchanged, "skip_worktree": entry.skip_worktree,
            "status": status, "fails": _fails(status, policy)}


def _statuses(top: Path, sparse: bool, masked: Sequence[Entry], env: Mapping[str, str], policy: Policy, runner: Runner) -> list[str] | str:
    statuses = [_entry_status(top, entry, sparse) for entry in masked]
    pending = [entry for entry, status in zip(masked, statuses, strict=True) if status == PENDING]
    if not pending:
        return statuses
    hashed = _hash_pending(top, pending, env, policy, runner)
    if isinstance(hashed, str):
        return hashed
    resolved = iter(hashed)
    return [next(resolved) if status == PENDING else status for status in statuses]


def _probe_seat(seat: Seat, env: Mapping[str, str], policy: Policy, runner: Runner) -> dict[str, Any]:
    label, directory = seat
    row: dict[str, Any] = {"seat": label, "dir": str(directory), "ok": False, "reason": "ok", "sparse_checkout": None,
                           "index_entries": 0, "masked_count": 0, "failed_paths": 0,
                           "counts": {status: 0 for status in STATUSES}, "paths": []}
    located = _locate(directory, env, policy, runner)
    if isinstance(located, str):
        return row | {"reason": located}
    top, sparse = located
    row["sparse_checkout"] = sparse
    listing = _call(runner, ("ls-files", "-s", "-v", "-z"), top, env, policy.timeout)
    if isinstance(listing, str) or listing.returncode != 0:
        return row | {"reason": listing if isinstance(listing, str) else "ls_files_failed"}
    parsed = _parse_listing(listing.stdout, policy.max_entries)
    if isinstance(parsed, str):
        return row | {"reason": parsed}
    masked, total = parsed
    statuses = _statuses(top, sparse, masked, env, policy, runner)
    if isinstance(statuses, str):
        return row | {"reason": statuses}
    paths = [_path_row(entry, status, policy) for entry, status in zip(masked, statuses, strict=True)]
    counts = {status: statuses.count(status) for status in STATUSES}
    return row | {"ok": not any(path["fails"] for path in paths), "index_entries": total, "masked_count": len(paths),
                  "failed_paths": sum(path["fails"] for path in paths), "counts": counts, "paths": paths}


def build_report(seats: Sequence[Seat], env: Mapping[str, str], policy: Policy = DEFAULT_POLICY, runner: Runner = _git) -> dict[str, Any]:
    assert 0 < len(seats) <= MAX_SEATS
    assert 0 < policy.timeout <= MAX_TIMEOUT and 1 <= policy.max_entries <= MAX_ENTRIES_CAP
    assert len({label for label, _ in seats}) == len(seats)
    rows = [_probe_seat(seat, env, policy, runner) for seat in seats]
    for row in rows:
        assert row["reason"] in REASONS and row["ok"] == (row["reason"] == "ok" and row["failed_paths"] == 0)
        assert sum(row["counts"].values()) == row["masked_count"] == len(row["paths"])
    hidden = sum(row["counts"][status] for row in rows for status in ("modified", "type_changed", "missing"))
    return {"schema": SCHEMA, "ok": all(row["ok"] for row in rows), "seat_count": len(rows),
            "failed_seats": sum(not row["ok"] for row in rows), "masked_paths": sum(row["masked_count"] for row in rows),
            "failed_paths": sum(row["failed_paths"] for row in rows), "hidden_changes": hidden,
            "sparse_omissions": sum(row["counts"]["sparse_omitted"] for row in rows),
            "forbid_masks": policy.forbid_masks, "forbid_sparse": policy.forbid_sparse, "seats": rows}


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Masked index check: {'PASS' if report['ok'] else 'FAIL'} ({report['seat_count']} seats, "
             f"{report['masked_paths']} masked paths, {report['hidden_changes']} hidden changes, "
             f"{report['sparse_omissions']} sparse omissions)"]
    for row in report["seats"]:
        counts = ", ".join(f"{status}={row['counts'][status]}" for status in STATUSES if row["counts"][status])
        sparse = {None: "unknown", True: "on", False: "off"}[row["sparse_checkout"]]
        lines.append(f"{row['seat']}: {row['reason']}; sparse checkout {sparse}; {counts or 'no masked paths'}")
        for path in row["paths"]:
            flags = ",".join(("assume-unchanged",) * path["assume_unchanged"] + ("skip-worktree",) * path["skip_worktree"])
            lines.append(f"  {'FAIL' if path['fails'] else 'ok'} {path['status']} [{flags}] {json.dumps(path['path'], ensure_ascii=False)}")
    return "\n".join(lines)


def _run_cli(argv: Sequence[str] | None, env: Mapping[str, str], runner: Runner) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    seats: list[Seat] = args.seat or [("seat", Path.cwd())]
    if len(seats) > MAX_SEATS or len({label for label, _ in seats}) != len(seats):
        parser.error(f"seat labels must be unique and at most {MAX_SEATS} seats are allowed")
    report = build_report(seats, env, Policy(args.timeout, args.max_entries, args.forbid_masks, args.forbid_sparse), runner)
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
        except OSError as exc:
            parser.error(str(exc))
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    return _run_cli(argv, os.environ, _git)


FAULTS = {
    ("rev-parse", "timeout"): "git_timeout", ("rev-parse", "oserror"): "git_unavailable", ("rev-parse", "exit"): "not_a_worktree",
    ("config", "timeout"): "git_timeout", ("config", "garbled"): "config_unreadable", ("ls-files", "exit"): "ls_files_failed",
    ("ls-files", "garbled"): "malformed_listing", ("ls-files", "unterminated"): "malformed_listing",
    ("hash-object", "oserror"): "git_unavailable", ("hash-object", "exit"): "hash_failed",
    ("hash-object", "short"): "hash_failed", ("hash-object", "badhex"): "hash_failed",
}
NAMES = (b"f", b'q"\n', b"\xc3\xa9", b"sp ace ")


def _dst_sha1(data: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def _dst_realize(top: bytes, raw: bytes, mode: str, state: str, original: bytes) -> None:
    path = top + b"/" + raw
    if state == "beyond_link":
        outside = top + b".outside/" + raw.partition(b"/")[0]
        os.makedirs(outside)
        os.symlink(outside, os.path.dirname(path))
        path, state = outside + b"/" + os.path.basename(path), "clean"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if state == "missing":
        return
    body = original + (b"!" if state == "modified" else b"")
    if mode == "160000" and state != "swap":
        os.mkdir(path)
    elif mode != "160000" and (mode == "120000") != (state == "swap"):
        os.symlink(body, path)
    else:
        Path(os.fsdecode(path)).write_bytes(body)


class _FakeSeat:
    def __init__(self, rng: random.Random, top: Path, seed: int, index: int) -> None:
        self.top = top
        self.sparse = rng.random() < 0.5
        self.config = b"true\n" if self.sparse else rng.choice((b"", b"false\n"))
        cycle = index == 0 and seed % 3 == 0
        self.fault = sorted(FAULTS)[seed // 3 % len(FAULTS)] if cycle else rng.choice(sorted(FAULTS)) if rng.random() < 0.3 else None
        self.expected: dict[bytes, str] = {}
        self.pending: set[bytes] = set()
        records = [self._entry(rng, b"%s%d-%d" % (rng.choice(NAMES), seed, number)) for number in range(rng.randint(1, 6))]
        if rng.random() < 0.3:
            records.append(b"h 100644 " + b"0" * 40 + b" 2\tzz-conflict")
        records.sort(key=lambda record: record.partition(b"\t")[2])
        self.listing = b"".join(record + b"\0" for record in records)

    def _entry(self, rng: random.Random, name: bytes) -> bytes:
        mode = rng.choice(("100644", "100755", "120000", "160000"))
        tag = rng.choice("HhSsH")
        state = rng.choice(("clean", "modified", "missing", "swap", "beyond_link"))
        raw = b"d-" + name + b"/" + name if state == "beyond_link" or rng.random() < 0.4 else name
        original = b"body-" + name
        _dst_realize(os.fsencode(self.top), raw, mode, state, original)
        if tag != "H":
            absent = "sparse_omitted" if tag in "Ss" and self.sparse else "missing"
            status = absent if state in ("missing", "beyond_link") else "type_changed" if state == "swap" else state
            status = "unverifiable" if mode == "160000" and status in ("clean", "modified") else status
            self.expected[raw] = status
            if mode in REGULAR_MODES and status in ("clean", "modified"):
                self.pending.add(raw)
        oid = "1" * 40 if mode == "160000" else _dst_sha1(original)
        return b"%s %s %s 0\t%s" % (tag.encode(), mode.encode(), oid.encode(), raw)

    def listing_out(self, kind: str | None) -> bytes:
        return {"garbled": self.listing + b"zz\0", "unterminated": self.listing[:-1]}.get(kind or "", self.listing)


class _FakeGit:
    def __init__(self, seats: Sequence[_FakeSeat]) -> None:
        self.seats = {seat.top: seat for seat in seats}
        self.calls = 0

    def __call__(self, args: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float, data: bytes | None) -> Completed:
        assert env["LC_ALL"] == "C" and env["GIT_OPTIONAL_LOCKS"] == "0" and 0 < timeout <= MAX_TIMEOUT
        self.calls += 1
        assert self.calls <= 4 * MAX_SEATS
        seat, command = self.seats[cwd], args[0]
        assert (data is None) == (command != "hash-object")
        kind = seat.fault[1] if seat.fault is not None and seat.fault[0] == command else None
        if kind == "timeout":
            raise subprocess.TimeoutExpired(list(args), timeout)
        if kind == "oserror":
            raise FileNotFoundError("git")
        if kind == "exit":
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: injected\n")
        if command == "rev-parse":
            return subprocess.CompletedProcess(args, 0, os.fsencode(seat.top) + b"\n", b"")
        if command == "config":
            stdout = b"maybe\n" if kind == "garbled" else seat.config
            return subprocess.CompletedProcess(args, 0 if stdout else 1, stdout, b"")
        if command == "ls-files":
            return subprocess.CompletedProcess(args, 0, seat.listing_out(kind), b"")
        assert command == "hash-object" and data is not None
        quoted = {_quote(raw): raw for raw in seat.pending}
        raws = [quoted[line] for line in data.split(b"\n")[:-1]]
        assert data.endswith(b"\n") and len(raws) == len(seat.pending) and set(raws) == seat.pending
        outputs = [_dst_sha1(Path(os.fsdecode(os.fsencode(seat.top) + b"/" + raw)).read_bytes()) for raw in raws]
        outputs = outputs[:-1] if kind == "short" else ["xyz", *outputs[1:]] if kind == "badhex" else outputs
        return subprocess.CompletedProcess(args, 0, "".join(oid + "\n" for oid in outputs).encode(), b"")


def _dst_reason(seat: _FakeSeat | None, policy: Policy) -> str:
    if seat is None:
        return "missing_dir"
    command, kind = seat.fault or ("", "")
    if command in ("rev-parse", "config") or (command, kind) == ("ls-files", "exit"):
        return FAULTS[(command, kind)]
    if seat.listing_out(kind if command == "ls-files" else None).count(b"\0") > policy.max_entries:
        return "index_too_large"
    if command == "ls-files" or (command == "hash-object" and seat.pending):
        return FAULTS[(command, kind)]
    return "ok"


def _dst_check(report: Mapping[str, Any], fakes: Mapping[Path, _FakeSeat], policy: Policy) -> None:
    for row in report["seats"]:
        seat = fakes.get(Path(row["dir"]))
        reason = _dst_reason(seat, policy)
        assert row["reason"] == reason, (row, reason)
        if seat is None or reason != "ok":
            assert not row["ok"] and not row["paths"] and row["masked_count"] == 0
            continue
        expected = {raw.decode("utf-8", "backslashreplace"): status for raw, status in seat.expected.items()}
        assert {path["path"]: path["status"] for path in row["paths"]} == expected, (row, expected)
        for path in row["paths"]:
            sparse_fail = policy.forbid_sparse and path["status"] == "sparse_omitted"
            assert path["fails"] == (path["status"] in HIDDEN or policy.forbid_masks or sparse_fail)
        assert row["sparse_checkout"] == seat.sparse
        assert row["ok"] == (not any(path["fails"] for path in row["paths"]))
    assert report["failed_paths"] == sum(row["failed_paths"] for row in report["seats"])
    assert report["ok"] == all(row["ok"] for row in report["seats"])


def _dst_seeds(root: Path) -> None:
    reasons, statuses = set[str](), set[str]()
    for seed in DST_SEEDS:
        rng = random.Random(seed)
        fakes, seats = list[_FakeSeat](), list[Seat]()
        for index in range(rng.randint(1, 4)):
            top = root / f"seed{seed}" / f"s{index}"
            seats.append((f"s{index}", top))
            if index == 0 or rng.random() >= 0.15:
                top.mkdir(parents=True)
                fakes.append(_FakeSeat(rng, top, seed, index))
        policy = Policy(1.0, rng.choice((DEFAULT_MAX_ENTRIES, 3, 6)), rng.random() < 0.2, rng.random() < 0.3)
        report = build_report(seats, {"PATH": "/usr/bin"}, policy, _FakeGit(fakes))
        again = build_report(seats, {"PATH": "/usr/bin"}, policy, _FakeGit(fakes))
        assert canon(report) == canon(again) and format_text(report) == format_text(again)
        _dst_check(report, {seat.top: seat for seat in fakes}, policy)
        reasons |= {row["reason"] for row in report["seats"]}
        statuses |= {path["status"] for row in report["seats"] for path in row["paths"]}
    assert reasons == REASONS, sorted(REASONS - reasons)
    assert statuses == set(STATUSES), sorted(set(STATUSES) - statuses)


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = action()
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_repo(path: Path, files: Mapping[bytes, bytes], env: Mapping[str, str]) -> None:
    run_git(("init", "-q", str(path)), env=env, timeout=10.0)
    for raw, body in files.items():
        target = os.fsencode(path) + b"/" + raw
        os.makedirs(os.path.dirname(target), exist_ok=True)
        Path(os.fsdecode(target)).write_bytes(body)
    os.symlink(b"a.txt", os.fsencode(path) + b"/link")
    run_git(("add", "-A", "."), cwd=path, env=env, timeout=10.0)
    run_git(("commit", "-q", "-m", "seed"), cwd=path, env=env, timeout=10.0)


def _dst_real_setup(root: Path, env: Mapping[str, str]) -> tuple[Path, Path]:
    alpha, beta = root / "alpha", root / "beta"
    odd = b'odd"\nname'
    _dst_repo(alpha, {b"a.txt": b"a\n", b"c.txt": b"c\n", b"sub/d.txt": b"d\n", odd: b"o\n"}, env)
    for flag, raw in (("--assume-unchanged", b"a.txt"), ("--assume-unchanged", b"c.txt"),
                      ("--skip-worktree", b"sub/d.txt"), ("--skip-worktree", b"link"), ("--assume-unchanged", odd)):
        run_git(("update-index", flag, "--", os.fsdecode(raw)), cwd=alpha, env=env, timeout=10.0)
    (alpha / "a.txt").write_bytes(b"A\n")
    (alpha / "sub" / "d.txt").unlink()
    (alpha / "link").unlink()
    (alpha / "link").symlink_to("c.txt")
    Path(os.fsdecode(os.fsencode(alpha) + b"/" + odd)).write_bytes(b"changed\n")
    _dst_repo(beta, {b"keep/x.txt": b"x\n", b"gone/y.txt": b"y\n", b"top.txt": b"t\n"}, env)
    run_git(("sparse-checkout", "set", "keep"), cwd=beta, env=env, timeout=10.0)
    run_git(("update-index", "--assume-unchanged", "--", "top.txt"), cwd=beta, env=env, timeout=10.0)
    assert not (beta / "gone").exists() and (beta / "top.txt").is_file()
    return alpha, beta


def _dst_real(root: Path) -> None:
    env = {**git_env(SEED_NAME, SEED_EMAIL), "GIT_CEILING_DIRECTORIES": str(root)}
    alpha, beta = _dst_real_setup(root, env)
    indexes = [(repo / ".git" / "index").read_bytes() for repo in (alpha, beta)]
    target = root / "out" / "report.json"
    argv = ("--json", "--strict", "--out", str(target), f"--seat=alpha={alpha / 'sub'}", f"--seat=beta={beta}")
    code, output, errors = _capture(lambda: _run_cli(argv, env, _git))
    report = json.loads(text := target.read_text(encoding="utf-8"))
    assert code == 1 and not output and not errors and text == canon(report) + "\n"
    rows = {row["seat"]: {path["path"]: path["status"] for path in row["paths"]} for row in report["seats"]}
    assert rows["alpha"] == {"a.txt": "modified", "c.txt": "clean", "sub/d.txt": "missing",
                             "link": "modified", 'odd"\nname': "modified"}, rows
    assert rows["beta"] == {"gone/y.txt": "sparse_omitted", "top.txt": "clean"}, rows
    assert [(row["sparse_checkout"], row["ok"]) for row in report["seats"]] == [(False, False), (True, True)]
    assert report["hidden_changes"] == 4 and report["sparse_omissions"] == 1
    assert indexes == [(repo / ".git" / "index").read_bytes() for repo in (alpha, beta)]
    code, output, errors = _capture(lambda: _run_cli(("--seat", f"beta={beta}", "--strict"), env, _git))
    assert code == 0 and not errors and output.startswith("Masked index check: PASS (1 seats, 2 masked paths")
    assert "ok sparse_omitted [skip-worktree]" in output
    for flag, failed in (("--forbid-sparse", 1), ("--forbid-masks", 2)):
        code, output, errors = _capture(lambda flag=flag: _run_cli(("--json", "--strict", flag, "--seat", f"b={beta}"), env, _git))
        assert code == 1 and not errors and json.loads(output)["failed_paths"] == failed
    (root / "plain").mkdir()
    code, output, errors = _capture(lambda: _run_cli(("--json", "--seat", f"p={root / 'plain'}"), env, _git))
    assert code == 0 and json.loads(output)["seats"][0]["reason"] == "not_a_worktree"


def _dst_units() -> None:
    assert _quote(b'q"\\\n\xff') == b'"q\\"\\\\\\012\\377"'
    assert _blob_oid(b"", 40) == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
    assert _blob_oid(b"", 64) == "473a0f4c3be8a93681a267e3b1e9a7dcda1185436fe141f7749120a303721813"
    assert not any(_valid_path(bad) for bad in (b"", b"/a", b"a//b", b"./a", b"a/../b", b".git/config", b"a/"))
    oid = b"0" * 40
    listing = b"h 100644 " + oid + b" 0\ta\0S 120000 " + oid + b" 0\tb\0H 100644 " + oid + b" 0\tc\0"
    parsed = _parse_listing(listing, 3)
    assert not isinstance(parsed, str) and parsed[1] == 3 and [entry.path for entry in parsed[0]] == [b"a", b"b"]
    assert _parse_listing(listing, 2) == "index_too_large" and _parse_listing(b"", 1) == ([], 0)
    assert _parse_listing(b"h 100644 " + oid + b" 0\t../x\0", 4) == "malformed_listing"


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and not errors and all(flag in output for flag in ("--json", "--strict", "--out", "--forbid-sparse"))
    bad = (("--seat", "noequals"), ("--seat", "=dir"), ("--timeout", "0"), ("--timeout", "nan"),
           ("--max-entries", "0"), ("--max-entries", "x"), ("--seat", f"a={root}", "--seat", f"a={root}"))
    for argv in bad:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and not output and "error:" in errors, argv
    blocked = root / "file"
    blocked.write_text("x", encoding="utf-8")
    argv = ("--seat", f"a={root / 'absent'}", "--out", str(blocked / "report.json"))
    code, output, errors = _capture(lambda: _run_cli(argv, {}, _FakeGit(())))
    assert code == 2 and not output and "error:" in errors
    code, output, errors = _capture(lambda: _run_cli(("--strict", "--seat", f"a={root / 'absent'}"), {}, _FakeGit(())))
    assert code == 1 and not errors and "a: missing_dir;" in output
    assert build_parser().parse_args([]) == argparse.Namespace(
        seat=[], forbid_masks=False, forbid_sparse=False, max_entries=DEFAULT_MAX_ENTRIES,
        timeout=DEFAULT_TIMEOUT, json=False, strict=False, out=None)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_units()
    with tempfile.TemporaryDirectory(prefix="masked-index-check-dst-", dir=root) as raw:
        scratch = Path(raw)
        _dst_seeds(scratch / "fake")
        _dst_real(scratch / "real")
        (scratch / "cli").mkdir()
        _dst_cli(scratch / "cli")


if __name__ == "__main__":
    raise SystemExit(main())
