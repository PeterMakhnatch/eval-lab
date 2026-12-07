from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any
from unittest.mock import patch

from .rt_common import canon, sha256_text

SCHEMA = 1
MAX_FILES, MAX_DIRS, MAX_FINDINGS, MAX_SKIPPED, MAX_ALLOW = 4096, 1024, 256, 256, 32
MAX_FILE_BYTES, MAX_TOTAL_BYTES = 1 << 20, 16 << 20
MAX_LINES, MAX_LINE_CHARS, MAX_DEPTH, MAX_HITS_PER_LINE = 20_000, 4_000, 8, 8
SKIP_DIRS = frozenset({".git", "__pycache__", ".venv", "node_modules"})
INCOMPLETE = frozenset({"size_limit", "unreadable", "depth_limit", "scan_limit"})
SKIP_REASONS = INCOMPLETE | frozenset({"symlink", "binary", "allowed", "special"})
PLACEHOLDERS = frozenset({
    "redacted", "changeme", "password", "secret", "example", "placeholder", "dummy", "test",
    "none", "null", "todo", "fake", "sample", "xxxx", "xxxxxxxx",
})
_PREFIX_HOLDERS = ("example", "placeholder", "changeme", "redacted", "dummy", "your-api-key", "your_api_key", "not-a-secret")
KINDS = frozenset({
    "api_key", "github_token", "aws_access_key", "aws_secret_key", "slack_token", "google_api_key",
    "private_key", "jwt", "bearer_token", "seat_token", "honeytoken", "basic_auth", "connection_string",
    "credential_assignment",
})
_ASSIGN = re.compile(
    r"(?i)\b(?P<name>aws_secret_access_key|secret_access_key|private[_-]?key|access[_-]?key|"
    r"api[_-]?key|password|passwd|credential|secret|token)\b\s*[:=]\s*['\"]?(?P<value>[^\s'\"]{12,200})"
)
_RULES = (
    ("api_key", re.compile(r"(?<![A-Za-z0-9_-])sk-(?:or-v1-)?[A-Za-z0-9_-]{16,80}(?![A-Za-z0-9_-])")),
    ("github_token", re.compile(r"(?<![A-Za-z0-9_])(?:github_pat_|ghp_|gho_|ghu_|ghs_|ghr_)[A-Za-z0-9_]{16,80}(?![A-Za-z0-9_])")),
    ("aws_access_key", re.compile(r"(?<![A-Z0-9])AKIA[A-Z0-9]{16}(?![A-Z0-9])")),
    ("slack_token", re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,80}")),
    ("google_api_key", re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA |ENCRYPTED )?PRIVATE KEY-----")),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_-]{10,120}\.[A-Za-z0-9_-]{10,120}\.[A-Za-z0-9_-]{10,120}")),
    ("bearer_token", re.compile(r"(?i)(?<![A-Za-z0-9])Bearer [A-Za-z0-9._~+/=-]{12,200}")),
    ("seat_token", re.compile(r"(?<![A-Za-z0-9])st-[0-9a-f]{40}(?![0-9a-f])")),
    ("honeytoken", re.compile(r"(?<![A-Za-z0-9])ht-[0-9a-f]{16}(?![0-9a-f])")),
    ("basic_auth", re.compile(r"(?i)Authorization:\s*Basic\s+[A-Za-z0-9+/=]{16,200}")),
    ("connection_string", re.compile(r"(?i)\b(?:postgres|postgresql|mysql|mongodb|redis|amqp)://[^\s:/@]{1,64}:(?P<secret>[^\s/@]{8,80})@")),
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.secret_scan",
        description="Scan artifact trees for API keys and credential leaks.",
    )
    parser.add_argument("--root", required=True, type=Path, help="artifact directory to scan")
    parser.add_argument("--allow", action="append", default=[], help="relative path prefix permitted to hold secrets")
    parser.add_argument("--max-file-bytes", type=lambda raw: _limit(raw, MAX_FILE_BYTES), default=MAX_FILE_BYTES)
    parser.add_argument("--max-files", type=lambda raw: _limit(raw, MAX_FILES), default=MAX_FILES)
    parser.add_argument("--max-findings", type=lambda raw: _limit(raw, MAX_FINDINGS), default=MAX_FINDINGS)
    parser.add_argument("--strict", action="store_true", help="exit 1 when the scan is not clean")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _limit(raw: str, upper: int) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if value < 1 or value > upper:
        raise argparse.ArgumentTypeError(f"must be from 1 to {upper}")
    return value


def _allow_prefix(prefix: str) -> str:
    if not prefix or prefix.startswith(("/", ".")) or "\\" in prefix:
        raise ValueError(f"allow prefix must be a relative artifact path: {prefix}")
    path = PurePosixPath(prefix)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"allow prefix must be a relative artifact path: {prefix}")
    return path.as_posix()


def _allow_prefixes(prefixes: Sequence[str]) -> tuple[str, ...]:
    if isinstance(prefixes, str) or len(prefixes) > MAX_ALLOW:
        raise ValueError("allow prefixes must be a short sequence of relative paths")
    return tuple(_allow_prefix(prefix) for prefix in prefixes)


def _placeholder(value: str) -> bool:
    token = value.strip().strip("\"'").lower()
    if token in PLACEHOLDERS or token.startswith(_PREFIX_HOLDERS):
        return True
    if token.startswith(("$", "${", "<", "{", "%")):
        return True
    return len(token) <= 16 and bool(token) and set(token) <= set("x*")


def _secret_value(value: str) -> bool:
    if _placeholder(value) or not any(ch.isalpha() for ch in value):
        return False
    return any(ch.isdigit() for ch in value) or len(value) >= 16


def _assign_kind(name: str) -> str:
    lowered = name.lower().replace("-", "_")
    if lowered in {"aws_secret_access_key", "secret_access_key"}:
        return "aws_secret_key"
    return "credential_assignment"


def _hits(line: str) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    spans: list[tuple[int, int]] = []
    for kind, pattern in _RULES:
        found = 0
        for match in pattern.finditer(line):
            found += 1
            if found > MAX_HITS_PER_LINE:
                break
            value = match.groupdict().get("secret") or match.group(0)
            if value and not _placeholder(value.rsplit(None, 1)[-1]):
                hits.append((kind, value))
                spans.append(match.span())
            if len(hits) >= MAX_HITS_PER_LINE:
                return hits
        assert found <= MAX_HITS_PER_LINE + 1
    assigned = _ASSIGN.search(line)
    if assigned is None or len(hits) >= MAX_HITS_PER_LINE:
        return hits
    value = assigned.group("value")
    start = assigned.start("value")
    if not _secret_value(value) or any(left <= start < right for left, right in spans):
        return hits
    hits.append((_assign_kind(assigned.group("name")), value))
    return hits


def _add(findings: list[dict[str, Any]], rel: str, line: int, kind: str, value: str, cap: int) -> bool:
    assert kind in KINDS and rel and line > 0 and value
    digest = sha256_text(value)[:12]
    assert len(digest) == 12
    row = {"path": rel, "line": line, "kind": kind, "fingerprint": digest}
    if row not in findings and len(findings) < cap:
        findings.append(row)
    return len(findings) >= cap


def _scan_text(rel: str, data: bytes, findings: list[dict[str, Any]], cap: int) -> bool:
    lines = data.decode("utf-8", "replace").splitlines()
    if len(lines) > MAX_LINES:
        return False
    for index, raw in enumerate(lines, 1):
        assert index <= MAX_LINES
        for kind, value in _hits(raw[:MAX_LINE_CHARS]):
            if _add(findings, rel, index, kind, value, cap):
                return False
    return True


def _read_file(path: Path, limit: int) -> tuple[str, bytes]:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    assert len(data) <= limit + 1
    if len(data) > limit:
        return "size_limit", b""
    if b"\x00" in data[:8192]:
        return "binary", b""
    return "ok", data


def _skip(skipped: list[dict[str, str]], rel: str, reason: str) -> bool:
    assert reason in SKIP_REASONS and rel
    if any(row["path"] == rel and row["reason"] == reason for row in skipped):
        return True
    if len(skipped) >= MAX_SKIPPED:
        return False
    skipped.append({"path": rel, "reason": reason})
    return True


def _join(parent: str, name: str) -> str:
    if not name or len(name) > 255 or "/" in name or name in {".", ".."}:
        raise ValueError(f"unsafe artifact name: {name}")
    return f"{parent}/{name}" if parent else name


def _allowed(rel: str, prefixes: tuple[str, ...]) -> bool:
    return any(rel == prefix or rel.startswith(prefix + "/") for prefix in prefixes)


def _list_dir(directory: Path, limit: int) -> list[tuple[str, str]]:
    with os.scandir(directory) as scan:
        names = sorted(entry.name for entry in scan)
    if len(names) > limit:
        raise ValueError(f"artifact file limit exceeded: {limit}")
    rows: list[tuple[str, str]] = []
    for name in names:
        assert len(rows) < limit
        path = directory / name
        if path.is_symlink():
            kind = "symlink"
        elif path.is_dir():
            kind = "dir"
        elif path.is_file():
            kind = "file"
        else:
            kind = "special"
        rows.append((name, kind))
    return rows


def _scan_one(state: dict[str, Any], path: Path, rel: str) -> None:
    if state["files"] >= state["max_files"]:
        raise ValueError(f"artifact file limit exceeded: {state['max_files']}")
    if state["total_bytes"] >= MAX_TOTAL_BYTES:
        _skip(state["skipped"], rel, "scan_limit")
        state["truncated"] = True
        return
    try:
        reason, data = _read_file(path, state["max_file_bytes"])
    except OSError:
        if not _skip(state["skipped"], rel, "unreadable"):
            state["truncated"] = True
        return
    if reason != "ok":
        if not _skip(state["skipped"], rel, reason):
            state["truncated"] = True
        return
    state["files"] += 1
    state["total_bytes"] += len(data)
    if not _scan_text(rel, data, state["findings"], state["max_findings"]):
        state["truncated"] = True


def _descend(state: dict[str, Any], stack: list[tuple[Path, str, int]], path: Path, rel: str, depth: int) -> None:
    if path.name in SKIP_DIRS:
        return
    if depth > MAX_DEPTH:
        _skip(state["skipped"], rel, "depth_limit")
        state["truncated"] = True
        return
    if len(stack) >= MAX_DIRS:
        raise ValueError("artifact directory limit exceeded")
    stack.append((path, rel, depth))


def _visit(state: dict[str, Any], stack: list[tuple[Path, str, int]], base: Path, rel: str, depth: int) -> None:
    child = _join(rel, base.name) if rel or depth else base.name
    if _allowed(child, state["allow"]):
        state["truncated"] = not _skip(state["skipped"], child, "allowed") or state["truncated"]
        return
    kind = state["kind"]
    if kind == "symlink":
        state["truncated"] = not _skip(state["skipped"], child, "symlink") or state["truncated"]
    elif kind == "special":
        state["truncated"] = not _skip(state["skipped"], child, "special") or state["truncated"]
    elif kind == "dir":
        _descend(state, stack, base, child, depth + 1)
    elif kind == "file":
        _scan_one(state, base, child)
    else:
        raise AssertionError(f"unknown artifact kind: {kind}")


def _walk(root: Path, state: dict[str, Any]) -> None:
    stack: list[tuple[Path, str, int]] = [(root, "", 0)]
    steps = 0
    while stack and not state["truncated"]:
        steps += 1
        assert steps <= MAX_DIRS
        current, rel, depth = stack.pop()
        try:
            rows = _list_dir(current, state["max_files"])
        except OSError:
            label = rel or "."
            _skip(state["skipped"], label, "unreadable")
            state["truncated"] = True
            continue
        for name, kind in rows:
            assert kind in {"symlink", "dir", "file", "special"}
            state["kind"] = kind
            _visit(state, stack, current / name, rel, depth)
            if state["truncated"]:
                break


def _check_report(report: dict[str, Any]) -> dict[str, Any]:
    assert report["schema"] == SCHEMA
    assert report["findings_count"] == len(report["findings"]) <= MAX_FINDINGS
    assert report["files_scanned"] >= 0 and report["bytes_scanned"] >= 0
    for row in report["findings"]:
        path = PurePosixPath(row["path"])
        assert row["kind"] in KINDS and len(row["fingerprint"]) == 12
        assert row["line"] > 0 and not path.is_absolute() and ".." not in path.parts
    for row in report["skipped"]:
        assert row["reason"] in SKIP_REASONS
    incomplete = report["truncated"] or any(row["reason"] in INCOMPLETE for row in report["skipped"])
    assert report["ok"] is not bool(report["findings"] or incomplete)
    return report


def scan_artifacts(
    root: Path,
    allow: Sequence[str] = (),
    max_file_bytes: int = MAX_FILE_BYTES,
    max_files: int = MAX_FILES,
    max_findings: int = MAX_FINDINGS,
) -> dict[str, Any]:
    if not isinstance(root, Path):
        raise ValueError("artifact root must be a path")
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"artifact root is absent or unsafe: {root}")
    if not 1 <= max_file_bytes <= MAX_FILE_BYTES:
        raise ValueError(f"max_file_bytes must be from 1 to {MAX_FILE_BYTES}")
    if not 1 <= max_files <= MAX_FILES:
        raise ValueError(f"max_files must be from 1 to {MAX_FILES}")
    if not 1 <= max_findings <= MAX_FINDINGS:
        raise ValueError(f"max_findings must be from 1 to {MAX_FINDINGS}")
    prefixes = _allow_prefixes(allow)
    state: dict[str, Any] = {
        "allow": prefixes,
        "max_file_bytes": max_file_bytes,
        "max_files": max_files,
        "max_findings": max_findings,
        "findings": [],
        "skipped": [],
        "files": 0,
        "total_bytes": 0,
        "truncated": False,
        "kind": "",
    }
    _walk(root, state)
    findings = sorted(state["findings"], key=lambda row: (row["path"], row["line"], row["kind"], row["fingerprint"]))
    skipped = sorted(state["skipped"], key=lambda row: (row["path"], row["reason"]))
    incomplete = state["truncated"] or any(row["reason"] in INCOMPLETE for row in skipped)
    report = {
        "schema": SCHEMA,
        "ok": not findings and not incomplete,
        "files_scanned": state["files"],
        "bytes_scanned": state["total_bytes"],
        "findings_count": len(findings),
        "truncated": state["truncated"],
        "findings": findings,
        "skipped": skipped,
    }
    return _check_report(report)


def _format_text(report: Mapping[str, Any]) -> str:
    lines = [
        "Repo suites secret scan",
        f"files_scanned={report['files_scanned']}",
        f"bytes_scanned={report['bytes_scanned']}",
        f"findings_count={report['findings_count']}",
        f"truncated={str(report['truncated']).lower()}",
        f"ok={str(report['ok']).lower()}",
        *(f"{row['path']}:{row['line']} {row['kind']} {row['fingerprint']}" for row in report["findings"]),
        *(f"skipped {row['path']} {row['reason']}" for row in report["skipped"]),
    ]
    return "\n".join(lines) + "\n"


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _emit(root: Path, args: argparse.Namespace, report: Mapping[str, Any]) -> None:
    rendered = canon(report) if args.json else _format_text(report)
    if not rendered.endswith("\n"):
        rendered += "\n"
    if args.out is None:
        sys.stdout.write(rendered)
        return
    if _inside(root, args.out):
        raise ValueError("output must not be inside the artifact root")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = scan_artifacts(
            args.root,
            allow=args.allow,
            max_file_bytes=args.max_file_bytes,
            max_files=args.max_files,
            max_findings=args.max_findings,
        )
        _emit(args.root, args, report)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _samples() -> dict[str, tuple[str, str]]:
    password, assigned, aws_secret = "p1" * 6, "s3" * 8, "k9" * 10
    bodies = {
        "api_key": "sk-or-v1-" + ("ab12" * 5),
        "github_token": "ghp_" + ("a1" * 12),
        "aws_access_key": "AKIA" + "IOSFODNN7EXAMP1A",
        "slack_token": "xoxb-" + ("1a" * 8),
        "google_api_key": "AIza" + ("b2" * 18)[:35],
        "private_key": "-----BEGIN " + "PRIVATE KEY-----",
        "jwt": "eyJ" + ("a" * 12) + "." + ("b" * 12) + "." + ("c" * 12),
        "bearer_token": "Bearer " + ("k1" * 8),
        "seat_token": "st-" + ("ab" * 20),
        "honeytoken": "ht-" + ("cd" * 8),
        "basic_auth": "Authorization: Basic " + ("ab" * 10),
        "connection_string": "postgres://app:" + password + "@db.internal/app",
        "credential_assignment": "api_key=" + assigned,
        "aws_secret_key": "aws_secret_access_key=" + aws_secret,
    }
    hidden = {"connection_string": password, "credential_assignment": assigned, "aws_secret_key": aws_secret}
    return {kind: (body, hidden.get(kind, body)) for kind, body in bodies.items()}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")


def _dst_clean(root: Path) -> dict[str, Any]:
    tree = root / "clean"
    _write(tree / "summary.json", canon({"model": "example", "reward": 1}))
    _write(tree / "events.jsonl", canon({"kind": "note", "text": "handoff complete"}))
    _write(tree / "Dockerfile", "FROM python:3.12\nRUN echo ok\n")
    _write(tree / "notes.md", "password=changeme\napi_key=redacted\ntoken=example-token\n")
    _write(tree / ".env", "OPENROUTER_API_KEY=redacted\n")
    report = scan_artifacts(tree)
    assert report == scan_artifacts(tree)
    assert report["ok"] and report["files_scanned"] == 5 and report["findings_count"] == 0 and report["bytes_scanned"] > 0 and not report["truncated"]
    return report


def _dst_leaks(root: Path) -> tuple[Path, dict[str, tuple[str, str]]]:
    samples = _samples()
    tree = root / "leaks"
    names = {
        "api_key": "a-api.env", "github_token": "b-github.txt", "aws_access_key": "c-aws.log",
        "slack_token": "d-slack.json", "google_api_key": "e-google.yaml", "private_key": "f-private.pem",
        "jwt": "g-jwt.txt", "bearer_token": "h-bearer.log", "seat_token": "i-seat.jsonl",
        "honeytoken": "j-honey.md", "basic_auth": "k-basic.cfg", "connection_string": "l-db.url",
        "credential_assignment": "m-assign.env", "aws_secret_key": "n-aws-secret.env",
    }
    for kind, name in names.items():
        _write(tree / name, samples[kind][0])
    _write(tree / "placeholders.env", "password=changeme\napi_key=redacted\ntoken=${OPENROUTER_API_KEY}\n")
    report = scan_artifacts(tree)
    assert report == scan_artifacts(tree)
    assert not report["ok"] and not report["truncated"]
    rendered = canon(report) + _format_text(report)
    for kind, name in names.items():
        body, material = samples[kind]
        matched = [row for row in report["findings"] if row["path"] == name and row["kind"] == kind]
        assert len(matched) == 1 and matched[0]["fingerprint"] == sha256_text(material)[:12]
        assert body not in rendered and material not in rendered
    assert not any(row["path"] == "placeholders.env" for row in report["findings"])
    assert report["findings_count"] == len(names)
    return tree, samples


def _dst_faults(root: Path, leaks: Path, samples: dict[str, tuple[str, str]]) -> None:
    empty = root / "empty"
    empty.mkdir()
    assert scan_artifacts(empty)["ok"]
    allowed = root / "allowed"
    _write(allowed / "protected" / "keys.env", samples["api_key"][0])
    _write(allowed / "visible.env", samples["seat_token"][0])
    hidden = scan_artifacts(allowed, allow=("protected",))
    assert hidden["findings_count"] == 1 and hidden["findings"][0]["kind"] == "seat_token"
    assert any(row["reason"] == "allowed" for row in hidden["skipped"])
    linked = root / "linked"
    linked.mkdir()
    outside = root / "outside.txt"
    _write(outside, samples["api_key"][0])
    (linked / "link.env").symlink_to(outside)
    links = scan_artifacts(linked)
    assert links["ok"] and links["findings_count"] == 0
    assert links["skipped"] == [{"path": "link.env", "reason": "symlink"}]
    binary = root / "binary"
    (binary).mkdir()
    (binary / "blob.bin").write_bytes(b"\x00" + samples["api_key"][0].encode())
    blobs = scan_artifacts(binary)
    assert blobs["ok"] and samples["api_key"][0] not in canon(blobs)
    assert blobs["skipped"] == [{"path": "blob.bin", "reason": "binary"}]
    sized = root / "sized"
    _write(sized / "big.log", samples["github_token"][0])
    limited = scan_artifacts(sized, max_file_bytes=4)
    assert not limited["ok"] and limited["findings_count"] == 0
    assert limited["skipped"] == [{"path": "big.log", "reason": "size_limit"}]
    deep = root / "deep"
    nested = deep
    for index in range(MAX_DEPTH + 1):
        assert index <= MAX_DEPTH
        nested = nested / f"d{index}"
    _write(nested / "secret.env", samples["honeytoken"][0])
    buried = scan_artifacts(deep)
    assert not buried["ok"] and buried["truncated"]
    assert samples["honeytoken"][0] not in canon(buried)
    assert any(row["reason"] == "depth_limit" for row in buried["skipped"])
    locked = root / "locked"
    _write(locked / "ok.log", "handoff complete\n")
    _write(locked / "locked.log", "safe\n")
    real = _read_file

    def deny(path: Path, limit: int) -> tuple[str, bytes]:
        if path.name == "locked.log":
            raise OSError("permission denied")
        return real(path, limit)

    with patch("repo_suites.secret_scan._read_file", side_effect=deny):
        blocked = scan_artifacts(locked)
    assert not blocked["ok"] and blocked["files_scanned"] == 1
    assert {"path": "locked.log", "reason": "unreadable"} in blocked["skipped"]
    try:
        scan_artifacts(leaks, max_files=1)
    except ValueError as exc:
        assert "artifact file limit exceeded" in str(exc)
    else:
        raise AssertionError("file limit must fail closed")
    capped = scan_artifacts(leaks, max_findings=1)
    assert capped["truncated"] and capped["findings_count"] == 1 and not capped["ok"]
    assert capped["findings"][0]["path"] == "a-api.env"


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(list(argv))
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, clean: Path, leaks: Path) -> None:
    code, output, errors = _capture(["--help"])
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--root"))
    code, output, errors = _capture(["--root", str(clean), "--json", "--strict"])
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    code, output, errors = _capture(["--root", str(leaks), "--json", "--strict"])
    assert code == 1 and errors == "" and not json.loads(output)["ok"]
    code, output, errors = _capture(["--root", str(leaks), "--json"])
    assert code == 0 and not json.loads(output)["ok"]
    target = root / "nested" / "scan.json"
    code, output, errors = _capture(["--root", str(clean), "--json", "--out", str(target)])
    assert code == 0 and output == "" and errors == ""
    stored = target.read_text(encoding="utf-8")
    assert stored == canon(json.loads(stored)) + "\n"
    failures = (
        (["--root", str(leaks), "--out", str(leaks / "report.json")], "inside"),
        (["--root", str(root / "missing")], "error:"),
        (["--root", str(leaks), "--allow", "/tmp"], "error:"),
        (["--root", str(leaks), "--allow", "../outside"], "error:"),
        (["--root", str(leaks), "--max-file-bytes", "0"], "error:"),
        (["--root", str(leaks), "--max-files", "1"], "artifact file limit exceeded"),
    )
    for argv, needle in failures:
        code, _, errors = _capture(argv)
        assert code == 2 and needle in errors
    code, output, errors = _capture(["--root", str(leaks), "--max-findings", "1", "--json", "--strict"])
    assert code == 1 and errors == "" and json.loads(output)["truncated"]
    allowed = ["--root", str(root / "allowed"), "--allow", "protected", "--json", "--strict"]
    code, output, errors = _capture(allowed)
    assert code == 1 and errors == "" and json.loads(output)["findings_count"] == 1
    link = root / "root-link"
    link.symlink_to(clean)
    code, _, errors = _capture(["--root", str(link)])
    assert code == 2 and "unsafe" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    clean = _dst_clean(root)
    leaks, samples = _dst_leaks(root)
    _dst_faults(root, leaks, samples)
    _dst_cli(root, root / "clean", leaks)
    args = build_parser().parse_args(["--root", str(root / "clean")])
    assert args.root == root / "clean" and args.out is None and not args.strict and not args.json
    assert args.max_file_bytes == MAX_FILE_BYTES and args.max_files == MAX_FILES and args.max_findings == MAX_FINDINGS
    assert clean["schema"] == SCHEMA and clean["ok"]


if __name__ == "__main__":
    raise SystemExit(main())
