from __future__ import annotations

import argparse
import io
import json
import os
import stat
from collections.abc import Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from fractions import Fraction
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from .rt_common import canon

PROC_SELF = Path("/proc/self")
MAX_QUOTA_NODES = 4096


def _read_bounded(path: Path, limit: int) -> str:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path} exceeds {limit} bytes")
    return data.decode("utf-8")


def _absolute_path(value: str, *, mountinfo: bool = False) -> Path:
    if mountinfo:
        for escaped, plain in ((r"\040", " "), (r"\011", "\t"), (r"\012", "\n"), (r"\134", "\\")):
            value = value.replace(escaped, plain)
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or "\0" in value:
        raise ValueError(f"unusable cgroup path: {value!r}")
    return path


def _v2_membership(proc_self: Path) -> Path | None:
    text = _read_bounded(proc_self / "cgroup", 65536)
    membership = None
    for line in text.removesuffix("\n").split("\n"):
        fields = line.split(":", 2)
        if len(fields) != 3 or not fields[0].isascii() or not fields[0].isdecimal():
            raise ValueError("malformed cgroup membership")
        if fields[0] == "0":
            if fields[1] or membership is not None:
                raise ValueError("malformed cgroup v2 membership")
            membership = _absolute_path(fields[2])
    return membership


def _applicable_mounts(proc_self: Path, membership: Path) -> Iterator[tuple[Path, Path]]:
    text = _read_bounded(proc_self / "mountinfo", 1 << 20)
    for line in text.removesuffix("\n").split("\n"):
        mount, sep, filesystem = line.partition(" - ")
        if not sep:
            raise ValueError("malformed mountinfo entry")
        if filesystem.partition(" ")[0] != "cgroup2":
            continue
        fields = mount.split()
        if len(fields) < 6:
            raise ValueError("malformed cgroup2 mountinfo entry")
        root = _absolute_path(fields[3], mountinfo=True)
        if membership.is_relative_to(root):
            yield _absolute_path(fields[4], mountinfo=True), membership.relative_to(root)


def _positive_uint64(token: str, path: Path) -> int:
    if len(token) <= 20 and token.isascii() and token.isdecimal():
        value = int(token)
        if 0 < value < 1 << 64:
            return value
    raise ValueError(f"{path}: expected a positive 64-bit integer, got {token!r}")


def _quota_at(path: Path) -> Fraction | None:
    try:
        fields = _read_bounded(path, 128).split()
    except FileNotFoundError:
        if not stat.S_ISDIR(path.parent.stat().st_mode):
            raise ValueError(f"missing cgroup directory: {path.parent}") from None
        return None
    if len(fields) != 2:
        raise ValueError(f"{path}: expected a quota and a period")
    period = _positive_uint64(fields[1], path)
    return None if fields[0] == "max" else Fraction(_positive_uint64(fields[0], path), period)


def _visible_quota(proc_self: Path) -> tuple[Fraction | None, Path | None]:
    membership = _v2_membership(proc_self)
    if membership is None:
        return None, None
    tightest = None
    source = None
    nodes = 0
    for mount, relative in _applicable_mounts(proc_self, membership):
        depth = len(relative.parts)
        nodes += depth + 1
        if nodes > MAX_QUOTA_NODES:
            raise ValueError(f"more than {MAX_QUOTA_NODES} visible cgroup nodes")
        node = mount / relative
        for level in range(depth + 1):
            path = node / "cpu.max"
            quota = _quota_at(path)
            if quota is not None and (tightest is None or quota < tightest):
                tightest, source = quota, path
            if level < depth:
                node = node.parent
        assert node == mount
    if not nodes:
        raise ValueError(f"no visible cgroup2 mount for {membership}")
    return tightest, source


def _affinity_cpus() -> int:
    if not hasattr(os, "sched_getaffinity"):
        raise OSError("CPU affinity is not available on this platform")
    count = len(os.sched_getaffinity(0))
    if count == 0:
        raise ValueError("empty CPU affinity mask")
    return count


def build_report(workers: int) -> dict[str, Any]:
    if type(workers) is not int or workers < 1:
        raise ValueError("workers must be a positive integer")
    errors: list[str] = []
    affinity = None
    try:
        affinity = _affinity_cpus()
    except (OSError, ValueError) as exc:
        errors.append(f"affinity: {exc}")
    quota, path = None, None
    try:
        quota, path = _visible_quota(PROC_SELF)
    except (OSError, ValueError) as exc:
        errors.append(f"cgroup v2: {exc}")
    allowance = None
    if affinity is not None and not errors:
        allowance = quota if quota is not None and quota < affinity else Fraction(affinity)
    exceeds = (affinity is not None and workers > affinity) or (quota is not None and workers > quota)
    status = "exceeds" if exceeds else "unknown" if errors else "within"
    return {
        "schema": 1,
        "workers": workers,
        "affinity_cpus": affinity,
        "cgroup_quota_cpus": float(quota) if quota is not None else None,
        "cgroup_quota_ratio": str(quota) if quota is not None else None,
        "cgroup_quota_path": str(path) if path is not None else None,
        "allowance_cpus": float(allowance) if allowance is not None else None,
        "allowance_ratio": str(allowance) if allowance is not None else None,
        "status": status,
        "ok": status == "within",
        "errors": errors,
    }


def _format_text(report: dict[str, Any]) -> str:
    affinity = report["affinity_cpus"]
    quota = report["cgroup_quota_ratio"]
    allowance = report["allowance_ratio"]
    source = report["cgroup_quota_path"]
    lines = [
        f"workers={report['workers']} status={report['status']}",
        f"affinity_cpus={affinity if affinity is not None else 'unknown'}",
        "visible_cgroup_quota_cpus=" + (f"{quota} ({source})" if source else "none measured"),
        "allowance_cpus=" + (f"{report['allowance_cpus']} ({allowance} exact)" if allowance else "unknown"),
    ]
    lines.extend(f"error: {error}" for error in report["errors"])
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.worker_cpu_allowance",
        description="Compare CPU-bound workers with this process's affinity and visible cgroup v2 quotas.",
    )
    parser.add_argument("--workers", type=int, default=1, help="requested parallel workers (default: 1)")
    parser.add_argument("--strict", action="store_true", help="exit 1 for excess workers or an unknown allowance")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON, including exact CPU ratios")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.workers)
        text = canon(report) if args.json else _format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(text)
    return int(args.strict and not report["ok"])


def _dst_mount(root: str, mount: Path) -> str:
    path = str(mount).replace("\\", r"\134").replace(" ", r"\040")
    return f"29 23 0:26 {root} {path} rw - cgroup2 cgroup rw\n"


def _dst_cli(*args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_flags(root: Path) -> None:
    destination = root / "new/parents/report.json"
    code, text, error = _dst_cli("--strict")
    assert code == 0 and not error and "allowance_cpus=2.5 (5/2 exact)" in text
    code, encoded, error = _dst_cli("--workers", "3", "--json", "--out", str(destination))
    report = json.loads(encoded)
    assert code == 0 and not error and encoded == canon(report) + "\n"
    assert encoded.encode() == destination.read_bytes()
    assert (report["workers"], report["status"], report["ok"]) == (3, "exceeds", False)
    assert _dst_cli("--workers", "3", "--strict")[0] == 1
    code, help_text, error = _dst_cli("--help")
    assert code == 0 and "--workers" in help_text and not error
    for args in (("--workers", "0"), ("--workers", "bad"), ("--out", str(root))):
        code, text, error = _dst_cli(*args)
        assert code == 2 and not text and "error:" in error


def _dst_hierarchy(root: Path, proc: Path, mount: Path, leaf: Path) -> None:
    ancestor = mount / "team/cpu.max"
    ancestor.write_text("12000 4000\n")
    leaf.write_text("125000 50000\n")
    report = build_report(3)
    assert report["affinity_cpus"] == 4 and report["allowance_cpus"] == 2.5
    assert report["allowance_ratio"] == "5/2" and report["cgroup_quota_path"] == str(leaf)
    _dst_flags(root)
    leaf.write_text("max 50000\n")
    alias = root / "leaf mount"
    alias.mkdir()
    (alias / "cpu.max").write_text("max 50000\n")
    (proc / "mountinfo").write_text(_dst_mount("/tenant/team/leaf", alias) + _dst_mount("/tenant", mount))
    assert _visible_quota(proc) == (Fraction(3), ancestor)
    assert build_report(3)["status"] == "within"
    (mount / "cpu.max").write_text("25000 100000\n")
    quarter = build_report(1)
    assert quarter["cgroup_quota_path"] == str(mount / "cpu.max")
    assert (quarter["allowance_cpus"], quarter["allowance_ratio"], quarter["status"]) == (0.25, "1/4", "exceeds")
    (mount / "cpu.max").unlink()
    ancestor.write_text("max 100000\n")
    unbounded = build_report(4)
    assert unbounded["ok"] and unbounded["cgroup_quota_cpus"] is None
    assert unbounded["allowance_cpus"] == 4 and build_report(5)["status"] == "exceeds"
    (proc / "mountinfo").write_text(_dst_mount("/tenant", mount))


def _dst_ratios(mount: Path, leaf: Path) -> None:
    rng = Random(296)
    for _ in range(24):
        limits = []
        for path in (mount / "cpu.max", mount / "team/cpu.max", leaf):
            quota, period = rng.randint(1000, 100000), rng.randint(1000, 100000)
            path.write_text(f"{quota} {period}\n")
            limits.append(Fraction(quota, period))
        workers = rng.randint(1, 5)
        report = build_report(workers)
        expected = min(Fraction(4), *limits)
        assert report["cgroup_quota_ratio"] == str(min(limits))
        assert report["allowance_cpus"] == float(expected) and report["allowance_ratio"] == str(expected)
        assert report["ok"] == (workers <= expected) and not report["errors"]


def _dst_faults(proc: Path, leaf: Path) -> None:
    with patch.object(os, "sched_getaffinity", side_effect=OSError("affinity fault"), create=True):
        assert _dst_cli("--strict")[0] == 1
        assert "affinity fault" in build_report(1)["errors"][0]
    for text in ("bad", "max 0", "0 100000", "-1 100000", "1 2 3"):
        leaf.write_text(text)
        failed = build_report(1)
        assert failed["allowance_ratio"] is None and failed["status"] == "unknown"
        assert failed["errors"] and not failed["ok"] and _dst_cli("--strict")[0] == 1
        assert build_report(5)["status"] == "exceeds"
    membership = proc / "cgroup"
    for raw in ("0::/tenant/missing", "0::/unmounted", "0::/tenant/../escape"):
        membership.write_text(raw + "\n")
        assert build_report(1)["status"] == "unknown"
    membership.write_text("1:cpu:/legacy\n")
    assert build_report(4)["ok"]
    membership.unlink()
    assert build_report(1)["status"] == "unknown"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as temporary:
        case = Path(temporary)
        proc, mount = case / "self", case / "cgroup mount"
        proc.mkdir()
        leaf = mount / "team/leaf/cpu.max"
        leaf.parent.mkdir(parents=True)
        sibling = mount / "team/sibling"
        sibling.mkdir()
        (sibling / "cpu.max").write_text("1000 100000\n")
        (mount.parent / "cpu.max").write_text("1000 100000\n")
        (proc / "cgroup").write_text("1:memory:/other\n0::/tenant/team/leaf\n")
        (proc / "mountinfo").write_text(_dst_mount("/elsewhere", sibling) + _dst_mount("/tenant", mount))
        with (
            patch(__name__ + ".PROC_SELF", proc),
            patch.object(os, "sched_getaffinity", return_value={1, 3, 5, 7}, create=True),
        ):
            _dst_hierarchy(case, proc, mount, leaf)
            _dst_ratios(mount, leaf)
            _dst_faults(proc, leaf)


if __name__ == "__main__":
    raise SystemExit(main())
