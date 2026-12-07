from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
from collections.abc import Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

from .rt_common import canon, run_git
from .submodule_checkout_check import _run_git

MAX_CACHE_ENTRIES = 100_000
_OID_LENGTHS = {"sha1": 40, "sha256": 64}
_HEX = re.compile(r"[0-9a-f]+")
_POSTIMAGE = re.compile(r"postimage(?:\.([1-9][0-9]{0,9}))?")


class Report(TypedDict):
    ok: bool
    rerere_enabled: bool
    resolutions: list[str]


def _repository_metadata(repo: Path) -> tuple[Path, int]:
    raw = _run_git(
        repo,
        "rev-parse",
        "--is-inside-work-tree",
        "--show-prefix",
        "--show-object-format=storage",
        "--path-format=absolute",
        "--git-path",
        "rr-cache",
    )
    prefix = b"true\n\n"
    if not raw.startswith(prefix) or not raw.endswith(b"\n"):
        raise ValueError("not a Git worktree root")
    object_format, separator, cache_raw = raw[len(prefix) : -1].partition(b"\n")
    try:
        oid_length = _OID_LENGTHS[object_format.decode("ascii")]
    except (KeyError, UnicodeDecodeError) as exc:
        raise ValueError("unexpected Git storage object format") from exc
    if not separator or not cache_raw:
        raise ValueError("Git did not resolve an rr-cache path")
    cache = Path(os.fsdecode(cache_raw))
    if not cache.is_absolute():
        raise ValueError("Git resolved a relative rr-cache path")
    return cache, oid_length


def _mode(path: Path) -> int:
    try:
        return path.stat().st_mode
    except FileNotFoundError:
        return 0


def _rerere_enabled(repo: Path, cache_exists: bool) -> bool:
    default = "true" if cache_exists else "false"
    raw = _run_git(
        repo, "config", "--get", "--type=bool", f"--default={default}", "rerere.enabled"
    )
    if raw not in (b"true\n", b"false\n"):
        raise ValueError("invalid rerere.enabled value")
    return raw == b"true\n"


def _entries(path: Path, budget: Iterator[int]) -> Iterator[os.DirEntry[str]]:
    with os.scandir(path) as entries:
        for entry in islice(entries, MAX_CACHE_ENTRIES + 1):
            if next(budget, None) is None:
                raise ValueError(f"rr-cache exceeds {MAX_CACHE_ENTRIES} cumulative directory entries")
            yield entry


def _resolutions(cache: Path, oid_length: int) -> list[str]:
    assert cache.is_absolute() and oid_length in _OID_LENGTHS.values()
    budget = iter(range(MAX_CACHE_ENTRIES))
    result: list[str] = []
    for conflict in _entries(cache, budget):
        name = conflict.name
        if len(name) != oid_length or not _HEX.fullmatch(name) or not conflict.is_dir():
            continue
        directory = Path(conflict.path)
        for image in _entries(directory, budget):
            match = _POSTIMAGE.fullmatch(image.name)
            if match is None or not image.is_file():
                continue
            number = match[1]
            if number is not None and int(number) >= 2**31 - 1:
                continue
            suffix = f".{number}" if number else ""
            if stat.S_ISREG(_mode(directory / f"preimage{suffix}")):
                result.append(name + suffix)
    result.sort()
    return result


def build_report(repo: Path) -> Report:
    assert isinstance(repo, Path)
    repo = repo.resolve(strict=True)
    if not repo.is_dir():
        raise ValueError(f"not a repository directory: {repo}")
    cache, oid_length = _repository_metadata(repo)
    mode = _mode(cache)
    enabled = _rerere_enabled(repo, stat.S_ISDIR(mode))
    if enabled and mode and not stat.S_ISDIR(mode):
        raise ValueError("rr-cache is not a directory")
    resolutions = _resolutions(cache, oid_length) if enabled and mode else []
    return {
        "ok": not resolutions,
        "rerere_enabled": enabled,
        "resolutions": resolutions,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.git_rerere_carryover",
        description=(
            "Detect recorded rerere resolutions that a future matching conflict can reuse. "
            "Reads only repo-local/worktree config and cache metadata; never invokes git rerere."
        ),
        epilog=(
            "A resolution is reported only when preimage and postimage have the same canonical "
            "variant and conflict ID. Exit: 0 advisory, 1 reusable resolution with --strict, "
            "2 cannot inspect or emit the report."
        ),
    )
    parser.add_argument(
        "--repo", type=Path, default=Path("."), help="worktree root (default: current directory)"
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument(
        "--strict", action="store_true", help="exit 1 when any reusable resolution exists"
    )
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _render(report: Report) -> str:
    state = "enabled" if report["rerere_enabled"] else "disabled"
    lines = [f"rerere {state}; reusable resolutions: {len(report['resolutions'])}"]
    lines.extend(report["resolutions"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo)
        rendered = canon(report) if args.json else _render(report)
        if args.out is None:
            print(rendered, flush=True)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_record(repo: Path, linked: Path) -> str:
    repo.mkdir()
    story = repo / "story.txt"
    run_git(("init", "-q", "--template=", "--object-format=sha1", "-b", "main"), cwd=repo)
    assert build_report(repo) == {"ok": True, "rerere_enabled": False, "resolutions": []}
    for branch in ("base", "side", "main"):
        if branch == "side":
            run_git(("switch", "-qc", "side"), cwd=repo)
        elif branch == "main":
            run_git(("switch", "-q", "main"), cwd=repo)
        story.write_text(branch + "\n", encoding="utf-8")
        run_git(("add", "--", story.name), cwd=repo)
        run_git(("commit", "-qm", branch), cwd=repo)
    run_git(("worktree", "add", "-q", "--detach", str(linked), "main"), cwd=repo)
    assert run_git(("-c", "rerere.enabled=true", "merge", "side"), cwd=repo, check=False).returncode == 1
    assert build_report(repo) == {"ok": True, "rerere_enabled": True, "resolutions": []}
    resolution = "recorded resolution\n"
    story.write_text(resolution, encoding="utf-8")
    run_git(("rerere",), cwd=repo)
    report = build_report(linked)
    assert report["rerere_enabled"] and not report["ok"] and len(report["resolutions"]) == 1
    conflict = report["resolutions"][0]
    assert (repo / ".git" / "rr-cache" / conflict / "postimage").read_text() == resolution
    replay = run_git(("merge", "side"), cwd=linked, check=False)
    assert replay.returncode == 1 and (linked / story.name).read_text() == resolution
    return conflict


def _dst_variants(cache: Path, conflict: str) -> list[str]:
    empty, numbered = "0" * 40, "1" * 40
    cases = (
        (empty, ("preimage", "postimage")),
        (numbered, ("preimage.2", "postimage.2", "preimage.8", "postimage.9")),
        ("2" * 40, ("preimage", "thisimage", "postimage.1")),
        ("3" * 40, ("postimage", "preimage.01", "postimage.01")),
        ("4" * 64, ("preimage", "postimage")),
        ("not-a-conflict", ("preimage", "postimage")),
    )
    for name, files in cases:
        directory = cache / name
        directory.mkdir()
        for file in files:
            (directory / file).touch()
    (cache / numbered / "preimage.9").mkdir()
    (cache / empty / "preimage").write_bytes((cache / conflict / "preimage").read_bytes())
    return sorted([conflict, empty, numbered + ".2"])


def _dst_capture(*argv: str) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(repo: Path, root: Path, expected: Report) -> None:
    from unittest.mock import patch

    code, help_text, err = _dst_capture("--help")
    assert code == 0 and not err
    assert all(flag in help_text for flag in ("--repo", "--strict", "--json", "--out"))
    argv = ("--repo", str(repo))
    code, text, err = _dst_capture(*argv)
    assert code == 0 and not err and all(name in text for name in expected["resolutions"])
    code, rendered, err = _dst_capture(*argv, "--json")
    assert code == 0 and not err and json.loads(rendered) == expected
    assert rendered == canon(expected) + "\n"
    output = root / "reports" / "result.json"
    assert _dst_capture(*argv, "--strict", "--json", "--out", str(output)) == (1, "", "")
    assert output.read_text(encoding="utf-8") == rendered
    with patch(f"{__name__}.MAX_CACHE_ENTRIES", 2):
        code, text, err = _dst_capture(*argv, "--strict")
    assert code == 2 and not text and "exceeds" in err
    code, text, err = _dst_capture("--repo", str(root))
    assert code == 2 and not text and "error:" in err
    code, text, err = _dst_capture(*argv, "--out", str(output.parent))
    assert code == 2 and not text and "error:" in err


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as temporary:
        base = Path(temporary).resolve()
        repo, linked = base / "repo", base / "linked"
        conflict = _dst_record(repo, linked)
        cache = repo / ".git" / "rr-cache"
        expected: Report = {
            "ok": False, "rerere_enabled": True, "resolutions": _dst_variants(cache, conflict),
        }
        assert build_report(repo) == build_report(linked) == expected
        _dst_cli(repo, base, expected)
        run_git(("config", "extensions.worktreeConfig", "true"), cwd=repo)
        run_git(("config", "--worktree", "rerere.enabled", "false"), cwd=linked)
        assert build_report(repo) == expected
        code, text, err = _dst_capture("--repo", str(linked), "--json", "--strict")
        assert code == 0 and not err
        assert json.loads(text) == {"ok": True, "rerere_enabled": False, "resolutions": []}


if __name__ == "__main__":
    raise SystemExit(main())
