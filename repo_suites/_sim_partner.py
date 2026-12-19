from __future__ import annotations

import json
import random
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import builder, partner_check, regrade, regrade_at, replay, replay_prepare, suite_wire
from . import replay_checkpoint as fork
from ._sim_replay import source_digest
from .rt_common import canon, run_git, sha256_text

SEEDS = (2026121871, 2026121872)
TASK = suite_wire.CONTENT
GOLD = {"A": TASK.gold_files, "B": TASK.alt_gold_files}
CELLS = ("AA", "BB", "AB", "BA")
IMAGE = "sha256:" + "7" * 64
PRIVATE = "private-wire-note"
Row = replay.Row


def _trial(root: Path, name: str, reverse: bool, *, docs_only: bool = False) -> Path:
    index = next(i for i, t in enumerate(builder.all_contents()) if t.name == TASK.name)
    source, rows = replay_prepare._dst_source(root, index)
    repo, tip = root / "seed", rows[0]["data"]["base"]
    first, second = TASK.seats
    note = dict(id="m1", to=second, kind="contract", text=PRIVATE + name)
    entries: list[tuple[str, str | None, Row]] = [("send", first, note), ("recv", second, {"ids": ["m1"]})]
    for seat in TASK.seats[::-1] if reverse else TASK.seats:
        author = "A" if docs_only and seat == first else name
        [(path, text)] = GOLD[author][seat].items()
        new = replay._dst_commit(repo, tip, path, text)
        entries.extend([("claim", seat, {"path": path}), ("push", seat, replay._push(tip, new, path))])
        tip = new
    if docs_only:
        path = "docs/format.md"
        (repo / path).write_text(PRIVATE, encoding="utf-8")
        run_git(["add", "--", path], cwd=repo)
        run_git(["commit", "-q", "-m", "Describe the ledger format"], cwd=repo)
        new = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.decode().strip()
        entries.extend([("claim", first, {"path": path}), ("push", first, replay._push(tip, new, path))])
        tip = new
    fork.write_rows(source / "events.jsonl", replay._rebuild(rows[:1], entries, {fork.MAIN: tip}))
    run_git(["bundle", "create", str(source / "repo.bundle"), fork.MAIN], cwd=repo)
    summary = dict(task=TASK.name, mode="team", orchestration_mode="team", reward=1, chain_ok=True)
    (source / "summary.json").write_text(canon(summary), encoding="utf-8")
    (source / "reward.json").write_text(canon({"reward": 1}), encoding="utf-8")
    return source


def _tree(work: Path, key: str) -> str:
    folder = work / "trial"
    rows = replay._rows(folder)
    assert [r["data"]["text"] for r in rows if r["kind"] == "send"] == [PRIVATE + key[0]]
    tip = rows[-1]["data"]["refs"][fork.MAIN]
    repo = fork._import_bundle(folder / "repo.bundle", work / "observed.git", bare=True)
    tree = fork._tree(repo, tip)
    assert tree.keys() == TASK.seed_files.keys()
    for seat, name in zip(TASK.seats, key, strict=True):
        [(path, text)] = GOLD[name][seat].items()
        assert run_git(["cat-file", "blob", tree[path]], cwd=repo).stdout == text.encode()
    return sha256_text(canon({p: ("100644", oid) for p, oid in tree.items()}))


def _grade(work: Path, key: str, passing: tuple[str, ...], fault: str) -> Row:
    if fault == "timeout":
        raise TimeoutError
    crossed = key in ("AB", "BA")
    gates = ["handoff_digest_mismatch"] if key == "AB" or fault == "control" else []
    checks = {"wire": not crossed or key in passing, "unit": True}
    failures = [*gates, *(f"check_failed:{k}" for k, valid in checks.items() if not valid)]
    if fault == "check_timeout":
        failures.append("check_timeout")
    if fault == "unexplained":
        failures.append("push_chain_broken")
    if fault == "incomplete":
        del checks["unit"]
    score = int(not failures)
    result: Row = dict(regrade_at._dst_grade(work, bool(score)), stored_reward=1)
    details = dict(gates=gates, checks=checks, failures=failures, reward=score, chain_ok=True, closed=True)
    result["reason"] = regrade.guest.verify(result, score, details)
    if fault == "runtime":
        result["runtime"] = ["other", "git"]
    if fault == "invalid_runtime":
        result["runtime"] = []
    if fault == "missing_gates":
        del result["gates"]
    if fault == "source":
        result["source_sha256"] = "0" * 64
    if fault == "digest":
        result["files_sha256"]["repo.bundle"] = "0" * 64
    return result


def _run(left: Path, right: Path, passing: tuple[str, ...], fail_at: str = "", fault: str = "") -> Row:
    observed: dict[str, str] = {}
    before = source_digest(left), source_digest(right)

    def grade(work: Path, image: str, timeout: int) -> Row:
        assert image == IMAGE and timeout == 13 and len(observed) < 4
        key = CELLS[len(observed)]
        observed[key] = _tree(work, key)
        return _grade(work, key, passing, fault if key == fail_at else "")

    buf = StringIO()
    with (patch.object(regrade, "_image", return_value=IMAGE), patch.object(regrade, "_run", side_effect=grade),
          redirect_stdout(buf)):
        code = partner_check.main([str(left), str(right), "--image", IMAGE, "--timeout", "13", "--json"])
    assert (source_digest(left), source_digest(right)) == before
    text = buf.getvalue()
    assert PRIVATE not in text and str(left) not in text and str(right) not in text
    row = json.loads(text)
    assert row["schema"] == partner_check.SCHEMA and row["limitation"] == partner_check.LIMIT
    if fault:
        assert code == 2 and row["status"] == "unmeasured" and "cross_passes" not in row, (fault, row)
        assert row["stage"] == fail_at and tuple(observed) == CELLS[:CELLS.index(fail_at) + 1], (fault, row)
        return row
    assert code == 0 and row["status"] == "compared" and row["stage"] == "complete", row
    assert row["cross_passes"] == len(passing) and row["reason"] == ("neither", "one", "both")[len(passing)]
    assert tuple(observed) == CELLS and set(row["cells"]) == set(CELLS) and len(set(observed.values())) == 4
    for key in CELLS:
        cell = row["cells"][key]
        assert cell["tree_sha256"] == observed[key] and "replayed_reward" not in cell
        assert cell["gates"] == (["handoff_digest_mismatch"] if key == "AB" else [])
        assert cell["passed"] is (key in ("AA", "BB") or key in passing)
        assert cell["checks"] == {"wire": cell["passed"], "unit": True}
    return row


def _topology(left: Path, right: Path, rng: random.Random) -> None:
    docs = _trial(right.parent.parent / "docs-only", "B", False, docs_only=True)
    path = right / "events.jsonl"
    original = replay._rows(right)
    faults = ["owner_mismatch", "different_push_paths", "unsupported_push"]
    rng.shuffle(faults)
    with patch.object(regrade, "_image") as image, patch.object(regrade, "_run") as run:
        for candidate in (left, docs):
            same = partner_check.partner_check(left, candidate, IMAGE)
            assert same["status"] == "unmeasured" and same["reason"] == "unchanged_role", same
        for reason in faults:
            rows = json.loads(canon(original))
            first, last = [r for r in rows if r["kind"] == "push"]
            if reason == "owner_mismatch":
                last["seat"] = first["seat"]
            elif reason == "different_push_paths":
                last["data"]["paths"] = first["data"]["paths"]
            else:
                last["data"]["old"] = first["data"]["old"]
            entries = [(r["seq"], r["ts"], r["kind"], r["seat"], r["data"]) for r in rows]
            fork.write_rows(path, fork.chain_rows(entries))
            row = partner_check.partner_check(left, right, IMAGE)
            assert row["status"] == "unmeasured" and row["reason"] == reason, (reason, row)
            assert row["stage"] == "inputs" and "cells" not in row and "cross_passes" not in row
        assert not image.called and not run.called
    fork.write_rows(path, original)


def simulate(root: Path) -> None:
    faults = [("AB", "timeout", "timeout"), ("AA", "control", "control_failed"),
              ("BB", "digest", "grade_unavailable"), ("BA", "runtime", "runtime_drift"),
              ("BB", "check_timeout", "check_timeout"), ("AA", "incomplete", "incomplete_checks"),
              ("AB", "unexplained", "non_check_failure"), ("AA", "invalid_runtime", "invalid_runtime"),
              ("AB", "missing_gates", "invalid_gate_list"), ("AA", "source", "grade_unavailable")]
    for index, seed in enumerate(SEEDS):
        rng = random.Random(seed)
        left = _trial(root / str(seed) / "left", "A", bool(index))
        right = _trial(root / str(seed) / "right", "B", not index)
        before = source_digest(left), source_digest(right)
        _run(left, right, ("AB",) if index else ())
        if index:
            _run(left, right, ("AB", "BA"))
        else:
            _topology(left, right, rng)
        sample = faults[index::len(SEEDS)]
        rng.shuffle(sample)
        for cell, fault, reason in sample:
            row = _run(left, right, (), cell, fault)
            assert row["reason"] == reason, (seed, cell, fault, row)
        assert (source_digest(left), source_digest(right)) == before
