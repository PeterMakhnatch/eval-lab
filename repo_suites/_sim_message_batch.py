from __future__ import annotations

import json
import random
import shutil
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import (
    _review_demo,
    message_impact,
    message_impact_batch,
    message_report,
    regrade,
    regrade_at,
    replay,
    replay_checkpoint,
    review_trace_batch,
)
from ._sim_message_impact import IMAGE, PRIVATE
from .rt_common import canon

Row = message_impact.Row
SEEDS = (2026121891, 2026121892, 2026121893)


def _cli(root: Path, name: str, previous: str | None = None, *, redact: bool = False,
         retag: bool = False, maximum: int = 3) -> tuple[int, Row]:
    args = ["--runs", str(root / "runs"), "--max-runs", str(maximum), "--image", IMAGE, "--json", "--out", str(root / name)]
    if previous is not None:
        args.extend(["--resume-from", str(root / previous)])
    if redact:
        args.append("--redact-text")
    if retag:
        args.append("--retag")
    log, err = StringIO(), StringIO()
    with redirect_stdout(log), redirect_stderr(err):
        code = message_impact.main(args)
    assert PRIVATE not in log.getvalue() + err.getvalue()
    return code, json.loads(log.getvalue()) if log.getvalue() else {}


def _reject(path: Path) -> None:
    try:
        message_report.summarize(path)
    except ValueError:
        return
    raise AssertionError("bad message batch accepted")


def _alter(root: Path, rng: random.Random, calls: list[bool]) -> None:
    source = (root / "first").read_bytes().splitlines(keepends=True)
    assert len(source) == 3
    keep = rng.randrange(1, 3)
    broken = b"".join(source[:keep]) + source[keep][:rng.randrange(1, len(source[keep]))]
    (root / "cut").write_bytes(broken)
    _reject(root / "cut")
    assert _cli(root, "cut", "first") == (2, {})
    assert (root / "cut").read_bytes() == broken
    before = len(calls)
    code, summary = _cli(root, "repaired", "cut")
    assert code == 2 and summary["previous"] == summary["reused"] == keep and summary["ignored_tail"]
    assert len(calls) == before + 4 * (2 - keep)
    second = (root / "repaired").read_bytes().splitlines(keepends=True)
    altered = json.loads(source[0])
    altered["stored_reward"] = 0
    false = (canon(altered) + "\n").encode()
    variants = [[source[0]], [source[0], *second[1:]], [false, *source[1:]], [source[1], source[0], source[2]]]
    for i, lines in enumerate(variants):
        path = root / f"bad-{i}"
        path.write_bytes(b"".join(lines))
        _reject(path)
        if i:
            assert _cli(root, "no-output", path.name) == (2, {}) and not (root / "no-output").exists()
    assert len(calls) == before + 4 * (2 - keep)


def _resume(root: Path, calls: list[bool], trial: Path) -> None:
    before = len(calls)
    code, summary = _cli(root, "v2", "first", redact=True)
    assert code == 2 and summary["reused"] == 0 and summary["retried"] == {"options": 2, "unmeasured": 1}
    assert len(calls) == before + 10
    report, cases = message_report.summarize(root / "v2")
    assert len(cases) == report["text_edits"] == 1 and report["text_transitions"]["10"] == 1
    code, summary = _cli(root, "again", "v2", redact=True)
    assert code == 2 and summary["reused"] == 2 and len(calls) == before + 10
    changed = trial / "summary.json"
    original = changed.read_bytes()
    changed.write_bytes(original + b" ")
    code, summary = _cli(root, "changed", "v2", redact=True)
    assert code == 2 and summary["reused"] == 1 and summary["retried"] == {"evidence": 1, "unmeasured": 1}
    assert len(calls) == before + 15 and changed.read_bytes() == original + b" "
    with patch.object(message_impact_batch, "_locate", return_value=None):
        assert _cli(root, "race", redact=True) == (2, {})
    assert (root / "race").stat().st_size == 0 and len(calls) == before + 20
    trial.rename(trial.with_name("d"))
    assert _cli(root, "refuse", "v2", redact=True) == (2, {}) and not (root / "refuse").exists()


def _alter_edit(line: bytes, fault: str) -> bytes:
    row = json.loads(line)
    batch = row.pop("batch")
    del batch["receipt_sha256"]
    if fault == "wrong_log":
        row["grades"]["retagged"]["events_sha256"] = "b" * 64
    elif fault == "retagged":
        del row["grades"][fault]
        row["retag"].update(count=0, status="unmeasured", reason="no_contract_sends")
    else:
        assert fault == "redacted_text"
        del row["grades"][fault], row["redaction_marker"]
    return review_trace_batch._record(row, batch, batch["selection_sha256"], [10_000])


def _tag_resume(root: Path, calls: list[bool]) -> None:
    before = len(calls)
    code, summary = _cli(root, "tags", "first", retag=True)
    assert code == 2 and summary["retried"] == {"options": 2, "unmeasured": 1} and len(calls) == before + 10
    first = json.loads((root / "tags").read_bytes().splitlines()[0])
    assert first["schema"] == message_impact.V3 and "redaction_marker" not in first and first["retag"]["count"] == 1
    code, summary = _cli(root, "both", "tags", redact=True, retag=True)
    assert code == 2 and summary["retried"] == {"options": 2, "unmeasured": 1} and len(calls) == before + 22
    code, summary = _cli(root, "unchanged", "both", redact=True, retag=True)
    assert code == 2 and summary["reused"] == 2 and len(calls) == before + 22
    full = (root / "both").read_bytes().splitlines(keepends=True)
    tag = _alter_edit(full[0], "retagged")
    text = _alter_edit(full[1], "redacted_text")
    (root / "incomplete").write_bytes(tag + text + full[2])
    code, summary = _cli(root, "regenerated", "incomplete", redact=True, retag=True)
    assert code == 2 and summary["retried"] == {"evidence": 2, "unmeasured": 1} and len(calls) == before + 34
    refreshed = (root / "regenerated").read_bytes().splitlines()
    for original, current in zip(full, refreshed, strict=True):
        assert json.loads(original).get("grades") == json.loads(current).get("grades")
    wrong = _alter_edit(full[0], "wrong_log")
    (root / "wrong").write_bytes(wrong + full[1] + full[2])
    code, summary = _cli(root, "recovered", "wrong", redact=True, retag=True)
    assert code == 2 and summary["retried"] == {"evidence": 1, "unmeasured": 1} and len(calls) == before + 40
    other = root / "runs" / "b"
    source = replay._rows(other)
    path = other / "events.jsonl"
    replay_checkpoint.write_rows(path, message_impact._retagged(source, message_impact._state(source)))
    code, summary = _cli(root, "absent", "both", redact=True, retag=True)
    assert code == 2 and summary["reused"] == 1 and len(calls) == before + 45
    skipped = json.loads((root / "absent").read_bytes().splitlines()[1])
    assert skipped["retag"]["reason"] == "no_contract_sends" and "retagged" not in skipped["grades"]
    code, summary = _cli(root, "absent-resume", "absent", redact=True, retag=True)
    assert code == 2 and summary["reused"] == 2 and len(calls) == before + 45
    replay_checkpoint.write_rows(path, source)
    assert (root / "both").read_bytes() == b"".join(full)


def _run(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    runs = root / "runs"
    runs.mkdir(parents=True)
    trial, _ = _review_demo.build(root)
    original = shutil.copytree(trial, runs / "a")
    shutil.copytree(trial, runs / "b")
    (runs / "c").mkdir()
    (runs / "c" / "summary.json").write_text("{}")
    calls: list[bool] = []

    def grade(work: Path, image: str, timeout: int) -> Row:
        assert image == IMAGE and timeout == 90 and len(calls) < 78
        rows = replay._rows(work / "trial")
        bodies = [r["data"]["text"] for r in rows if r["kind"] == "send"]
        passed = bool(bodies) and bodies != [message_impact.REDACTED]
        calls.append(passed)
        return dict(regrade_at._dst_grade(work, passed), stored_reward=1, checks={"ledgerskew": True, "unit": True})

    with (patch.object(regrade, "_image", return_value=IMAGE), patch.object(regrade, "_run", side_effect=grade),
          patch.object(review_trace_batch.secrets, "token_hex", side_effect=lambda n: rng.randbytes(n).hex())):
        assert _cli(root, "none", maximum=2) == (2, {}) and not (root / "none").exists() and not calls
        code, summary = _cli(root, "first")
        assert code == 2 and summary["compared"] == 2 and summary["unmeasured"] == 1 and len(calls) == 8
        assert (root / "first").stat().st_mode & 0o077 == 0
        report, cases = message_report.summarize(root / "first")
        assert report["patterns"]["110"] == report["duplicate_copies"] == len(cases) == 1
        assert report["batch"]["id"] == summary["batch_id"] and report["batch"]["size"] == 3
        _alter(root, rng, calls)
        _tag_resume(root, calls)
        _resume(root, calls, original)


def simulate(root: Path) -> None:
    for seed in SEEDS:
        _run(root / str(seed), seed)
