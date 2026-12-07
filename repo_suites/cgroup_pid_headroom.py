from __future__ import annotations

import argparse
import io
import json
import os
import random
import re
import stat
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path, PurePosixPath
from typing import NamedTuple, TypedDict

from .rt_common import canon

MAX_PROC_BYTES = 8 * 1024 * 1024
MAX_PROC_ROWS = 32_768
MAX_PATH_CHARS = 4096
MAX_DEPTH = 256
MAX_COUNTER = 2**64 - 1
MAX_COUNTER_BYTES = 64


class Report(TypedDict):
    status: str
    remaining_slots: int | None
    limiting_cgroup: str | None
    limit: int | None
    current: int | None
    errors: list[str]
    cgroup_path: str | None
    visible_mount_root: str | None
    visible_mountpoint: str | None


class View(NamedTuple):
    root: PurePosixPath
    mountpoint: Path


Bound = tuple[int, int]


def _read_text(path: Path, maximum: int) -> str:
    with path.open("rb") as handle:
        data = handle.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError(f"{path}: exceeds {maximum} bytes")
    return data.decode("utf-8")


def _proc_rows(path: Path) -> list[str]:
    rows = _read_text(path, MAX_PROC_BYTES).split("\n", MAX_PROC_ROWS + 1)
    if rows[-1] == "":
        rows.pop()
    if len(rows) > MAX_PROC_ROWS:
        raise ValueError(f"{path}: exceeds {MAX_PROC_ROWS} lines")
    return rows


def _absolute(raw: str) -> PurePosixPath:
    if not raw.startswith("/") or len(raw) > MAX_PATH_CHARS or "\x00" in raw:
        raise ValueError(f"invalid absolute path: {raw[:MAX_PATH_CHARS]!r}")
    parts = [part for part in raw.split("/") if part]
    if len(parts) > MAX_DEPTH or any(part in (".", "..") for part in parts):
        raise ValueError(f"invalid path components: {raw!r}")
    return PurePosixPath("/", *parts)


def _mount_path(raw: str) -> PurePosixPath:
    escapes = {"040": " ", "011": "\t", "012": "\n", "134": "\\"}

    def replace(match: re.Match[str]) -> str:
        token = match[0][1:]
        if token not in escapes:
            raise ValueError(f"invalid mountinfo escape: {match[0]!r}")
        return escapes[token]

    return _absolute(re.sub(r"\\(?:[0-7]{3})?", replace, raw))


def _membership(path: Path) -> PurePosixPath:
    memberships = []
    for line in _proc_rows(path):
        fields = line.split(":", 2)
        if len(fields) != 3 or not fields[0].isascii() or not fields[0].isdigit():
            raise ValueError(f"{path}: malformed membership row")
        if fields[0] == "0":
            if fields[1]:
                raise ValueError(f"{path}: invalid unified membership row")
            memberships.append(_absolute(fields[2]))
    if len(memberships) != 1:
        raise ValueError(f"{path}: expected exactly one cgroup2 membership, found {len(memberships)}")
    return memberships[0]


def _mount_views(path: Path, membership: PurePosixPath, errors: list[str]) -> list[View]:
    views = []
    for row, line in enumerate(_proc_rows(path), start=1):
        before, separator, after = line.partition(" - ")
        fields, filesystem = before.split(" "), after.split(" ")
        if not separator or len(fields) < 6 or len(filesystem) < 3:
            errors.append(f"{path}:{row}: malformed mountinfo row")
            continue
        if filesystem[0] != "cgroup2":
            continue
        try:
            root = _mount_path(fields[3])
            mountpoint = Path(_mount_path(fields[4]))
        except ValueError as exc:
            errors.append(f"{path}:{row}: {exc}")
            continue
        if membership.is_relative_to(root):
            views.append(View(root, mountpoint))
    if not views:
        errors.append(f"{path}: no cgroup2 mount contains membership {str(membership)!r}")
    return views


def _counter_text(path: Path) -> str:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"{path}: not a regular counter file")
    return _read_text(path, MAX_COUNTER_BYTES).strip()


def _counter(raw: str, path: Path) -> int:
    if not raw.isascii() or not raw.isdigit() or len(raw) > 20:
        raise ValueError(f"{path}: invalid nonnegative PID counter {raw!r}")
    value = int(raw)
    if value > MAX_COUNTER:
        raise ValueError(f"{path}: PID counter exceeds {MAX_COUNTER}")
    return value


def _group_bound(directory: Path) -> Bound | None:
    limit_path = directory / "pids.max"
    try:
        raw = _counter_text(limit_path)
    except FileNotFoundError:
        if not stat.S_ISDIR(directory.stat().st_mode):
            raise ValueError(f"{directory}: cgroup directory unavailable") from None
        return None
    if raw == "max":
        return None
    limit = _counter(raw, limit_path)
    current_path = directory / "pids.current"
    return limit, _counter(_counter_text(current_path), current_path)


def _sample_view(
    view: View, membership: PurePosixPath, bounds: dict[PurePosixPath, Bound | None],
    faults: dict[PurePosixPath, str],
) -> None:
    group, directory = view
    blocked = None
    for component in ("", *membership.relative_to(view.root).parts):
        group, directory = group / component, directory / component
        if blocked is None:
            try:
                mode = (directory.lstat() if component else directory.stat()).st_mode
                if not stat.S_ISDIR(mode) or not os.access(directory, os.X_OK):
                    raise ValueError("not an accessible cgroup directory")
            except (OSError, ValueError) as exc:
                blocked = f"{str(group)!r} at {str(directory)!r}: {exc}"
        if group in bounds:
            continue
        if blocked is not None:
            faults.setdefault(group, blocked)
            continue
        try:
            bounds[group] = _group_bound(directory)
        except (OSError, ValueError) as exc:
            faults[group] = f"{str(group)!r}: {exc}"


def _scan(views: list[View], membership: PurePosixPath, report: Report) -> None:
    assert views
    views.sort(key=lambda view: (len(view.root.parts), str(view.mountpoint)))
    outer = views[0]
    report["visible_mount_root"], report["visible_mountpoint"] = str(outer.root), str(outer.mountpoint)
    depth = len(membership.relative_to(outer.root).parts)
    levels = (membership, *membership.parents[:depth])
    bounds: dict[PurePosixPath, Bound | None] = {}
    faults: dict[PurePosixPath, str] = {}
    for view in views:
        _sample_view(view, membership, bounds, faults)
        if len(bounds) == len(levels):
            break
    report["errors"].extend(dict.fromkeys(faults[group] for group in levels if group not in bounds))
    for group in levels:
        bound = bounds.get(group)
        if bound is None:
            continue
        limit, current = bound
        slots = max(0, limit - current)
        best = report["remaining_slots"]
        if best is None or slots < best:
            report.update(remaining_slots=slots, limiting_cgroup=str(group), limit=limit, current=current)
    if not report["errors"]:
        best = report["remaining_slots"]
        report["status"] = "no-visible-limit" if best is None else "exhausted" if best == 0 else "limited"


def build_report(
    proc_root: Path = Path("/proc"), cgroup_root: Path | None = None, cgroup_path: str | None = None
) -> Report:
    report: Report = {
        "status": "unknown",
        "remaining_slots": None,
        "limiting_cgroup": None,
        "limit": None,
        "current": None,
        "errors": [],
        "cgroup_path": None,
        "visible_mount_root": None,
        "visible_mountpoint": None,
    }
    errors = report["errors"]
    source = proc_root / "self" / "cgroup"
    try:
        membership = _membership(source) if cgroup_path is None else _absolute(cgroup_path)
    except (OSError, ValueError) as exc:
        errors.append(f"cannot determine cgroup2 membership: {exc}")
        return report
    report["cgroup_path"] = str(membership)
    try:
        views = (
            [View(PurePosixPath("/"), cgroup_root.absolute())]
            if cgroup_root is not None
            else _mount_views(proc_root / "self" / "mountinfo", membership, errors)
        )
    except (OSError, ValueError) as exc:
        errors.append(f"cannot discover cgroup2 mounts: {exc}")
        return report
    if views:
        _scan(views, membership, report)
    return report


def format_text(report: Report) -> str:
    lines = [f"cgroup PID headroom: status={report['status']}", f"membership: {report['cgroup_path']!r}"]
    lines.append(f"outermost mount: {report['visible_mount_root']!r} at {report['visible_mountpoint']!r}")
    if report["remaining_slots"] is not None:
        lines.append(f"remaining_slots={report['remaining_slots']} (observed upper bound, not a reservation)")
        lines.append(f"limiting_cgroup={report['limiting_cgroup']!r} limit={report['limit']} current={report['current']}")
    elif report["status"] == "no-visible-limit":
        lines.append("No finite pids.max is visible.")
    else:
        lines.append("Remaining slots are unknown.")
    lines.extend(f"error: {error}" for error in report["errors"])
    lines.append("Limits outside the visible scope are not assessed.")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.cgroup_pid_headroom",
        description="Report the least PID headroom from this cgroup through its visible ancestors.",
    )
    parser.add_argument("--proc-root", type=Path, default=Path("/proc"), help="Directory containing self/cgroup and self/mountinfo")
    parser.add_argument("--cgroup-root", type=Path, help="Use this directory as cgroup namespace root / instead of discovering mounts")
    parser.add_argument("--cgroup-path", help="Override membership with an absolute cgroup path")
    parser.add_argument("--json", action="store_true", help="Output canonical JSON")
    parser.add_argument("--out", type=Path, help="Write report to this file instead of stdout")
    parser.add_argument("--strict", action="store_true", help="Exit 1 for exhausted or incomplete observations")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = build_report(args.proc_root, args.cgroup_root, args.cgroup_path)
    text = canon(report) + "\n" if args.json else format_text(report)
    try:
        if args.out is None:
            sys.stdout.write(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and report["status"] in ("exhausted", "unknown"))


def _dst_counters(path: Path, limit: int | str | None, current: int | str | None) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for name, value in (("pids.max", limit), ("pids.current", current)):
        counter = path / name
        if value is None:
            counter.unlink(missing_ok=True)
        else:
            counter.write_text(f"{value}\n", encoding="utf-8")


def _dst_report(
    args: tuple[str, ...], status: str, winner: tuple[str, int, int] | None = None,
    *, strict: bool = True, out: Path | None = None,
) -> None:
    argv = [*args, "--json"]
    if strict:
        argv.append("--strict")
    if out is not None:
        argv.extend(("--out", str(out)))
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        code = main(argv)
    assert code == int(strict and status in ("unknown", "exhausted")), (argv, code)
    text = stdout.getvalue()
    if out is not None:
        assert text == ""
        text = out.read_text(encoding="utf-8")
    report = json.loads(text)
    assert text == canon(report) + "\n", report
    assert report["status"] == status, report
    group, limit, current = winner if winner is not None else (None, None, None)
    remaining = max(0, winner[1] - winner[2]) if winner is not None else None
    assert (report["limiting_cgroup"], report["limit"], report["current"],
            report["remaining_slots"]) == (group, limit, current, remaining), report
    assert bool(report["errors"]) == (status == "unknown"), report


def _dst_mount_line(number: int, subtree: str, mount: Path) -> str:
    point = str(mount).replace("\\", r"\134").replace(" ", r"\040").replace("\t", r"\011").replace("\n", r"\012")
    return f"{number} 24 0:27 {subtree} {point} rw - cgroup2 cgroup rw\n"


def _dst_mounts(root: Path) -> tuple[Path, Path]:
    proc = root / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self/cgroup").write_text("0::/tenant/jobs/leaf\n", encoding="utf-8")
    mount = root / "visible mount"
    decoy = root / "decoy"
    _dst_counters(root, 1, 1)
    _dst_counters(mount, 30, 20)
    _dst_counters(decoy, 1, 1)
    _dst_counters(mount / "jobs", 15, 14)
    _dst_counters(mount / "jobs/leaf", 100, 4)
    _dst_counters(mount / "jobs/sibling", 50, 10)
    table = _dst_mount_line(31, "/tenant", mount) + _dst_mount_line(32, "/tenant/job", decoy)
    (proc / "self/mountinfo").write_text(table, encoding="utf-8")
    return proc, mount


def _dst_hierarchy(root: Path, proc: Path, mount: Path) -> None:
    args = ("--proc-root", str(proc))
    group, leaf = mount / "jobs", mount / "jobs/leaf"
    parent, child = "/tenant/jobs", "/tenant/jobs/leaf"
    _dst_report(args, "limited", (parent, 15, 14), out=root / "nested/report.json")
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        assert main(args) == 0
    assert parent in stdout.getvalue() and "remaining_slots=1 " in stdout.getvalue()
    _dst_counters(group, 80, 14)
    _dst_counters(leaf, 8, 4)
    _dst_report(args, "limited", (child, 8, 4))
    _dst_counters(group, 18, 14)
    _dst_report(args, "limited", (child, 8, 4))
    _dst_counters(leaf, 3, 4)
    _dst_report(args, "exhausted", (child, 3, 4))
    _dst_report(args, "exhausted", (child, 3, 4), strict=False)
    _dst_counters(leaf, "max", None)
    _dst_report(args, "limited", (parent, 18, 14))
    _dst_counters(leaf, None, None)
    _dst_report(args, "limited", (parent, 18, 14))
    _dst_counters(mount, 22, 20)
    _dst_report(args, "limited", ("/tenant", 22, 20))
    _dst_counters(mount, "max", None)
    _dst_counters(group, None, None)
    _dst_report(args, "no-visible-limit")
    _dst_counters(mount, 30, 20)
    _dst_counters(group, "corrupt", 14)
    _dst_counters(leaf, 8, 4)
    _dst_report(args, "unknown", (child, 8, 4))
    _dst_report(args, "unknown", (child, 8, 4), strict=False)
    _dst_counters(group, 25, 14)
    for corrupt in ("corrupt", -1, None):
        _dst_counters(leaf, 5, corrupt)
        _dst_report(args, "unknown", ("/tenant", 30, 20))
    _dst_counters(leaf, None, None)
    leaf.rmdir()
    _dst_report(args, "unknown", ("/tenant", 30, 20))
    _dst_counters(mount, "max", None)
    _dst_counters(group, None, None)
    _dst_report(args, "unknown")
    alias = root / "leaf mount"
    _dst_counters(alias, 8, 4)
    with (proc / "self/mountinfo").open("a", encoding="utf-8") as handle:
        handle.write(_dst_mount_line(33, child, alias))
    _dst_report(args, "limited", (child, 8, 4))
    _dst_counters(group, 14, 14)
    _dst_report(args, "exhausted", (parent, 14, 14))


def _dst_seeded(proc: Path, mount: Path) -> None:
    rng = random.Random(0xC602)
    args = ("--proc-root", str(proc), "--cgroup-root", str(mount), "--cgroup-path", "/jobs/leaf")
    levels = (("/jobs/leaf", mount / "jobs/leaf"), ("/jobs", mount / "jobs"), ("/", mount))
    for _ in range(12):
        finite: list[tuple[str, int, int]] = []
        for group, path in levels:
            limit = rng.choice((None, "max", rng.randrange(0, 35)))
            current = rng.randrange(0, 35)
            _dst_counters(path, limit, current)
            if isinstance(limit, int):
                finite.append((group, limit, current))
        winner = min(finite, key=lambda item: max(0, item[1] - item[2])) if finite else None
        status = "no-visible-limit" if winner is None else "limited" if winner[1] > winner[2] else "exhausted"
        _dst_report(args, status, winner)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("--help must exit")
    assert "--strict" in stdout.getvalue() and "--cgroup-path" in stdout.getvalue()
    with tempfile.TemporaryDirectory(dir=root) as directory:
        fixture = Path(directory).resolve()
        proc, mount = _dst_mounts(fixture)
        _dst_hierarchy(fixture, proc, mount)
        args = ("--proc-root", str(proc))
        (proc / "self/mountinfo").write_text("", encoding="utf-8")
        _dst_report(args, "unknown")
        (proc / "self/cgroup").write_text("3:pids:/legacy\n", encoding="utf-8")
        _dst_report(args, "unknown")
        _dst_seeded(proc, mount)
        _dst_counters(mount, "max", None)
        _dst_counters(mount / "jobs", "max", None)
        (proc / "self/cgroup").write_text("0::/jobs/sibling\n", encoding="utf-8")
        _dst_report((*args, "--cgroup-root", str(mount)), "limited", ("/jobs/sibling", 50, 10))
        _dst_report((*args, "--cgroup-root", str(mount), "--cgroup-path", "/../decoy"), "unknown")


if __name__ == "__main__":
    raise SystemExit(main())
