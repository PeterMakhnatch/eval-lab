from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_ENTRIES = 20_000
MAX_WORKDIRS = 128


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.mtime_audit",
        description="Audit built workdirs for potential mtime metadata leakage without exposing file paths.",
    )
    parser.add_argument("workdirs", nargs="+", type=Path, help="quiescent built workdirs to audit")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on nonuniform or unmeasured workdirs")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _scan(root: Path) -> tuple[Counter[int], int]:
    assert isinstance(root, Path)
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError("not_directory")
    mtimes: Counter[int] = Counter()
    pending = [root]
    visited = 0
    unsupported = 0
    for _ in range(MAX_ENTRIES + 1):
        if not pending:
            break
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                visited += 1
                if visited > MAX_ENTRIES:
                    raise ValueError("entry_limit")
                if entry.name == ".git":
                    continue
                metadata = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(metadata.st_mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(metadata.st_mode):
                    mtimes[metadata.st_mtime_ns] += 1
                else:
                    unsupported += 1
    assert not pending
    assert sum(mtimes.values()) + unsupported <= visited <= MAX_ENTRIES
    return mtimes, unsupported


def _unmeasured(root: Path, reason: str) -> dict[str, Any]:
    return {
        "workdir": str(root),
        "status": "unmeasured",
        "reason": reason,
        "file_count": None,
        "mtime_groups": None,
        "newest_cluster_size": None,
    }


def audit_workdir(root: Path) -> dict[str, Any]:
    assert isinstance(root, Path)
    try:
        mtimes, unsupported = _scan(root)
    except OSError:
        return _unmeasured(root, "scan_error")
    except ValueError as exc:
        return _unmeasured(root, str(exc))
    if unsupported:
        return _unmeasured(root, "unsupported_entries")
    if not mtimes:
        return _unmeasured(root, "no_regular_files")
    count = sum(mtimes.values())
    newest = mtimes[max(mtimes)]
    assert 0 < newest <= count <= MAX_ENTRIES
    nonuniform = len(mtimes) > 1
    assert nonuniform == (newest < count)
    return {
        "workdir": str(root),
        "status": "potential_leak" if nonuniform else "uniform",
        "reason": "nonuniform_mtime" if nonuniform else None,
        "file_count": count,
        "mtime_groups": len(mtimes),
        "newest_cluster_size": newest,
    }


def build_report(workdirs: Sequence[Path]) -> dict[str, Any]:
    if not 0 < len(workdirs) <= MAX_WORKDIRS:
        raise ValueError(f"expected 1 to {MAX_WORKDIRS} workdirs")
    rows = [audit_workdir(root) for root in workdirs]
    findings = sum(row["status"] == "potential_leak" for row in rows)
    unmeasured = sum(row["status"] == "unmeasured" for row in rows)
    assert findings + unmeasured <= len(rows)
    return {
        "schema": SCHEMA,
        "ok": findings + unmeasured == 0,
        "workdirs_checked": len(rows),
        "findings_count": findings,
        "unmeasured_count": unmeasured,
        "workdirs": rows,
    }


def format_text(report: dict[str, Any]) -> str:
    lines = ["Repo suites mtime audit"]
    for row in report["workdirs"]:
        lines.append(
            f"{row['status']} {row['workdir']} files={row['file_count']} "
            f"mtime_groups={row['mtime_groups']} newest_cluster_size={row['newest_cluster_size']} "
            f"reason={row['reason']}"
        )
    for key in ("ok", "workdirs_checked", "findings_count", "unmeasured_count"):
        lines.append(f"{key}={report[key]}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.workdirs)
        rendered = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(rendered)
    return int(args.strict and not report["ok"])


def _fixture(root: Path) -> tuple[Path, Path, Path]:
    baseline = 1_000_000_000_000_000_000
    names = ("alpha.txt", "nested/beta.txt", "gamma.txt")
    paths = tuple(root / name for name in names)
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("sample\n", encoding="utf-8")
        os.utime(path, ns=(baseline, baseline))
    metadata = root / ".git" / "index"
    metadata.parent.mkdir()
    metadata.touch()
    os.utime(metadata, ns=(baseline + 10_000_000_000, baseline + 10_000_000_000))
    return paths[0], paths[1], paths[2]


def _dst_clusters(root: Path) -> None:
    paths = _fixture(root)
    clean = build_report((root,))
    row = clean["workdirs"][0]
    assert clean["ok"] and row["status"] == "uniform"
    assert row["file_count"] == row["newest_cluster_size"] == 3
    assert row["mtime_groups"] == 1
    newer = paths[0].stat().st_mtime_ns + 2_000_000_000
    for path in paths[1:]:
        os.utime(path, ns=(newer, newer))
    report = build_report((root,))
    row = report["workdirs"][0]
    assert not report["ok"] and report["findings_count"] == 1
    assert row["file_count"] == 3 and row["mtime_groups"] == 2
    assert row["status"] == "potential_leak" and row["newest_cluster_size"] == 2
    encoded = canon(report)
    assert all(path.name not in encoded for path in paths)
    assert str(newer) not in encoded
    assert canon(build_report((root,))) == encoded


def _dst_faults(root: Path) -> None:
    clean = root / "clean"
    paths = _fixture(clean)
    empty = root / "empty"
    empty.mkdir()
    missing = root / "missing"
    report = build_report((clean, empty, missing, paths[0]))
    assert not report["ok"] and report["unmeasured_count"] == 3
    assert [row["reason"] for row in report["workdirs"]] == [
        None, "no_regular_files", "scan_error", "not_directory",
    ]
    link = clean / "link"
    link.symlink_to(paths[0])
    assert audit_workdir(clean)["reason"] == "unsupported_entries"
    link.unlink()
    with patch.object(os, "scandir", side_effect=PermissionError("injected")):
        assert audit_workdir(clean)["reason"] == "scan_error"
    with patch(f"{__name__}.MAX_ENTRIES", 1):
        assert audit_workdir(clean)["reason"] == "entry_limit"
    assert audit_workdir(clean)["status"] == "uniform"


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, clean: Path, leak: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--strict" in output and not errors
    target = root / "nested" / "report.json"
    code, output, errors = _capture(lambda: main((str(clean), "--strict", "--json", "--out", str(target))))
    assert code == 0 and not errors and json.loads(output)["ok"]
    assert output == target.read_text(encoding="utf-8") == canon(json.loads(output)) + "\n"
    args = (str(clean), str(leak), "--json")
    code, output, errors = _capture(lambda: main((*args, "--strict")))
    assert code == 1 and not errors and json.loads(output)["findings_count"] == 1
    code, repeated, errors = _capture(lambda: main(args))
    assert code == 0 and output == repeated and not errors
    code, text, errors = _capture(lambda: main((str(leak),)))
    assert code == 0 and "potential_leak" in text and not errors
    code, output, errors = _capture(lambda: main((str(root / "absent"), "--strict", "--json")))
    assert code == 1 and not errors and json.loads(output)["unmeasured_count"] == 1
    code, output, errors = _capture(lambda: main(()))
    assert code == 2 and not output and "error:" in errors
    code, output, errors = _capture(lambda: main((str(clean),) * (MAX_WORKDIRS + 1)))
    assert code == 2 and not output and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-mtime-dst-", dir=root) as temporary:
        scratch = Path(temporary)
        leak = scratch / "leak"
        clean = scratch / "clean"
        _dst_clusters(leak)
        _fixture(clean)
        _dst_faults(scratch / "faults")
        _dst_cli(scratch, clean, leak)


if __name__ == "__main__":
    raise SystemExit(main())
