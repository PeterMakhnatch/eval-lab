from __future__ import annotations

import argparse
import json
import os
import secrets
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from itertools import islice
from pathlib import Path
from typing import Any

from . import regrade, regrade_diff, replay_prepare
from .rt_common import canon, sha256_text

MAX_RUNS = regrade_diff.MAX_BATCH_RUNS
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


def write_batch(
    root: Path, out: Path, image: str, max_runs: int, timeout: int,
    measure: Callable[[Path, str, int], dict[str, Any]], statuses: Sequence[str],
) -> Iterator[dict[str, Any]]:
    assert 1 <= len(statuses) <= 4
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
    batch_id = secrets.token_hex(32)
    counts: Counter[str] = Counter()
    print(f"Regrading {len(trials)} trials with {pinned}", file=sys.stderr, flush=True)
    with open(_path(out), "xb", opener=_private) as output:
        for index, trial in enumerate(trials, 1):
            row = measure(trial, pinned, timeout)
            assert row["status"] in statuses
            declaration = {"id": batch_id, "size": len(trials), "index": index}
            record = {**row, "batch": declaration}
            line = (canon(record) + "\n").encode("utf-8")
            if len(line) > regrade_diff.MAX_LINE or output.tell() + len(line) > regrade_diff.MAX_BYTES:
                raise ValueError("Receipt size limit reached. Earlier rows retained. Use smaller batches.")
            output.write(line)
            output.flush()
            counts[row["status"]] += 1
            if index in (1, len(trials)) or index % 10 == 0:
                progress = "  ".join(f"{key} {counts[key]}" for key in statuses)
                print(f"{index}/{len(trials)}  {progress}", file=sys.stderr, flush=True)
            yield record
    assert sum(counts.values()) == len(trials)


def batch(root: Path, out: Path, image: str, max_runs: int, timeout: int) -> int:
    records = write_batch(root, out, image, max_runs, timeout, regrade.regrade, tuple(regrade.EXIT))
    return max(regrade.EXIT[row["status"]] for row in records)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites regrade-batch",
        description="Regrade trusted saved trials one at a time in offline Docker. Write JSONL for regrade-diff.",
        epilog=f"Read only immediate child directories in name order, up to {MAX_ENTRIES} entries. "
               "Any summary, events, bundle, reward, details, heartbeat, flight log or task file qualifies. "
               "Incomplete trials get unmeasured receipts. Unsafe paths, symlinks and oversized inputs stop the batch. "
               "Exit 0 if all match, 1 for mismatches, 2 for unmeasured results or errors. "
               "Each receipt includes a batch ID, total size and position. Interrupted batches retain completed "
               "rows but cannot be compared. Start again with a new output. No resume or overwrite.",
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
    ordered = rng.sample(("match", "mismatch", "partial", "interrupt", "empty"), 5)
    for scenario in ordered:
        _dst_scenario(runs, root / f"{scenario}.jsonl", scenario, digest, names)
    _dst_output_limits(runs, digest)
    _dst_coverage(root, seed)


def _dst_scenario(runs: Path, out: Path, scenario: str, digest: str, names: list[str]) -> None:
    from unittest.mock import patch

    calls: list[str] = []

    def fake(trial: Path, image: str, timeout: int) -> dict:
        assert (image, timeout) == (digest, 13)
        assert len(list(regrade_diff._read(out))) == len(calls)
        calls.append(trial.name)
        if scenario == "empty" or (scenario == "interrupt" and len(calls) == 3):
            raise KeyboardInterrupt
        if scenario == "partial" and len(calls) >= 3:
            return {"trial": trial.name, "status": "unmeasured", "reason": "invalid_record"}
        score = int(scenario != "mismatch" or len(calls) != 2)
        return {**regrade_diff._receipt(len(calls), score, "fixture"), "trial": trial.name}

    identifier = sha256_text(digest + scenario)
    with (
        patch.object(secrets, "token_hex", return_value=identifier),
        patch.object(regrade, "_image", return_value=digest) as inspect,
        patch.object(regrade, "regrade", fake),
    ):
        code, progress = _dst_command(runs, out)
        inspect.assert_called_once_with("fixture:latest")
        done = {"interrupt": 2, "empty": 0}.get(scenario, 4)
        assert code == {"match": 0, "mismatch": 1, "partial": 2}.get(scenario, 130)
        assert calls == names[:min(done + 1, 4)] and out.stat().st_mode & 0o077 == 0
        rows = list(regrade_diff._read(out))
        assert [r["trial"] for r in rows] == names[:done]
        for i, row in enumerate(rows, 1):
            assert row["batch"] == {"id": identifier, "size": 4, "index": i}
        assert ("Interrupted" if done < 4 else "4/4") in progress
        if done == 4:
            report = regrade_diff.compare(out, out)
            assert report["total"]["paired"] == (2 if scenario == "partial" else 4)
            assert report["coverage"]["before"] == {"status": "complete", "received": 4, "expected": 4}
        saved = out.read_bytes()
        assert _dst_command(runs, out)[0] == 2 and out.read_bytes() == saved
        inspect.assert_called_once()


def _dst_output_limits(runs: Path, digest: str) -> None:
    from unittest.mock import patch

    first = regrade_diff._receipt(0, 0, "fixture")
    saved = {**first, "batch": {"id": digest[7:], "size": 4, "index": 1}}
    size = len(canon(saved).encode("utf-8")) + 1
    second = {**first, "trial": "extra-" * 20}
    for bound in ("MAX_BYTES", "MAX_LINE"):
        out = runs.parent / f"{bound}.jsonl"
        with (
            patch.object(regrade_diff, bound, size),
            patch.object(secrets, "token_hex", return_value=digest[7:]),
            patch.object(regrade, "_image", return_value=digest),
            patch.object(regrade, "regrade", side_effect=[first, second]) as grade,
        ):
            code, message = _dst_command(runs, out)
            assert code == 2 and "size limit reached" in message
            assert grade.call_count == 2 and list(regrade_diff._read(out)) == [saved]


def _dst_diff(left: Path, right: Path, target: Path, code: int, reason: str) -> dict:
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO

    from . import cli

    with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
        result = cli.main(["regrade-diff", str(left), str(right), "--json", "--html", str(target)])
    assert result == code and reason in errors.getvalue(), (code, result, errors.getvalue())
    assert target.exists() == (code == 0)
    return json.loads(output.getvalue()) if output.getvalue() else {}


def _dst_coverage(root: Path, seed: int) -> None:
    import random

    rng, left = random.Random(seed), root / "match.jsonl"
    target, other = root / "rejected.html", root / "other.jsonl"
    for path in ("interrupt.jsonl", "MAX_BYTES.jsonl", "MAX_LINE.jsonl"):
        partial = root / path
        assert not _dst_diff(partial, partial, target, 2, "incomplete before batch")
        assert not _dst_diff(left, partial, target, 2, "incomplete after batch")
    empty = _dst_diff(root / "empty.jsonl", left, target, 2, "empty input")
    assert empty["total"]["paired"] == 0 and empty["coverage"]["before"]["status"] == "empty"
    assert "empty (coverage unknown)" in regrade_diff._text(empty)

    rows = list(regrade_diff._read(root / "mismatch.jsonl"))
    item, rest = rows[0], rows[1:]
    plain = [{key: value for key, value in row.items() if key != "batch"} for row in rows]
    invalid = (None, {}, {"id": "bad"}, {"size": True}, {"size": MAX_RUNS + 1}, {"index": 0},
               {"index": True}, {"index": 1.0}, {"index": 5}, {"extra": 1})
    faults = [({**item, "batch": {**item["batch"], **edit} if edit else edit}, "invalid") for edit in invalid]
    faults.extend([(plain[0], "mixes batch"), ({**item, "batch": rest[0]["batch"]}, "duplicate"),
                   ({**item, "batch": {**item["batch"], "id": sha256_text("other")}}, "mixed"),
                   ({**item, "batch": {**item["batch"], "size": 6}}, "mixed")])
    for bad, why in rng.sample(faults, len(faults)):
        other.write_text("".join(canon(row) + "\n" for row in [bad, *rest]), encoding="utf-8")
        assert not _dst_diff(left, other, target, 2, why)

    for label, group in (("unknown", plain), ("complete", rows)):
        other.write_text("".join(canon(row) + "\n" for row in rng.sample(group, 4)), encoding="utf-8")
        page = root / f"{label}.html"
        report = _dst_diff(left, other, page, 0, "")
        assert report["total"]["paired"] == 4 and report["total"]["transitions"]["10"] == 1
        assert report["coverage"]["after"]["status"] == label
        assert f"After {label}" in regrade_diff._text(report) and f"After {label}" in page.read_text(encoding="utf-8")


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
