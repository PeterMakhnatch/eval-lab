from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon, git_env, normalize_claim, run_git, seed_commit

SCHEMA = 1
MAX_REQUESTS = 64
MAX_MATCHES = 4096
MAX_LISTING_BYTES = 1 << 20
GIT_TIMEOUT = 5.0
PATTERN_FINDING = "literal_path_treated_as_pathspec"
TRACKING_FINDING = "requested_file_not_uniquely_tracked"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.git_literal_path_selection",
        description="Detect artifact collection that passes a literal tracked filename to Git as a pathspec pattern.",
        epilog="The collector selection uses git ls-files --cached -- PATH. "
        "The oracle uses :(literal)PATH. Use literal pathspec magic when collecting exact filenames.",
    )
    parser.add_argument(
        "--repo", type=Path, default=Path("."),
        help="seat worktree or a directory inside it (default: current directory)",
    )
    parser.add_argument(
        "--file", "--path", metavar="PATH", action="append", required=True,
        help=f"literal tracked filename from the worktree root; repeat for up to {MAX_REQUESTS} files",
    )
    parser.add_argument("--json", action="store_true", help="print canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 when collection is not exact")
    parser.add_argument("--out", type=Path, help="also write the report to this regular file")
    return parser


def _environment() -> dict[str, str]:
    env = git_env("rs-literal-path", "literal-path@repo-suites.invalid")
    env.update(
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
    )
    return env


def _git(root: Path, env: Mapping[str, str], args: Sequence[str]) -> bytes:
    assert args and root.is_dir()
    try:
        proc = run_git(args, cwd=root, env=env, timeout=GIT_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {args[0]} timed out") from None
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise RuntimeError(f"could not run git {args[0]}") from None
    if proc.returncode:
        raise RuntimeError(f"git {args[0]} failed ({proc.returncode})")
    return proc.stdout


def _repository(repo: Path, env: Mapping[str, str]) -> Path:
    if not isinstance(repo, Path) or not repo.is_dir():
        raise ValueError("repository must be an existing directory")
    raw = _git(repo, env, ("rev-parse", "--show-toplevel"))
    if raw.count(b"\n") != 1 or not raw.endswith(b"\n") or b"\0" in raw:
        raise RuntimeError("could not resolve a Git worktree")
    name = raw[:-1]
    if not name or not os.path.isabs(name):
        raise RuntimeError("could not resolve a Git worktree")
    root = Path(os.fsdecode(name))
    if not root.is_dir():
        raise RuntimeError("could not resolve a Git worktree")
    return root


def _normalize(paths: Sequence[str]) -> list[str]:
    if isinstance(paths, (str, bytes)) or not 0 < len(paths) <= MAX_REQUESTS:
        raise ValueError(f"expected 1 to {MAX_REQUESTS} literal filenames")
    selected: set[str] = set()
    for raw in paths:
        path = normalize_claim(raw)
        if path is None or path.endswith("/") or any(
            part.casefold() == ".git" for part in path.split("/")
        ):
            raise ValueError(f"expected a repository-relative literal filename, got {raw!r}")
        selected.add(path)
    assert 0 < len(selected) <= MAX_REQUESTS
    return sorted(selected)


def _show(name: bytes) -> str:
    return name.decode("utf-8", "backslashreplace")


def _listing(root: Path, env: Mapping[str, str], pathspec: str) -> tuple[bytes, ...]:
    raw = _git(root, env, ("ls-files", "-z", "--cached", "--", pathspec))
    if len(raw) > MAX_LISTING_BYTES:
        raise ValueError("git ls-files output exceeds the inspection limit")
    parts = raw.split(b"\0", MAX_MATCHES + 1)
    if len(parts) > MAX_MATCHES + 1:
        raise ValueError(f"one filename selects more than {MAX_MATCHES} tracked entries")
    if parts[-1] or any(not name for name in parts[:-1]):
        raise RuntimeError("unexpected git ls-files output")
    entries = tuple(sorted(set(parts[:-1])))
    assert len(entries) <= MAX_MATCHES
    return entries


def _request_report(root: Path, env: Mapping[str, str], path: str) -> dict[str, Any]:
    encoded = os.fsencode(path)
    collected = _listing(root, env, path)
    literal = _listing(root, env, ":(literal)" + path)
    findings: list[str] = []
    if literal != (encoded,):
        findings.append(TRACKING_FINDING)
    if collected != literal:
        findings.append(PATTERN_FINDING)
    missing = sorted(set(literal) - set(collected))
    unexpected = sorted(set(collected) - set(literal))
    assert len(missing) + len(unexpected) <= 2 * MAX_MATCHES
    return {
        "path": path,
        "collector_pathspec": path,
        "literal_pathspec": ":(literal)" + path,
        "collected": [_show(name) for name in collected],
        "literal": [_show(name) for name in literal],
        "missing": [_show(name) for name in missing],
        "unexpected": [_show(name) for name in unexpected],
        "ok": not findings,
        "findings": findings,
    }


def build_report(repo: Path, paths: Sequence[str]) -> dict[str, Any]:
    selected = _normalize(paths)
    env = _environment()
    root = _repository(repo, env)
    requests = [_request_report(root, env, path) for path in selected]
    findings = sum(len(row["findings"]) for row in requests)
    assert len(requests) == len(selected) and findings <= 2 * MAX_REQUESTS
    return {
        "schema": SCHEMA,
        "repo": str(root),
        "ok": findings == 0,
        "checked": len(requests),
        "findings_count": findings,
        "requests": requests,
    }


def _text_report(report: Mapping[str, Any]) -> str:
    lines = [
        f"repo={json.dumps(report['repo'])} ok={report['ok']} "
        f"checked={report['checked']} findings={report['findings_count']}"
    ]
    for row in report["requests"]:
        lines.append(f"request={json.dumps(row['path'])} ok={row['ok']}")
        lines.append(f"  collector={canon(row['collected'])}")
        lines.append(f"  literal={canon(row['literal'])}")
        lines.extend(f"  finding={finding}" for finding in row["findings"])
    return "\n".join(lines) + "\n"


def _write_report(out: Path, report: Mapping[str, Any], payload: str) -> None:
    target = out.parent.resolve() / out.name
    if ".git" in target.parts or target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("--out must name a regular report file outside Git metadata")
    root = Path(report["repo"])
    for row in report["requests"]:
        if target == (root / row["path"]).resolve():
            raise ValueError("--out conflicts with a requested file")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        staged = Path(temporary) / "report"
        staged.write_text(payload, encoding="utf-8", newline="\n")
        staged.replace(target)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo, args.file)
        payload = canon(report) + "\n" if args.json else _text_report(report)
        if args.out is not None:
            _write_report(args.out, report, payload)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(payload)
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            status = exc.code
    return status, stdout.getvalue(), stderr.getvalue()


def _dst_fixture(root: Path) -> Path:
    repo = root / "repo"
    seed_commit(
        repo,
        {"[ab].py": "requested = True\n", "a.py": "neighbor = True\n", "plain.py": "plain = True\n"},
        "literal-path-selection-dst",
    )
    return repo


def _dst_happy_and_pattern(repo: Path) -> None:
    plain = build_report(repo, ["plain.py"])
    assert plain["ok"] and plain["checked"] == 1 and plain["findings_count"] == 0
    row = plain["requests"][0]
    assert row["collected"] == row["literal"] == ["plain.py"]
    assert row["missing"] == row["unexpected"] == row["findings"] == []
    probe = build_report(repo, ["[ab].py"])
    row = probe["requests"][0]
    assert not probe["ok"] and probe["findings_count"] == 1
    assert row["collected"] == ["[ab].py", "a.py"] and row["literal"] == ["[ab].py"]
    assert row["missing"] == [] and row["unexpected"] == ["a.py"]
    assert row["findings"] == [PATTERN_FINDING]
    assert canon(build_report(repo, ["[ab].py", "plain.py", "plain.py"])) == canon(
        build_report(repo, ["plain.py", "[ab].py"])
    )


def _dst_cli(root: Path, repo: Path) -> None:
    base = ("--repo", str(repo), "--path", "[ab].py", "--json")
    status, output, errors = _capture(base)
    assert status == 0 and errors == "" and not json.loads(output)["ok"]
    strict = _capture((*base, "--strict"))
    assert strict == (1, output, "")
    sink = root / "nested" / "selection.json"
    written = _capture((*base, "--out", str(sink)))
    assert written == (0, output, "") and sink.read_text(encoding="utf-8") == output
    status, text, errors = _capture(("--repo", str(repo), "--file", "[ab].py"))
    assert status == 0 and errors == "" and PATTERN_FINDING in text and not text.startswith("{")
    status, output, errors = _capture(("--repo", str(repo), "--path", "plain.py", "--strict", "--json"))
    assert status == 0 and errors == "" and json.loads(output)["ok"]
    status, output, errors = _capture(("--help",))
    assert status == 0 and errors == ""
    assert all(flag in output for flag in ("--repo", "--file", "--path", "--json", "--strict", "--out"))


def _dst_usage_and_faults(root: Path, repo: Path) -> None:
    for argv in ((), ("--repo", str(repo)), ("--repo", str(repo), "--path", "../a.py"), ("--bogus",)):
        status, output, errors = _capture(argv)
        assert status == 2 and output == "" and "error:" in errors and "Traceback" not in errors
    real = run_git

    def timeout(args: Sequence[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        if args[0] == "ls-files":
            raise subprocess.TimeoutExpired("git", GIT_TIMEOUT)
        return real(args, **options)

    sink = root / "fault.json"
    argv = ("--repo", str(repo), "--path", "[ab].py", "--out", str(sink))
    with patch.object(sys.modules[__name__], "run_git", timeout):
        status, output, errors = _capture(argv)
    assert status == 2 and output == "" and "timed out" in errors and not sink.exists()

    def malformed(args: Sequence[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        proc = real(args, **options)
        if args[0] == "ls-files":
            return subprocess.CompletedProcess(proc.args, 0, b"a.py", b"")
        return proc

    with patch.object(sys.modules[__name__], "run_git", malformed):
        status, output, errors = _capture(("--repo", str(repo), "--path", "[ab].py"))
    assert status == 2 and output == "" and "ls-files output" in errors
    assert build_report(repo, ["plain.py"])["ok"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    repo = _dst_fixture(root)
    _dst_happy_and_pattern(repo)
    _dst_cli(root, repo)
    _dst_usage_and_faults(root, repo)


if __name__ == "__main__":
    raise SystemExit(main())
