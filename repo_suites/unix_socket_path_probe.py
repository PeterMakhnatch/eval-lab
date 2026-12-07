from __future__ import annotations

import argparse
import errno
import json
import os
import random
import socket
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

SCHEMA = 1
MAX_SOCKETS = 64
MAX_ADDRESS = 4096
MAX_ATTEMPTS = 4
TOKEN_CHARS = 16
SUN_PATH_BYTES = 104 if sys.platform == "darwin" or "bsd" in sys.platform else 108
HOST_LIMIT = SUN_PATH_BYTES - 1
DEFAULT_ALIAS_DIR = "/tmp"
ALIAS_PREFIX = "usp-"
ALIAS_LINK = "d"
PROBE_SUFFIX = ".unix-socket-path-probe"
SHORT_NAME_BYTES = 1 + TOKEN_CHARS + len(PROBE_SUFFIX)
BIND_OUTCOMES = ("bound", "too_long", "refused", "missing", "collision", "failed")
DIRECTORIES = {"bound": "accepts", "refused": "refuses", "missing": "missing"}
STATUSES = {
    ("accepts", False): "ok", ("accepts", True): "address_too_long",
    ("refuses", False): "directory_refused", ("refuses", True): "too_long_and_refused",
    ("missing", False): "parent_missing", ("missing", True): "parent_missing",
    ("unknown", False): "probe_failed", ("unknown", True): "probe_failed",
}
CAUSES = ("read_only_fs", "mode_bits", "policy_denied", "sockets_unsupported", "no_space")
REFUSAL_CAUSES = {
    errno.EROFS: "read_only_fs", errno.EOPNOTSUPP: "sockets_unsupported",
    errno.ENOTSUP: "sockets_unsupported", errno.ENOSPC: "no_space", errno.EDQUOT: "no_space",
}
DST_SEEDS = (3, 42, 31337)
DST_GROUP = 3
DST_LIMITS = (103, 107)
DST_POLICY_LIMIT = 64
DST_ALIAS_DIR = "/a"
DST_BASE_BYTES = 26
DST_EXPECTED: dict[str, tuple[str, str | None]] = {
    "none": ("accepts", None), "read_only": ("refuses", "read_only_fs"),
    "mode_bits": ("refuses", "mode_bits"), "policy_denied": ("refuses", "policy_denied"),
    "node_unsupported": ("refuses", "sockets_unsupported"),
    "op_unsupported": ("refuses", "sockets_unsupported"), "no_space": ("refuses", "no_space"),
    "missing": ("missing", None), "not_directory": ("missing", None),
    "io_error": ("unknown", None), "collision_once": ("accepts", None),
    "collision_always": ("unknown", None), "cleanup_denied": ("accepts", None),
    "alias_denied": ("accepts", None), "unalias_denied": ("accepts", None),
}
DST_FAULTS = tuple(sorted(DST_EXPECTED))
DST_BIND_ERRORS = {
    "read_only": errno.EROFS, "mode_bits": errno.EACCES, "policy_denied": errno.EACCES,
    "node_unsupported": errno.EPERM, "op_unsupported": errno.EOPNOTSUPP,
    "no_space": errno.ENOSPC, "missing": errno.ENOENT, "not_directory": errno.ENOTDIR,
    "io_error": errno.EIO, "collision_always": errno.EADDRINUSE,
}
DST_NAMES = {
    "short": "hub.sock", "tiny": "s", "long_name": "n" * 130 + ".sock",
    "multibyte": "ü" * 50 + ".sock",
}
DST_SHAPES = (*sorted(DST_NAMES), "edge", "edge_over", "long_dir")
DST_OCCUPIED = b"occupied\n"


class Probe(TypedDict):
    socket: str
    parent: str
    address_bytes: int
    address_chars: int
    limit_bytes: int
    over_bytes: int
    status: str
    address: str
    directory: str
    cause: str | None
    errno: str | None
    full_bind: str
    short_bind: str | None
    parent_writable: bool
    cleaned: bool


class Attempt(NamedTuple):
    outcome: str
    cause: str | None
    errno: str | None
    cleaned: bool


class Ops(NamedTuple):
    token: Callable[[], str]
    writable: Callable[[str], bool]
    alias: Callable[[str, str], str]
    unalias: Callable[[str], None]
    bind: Callable[[bytes], None]
    remove: Callable[[bytes], None]


def _limit(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer in [1, {MAX_ADDRESS}]") from exc
    if not 1 <= value <= MAX_ADDRESS:
        raise argparse.ArgumentTypeError(f"must be an integer in [1, {MAX_ADDRESS}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.unix_socket_path_probe",
        description="Bind disposable sockets in the parent directory of each planned Unix "
        "socket pathname and tell an address that is too long in bytes from a directory that "
        "refuses socket creation.",
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or probe error.",
    )
    parser.add_argument("--socket", dest="sockets", action="append", required=True, metavar="PATH",
                        help="planned socket pathname, measured exactly as spelled (repeatable)")
    parser.add_argument("--limit-bytes", type=_limit, default=HOST_LIMIT, metavar="N",
                        help="longest address in bytes that the target platform accepts "
                        f"(default: {HOST_LIMIT} on this host)")
    parser.add_argument("--alias-dir", default=DEFAULT_ALIAS_DIR, metavar="PATH",
                        help="short writable directory for the temporary symlink that reaches "
                        f"a parent whose spelling is too long (default: {DEFAULT_ALIAS_DIR})")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any socket fails")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _random_token() -> str:
    return os.urandom(TOKEN_CHARS // 2).hex()


def _writable(directory: str) -> bool:
    return os.access(directory, os.W_OK | os.X_OK)


def _alias(alias_dir: str, directory: str) -> str:
    holder = tempfile.mkdtemp(prefix=ALIAS_PREFIX, dir=alias_dir)
    link = os.path.join(holder, ALIAS_LINK)
    try:
        os.symlink(os.path.abspath(directory), link)
    except OSError:
        os.rmdir(holder)
        raise
    return link


def _unalias(link: str) -> None:
    os.unlink(link)
    os.rmdir(os.path.dirname(link))


def _bind(address: bytes) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.bind(address)


REAL_OPS = Ops(_random_token, _writable, _alias, _unalias, _bind, os.unlink)


def _errno_name(exc: OSError) -> str | None:
    return None if exc.errno is None else errno.errorcode.get(exc.errno, "UNKNOWN")


def _classify(exc: OSError, writable: bool) -> tuple[str, str | None]:
    code = exc.errno
    if code == errno.ENAMETOOLONG or (code is None and "too long" in str(exc)):
        return "too_long", None
    if code in (errno.ENOENT, errno.ENOTDIR):
        return "missing", None
    if code == errno.EADDRINUSE:
        return "collision", None
    if code == errno.EACCES:
        return "refused", "policy_denied" if writable else "mode_bits"
    if code == errno.EPERM:
        return "refused", "sockets_unsupported" if writable else "mode_bits"
    cause = REFUSAL_CAUSES.get(code or 0)
    return ("failed", None) if cause is None else ("refused", cause)


def _disposable(token: str, size: int) -> bytes:
    assert token.isascii() and token.isalnum() and len(token) == TOKEN_CHARS, token
    stem = token if size == 1 else "." + token
    name = (stem + PROBE_SUFFIX).ljust(size, "x")[:size].encode("ascii")
    assert len(name) == size and name not in (b".", b"..")
    return name


def _cleaned[T](action: Callable[[T], None], target: T) -> bool:
    try:
        action(target)
    except OSError:
        return False
    return True


def _attempt(ops: Ops, prefix: bytes, size: int, writable: bool) -> Attempt:
    assert 0 < size <= MAX_ADDRESS and (not prefix or prefix.endswith(b"/"))
    for _ in range(MAX_ATTEMPTS):
        target = prefix + _disposable(ops.token(), size)
        try:
            ops.bind(target)
        except OSError as exc:
            outcome, cause = _classify(exc, writable)
            if outcome != "collision":
                return Attempt(outcome, cause, _errno_name(exc), True)
        else:
            return Attempt("bound", None, None, _cleaned(ops.remove, target))
    return Attempt("collision", None, errno.errorcode[errno.EADDRINUSE], True)


def _short_attempt(ops: Ops, alias_dir: str, parent: str, writable: bool) -> Attempt:
    try:
        link = ops.alias(alias_dir, parent)
    except OSError as exc:
        return Attempt("alias_failed", None, _errno_name(exc), True)
    result = _attempt(ops, os.fsencode(link) + b"/", SHORT_NAME_BYTES, writable)
    return result._replace(cleaned=_cleaned(ops.unalias, link) and result.cleaned)


def _checked(row: Probe) -> Probe:
    fits, accepts = row["address"] == "fits", row["directory"] == "accepts"
    assert row["status"] == STATUSES[row["directory"], not fits], row
    assert (row["status"] == "ok") == (fits and accepts), row
    assert row["cause"] in (CAUSES if row["directory"] == "refuses" else (None,)), row
    assert not accepts or row["errno"] is None, row
    assert row["full_bind"] in BIND_OUTCOMES, row
    assert (row["short_bind"] is None) == (row["full_bind"] != "too_long"), row
    assert row["short_bind"] in (None, "alias_failed", *BIND_OUTCOMES), row
    assert fits == (row["full_bind"] != "too_long" and row["over_bytes"] == 0), row
    assert 0 < row["address_chars"] <= row["address_bytes"] <= MAX_ADDRESS, row
    assert row["over_bytes"] == max(0, row["address_bytes"] - row["limit_bytes"]), row
    return row


def probe_socket(raw: str, limit: int, alias_dir: str, ops: Ops) -> Probe:
    assert 1 <= limit <= MAX_ADDRESS and alias_dir
    address = os.fsencode(raw)
    size = len(os.fsencode(os.path.basename(raw)))
    assert 0 < size <= len(address) <= MAX_ADDRESS
    parent = os.path.dirname(raw) or "."
    writable = ops.writable(parent)
    full = _attempt(ops, address[: len(address) - size], size, writable)
    short = _short_attempt(ops, alias_dir, parent, writable) if full.outcome == "too_long" else None
    decided = full if short is None else short
    too_long = full.outcome == "too_long" or len(address) > limit
    directory = DIRECTORIES.get(decided.outcome, "unknown")
    row: Probe = {
        "socket": raw, "parent": parent, "address_bytes": len(address),
        "address_chars": len(raw), "limit_bytes": limit,
        "over_bytes": max(0, len(address) - limit), "status": STATUSES[directory, too_long],
        "address": "too_long" if too_long else "fits", "directory": directory,
        "cause": decided.cause, "errno": decided.errno, "full_bind": full.outcome,
        "short_bind": None if short is None else short.outcome, "parent_writable": writable,
        "cleaned": full.cleaned and (short is None or short.cleaned),
    }
    return _checked(row)


def _validated(sockets: Sequence[str]) -> list[str]:
    if not 0 < len(sockets) <= MAX_SOCKETS:
        raise ValueError(f"expected 1 to {MAX_SOCKETS} socket pathnames, got {len(sockets)}")
    planned: list[str] = []
    for raw in sockets:
        if not raw or "\0" in raw:
            raise ValueError("socket pathname is empty or holds a NUL byte")
        if os.path.basename(raw) in ("", ".", ".."):
            raise ValueError(f"socket pathname has no file name: {raw}")
        if len(os.fsencode(raw)) > MAX_ADDRESS:
            raise ValueError(f"socket pathname exceeds {MAX_ADDRESS} bytes")
        if raw in planned:
            raise ValueError(f"duplicate socket pathname: {raw}")
        planned.append(raw)
    assert len(planned) == len(sockets)
    return planned


def build_report(
    sockets: Sequence[str], limit_bytes: int = HOST_LIMIT, alias_dir: str = DEFAULT_ALIAS_DIR,
    ops: Ops = REAL_OPS,
) -> dict[str, Any]:
    if type(limit_bytes) is not int or not 1 <= limit_bytes <= MAX_ADDRESS:
        raise ValueError(f"limit must be an integer in [1, {MAX_ADDRESS}]: {limit_bytes}")
    if not alias_dir or "\0" in alias_dir:
        raise ValueError("alias directory is empty or holds a NUL byte")
    rows = [probe_socket(raw, limit_bytes, alias_dir, ops) for raw in _validated(sockets)]
    findings = sum(row["status"] != "ok" or not row["cleaned"] for row in rows)
    assert 0 <= findings <= len(rows)
    return {"schema": SCHEMA, "limit_bytes": limit_bytes, "sockets": rows,
            "finding_count": findings, "ok": findings == 0}


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Unix socket path probe: sockets={len(report['sockets'])} "
        f"limit_bytes={report['limit_bytes']} findings={report['finding_count']} {verdict}"
    ]
    for row in report["sockets"]:
        lines.append(
            f"{ascii(row['socket'])}: {row['status']} address={row['address']} "
            f"bytes={row['address_bytes']} chars={row['address_chars']} "
            f"over_bytes={row['over_bytes']} directory={row['directory']} "
            f"cause={row['cause'] or '-'} errno={row['errno'] or '-'} "
            f"full_bind={row['full_bind']} short_bind={row['short_bind'] or '-'} "
            f"parent_writable={row['parent_writable']} cleaned={row['cleaned']}"
        )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def _execute(args: argparse.Namespace, ops: Ops) -> int:
    return _emit(args, build_report(args.sockets, args.limit_bytes, args.alias_dir, ops))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, REAL_OPS)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


class _FakeWorld:
    def __init__(self, faults: Mapping[str, str], limit: int, seed: int) -> None:
        assert all(fault in DST_EXPECTED for fault in faults.values())
        self.faults = dict(faults)
        self.limit = limit
        self.rng = random.Random(seed)
        self.aliases: dict[str, str] = {}
        self.bound: set[bytes] = set()
        self.collided: set[str] = set()
        self.binds = 0
        self.holders = 0

    def ops(self) -> Ops:
        return Ops(self.token, self.writable, self.alias, self.unalias, self.bind, self.remove)

    def token(self) -> str:
        return f"{self.rng.getrandbits(4 * TOKEN_CHARS):0{TOKEN_CHARS}x}"

    def writable(self, directory: str) -> bool:
        return self.faults[directory] != "mode_bits"

    def alias(self, alias_dir: str, directory: str) -> str:
        if self.faults[directory] == "alias_denied":
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), alias_dir)
        self.holders += 1
        link = f"{alias_dir}/{ALIAS_PREFIX}{self.holders}/{ALIAS_LINK}"
        self.aliases[link] = directory
        return link

    def unalias(self, link: str) -> None:
        if self.faults[self.aliases[link]] == "unalias_denied":
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), link)
        del self.aliases[link]

    def directory(self, address: bytes) -> str:
        spelled = os.fsdecode(address.rpartition(b"/")[0])
        return self.aliases.get(spelled, spelled)

    def bind(self, address: bytes) -> None:
        self.binds += 1
        if len(address) > self.limit:
            if self.rng.random() < 0.5:
                raise OSError("AF_UNIX path too long")
            raise OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG))
        directory = self.directory(address)
        fault = self.faults[directory]
        once = fault == "collision_once" and directory not in self.collided
        self.collided.add(directory)
        code = errno.EADDRINUSE if once else DST_BIND_ERRORS.get(fault)
        if code is not None:
            raise OSError(code, os.strerror(code))
        assert address not in self.bound
        self.bound.add(address)

    def remove(self, address: bytes) -> None:
        if self.faults[self.directory(address)] == "cleanup_denied":
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        self.bound.remove(address)


def _dst_address(shape: str, base: str, kernel: int) -> str:
    if shape == "long_dir":
        return f"{base}/{'p' * 120}/hub.sock"
    if shape in DST_NAMES:
        return f"{base}/{DST_NAMES[shape]}"
    assert shape in ("edge", "edge_over"), shape
    return f"{base}/{'e' * (kernel - len(base) - 1 + (shape == 'edge_over'))}"


def _dst_row(row: Mapping[str, Any], raw: str, fault: str, kernel: int, limit: int) -> int:
    size = len(os.fsencode(raw))
    long = size > kernel
    unaliased = long and fault == "alias_denied"
    directory, cause = ("unknown", None) if unaliased else DST_EXPECTED[fault]
    code = errno.EACCES if unaliased else DST_BIND_ERRORS.get(fault)
    name = None if code is None else errno.errorcode[code]
    expected = (STATUSES[directory, long or size > limit], directory, cause, name)
    assert (row["status"], row["directory"], row["cause"], row["errno"]) == expected, (fault, row)
    assert row["address_bytes"] == size and row["address_chars"] == len(raw)
    assert row["over_bytes"] == max(0, size - limit) and row["limit_bytes"] == limit
    assert (row["full_bind"] == "too_long") == long and (row["short_bind"] is not None) == long
    assert (row["short_bind"] == "alias_failed") == unaliased
    assert row["parent_writable"] == (fault != "mode_bits")
    assert row["cleaned"] != (fault == "cleanup_denied" or (long and fault == "unalias_denied"))
    attempts = {"collision_once": 2, "collision_always": MAX_ATTEMPTS}.get(fault, 1)
    return long + (0 if unaliased else attempts)


def _dst_check(
    report: Mapping[str, Any], cases: Sequence[tuple[str, str]], world: _FakeWorld, limit: int
) -> None:
    rows = report["sockets"]
    assert [row["socket"] for row in rows] == [raw for raw, _ in cases]
    binds = sum(
        _dst_row(row, raw, fault, world.limit, limit)
        for row, (raw, fault) in zip(rows, cases, strict=True)
    )
    long = [fault for raw, fault in cases if len(os.fsencode(raw)) > world.limit]
    assert world.binds == binds and world.holders == len(long) - long.count("alias_denied")
    assert len(world.bound) == sum(fault == "cleanup_denied" for _, fault in cases)
    assert len(world.aliases) == long.count("unalias_denied")
    findings = sum(row["status"] != "ok" or not row["cleaned"] for row in rows)
    assert report["finding_count"] == findings and report["ok"] == (findings == 0)
    assert report["limit_bytes"] == limit and report["schema"] == SCHEMA


def _dst_seed(seed: int) -> None:
    rng = random.Random(seed)
    order = [(fault, shape) for fault in DST_FAULTS for shape in DST_SHAPES]
    rng.shuffle(order)
    for start in range(0, len(order), DST_GROUP):
        kernel = rng.choice(DST_LIMITS)
        limit = rng.choice((kernel, DST_POLICY_LIMIT))
        cases = [
            (_dst_address(shape, f"/sim/{seed}/{start + index}", kernel), fault)
            for index, (fault, shape) in enumerate(order[start:start + DST_GROUP])
        ]
        faults = {os.path.dirname(raw): fault for raw, fault in cases}
        assert len(faults) == len(cases)
        renders = []
        for _ in range(2):
            world = _FakeWorld(faults, kernel, seed * 1_000 + start)
            report = build_report([raw for raw, _ in cases], limit, DST_ALIAS_DIR, world.ops())
            _dst_check(report, cases, world, limit)
            renders.append(canon(report))
        assert renders[0] == renders[1]


def _dst_bytes(seed: int) -> None:
    raw = _dst_address("multibyte", "/sim/bytes", DST_LIMITS[0])
    for kernel in DST_LIMITS:
        world = _FakeWorld({"/sim/bytes": "none"}, kernel, seed)
        row = build_report([raw], kernel, DST_ALIAS_DIR, world.ops())["sockets"][0]
        assert row["address_chars"] <= kernel < row["address_bytes"], row
        assert row["status"] == "address_too_long" and row["directory"] == "accepts", row
        assert row["over_bytes"] == row["address_bytes"] - kernel and row["cleaned"]
    world = _FakeWorld({"/sim/bytes": "read_only"}, DST_LIMITS[1], seed)
    row = build_report([raw], DST_LIMITS[1], "/" + "a" * MAX_ADDRESS, world.ops())["sockets"][0]
    assert row["status"] == "probe_failed" and row["address"] == "too_long", row
    assert row["short_bind"] == "too_long" and row["cleaned"] and not world.aliases, row


def _dst_real(scratch: Path) -> None:
    run = scratch / "run"
    deep = run / ("d" * 60) / ("e" * 60)
    deep.mkdir(parents=True)
    occupied = run / "hub.sock"
    occupied.write_bytes(DST_OCCUPIED)
    fit = HOST_LIMIT - len(os.fsencode(run)) - 1
    assert fit > SHORT_NAME_BYTES, fit
    planned = {
        str(occupied): "ok", str(run / "s"): "ok", str(run / ("f" * fit)): "ok",
        str(run / ("f" * (fit + 1))): "address_too_long",
        str(run / DST_NAMES["multibyte"]): "address_too_long",
        str(deep / "hub.sock"): "address_too_long",
        str(scratch / "absent" / "hub.sock"): "parent_missing",
        str(occupied / "hub.sock"): "parent_missing",
    }
    report = build_report(list(planned), alias_dir=str(scratch))
    for row in report["sockets"]:
        status = planned[row["socket"]]
        assert row["status"] == status and row["cleaned"] and row["parent"], row
        assert row["limit_bytes"] == HOST_LIMIT and row["cause"] is None, row
        assert (row["short_bind"] == "bound") == (status == "address_too_long"), row
        assert (row["full_bind"] == "bound") == (status == "ok"), row
        assert (row["over_bytes"] > 0) == (status == "address_too_long"), row
    rows = {Path(row["socket"]).name: row for row in report["sockets"]}
    assert rows["f" * fit]["address_bytes"] == HOST_LIMIT
    assert rows["f" * (fit + 1)]["over_bytes"] == 1
    multibyte = rows[DST_NAMES["multibyte"]]
    assert multibyte["address_chars"] <= HOST_LIMIT < multibyte["address_bytes"], multibyte
    assert report["finding_count"] == 5 and not report["ok"]
    assert occupied.read_bytes() == DST_OCCUPIED and not any(deep.iterdir())
    assert sorted(entry.name for entry in run.iterdir()) == ["d" * 60, "hub.sock"]
    assert [entry.name for entry in scratch.iterdir()] == ["run"]


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_usage(scratch: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--socket", "--limit-bytes", "--alias-dir", "--strict"))
    good = ("--socket", str(scratch / "run" / "hub.sock"))
    many = [arg for index in range(MAX_SOCKETS + 1) for arg in ("--socket", f"{good[1]}{index}")]
    invalid = (
        (), ("--socket",), ("--socket", ""), ("--socket", "run/"), ("--socket", ".."),
        ("--socket", "/"), ("--socket", "s" * (MAX_ADDRESS + 1)), (*good, *good), many,
        (*good, "--limit-bytes", "0"), (*good, "--limit-bytes", "x"),
        (*good, "--limit-bytes", str(MAX_ADDRESS + 1)), (*good, "--alias-dir", ""),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args(good)
    assert args.out is None and not args.strict and not args.json
    assert args.limit_bytes == HOST_LIMIT and args.alias_dir == DEFAULT_ALIAS_DIR
    assert args.sockets == [good[1]]
    assert [entry.name for entry in scratch.iterdir()] == ["run"]


def _dst_cli(scratch: Path) -> None:
    run = scratch / "run"
    alias = ("--alias-dir", str(scratch))
    good = ("--socket", str(run / "hub.sock"), *alias)
    code, output, errors = _capture(lambda: main((*good, "--json", "--strict")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["ok"]
    target = scratch / "nested" / "probe.json"
    code, output, errors = _capture(lambda: main((*good, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    written = target.read_text(encoding="utf-8")
    assert written == canon(json.loads(written)) + "\n"
    long = ("--socket", str(run / ("n" * 200)), *alias)
    for argv, expected in (((*long,), 0), ((*long, "--strict"), 1),
                           ((*good, "--limit-bytes", "8", "--strict"), 1)):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == expected and errors == "" and "address_too_long" in output, argv
        assert output.startswith("Unix socket path probe") and "FAIL" in output
    for flags, expected in (((), 0), (("--strict",), 1), (("--strict", "--json"), 1)):
        args = build_parser().parse_args(("--socket", "/sim/cli/hub.sock", *flags))
        world = _FakeWorld({"/sim/cli": "read_only"}, DST_LIMITS[1], 99)
        code, output, errors = _capture(lambda args=args, world=world: _execute(args, world.ops()))
        assert code == expected and errors == "" and "directory_refused" in output
        assert "read_only_fs" in output and "EROFS" in output and not world.bound
    assert sorted(entry.name for entry in run.iterdir()) == ["d" * 60, "hub.sock"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in DST_SEEDS:
        _dst_seed(seed)
        _dst_bytes(seed)
    base = root.absolute()
    parent = base if len(os.fsencode(base)) <= DST_BASE_BYTES else Path(DEFAULT_ALIAS_DIR)
    with tempfile.TemporaryDirectory(prefix="usp-dst-", dir=parent) as raw:
        scratch = Path(raw)
        _dst_real(scratch)
        _dst_usage(scratch)
        _dst_cli(scratch)


if __name__ == "__main__":
    raise SystemExit(main())
