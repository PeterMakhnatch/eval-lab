from __future__ import annotations

import json
import random
import shutil
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import _sim_review_trace as sim
from . import regrade, regrade_at, replay, review_trace, review_trace_batch, trace_report
from .rt_common import canon

SEEDS = (2026121801, 2026121802)
Row = replay.Row


def _cli(root: Path, dest: Path, *args: str) -> tuple[int, Row]:
    log, err = StringIO(), StringIO()
    with redirect_stdout(log), redirect_stderr(err):
        rc = review_trace.main(["--image", sim.IMAGE, "--runs", str(root / "runs"),
                                "--max-runs", "4", "--timeout", "12", "--json", "--out", str(dest), *args])
    assert sim.PRIVATE not in log.getvalue() + err.getvalue()
    return rc, json.loads(log.getvalue()) if log.getvalue() else {}


def _incomplete(root: Path, prior: Path) -> None:
    try:
        trace_report.summarize(prior)
    except ValueError:
        pass
    else:
        raise AssertionError("partial, altered or mixed batch accepted")
    dest = root / "rejected"
    assert _cli(root, dest, "--resume-from", str(prior)) == (2, {})
    assert not dest.exists()


def _bad_inputs(root: Path, full: Path, other: Path) -> None:
    rows = full.read_bytes().splitlines(keepends=True)
    alt = other.read_bytes().splitlines(keepends=True)
    plain = canon({k: v for k, v in json.loads(rows[0]).items() if k != "batch"}).encode() + b"\n"
    edited = json.loads(rows[1])
    edited["batch"]["selection_sha256"] = "7" * 64
    broken = canon(edited).encode() + b"\n"
    bad = [rows[1:] + rows[:1], [rows[0], *alt[1:]], [*rows, rows[-1]], [*rows[:2], b"{}\n", rows[3]],
           [rows[0], broken, *rows[2:]], [plain, *rows[1:]], [*rows[:3], plain], [rows[0], rows[0], *rows[2:]]]
    path = root / "altered"
    for fault in bad:
        path.write_bytes(b"".join(fault))
        _incomplete(root, path)
    present = full.read_bytes()
    assert _cli(root, full) == (2, {}) and present == full.read_bytes()
    assert _cli(root, root / "runs" / "refuse") == (2, {}) and not (root / "runs" / "refuse").exists()
    link = root / "symlink"
    link.symlink_to(full)
    _incomplete(root, link)
    assert full.read_bytes() == present


def _retry(root: Path, full: Path, rng: random.Random) -> None:
    data = full.read_bytes()
    truncated = root / "unfinished"
    truncated.write_bytes(data[:-rng.randint(10, 50)])
    corrected = root / "corrected"
    code, stats = _cli(root, corrected, "--resume-from", str(truncated))
    assert code == 0 and stats["reused"] == 3 and stats["ignored_tail"] and stats["previous"] == 3
    assert trace_report.summarize(corrected)[0]["traced"] == 4 and full.read_bytes() == data
    _bad_inputs(root, full, corrected)
    destination = root / "mismatch"
    renamed = root / "runs" / "renamed"
    original = sorted((root / "runs").iterdir())[rng.randrange(4)]
    original.rename(renamed)
    assert _cli(root, destination, "--resume-from", str(full)) == (2, {}) and not destination.exists()
    renamed.rename(original)
    (original / "details.json").write_text(canon({"seed": rng.random()}))
    code, stats = _cli(root, destination, "--resume-from", str(full))
    assert code == 0 and stats["reused"] == 3 and stats["retried"] == {"evidence": 1}
    capped = root / "capped"
    code, stats = _cli(root, capped, "--resume-from", str(full), "--max-events", "2")
    assert code == 2 and stats["retried"] == {"options": 4} and stats["traced"] == 0
    assert trace_report.summarize(capped)[0]["reasons"] == {"event_limit_exceeded": 4}


def _run(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    trial, _, _ = sim._history(root / "history")
    runs = root / "runs"
    runs.mkdir()
    for name in rng.sample(("private-a", "private-b", "private-c", "private-d"), 4):
        shutil.copytree(trial, runs / name)
    calls = 0
    crash = rng.randint(6, 8)

    def grade(work: Path, image: str, timeout: int) -> Row:
        nonlocal calls
        calls += 1
        assert image == sim.IMAGE and timeout == 12
        if calls == crash:
            raise KeyboardInterrupt
        if calls == crash + 1:
            raise TimeoutError
        return dict(regrade_at._dst_grade(work, True), checks={"unit": True})

    prefix, mixed, full = root / "prefix", root / "mixed", root / "full"
    with (patch.object(regrade, "_image", return_value=sim.IMAGE), patch.object(regrade, "_run", side_effect=grade),
          patch.object(review_trace_batch.secrets, "token_hex", side_effect=lambda n: rng.randbytes(n).hex())):
        assert _cli(root, prefix, "--max-runs", "3") == (2, {}) and calls == 0
        assert _cli(root, prefix) == (130, {}) and calls == crash
        data = prefix.read_bytes()
        assert len(data.splitlines()) == 1 and not prefix.stat().st_mode & 0o077
        assert b"private-" not in data and sim.PRIVATE.encode() not in data
        try:
            trace_report.summarize(prefix)
        except ValueError as exc:
            assert "incomplete trace batch" in str(exc)
        else:
            raise AssertionError("interrupted batch counted as complete")
        code, stats = _cli(root, mixed, "--resume-from", str(prefix))
        assert code == 2 and stats["unmeasured"] == 1 and stats["reused"] == 1 and calls == crash + 9
        assert trace_report.summarize(mixed)[0]["traced"] == 3 and prefix.read_bytes() == data
        code, stats = _cli(root, full, "--resume-from", str(mixed))
        assert code == 0 and calls == crash + 13 and stats["reused"] == 3 and stats["retried"] == {"unmeasured": 1}
        report, _ = trace_report.summarize(full)
        assert report["batch"]["id"] == stats["batch_id"] and report["unique_counts"]["traced"] == 1
        code, again = _cli(root, root / "again", "--resume-from", str(full))
        assert code == 0 and calls == crash + 13 and again["reused"] == 4
        _retry(root, full, rng)
        assert calls == crash + 21


def simulate(root: Path) -> None:
    for seed in SEEDS:
        _run(root / str(seed), seed)
