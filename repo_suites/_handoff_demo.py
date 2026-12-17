from __future__ import annotations

import json
import random
import subprocess
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import _review_demo, replay, replay_checkpoint, rt_verify
from .rt_common import canon, run_git

MAIN = replay_checkpoint.MAIN


def _revise(repo: Path, seat: str, parent: str, path: str, content: bytes | None) -> tuple[str, str, replay.Row]:
    target = repo / path
    if content is None:
        target.unlink()
    else:
        target.write_bytes(content)
    run_git(["add", "--", path], cwd=repo)
    run_git(["commit", "-q", "-m", f"Scripted {seat} revision"], cwd=repo)
    tip = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.decode().strip()
    return "push", seat, {"ref": MAIN, "old": parent, "new": tip, "paths": [path]}


def build(root: Path, *, remove: bool = False, restore: bool = True) -> Path:
    from .suite_ledgerskew import CONTENT as task

    trial, _ = _review_demo.build(root)
    repo, first = root / "repo", task.seats[0]
    rows = replay._rows(trial)
    for row in rows:
        if row["kind"] == "push":
            _, old, new = replay_checkpoint._push_fields(row)
            row["data"]["paths"] = sorted(name for _, name in rt_verify._diff_paths(repo, old, new))
    tip = rows[-1]["data"]["refs"][MAIN]
    path = task.expect["contract_path"]
    other = next(name for name in task.gold_files[first] if name != path)
    original = (repo / path).read_bytes()
    fixture = (repo / other).read_bytes()
    extra = [_revise(repo, first, tip, other, fixture + b"\n")]
    update = None if remove else original + b"\nWIRE_VERSION = 2\n"
    extra.append(_revise(repo, first, extra[-1][2]["new"], path, update))
    if restore:
        extra.append(_revise(repo, first, extra[-1][2]["new"], path, original))
    revised = replay._rebuild(rows, extra, {MAIN: extra[-1][2]["new"]})
    replay_checkpoint.write_rows(trial / "events.jsonl", revised)
    run_git(["bundle", "create", str(trial / "repo.bundle"), MAIN], cwd=repo)
    summary = {"task": task.name, "mode": "team", "chain_ok": True, "synthetic": True}
    (trial / "summary.json").write_text(canon(summary) + "\n", encoding="utf-8")
    (trial / "reward.json").unlink()
    return trial


def _rewrite(trial: Path, rows: list[replay.Row]) -> None:
    for index, row in enumerate(rows):
        row["ts"] = float(index + 1)
    chain = replay._rebuild(rows, [], rows[-1]["data"]["refs"])
    replay_checkpoint.write_rows(trial / "events.jsonl", chain)


def _command(*args: str) -> tuple[int, replay.Row]:
    from . import handoff_audit

    stream = StringIO()
    with redirect_stdout(stream):
        code = handoff_audit.main([*args, "--json"])
    return code, json.loads(stream.getvalue())


def _incomplete(trial: Path, seed: int) -> None:
    from . import handoff_audit

    rng = random.Random(seed)
    rows = replay._rows(trial)
    notes = [r for r in rows if r["kind"] == "task_done"]
    assert len(notes) == 2
    chosen = rng.choice(notes)
    other = next(r for r in notes if r is not chosen)
    original = chosen["data"]
    faults = [
        ({"from": None}, "no_source_commit"),
        ({"from": other["data"]["from"]}, "source_not_pushed_by_seat"),
        ({"result": {}}, "missing_or_invalid_digest"),
        ({"result": {"sha256": rng.randbytes(32).hex()}}, "digest_not_found"),
    ]
    rng.shuffle(faults)
    for edits, reason in faults:
        chosen["data"] = {**original, **edits}
        _rewrite(trial, rows)
        code, report = _command(str(trial))
        result = report["trials"][0]
        assert code == 2 and result["status"] == "partial"
        assert report["by_status"]["unresolved"] == 1
        unknown = next(r for r in result["receipts"] if r["event"] == chosen["seq"])
        assert unknown["reason"] == reason and "path" not in unknown
    chosen["data"] = original
    changed = next(r for r in rows if r["kind"] == "push")
    paths = changed["data"]["paths"]
    changed["data"]["paths"] = []
    _rewrite(trial, rows)
    assert handoff_audit.audit(trial)["reason"] == "push_paths_differ_from_git"
    changed["data"]["paths"] = paths
    _rewrite(trial, rows)
    with patch.object(handoff_audit, "run_git", side_effect=subprocess.TimeoutExpired("git", 3)):
        assert handoff_audit.audit(trial)["reason"] == "git_timeout"
    first = rows[0]
    first["ts"] = -1
    replay_checkpoint.write_rows(trial / "events.jsonl", rows)
    broken = handoff_audit.audit(trial)
    assert broken["reason"] == "invalid_run_evidence" and not broken["receipts"]
    _rewrite(trial, rows)


def _duplicate(root: Path, trial: Path) -> None:
    from . import handoff_audit
    from .suite_ledgerskew import CONTENT as task

    repo = root / "repo"
    rows = replay._rows(trial)
    contract = task.expect["contract_path"]
    other = next(path for path in task.gold_files[task.seats[0]] if path != contract)
    seat = task.seats[0]
    tip = rows[-1]["data"]["refs"][MAIN]
    update = _revise(repo, seat, tip, other, (repo / contract).read_bytes())
    result = next(r["data"]["result"] for r in rows if r["kind"] == "task_done")
    new = update[2]["new"]
    revised = replay._rebuild(rows, [update, ("task_add", seat, {"id": "again", "needs": [], "owner": seat}),
                                    ("task_claim", seat, {"id": "again"}),
                                    ("task_done", seat, {"id": "again", "from": new, "result": result})], {MAIN: new})
    replay_checkpoint.write_rows(trial / "events.jsonl", revised)
    run_git(["bundle", "create", str(trial / "repo.bundle"), MAIN], cwd=repo)
    report = handoff_audit.audit(trial)
    assert report["status"] == "partial"
    note = report["receipts"][-1]
    assert note["reason"] == "ambiguous_digest" and note["matching_paths"] == 2 and "path" not in note


def simulate(root: Path) -> None:
    from . import handoff_audit

    seed = 2026121701
    root.mkdir(parents=True, exist_ok=True)
    trial = build(root)
    first = replay_checkpoint.load_run(trial)["source"]
    code, summary = _command(str(trial), "--through-event", "15")
    assert code == 0 and summary["by_status"]["restored"] == 2 and summary["owner_pushed"] == 1
    assert summary["all_later_pushes_match"] == 0 and summary["compared_after_boundary"] == 2
    notes = summary["trials"][0]["receipts"]
    assert [r["event"] for r in notes] == [8, 15]
    for record in notes:
        assert record["first_mismatch"]["event"] == 17
        assert record["first_mismatch"]["seat"] == "accounts"
        assert record["first_restoration"]["event"] == 18
        assert [p["state"] for p in record["observations"][-3:]] == ["match", "changed", "match"]
        assert [p["content_changed"] for p in record["observations"][-3:]] == [False, True, True]
    assert handoff_audit.audit(trial, 7)["status"] == "no_completions"
    assert handoff_audit.audit(trial, 8)["receipts"] == [dict(notes[0], comparison_start=8, later_pushes=4)]
    assert handoff_audit.audit(trial, 999)["reason"] == "invalid_event_boundary"
    assert handoff_audit.audit(trial, before_review=True)["reason"] == "unsupported_review"
    assert replay_checkpoint.load_run(trial)["source"] == first
    _incomplete(trial, seed)
    _duplicate(root, trial)
    other = root / "removed"
    other.mkdir()
    dropped = build(other, remove=True, restore=False)
    rows = replay._rows(dropped)
    rows.insert(-1, rows.pop(14))
    _rewrite(dropped, rows)
    code, mixed = _command(str(trial), str(dropped))
    assert code == 2 and mixed["runs_by_status"] == {"audited": 1, "partial": 1}
    assert mixed["by_status"]["stale"] == 2 and mixed["stale_at_completion"] == 1
    late = mixed["trials"][1]["receipts"][-1]
    assert late["first_mismatch"]["event"] == 16 and late["at_close"] == late["at_completion"] == "missing"
    assert late["later_pushes"] == 0
