from __future__ import annotations

import argparse
import errno
import json
import os
import random
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

SCHEMA = 1
MAX_OUTPUTS = 64
MAX_ENTRIES = 4096
MAX_PAYLOAD = 1 << 20
DEFAULT_PAYLOAD = 64
PROBE_PREFIX = ".artifact-rename-probe-"
STATUSES = (
    "ok", "staging_failed", "name_collision", "cross_device", "permission_denied",
    "rename_failed", "verify_failed",
)
CAUSES = {
    "cross_device": ("different_device", "mount_boundary"),
    "permission_denied": ("read_only_fs", "output_mode_bits", "policy_denied"),
}
ERRNO_STATUSES = ("staging_failed", "cross_device", "permission_denied", "rename_failed")
DST_SEEDS = (3, 11, 42, 2024, 31337)
DST_STEPS = 16
DST_EXPECTED: dict[str, tuple[str, str | None, str | None]] = {
    "none": ("ok", None, None), "collision": ("name_collision", None, None),
    "staging_denied": ("staging_failed", None, "EACCES"),
    "staging_full": ("staging_failed", None, "ENOSPC"),
    "cross_device": ("cross_device", "different_device", "EXDEV"),
    "mount_boundary": ("cross_device", "mount_boundary", "EXDEV"),
    "output_mode": ("permission_denied", "output_mode_bits", "EACCES"),
    "policy_denied": ("permission_denied", "policy_denied", "EPERM"),
    "read_only": ("permission_denied", "read_only_fs", "EROFS"),
    "rename_io": ("rename_failed", None, "EIO"), "verify_mismatch": ("verify_failed", None, None),
    "cleanup_denied": ("ok", None, None), "clobber": ("ok", None, None),
}
DST_FAULTS = tuple(sorted(DST_EXPECTED))
DST_RENAME_ERRORS = {
    "cross_device": errno.EXDEV, "mount_boundary": errno.EXDEV, "output_mode": errno.EACCES,
    "policy_denied": errno.EPERM, "read_only": errno.EROFS, "rename_io": errno.EIO,
}
DST_UNRENAMED = ("staging_denied", "staging_full", "collision")
DST_ARTIFACTS = ("artifact-0.bin", "artifact-1.bin")
DST_COLLISION = b"existing artifact\n"

Snapshot = tuple[tuple[str, int, int, int, int, int], ...]


class Probe(TypedDict):
    staging: str
    output: str
    probe: str
    status: str
    cause: str | None
    errno: str | None
    same_device: bool | None
    output_writable: bool
    verified: bool
    cleaned: bool
    artifacts_unchanged: bool | None


class Ops(NamedTuple):
    token: Callable[[], str]
    device: Callable[[Path], int | None]
    writable: Callable[[Path], bool]
    exists: Callable[[Path], bool]
    snapshot: Callable[[Path, str], Snapshot | None]
    write: Callable[[Path, bytes], None]
    rename: Callable[[Path, Path], None]
    read: Callable[[Path], bytes]
    remove: Callable[[Path], None]


def _payload_size(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer in [1, {MAX_PAYLOAD}]") from exc
    if not 1 <= value <= MAX_PAYLOAD:
        raise argparse.ArgumentTypeError(f"must be an integer in [1, {MAX_PAYLOAD}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.artifact_rename_probe",
        description="Rename a disposable file from a staging directory into each output "
        "directory and tell a cross-device failure from a permission denial without touching "
        "existing artifacts.",
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or probe error.",
    )
    parser.add_argument("--staging", type=Path, required=True, metavar="PATH",
                        help="staging directory that receives the disposable file")
    parser.add_argument("--output", dest="outputs", action="append", type=Path, required=True,
                        metavar="PATH", help="output directory to rename into (repeatable)")
    parser.add_argument("--bytes", dest="payload_bytes", type=_payload_size,
                        default=DEFAULT_PAYLOAD, metavar="N",
                        help=f"disposable file size, in [1, {MAX_PAYLOAD}] (default: {DEFAULT_PAYLOAD})")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any pair fails")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _random_token() -> str:
    return os.urandom(8).hex()


def _device(path: Path) -> int | None:
    try:
        return os.stat(path).st_dev
    except OSError:
        return None


def _writable(path: Path) -> bool:
    return os.access(path, os.W_OK | os.X_OK)


def _snapshot(directory: Path, excluded: str) -> Snapshot | None:
    rows: list[tuple[str, int, int, int, int, int]] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name == excluded:
                    continue
                if len(rows) >= MAX_ENTRIES:
                    return None
                info = entry.stat(follow_symlinks=False)
                stamp = (info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                rows.append((entry.name, *stamp))
    except OSError:
        return None
    return tuple(sorted(rows))


def _write_disposable(path: Path, payload: bytes) -> None:
    assert path.is_absolute() and 0 < len(payload) <= MAX_PAYLOAD
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
    except OSError:
        path.unlink(missing_ok=True)
        raise


def _read_back(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(MAX_PAYLOAD + 1)


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)


REAL_OPS = Ops(_random_token, _device, _writable, os.path.lexists, _snapshot, _write_disposable,
               os.rename, _read_back, _remove)


def _errno_name(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, "UNKNOWN")


def _classify_rename(
    exc: OSError, same_device: bool | None, writable: bool
) -> tuple[str, str | None]:
    if exc.errno == errno.EXDEV:
        return "cross_device", "mount_boundary" if same_device else "different_device"
    if exc.errno == errno.EROFS:
        return "permission_denied", "read_only_fs"
    if exc.errno in (errno.EACCES, errno.EPERM):
        return "permission_denied", "policy_denied" if writable else "output_mode_bits"
    return "rename_failed", None


def _checked(row: Probe) -> Probe:
    status = row["status"]
    assert status in STATUSES, status
    assert row["cause"] in CAUSES.get(status, (None,)), row
    assert row["verified"] == (status == "ok"), row
    assert status == "verify_failed" or (row["errno"] is not None) == (status in ERRNO_STATUSES)
    assert status != "name_collision" or row["cleaned"] and row["artifacts_unchanged"] is None
    assert row["probe"].startswith(PROBE_PREFIX)
    return row


def _cleaned(ops: Ops, path: Path) -> bool:
    try:
        ops.remove(path)
    except OSError:
        return False
    return True


def _new_row(staging: Path, output: Path, name: str, ops: Ops) -> Probe:
    staging_device, output_device = ops.device(staging), ops.device(output)
    unknown = staging_device is None or output_device is None
    return {
        "staging": str(staging), "output": str(output), "probe": name,
        "status": "staging_failed", "cause": None, "errno": None,
        "same_device": None if unknown else staging_device == output_device,
        "output_writable": ops.writable(output), "verified": False, "cleaned": True,
        "artifacts_unchanged": None,
    }


def _move(row: Probe, ops: Ops, source: Path, target: Path, payload: bytes) -> None:
    try:
        ops.rename(source, target)
    except OSError as exc:
        status, cause = _classify_rename(exc, row["same_device"], row["output_writable"])
        row["status"], row["cause"], row["errno"] = status, cause, _errno_name(exc)
        row["cleaned"] = _cleaned(ops, source)
        return
    try:
        row["verified"] = ops.read(target) == payload
    except OSError as exc:
        row["errno"] = _errno_name(exc)
    row["status"] = "ok" if row["verified"] else "verify_failed"
    row["cleaned"] = _cleaned(ops, target)


def probe_pair(staging: Path, output: Path, payload_bytes: int, ops: Ops) -> Probe:
    assert staging.is_absolute() and output.is_absolute() and staging != output
    assert 1 <= payload_bytes <= MAX_PAYLOAD
    token = ops.token()
    assert token.isascii() and token.isalnum() and 0 < len(token) <= 64
    name = f"{PROBE_PREFIX}{token}.tmp"
    source, target = staging / name, output / name
    row = _new_row(staging, output, name, ops)
    if ops.exists(source) or ops.exists(target):
        row["status"] = "name_collision"
        return _checked(row)
    before = (ops.snapshot(staging, name), ops.snapshot(output, name))
    payload = (token.encode("ascii") * (payload_bytes // len(token) + 1))[:payload_bytes]
    assert len(payload) == payload_bytes
    try:
        ops.write(source, payload)
    except OSError as exc:
        row["errno"] = _errno_name(exc)
    else:
        _move(row, ops, source, target, payload)
    after = (ops.snapshot(staging, name), ops.snapshot(output, name))
    measured = None not in before and None not in after
    row["artifacts_unchanged"] = before == after if measured else None
    return _checked(row)


def _resolve(staging: Path, outputs: Sequence[Path]) -> tuple[Path, list[Path]]:
    if not 0 < len(outputs) <= MAX_OUTPUTS:
        raise ValueError(f"expected 1 to {MAX_OUTPUTS} output directories, got {len(outputs)}")
    base = staging.absolute()
    if not base.is_dir():
        raise ValueError(f"staging is not a directory: {staging}")
    resolved: list[Path] = []
    for output in outputs:
        absolute = output.absolute()
        if not absolute.is_dir():
            raise ValueError(f"output is not a directory: {output}")
        if os.path.samefile(absolute, base):
            raise ValueError(f"output is the staging directory: {output}")
        if absolute in resolved:
            raise ValueError(f"duplicate output directory: {output}")
        resolved.append(absolute)
    assert len(resolved) == len(outputs)
    return base, resolved


def build_report(
    staging: Path, outputs: Sequence[Path], payload_bytes: int, ops: Ops = REAL_OPS
) -> dict[str, Any]:
    if not 1 <= payload_bytes <= MAX_PAYLOAD:
        raise ValueError(f"payload size must be in [1, {MAX_PAYLOAD}]: {payload_bytes}")
    base, resolved = _resolve(staging, outputs)
    rows = [probe_pair(base, output, payload_bytes, ops) for output in resolved]
    findings = sum(row["status"] != "ok" or not row["cleaned"]
                   or row["artifacts_unchanged"] is False for row in rows)
    assert 0 <= findings <= len(rows)
    return {
        "schema": SCHEMA,
        "staging": str(base),
        "payload_bytes": payload_bytes,
        "pairs": rows,
        "finding_count": findings,
        "ok": findings == 0,
    }


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Artifact rename probe: staging={ascii(report['staging'])} pairs={len(report['pairs'])} "
        f"findings={report['finding_count']} {verdict}"
    ]
    for row in report["pairs"]:
        lines.append(
            f"{ascii(row['output'])}: {row['status']} cause={row['cause'] or '-'} "
            f"errno={row['errno'] or '-'} same_device={row['same_device']} "
            f"output_writable={row['output_writable']} verified={row['verified']} "
            f"cleaned={row['cleaned']} artifacts_unchanged={row['artifacts_unchanged']} "
            f"probe={ascii(row['probe'])}"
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
    report = build_report(args.staging, args.outputs, args.payload_bytes, ops)
    return _emit(args, report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, REAL_OPS)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


class _FakeWorld:
    def __init__(self, faults: Mapping[Path, str], seed: int) -> None:
        assert all(fault in DST_EXPECTED for fault in faults.values())
        self.faults = dict(faults)
        self.pending = list(faults.values())
        self.rng = random.Random(seed)
        self.by_name: dict[str, str] = {}
        self.renames = 0

    def ops(self) -> Ops:
        return Ops(self.token, self.device, self.writable, self.exists, _snapshot, self.write,
                   self.rename, self.read, self.remove)

    def token(self) -> str:
        assert self.pending
        value = f"{self.rng.getrandbits(64):016x}"
        self.by_name[f"{PROBE_PREFIX}{value}.tmp"] = self.pending.pop(0)
        return value

    def device(self, path: Path) -> int:
        return 2 if self.faults.get(path) == "cross_device" else 1

    def writable(self, path: Path) -> bool:
        return self.faults.get(path) != "output_mode"

    def exists(self, path: Path) -> bool:
        fault = self.by_name[path.name]
        if path.parent in self.faults:
            assert self.faults[path.parent] == fault
            if fault == "collision" and not path.exists():
                path.write_bytes(DST_COLLISION)
        return os.path.lexists(path)

    def write(self, path: Path, payload: bytes) -> None:
        fault = self.by_name[path.name]
        if fault == "staging_denied":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        if fault == "staging_full":
            raise OSError(errno.ENOSPC, "No space left on device", str(path))
        _write_disposable(path, payload)

    def rename(self, source: Path, target: Path) -> None:
        assert source.name == target.name
        fault = self.by_name[source.name]
        self.renames += 1
        code = DST_RENAME_ERRORS.get(fault)
        if code is not None:
            raise OSError(code, os.strerror(code), str(source))
        os.rename(source, target)
        if fault == "clobber":
            with (target.parent / DST_ARTIFACTS[0]).open("ab") as handle:
                handle.write(b"clobbered\n")

    def read(self, path: Path) -> bytes:
        if self.by_name[path.name] == "verify_mismatch":
            return b"tampered"
        return _read_back(path)

    def remove(self, path: Path) -> None:
        if self.by_name[path.name] == "cleanup_denied":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        _remove(path)


def _plant(directory: Path, artifacts: dict[Path, bytes], tag: str) -> None:
    for name in DST_ARTIFACTS:
        path = directory / name
        data = f"{tag}:{directory.name}:{name}\n".encode()
        path.write_bytes(data)
        artifacts[path] = data


def _restore(artifacts: Mapping[Path, bytes], clobbered: set[Path]) -> None:
    for path, data in artifacts.items():
        assert (path.read_bytes() != data) == (path in clobbered), path
        path.write_bytes(data)
    for directory in {path.parent for path in artifacts}:
        assert sorted(entry.name for entry in directory.iterdir()) == list(DST_ARTIFACTS)


def _dst_check(
    report: Mapping[str, Any], world: _FakeWorld, artifacts: Mapping[Path, bytes]
) -> None:
    rows = report["pairs"]
    assert [Path(row["output"]) for row in rows] == list(world.faults)
    clobbered: set[Path] = set()
    for row in rows:
        output = Path(row["output"])
        fault = world.faults[output]
        assert (row["status"], row["cause"], row["errno"]) == DST_EXPECTED[fault], (fault, row)
        assert row["cleaned"] == (fault != "cleanup_denied")
        assert row["artifacts_unchanged"] == (None if fault == "collision" else fault != "clobber")
        assert row["same_device"] == (fault != "cross_device")
        assert row["output_writable"] == (fault != "output_mode")
        extra = sorted(entry.name for entry in output.iterdir() if entry.name not in DST_ARTIFACTS)
        assert extra == ([row["probe"]] if fault in ("collision", "cleanup_denied") else []), extra
        if fault == "collision":
            assert (output / row["probe"]).read_bytes() == DST_COLLISION
        for name in extra:
            (output / name).unlink()
        if fault == "clobber":
            clobbered.add(output / DST_ARTIFACTS[0])
    _restore(artifacts, clobbered)
    faults = list(world.faults.values())
    assert world.renames == sum(fault not in DST_UNRENAMED for fault in faults)
    findings = sum(fault != "none" for fault in faults)
    assert report["finding_count"] == findings and report["ok"] == (findings == 0)


def _dst_seed(root: Path, seed: int) -> set[str]:
    rng = random.Random(seed)
    seen: set[str] = set()
    for step in range(DST_STEPS):
        base = root / f"seed-{seed}" / f"step-{step}"
        staging = base / "staging"
        staging.mkdir(parents=True)
        artifacts: dict[Path, bytes] = {}
        _plant(staging, artifacts, f"{seed}-{step}")
        faults: dict[Path, str] = {}
        for index in range(rng.randint(1, 3)):
            output = base / f"out-{index}"
            output.mkdir()
            _plant(output, artifacts, f"{seed}-{step}")
            faults[output] = rng.choice(DST_FAULTS)
        size = rng.choice((1, 17, DEFAULT_PAYLOAD, 4096))
        renders = []
        for _ in range(2):
            world = _FakeWorld(faults, seed * 1_000 + step)
            report = build_report(staging, list(faults), size, world.ops())
            _dst_check(report, world, artifacts)
            renders.append(canon(report))
        assert renders[0] == renders[1]
        seen.update(faults.values())
    return seen


def _rename_fault(code: int) -> Callable[[Path, Path], None]:
    def fail(source: Path, target: Path) -> None:
        assert source.name == target.name
        raise OSError(code, os.strerror(code), str(source))

    return fail


def _dst_real(root: Path) -> None:
    staging, output = root / "real" / "staging", root / "real" / "output"
    staging.mkdir(parents=True)
    output.mkdir()
    artifacts: dict[Path, bytes] = {}
    _plant(staging, artifacts, "real")
    _plant(output, artifacts, "real")
    row = build_report(staging, (output,), DEFAULT_PAYLOAD)["pairs"][0]
    assert row["status"] == "ok" and row["verified"] and row["same_device"] is True, row
    assert row["cleaned"] and row["artifacts_unchanged"] is True
    _restore(artifacts, set())
    cases = (
        (errno.EXDEV, True, ("cross_device", "mount_boundary")),
        (errno.EACCES, False, ("permission_denied", "output_mode_bits")),
        (errno.EPERM, True, ("permission_denied", "policy_denied")),
        (errno.EROFS, True, ("permission_denied", "read_only_fs")),
        (errno.EIO, True, ("rename_failed", None)),
    )
    for code, writable, expected in cases:
        ops = REAL_OPS._replace(
            rename=_rename_fault(code), writable=lambda _path, allowed=writable: allowed
        )
        row = build_report(staging, (output,), DEFAULT_PAYLOAD, ops)["pairs"][0]
        assert (row["status"], row["cause"]) == expected, row
        assert row["errno"] == errno.errorcode[code] and row["cleaned"]
        assert row["artifacts_unchanged"] is True
        _restore(artifacts, set())
    occupied = output / f"{PROBE_PREFIX}fixedtoken0.tmp"
    occupied.write_bytes(DST_COLLISION)
    fixed = REAL_OPS._replace(token=lambda: "fixedtoken0")
    row = build_report(staging, (output,), DEFAULT_PAYLOAD, fixed)["pairs"][0]
    assert row["status"] == "name_collision" and occupied.read_bytes() == DST_COLLISION
    occupied.unlink()
    _restore(artifacts, set())


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_usage(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--staging" in output and "--strict" in output and errors == ""
    staging, out = str(root / "real" / "staging"), str(root / "real" / "output")
    pair = ("--staging", staging, "--output", out)
    plain = root / "plain-file"
    plain.write_bytes(b"x")
    invalid = (
        ("--staging", staging), ("--output", out), (*pair, "--bytes", "0"),
        (*pair, "--bytes", "x"), (*pair, "--bytes", str(MAX_PAYLOAD + 1)),
        ("--staging", str(root / "missing"), "--output", out),
        ("--staging", staging, "--output", staging), (*pair, "--output", out),
        ("--staging", staging, "--output", str(plain)),
        ("--staging", staging, *(["--output", out] * (MAX_OUTPUTS + 1))),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    plain.unlink()
    args = build_parser().parse_args(pair)
    assert args.out is None and not args.strict and not args.json
    assert args.payload_bytes == DEFAULT_PAYLOAD and args.outputs == [Path(out)]


def _dst_cli(root: Path) -> None:
    staging, out = root / "real" / "staging", root / "real" / "output"
    pair = ("--staging", str(staging), "--output", str(out))
    code, output, errors = _capture(lambda: main((*pair, "--json", "--bytes", "9")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["ok"]
    target = root / "nested" / "probe.json"
    code, output, errors = _capture(lambda: main((*pair, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    written = target.read_text(encoding="utf-8")
    assert written == canon(json.loads(written)) + "\n"
    code, output, errors = _capture(lambda: main((*pair, "--strict")))
    assert code == 0 and errors == "" and output.startswith("Artifact rename probe")
    for flags, expected in (((), 0), (("--strict",), 1), (("--strict", "--json"), 1)):
        args = build_parser().parse_args((*pair, *flags))
        world = _FakeWorld({out.absolute(): "cross_device"}, 99)
        code, output, errors = _capture(lambda args=args, world=world: _execute(args, world.ops()))
        assert code == expected and errors == "" and "different_device" in output
        assert "EXDEV" in output and sorted(entry.name for entry in out.iterdir()) == list(DST_ARTIFACTS)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-artifact-rename-dst-", dir=root) as raw:
        scratch = Path(raw).absolute()
        seen: set[str] = set()
        for seed in DST_SEEDS:
            seen.update(_dst_seed(scratch / "sim", seed))
        assert seen == set(DST_FAULTS), sorted(set(DST_FAULTS) - seen)
        _dst_real(scratch)
        _dst_usage(scratch)
        _dst_cli(scratch)


if __name__ == "__main__":
    raise SystemExit(main())
