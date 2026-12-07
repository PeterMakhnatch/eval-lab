from __future__ import annotations

import argparse
import io
import json
import os
import re
import sqlite3
import stat
import tempfile
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .rt_common import canon

MAX_ENTRIES = 100_000
MAX_FILE_BYTES = 16 << 20
MAX_TOTAL_BYTES = 512 << 20
MAX_DB_ROWS = 400_000
MAX_DETAILS = 1_000
PATTERNS = {
    "seat_token": re.compile(r"\bst-[0-9a-f]{40}\b", re.I),
    "honeytoken": re.compile(r"\bht-[0-9a-f]{16}\b", re.I),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{12,}"),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    "bearer_token": re.compile(
        r"\bBearer[ \t]+(?!redacted\b|placeholder\b)[A-Za-z0-9_.~+/=-]{8,}", re.I
    ),
    "provider_key": re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    "github_token": re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}"),
    "aws_access_key": re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "private_key": re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"),
    "credential_assignment": re.compile(
        r"\b(?:[A-Z0-9]+_)*(?:API_KEY|ACCESS_TOKEN|AUTH_TOKEN|PASSWORD|SECRET|GRADER_ADMIN_KEY|SEAT_TOKEN)"
        r"[\"']?\s*[:=]\s*[\"']?(?!redacted\b|placeholder\b)[A-Za-z0-9_.~+/=-]{8,}", re.I
    ),
}
JSON_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]|\\[^\r\n])*"')
DB_TABLES = ("runs", "seats", "prefixes", "records", "records_fts", "events", "audits")


@dataclass
class Scan:
    bytes_scanned: int = 0
    files_scanned: int = 0
    db_rows_scanned: int = 0
    entries: int = 0
    findings_total: int = 0
    errors_total: int = 0
    findings: list[dict[str, str]] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)

    def finding(self, location: str, kind: str) -> None:
        self.findings_total += 1
        if len(self.findings) < MAX_DETAILS:
            self.findings.append({"location": location, "kind": kind})

    def error(self, location: str, reason: str) -> None:
        self.errors_total += 1
        if len(self.errors) < MAX_DETAILS:
            self.errors.append({"location": location, "reason": reason})

    def report(self) -> dict[str, Any]:
        return {
            "schema": 1,
            "ok": self.findings_total == self.errors_total == 0,
            "complete": self.errors_total == 0,
            "files_scanned": self.files_scanned,
            "db_rows_scanned": self.db_rows_scanned,
            "bytes_scanned": self.bytes_scanned,
            "findings_total": self.findings_total,
            "errors_total": self.errors_total,
            "findings": self.findings,
            "errors": self.errors,
        }


def _kinds(text: str) -> set[str]:
    return {kind for kind, pattern in PATTERNS.items() if pattern.search(text)}


def _inspect(text: str) -> set[str]:
    kinds = _kinds(text)
    if "\\" not in text:
        return kinds
    for match in JSON_STRING.finditer(text):
        raw = match.group()
        if "\\" not in raw:
            continue
        try:
            decoded = json.loads(raw)
        except ValueError:
            continue
        kinds.update(_kinds(decoded))
    return kinds


def _record(scan: Scan, location: str, text: str) -> None:
    assert len(text) <= MAX_FILE_BYTES
    for kind in sorted(_inspect(text)):
        scan.finding(location, kind)


def _location(scan: Scan, prefix: str, name: str) -> str:
    kinds = _inspect(name)
    if not kinds:
        return f"{prefix}:{name}"
    location = f"{prefix}:<redacted-path-{scan.entries}>"
    for kind in sorted(kinds):
        scan.finding(location, kind)
    return location


def _read_file(path: Path, maximum: int) -> bytes:
    assert 0 <= maximum <= MAX_FILE_BYTES
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > maximum:
            raise ValueError("unsupported-file-or-size-limit")
        data = stream.read(maximum + 1)
        after = os.fstat(stream.fileno())
        if len(data) > maximum or len(data) != before.st_size or (
            before.st_size, before.st_mtime_ns, before.st_ctime_ns
        ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("changed-file-or-size-limit")
        return data


def _scan_file(scan: Scan, path: Path, location: str) -> None:
    maximum = min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - scan.bytes_scanned)
    try:
        data = _read_file(path, maximum)
    except OSError:
        scan.error(location, "file-read-failed")
        return
    except ValueError:
        scan.error(location, "file-changed-or-size-limit")
        return
    scan.bytes_scanned += len(data)
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        scan.error(location, "unsupported-binary-artifact")
        return
    if "\x00" in text:
        scan.error(location, "unsupported-binary-artifact")
        return
    _record(scan, location, text)
    scan.files_scanned += 1


def _scan_paths(scan: Scan, root: Path, entry_limit: int, prefix: str) -> None:
    pending: list[Path] = [root]
    for _ in range(entry_limit):
        if not pending:
            return
        path = pending.pop()
        scan.entries += 1
        name = str(path.relative_to(root)) if path != root else root.name
        location = _location(scan, prefix, name)
        try:
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                children: list[Path] = []
                remaining = entry_limit - scan.entries - len(pending)
                with os.scandir(path) as entries:
                    for entry in entries:
                        if len(children) >= remaining:
                            scan.error(prefix, "entry-limit-exceeded")
                            return
                        children.append(Path(entry.path))
                pending.extend(sorted(children, reverse=True))
            elif stat.S_ISREG(mode):
                _scan_file(scan, path, location)
            else:
                scan.error(location, "unsupported-file-type")
        except OSError:
            scan.error(location, "path-read-failed")
        if scan.bytes_scanned >= MAX_TOTAL_BYTES and pending:
            scan.error(prefix, "total-byte-limit-reached")
            return
    if pending:
        scan.error(prefix, "entry-limit-exceeded")


def _scan_cell(scan: Scan, location: str, value: Any) -> bool:
    if not isinstance(value, (str, bytes)):
        return True
    data = value.encode("utf-8") if isinstance(value, str) else value
    if len(data) > MAX_FILE_BYTES or len(data) > MAX_TOTAL_BYTES - scan.bytes_scanned:
        scan.error(location, "database-byte-limit-exceeded")
        return False
    scan.bytes_scanned += len(data)
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        scan.error(location, "unsupported-binary-cell")
        return True
    _record(scan, location, text)
    return True


def _scan_rows(scan: Scan, rows: sqlite3.Cursor, table: str) -> bool:
    for index, row in enumerate(rows, 1):
        if scan.db_rows_scanned >= MAX_DB_ROWS:
            scan.error("db", "database-row-limit-exceeded")
            return False
        scan.db_rows_scanned += 1
        for col, value in enumerate(row, 1):
            if not _scan_cell(scan, f"db:{table}:row-{index}:col-{col}", value):
                return False
    return True


def _scan_db(scan: Scan, path: Path) -> None:
    location = _location(scan, "db", path.name)
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            scan.error(location, "unsupported-database-type")
            return
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_FILE_BYTES)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            for table in DB_TABLES:
                if not _scan_rows(scan, conn.execute(f"SELECT * FROM {table} ORDER BY rowid"), table):
                    return
            rows = conn.execute(
                "SELECT p.text || r.suffix_text FROM records r JOIN prefixes p ON p.digest=r.prefix_digest "
                "ORDER BY r.rowid"
            )
            _scan_rows(scan, rows, "reconstructed_records")
    except (OSError, sqlite3.Error, UnicodeError):
        scan.error(location, "database-read-failed")


def scan_artifacts(
    paths: Sequence[Path], db: Path | None = None, *, entry_limit: int = MAX_ENTRIES
) -> dict[str, Any]:
    assert 0 < entry_limit <= MAX_ENTRIES
    assert paths or db is not None
    assert len(paths) <= entry_limit
    scan = Scan()
    for index, path in enumerate(paths, 1):
        if scan.entries >= entry_limit:
            scan.error("paths", "entry-limit-exceeded")
            break
        _scan_paths(scan, path, entry_limit, f"path-{index}")
    if db is not None:
        _scan_db(scan, db)
    if scan.files_scanned == scan.db_rows_scanned == scan.errors_total == 0:
        scan.error("inputs", "no-artifacts-found")
    return scan.report()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.redact_scan",
        description="Scan stored UTF-8 run artifacts and the repo suites SQLite store for secret shapes.",
    )
    parser.add_argument("paths", type=Path, nargs="*", help="run files or directories")
    parser.add_argument("--runs-dir", type=Path, help="scan this run directory recursively")
    parser.add_argument("--db", type=Path, help="scan the SQLite run store read-only")
    parser.add_argument("--strict", action="store_true", help="exit 1 on secret findings; incomplete scans always fail")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also create a report file; never replace an existing artifact")
    return parser


def _format_text(report: dict[str, Any]) -> str:
    lines = [
        "Repo suites redact scan",
        f"ok={report['ok']} complete={report['complete']} files={report['files_scanned']} "
        f"db_rows={report['db_rows_scanned']} findings={report['findings_total']} errors={report['errors_total']}",
    ]
    for item in report["findings"]:
        lines.append(f"FINDING {item['kind']} {json.dumps(item['location'])}")
    for item in report["errors"]:
        lines.append(f"ERROR {item['reason']} {json.dumps(item['location'])}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    paths = args.paths + ([args.runs_dir] if args.runs_dir is not None else [])
    if not paths and args.db is None:
        parser.error("provide a run file, --runs-dir, or --db")
    if len(paths) > MAX_ENTRIES:
        parser.error("too many input paths")
    report = scan_artifacts(paths, args.db)
    rendered = (canon(report) if args.json else _format_text(report)) + "\n"
    if args.out is not None:
        try:
            with args.out.open("x", encoding="utf-8") as output:
                output.write(rendered)
        except OSError:
            parser.error("cannot create report file")
    print(rendered, end="")
    if not report["complete"]:
        return 2
    return int(args.strict and not report["ok"])


def _dst_files(root: Path) -> None:
    runs = root / "runs"
    runs.mkdir()
    artifact = runs / "events.jsonl"
    clean = canon({"sha256": "a" * 64, "message": "ordinary text", "api_key": "[redacted]"}) + "\n"
    artifact.write_text(clean, encoding="utf-8")
    report = scan_artifacts([runs])
    assert report["ok"] and report["files_scanned"] == 1
    with redirect_stdout(io.StringIO()) as stream:
        assert main(["--runs-dir", str(runs), "--json", "--strict"]) == 0
    assert json.loads(stream.getvalue()) == report
    secret = "st-" + "b" * 40
    escaped = '"' + "\\u0073" + secret[1:] + '"'
    artifact.write_text(clean + escaped + "\n", encoding="utf-8")
    report = scan_artifacts([runs])
    assert report["complete"] and not report["ok"] and report["findings_total"] == 1
    assert report["findings"][0]["kind"] == "seat_token"
    assert secret not in canon(report)
    named_secret = runs / ("ht-" + "c" * 16)
    named_secret.write_text("normal", encoding="utf-8")
    report = scan_artifacts([runs])
    assert report["findings_total"] == 2 and named_secret.name not in canon(report)
    assert scan_artifacts([runs]) == report
    assert scan_artifacts([runs], entry_limit=1)["errors_total"] == 1
    link = runs / "link"
    link.symlink_to(artifact)
    assert not scan_artifacts([runs])["complete"]
    link.unlink()
    binary = runs / "binary"
    binary.write_bytes(b"\x00\xff")
    assert not scan_artifacts([runs])["complete"]
    binary.unlink()
    oversized = runs / "oversized.log"
    with oversized.open("wb") as handle:
        handle.truncate(MAX_FILE_BYTES + 1)
    assert not scan_artifacts([runs])["complete"]
    oversized.unlink()
    missing = root / "missing"
    assert not scan_artifacts([missing])["complete"]
    empty = root / "empty"
    empty.mkdir()
    assert not scan_artifacts([empty])["complete"]
    assert artifact.read_text(encoding="utf-8") == clean + escaped + "\n"


def _dst_db(root: Path) -> None:
    from . import store

    path = root / "store.sqlite"
    token = "sk-" + "q" * 32
    with closing(sqlite3.connect(path)) as conn:
        store._init_db(conn)
        conn.execute("INSERT INTO prefixes VALUES (?,?,?)", ("digest", token[:8], 8))
        conn.execute("INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?)", (
            "run", "at", "kind", "source", "seat", "digest", token[8:], 0, "phase"
        ))
        conn.commit()
    before = path.read_bytes()
    report = scan_artifacts([], path)
    assert report["complete"] and report["findings_total"] == 1
    assert report["findings"][0]["kind"] == "provider_key"
    assert report["findings"][0]["location"].startswith("db:reconstructed_records:")
    assert token not in canon(report) and before == path.read_bytes()
    with redirect_stdout(io.StringIO()) as stream:
        assert main(["--db", str(path), "--strict", "--json"]) == 1
    assert json.loads(stream.getvalue()) == report
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DELETE FROM records")
        conn.execute("UPDATE prefixes SET text='ordinary text'")
        conn.commit()
    assert scan_artifacts([], path)["ok"]
    invalid = root / "invalid.sqlite"
    invalid.write_text("not a database", encoding="utf-8")
    assert not scan_artifacts([], invalid)["complete"]


def _dst_cli(root: Path) -> None:
    artifact = root / "cli.txt"
    artifact.write_text("safe", encoding="utf-8")
    output = root / "report.json"
    args = [str(artifact), "--json", "--strict"]
    with redirect_stdout(io.StringIO()) as stream:
        assert main([*args, "--out", str(output)]) == 0
    assert stream.getvalue() == output.read_text(encoding="utf-8")
    assert json.loads(stream.getvalue())["ok"]
    secret = "gh" + "p_" + "d" * 36
    artifact.write_text(secret, encoding="utf-8")
    for flags, code in ((["--strict"], 1), ([], 0)):
        with redirect_stdout(io.StringIO()) as stream:
            assert main([str(artifact), "--json", *flags]) == code
        assert not json.loads(stream.getvalue())["ok"] and secret not in stream.getvalue()
    with redirect_stdout(io.StringIO()) as stream:
        assert main([str(artifact), "--strict"]) == 1
    assert "github_token" in stream.getvalue() and secret not in stream.getvalue()
    for flags, expected in ((["--help"], 0), ([], 2), ([*args, "--out", str(artifact)], 2)):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            try:
                main(flags)
            except SystemExit as exc:
                assert exc.code == expected
            else:
                raise AssertionError("expected CLI exit")
    assert artifact.read_text(encoding="utf-8") == secret
    with redirect_stdout(io.StringIO()) as stream:
        assert main([str(root / "missing"), "--json"]) == 2
    assert not json.loads(stream.getvalue())["complete"]


def _dst_patterns() -> None:
    fixtures = {
        "seat_token": "st-" + "a" * 40,
        "honeytoken": "ht-" + "b" * 16,
        "provider_key": "sk-" + "c" * 30,
        "github_token": "github_pat_" + "d" * 30,
        "aws_access_key": "AK" + "IA" + "E" * 16,
        "slack_token": "xox" + "b-" + "f" * 30,
        "jwt": "eyJ" + "g" * 12 + "." + "h" * 12 + "." + "i" * 12,
        "bearer_token": "Bearer " + "j" * 25,
        "private_key": "-----BEGIN " + "RSA PRIVATE KEY-----",
        "credential_assignment": "PASSWORD=" + "k" * 20,
    }
    assert fixtures.keys() == PATTERNS.keys()
    for kind, fixture in fixtures.items():
        assert kind in _inspect(fixture)
    assert not _inspect("Bearer [redacted] api_key=placeholder " + "f" * 64)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="redact-scan-dst-", dir=root) as raw:
        work = Path(raw)
        _dst_patterns()
        _dst_files(work)
        _dst_db(work)
        _dst_cli(work)


if __name__ == "__main__":
    raise SystemExit(main())
