from __future__ import annotations

import json
import random
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import _sim_partner, _timeout_review, regrade, replay, replay_checkpoint, replay_prepare
from .rt_common import canon

SEEDS = (2026121901, 2026121902)
IMAGE = _sim_partner.IMAGE
Row = replay.Row


def _sample(root: Path, rng: random.Random) -> tuple[Path, Row]:
    source = _sim_partner._trial(root, rng.choice("AB"), bool(rng.getrandbits(1)))
    info = json.loads((source / "summary.json").read_bytes())
    seats = _sim_partner.TASK.seats
    timed = rng.choice(seats)
    info.update(reward=None, chain_ok=None, seats={s: dict(seat=s, timed_out=s == timed) for s in seats})
    (source / "reward.json").unlink()
    (source / "summary.json").write_text(canon(info), encoding="utf-8")
    return source, info


def _run(root: Path, image: str, timeout: int, *, inspect_timeout: bool, fault: str) -> Row:
    assert inspect_timeout and image == IMAGE and timeout == 90
    command = regrade._create(root, image, "trial", inspect_timeout=True)
    assert "--network=none" in command and "--read-only" in command and "--cap-drop=ALL" in command
    assert "main(inspect_timeout=True)" in command[-1]
    mounts = [a for a in command if a.startswith("type=bind")]
    assert len(mounts) == 4 and all("reward.json" not in m and ",readonly," in m for m in mounts)
    folder = root / "trial"
    assert not (folder / "reward.json").exists()
    if fault == "timeout":
        raise TimeoutError
    status = dict(wire=True, unit=fault != "code")
    gates = ["missing_note"] if fault == "gate" else []
    failures = gates + (["check_failed:unit"] if not status["unit"] else [])
    row: Row = dict(reason="graded", runtime=["python", "git"], stored_reward=None, gates=gates, checks=status,
                    failures=failures, replayed_reward=int(not failures), source_sha256=regrade.guest.source_digest(root / "repo_suites"),
                    files_sha256={k: replay_checkpoint.file_sha256(folder / k) for k in regrade.guest.UNSCORED})
    if fault == "unexpected":
        row["stored_reward"] = 0
    elif fault == "short":
        del status["unit"]
    elif fault == "wrong":
        row["source_sha256"] = "0" * 64
    elif fault == "extra":
        row["failures"] = ["push_chain_broken"]
        row["replayed_reward"] = 0
    return row


def _matrix(source: Path, rng: random.Random, seed: int) -> None:
    before = {p.name: p.read_bytes() for p in source.iterdir() if p.is_file()}
    states = ["ok", "timeout", "wrong", "unexpected", "short", "extra", "code", "gate"]
    for fault in rng.sample(states, len(states)):
        def run(root: Path, image: str, timeout: int, *, inspect_timeout: bool, state: str = fault) -> Row:
            return _run(root, image, timeout, inspect_timeout=inspect_timeout, fault=state)

        out = StringIO()
        args = [str(source), "--image", IMAGE, "--json", "--inspect-timeout"]
        with patch.object(regrade, "_image", return_value=IMAGE), patch.object(regrade, "_run", side_effect=run) as calls:
            with redirect_stdout(out):
                assert regrade.main(args) == 2, (seed, fault)
            assert calls.call_count == 1 and regrade.regrade(source, IMAGE)["reason"] == "missing_recorded_reward"
            assert calls.call_count == 1
        report = json.loads(out.getvalue())
        assert report["status"] == "unmeasured" and report["ranking_eligible"] is False
        assert report["stored_reward"] is report["replayed_reward"] is None and len(report["timed_out"]) == 1
        assert "reward.json" not in report["files_sha256"] and "unmeasured" in _timeout_review.text(report)
        if fault in ("ok", "code", "gate"):
            view = report["snapshot"]
            assert report["reason"] == "snapshot_checked", (seed, fault, report)
            assert view["code_pass"] == (fault != "code") and view["workflow_clear"] == (fault != "gate")
        else:
            assert report["snapshot"] is None and report["reason"] != "snapshot_checked", (seed, fault)
        assert before == {p.name: p.read_bytes() for p in source.iterdir() if p.is_file()}


def _blocked(source: Path, summary: Row, root: Path, seed: int) -> None:
    with patch.object(regrade, "_image") as images, patch.object(regrade, "_run") as calls:
        invalid = {**summary, "seats": {k: dict(seat=k, timed_out=False) for k in summary["seats"]}}
        (source / "summary.json").write_text(canon(invalid), encoding="utf-8")
        assert regrade.inspect_timeout(source, IMAGE)["reason"] == "timeout_not_established"
        (source / "summary.json").write_text(canon(summary), encoding="utf-8")
        (source / "reward.json").write_text('{"reward":1}', encoding="utf-8")
        (source / "summary.json").write_text(canon({**summary, "reward": 1}), encoding="utf-8")
        assert regrade.inspect_timeout(source, IMAGE)["reason"] == "recorded_reward_present"
        bare, rows = replay_prepare._dst_source(root / "bare", seed)
        (bare / "reward.json").unlink()
        seats = rows[0]["data"]["seats"]
        old = json.loads((bare / "summary.json").read_bytes())
        old.update(reward=None, seats={s: dict(seat=s, timed_out=True) for s in seats})
        (bare / "summary.json").write_text(canon(old), encoding="utf-8")
        result = regrade.inspect_timeout(bare, IMAGE)
        assert result["reason"] == "missing_seat_push" and result["missing"] == sorted(seats), (seed, result)
        assert not calls.called and not images.called


def run_dst(root: Path) -> None:
    for seed in SEEDS:
        rng = random.Random(seed)
        directory = root / f"timeout-{seed}"
        source, summary = _sample(directory / "complete", rng)
        _matrix(source, rng, seed)
        _blocked(source, summary, directory, seed)
