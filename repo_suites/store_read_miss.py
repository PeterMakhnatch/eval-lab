from __future__ import annotations

import argparse
import json
import random
import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import store
from .rt_common import canon

SCHEMA = 1
NOT_FOUND = "unable to open database file"
DEFAULT_NAME = "store.sqlite3"
TEMP_DISPLAY = f"<temp>/{DEFAULT_NAME}"
MAX_ANCESTORS = 64
MAX_DETAIL = 240
SIDECARS = ("", "-journal", "-wal", "-shm")
VIAS = ("api", "cli")
OUTCOMES = ("not_found", "no_error", "wrong_error")
SEEDED_FAULTS = ("masked", "parent", "sidecar", "swallow")
DST_SEEDS = tuple(range(1, 13))
Invoker = Callable[[str, str, Path], tuple[str, str]]

_API: dict[str, Callable[[Path], Any]] = {
    "stats": store.store_stats,
    "leaderboard": store.leaderboard,
    "reliability": store.reliability,
    "models": store.model_reliability,
    "cross-audit": store.cross_audit_summary,
    "query": lambda db: store.query_sql(db, "SELECT 1"),
    "search": lambda db: store.search_traces(db, "seat"),
    "diff": lambda db: store.diff_runs(db, "left", "right"),
}
_CLI_ARGS: dict[str, tuple[str, ...]] = {
    "stats": ("stats",),
    "leaderboard": ("leaderboard",),
    "reliability": ("reliability",),
    "models": ("models",),
    "cross-audit": ("cross-audit",),
    "query": ("query", "--sql", "SELECT 1"),
    "search": ("search", "seat"),
    "diff": ("diff", "left", "right"),
}
REPORTS = tuple(_API)
assert tuple(_CLI_ARGS) == REPORTS


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_read_miss",
        description=(
            "Run read-only store reports against a missing database and require a "
            "not-found error without creating a SQLite file."
        ),
    )
    parser.add_argument("--db", type=Path, help="missing database path to probe (default: a fresh temporary path)")
    parser.add_argument("--report", action="append", choices=REPORTS, help="probe only this report (repeatable)")
    parser.add_argument("--via", choices=(*VIAS, "both"), default="both", help="call the store API, its CLI, or both")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any check fails")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _detail(text: str) -> str:
    return text.strip()[:MAX_DETAIL]


def _api_call(name: str, db: Path) -> tuple[str, str]:
    try:
        _API[name](db)
    except sqlite3.OperationalError as exc:
        detail = _detail(str(exc))
        return ("not_found" if NOT_FOUND in detail else "wrong_error"), detail
    except (sqlite3.Error, OSError, ValueError) as exc:
        return "wrong_error", _detail(f"{type(exc).__name__}: {exc}")
    return "no_error", ""


def _cli_call(name: str, db: Path) -> tuple[str, str]:
    code, _, errors = _capture(lambda: store.main([*_CLI_ARGS[name], "--db", str(db)]))
    if code == 0:
        return "no_error", ""
    lines = errors.strip().splitlines()
    detail = _detail(lines[-1] if lines else f"exit {code}")
    if code == 2 and NOT_FOUND in detail:
        return "not_found", detail
    return "wrong_error", detail


def invoke_store(via: str, name: str, db: Path) -> tuple[str, str]:
    assert via in VIAS and name in REPORTS
    result = _api_call(name, db) if via == "api" else _cli_call(name, db)
    assert result[0] in OUTCOMES
    return result


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _watch(db: Path) -> tuple[Path, tuple[Path, ...]]:
    if not db.name:
        raise ValueError(f"database path needs a file name: {db}")
    missing: list[Path] = []
    anchor = db.parent
    for _ in range(MAX_ANCESTORS):
        if _exists(anchor):
            break
        missing.append(anchor)
        anchor = anchor.parent
    else:
        raise ValueError(f"database path has more than {MAX_ANCESTORS} missing ancestors: {db}")
    if not anchor.is_dir():
        raise ValueError(f"database ancestor is not a directory: {anchor}")
    files = tuple(db.with_name(db.name + suffix) for suffix in SIDECARS)
    present = [path for path in files if _exists(path)]
    if present:
        raise ValueError(f"database path already exists: {present[0]}")
    return anchor, (*files, *missing)


def _created(anchor: Path, candidates: Sequence[Path]) -> list[str]:
    return sorted(path.relative_to(anchor).as_posix() for path in candidates if _exists(path))


def _cleanup(candidates: Sequence[Path]) -> None:
    for path in candidates:
        if path.is_dir() and not path.is_symlink():
            path.rmdir()
        elif _exists(path):
            path.unlink()


def _check(via: str, name: str, db: Path, watch: tuple[Path, tuple[Path, ...]], invoker: Invoker) -> dict[str, Any]:
    anchor, candidates = watch
    assert not _created(anchor, candidates)
    outcome, detail = invoker(via, name, db)
    assert outcome in OUTCOMES
    created = _created(anchor, candidates)
    _cleanup(candidates)
    assert not _created(anchor, candidates)
    return {
        "report": name,
        "via": via,
        "outcome": outcome,
        "detail": detail,
        "created": created,
        "ok": outcome == "not_found" and not created,
    }


def probe(
    db: Path,
    reports: Sequence[str] = REPORTS,
    vias: Sequence[str] = VIAS,
    invoker: Invoker = invoke_store,
    display: str | None = None,
) -> dict[str, Any]:
    assert isinstance(db, Path)
    assert 0 < len(reports) <= len(REPORTS) and set(reports) <= set(REPORTS)
    assert 0 < len(vias) <= len(VIAS) and set(vias) <= set(VIAS)
    watch = _watch(db)
    checks = [_check(via, name, db, watch, invoker) for name in reports for via in vias]
    failures = sum(not row["ok"] for row in checks)
    assert len(checks) == len(reports) * len(vias)
    return {
        "schema": SCHEMA,
        "db": str(db) if display is None else display,
        "expected_error": NOT_FOUND,
        "check_count": len(checks),
        "failures": failures,
        "ok": failures == 0,
        "checks": checks,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"store read miss: db={report['db']} checks={report['check_count']} "
        f"failures={report['failures']} ok={str(report['ok']).lower()}"
    ]
    for row in report["checks"]:
        status = "ok" if row["ok"] else "FAIL"
        created = ",".join(row["created"]) or "none"
        lines.append(
            f"{status} report={row['report']} via={row['via']} outcome={row['outcome']} "
            f"created={created} detail={row['detail'] or '-'}"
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


def _run(args: argparse.Namespace) -> dict[str, Any]:
    reports = tuple(name for name in REPORTS if args.report is None or name in args.report)
    vias = VIAS if args.via == "both" else (args.via,)
    if args.db is not None:
        return probe(args.db, reports, vias)
    with tempfile.TemporaryDirectory(prefix="repo-suites-store-read-miss-") as temporary:
        return probe(Path(temporary) / DEFAULT_NAME, reports, vias, display=TEMP_DISPLAY)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _emit(args, _run(args))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _targeted(fault: str, target: tuple[str, str]) -> Invoker:
    assert fault in SEEDED_FAULTS

    def invoke(via: str, name: str, db: Path) -> tuple[str, str]:
        if (via, name) != target:
            return invoke_store(via, name, db)
        if fault == "swallow":
            return "no_error", ""
        if fault == "masked":
            return "wrong_error", "database is locked"
        db.parent.mkdir(parents=True, exist_ok=True)
        if fault == "sidecar":
            db.with_name(db.name + "-journal").write_bytes(b"")
        return invoke_store(via, name, db)

    return invoke


def _seeded_expectation(fault: str) -> tuple[str, list[str]]:
    expected = {
        "masked": ("wrong_error", []),
        "parent": ("not_found", ["absent"]),
        "sidecar": ("not_found", ["absent", f"absent/{DEFAULT_NAME}-journal"]),
        "swallow": ("no_error", []),
    }
    return expected[fault]


def _dst_seed(root: Path, seed: int) -> str:
    rng = random.Random(seed)
    fault = rng.choice(SEEDED_FAULTS)
    target = (rng.choice(VIAS), rng.choice(REPORTS))
    base = root / f"seed-{seed}"
    base.mkdir()
    db = base / "absent" / DEFAULT_NAME
    first = probe(db, invoker=_targeted(fault, target), display="<seed>")
    second = probe(db, invoker=_targeted(fault, target), display="<seed>")
    assert canon(first) == canon(second)
    failed = [row for row in first["checks"] if not row["ok"]]
    assert first["failures"] == len(failed) == 1 and not first["ok"]
    assert (failed[0]["via"], failed[0]["report"]) == target
    assert (failed[0]["outcome"], failed[0]["created"]) == _seeded_expectation(fault)
    assert list(base.iterdir()) == []
    return fault


def _dst_clean(root: Path) -> None:
    nested = root / "clean" / "nested" / DEFAULT_NAME
    first = probe(nested, display="<clean>")
    assert first["ok"] and first["check_count"] == len(REPORTS) * len(VIAS)
    assert all(row["outcome"] == "not_found" and not row["created"] for row in first["checks"])
    assert canon(first) == canon(probe(nested, display="<clean>"))
    assert not (root / "clean").exists()
    flat = probe(root / DEFAULT_NAME, ("stats", "search"), ("cli",))
    assert flat["ok"] and flat["check_count"] == 2
    assert not _exists(root / DEFAULT_NAME)


def _dst_boundary(root: Path) -> None:
    db = root / "boundary.sqlite3"
    with patch.object(store, "_readonly", side_effect=lambda path: sqlite3.connect(path)):
        writable = probe(db)
    assert writable["failures"] == writable["check_count"]
    assert all(row["created"] == [db.name] and row["outcome"] != "not_found" for row in writable["checks"])
    with patch.object(store, "_readonly", side_effect=sqlite3.OperationalError("database is locked")):
        locked = probe(db)
    assert all(row["outcome"] == "wrong_error" and "locked" in row["detail"] for row in locked["checks"])
    with patch.object(store, "_readonly", side_effect=PermissionError(13, "Permission denied")):
        denied = probe(db, ("stats",))
    rows = {row["via"]: row for row in denied["checks"]}
    assert rows["api"]["detail"].startswith("PermissionError") and rows["cli"]["outcome"] == "wrong_error"
    assert not denied["ok"] and not _exists(db)


def _dst_usage(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--report" in output and "--strict" in output and errors == ""
    existing = root / "existing.sqlite3"
    existing.write_bytes(b"keep")
    for argv in (("--report", "nope"), ("--via", "x"), ("--db", str(existing)), ("--db", "")):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors
    assert existing.read_bytes() == b"keep"
    code, output, errors = _capture(lambda: main(("--report", "stats")))
    assert code == 0 and errors == "" and output.startswith(f"store read miss: db={TEMP_DISPLAY} checks=2")


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--json", "--strict")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    assert report["ok"] and report["db"] == TEMP_DISPLAY and report["check_count"] == len(REPORTS) * len(VIAS)
    db = root / "cli" / "miss.sqlite3"
    target = root / "out" / "miss.json"
    argv = ("--db", str(db), "--report", "query", "--report", "stats", "--report", "query", "--via", "api", "--json")
    code, output, errors = _capture(lambda: main((*argv, "--out", str(target))))
    written = json.loads(target.read_text(encoding="utf-8"))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(written) + "\n"
    assert [row["report"] for row in written["checks"]] == ["stats", "query"] and written["ok"]
    assert not (root / "cli").exists()
    flat = ("--db", str(root / "strict.sqlite3"), "--report", "diff", "--json")
    with patch.object(store, "_readonly", side_effect=lambda path: sqlite3.connect(path)):
        strict = _capture(lambda: main((*flat, "--strict")))
        lenient = _capture(lambda: main(flat))
    assert strict[0] == 1 and lenient[0] == 0 and strict[1] == lenient[1]
    assert not json.loads(strict[1])["ok"] and not _exists(root / "strict.sqlite3")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-store-read-miss-dst-", dir=root) as raw:
        work = Path(raw)
        _dst_clean(work)
        _dst_boundary(work)
        faults = {_dst_seed(work, seed) for seed in DST_SEEDS}
        assert faults == set(SEEDED_FAULTS)
        _dst_usage(work)
        _dst_cli(work)
    args = build_parser().parse_args(())
    assert args.db is None and args.report is None and args.out is None
    assert args.via == "both" and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
