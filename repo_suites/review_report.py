from __future__ import annotations

import argparse
import random
import re
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import (
    _regrade_html,
    _review_html,
    regrade_batch,
    regrade_diff,
    replay,
    review_duplicates,
    review_impact,
    spec,
)
from .rt_common import canon, sha256_text

Row = dict[str, Any]
OUTCOMES = tuple(review_impact.TRANSITIONS.values())
PARITY = {(0, 0): "recorded_0_replayed_0", (0, 1): "recorded_0_replayed_1",
          (1, 0): "recorded_1_replayed_0", (1, 1): "recorded_1_replayed_1"}
PARITY_DIRECTIONS = tuple(PARITY.values())


def _details(row: Row, prefix: str, score: int) -> tuple[Row, list[str]]:
    check, failure = prefix + "_checks", prefix + "_failures"
    evidence = {"checks": row.get(check), "failures": row.get(failure),
                "error": row.get("error"), "error_type": row.get("error_type")}
    if why := regrade_diff.grade_problem(evidence, score):
        raise ValueError(f"invalid {prefix} grade ({why})")
    return row[check], sorted(row[failure])


def _case(row: Row) -> Row:
    earlier, later = replay._reward_value(row.get("before")), replay._reward_value(row.get("final"))
    if earlier is None or later is None:
        raise ValueError("expected two binary grades")
    before, final = int(earlier), int(later)
    if row.get("transition") != review_impact.TRANSITIONS[before, final] or row.get("reason") != "paired":
        raise ValueError("inconsistent transition")
    mode, task = row.get("orchestration_mode"), row.get("task")
    if not isinstance(mode, str) or mode not in review_impact.REVIEWERS or not isinstance(task, str) or not spec.TASK_RE.fullmatch(task):
        raise ValueError("invalid task or workflow")
    seq, pushes, kind = row.get("through_event"), row.get("later_pushes"), row.get("event_kind")
    if (type(seq) is not int or not 1 < seq <= replay.MAX_EVENTS or type(pushes) is not int
            or not 0 <= pushes <= replay.MAX_EVENTS or not isinstance(kind, str) or not re.fullmatch("[a-z_0-9]{1,64}", kind)):
        raise ValueError("invalid review boundary")
    if row.get("boundary") != "inferred_session_start" or type(row.get("same_refs")) is not bool:
        raise ValueError("expected an inferred review boundary and reference comparison")
    files = row.get("original_files_sha256")
    if not isinstance(files, dict) or not all(regrade_diff._digest(files.get(f)) for f in ("summary.json", "events.jsonl", "repo.bundle", "reward.json")):
        raise ValueError("invalid evidence fingerprints")
    for key in ("selected_event_hash", "verifier_sha256", "grader_source_sha256"):
        if not regrade_diff._digest(row.get(key)):
            raise ValueError("invalid event or grader fingerprint")
    left, first = _details(row, "before", before)
    right, last = _details(row, "final", final)
    change = row.get("delta", final - before)
    if type(change) not in (int, float) or change != final - before:
        raise ValueError("inconsistent grade change")
    previous = row.get("historical_verifier_sha256")
    if previous is not None and not regrade_diff._digest(previous):
        raise ValueError("invalid recorded verifier fingerprint")
    recorded = replay._reward_value(row["original_reward"]) if "original_reward" in row else None
    if "original_reward" in row and recorded is None:
        raise ValueError("invalid original reward")
    original = None if recorded is None else int(recorded)
    assert original is None or original in (0, 1)
    parity = "unavailable" if original is None else PARITY[original, final]
    return {"index": row["batch"]["index"], "task": task, "mode": mode, "before": before, "final": final,
            "original_reward": original, "historical_parity": parity, "historical_verifier": previous,
            "seq": seq, "kind": kind, "later": pushes, "same": row["same_refs"], "transition": row["transition"],
            "left": left, "right": right, "first": first, "last": last, "changed": left != right or first != last,
            "key": files["summary.json"], "event": row["selected_event_hash"], "verifier": row["verifier_sha256"]}


def _runtime(row: Row) -> str:
    image, runtime = row.get("image"), row.get("runtime")
    if not isinstance(image, str) or not re.fullmatch("sha256:[a-f0-9]{64}", image):
        raise ValueError("invalid image digest")
    if not isinstance(runtime, list) or len(runtime) != 2 or not all(isinstance(v, str) and 1 <= len(v) <= 256 for v in runtime):
        raise ValueError("invalid runtime")
    left, right = row.get("prefix_refs"), row.get("final_refs")
    for refs in (left, right):
        if not isinstance(refs, dict) or not 1 <= len(refs) <= 64:
            raise ValueError("invalid Git references")
        if not all(isinstance(v, str) and re.fullmatch("[a-f0-9]{40}", v) for v in refs.values()):
            raise ValueError("invalid commit ID")
    if row["same_refs"] != (left == right) or (row["later_pushes"] == 0 and left != right):
        raise ValueError("inconsistent Git references")
    return canon([row["grader_source_sha256"], image, runtime])


def _historical_parity(cases: Sequence[Row]) -> Row:
    counts = Counter(case["historical_parity"] for case in cases)
    unavailable, available = counts["unavailable"], len(cases) - counts["unavailable"]
    matched = counts[PARITY[0, 0]] + counts[PARITY[1, 1]]
    mismatched = counts[PARITY[0, 1]] + counts[PARITY[1, 0]]
    assert available == matched + mismatched and available + unavailable == len(cases)
    return {"available": available, "unavailable": unavailable, "matched": matched, "mismatched": mismatched,
            "directions": {key: counts[key] for key in PARITY_DIRECTIONS}}


def _parity_text(parity: Row) -> str:
    if not parity["available"]:
        return f"historical_parity available=0 unavailable={parity['unavailable']}"
    directions = " ".join(f"{key}={parity['directions'][key]}" for key in PARITY_DIRECTIONS)
    return (f"historical_parity available={parity['available']} unavailable={parity['unavailable']} "
            f"matched={parity['matched']} mismatched={parity['mismatched']} {directions}")


def _outcomes(cases: Sequence[Row]) -> tuple[dict[str, int], int]:
    counts = Counter(case["transition"] for case in cases)
    hidden = sum(case["changed"] and case["before"] == case["final"] for case in cases)
    assert counts.total() == len(cases) and 0 <= hidden <= counts["still_failed"] + counts["still_passed"]
    return {key: counts[key] for key in OUTCOMES}, hidden


def _workflows(cases: Sequence[Row]) -> list[Row]:
    assert len(cases) <= regrade_batch.MAX_RUNS
    groups: dict[str, list[Row]] = {}
    for case in cases:
        mode = case["mode"]
        assert mode in review_impact.REVIEWERS
        groups.setdefault(mode, []).append(case)
    rows: list[Row] = []
    for mode in sorted(groups):
        group = groups[mode]
        outcomes, hidden = _outcomes(group)
        parity = _historical_parity(group)
        rows.append({"workflow": mode, "compared": len(group), "outcomes": outcomes,
                     "historical_parity": parity, "same_score_changed_checks_or_failures": hidden})
    assert sum(item["compared"] for item in rows) == len(cases)
    assert all(sum(item["outcomes"].values()) == item["compared"] for item in rows)
    return rows


def _workflow_text(workflows: Sequence[Row]) -> str:
    if len(workflows) <= 1:
        return ""
    has_parity = any(item["historical_parity"]["available"] for item in workflows)
    lines: list[str] = []
    for item in workflows:
        counts = item["outcomes"]
        parity = item["historical_parity"]
        line = (f"workflow={item['workflow']} compared={item['compared']} improved={counts['improved']} "
                f"regressed={counts['regressed']} still_passed={counts['still_passed']} still_failed={counts['still_failed']} "
                f"same_score_different_evidence={item['same_score_changed_checks_or_failures']}")
        if has_parity:
            line += (f" parity_matched={parity['matched']} parity_mismatched={parity['mismatched']} "
                     f"parity_unavailable={parity['unavailable']}")
        lines.append(line)
    return "\n".join(lines)


def summarize(source: Path) -> tuple[Row, list[Row]]:
    raw = list(regrade_diff._read(regrade_batch._path(source)))
    if not 1 <= len(raw) <= regrade_batch.MAX_RUNS or regrade_diff._coverage(raw, "review")["status"] != "complete":
        raise ValueError("expected a complete review-impact --runs batch")
    cases: list[Row] = []
    reasons: Counter[str] = Counter()
    builds: set[str] = set()
    verifiers: dict[tuple[str, str], str] = {}
    entries: list[tuple[int, review_duplicates.Pair, Row | None]] = []
    for row in raw:
        if row.get("schema") != "repo_suites.review-impact.v1" or row.get("counterfactual") is not True:
            raise ValueError("expected review-impact receipts")
        pair = review_duplicates.evidence(row)
        if row.get("status") == "compared":
            cases.append(_case(row))
            build = _runtime(row)
            builds.add(build)
            assert pair is not None
            entries.append((cases[-1]["index"], pair, review_duplicates.signature(cases[-1], build)))
            group = row["task"], row["orchestration_mode"]
            if verifiers.setdefault(group, row["verifier_sha256"]) != row["verifier_sha256"]:
                raise ValueError("inconsistent verifier for one task and workflow")
        elif row.get("status") == "unmeasured":
            reason = row.get("reason")
            if not isinstance(reason, str) or not re.fullmatch("[a-z_0-9]{1,128}", reason):
                raise ValueError("invalid exclusion reason")
            if row.get("before", 0) is not None or row.get("final", 0) is not None or row.get("original_reward") is not None:
                raise ValueError("unmeasured receipt with a score")
            reasons[reason] += 1
            if pair is not None:
                entries.append((row["batch"]["index"], pair, None))
        else:
            raise ValueError("invalid review status")
    if len(builds) > 1:
        raise ValueError("batch combines different grader builds or runtimes")
    outcomes, hidden = _outcomes(cases)
    parity = _historical_parity(cases)
    workflows = _workflows(cases)
    report: Row = {"schema": "repo_suites.review-report.v1", "directories": len(raw), "compared": len(cases),
                    "unmeasured": reasons.total(), "reasons": dict(reasons), "later_push": sum(r["later"] > 0 for r in cases),
                    "outcomes": outcomes, "same_score_changed_checks_or_failures": hidden,
                    "distinct_summaries": len({r["key"] for r in cases}), "historical_parity": parity,
                    "workflows": workflows,
                    "duplicate_evidence": review_duplicates.breakdown(entries, OUTCOMES, len(raw) - len(entries))}
    assert len(raw) == sum(outcomes.values()) + reasons.total()
    assert parity["available"] + parity["unavailable"] == len(cases)
    assert all(sum(item["outcomes"][key] for item in workflows) == outcomes[key] for key in OUTCOMES)
    assert sum(item["same_score_changed_checks_or_failures"] for item in workflows) == hidden
    assert all(sum(item["historical_parity"][key] for item in workflows) == parity[key]
               for key in ("available", "unavailable", "matched", "mismatched"))
    assert all(sum(item["historical_parity"]["directions"][key] for item in workflows) == parity["directions"][key]
               for key in PARITY_DIRECTIONS)
    assert report["duplicate_evidence"]["unique_compared"] <= len(cases)
    return report, cases


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites review-report",
                                     description="Inspect a complete review-impact --runs batch offline, without Docker.")
    parser.add_argument("receipts", type=Path, help="review-impact JSONL file")
    parser.add_argument("--html", type=Path, help="new standalone HTML file")
    parser.add_argument("--json", action="store_true", help="print aggregate counts as JSON")
    args = parser.parse_args(argv)
    report, cases = summarize(args.receipts)
    if args.html is not None:
        _regrade_html.write_new(regrade_batch._path(args.html), _review_html.render(report, cases))
    counts = report["outcomes"]
    lines = [
        f"compared={len(cases)} unmeasured={report['unmeasured']} improved={counts['improved']} "
        f"regressed={counts['regressed']} same_score_different_evidence={report['same_score_changed_checks_or_failures']}",
        _parity_text(report["historical_parity"]),
    ]
    for extra in (_workflow_text(report["workflows"]), review_duplicates.text(report["duplicate_evidence"])):
        if extra:
            lines.append(extra)
    print(canon(report) if args.json else "\n".join(lines))
    return 0


def _dst_trial(index: int, seed: int, batch: str) -> Row:
    token = sha256_text(f"{seed}/{index}")
    item: Row = {"schema": "repo_suites.review-impact.v1", "trial": f"private-directory-{index}", "counterfactual": True,
                 "batch": {"id": batch, "index": index, "size": 6}}
    if index == 6:
        return dict(item, status="unmeasured", reason="incomplete_review", before=None, final=None)
    pair = ((0, 0), (1, 0), (0, 1), (1, 1), (0, 0))[index-1]
    old, new = pair
    checks = {"ledger": bool(new), "unit": index != 1}
    files = {f: token for f in ("summary.json", "events.jsonl", "repo.bundle", "reward.json")}
    return dict(item, before=old, final=new, status="compared", reason="paired", task="ledger-write-skew",
                transition=review_impact.TRANSITIONS[pair], boundary="inferred_session_start", event_kind="task_done",
                orchestration_mode="team-falsify", through_event=15, later_pushes=1, same_refs=False,
                prefix_refs={"refs/heads/main": token[:40]}, final_refs={"refs/heads/main": batch[:40]},
                original_files_sha256=files, selected_event_hash=token, verifier_sha256=batch, grader_source_sha256=batch,
                image="sha256:" + batch, runtime=["3.12.8", "git version 2"], before_checks={"ledger": bool(old), "unit": True},
                final_checks=checks, before_failures=[] if old else ["ledger_missing"],
                final_failures=["unit_failed", "ledger_missing"] if index == 1 else ([] if new else ["ledger_missing"]))


def _dst_bad(source: Path, rows: list[Row]) -> None:
    source.write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")
    try:
        summarize(source)
    except ValueError:
        return
    raise AssertionError("inconsistent review batch accepted")


def _dst_duplicates(source: Path, seed: int, identity: str, rng: random.Random) -> None:
    rows = [_dst_trial(i, seed, identity) for i in range(1, 7)]
    relabeled = {**rows[1]["original_files_sha256"], "summary.json": sha256_text(f"relabeled-{seed}")}
    twin = dict(rows[1], original_files_sha256=relabeled)
    split = dict(rows[2], final=0, transition="still_failed", final_checks={"ledger": False, "unit": True},
                 final_failures=["ledger_missing"])
    other = dict(_dst_trial(5, seed + 1, identity), prefix_refs=rows[4]["prefix_refs"])
    lost = dict(rows[5], original_files_sha256=rows[3]["original_files_sha256"])
    batch = [{**row, "batch": {"id": identity, "index": n, "size": 10}}
             for n, row in enumerate([*rows, twin, split, other, lost], 1)]
    rng.shuffle(batch)
    source.write_text("".join(canon(row) + "\n" for row in batch), encoding="utf-8")
    stats, cases = summarize(source)
    assert stats["directories"] == 10 and stats["compared"] == 8 and stats["reasons"] == {"incomplete_review": 2}
    assert stats["outcomes"] == {"still_failed": 4, "still_passed": 1, "regressed": 2, "improved": 1}
    assert stats["distinct_summaries"] == 7 and stats["same_score_changed_checks_or_failures"] == 1
    dup = stats["duplicate_evidence"]
    assert dup["repeated"] == [{"positions": [2, 7], "compared": 2, "conflicts": []},
                               {"positions": [3, 8], "compared": 2, "conflicts": ["outcome", "checks"]},
                               {"positions": [4, 10], "compared": 1, "conflicts": ["measurement"]}]
    assert dup["unique_outcomes"] == {"still_failed": 3, "still_passed": 0, "regressed": 1, "improved": 0}
    assert dup["unique_compared"] == 6 and dup["conflicting"] == 2 and dup["extra_copies"] == 3
    assert dup["unmeasured_without_fingerprint"] == 1
    assert "2,7(same_grade_evidence) 3,8(outcome+checks) 4,10(measurement)" in review_duplicates.text(dup)
    body = _review_html.render(stats, cases)
    assert '"positions":[3,8]' in body and "private-directory-" not in body


def _dst_history_copies(source: Path, seed: int, identity: str, rng: random.Random) -> None:
    base = _dst_trial(2, seed, identity)
    original = rng.randrange(2)
    left = dict(base, original_reward=original, historical_verifier_sha256=sha256_text(f"history-{seed}"))
    other = dict(left, original_reward=1 - original)
    changed = dict(left, historical_verifier_sha256=sha256_text(f"history-{seed}-changed"))
    absent = {k: v for k, v in left.items() if k != "original_reward"}
    same = dict(left, original_reward=float(original))
    for twin, differs in ((other, True), (changed, True), (absent, True), (same, False), (dict(left), False)):
        for order in ((left, twin), (twin, left)):
            rows = [dict(row, batch={"id": identity, "index": n, "size": 2}) for n, row in enumerate(order, 1)]
            rng.shuffle(rows)
            source.write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")
            stats, cases = summarize(source)
            dup = stats["duplicate_evidence"]
            conflicts = ["history"] if differs else []
            assert dup["repeated"] == [{"positions": [1, 2], "compared": 2, "conflicts": conflicts}]
            assert dup["conflicting"] == int(differs) and sum(dup["unique_outcomes"].values()) == int(not differs)
            assert len(cases) == stats["compared"] == sum(stats["outcomes"].values()) == 2
            assert ("1,2(history)" in review_duplicates.text(dup)) is differs


def _dst_parity(source: Path, old_source: Path, rows: list[Row], seed: int, rng: random.Random) -> None:
    from contextlib import redirect_stdout
    from io import StringIO

    def capture(argv: list[str]) -> str:
        stream = StringIO()
        with redirect_stdout(stream):
            assert main(argv) == 0
        return stream.getvalue().strip()

    head = "compared=5 unmeasured=1 improved=1 regressed=1 same_score_different_evidence=1"
    assert capture([str(old_source)]).splitlines() == [head, "historical_parity available=0 unavailable=5"]
    expected: list[int | None] = [1, 0, 1, 0, None] if seed % 2 else [0, 1, 0, 1, None]
    mixed = [dict(row, original_reward=val) if val is not None else dict(row)
             for row, val in zip(rows[:5], expected, strict=True)] + [dict(rows[5])]
    source.write_text("".join(canon(row) + "\n" for row in rng.sample(mixed, len(mixed))), encoding="utf-8")
    stats, cases = summarize(source)
    assert stats["outcomes"] == {"still_failed": 2, "still_passed": 1, "regressed": 1, "improved": 1}
    assert stats["historical_parity"] == {"available": 4, "unavailable": 1, "matched": 2, "mismatched": 2, "directions": dict.fromkeys(PARITY_DIRECTIONS, 1)}
    by_idx = {case["index"]: case for case in cases}
    for idx, orig in enumerate(expected, 1):
        case = by_idx[idx]
        assert case["original_reward"] == orig and case["historical_parity"] == ("unavailable" if orig is None else PARITY[orig, case["final"]])
    assert capture([str(source)]).splitlines() == [head, (
        "historical_parity available=4 unavailable=1 matched=2 mismatched=2 "
        "recorded_0_replayed_0=1 recorded_0_replayed_1=1 recorded_1_replayed_0=1 recorded_1_replayed_1=1")]
    assert capture([str(source), "--json"]) == canon(stats)
    extra = seed % 2
    full = [*mixed[:4], dict(rows[4], original_reward=extra), dict(rows[5])]
    source.write_text("".join(canon(row) + "\n" for row in full), encoding="utf-8")
    full_stats, full_cases = summarize(source)
    dirs = {key: 1 + int(key == PARITY[extra, 0]) for key in PARITY_DIRECTIONS}
    assert full_stats["historical_parity"] == {"available": 5, "unavailable": 0, "matched": 3 - extra, "mismatched": 2 + extra, "directions": dirs}
    body = _review_html.render(full_stats, full_cases)
    assert "private-directory-" not in body and "Recorded grade differs" in body
    _dst_bad(source, [{**rows[0], "historical_verifier_sha256": "wrong"}, *rows[1:]])
    assert _case(dict(rows[0], historical_verifier_sha256="e" * 64))["historical_verifier"] == "e" * 64
    for value in rng.sample([None, True, False, 0.5, 2, -1, "1"], 7):
        _dst_bad(source, [{**rows[0], "original_reward": value}, *rows[1:]])
    _dst_bad(source, [*rows[:-1], {**rows[-1], "original_reward": 0}])


def _dst_workflows(source: Path, rows: list[Row], seed: int, rng: random.Random) -> None:
    from contextlib import redirect_stdout
    from io import StringIO

    def capture(argv: list[str]) -> str:
        stream = StringIO()
        with redirect_stdout(stream):
            assert main(argv) == 0
        return stream.getvalue().strip()

    modes = ("team-falsify", "team-falsify", "falsify-loop", "falsify-loop", "review-loop")
    plain = [dict(row, orchestration_mode=mode) for row, mode in zip(rows[:5], modes, strict=True)] + [dict(rows[5])]
    source.write_text("".join(canon(row) + "\n" for row in rng.sample(plain, len(plain))), encoding="utf-8")
    stats, _ = summarize(source)
    zeros = dict.fromkeys(PARITY_DIRECTIONS, 0)
    expected: list[Row] = [
        {"workflow": "falsify-loop", "compared": 2, "outcomes": {"still_failed": 0, "improved": 1, "regressed": 0, "still_passed": 1},
         "historical_parity": {"available": 0, "unavailable": 2, "matched": 0, "mismatched": 0, "directions": zeros},
         "same_score_changed_checks_or_failures": 0},
        {"workflow": "review-loop", "compared": 1, "outcomes": {"still_failed": 1, "improved": 0, "regressed": 0, "still_passed": 0},
         "historical_parity": {"available": 0, "unavailable": 1, "matched": 0, "mismatched": 0, "directions": zeros},
         "same_score_changed_checks_or_failures": 0},
        {"workflow": "team-falsify", "compared": 2, "outcomes": {"still_failed": 1, "improved": 0, "regressed": 1, "still_passed": 0},
         "historical_parity": {"available": 0, "unavailable": 2, "matched": 0, "mismatched": 0, "directions": zeros},
         "same_score_changed_checks_or_failures": 1},
    ]
    assert stats["workflows"] == expected
    head = "compared=5 unmeasured=1 improved=1 regressed=1 same_score_different_evidence=1"
    wf_lines = [
        "workflow=falsify-loop compared=2 improved=1 regressed=0 still_passed=1 still_failed=0 same_score_different_evidence=0",
        "workflow=review-loop compared=1 improved=0 regressed=0 still_passed=0 still_failed=1 same_score_different_evidence=0",
        "workflow=team-falsify compared=2 improved=0 regressed=1 still_passed=0 still_failed=1 same_score_different_evidence=1",
    ]
    assert capture([str(source)]).splitlines() == [head, "historical_parity available=0 unavailable=5", *wf_lines]
    flip = seed % 2
    rewards: tuple[int | None, ...] = (flip, 1 - flip, flip, None, None)
    scored = [dict(row, original_reward=val) if val is not None else dict(row)
              for row, val in zip(plain[:5], rewards, strict=True)] + [dict(plain[5])]
    source.write_text("".join(canon(row) + "\n" for row in rng.sample(scored, len(scored))), encoding="utf-8")
    p_stats, p_cases = summarize(source)
    p_expected = [
        {**expected[0], "historical_parity": {"available": 1, "unavailable": 1, "matched": flip, "mismatched": 1 - flip,
         "directions": {"recorded_0_replayed_0": 0, "recorded_0_replayed_1": 1 - flip, "recorded_1_replayed_0": 0, "recorded_1_replayed_1": flip}}},
        expected[1],
        {**expected[2], "historical_parity": {"available": 2, "unavailable": 0, "matched": 1, "mismatched": 1,
         "directions": {"recorded_0_replayed_0": 1, "recorded_0_replayed_1": 0, "recorded_1_replayed_0": 1, "recorded_1_replayed_1": 0}}},
    ]
    assert p_stats["workflows"] == p_expected
    assert capture([str(source)]).splitlines() == [
        head,
        f"historical_parity available=3 unavailable=2 matched={1 + flip} mismatched={2 - flip} "
        f"recorded_0_replayed_0=1 recorded_0_replayed_1={1 - flip} recorded_1_replayed_0=1 recorded_1_replayed_1={flip}",
        f"{wf_lines[0]} parity_matched={flip} parity_mismatched={1 - flip} parity_unavailable=1",
        f"{wf_lines[1]} parity_matched=0 parity_mismatched=0 parity_unavailable=1",
        f"{wf_lines[2]} parity_matched=1 parity_mismatched=1 parity_unavailable=0",
    ]
    assert capture([str(source), "--json"]) == canon(p_stats)
    body = _review_html.render(p_stats, p_cases)
    assert '"workflows":[{' in body and '"workflow":"falsify-loop"' in body and "private-directory-" not in body


def _dst_run(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    root.mkdir(parents=True)
    source, output = root / "input.jsonl", root / "readout.html"
    identity = sha256_text(f"review-{seed}")
    rows = [_dst_trial(i, seed, identity) for i in range(1, 7)]
    original = "".join(canon(row) + "\n" for row in rows)
    source.write_text(original, encoding="utf-8")
    stats, cases = summarize(source)
    assert stats["directories"] == 6 and stats["compared"] == 5 and stats["unmeasured"] == 1
    assert stats["outcomes"] == {"still_failed": 2, "still_passed": 1, "regressed": 1, "improved": 1}
    assert stats["same_score_changed_checks_or_failures"] == 1 and stats["later_push"] == 5
    assert stats["reasons"] == {"incomplete_review": 1}
    assert stats["historical_parity"] == {"available": 0, "unavailable": 5, "matched": 0, "mismatched": 0, "directions": dict.fromkeys(PARITY_DIRECTIONS, 0)}
    assert stats["workflows"] == [{"workflow": "team-falsify", "compared": 5, "outcomes": stats["outcomes"],
                                   "historical_parity": stats["historical_parity"], "same_score_changed_checks_or_failures": 1}]
    assert len(cases) == 5 and cases[0]["changed"] and not cases[4]["changed"]
    unique = stats["duplicate_evidence"]
    assert unique["repeated"] == [] and unique["unique_outcomes"] == stats["outcomes"] and unique["conflicting"] == 0
    assert unique["unique_compared"] == 5 and unique["unmeasured_without_fingerprint"] == 1
    assert review_duplicates.text(unique) == ""
    _dst_duplicates(root / "copies.jsonl", seed, identity, random.Random(seed + 1))
    _dst_history_copies(root / "histories.jsonl", seed, identity, random.Random(seed + 4))
    _dst_parity(root / "parity.jsonl", source, rows, seed, random.Random(seed + 2))
    _dst_workflows(root / "workflows.jsonl", rows, seed, random.Random(seed + 3))
    cases[0]["first"] = ["</script><title>test</title>"]
    body = _review_html.render(stats, cases)
    assert "private-directory-" not in body and "</script><title>" not in body and "Content-Security-Policy" in body
    _regrade_html.write_new(output, body)
    try:
        _regrade_html.write_new(output, "unexpected")
    except FileExistsError:
        assert output.read_text(encoding="utf-8") == body and output.stat().st_mode & 0o077 == 0
    else:
        raise AssertionError("report overwritten")
    assert source.read_text(encoding="utf-8") == original
    _dst_bad(source, rows[:-1])
    _dst_bad(source, [rows[1], *rows[1:]])
    _dst_bad(source, [{k: v for k, v in row.items() if k != "batch"} for row in rows])
    variants: list[Row] = [
        {"before": True}, {"final": 0.5}, {"transition": "improved"}, {"before_checks": {"unit": 1}},
        {"before_checks": {"unit": True}, "before_failures": []}, {"final_failures": ["check_timeout"]},
        {"before_failures": ["check_failed:unit"]}, {"before_failures": ["timeout:unit"]},
        {"error": "aborted"}, {"error_type": "TimeoutError"}, {"final_checks": {" ": True}},
        {"delta": True}, {"delta": -1}, {"before_failures": ["wrong "]},
        {"final": None}, {"through_event": False}, {"grader_source_sha256": "0" * 64}, {"runtime": ["2", "git"]},
        {"same_refs": True}, {"verifier_sha256": "c"*64}, {"original_files_sha256": {}}, {"schema": "wrong"}, {"batch": {**rows[0]["batch"], "id": "a"*64}},
    ]
    rng.shuffle(variants)
    for fault in variants:
        _dst_bad(source, [{**rows[0], **fault}, *rows[1:]])
    _dst_bad(source, [*rows[:2], {**rows[2], "final_checks": {}}, *rows[3:]])
    _dst_bad(source, [{**rows[0], "before_checks": {}, "before_failures": []}, *rows[1:]])
    _dst_bad(source, [*rows[:-1], {**rows[-1], "final": 0}])
    source.write_text(canon({**rows[-1], "batch": {"size": 1, "index": 1, "id": identity}}), encoding="utf-8")
    empty, none = summarize(source)
    assert not none and empty["unmeasured"] == 1 and empty["compared"] == 0 and empty["workflows"] == []
    assert empty["historical_parity"] == {"available": 0, "unavailable": 0, "matched": 0, "mismatched": 0, "directions": dict.fromkeys(PARITY_DIRECTIONS, 0)}


def run_dst(root: Path) -> None:
    for seed in (132423, 132424):
        _dst_run(root / str(seed), seed)
