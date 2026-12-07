from __future__ import annotations

import argparse
import json
import os
import stat
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_WORKDIRS = 64
MAX_ENTRIES = 100_000
MAX_WINDOW_MS = 60_000
DEFAULT_WINDOW_MS = 0
NS_PER_MS = 1_000_000


def _window_ms(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected integer milliseconds") from exc
    if not 0 <= value <= MAX_WINDOW_MS:
        raise argparse.ArgumentTypeError(f"expected milliseconds in [0, {MAX_WINDOW_MS}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.mtime_leak",
        description="Audit timestamp uniformity in pristine seat workdir snapshots without reading file contents.",
    )
    parser.add_argument("workdirs", nargs="+", type=Path, help="seat workdir snapshots in report order")
    parser.add_argument("--window-ms", type=_window_ms, default=DEFAULT_WINDOW_MS,
                        help="allowed timestamp spread in milliseconds (default: 0)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on nonuniform or incomplete audits")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _scan(root: Path, budget: int) -> tuple[list[int], int]:
    assert isinstance(root, Path)
    assert 0 < budget <= MAX_ENTRIES
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError("workdir must be a real directory")
    pending = [root]
    times: list[int] = []
    entries = 0
    for _ in range(budget + 1):
        if not pending:
            break
        directory = pending.pop()
        with os.scandir(directory) as children:
            for child in children:
                entries += 1
                if entries > budget:
                    raise ValueError("entry limit exceeded")
                if child.name == ".git":
                    continue
                metadata = child.stat(follow_symlinks=False)
                if stat.S_ISDIR(metadata.st_mode):
                    pending.append(Path(child.path))
                elif stat.S_ISREG(metadata.st_mode):
                    times.append(metadata.st_mtime_ns)
    assert not pending
    assert len(times) <= entries <= budget
    return times, entries


def _classify(times: Sequence[int], window_ns: int) -> tuple[str, bool]:
    assert len(times) <= MAX_ENTRIES
    assert 0 <= window_ns <= MAX_WINDOW_MS * NS_PER_MS
    if len(times) < 2:
        return "insufficient-files", False
    newest = max(times)
    if newest - min(times) <= window_ns:
        return "uniform", False
    clustered = sum(newest - stamp <= window_ns for stamp in times)
    assert 0 < clustered < len(times)
    return "nonuniform", clustered >= 2


def build_report(workdirs: Sequence[Path], *, window_ms: int = DEFAULT_WINDOW_MS,
                 budget: int = MAX_ENTRIES) -> dict[str, Any]:
    if not 0 < len(workdirs) <= MAX_WORKDIRS:
        raise ValueError(f"expected between 1 and {MAX_WORKDIRS} workdirs")
    assert type(window_ms) is int and 0 <= window_ms <= MAX_WINDOW_MS
    assert type(budget) is int and 0 < budget <= MAX_ENTRIES
    rows: list[dict[str, Any]] = []
    for index, root in enumerate(workdirs, start=1):
        try:
            times, entries = _scan(root, budget)
        except OSError:
            rows.append({"workdir": index, "status": "unreadable", "newest_cluster": False})
            continue
        except ValueError as exc:
            rows.append({"workdir": index, "status": str(exc), "newest_cluster": False})
            continue
        status, cluster = _classify(times, window_ms * NS_PER_MS)
        rows.append({"workdir": index, "status": status, "newest_cluster": cluster,
                     "files_scanned": len(times), "entries_scanned": entries})
    flagged = sum(row["status"] == "nonuniform" for row in rows)
    incomplete = sum(row["status"] not in ("uniform", "nonuniform") for row in rows)
    clusters = sum(row["newest_cluster"] for row in rows)
    assert 0 <= clusters <= flagged <= len(rows) - incomplete
    return {"schema": SCHEMA, "ok": flagged == incomplete == 0, "window_ms": window_ms,
            "flagged_workdirs": flagged, "incomplete_workdirs": incomplete,
            "cluster_workdirs": clusters, "workdirs": rows}


def format_text(report: dict[str, Any]) -> str:
    lines = ["Repo suites mtime uniformity audit"]
    for row in report["workdirs"]:
        lines.append(f"workdir={row['workdir']} status={row['status']} newest_cluster={row['newest_cluster']}")
    for key in ("ok", "window_ms", "flagged_workdirs", "incomplete_workdirs", "cluster_workdirs"):
        lines.append(f"{key}={report[key]}")
    lines.append("Nonuniform timestamps indicate a possible metadata leak, not proof of reference exposure.")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.workdirs, window_ms=args.window_ms)
        rendered = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is None:
            print(rendered, end="")
        else:
            target = args.out.resolve()
            if any(target.is_relative_to(root.resolve()) for root in args.workdirs):
                raise ValueError("report output must be outside the scanned workdirs")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_fixture(root: Path, offsets: Sequence[int]) -> Path:
    assert len(offsets) <= MAX_ENTRIES
    root.mkdir(parents=True, exist_ok=True)
    nested = root / "nested"
    nested.mkdir(exist_ok=True)
    base = 1_700_000_000_000_000_000
    for index, offset in enumerate(offsets):
        path = nested / f"sample-{index}"
        path.touch()
        os.utime(path, ns=(base, base + offset))
    return root


def _dst_reports(root: Path) -> None:
    clean = _dst_fixture(root / "clean", (0, 0, 0))
    mixed = _dst_fixture(root / "mixed", (0, 2 * NS_PER_MS, 2 * NS_PER_MS))
    empty = _dst_fixture(root / "empty", ())
    singleton = _dst_fixture(root / "singleton", (0,))
    report = build_report((clean, mixed, empty, singleton, root / "missing"))
    assert not report["ok"] and report["flagged_workdirs"] == report["cluster_workdirs"] == 1
    assert report["incomplete_workdirs"] == 3
    assert [row["status"] for row in report["workdirs"]] == [
        "uniform", "nonuniform", "insufficient-files", "insufficient-files", "unreadable",
    ]
    assert build_report((clean,))["ok"]
    assert build_report((mixed,), window_ms=2)["ok"]
    assert _classify((100, 200, 300), 0) == ("nonuniform", False)
    assert _classify((100, 201, 202), 1) == ("nonuniform", True)
    assert "sample-" not in canon(report)


def _dst_faults(root: Path) -> None:
    clean = root / "clean"
    mixed = root / "mixed"
    outside = root / "outside"
    outside.symlink_to(mixed, target_is_directory=True)
    (clean / "ignored-link").symlink_to(outside, target_is_directory=True)
    (clean / "dangling-link").symlink_to(root / "absent")
    git = _dst_fixture(clean / ".git", (0, 100, 200))
    assert git.is_dir()
    report = build_report((clean, outside))
    assert report["workdirs"][0]["files_scanned"] == 3
    assert report["workdirs"][0]["status"] == "uniform"
    assert report["incomplete_workdirs"] == 1
    partial = build_report((clean, mixed), budget=1)
    assert partial["incomplete_workdirs"] == 2 and not partial["ok"]
    assert all(row["status"] == "entry limit exceeded" for row in partial["workdirs"])
    assert not build_report((mixed / "nested" / "sample-0",))["ok"]
    with patch("os.scandir", side_effect=PermissionError("simulated")):
        denied = build_report((clean,))
    assert denied["incomplete_workdirs"] == 1 and not denied["ok"]
    assert denied["workdirs"] == [{"workdir": 1, "status": "unreadable", "newest_cluster": False}]


def _dst_cli(root: Path) -> None:
    clean = str(root / "clean")
    mixed = str(root / "mixed")
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--strict" in output and "--out" in output and not errors
    code, output, errors = _capture((clean, "--json", "--strict"))
    assert code == 0 and not errors and json.loads(output)["ok"]
    code, output, errors = _capture((mixed, "--json", "--strict"))
    assert code == 1 and not errors and not json.loads(output)["ok"]
    expected = output
    code, output, errors = _capture((mixed, "--json"))
    assert code == 0 and output == expected and not errors
    target = root / "reports" / "mtime.json"
    code, output, errors = _capture((mixed, "--strict", "--json", "--out", str(target)))
    assert code == 1 and not output and not errors
    assert target.read_text(encoding="utf-8") == expected
    code, output, errors = _capture((mixed, "--strict", "--window-ms", "2"))
    assert code == 0 and "ok=True" in output and not errors
    for argv in ((), (clean, "--window-ms", "-1"), (clean, "--window-ms", "nan"),
                 (clean, "--window-ms", str(MAX_WINDOW_MS + 1)),
                 (clean, "--out", str(Path(clean) / "report.json"))):
        code, output, errors = _capture(argv)
        assert code == 2 and not output and "error:" in errors
    code, output, errors = _capture((str(root / "missing"), "--strict"))
    assert code == 1 and "incomplete_workdirs=1" in output and not errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="rs-mtime-dst-", dir=root) as temporary:
        scenario = Path(temporary)
        _dst_reports(scenario)
        _dst_faults(scenario)
        _dst_cli(scenario)


if __name__ == "__main__":
    raise SystemExit(main())
