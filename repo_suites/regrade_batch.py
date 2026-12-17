from __future__ import annotations

import argparse
import os
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from itertools import islice
from pathlib import Path

from . import regrade, regrade_diff, replay_prepare
from .rt_common import canon

MAX_RUNS = min(2048, regrade_diff.MAX_ROWS)
MAX_ENTRIES = 8192
MARKERS = {
    **replay_prepare.LIMITS, "details.json": replay_prepare.LIMITS["summary.json"],
    "heartbeat.json": 4 << 20, "flight.jsonl": 64 << 20, "task.json": 4 << 20,
}


def _path(path: Path) -> Path:
    if not str(path).isprintable() or len(os.fsencode(path.absolute())) > 4096:
        raise ValueError("invalid or oversized path")
    return replay_prepare._root(path)


def _trial(path: Path) -> bool:
    found = False
    for name, limit in MARKERS.items():
        try:
            info = (path / name).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError(f"unsafe or oversized trial file {path.name}/{name}")
        found = True
    return found


def _discover(root: Path, max_runs: int) -> list[Path]:
    if root.parent == root or not root.is_dir():
        raise ValueError("expected a directory of recorded runs")
    trials = []
    with os.scandir(root) as entries:
        for index, entry in enumerate(islice(entries, MAX_ENTRIES + 1)):
            if index >= MAX_ENTRIES:
                raise ValueError(f"more than {MAX_ENTRIES} directory entries")
            if entry.is_symlink():
                raise ValueError("symlink in run directory")
            if entry.is_dir(follow_symlinks=False):
                path = _path(Path(entry.path))
                if _trial(path):
                    trials.append(path)
                    if len(trials) > max_runs:
                        raise ValueError("run count exceeds --max-runs, no trials started")
    if not trials:
        raise ValueError("no immediate trial directories with recorded evidence")
    return sorted(trials)


def _private(name: str, flags: int) -> int:
    return os.open(name, flags | os.O_NOFOLLOW, 0o600)


def batch(root: Path, out: Path, image: str, max_runs: int, timeout: int) -> int:
    if not 1 <= max_runs <= MAX_RUNS or not 1 <= timeout <= 300:
        raise ValueError(f"--max-runs must be in 1..{MAX_RUNS} and --timeout in 1..300 seconds")
    root, out = _path(root), _path(out)
    if out.is_relative_to(root) or os.path.lexists(out) or not out.parent.is_dir():
        raise ValueError("--out must be a new file outside the run directory under an existing parent")
    trials = _discover(root, max_runs)
    try:
        pinned = regrade._image(image)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("local image unavailable or unsupported") from exc
    counts: Counter[str] = Counter()
    print(f"Regrading {len(trials)} trials with {pinned}", file=sys.stderr, flush=True)
    with open(_path(out), "xb", opener=_private) as output:
        for index, trial in enumerate(trials, 1):
            row = regrade.regrade(trial, pinned, timeout)
            line = (canon(row) + "\n").encode("utf-8")
            if len(line) > regrade_diff.MAX_LINE or output.tell() + len(line) > regrade_diff.MAX_BYTES:
                raise ValueError("regrade-diff size limit reached. Earlier rows retained. Use smaller batches.")
            output.write(line)
            output.flush()
            counts[row["status"]] += 1
            if index in (1, len(trials)) or index % 10 == 0:
                progress = "  ".join(f"{key} {counts[key]}" for key in regrade.EXIT)
                print(f"{index}/{len(trials)}  {progress}", file=sys.stderr, flush=True)
    assert sum(counts.values()) == len(trials)
    return max(regrade.EXIT[key] for key in counts)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites regrade-batch",
        description="Regrade trusted saved trials one at a time in offline Docker. Write JSONL for regrade-diff.",
        epilog=f"Read only immediate child directories in name order, up to {MAX_ENTRIES} entries. "
               "Any summary, events, bundle, reward, details, heartbeat, flight log or task file qualifies. "
               "Incomplete trials get unmeasured receipts. Unsafe paths, symlinks and oversized inputs stop the batch. "
               "Exit 0 if all match, 1 for mismatches, 2 for unmeasured results or errors. "
               "On interruption, completed rows remain. Use a new output for a new run. No resume or overwrite.",
    )
    parser.add_argument("runs", type=Path, metavar="RUNS", help="directory containing original trial directories")
    parser.add_argument("--out", required=True, type=Path, metavar="NEW.jsonl", help="new file outside RUNS")
    parser.add_argument("--image", required=True, help="trusted local image with Python and Git, pinned once, never pulled")
    parser.add_argument("--max-runs", type=int, required=True, metavar="N",
                        help=f"refuse the whole batch above this count (1..{MAX_RUNS})")
    parser.add_argument("--timeout", type=int, default=90, metavar="SECONDS",
                        help="per-trial grader runtime limit, excluding preparation and cleanup (1..300, default 90)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return batch(args.runs, args.out, args.image, args.max_runs, args.timeout)
    except KeyboardInterrupt:
        print("Interrupted. Completed receipts remain in the output file.", file=sys.stderr)
        return 130


def _dst_command(runs: Path, out: Path, maximum: int = 4, timeout: int = 13) -> tuple[int, str]:
    from contextlib import redirect_stderr
    from io import StringIO

    from . import cli

    with redirect_stderr(StringIO()) as progress:
        code = cli.main(["regrade-batch", str(runs), "--out", str(out), "--image", "fixture:latest",
                         "--max-runs", str(maximum), "--timeout", str(timeout)])
    return code, progress.getvalue()


def _dst_receipts(root: Path, seed: int) -> None:
    import random

    rng, runs = random.Random(seed), root / "records"
    names = ["a", "b", "c", "d"]
    markers = ("summary.json", "events.jsonl", "reward.json", "heartbeat.json")
    for name, marker in rng.sample(list(zip(names, markers, strict=True)), len(names)):
        (runs / name).mkdir(parents=True)
        (runs / name / marker).write_text("{}", encoding="utf-8")
    nested = runs / "other" / "nested"
    nested.mkdir(parents=True)
    (nested / "summary.json").write_text("{}", encoding="utf-8")
    (runs / "index.txt").touch()
    digest = "sha256:" + rng.randbytes(32).hex()
    ordered = rng.sample(("match", "mismatch", "partial", "interrupt"), 4)
    for scenario in ordered:
        _dst_scenario(runs, root / f"{scenario}.jsonl", scenario, digest, names)
    _dst_output_limits(runs, digest)


def _dst_scenario(runs: Path, out: Path, scenario: str, digest: str, names: list[str]) -> None:
    from unittest.mock import patch

    calls: list[str] = []

    def fake(trial: Path, image: str, timeout: int) -> dict:
        assert (image, timeout) == (digest, 13)
        assert len(list(regrade_diff._read(out))) == len(calls)
        calls.append(trial.name)
        if scenario == "interrupt" and len(calls) == 3:
            raise KeyboardInterrupt
        if scenario == "partial" and len(calls) >= 3:
            return {"trial": trial.name, "status": "unmeasured", "reason": "invalid_record"}
        score = int(scenario != "mismatch" or len(calls) != 2)
        return {**regrade_diff._receipt(len(calls), score, "fixture"), "trial": trial.name}

    with patch.object(regrade, "_image", return_value=digest) as inspect, patch.object(regrade, "regrade", fake):
        code, progress = _dst_command(runs, out)
        inspect.assert_called_once_with("fixture:latest")
        assert code == {"match": 0, "mismatch": 1, "partial": 2, "interrupt": 130}[scenario]
        done = 2 if scenario == "interrupt" else 4
        assert calls == names[:3 if scenario == "interrupt" else 4], scenario
        assert [r["trial"] for r in regrade_diff._read(out)] == names[:done]
        assert out.stat().st_mode & 0o077 == 0
        assert ("Interrupted" if done == 2 else "4/4") in progress
        counts = regrade_diff.compare(out, out)["total"]
        assert counts["paired"] == done - (2 if scenario == "partial" else 0)
        saved = out.read_bytes()
        assert _dst_command(runs, out)[0] == 2 and out.read_bytes() == saved
        inspect.assert_called_once()


def _dst_output_limits(runs: Path, digest: str) -> None:
    from unittest.mock import patch

    first = regrade_diff._receipt(0, 0, "fixture")
    size = len(canon(first).encode("utf-8")) + 1
    second = {**first, "trial": "extra-" * 20}
    for bound in ("MAX_BYTES", "MAX_LINE"):
        out = runs.parent / f"{bound}.jsonl"
        with (
            patch.object(regrade_diff, bound, size),
            patch.object(regrade, "_image", return_value=digest),
            patch.object(regrade, "regrade", side_effect=[first, second]) as grade,
        ):
            code, message = _dst_command(runs, out)
            assert code == 2 and "size limit reached" in message
            assert grade.call_count == 2 and list(regrade_diff._read(out)) == [first]


def _dst_rejections(root: Path) -> None:
    from unittest.mock import patch

    runs, trial, out = root / "unsafe", root / "unsafe" / "run", root / "new.jsonl"
    trial.mkdir(parents=True)
    link = root / "link"
    link.symlink_to(runs)
    with patch.object(regrade, "_image") as inspect, patch.object(regrade, "regrade") as grade:
        assert _dst_command(runs, out)[0] == 2
        (trial / "summary.json").touch()
        (runs / "second").mkdir()
        (runs / "second" / "repo.bundle").touch()
        for count, timeout in ((1, 13), (0, 13), (MAX_RUNS + 1, 13), (2, 0), (2, 301)):
            assert _dst_command(runs, out, count, timeout)[0] == 2
        with patch(__name__ + ".MAX_ENTRIES", 1):
            assert _dst_command(runs, out)[0] == 2
        for source, target in ((link, out), (runs, link / "x"), (runs, trial / "x"), (runs, root / "missing" / "x")):
            assert _dst_command(source, target)[0] == 2
        for path in (out, runs / "linked", trial / "events.jsonl"):
            path.symlink_to(root / "absent")
            assert _dst_command(runs, out)[0] == 2 and path.is_symlink()
            path.unlink()
        marker = trial / "reward.json"
        marker.write_bytes(b" " * (MARKERS[marker.name] + 1))
        assert _dst_command(runs, out)[0] == 2 and not out.exists()
        marker.unlink()
        inspect.assert_not_called()
        inspect.side_effect = ValueError("unsupported")
        assert _dst_command(runs, out)[0] == 2 and not out.exists()

        def race(image: str) -> str:
            out.write_bytes(b"another process")
            return "sha256:" + "a" * 64

        inspect.side_effect = race
        assert _dst_command(runs, out)[0] == 2 and out.read_bytes() == b"another process"
        grade.assert_not_called()


def run_dst(root: Path) -> None:
    for seed in (26121771, 26121772, 26121773):
        _dst_receipts(root / str(seed), seed)
    _dst_rejections(root)
