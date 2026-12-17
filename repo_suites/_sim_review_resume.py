from __future__ import annotations

import json
import random
import shutil
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import (
    cli,
    regrade,
    regrade_at,
    regrade_diff,
    replay,
    replay_prepare,
    review_impact,
    review_report,
)
from .rt_common import canon, sha256_text


def _setup(root: Path, seed: int) -> Path:
    trial, rows, _ = regrade_at._dst_history(root, seed, "team")
    stem = rows[3]["seat"] + "_pass2"
    summary = replay_prepare._object(trial / "summary.json")
    summary.update(orchestration_mode="team-falsify", seats={"falsifier": {"timed_out": False, "exit_code": 0}, stem: {}})
    (trial / "summary.json").write_text(canon(summary), encoding="utf-8")
    review_impact._dst_session(trial, "falsifier", "50", seed)
    review_impact._dst_session(trial, stem, "51", seed)
    runs = root / "runs"
    runs.mkdir()
    for name in random.Random(seed).sample(["a", "b", "c"], 3):
        shutil.copytree(trial, runs / name)
    return runs


def _invoke(runs: Path, out: Path, previous: Path | None = None, *options: str) -> tuple[int, replay.Row]:
    command = ["review-impact", "--runs", str(runs), "--image", "local", "--max-runs", "3", "--json", "--out", str(out)]
    if previous is not None:
        command.extend(["--resume-from", str(previous)])
    with redirect_stderr(StringIO()), redirect_stdout(StringIO()) as stdout:
        code = cli.main([*command, *options])
    return code, json.loads(stdout.getvalue() or "{}")


def _corrupt(runs: Path, source: Path) -> None:
    row, middle, last = source.read_bytes().splitlines(keepends=True)
    edited = json.loads(row)
    edited["delta"] += 1
    bad = runs.parent / "bad.jsonl"
    out = runs.parent / "unused.jsonl"
    for content in (row + last, middle + row, row + row, row + b"{\n", row + b"x" * (regrade_diff.MAX_LINE + 1),
                    (canon(edited) + "\n").encode(), row + middle + last + last, row + b'{"batch":1,"batch":2}\n'):
        bad.write_bytes(content)
        assert _invoke(runs, out, bad) == (2, {}) and not out.exists()
    saved = source.read_bytes()
    assert _invoke(runs, source, source) == (2, {}) and source.read_bytes() == saved
    alias = runs.parent / "alias.jsonl"
    alias.symlink_to(source)
    assert _invoke(runs, out, alias) == (2, {}) and not out.exists()
    (runs / "a").rename(runs / "d")
    assert _invoke(runs, out, source) == (2, {}) and not out.exists()
    (runs / "d").rename(runs / "a")


def _stale(runs: Path, source: Path, seed: int) -> None:
    receipts = list(regrade_diff._read(source))
    out = runs.parent / "updated.jsonl"
    header = runs / "a" / "omp-session-falsifier" / f"session-{seed}.jsonl"
    summary = runs / "b" / "summary.json"
    header.write_text(header.read_text().replace(":50+", ":49.9+"))
    summary.write_text(summary.read_text() + "\n")
    (runs / "c" / "details.json").write_text("{}")
    code, stats = _invoke(runs, out, source)
    updated = list(regrade_diff._read(out))
    assert code == 0 and stats["resume"]["retried"] == {"evidence": 3}
    assert updated[0]["review_header_sha256"] != receipts[0]["review_header_sha256"]
    assert updated[1]["original_files_sha256"] != receipts[1]["original_files_sha256"]
    assert updated[2]["details_sha256"] != receipts[2]["details_sha256"]
    (runs / "c" / "events.jsonl").write_text("broken\n")
    code, stats = _invoke(runs, runs.parent / "invalid.jsonl", out)
    assert code == 2 and stats["resume"]["reused"] == 2 and stats["unmeasured_reasons"] == {"invalid_record": 1}
    assert stats["counts"]["compared"] == 2 and stats["counts"]["unmeasured"] == 1


def _changed_settings(runs: Path, source: Path) -> None:
    def unavailable(trial: Path, image: str, timeout: int) -> replay.Row:
        return {"schema": "repo_suites.review-impact.v1", "trial": trial.name, "status": "unmeasured",
                "reason": "before_timeout", "before": None, "final": None, "counterfactual": True}

    with patch.object(review_impact, "review_impact", side_effect=unavailable) as execute:
        _retry_settings(runs, source)
        assert execute.call_count == 21


def _retry_settings(runs: Path, source: Path) -> None:
    variants = (("--timeout", "20"), ("--image", "alias"), ("--max-runs", "4"))
    for option, value in variants:
        code, report = _invoke(runs, runs.parent / (option + ".jsonl"), source, option, value)
        assert code == 2 and report["resume"]["retried"] == {"options": 3}
    with patch.object(regrade, "_image", return_value="sha256:" + "a" * 64):
        code, report = _invoke(runs, runs.parent / "new-image.jsonl", source)
        assert code == 2 and report["resume"]["retried"] == {"options": 3}
    with patch.object(regrade.guest, "source_digest", return_value="b" * 64):
        code, report = _invoke(runs, runs.parent / "new-grader.jsonl", source)
        assert code == 2 and report["resume"]["retried"] == {"grader": 3}
    with patch.object(replay_prepare, "_verifier", return_value="e" * 64):
        code, report = _invoke(runs, runs.parent / "new-verifier.jsonl", source)
        assert code == 2 and report["resume"]["retried"] == {"evidence": 3}
    legacy = runs.parent / "legacy.jsonl"
    rows = list(regrade_diff._read(source))
    legacy.write_text("".join(canon({k: v for k, v in row.items() if k != "checkpoint"}) + "\n" for row in rows))
    code, report = _invoke(runs, runs.parent / "upgraded.jsonl", legacy)
    assert code == 2 and report["resume"]["retried"] == {"legacy": 3}


def run_dst(root: Path, seed: int) -> None:
    runs = _setup(root, seed)
    image = "sha256:" + sha256_text(str(seed))
    rng = random.Random(seed)
    partial = root / "partial.jsonl"
    recovered = root / "recovered.jsonl"
    calls = 0

    def grade(work: Path, digest: str, timeout: int) -> replay.Row:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise TimeoutError
        if calls == 4:
            raise KeyboardInterrupt
        return regrade_at._dst_grade(work, len(replay._rows(work / "trial")) == 5)

    with (
        patch.object(regrade, "_image", return_value=image),
        patch.object(regrade, "_run", side_effect=grade),
        patch("secrets.token_hex", side_effect=lambda n: rng.randbytes(n).hex()),
    ):
        assert _invoke(runs, partial) == (130, {}) and calls == 4
        completed = list(regrade_diff._read(partial))
        assert len(completed) == 2 and completed[1]["reason"] == "before_timeout"
        saved = partial.read_bytes() + b'{"batch":{'
        partial.write_bytes(saved)
        code, report = _invoke(runs, recovered, partial)
        assert code == 0 and partial.read_bytes() == saved and calls == 8
        assert report["resume"] == {"previous": 2, "ignored_tail": True, "reused": 1, "retried": {"unmeasured": 1}}
        assert report["batch_id"] != completed[0]["batch"]["id"] and not recovered.stat().st_mode & 0o077
        assert report["counts"]["improved"] == 3 and review_report.summarize(recovered)[0]["compared"] == 3
        code, report = _invoke(runs, root / "unchanged.jsonl", recovered)
        assert code == 0 and report["resume"]["reused"] == 3 and calls == 8
        _corrupt(runs, recovered)
        assert calls == 8
        _changed_settings(runs, recovered)
        _stale(runs, recovered, seed)
