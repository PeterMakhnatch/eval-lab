from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon, run_git, seed_commit

SCHEMA = 1
GIT_TIMEOUT = 10.0
MAX_REVISION_CHARS = 256
MAX_PATTERN_CHARS = 256
MAX_PATTERNS = 32
MAX_OUTPUT_BYTES = 4096
MAX_DESCRIBE_ARGS = 133
VERDICTS = ("match", "mismatch", "commit_mismatch", "unavailable")
DST_SENTINEL = "seed-describe-parity-private-fault-detail"
GitRunner = Callable[..., subprocess.CompletedProcess[bytes]]


def _valid_text(raw: str, limit: int) -> bool:
    return bool(raw) and len(raw) <= limit and all(
        32 <= ord(char) != 127 for char in raw
    )


def _revision(raw: str) -> str:
    if not _valid_text(raw, MAX_REVISION_CHARS):
        raise argparse.ArgumentTypeError("must be nonempty, printable, and at most 256 characters")
    return raw


def _pattern(raw: str) -> str:
    if not _valid_text(raw, MAX_PATTERN_CHARS):
        raise argparse.ArgumentTypeError("must be nonempty, printable, and at most 256 characters")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seed_describe_parity",
        description="Compare git describe --tags at one commit in source and seed checkouts.",
    )
    parser.add_argument("--source", type=Path, required=True, help="source checkout")
    parser.add_argument("--seed", type=Path, required=True, help="seed checkout")
    parser.add_argument("--commit", default="HEAD", type=_revision, help="revision to resolve in both checkouts")
    parser.add_argument("--long", action="store_true", help="always show the long describe format")
    parser.add_argument("--always", action="store_true", help="fall back to a commit name when no tag matches")
    parser.add_argument("--match", action="append", default=[], type=_pattern, help="include matching tags; repeatable")
    parser.add_argument("--exclude", action="append", default=[], type=_pattern, help="exclude matching tags; repeatable")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless both descriptions match")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _command(repo: Path, args: Sequence[str], git: GitRunner) -> dict[str, Any]:
    assert 0 < len(args) <= MAX_DESCRIBE_ARGS
    try:
        proc = git(args, cwd=repo, timeout=GIT_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        return {"value": None, "returncode": None, "error": "timeout"}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"value": None, "returncode": None, "error": type(exc).__name__}
    if proc.returncode != 0:
        return {"value": None, "returncode": proc.returncode, "error": "git"}
    if not isinstance(proc.stdout, bytes) or len(proc.stdout) > MAX_OUTPUT_BYTES:
        return {"value": None, "returncode": proc.returncode, "error": "output"}
    try:
        value = proc.stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        return {"value": None, "returncode": proc.returncode, "error": "output"}
    if not _valid_text(value, MAX_OUTPUT_BYTES):
        return {"value": None, "returncode": proc.returncode, "error": "output"}
    return {"value": value, "returncode": proc.returncode, "error": None}


def _blank_side() -> dict[str, Any]:
    return {
        "commit": None,
        "resolve_returncode": None,
        "resolve_error": None,
        "describe": None,
        "describe_returncode": None,
        "describe_error": None,
    }


def _resolve_side(repo: Path, revision: str, git: GitRunner) -> dict[str, Any]:
    row = _blank_side()
    result = _command(
        repo,
        ["rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"],
        git,
    )
    row["resolve_returncode"] = result["returncode"]
    row["resolve_error"] = result["error"]
    value = result["value"]
    if value is not None:
        if len(value) in (40, 64) and all(char in "0123456789abcdef" for char in value):
            row["commit"] = value
        else:
            row["resolve_error"] = "output"
    return row


def _describe_args(
    commit: str, long_format: bool, always: bool, match: Sequence[str], exclude: Sequence[str]
) -> list[str]:
    args = ["describe", "--tags"]
    if long_format:
        args.append("--long")
    if always:
        args.append("--always")
    for pattern in match:
        args.extend(("--match", pattern))
    for pattern in exclude:
        args.extend(("--exclude", pattern))
    args.append(commit)
    assert len(args) <= MAX_DESCRIBE_ARGS
    return args


def _describe_side(repo: Path, row: dict[str, Any], args: Sequence[str], git: GitRunner) -> None:
    result = _command(repo, args, git)
    row["describe"] = result["value"]
    row["describe_returncode"] = result["returncode"]
    row["describe_error"] = result["error"]


def _validated_patterns(values: Sequence[str], label: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or len(values) > MAX_PATTERNS:
        raise ValueError(f"{label} accepts at most {MAX_PATTERNS} patterns")
    result = tuple(values)
    if not all(isinstance(value, str) and _valid_text(value, MAX_PATTERN_CHARS) for value in result):
        raise ValueError(f"invalid {label} pattern")
    return result


def compare(
    source: Path,
    seed: Path,
    revision: str = "HEAD",
    *,
    long_format: bool = False,
    always: bool = False,
    match: Sequence[str] = (),
    exclude: Sequence[str] = (),
    git: GitRunner = run_git,
) -> dict[str, Any]:
    assert isinstance(source, Path) and isinstance(seed, Path)
    if not _valid_text(revision, MAX_REVISION_CHARS):
        raise ValueError("invalid revision")
    matches = _validated_patterns(match, "match")
    excludes = _validated_patterns(exclude, "exclude")
    source_row = _resolve_side(source, revision, git)
    seed_row = _resolve_side(seed, revision, git)
    commits_match = None
    commit = None
    if source_row["commit"] is not None and seed_row["commit"] is not None:
        commits_match = source_row["commit"] == seed_row["commit"]
        commit = source_row["commit"] if commits_match else None
    if commit is not None:
        args = _describe_args(commit, long_format, always, matches, excludes)
        _describe_side(source, source_row, args, git)
        _describe_side(seed, seed_row, args, git)
    if commit is None:
        verdict = "commit_mismatch" if commits_match is False else "unavailable"
    elif source_row["describe_error"] or seed_row["describe_error"]:
        verdict = "unavailable"
    elif source_row["describe"] == seed_row["describe"]:
        verdict = "match"
    else:
        verdict = "mismatch"
    assert verdict in VERDICTS
    return {
        "schema": SCHEMA,
        "ok": verdict == "match",
        "verdict": verdict,
        "revision": revision,
        "commit": commit,
        "commits_match": commits_match,
        "options": {
            "long": long_format,
            "always": always,
            "match": list(matches),
            "exclude": list(excludes),
        },
        "source": source_row,
        "seed": seed_row,
    }


def _show(value: Any) -> str:
    if value is None:
        return "-"
    text = str(value)
    return text if text.isprintable() else ascii(text)


def _side_text(label: str, row: Mapping[str, Any]) -> str:
    error = row["resolve_error"] or row["describe_error"]
    detail = f" error={error}" if error else ""
    return f"{label}_commit={_show(row['commit'])} {label}_describe={_show(row['describe'])}{detail}"


def format_text(report: Mapping[str, Any]) -> str:
    assert report["verdict"] in VERDICTS
    lines = ["Repo suites seed describe parity", f"{str(report['verdict']).upper()}"]
    lines.append(_side_text("source", report["source"]))
    lines.append(_side_text("seed", report["seed"]))
    lines.append(
        f"ok={report['ok']} verdict={report['verdict']} commit={_show(report['commit'])} "
        f"commits_match={report['commits_match']}"
    )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = compare(
            args.source,
            args.seed,
            args.commit,
            long_format=args.long,
            always=args.always,
            match=args.match,
            exclude=args.exclude,
        )
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _commit_change(repo: Path, body: str, message: str) -> str:
    (repo / "version.txt").write_text(body, encoding="utf-8")
    run_git(["add", "--", "version.txt"], cwd=repo, timeout=GIT_TIMEOUT)
    run_git(["commit", "-q", "-m", message], cwd=repo, timeout=GIT_TIMEOUT)
    value = run_git(["rev-parse", "HEAD"], cwd=repo, timeout=GIT_TIMEOUT).stdout.decode("ascii").strip()
    assert len(value) == 40
    return value


def _fixture(root: Path) -> tuple[Path, Path, str]:
    source = root / "source"
    seed_commit(source, {"version.txt": "base\n"}, "base")
    run_git(["tag", "v1.0.0"], cwd=source, timeout=GIT_TIMEOUT)
    commit = _commit_change(source, "release\n", "release")
    run_git(["tag", "v2.0.0"], cwd=source, timeout=GIT_TIMEOUT)
    seed = root / "seed"
    run_git(
        ["clone", "-q", "--no-local", "--", str(source), str(seed)],
        timeout=GIT_TIMEOUT,
    )
    return source, seed, commit


def _dst_happy(source: Path, seed: Path, commit: str) -> None:
    report = compare(source, seed)
    assert report["ok"] and report["verdict"] == "match" and report["commit"] == commit
    assert report["commits_match"] is True and report["schema"] == SCHEMA
    assert report["source"]["describe"] == report["seed"]["describe"] == "v2.0.0"
    assert canon(report) == canon(compare(source, seed))
    base = compare(source, seed, "HEAD~1")
    assert base["ok"] and base["source"]["describe"] == "v1.0.0"
    long_report = compare(source, seed, long_format=True, match=("v2.*",))
    assert long_report["ok"] and long_report["source"]["describe"].startswith("v2.0.0-0-g")
    excluded = compare(source, seed, exclude=("v2.*",))
    assert excluded["ok"] and excluded["source"]["describe"].startswith("v1.0.0-1-g")
    assert format_text(report).startswith("Repo suites seed describe parity\nMATCH\n")


def _fake_git(commit: str, fail_call: int, fault: str) -> GitRunner:
    calls = 0

    def git(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        calls += 1
        assert calls <= 4 and kwargs["check"] is False and kwargs["timeout"] == GIT_TIMEOUT
        if calls == fail_call:
            if fault == "timeout":
                raise subprocess.TimeoutExpired("git", GIT_TIMEOUT)
            if fault == "OSError":
                raise OSError(DST_SENTINEL)
            return subprocess.CompletedProcess(args, 128, b"", DST_SENTINEL.encode())
        value = commit if args[0] == "rev-parse" else "v2.0.0"
        return subprocess.CompletedProcess(args, 0, (value + "\n").encode(), b"")

    return git


def _dst_faults(source: Path, seed: Path, commit: str) -> None:
    for fail_call, fault in ((1, "git"), (2, "git"), (3, "git"), (4, "git"), (3, "timeout"), (4, "OSError")):
        report = compare(source, seed, git=_fake_git(commit, fail_call, fault))
        side = "source" if fail_call % 2 else "seed"
        operation = "resolve" if fail_call <= 2 else "describe"
        row = report[side]
        assert report["verdict"] == "unavailable" and not report["ok"]
        assert row[f"{operation}_error"] == fault
        assert row[f"{operation}_returncode"] == (128 if fault == "git" else None)
        assert DST_SENTINEL not in canon(report) + format_text(report)


def _dst_cli(source: Path, seed: Path, root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--source", "--seed", "--commit", "--json", "--strict", "--out"))
    target = root / "nested" / "parity.json"
    happy = (
        "--source", str(source), "--seed", str(seed), "--commit", "HEAD",
        "--long", "--always", "--match", "v2.*", "--exclude", "unused.*",
        "--json", "--strict", "--out", str(target),
    )
    code, output, errors = _capture(lambda: main(happy))
    assert code == 0 and errors == "" and json.loads(output)["ok"]
    assert output == canon(json.loads(output)) + "\n" == target.read_text(encoding="utf-8")
    run_git(["tag", "-d", "v2.0.0"], cwd=seed, timeout=GIT_TIMEOUT)
    failing = ("--source", str(source), "--seed", str(seed), "--json")
    code, output, errors = _capture(lambda: main((*failing, "--strict")))
    report = json.loads(output)
    assert code == 1 and errors == "" and report["verdict"] == "mismatch"
    assert report["source"]["describe"] == "v2.0.0"
    assert report["seed"]["describe"].startswith("v1.0.0-1-g")
    code, repeated, errors = _capture(lambda: main(tuple(arg for arg in failing if arg != "--json")))
    assert code == 0 and errors == "" and repeated.startswith("Repo suites seed describe parity\nMISMATCH\n")
    run_git(["tag", "-d", "v1.0.0"], cwd=seed, timeout=GIT_TIMEOUT)
    code, output, errors = _capture(lambda: main(failing))
    assert code == 0 and errors == "" and json.loads(output)["verdict"] == "unavailable"
    assert json.loads(output)["seed"]["describe_error"] == "git"
    _commit_change(seed, "seed only\n", "seed only")
    diverged = compare(source, seed)
    assert diverged["verdict"] == "commit_mismatch" and diverged["commits_match"] is False
    assert diverged["source"]["describe"] is None and diverged["seed"]["describe"] is None


def _dst_invalid(source: Path, seed: Path) -> None:
    for argv in (
        (),
        ("--source", str(source)),
        ("--source", str(source), "--seed", str(seed), "--commit", ""),
        ("--source", str(source), "--seed", str(seed), "--match", ""),
        ("--source", str(source), "--seed", str(seed), "--exclude", "x\n"),
    ):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors
    many = tuple(item for index in range(MAX_PATTERNS + 1) for item in ("--match", f"v{index}"))
    argv = ("--source", str(source), "--seed", str(seed), *many)
    code, output, errors = _capture(lambda: main(argv))
    assert code == 2 and output == "" and "at most" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    source, seed, commit = _fixture(root)
    _dst_happy(source, seed, commit)
    _dst_faults(source, seed, commit)
    _dst_invalid(source, seed)
    _dst_cli(source, seed, root)
    args = build_parser().parse_args(("--source", "source", "--seed", "seed"))
    assert args.commit == "HEAD" and args.out is None and not args.long and not args.always
    assert args.match == args.exclude == [] and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
