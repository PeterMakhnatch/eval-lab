from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from functools import partial
from pathlib import Path

from . import builder, regrade, replay, spec
from . import replay_checkpoint as checkpoint
from .rt_common import ZERO_SHA, canon, make_row, run_git, sha256_text


def _prefix_refs(rows: list[replay.Row], seq: int, repo: Path) -> tuple[dict[str, str], list[str]]:
    start = rows[0]["data"]
    base, seats = start["base"], start["seats"]
    refs = {checkpoint.MAIN: base}
    selected: dict[str, str] = {}
    missing = set(seats)
    for row in rows:
        if row["kind"] != "push":
            continue
        seat = row["seat"]
        ref, old, new = checkpoint._push_fields(row)
        expected = f"refs/heads/seats/{seat}" if start["mode"] == "silent" else checkpoint.MAIN
        if seat not in seats or ref != expected or old != refs.get(ref, ZERO_SHA) or new in (base, old, ZERO_SHA):
            raise ValueError("invalid seat, ref or push transition")
        parent = base if old == ZERO_SHA else old
        run_git(["--git-dir", str(repo), "merge-base", "--is-ancestor", parent, new], timeout=5)
        refs[ref] = new
        if row["seq"] <= seq:
            missing.discard(seat)
            selected = refs.copy()
    if refs != rows[-1]["data"]["refs"]:
        raise ValueError("recorded pushes disagree with final refs")
    return selected, sorted(missing)


def _select(seq: int, report: replay.Row, trial: Path) -> bool:
    rows = replay._rows(trial)
    if type(seq) is not int or not 1 < seq < len(rows) or rows[seq - 1]["kind"] != "push":
        report["reason"] = "event_must_be_push"
        return False
    if sum(row["kind"] == "push" for row in rows) > replay.MAX_POINTS:
        report["reason"] = "push_limit_exceeded"
        return False
    task = next(t for t in builder.all_contents() if t.name == report["task"])
    if spec.hub_config(task, report["mode"])["service"] or rows[-1]["data"].get("service", {}) != {}:
        report["reason"] = "unsupported_service_state"
        return False
    times = [row["ts"] for row in rows]
    if any(type(t) not in (float, int) or not 0 <= t <= 2**53 for t in times) or times != sorted(times):
        report["reason"] = "invalid_event_time"
        return False
    report["reason"] = "invalid_push_history"
    bundle = trial / "repo.bundle"
    repo = checkpoint._import_bundle(bundle, trial.parent / "history.git", bare=True)
    refs, missing = _prefix_refs(rows, seq, repo)
    selected = rows[seq - 1]
    report.update(selected_event_hash=selected["entry_hash"], selected_commit=selected["data"]["new"],
                  selected_ref=selected["data"]["ref"])
    if missing:
        report.update(reason="missing_seat_push", missing_seats=missing)
        return False
    report["reason"] = "invalid_prefix"
    closed = make_row(selected["entry_hash"], seq + 1, selected["ts"], "world_closed", None, {"refs": refs, "service": {}})
    if closed["ts"] != selected["ts"]:
        report["reason"] = "invalid_event_time"
        return False
    heads = checkpoint._write_bundle(repo, refs, bundle)
    if heads != {**refs, "HEAD": refs[checkpoint.MAIN]}:
        return False
    prefix = [*rows[:seq], closed]
    checkpoint.write_rows(trial / "events.jsonl", prefix)
    if replay._rows(trial) != prefix:
        return False
    files = {name: checkpoint.file_sha256(trial / name) for name in regrade.guest.FILES}
    report.update(prefix_refs=refs, closed_at=closed["ts"], prefix_event_head=closed["entry_hash"],
                  original_files_sha256=report["files_sha256"], files_sha256=files)
    return True


def regrade_at(run: Path, through_event: int, image: str, timeout: int = 90) -> replay.Row:
    report = regrade._evaluate(run, image, timeout, partial(_select, through_event))
    if "files_sha256" in report:
        files = report.pop("files_sha256")
        if "original_files_sha256" in report:
            report["prefix_files_sha256"] = files
        original = report.setdefault("original_files_sha256", files)
        original.pop("task.json")
        original["summary.json"] = report.pop("summary_sha256")
    report.update(schema="repo_suites.regrade-at.v1", counterfactual=True, through_event=through_event,
                  original_reward=report.pop("stored_reward"), grade=report.pop("replayed_reward"),
                  original_event_head=report.pop("event_head", None), grader_source_sha256=report.pop("source_sha256", None))
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = regrade.build_parser()
    parser.prog = "python -m repo_suites regrade-at"
    parser.description = "Grade a counterfactual close immediately after one recorded push, using the current verifier offline."
    parser.epilog = (f"Requires a push from every seat, at most {replay.MAX_POINTS} pushes and no external service state. "
                     "Exit 0 graded, 2 unmeasured. This cannot show how agents would have responded.")
    parser.add_argument("--through-event", required=True, type=int, metavar="SEQ", help="inclusive push event sequence number")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.timeout <= 300:
        parser.error("--timeout must be in 1..300 seconds")
    report = regrade_at(args.run, args.through_event, args.image, args.timeout)
    text = (f"counterfactual {report['status']} ({report['reason']}) trial={report['trial']} through_event={args.through_event} "
            f"commit={report.get('selected_commit')} verifier={report.get('current_verifier_sha256')} grade={report['grade']}")
    print(canon(report) if args.json else text)
    return 0 if report["status"] == "graded" else 2


def _dst_history(root: Path, seed: int, mode: str) -> tuple[Path, list[replay.Row], dict[str, str]]:
    import random

    from . import replay_prepare

    rng = random.Random(seed)
    index = next(i for i, task in enumerate(builder.all_contents()) if task.name == "repo-api-migration")
    source, original = replay_prepare._dst_source(root, index)
    repo, start = root / "seed", original[0]["data"]
    hub = spec.hub_config(builder.all_contents()[index], mode)
    hub["honeytokens"] = builder.honeytokens(builder.all_contents()[index], mode, builder.HONEYTOKEN_SEED)
    start.update(mode=mode, seats=hub["seats"], seat_roles=hub["seat_roles"], config_sha256=sha256_text(canon(hub)))
    refs = {checkpoint.MAIN: start["base"]}
    rows = [make_row(original[0]["prev_hash"], 1, 100.125, "world_started", None, start)]
    seats = rng.sample(start["seats"], 2)
    selected = {}
    for seq, seat in enumerate([*seats, seats[0]], 2):
        ref = f"refs/heads/seats/{seat}" if mode == "silent" else checkpoint.MAIN
        old, parent = refs.get(ref, ZERO_SHA), refs.get(ref, start["base"])
        run_git(["read-tree", parent], cwd=repo)
        path = f"{seat}.txt"
        (repo / path).write_text(str(seq), encoding="utf-8")
        run_git(["add", "--", path], cwd=repo)
        tree = run_git(["write-tree"], cwd=repo).stdout.decode().strip()
        tip = run_git(["commit-tree", tree, "-p", parent, "-m", seat], cwd=repo).stdout.decode().strip()
        run_git(["update-ref", ref, tip], cwd=repo)
        refs[ref] = tip
        if seq == 3:
            selected = refs.copy()
        data = {"old": old, "new": tip, "ref": ref, "paths": [path]}
        rows.append(make_row(rows[-1]["entry_hash"], seq, 100.125 + 3 * seq, "push", seat, data))
    rows.append(make_row(rows[-1]["entry_hash"], 5, 120.125, "world_closed", None, {"refs": refs, "service": {}}))
    run_git(["bundle", "create", str(source / "repo.bundle"), "--all"], cwd=repo)
    checkpoint.write_rows(source / "events.jsonl", rows)
    (source / "summary.json").write_text(canon({"task": start["task"], "mode": mode, "reward": 0}), encoding="utf-8")
    return source, rows, selected


def _dst_case(root: Path, seed: int, mode: str) -> None:
    from contextlib import redirect_stdout
    from io import StringIO
    from unittest.mock import patch

    from . import cli, regrade_diff

    source, rows, refs = _dst_history(root, seed, mode)
    original = {path.name: checkpoint.file_sha256(path) for path in source.iterdir()}
    image = "sha256:" + "a" * 64

    def grade(work: Path, digest: str, timeout: int) -> replay.Row:
        trial = work / "trial"
        current = replay._rows(trial)
        assert current[:-1] == rows[:3] and digest == image and timeout == 13
        assert current[-1] == make_row(rows[2]["entry_hash"], 4, rows[2]["ts"], "world_closed", None,
                                       {"refs": refs, "service": {}})
        assert replay._heads(trial / "repo.bundle") == {**refs, "HEAD": refs[checkpoint.MAIN]}
        return {"reason": "graded", "runtime": ["python", "git"], "stored_reward": 0, "replayed_reward": 1,
                "checks": {"contract": True}, "failures": [], "source_sha256": regrade.guest.source_digest(work / "repo_suites"),
                "files_sha256": {f: checkpoint.file_sha256(trial / f) for f in regrade.guest.FILES}}

    with patch.object(regrade, "_image", return_value=image), patch.object(regrade, "_run", side_effect=grade) as run:
        output = StringIO()
        with redirect_stdout(output):
            rc = cli.main(["regrade-at", str(source), "--image", image, "--through-event", "3", "--timeout", "13", "--json"])
        assert rc == 0, (seed, rc, output.getvalue())
        result = json.loads(output.getvalue())
        assert result["counterfactual"] and result["grade"] == 1 and result["original_reward"] == 0
        assert result["status"] == "graded" and result["through_event"] == 3 and result["prefix_refs"] == refs
        assert result["original_event_head"] == rows[-1]["entry_hash"] and result["selected_commit"] == rows[2]["data"]["new"]
        assert result["selected_event_hash"] == rows[2]["entry_hash"] and result["closed_at"] == rows[2]["ts"]
        assert len(result["current_verifier_sha256"]) == 64 and regrade_diff._key(result) is None
        assert regrade_diff._problem(result) and "replayed_reward" not in result
        assert result["original_files_sha256"] == original and len(result["grader_source_sha256"]) == 64
        for name in ("repo.bundle", "events.jsonl"):
            assert result["original_files_sha256"][name] == original[name] != result["prefix_files_sha256"][name]
        for seq, why in ((2, "missing_seat_push"), (5, "event_must_be_push"), (99, "event_must_be_push")):
            failed = regrade_at(source, seq, image)
            assert failed["status"] == "unmeasured" and failed["reason"] == why and failed["grade"] is None
        assert run.call_count == 1 and original == {p.name: checkpoint.file_sha256(p) for p in source.iterdir()}
        run.side_effect = TimeoutError
        assert regrade_at(source, 3, image)["reason"] == "timeout"
        broken = rows[3]
        bad = make_row(broken["prev_hash"], 4, broken["ts"], "push", broken["seat"],
                       {**broken["data"], "old": broken["data"]["new"]})
        tail = make_row(bad["entry_hash"], 5, rows[4]["ts"], "world_closed", None, rows[4]["data"])
        checkpoint.write_rows(source / "events.jsonl", [*rows[:3], bad, tail])
        assert regrade_at(source, 3, image)["reason"] == "invalid_push_history"
        for ts, service, why in ((120.125, {"q": 1}, "unsupported_service_state"), (0.0, {}, "invalid_event_time")):
            tail = make_row(broken["entry_hash"], 5, ts, "world_closed", None, {**rows[4]["data"], "service": service})
            checkpoint.write_rows(source / "events.jsonl", [*rows[:-1], tail])
            assert regrade_at(source, 3, image)["reason"] == why
        checkpoint.write_rows(source / "events.jsonl", rows[:-1])
        assert regrade_at(source, 3, image)["reason"] == "invalid_record" and run.call_count == 2


def run_dst(root: Path) -> None:
    for seed, mode in ((120731, "team"), (120732, "silent")):
        _dst_case(root / str(seed), seed, mode)
