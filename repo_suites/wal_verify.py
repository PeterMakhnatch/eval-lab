from __future__ import annotations

import argparse
import json
import os
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import rt_common
from .rt_common import canon

MAX_DIRECTORY_ENTRIES = 100_000
_MARKERS = frozenset(("events.wal", "events.jsonl", "summary.json", "report.json"))
_BUNDLE_HEADERS = frozenset((b"# v2 git bundle", b"# v3 git bundle"))
DBRow = tuple[str, Any, Any]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites store verify-wal")
    parser.add_argument("--runs-dir", type=Path)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--limit", type=int, default=5000)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _issue(run_dir: Path, code: str, detail: str) -> dict[str, str]:
    assert code and detail
    return {"run": str(run_dir), "code": code, "detail": detail}


def _error_text(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


def _discover_runs(runs_dir: Path, limit: int) -> list[Path]:
    root = runs_dir.resolve()
    if not root.is_dir():
        raise ValueError(f"runs directory not found: {runs_dir}")
    found: list[Path] = []
    seen: set[Path] = set()
    pending = [root]
    scanned = 0
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
        scanned += len(entries)
        if scanned > MAX_DIRECTORY_ENTRIES:
            raise ValueError(f"directory scan exceeds {MAX_DIRECTORY_ENTRIES} entries")
        children = []
        is_run = False
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.name in _MARKERS and entry.is_file(follow_symlinks=False):
                is_run = True
            if entry.is_dir(follow_symlinks=False):
                children.append(Path(entry.path))
        if is_run:
            resolved = directory.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(resolved)
                if len(found) == limit:
                    break
        pending.extend(reversed(children))
    assert len(found) <= limit
    return found


def _load_db(db_path: Path, limit: int) -> dict[Path, list[DBRow]]:
    resolved = db_path.resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    grouped: dict[Path, list[DBRow]] = {}
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            "SELECT path,run_key,wal_head,chain_ok FROM runs ORDER BY path,run_key LIMIT ?",
            (limit,),
        )
        for raw_path, run_key, wal_head, chain_ok in rows:
            if not isinstance(raw_path, str) or not raw_path:
                raise ValueError("runs.path must be a non-empty string")
            if not isinstance(run_key, str) or not run_key:
                raise ValueError(f"invalid run_key for path {raw_path}")
            path = Path(raw_path)
            if not path.is_absolute():
                path = resolved.parent / path
            grouped.setdefault(path.resolve(), []).append((run_key, wal_head, chain_ok))
    assert sum(len(items) for items in grouped.values()) <= limit
    return grouped


def _read_wal(run_dir: Path) -> tuple[list[dict[str, Any]], str, list[dict[str, str]]]:
    primary = run_dir / "events.wal"
    legacy = run_dir / "events.jsonl"
    path = primary if _present(primary) else legacy
    if not _present(path):
        issue = _issue(run_dir, "missing_wal", "events.wal and events.jsonl are absent")
        return [], "missing", [issue]
    try:
        rows, error = rt_common.read_chain(path)
    except (OSError, ValueError, RecursionError) as exc:
        issue = _issue(run_dir, "wal_read", f"{path.name}: {_error_text(exc)}")
        return [], "unreadable", [issue]
    if error:
        return rows, error, [_issue(run_dir, "wal_corrupt", f"{path.name}: {error}")]
    return rows, "", []


def _reject_constant(value: str) -> None:
    raise ValueError(f"nonstandard JSON constant: {value}")


def _json_issue(run_dir: Path, name: str) -> dict[str, str] | None:
    path = run_dir / name
    if not _present(path):
        return None
    code = "invalid_summary" if name == "summary.json" else "invalid_report"
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("not a regular file")
        json.loads(path.read_bytes(), parse_constant=_reject_constant)
    except (OSError, ValueError, RecursionError) as exc:
        return _issue(run_dir, code, f"{name}: {_error_text(exc)}")
    return None


def _bundle_issue(run_dir: Path) -> dict[str, str] | None:
    primary = run_dir / "bundle.bundle"
    fallback = run_dir / "repo.bundle"
    path = primary if _present(primary) else fallback
    if not _present(path):
        return None
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("not a regular file")
        with path.open("rb") as handle:
            header = handle.readline(128)
    except (OSError, ValueError) as exc:
        return _issue(run_dir, "invalid_bundle", f"{path.name}: {_error_text(exc)}")
    if not header:
        return _issue(run_dir, "empty_bundle", f"{path.name}: empty bundle")
    if header.rstrip(b"\r\n") not in _BUNDLE_HEADERS:
        return _issue(run_dir, "invalid_bundle", f"{path.name}: bad header {header[:80]!r}")
    return None


def _local_verification(run_dir: Path) -> tuple[str, bool, list[dict[str, str]]]:
    rows, error, issues = _read_wal(run_dir)
    for name in ("summary.json", "report.json"):
        issue = _json_issue(run_dir, name)
        if issue is not None:
            issues.append(issue)
    bundle_issue = _bundle_issue(run_dir)
    if bundle_issue is not None:
        issues.append(bundle_issue)
    head = rows[-1]["entry_hash"] if rows else ""
    return head, not error, issues


def _db_issues(
    run_dir: Path, stored_rows: Sequence[DBRow], live_head: str, live_chain_ok: bool
) -> list[dict[str, str]]:
    issues = []
    live_chain = int(live_chain_ok)
    for run_key, stored_head, stored_chain in stored_rows:
        if stored_head != live_head:
            detail = (
                f"run_key={run_key} wal_head stored={stored_head!r} live={live_head!r}"
            )
            issues.append(_issue(run_dir, "db_wal_head", detail))
        if stored_chain != live_chain:
            detail = (
                f"run_key={run_key} chain_ok stored={stored_chain!r} live={live_chain!r}"
            )
            issues.append(_issue(run_dir, "db_chain_ok", detail))
    return issues


def verify_runs(
    runs_dir: Path | None = None, db_path: Path | None = None, limit: int = 5000
) -> dict[str, Any]:
    if runs_dir is None and db_path is None:
        raise ValueError("at least one of runs_dir and db_path is required")
    if type(limit) is not int or limit <= 0:
        raise ValueError("limit must be a positive integer")
    discovered = _discover_runs(runs_dir, limit) if runs_dir is not None else []
    stored = _load_db(db_path, limit) if db_path is not None else {}
    selected = sorted(set(discovered) | set(stored), key=str)[:limit]
    issues: list[dict[str, str]] = []
    ok_count = 0
    corrupt_count = 0
    db_mismatch_count = 0
    for run_dir in selected:
        live_head, live_chain_ok, local_issues = _local_verification(run_dir)
        mismatch_issues = _db_issues(
            run_dir, stored.get(run_dir, []), live_head, live_chain_ok
        )
        corrupt_count += bool(local_issues)
        db_mismatch_count += bool(mismatch_issues)
        ok_count += not local_issues and not mismatch_issues
        issues.extend(local_issues)
        issues.extend(mismatch_issues)
    report = {
        "checked": len(selected),
        "ok_count": ok_count,
        "corrupt_count": corrupt_count,
        "db_mismatch_count": db_mismatch_count,
        "issues": issues,
    }
    assert ok_count + corrupt_count <= len(selected) <= limit
    assert 0 <= db_mismatch_count <= len(selected)
    return report


def _format_human(report: Mapping[str, Any]) -> str:
    lines = [
        f"checked: {report['checked']}",
        f"ok_count: {report['ok_count']}",
        f"corrupt_count: {report['corrupt_count']}",
        f"db_mismatch_count: {report['db_mismatch_count']}",
        f"issues: {len(report['issues'])}",
    ]
    for issue in report["issues"]:
        detail = " ".join(issue["detail"].split())
        lines.append(f"{issue['run']}: {issue['code']}: {detail}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.runs_dir is None and args.db is None:
        parser.error("at least one of --runs-dir and --db is required")
    if args.limit <= 0:
        parser.error("--limit must be a positive integer")
    try:
        report = verify_runs(args.runs_dir, args.db, args.limit)
        text = canon(report) if args.json else _format_human(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(_error_text(exc))
    return 1 if args.strict and report["issues"] else 0


def _dst_wal(run_dir: Path, legacy: bool = False) -> None:
    from ._sim_platform import synth_wal

    entries = [(float(seq), "event", "seat", {"seq": seq}) for seq in (1, 2)]
    synth_wal(run_dir, entries)
    if not legacy:
        (run_dir / "events.jsonl").rename(run_dir / "events.wal")


def _dst_rows(run_dir: Path) -> list[dict[str, Any]]:
    path = run_dir / "events.wal"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _dst_write_rows(run_dir: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    text = "\n".join(canon(row) for row in rows) + "\n"
    (run_dir / "events.wal").write_text(text, encoding="utf-8")


def _dst_wal_faults(root: Path) -> None:
    healthy = root / "healthy"
    _dst_wal(healthy)
    (healthy / "summary.json").write_text('{"status":"ok"}', encoding="utf-8")
    (healthy / "report.json").write_text('{"reward":1}', encoding="utf-8")
    (healthy / "bundle.bundle").write_bytes(b"# v2 git bundle\npayload")
    legacy = root / "legacy"
    _dst_wal(legacy, legacy=True)
    (legacy / "repo.bundle").write_bytes(b"# v3 git bundle\npayload")
    missing = root / "missing"
    missing.mkdir()
    (missing / "summary.json").write_text("{}", encoding="utf-8")
    tampered = root / "tampered"
    _dst_wal(tampered)
    rows = _dst_rows(tampered)
    rows[1]["entry_hash"] = "0" * 64
    _dst_write_rows(tampered, rows)
    prev_bad = root / "prev_bad"
    _dst_wal(prev_bad)
    rows = _dst_rows(prev_bad)
    rows[1]["prev_hash"] = "f" * 64
    rows[1]["entry_hash"] = rt_common.entry_hash(rows[1])
    _dst_write_rows(prev_bad, rows)
    truncated = root / "truncated"
    _dst_wal(truncated)
    path = truncated / "events.wal"
    path.write_bytes(path.read_bytes()[:-1])
    malformed = root / "malformed"
    _dst_wal(malformed, legacy=True)
    valid_prefix = (malformed / "events.jsonl").read_bytes().splitlines(keepends=True)[0]
    (malformed / "events.wal").write_bytes(valid_prefix + b"{not-json}\n")
    report = verify_runs(root)
    assert set(report) == {"checked", "ok_count", "corrupt_count", "db_mismatch_count", "issues"}
    assert (report["checked"], report["ok_count"], report["corrupt_count"]) == (7, 2, 5)
    assert report["db_mismatch_count"] == 0
    by_run: dict[str, list[str]] = {}
    for issue in report["issues"]:
        by_run.setdefault(Path(issue["run"]).name, []).append(issue["code"])
    assert by_run["missing"] == ["missing_wal"]
    assert by_run["tampered"] == ["wal_corrupt"]
    assert by_run["prev_bad"] == ["wal_corrupt"]
    assert by_run["truncated"] == ["wal_corrupt"]
    assert by_run["malformed"] == ["wal_corrupt"]
    assert verify_runs(root) == report


def _dst_artifact_faults(root: Path) -> None:
    cases = ("bad_summary", "bad_report", "bad_utf8", "empty_bundle", "bad_bundle")
    for name in cases:
        _dst_wal(root / name)
    (root / "bad_summary" / "summary.json").write_text("{bad", encoding="utf-8")
    (root / "bad_report" / "report.json").write_text('{"value":NaN}', encoding="utf-8")
    (root / "bad_utf8" / "summary.json").write_bytes(b"\xff")
    (root / "empty_bundle" / "bundle.bundle").touch()
    (root / "empty_bundle" / "repo.bundle").write_bytes(b"# v2 git bundle\n")
    (root / "bad_bundle" / "repo.bundle").write_bytes(b"# v1 git bundle\n")
    report = verify_runs(root)
    assert report["checked"] == report["corrupt_count"] == len(cases)
    assert report["ok_count"] == report["db_mismatch_count"] == 0
    expected = {
        "bad_summary": "invalid_summary",
        "bad_report": "invalid_report",
        "bad_utf8": "invalid_summary",
        "empty_bundle": "empty_bundle",
        "bad_bundle": "invalid_bundle",
    }
    actual = {Path(issue["run"]).name: issue["code"] for issue in report["issues"]}
    assert actual == expected


def _dst_db(root: Path, rows: Sequence[tuple[str, str, str, int]]) -> Path:
    path = root / "runs.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE runs(path TEXT,run_key TEXT PRIMARY KEY,wal_head TEXT,chain_ok INTEGER)"
        )
        conn.executemany("INSERT INTO runs VALUES (?,?,?,?)", rows)
    return path


def _dst_db_checks(root: Path) -> None:
    runs = root / "runs"
    names = ("chain_bad", "good", "head_bad")
    for name in names:
        _dst_wal(runs / name)
    heads = {name: _dst_rows(runs / name)[-1]["entry_hash"] for name in names}
    db = _dst_db(root, [
        ("runs/chain_bad", "chain-key", heads["chain_bad"], 0),
        ("runs/good", "good-key", heads["good"], 1),
        ("runs/head_bad", "head-key", "0" * 64, 0),
    ])
    report = verify_runs(runs, db)
    assert report == verify_runs(db_path=db)
    assert (report["checked"], report["ok_count"], report["corrupt_count"]) == (3, 1, 0)
    assert report["db_mismatch_count"] == 2 and len(report["issues"]) == 3
    details = [issue["detail"] for issue in report["issues"]]
    assert any("run_key=head-key" in text and "stored=" in text and "live=" in text for text in details)
    assert any("run_key=chain-key" in text and "chain_ok" in text for text in details)
    limited = verify_runs(runs, db, limit=1)
    assert limited["checked"] == 1 and limited["db_mismatch_count"] == 1
    assert limited["issues"][0]["detail"].startswith("run_key=chain-key")


def _dst_determinism(root: Path) -> None:
    import random

    from ._sim_platform import synth_wal

    payloads = []
    reports = []
    for name in ("first", "second"):
        run_dir = root / name / "run"
        rng = random.Random(918273)
        entries = [
            (rng.random(), f"kind{seq}", None, {"value": rng.randrange(1000)})
            for seq in range(4)
        ]
        synth_wal(run_dir, entries)
        payloads.append((run_dir / "events.jsonl").read_bytes())
        reports.append(verify_runs(run_dir.parent))
    assert payloads[0] == payloads[1]
    assert reports[0] == reports[1]
    assert canon(reports[0]) == canon(reports[1])


def _dst_expect_parser(argv: Sequence[str]) -> None:
    stderr = StringIO()
    try:
        with redirect_stderr(stderr), redirect_stdout(StringIO()):
            main(argv)
    except SystemExit as exc:
        assert exc.code == 2, (argv, exc.code)
    else:
        raise AssertionError(argv)
    assert "Traceback" not in stderr.getvalue()


def _dst_expect_value(kwargs: dict[str, Any]) -> None:
    try:
        verify_runs(**kwargs)
    except ValueError:
        return
    raise AssertionError(kwargs)


def _dst_cli(root: Path) -> None:
    clean = root / "clean"
    corrupt = root / "corrupt"
    _dst_wal(clean / "good")
    (corrupt / "bad").mkdir(parents=True)
    (corrupt / "bad" / "summary.json").write_text("{}", encoding="utf-8")
    clean_report = verify_runs(clean)
    corrupt_report = verify_runs(corrupt)
    with redirect_stdout(StringIO()) as output:
        assert main(["--runs-dir", str(clean), "--json", "--strict"]) == 0
    assert output.getvalue() == canon(clean_report) + "\n"
    with redirect_stdout(StringIO()) as output:
        assert main(["--runs-dir", str(corrupt)]) == 0
    assert "corrupt_count: 1" in output.getvalue() and "missing_wal" in output.getvalue()
    with redirect_stdout(StringIO()):
        assert main(["--runs-dir", str(corrupt), "--strict"]) == 1
    out = root / "nested" / "report.json"
    with redirect_stdout(StringIO()) as output:
        assert main(["--runs-dir", str(corrupt), "--json", "--out", str(out), "--strict"]) == 1
    assert output.getvalue() == ""
    assert out.read_text(encoding="utf-8") == canon(corrupt_report) + "\n"
    with redirect_stdout(StringIO()) as output:
        assert main(["--runs-dir", str(clean)]) == 0
    assert output.getvalue().startswith("checked: 1\nok_count: 1\n")
    for argv in (
        [], ["--limit", "0"], ["--runs-dir", str(clean), "--limit", "-1"],
        ["--runs-dir", str(clean), "--limit", "abc"],
        ["--runs-dir", str(root / "absent")], ["--db", str(root / "absent.db")],
        ["--runs-dir", str(clean), "--out", str(root)],
    ):
        _dst_expect_parser(argv)
    _dst_expect_value({})
    _dst_expect_value({"runs_dir": clean, "limit": 0})


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_wal_faults(root / "wal")
    _dst_artifact_faults(root / "artifacts")
    _dst_db_checks(root / "database")
    _dst_determinism(root / "determinism")
    _dst_cli(root / "cli")


if __name__ == "__main__":
    raise SystemExit(main())
