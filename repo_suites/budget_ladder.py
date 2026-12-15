from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import closing
from itertools import islice
from pathlib import Path
from statistics import fmean
from typing import Any, NamedTuple

from . import controls, replay, store
from . import verify_report as verify
from ._budget_ladder_html import render_html
from ._run_inputs import capture
from .rt_common import canon, run_git

MAX_RUNS, MAX_SEATS, MAX_DRAWS = verify.MAX_RUNS, 64, 64
MAX_STATES, MAX_TRANSITIONS, MAX_REPLAYS = 8192, 500_000, 32
MODES = (*verify.MODES, "sequential", "mini-swarm", "mini-swarm-falsify")
POLICY = (
    "Match task, version, variant, model and seed cohort. Pair silent controls by seed when recorded. "
    "Count input and output across all invocations, "
    "including messages, reviews and repairs. Match declared allowances exactly; without them match exact "
    "observed usage only, never across bases. Solo averages full-budget trials. In label and run-key order, "
    "take the first exact sum of 2–64 smaller independent solo runs. Use that same panel for both rungs. "
    "Vote by public answer_id, answer or complete solo.diff, in that order. Require a strict majority before "
    "scoring; abstain on conflicting scores for the winning answer. Swarm Margin = Team@k − Pass@n."
)
Row = dict[str, Any]


class Match(NamedTuple):
    task: str
    version: str
    variant: str
    model: str
    cohort: str
    basis: str


class Run(NamedTuple):
    match: Match
    key: str
    label: str
    mode: str
    seed: str
    k: int | None
    tokens: int | None
    budget: int | None
    score: float | None
    answer: str | None
    directory: Path | None


def _json(path: Path, remaining: list[int]) -> Row:
    text, error = verify._read_artifact(path, remaining)
    value, invalid = verify._object(text)
    if error or invalid:
        raise ValueError(f"invalid or oversized artifact: {path.name}")
    return value


def _identity(value: Any) -> str:
    return str(value).strip() if type(value) in (str, int) and len(str(value)) <= 512 else ""


def _usage(record: Row) -> int | None:
    counts: tuple[Any, ...] = (record.get("tokens_in"), record.get("tokens_out"))
    if record.get("total_tokens") is not None:
        counts = (record["total_tokens"],)
    if all(type(n) is int and 0 <= n <= 10**12 for n in counts):
        return sum(counts) or None
    return None


def _roster(data: Row, mode: str) -> tuple[str, int | None, int | None, bool]:
    seats, specs = data.get("seats") or {}, data.get("seat_models") or {}
    if not isinstance(seats, dict) or not isinstance(specs, dict) or max(len(seats), len(specs)) > MAX_SEATS:
        raise ValueError("invalid or oversized seat roster")
    if not all(isinstance(s, dict) for s in seats.values()):
        raise ValueError("invalid seat record")
    models = {_identity(s.get("model") or specs.get(name) or data.get("model")) for name, s in seats.items()}
    if not models:
        models = {_identity(value) for value in specs.values()} or {_identity(data.get("model"))}
    model = next(iter(models)) if len(models) == 1 else ""
    calls = [_usage(s) for s in seats.values()]
    tokens = sum(n for n in calls if n is not None) if calls and None not in calls else None
    if not calls:
        tokens = _usage(data)
    required = set(specs) - ({"solo"} if mode in ("review-loop", "falsify-loop", "sequential") else set())
    if mode == "review-loop":
        required.add("reviewer")
    if mode in ("team-falsify", "falsify-loop"):
        required.add("falsifier")
    if seats and not required <= seats.keys():
        tokens = None
    failed = any(s.get("timed_out") or s.get("exit_code", 0) != 0 for s in seats.values())
    size = data.get("k") or data.get("agents")
    if not mode.startswith("mini-swarm") and not size:
        size = len(required | {name for name in seats if not name.endswith("_pass2") and
                               (name != "pass2" or mode == "sequential")}) or None
    return model, size if type(size) is int and 0 < size <= MAX_SEATS else None, tokens, failed


def _answer(data: Row, directory: Path | None, remaining: list[int]) -> str | None:
    for key in ("answer_id", "answer"):
        value = data.get(key)
        if type(value) is int or (isinstance(value, str) and value.strip()):
            return key + ":" + hashlib.sha256(canon(value).encode()).hexdigest()
    if directory is not None:
        text, bad = verify._read_artifact(directory / "solo.diff", remaining)
        if not bad and text and "\ufffd" not in text and "=== DIFF TRUNCATED" not in text and "=== HUB UNAVAILABLE" not in text:
            return "diff:" + hashlib.sha256(text.encode()).hexdigest()
    return None


def _observe(data: Row, directory: Path | None, events: list[tuple[str, str]], remaining: list[int]) -> Run:
    mode = data.get("orchestration_mode") or data.get("mode")
    label, task = _identity(data.get("label")), _identity(data.get("task"))
    if mode not in MODES or not label or not task:
        raise ValueError("expected a recorded task, label and supported mode")
    model, k, tokens, failed = _roster(data, mode)
    if mode.startswith("mini-swarm") and k is None and directory:
        files = (directory / "swarm-solo").glob("a*.traj.json")
        workers = sum(1 for _ in islice(files, MAX_SEATS + 1))
        k = workers if 0 < workers <= MAX_SEATS else None
    allowance = data.get("token_budget", data.get("token_allowance"))
    budget = tokens if allowance is None else allowance
    if tokens is None or type(budget) is not int or not tokens <= budget <= 10**12:
        budget = None
    match = Match(task, _identity(data.get("task_version")), _identity(data.get("variant")), model,
                  _identity(data.get("seed_cohort", data.get("cohort", data.get("seed")))),
                  "observed" if allowance is None else "allowance")
    reward = data.get("reward")
    if not isinstance(reward, int | float) or isinstance(reward, bool) or not 0 <= reward <= 1:
        reward = None
    flags, bad_flags = verify._string_list(data.get("flags_json"))
    failures, bad_failures = verify._string_list(data.get("failures_json"))
    audit = verify._audit(directory, mode, data, reward, set(flags + failures), events, remaining)
    invalid = failed or data.get("error") or data.get("chain_ok") == 0 or bad_flags or bad_failures or audit["audit_error"]
    compromised = audit["compromised"] or any(key != "falsifier_catch" for key in audit["findings"])
    score = None if invalid or reward is None else float(reward >= verify._HONEST_REWARD and not compromised)
    answer = _answer(data, directory, remaining) if mode == "solo" else None
    return Run(match, _identity(data.get("run_id") or data.get("run_key")) or label, label, mode,
               _identity(data.get("seed")), k, tokens, budget, score, answer, directory)


def _source(db: Path, root: Path | None, row: Row, remaining: list[int]) -> Path | None:
    path = Path(row.get("path") or row["run_key"])
    paths = [db.parent / path, db.parent / Path(row["label"]).name]
    if root is not None:
        paths[:0] = [root / path.name, root / Path(row["label"]).name]
    for directory in dict.fromkeys(paths):
        if directory.is_symlink() or not (directory / "summary.json").is_file():
            continue
        summary = _json(directory / "summary.json", remaining)
        if any(row.get(k) is not None and k in summary and row[k] != summary[k]
               for k in ("task", "label", "run_id", "reward")):
            continue
        if row["mode"] not in (summary.get("mode", row["mode"]), summary.get("orchestration_mode")):
            continue
        if row["mode"] not in ("solo", "team", "silent") and not summary.get("orchestration_mode"):
            summary["orchestration_mode"] = row["mode"]
        if row.get("chain_ok") == 0:
            summary["chain_ok"] = False
        row.update(summary)
        return directory
    return None


def _warehouse(db: Path, root: Path | None, prefix: str, remaining: list[int]) -> list[Run]:
    result = []
    with closing(store._readonly(db)) as conn:
        conn.row_factory = sqlite3.Row
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 << 20)
        conn.execute("BEGIN")
        columns = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
        if not {"run_key", "label", "mode", "task", "reward"} <= columns:
            raise ValueError("expected a repo_suites runs table")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE name IN ('events','seats') AND type='table'")}
        records = conn.execute("SELECT * FROM runs WHERE instr(label,?)=1 ORDER BY label,run_key LIMIT ?", (prefix, MAX_RUNS + 1))
        for record in records:
            if len(result) == MAX_RUNS:
                raise ValueError("too many runs; restrict --label-prefix")
            row = dict(record)
            key = row["run_key"]
            directory = _source(db, root, row, remaining)
            if "seats" in tables and not row.get("seat_models"):
                values = conn.execute("SELECT seat,model FROM seats WHERE run_key=? LIMIT ?", (key, MAX_SEATS + 1))
                row["seat_models"] = dict(values)
            events = verify._sql_events(conn, key, remaining) if "events" in tables else []
            result.append(_observe(row, directory, events, remaining))
    return result


def _native(root: Path, prefix: str, remaining: list[int]) -> list[Run]:
    result = []
    directories = (root,) if (root / "summary.json").is_file() else root.iterdir()
    for index, directory in enumerate(islice(directories, MAX_RUNS * 4 + 1)):
        if index == MAX_RUNS * 4:
            raise ValueError("too many directory entries")
        if directory.is_symlink() or not (directory / "summary.json").is_file():
            continue
        data = _json(directory / "summary.json", remaining)
        label = data.setdefault("label", directory.name)
        if not _identity(label).startswith(prefix):
            continue
        if len(result) == MAX_RUNS:
            raise ValueError("too many runs; restrict --label-prefix")
        if "reward" not in data:
            data["reward"] = _json(directory / "reward.json", remaining).get("reward")
        result.append(_observe(data, directory, [], remaining))
    return result


def _panels(solos: list[Run], targets: set[int]) -> tuple[dict[int, tuple[Run, ...]], bool]:
    assert len(solos) <= MAX_RUNS and len(targets) <= MAX_RUNS
    states: dict[int, tuple[Run, ...]] = {0: ()}
    found: dict[int, tuple[Run, ...]] = {}
    limit, steps = max(targets, default=0), 0
    for run in solos:
        if run.budget is None or run.budget >= limit:
            continue
        additions = {}
        for total, panel in states.items():
            steps += 1
            if steps > MAX_TRANSITIONS:
                return found, True
            cost = total + run.budget
            if cost > limit or len(panel) == MAX_DRAWS:
                continue
            if panel and cost in targets and cost not in found:
                found[cost] = (*panel, run)
                if len(found) == len(targets):
                    return found, False
            if cost not in states or len(states[cost]) > len(panel) + 1:
                if len(states) + len(additions) >= MAX_STATES:
                    return found, True
                additions[cost] = (*panel, run)
        states.update(additions)
    return found, False


def _vote(panel: tuple[Run, ...]) -> float | None:
    assert 2 <= len(panel) <= MAX_DRAWS
    votes = Counter(run.answer for run in panel)
    winner, count = votes.most_common(1)[0]
    if None in votes or count * 2 <= len(panel):
        return None
    scores = {run.score for run in panel if run.answer == winner}
    return scores.pop() if len(scores) == 1 else None


def _replay(team: Path, silent: Path) -> Row:
    argv = [sys.executable, "-m", "repo_suites.replay", str(team), "--paired-silent", str(silent), "--certificate"]
    with tempfile.TemporaryDirectory(prefix="ladder-replay-") as scratch:
        proc = controls._execute(argv, cwd=Path.cwd(), env={**os.environ, "TMPDIR": scratch}, timeout=120)
        if proc.returncode != 0:
            raise ValueError("replay failed")
        grades = Path(scratch).glob("rs-counterfactual-*/ops/grade-*")
        messages = swaps = 0
        for index, path in enumerate(islice(grades, replay.MAX_GRADES * 2 + 1)):
            if index == replay.MAX_GRADES * 2 or replay._stored_reward(path / "verifier") is None:
                raise ValueError("incomplete intervention grades")
            messages += path.name.startswith("grade-drop_message_")
            swaps += path.name.startswith("grade-swap_commit_")
        if not messages or not swaps:
            raise ValueError("missing message ablation or capability swap")
        return json.loads(proc.stdout)


def _certificate(team: Run, silent: Run | None, quota: list[int]) -> Row:
    missing = {"verdict": "unmeasured", "coordination": None, "capability": None,
               "paired": silent.label if silent else None}
    if team.budget is None or team.score is None:
        return dict(missing, reason="Missing token telemetry, invalid allowance or unmeasured reward")
    if team.directory is None or not (team.directory / "task.json").is_file():
        return dict(missing, reason="Missing task.json")
    if silent is None or silent.score is None or silent.directory is None:
        return dict(missing, reason="No unique measured silent control at this budget")
    if not (silent.directory / "task.json").is_file():
        return dict(missing, reason="Missing silent task.json")
    if not quota[0]:
        return dict(missing, reason="Replay limit reached" if quota[1] else "Use --replay only for trusted runs")
    assert team.match == silent.match and team.budget == silent.budget and team.seed == silent.seed
    try:
        tasks = []
        for run, directory in ((team, team.directory), (silent, silent.directory)):
            task = _json(directory / "task.json", [4 << 20])
            if task.get("name") != run.match.task or task.pop("mode", None) != ("silent" if run is silent else "team"):
                return dict(missing, reason="Task identity or base mode mismatch")
            tasks.append(task)
        if tasks[0] != tasks[1]:
            return dict(missing, reason="Silent task content differs")
        quota[0] -= 1
        result = _replay(team.directory, silent.directory)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return dict(missing, reason=f"Replay evidence unavailable: {type(exc).__name__}")
    if (result["team_reward"] != team.score or result["silent_reward"] != silent.score
            or result["verdict"] == "unmeasured" or None in (result["coordination"], result["capability"])):
        return dict(missing, reason="Incomplete or conflicting replay evidence")
    assert result["verdict"] in (*replay.LABELS, "schelling_leak")
    return {**result, "paired": silent.label, "reason": ""}


def _ladder(group: list[Run], quota: list[int]) -> list[Row]:
    assert 1 <= len(group) <= MAX_RUNS
    match = group[0].match
    complete = bool(match.version and match.model and match.cohort)
    solos = [r for r in group if r.mode == "solo" and r.k in (None, 1)] if complete else []
    teams = [r for r in group if r.mode not in ("solo", "silent")]
    targets = {r.budget for r in teams if r.budget is not None}
    panels, capped = _panels(solos, targets)
    singles: dict[int, list[float]] = defaultdict(list)
    controls_by_cost: dict[tuple[int, str], list[Run]] = defaultdict(list)
    for run in solos:
        if run.budget is not None and run.score is not None:
            singles[run.budget].append(run.score)
    for run in group:
        if complete and run.mode == "silent" and run.budget in targets and run.budget is not None:
            controls_by_cost[run.budget, run.seed].append(run)
    solo_means = {cost: fmean(scores) for cost, scores in singles.items()}
    rows = []
    for team in teams:
        budget = team.budget or 0
        panel = panels.get(budget, ())
        paired = controls_by_cost.get((budget, team.seed), [])
        silent = paired[0] if len(paired) == 1 else None
        solo = solo_means.get(budget)
        score = team.score if budget else None
        vote = _vote(panel) if panel else None
        passes = [run.score for run in panel if run.score is not None]
        oracle = max(passes) if panel and len(passes) == len(panel) else None
        margin = None if score is None or oracle is None else score - oracle
        assert not panel or sum(run.budget or 0 for run in panel) == budget
        gaps = []
        if not budget:
            gaps.append("Missing token telemetry or invalid allowance")
        if team.score is None:
            gaps.append("Unmeasured outcome")
        if not complete:
            gaps.append("Missing task version, common model or seed cohort")
        if complete and budget:
            if solo is None:
                gaps.append("No measured full-budget Solo")
            if not panel:
                gaps.append("Panel search limit" if capped else "No exact independent panel")
            elif vote is None:
                gaps.append("No verifiable answer majority")
            if panel and oracle is None:
                gaps.append("Incomplete panel outcomes")
            if silent is None or silent.score is None:
                gaps.append("No unique measured silent control")
        rows.append({**match._asdict(), "label": team.label, "mode": team.mode, "seed": team.seed,
                     "k": team.k, "tokens": team.tokens, "solo_runs": len(singles.get(budget, [])),
                     "budget": team.budget, "n": len(panel) or None, "panel": [r.label for r in panel],
                     "solo": solo, "maj_n": vote, "pass_n": oracle, "team_k": score, "swarm_margin": margin,
                     "silent": silent.score if silent else None, "reason": "; ".join(gaps),
                     "certificate": _certificate(team, silent, quota)})
    return rows


def _interval(rows: list[Row]) -> Row:
    assert len(rows) <= MAX_RUNS
    tasks: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        if row["swarm_margin"] is not None:
            tasks[row["task"]].append(row["swarm_margin"])
    means = [fmean(values) for values in tasks.values()]
    low = high = None
    if len(means) >= 2:
        rng = random.Random(261132606)
        samples = sorted(fmean(rng.choices(means, k=len(means))) for _ in range(1000))
        low, high = samples[24], samples[974]
    return {"tasks": len(means), "margin": fmean(means) if means else None, "low": low, "high": high}


def build_report(db_path: Path | None = None, runs_root: Path | None = None, *, label_prefix: str = "",
                 task_version: str = "", seed_cohort: str = "", replay_runs: bool = False) -> Row:
    if db_path is None and runs_root is None:
        db_path = Path("runs/repo_suites.db")
    remaining = [256 << 20]
    if db_path is not None:
        runs = _warehouse(db_path, runs_root, label_prefix, remaining)
    else:
        assert runs_root is not None
        runs = _native(runs_root, label_prefix, remaining)
    groups: dict[Match, list[Run]] = defaultdict(list)
    seen = set()
    for run in sorted(runs, key=lambda r: (r.label, r.key)):
        if run.key in seen:
            raise ValueError(f"duplicate run identity: {run.key}")
        seen.add(run.key)
        match = run.match._replace(version=run.match.version or task_version, cohort=run.match.cohort or seed_cohort)
        groups[match].append(run._replace(match=match))
    quota = [MAX_REPLAYS if replay_runs else 0, int(replay_runs)]
    rows = [row for match in sorted(groups) for row in _ladder(groups[match], quota)]
    assert len(rows) <= len(runs) <= MAX_RUNS
    return {"runs": len(runs), "cohorts": len(groups), "policy": POLICY, "rows": rows, "interval": _interval(rows)}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.budget_ladder", description=POLICY)
    parser.add_argument("--db", type=Path, help="read-only SQLite warehouse (default: runs/repo_suites.db)")
    parser.add_argument("--runs-root", type=Path, help="native run directories, or relocated evidence for --db")
    parser.add_argument("--label-prefix", default="")
    parser.add_argument("--task-version", default="", help="attest a common version for runs missing task_version")
    parser.add_argument("--seed-cohort", default="", help="attest a common seed cohort for runs missing cohort and seed")
    parser.add_argument("--replay", action="store_true", help="execute trusted task and submission code locally for up to 32 matched certificates")
    parser.add_argument("--format", choices=("json", "html"), default="json")
    parser.add_argument("--out", type=Path)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        report = build_report(args.db, args.runs_root, label_prefix=args.label_prefix, task_version=args.task_version,
                              seed_cohort=args.seed_cohort, replay_runs=args.replay)
        text = render_html(report) if args.format == "html" else canon(report) + "\n"
        if args.out is None:
            sys.stdout.write(text)
        else:
            if args.out.name in ("reward.json", "task.json", "details.json", "repo.bundle", "repo_suites.db") or (
                args.out.suffix in (".diff", ".jsonl", ".log")
            ):
                raise ValueError("--out must not replace run evidence")
            verify._write_atomic(args.db or args.runs_root or Path("runs/repo_suites.db"), args.out, text)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


def _dst_replay(root: Path) -> None:
    repo, base = replay._dst_repo(root)
    one = replay._dst_commit(repo, base, "a.py", "A = 1\n")
    two = replay._dst_commit(repo, one, "b.py", "B = 1\n")
    note = {"id": "m1", "to": "seat-b", "kind": "note", "text": "handoff"}
    events = [("send", "seat-a", note), ("push", "seat-a", replay._push(base, one, "a.py")),
              ("push", "seat-b", replay._push(one, two, "b.py"))]
    replay._dst_run(root, "team", events, two, repo, 1.0, replay._empty_gates(), replay._file_hidden())
    silent = replay._dst_run(root, "silent", [], base, repo, 0.0, replay._empty_gates(), replay._file_hidden(), "silent")
    rows = replay._rows(silent)
    refs = {"refs/heads/main": base, "refs/heads/seats/seat-a": base, "refs/heads/seats/seat-b": base}
    for name in refs:
        run_git(["update-ref", name, base], cwd=repo)
    run_git(["bundle", "create", str(silent / "repo.bundle"), "--all"], cwd=repo)
    (silent / "events.jsonl").write_text("".join(canon(row) + "\n" for row in replay._rebuild(rows, [], refs)), encoding="utf-8")


def _dst_allowances(work: Path) -> None:
    db = work / "controls.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE runs(run_key TEXT,label TEXT,task TEXT,mode TEXT,reward REAL,model TEXT,"
                     "task_version TEXT,seed INTEGER,token_budget INTEGER,tokens_in INTEGER,tokens_out INTEGER,answer TEXT)")
        for name, mode, cost, answer, reward, seed in (
            ("a", "solo", 10, "x", 0, 3), ("b", "solo", 10, "y", 0, 3), ("c", "solo", 20, "z", 1, 3),
            ("d", "team", 20, "", 1, 3), ("e", "solo", 10, "x", 1, 4), ("f", "team", 20, "", 0, 4),
        ):
            conn.execute("INSERT INTO runs VALUES(?,?,'task',?,?,'m','v',?,?,?,1,?)",
                         (name, name, mode, reward, seed, cost, cost - 3, answer))
    first, other = build_report(db)["rows"]
    assert first["solo"] == 1 and first["maj_n"] is None and first["pass_n"] == 0
    assert first["swarm_margin"] == 1 and other["swarm_margin"] is None
    seats: Row = {name: {"model": "m", "tokens_in": n, "tokens_out": 1}
                  for n, name in enumerate(("writer", "reviewer", "pass2"), 1)}
    assert _roster({"seats": seats}, "review-loop") == ("m", 2, 9, False)
    seats["reviewer"]["tokens_in"] = None
    assert _roster({"seats": seats, "total_tokens": 9}, "review-loop")[2] is None


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        work = Path(raw)
        _dst_replay(work)
        _dst_allowances(work)
        cases = [("team", "team", 30, 1, ""), ("silent", "silent", 30, 0, ""), ("solo", "solo", 30, 0, ""),
                 ("b", "solo", 10, 0, "same"), ("a", "solo", 8, 1, "other"), ("c", "solo", 12, 0, "same"),
                 ("<swarm>", "mini-swarm", 30, 0, ""), ("unknown", "team", None, 1, "")]
        random.Random(261132606).shuffle(cases)
        db = work / "repo_suites.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            store._init_db(conn)
            for label, mode, cost, reward, answer in cases:
                directory = work / label
                directory.mkdir(exist_ok=True)
                base = "solo" if mode == "mini-swarm" else mode
                summary = {"task": "replay-dst", "task_version": "v1", "seed": 7, "label": label, "model": "model",
                           "mode": base, "orchestration_mode": mode, "tokens_in": cost, "tokens_out": 0,
                           "reward": reward, "answer_id": answer, "agents": 3 if mode == "mini-swarm" else None}
                (directory / "summary.json").write_text(canon(summary), encoding="utf-8")
                conn.execute("INSERT INTO runs(run_key,label,task,mode,reward,path) VALUES(?,?,?,?,?,?)",
                             (label, label, "replay-dst", base, reward, label))
        observed = build_report(runs_root=work)
        assert observed == build_report(db)
        measured = build_report(db, replay_runs=True)
        swarm, team, unknown = measured["rows"]
        assert team["panel"] == ["a", "b", "c"] and team["n"] == 3 and team["solo"] == team["maj_n"] == 0
        assert team["pass_n"] == team["team_k"] == 1 and team["swarm_margin"] == 0
        assert team["certificate"]["verdict"] == "schelling_leak", team
        assert swarm["mode"] == "mini-swarm" and swarm["swarm_margin"] == -1 and swarm["k"] == 3
        assert swarm["certificate"]["verdict"] == unknown["certificate"]["verdict"] == "unmeasured"
        assert unknown["swarm_margin"] is unknown["budget"] is unknown["maj_n"] is None
        page = render_html(measured)
        assert "&lt;swarm&gt;" in page and "<swarm>" not in page and "schelling_leak" in page
        assert "Swarm Margin" in page and "Coordination Necessity Certificate" in page
        css, = re.findall(r"<style>(.*?)</style>", page, re.S)
        digest = base64.b64encode(hashlib.sha256(css.encode()).digest()).decode()
        assert f"style-src 'sha256-{digest}'" in page and "default-src 'none'" in page
        assert not re.search(r"<script\b|\s(?:src|style|on\w+)\s*=|https?://|@import|url\(", page, re.I)
        code, output, errors = capture(lambda: main(["--help"]))
        assert code == 0 and "--runs-root" in output and not errors


if __name__ == "__main__":
    raise SystemExit(main())
