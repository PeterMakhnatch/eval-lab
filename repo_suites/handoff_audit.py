from __future__ import annotations

import argparse
import hashlib
import subprocess
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

from . import (
    harbor_v2,
    regrade_at,
    regrade_batch,
    regrade_diff,
    replay,
    replay_checkpoint,
    replay_prepare,
    review_impact,
    rt_verify,
)
from .rt_common import canon, run_git

MAX_OBJECTS, MAX_ENTRIES, MAX_BYTES = 2048, 32_768, 128 << 20
STATES = ("unchanged", "stale", "restored", "no_later_push", "unresolved")
LIMITATION = "Matching bytes at the same path do not establish compatibility, use by another worker or a correct grade."
Row = replay.Row
History = dict[str, dict[str, str]]


class EvidenceGap(ValueError):
    code: str

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _hash_blobs(repo: Path, objects: list[str]) -> dict[str, str]:
    if len(objects) > MAX_OBJECTS:
        raise EvidenceGap("object_limit")
    if not objects:
        return {}
    request = "".join(f"{oid}\n" for oid in objects).encode("ascii")
    sizes = run_git(["cat-file", "--batch-check=%(objectsize)"], cwd=repo, data=request, timeout=15).stdout
    lengths = [int(size) for size in sizes.splitlines()]
    if len(lengths) != len(objects) or sum(lengths) > MAX_BYTES or max(lengths) > rt_verify.MAX_BLOB_BYTES:
        raise EvidenceGap("blob_size_limit")
    digests = {}
    for oid, size in zip(objects, lengths, strict=True):
        raw = run_git(["cat-file", "blob", oid], cwd=repo, timeout=10).stdout
        if len(raw) != size:
            raise EvidenceGap("blob_size_changed")
        digests[oid] = hashlib.sha256(raw).hexdigest()
    return digests


def _history(repo: Path, pushes: list[Row]) -> History:
    assert len(pushes) <= replay.MAX_POINTS
    trees: History = {}
    entries = 0
    for push in pushes:
        _, old, new = replay_checkpoint._push_fields(push)
        changes = sorted(path for _, path in rt_verify._diff_paths(repo, old, new))
        paths = push["data"].get("paths")
        if not isinstance(paths, list) or sorted(paths) != changes:
            raise EvidenceGap("push_paths_differ_from_git")
        tree = rt_verify._tree_entries(repo, new)
        entries += len(tree)
        if entries > MAX_ENTRIES or not all(name.isprintable() for name in tree):
            raise EvidenceGap("unsupported_tree")
        trees[new] = {name: oid for name, (_, oid) in tree.items()}
    digests = _hash_blobs(repo, sorted({oid for tree in trees.values() for oid in tree.values()}))
    return {tip: {name: digests[oid] for name, oid in tree.items()} for tip, tree in trees.items()}


def _point(push: Row, path: str, digest: str, trees: History) -> Row:
    observed = trees[push["data"]["new"]].get(path)
    return {"event": push["seq"], "seat": push["seat"], "sha256": observed,
            "state": "missing" if observed is None else "match" if observed == digest else "changed"}


def _trace(note: Row, source: Row, path: str, digest: str, pushes: list[Row], trees: History, cutoff: int) -> Row:
    updates = [_point(p, path, digest, trees) for p in pushes if p["seq"] >= source["seq"]]
    for prior, current in zip(updates, updates[1:], strict=False):
        current["content_changed"] = prior["sha256"] != current["sha256"]
    issued = [p for p in updates if p["event"] < note["seq"]]
    assert issued and issued[0]["state"] == "match"
    last_match = max(i for i, p in enumerate(issued) if p["state"] == "match")
    stale = next((p for p in updates[last_match:] if p["state"] != "match"), None)
    restored = next((p for p in updates if stale and p["event"] > stale["event"] and p["state"] == "match"), None)
    state = "unchanged" if updates[-1]["event"] > cutoff else "no_later_push"
    if stale is not None:
        state = "restored" if updates[-1]["state"] == "match" else "stale"
    return {"status": state, "path": path, "source_push": source["seq"], "sha256": digest,
            "at_completion": issued[-1]["state"], "at_close": updates[-1]["state"],
            "at_boundary": next(p["state"] for p in reversed(updates) if p["event"] <= cutoff),
            "first_mismatch": stale, "first_restoration": restored, "observations": updates[1:]}


def _receipt(note: Row, pushes: list[Row], trees: History, boundary: int | None) -> Row:
    data, seat, seq = note["data"], note["seat"], note["seq"]
    cutoff = boundary if boundary is not None else seq
    source = data["from"]
    after = [p for p in pushes if p["seq"] > cutoff]
    record = {"event": seq, "event_hash": note["entry_hash"], "seat": seat, "task_id": data["id"],
              "comparison_start": cutoff, "later_pushes": len(after), "owner_pushed": any(p["seat"] == seat for p in after), "status": "unresolved"}
    if source is None:
        return dict(record, reason="no_source_commit")
    cited = next((p for p in pushes if p["seq"] < seq and p["seat"] == seat and p["data"]["new"] == source), None)
    if cited is None:
        return dict(record, reason="source_not_pushed_by_seat")
    digest = data["result"].get("sha256") if isinstance(data["result"], dict) else None
    if not isinstance(digest, str) or not regrade_diff._digest(digest):
        return dict(record, reason="missing_or_invalid_digest")
    matches = [path for path, value in trees[source].items() if value == digest]
    if len(matches) != 1:
        return dict(record, reason="ambiguous_digest" if matches else "digest_not_found", matching_paths=len(matches))
    return {**record, **_trace(note, cited, matches[0], digest, pushes, trees, cutoff)}


def _scope(run: Path, trial: Path, rows: list[Row], through: int | None, review: bool) -> Row:
    if review:
        summary = replay_prepare._object(trial / "summary.json")
        scope = review_impact._before_review(run, summary, rows)
        through = scope["through_event"]
    elif through is not None:
        scope = {"through_event": through, "boundary": "explicit_event"}
    else:
        return {"through_event": None, "boundary": "each_completion"}
    if type(through) is not int or not 1 <= through < len(rows):
        raise ValueError("invalid event boundary")
    return dict(scope, boundary_hash=rows[through - 1]["entry_hash"])


def _inspect(trial: Path, rows: list[Row], report: Row, *, notices: bool) -> None:
    base, seats = report["base"], rows[0]["data"]["seats"]
    pushes = [row for row in rows if row["kind"] == "push"]
    notes = [row for row in rows if row["kind"] == "task_done"]
    if max(len(pushes), len(notes)) > replay.MAX_POINTS:
        report["reason"] = "too_many_pushes_or_completions"
        return
    report["reason"] = "invalid_push_history"
    repo = replay_checkpoint._import_bundle(trial / "repo.bundle", trial.parent / "history.git", bare=True)
    regrade_at._prefix_refs(rows, len(rows), repo)
    report["reason"] = "invalid_coordination_history"
    replay_checkpoint.replay_state(rows, base, seats)
    for row in rows:
        if row["kind"] == "task_add" and row["seat"] is None:
            continue
        if row["kind"] in ("task_add", "task_claim", "task_done") and row["seat"] not in seats:
            raise ValueError("unknown task participant")
    board = harbor_v2._task_links(rows)
    cutoff = report["through_event"]
    chosen = [n for n in notes if cutoff is None or n["seq"] <= cutoff]
    report["reason"] = "invalid_or_oversized_git_evidence"
    trees = _history(repo, pushes)
    records = [_receipt(n, pushes, trees, cutoff) for n in chosen]
    if notices:
        from . import _handoff_notices

        report["reason"] = "invalid_notice_evidence"
        report["notices"] = _handoff_notices.inspect(rows, trees, records, board)
    unresolved = sum(r["status"] == "unresolved" for r in records)
    status = "audited" if records else "no_completions"
    if unresolved:
        status = "partial" if unresolved < len(records) else "unmeasured"
    trail = [{"event": p["seq"], "event_hash": p["entry_hash"], "seat": p["seat"], "commit": p["data"]["new"]} for p in pushes]
    report.update(status=status, reason="unresolved_receipts" if unresolved else status, pushes=trail, receipts=records,
                  later_pushes=sum(p["seq"] > cutoff for p in pushes) if cutoff is not None else None)


def audit(run: Path, through: int | None = None, *, before_review: bool = False, notices: bool = False) -> Row:
    assert through is None or not before_review
    report: Row = {"trial": run.name if run.name.isprintable() else "[invalid]", "status": "unmeasured",
                   "reason": "invalid_run_evidence", "receipts": []}
    try:
        run = regrade_batch._path(run)
        with TemporaryDirectory(prefix="handoff-audit-") as temp:
            trial = Path(temp) / "run"
            info = replay_prepare.prepare(run, trial)
            rows = replay._rows(trial)
            report.update(task=info["task"], mode=info["mode"], base=info["base"], event_head=info["event_head"],
                          source_sha256=info["source_sha256"], orchestration_mode=info["orchestration_mode"])
            if info["mode"] == "silent":
                report["reason"] = "no_shared_branch"
                return report
            report["reason"] = "invalid_review_boundary" if before_review else "invalid_event_boundary"
            report.update(_scope(run, trial, rows, through, before_review))
            _inspect(trial, rows, report, notices=notices)
    except EvidenceGap as exc:
        report.update(status="unmeasured", reason=exc.code, receipts=[])
    except subprocess.TimeoutExpired:
        report.update(status="unmeasured", reason="git_timeout", receipts=[])
    except (AssertionError, AttributeError, IndexError, KeyError, OSError, OverflowError, RuntimeError, TypeError, ValueError) as exc:
        allowed = {"ambiguous_clock", "ambiguous_session", "missing_session", "invalid_session_header",
                   "unsupported_review", "incomplete_review", "missing_revision_session", "too_many_sessions"}
        if report["reason"] == "invalid_review_boundary" and str(exc) in allowed:
            report["reason"] = str(exc)
        report.update(status="unmeasured", error_type=type(exc).__name__, receipts=[])
    return report


def summarize(trials: list[Row]) -> Row:
    assert 0 < len(trials) <= regrade_batch.MAX_RUNS
    statuses = Counter(t["status"] for t in trials)
    records = [r for t in trials for r in t["receipts"]]
    counts = Counter(r["status"] for r in records)
    after = [r for r in records if r["later_pushes"] and r["status"] != "unresolved"]
    matching = [r for r in after if all(p["state"] == "match" for p in r["observations"] if p["event"] > r["comparison_start"])]
    sources = {(t["event_head"], t["source_sha256"]["repo.bundle"]) for t in trials if "event_head" in t}
    assert counts.total() == len(records) and not counts.keys() - set(STATES)
    assert len(matching) <= len(after) <= len(records)
    return {"schema": "repo_suites.handoff-audit.v1", "directories": len(trials), "runs_by_status": dict(statuses),
            "distinct_event_bundle_pairs": len(sources), "completions": len(records), "by_status": {key: counts[key] for key in STATES},
            "stale_at_completion": sum(r.get("at_completion", "match") != "match" for r in records),
            "compared_after_boundary": len(after), "owner_pushed": sum(r["owner_pushed"] for r in after),
            "all_later_pushes_match": len(matching), "owner_pushed_all_match": sum(r["owner_pushed"] for r in matching),
            "limitation": LIMITATION, "trials": trials}


def _text(report: Row) -> str:
    lines: list[str] = []
    for trial in report["trials"]:
        label = trial.get("task", "unknown")
        header = f"{trial['trial']} ({label}) {trial['status']}"
        if trial.get("through_event") is not None:
            header += f" through #{trial['through_event']}, {trial.get('later_pushes', '?')} later pushes"
        if trial.get("reason") != trial["status"]:
            header += f" {trial['reason']}"
        lines.append(header)
        for record in trial["receipts"]:
            start = f"  #{record['event']} {record['seat']} {record['task_id']}"
            if record["status"] == "unresolved":
                lines.append(f"{start} unresolved ({record['reason']})")
                continue
            label = "already stale at completion" if record["at_completion"] != "match" else "matched at completion"
            lines.append(f"{start} {record['path']} {record['status']} ({label})")
            changes = []
            previous = "match"
            for point in record["observations"]:
                state = "restored" if previous != "match" and point["state"] == "match" else point["state"]
                if not point["content_changed"] and state != "match":
                    state = "still missing" if state == "missing" else "still stale (same bytes)"
                changes.append(f"#{point['event']} {point['seat']} {state}")
                previous = point["state"]
            if changes:
                lines.append("    " + " → ".join(changes))
    counts = " ".join(f"{key}={n}" for key, n in report["by_status"].items())
    lines.append(f"runs={report['directories']} completions={report['completions']} {counts}")
    if report["compared_after_boundary"]:
        lines.append(f"All later pushes matched in {report['all_later_pushes_match']} of {report['compared_after_boundary']} comparable records.")
        if report["owner_pushed"]:
            lines.append(f"The same worker pushed again for {report['owner_pushed']} records. {report['owner_pushed_all_match']} still matched after every later push.")
    else:
        lines.append("No completed handoff has a comparable later push.")
    if "notices" in report:
        from . import _handoff_notices

        lines.extend(_handoff_notices.text(report))
    lines.append(LIMITATION)
    return "\n".join(lines)


def _batch(args: argparse.Namespace) -> Row:
    if args.runs is not None:
        paths = regrade_batch._discover(regrade_batch._path(args.runs), args.max_runs)
    else:
        paths = [regrade_batch._path(p) for p in args.run]
    if len(set(paths)) != len(paths):
        raise ValueError("duplicate trial directory")
    trials: list[Row] = []
    budget = regrade_diff.MAX_BYTES
    for path in paths:
        trial = audit(path, args.through_event, before_review=args.before_review, notices=args.notices)
        budget -= len(canon(trial).encode())
        if budget < 0:
            raise ValueError("report exceeds size limit, use smaller batches")
        trials.append(trial)
    return summarize(trials)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites handoff-audit",
                                     description="Trace task_done file hashes through recorded shared-branch pushes. No Docker or model required.")
    parser.add_argument("run", nargs="*", type=Path, help="original closed Repo Suites run directory")
    parser.add_argument("--demo", action="store_true", help="show an unrelated push, a changed handoff and restored bytes")
    parser.add_argument("--runs", type=Path, metavar="DIR", help="audit immediate recorded trial directories in name order")
    parser.add_argument("--max-runs", type=int, metavar="N", help="required with --runs, reject larger batches")
    focus = parser.add_mutually_exclusive_group()
    focus.add_argument("--through-event", type=int, metavar="N", help="select completions through event N, then follow later pushes to close")
    focus.add_argument("--before-review", action="store_true", help="select completions before the recorded reviewer session starts")
    parser.add_argument("--notices", action="store_true", help="compare message receipts and file bytes at each recipient's cited push")
    parser.add_argument("--json", action="store_true", help="include source hashes, Git commits, event hashes and per-file observations")
    args = parser.parse_args(argv)
    if sum((args.demo, args.runs is not None, bool(args.run))) != 1:
        parser.error("select recorded runs, --demo or --runs")
    if (args.runs is None) != (args.max_runs is None):
        parser.error("--runs and --max-runs must be supplied together")
    count = args.max_runs if args.runs is not None else max(1, len(args.run))
    if not 1 <= count <= regrade_batch.MAX_RUNS:
        parser.error(f"choose 1..{regrade_batch.MAX_RUNS} runs")
    if args.demo and args.before_review:
        parser.error("the demo has no reviewer session")
    try:
        if args.demo:
            from . import _handoff_demo

            with TemporaryDirectory(prefix="handoff-demo-") as tmp:
                trial = _handoff_demo.build(Path(tmp))
                report: Row = dict(summarize([audit(trial, args.through_event, notices=args.notices)]), synthetic_demo=True)
        else:
            report = _batch(args)
        if args.notices:
            from . import _handoff_notices

            report["notices"] = _handoff_notices.summary(report["trials"])
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    print(canon(report) if args.json else _text(report))
    return 2 if {"partial", "unmeasured"} & report["runs_by_status"].keys() else 0


def run_dst(root: Path) -> None:
    from . import _handoff_demo, _sim_handoff_notices

    _handoff_demo.simulate(root)
    _sim_handoff_notices.simulate(root / "notices")


if __name__ == "__main__":
    raise SystemExit(main())
