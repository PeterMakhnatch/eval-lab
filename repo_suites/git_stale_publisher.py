from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from tempfile import TemporaryDirectory
from typing import TypedDict
from unittest.mock import patch

from .rt_common import canon, run_git, seed_commit

REF = "refs/heads/main"
REFSPEC = f"{REF}:{REF}"
STALE_STATUS = f"!\t{REFSPEC}\t[rejected] (stale info)".encode("ascii")
PUBLISHERS = ("a", "b")
GIT_TIMEOUT = 5


class Report(TypedDict):
    ok: bool
    findings: list[str]
    ref: str
    base: str
    first: str
    first_commit: str
    stale_commit: str
    first_exit: int
    after_first: str
    stale_exit: int
    stale_rejected: bool
    after_stale: str


def _tip(remote: Path) -> str:
    return run_git(("rev-parse", "--verify", REF), cwd=remote, timeout=GIT_TIMEOUT).stdout.decode("ascii").strip()


def _prepare(remote: Path, publisher: str, base: str) -> tuple[Path, str]:
    assert publisher in PUBLISHERS
    repo = remote.parent / publisher
    run_git(("clone", "-q", "--no-hardlinks", str(remote), str(repo)), cwd=remote.parent, timeout=GIT_TIMEOUT)
    (repo / "payload").write_text(publisher + "\n", encoding="utf-8")
    run_git(("commit", "-qam", f"publish {publisher}"), cwd=repo, timeout=GIT_TIMEOUT)
    lineage = run_git(("rev-list", "--parents", "-1", REF), cwd=repo, timeout=GIT_TIMEOUT).stdout.decode("ascii").split()
    if len(lineage) != 2 or lineage[1] != base:
        raise ValueError(f"publisher {publisher} did not prepare a direct child of the shared base")
    return repo, lineage[0]


def _push(repo: Path, base: str) -> CompletedProcess[bytes]:
    args = ("push", "--porcelain", f"--force-with-lease={REF}:{base}", "origin", REFSPEC)
    return run_git(args, cwd=repo, timeout=GIT_TIMEOUT, check=False)


def _race(work: Path, first: str) -> Report:
    assert work.is_absolute() and first in PUBLISHERS
    seed, remote = work / "seed", work / "remote.git"
    base = seed_commit(seed, {"payload": "base\n"}, "shared base")
    run_git(("clone", "-q", "--bare", str(seed), str(remote)), cwd=work, timeout=GIT_TIMEOUT)
    first_repo, first_commit = _prepare(remote, first, base)
    stale_repo, stale_commit = _prepare(remote, "b" if first == "a" else "a", base)
    if first_commit == stale_commit or _tip(remote) != base:
        raise ValueError("race requires two distinct proposals and an unchanged remote base")
    winner = _push(first_repo, base)
    after_first = _tip(remote)
    stale = _push(stale_repo, base)
    after_stale = _tip(remote)
    stale_rejected = stale.returncode == 1 and STALE_STATUS in stale.stdout.split(b"\n", 4)
    findings = []
    if winner.returncode != 0 or after_first != first_commit:
        findings.append("first update did not publish its commit")
    if not stale_rejected:
        findings.append("second update did not receive a stale lease rejection")
    if after_stale != after_first:
        findings.append("second update moved the remote ref")
    return {
        "ok": not findings, "findings": findings, "ref": REF, "base": base, "first": first,
        "first_commit": first_commit, "stale_commit": stale_commit,
        "first_exit": winner.returncode, "after_first": after_first,
        "stale_exit": stale.returncode, "stale_rejected": stale_rejected, "after_stale": after_stale,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.git_stale_publisher",
        description="Prepare two updates from one base and push both to a disposable local Git remote.",
    )
    parser.add_argument("--first", choices=PUBLISHERS, default="a", help="publisher that pushes first (default: a)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if the race violates an invariant")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _render(report: Report) -> str:
    outcome = "PASS" if report["ok"] else "FAIL"
    return "\n".join((
        f"{outcome} {report['ref']} from {report['base']}",
        f"first ({report['first']}): {report['first_commit']}; exit {report['first_exit']}; ref {report['after_first']}",
        f"stale: {report['stale_commit']}; exit {report['stale_exit']}; ref {report['after_stale']}",
        *report["findings"],
    ))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with TemporaryDirectory(prefix="repo-suites-publish-") as raw:
            report = _race(Path(raw), args.first)
        text = canon(report) if args.json else _render(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, RuntimeError, TimeoutExpired, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _capture(*argv: str) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_cli(root: Path) -> None:
    code, text, err = _capture("--help")
    assert code == 0 and not err and all(flag in text for flag in ("--first", "--json", "--out", "--strict"))
    code, text, err = _capture("--first", "c")
    assert code == 2 and not text and "invalid choice" in err
    code, text, err = _capture("--json", "--strict")
    assert code == 0 and not err
    a = json.loads(text)
    assert text == canon(a) + "\n" and a["ok"] and a["first"] == "a"
    path = root / "reports" / "race.json"
    assert _capture("--first", "b", "--out", str(path), "--json", "--strict") == (0, "", "")
    b = json.loads(path.read_bytes())
    assert b["ok"] and b["first"] == "b" and a["base"] == b["base"]
    assert a["first_commit"] == b["stale_commit"] and b["first_commit"] == a["stale_commit"]
    for race in (a, b):
        assert len({race["base"], race["first_commit"], race["stale_commit"]}) == 3
        assert race["first_exit"] == 0 and race["stale_exit"] == 1 and race["stale_rejected"]
        assert race["first_commit"] == race["after_first"] == race["after_stale"] and not race["findings"]


def _dst_faults() -> None:
    push = _push

    def lose_ref(repo: Path, base: str) -> CompletedProcess[bytes]:
        result = push(repo, base)
        if repo.name == "b":
            run_git(("push", "--force", "origin", REFSPEC), cwd=repo, timeout=GIT_TIMEOUT)
        return result

    def wrong_rejection(repo: Path, base: str) -> CompletedProcess[bytes]:
        if repo.name == "a":
            return push(repo, base)
        return run_git(("push", "--porcelain", "origin", f"missing:{REF}"), cwd=repo, timeout=GIT_TIMEOUT, check=False)

    with patch(f"{__name__}._push", lose_ref):
        code, text, err = _capture("--strict", "--json")
    race = json.loads(text)
    assert code == 1 and not err and not race["ok"] and race["stale_rejected"]
    assert race["after_first"] == race["first_commit"] and race["after_stale"] == race["stale_commit"]
    assert race["findings"] == ["second update moved the remote ref"]
    with patch(f"{__name__}._push", wrong_rejection):
        code, text, err = _capture()
    assert code == 0 and not err and text.startswith("FAIL ")
    assert "second update did not receive a stale lease rejection" in text
    assert "second update moved the remote ref" not in text


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as raw:
        _dst_cli(Path(raw))
    _dst_faults()


if __name__ == "__main__":
    raise SystemExit(main())
