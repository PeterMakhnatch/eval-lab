from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from collections import Counter
from pathlib import Path
from typing import Any

from tidegauge import render

HELP = "check whether DeLM workers reported writing files from peers"
DESCRIPTION = (
    "Read run.json and context-events.json in each DeLM run directory.\n"
    "Separate file writes, successful operations with no writes, conflicts and missing results.\n"
    "JSON includes event numbers, actor labels and counts. It omits file names and model text."
)
LIMIT = (
    "The two files are paired by directory. The reader cannot verify that they came from the same run. "
    "A reported file write does not establish later use, independent work or a benefit to the team."
)
OUTCOMES = ("written", "no_write", "refused", "failed", "pending", "mismatch")
LINKS = ("direct", "item", "self", "unknown")
FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
MAX_RUNS, MAX_BYTES, MAX_FILE, MAX_EVENTS = 128, 192 << 20, 8 << 20, 32768
Row = dict[str, Any]


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("runs", type=Path, metavar="RUN", nargs="+", help="one or more DeLM run directories")
    parser.add_argument("--json", action="store_true", help="include per-apply evidence and SHA-256 digests")
    parser.add_argument("--strict", action="store_true", help="exit 1 for unknown sources, missing results or path mismatches")


def _need(ok: object) -> None:
    if not ok:
        raise ValueError("inconsistent DeLM evidence")


def _unique(pairs: list[tuple[str, Any]]) -> Row:
    result = dict(pairs)
    _need(len(result) == len(pairs))
    return result


def _read(fd: int, name: str, budget: list[int]) -> tuple[Any, str]:
    with os.fdopen(os.open(name, FLAGS, dir_fd=fd), "rb") as handle:
        info = os.fstat(handle.fileno())
        _need(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= min(MAX_FILE, budget[0]))
        raw = handle.read(info.st_size + 1)
        _need(len(raw) == info.st_size)
    budget[0] -= len(raw)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique), hashlib.sha256(raw).hexdigest()


def _key(value: Any) -> str:
    _need(isinstance(value, str) and 0 < len(value) <= 4096)
    return value


def _paths(paths: Any) -> set[str]:
    _need(isinstance(paths, list) and len(paths) <= 8192)
    result = {_key(path) for path in paths}
    _need(len(result) == len(paths))
    return result


def _workers(run: Row) -> dict[str, bool | None]:
    n = run["count"]
    _need(type(n) is int and n in (2, 4))
    compatible = n == 4 and run.get("mode") in ("delm-n4", "delm-n4-claude")
    _need(run.get("condition") == "delm" or "condition" not in run and compatible)
    _need(isinstance(run["workers"], list) and len(run["workers"]) == n)
    workers: dict[str, bool | None] = {}
    for worker in run["workers"]:
        actor = worker["actor"]
        _need(actor not in workers)
        grade = worker.get("grading")
        correct = worker.get("correct")
        _need(correct is None or type(correct) is bool)
        reward = grade.get("reward") if isinstance(grade, dict) else None
        if reward is not None:
            _need(type(reward) in (int, float) and reward in (0, 1) and correct is bool(reward))
        workers[actor] = correct if reward is not None else None
    _need(set(workers) == {f"agent-{i + 1}" for i in range(n)})
    return workers


def _sources(events: list[Row], workers: Row) -> tuple[Row, Row]:
    bodies: Row = {}
    aliases: Row = {}
    for seq, event in enumerate(events, 1):
        _need(type(event["sequence"]) is int and event["sequence"] == seq)
        kind = _key(event["kind"])
        if kind not in ("body", "done", "attached", "apply", "apply_result", "apply_error"):
            continue
        actor, data = event["actor"], event["payload"]
        _need(actor in workers and isinstance(data, dict))
        if kind == "done":
            token = _key(data["item"])
            aliases[token] = None if token in aliases else (seq, actor, data.get("publication_id"))
        if kind == "body":
            token = _key(data["id"])
            _need(token not in bodies and isinstance(data["files"], list))
            bodies[token] = seq, actor, _paths([v["path"] for v in data["files"]])
    return bodies, aliases


def _source(seq: int, key: tuple[str, str], seen: dict[tuple[str, str], Any], bodies: Row, aliases: Row) -> Row:
    token, actor = key
    missing = dict(link="unknown", body=None, author=None, paths=None)
    route: Row = {}
    if token in bodies and token not in aliases:
        pos, author, paths = bodies[token]
        if pos >= seq:
            return missing
    elif token not in bodies and aliases.get(token) and key in seen:
        done, owner, pub = aliases[token]
        if pub not in bodies:
            return missing
        pos, author, paths = bodies[pub]
        attached, files = seen[key]
        if owner != author or files != paths or not done < pos < attached < seq:
            return missing
        route = dict(done=done, attached=attached)
    else:
        return missing
    link = "self" if actor == author else "item" if route else "direct"
    return dict(link=link, body=pos, author=author, paths=paths, **route)


def _request(seq: int, actor: str, data: Row, source: Row) -> tuple[Row, set[str]]:
    choices = data["decisions"]
    _need(isinstance(choices, dict) and 0 < len(choices) <= 8192)
    paths = {_key(k) for k in choices}
    _need(set(choices.values()) <= {"write", "kept", "unchanged", "conflict"})
    allowed = "conflict" not in choices.values()
    _need(data["applied"] is allowed)
    offered = source.pop("paths")
    if offered is not None:
        _need(paths <= offered)
    writes = {k for k, decision in choices.items() if decision == "write"}
    item = dict(seq=seq, recipient=actor, decisions=dict(Counter(choices.values())), **source,
                outcome="pending" if allowed else "refused", result=None, written=None)
    return item, writes


def _events(events: list[Row], workers: Row) -> tuple[list[Row], int]:
    _need(isinstance(events, list) and len(events) <= MAX_EVENTS)
    bodies, aliases = _sources(events, workers)
    seen: dict[tuple[str, str], Any] = {}
    pending: dict[tuple[str, str], tuple[Row, set[str]]] = {}
    calls: list[Row] = []
    errors = 0
    for seq, event in enumerate(events, 1):
        kind = event["kind"]
        if kind not in ("attached", "apply", "apply_result", "apply_error"):
            continue
        actor, data = event["actor"], event["payload"]
        key = _key(data["id"]), actor
        if kind == "attached":
            seen[key] = seq, _paths(data["files"])
        elif kind == "apply_error":
            errors += 1
        elif kind == "apply":
            _need(key not in pending)
            item, writes = _request(seq, actor, data, _source(seq, key, seen, bodies, aliases))
            calls.append(item)
            if item["outcome"] == "pending":
                pending[key] = item, writes
        else:
            _need(key in pending and type(data["success"]) is bool)
            item, writes = pending.pop(key)
            actual = _paths(data["written"])
            outcome = "written" if actual else "no_write"
            if not data["success"]:
                outcome = "failed"
            elif writes != actual:
                outcome = "mismatch"
            item.update(result=seq, written=len(actual), outcome=outcome)
    assert sum(c["outcome"] == "pending" for c in calls) == len(pending)
    return calls, errors


def _summarize(items: list[Row]) -> Row:
    counts = Counter(c["outcome"] for c in items)
    assert sum(counts.values()) == len(items) and set(counts) <= set(OUTCOMES)
    return {"applies": len(items), **{k: counts[k] for k in OUTCOMES},
            "file_writes": sum(c["written"] for c in items if c["outcome"] == "written")}


def _one(path: Path, budget: list[int], position: int) -> Row:
    fd = os.open(path, FLAGS | os.O_DIRECTORY)
    try:
        run, meta = _read(fd, "run.json", budget)
        events, journal = _read(fd, "context-events.json", budget)
    finally:
        os.close(fd)
    workers = _workers(run)
    calls, errors = _events(events, workers)
    peer = [c for c in calls if c["link"] in ("direct", "item")]
    receivers = sorted({c["recipient"] for c in peer if c["outcome"] == "written"})
    inspect = any(c["link"] == "unknown" or c["outcome"] in ("pending", "mismatch") for c in calls)
    return dict(position=position, run_sha256=meta, events_sha256=journal, events=len(events), workers=workers,
                recipients=receivers, peer=_summarize(peer), applies=calls, apply_errors=errors, inspect=inspect)


def build(paths: list[Path]) -> Row:
    if not 1 <= len(paths) <= MAX_RUNS:
        raise ValueError(f"expected 1 to {MAX_RUNS} DeLM run directories")
    budget = [MAX_BYTES]
    runs: list[Row] = []
    known = set()
    for i, path in enumerate(paths, 1):
        try:
            report = _one(path, budget, i)
            _need(report["run_sha256"] not in known)
            known.add(report["run_sha256"])
            runs.append(report)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
            raise ValueError(f"DeLM run {i} missing, repeated, inconsistent or over the input limit") from None
    calls = [c for run in runs for c in run["applies"]]
    by_link = {k: _summarize([c for c in calls if c["link"] == k]) for k in LINKS}
    assert sum(group["applies"] for group in by_link.values()) == len(calls)
    peer = _summarize([c for c in calls if c["link"] in ("direct", "item")])
    assert peer["applies"] == by_link["direct"]["applies"] + by_link["item"]["applies"]
    return dict(schema="tidegauge.delm.v1", peer=peer, by_link=by_link, runs=runs, limitation=LIMIT,
                inspect=any(t["inspect"] for t in runs), apply_errors=sum(t["apply_errors"] for t in runs))


def _directions(run: Row) -> str:
    rows: list[list[Any]] = []
    peer = [c for c in run["applies"] if c["link"] in ("direct", "item") and c["outcome"] == "written"]
    for seat, grade in sorted(run["workers"].items()):
        received = [c for c in peer if c["recipient"] == seat]
        shared = [c for c in peer if c["author"] == seat]
        writers = len({c["author"] for c in received})
        readers = len({c["recipient"] for c in shared})
        rows.append([seat, {True: "Pass", False: "Fail", None: "Unknown"}[grade], writers, readers,
                     sum(c["written"] for c in received), sum(c["written"] for c in shared)])
    assert sum(row[4] for row in rows) == sum(row[5] for row in rows) == run["peer"]["file_writes"]
    return render.table(["Worker", "Grade", "Peers from", "Peers to", "Files in", "Files out"], rows, right=(2, 3, 4, 5))


def text(report: Row) -> str:
    rows = []
    for name, item in [("Peer total", report["peer"]), *report["by_link"].items()]:
        rows.append([name, item["applies"], *[item[k] for k in OUTCOMES], item["file_writes"]])
    table = render.table(["Source", "Applies", "Wrote", "No write", "Refused", "Failed", "Pending", "Mismatch", "Files"],
                         rows, right=tuple(range(1, 9)))
    received = sum(len(r["recipients"]) for r in report["runs"])
    seats = sum(len(r["workers"]) for r in report["runs"])
    size = len(report["runs"])
    scope = "1 run" if size == 1 else f"{size} runs"
    detail = ["", _directions(report["runs"][0])] if size == 1 else []
    return "\n".join([table, *detail, "", "Peer total combines direct publication IDs and uniquely linked items.",
                      f"{received} of {seats} workers reported peer writes in {scope}.",
                      f"Separate apply errors {report['apply_errors']}.", LIMIT])


def run(args: argparse.Namespace) -> int:
    report = build(args.runs)
    print(render.to_json(report) if args.json else text(report))
    return int(args.strict and report["inspect"])
