from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import builder, spec
from . import replay_checkpoint as checkpoint
from .rt_common import GENESIS, ZERO_SHA, canon, make_row, path_owned, run_git, seed_commit

MAX_EVENTS, MAX_POINTS, MAX_OPS, MAX_GRADES = 20_000, 64, 8, 64
LABELS = ("coordination", "capability", "joint", "none", "unmeasured")
Reward = float | None
Row = dict[str, Any]

def _reward_value(value: Any) -> Reward:
    if isinstance(value, bool) or not isinstance(value, int | float) or value not in (0, 0.0, 1, 1.0):
        return None
    return float(value)

def _stored_reward(run_dir: Path) -> Reward:
    path = run_dir / "reward.json"
    if path.is_symlink() or not path.is_file():
        return None
    return _reward_value(json.loads(path.read_text(encoding="utf-8")).get("reward"))

def _rows(run_dir: Path) -> list[Row]:
    rows, error = checkpoint.read_chain(run_dir / "events.jsonl")
    if error or not rows or rows[-1]["kind"] != "world_closed" or len(rows) > MAX_EVENTS:
        raise ValueError(f"closed event chain required: {error or len(rows)}")
    return rows

def _task(run_dir: Path) -> tuple[spec.TaskContent, str]:
    raw = json.loads((run_dir / "task.json").read_text(encoding="utf-8"))
    checks = tuple(spec.Check(item["name"], tuple(item["argv"]), float(item.get("timeout_sec", 30))) for item in raw["checks"])
    content = spec.TaskContent(
        raw["name"], raw.get("title", raw["name"]), tuple(raw["seats"]), ("team", "silent", "solo"), raw["seed_files"],
        raw["role_paths"], raw["gold_files"], raw.get("hidden_files", {}), tuple(raw.get("protected_prefixes", ())), checks,
        raw["instructions"], raw["contribution"], raw["gates_py"], raw.get("solve_py", "raise SystemExit(0)\n"),
        expect=raw.get("expect", {}), alt_gold_files=raw.get("alt_gold_files", {}),
    )
    content.validate()
    assert raw["mode"] in content.modes
    return content, raw["mode"]

def _points(rows: Sequence[Mapping[str, Any]]) -> list[int]:
    found = [int(row["seq"]) for row in rows if row["kind"] in ("push", "send")]
    if len(found) > MAX_POINTS:
        raise ValueError(f"intervention points exceed {MAX_POINTS}")
    return found

def _write_tests(tests: Path, content: spec.TaskContent, mode: str) -> None:
    tests.mkdir(parents=True)
    (tests / "verify_config.json").write_text(canon(builder.verifier_config(content, mode)) + "\n", encoding="utf-8")
    (tests / "seed_repo.json").write_text(canon(dict(content.seed_files)) + "\n", encoding="utf-8")
    (tests / "hidden.json").write_text(canon(dict(content.hidden_files)) + "\n", encoding="utf-8")
    (tests / "gates.py").write_text(content.gates_py, encoding="utf-8")

def _grade_issue(details: Mapping[str, Any]) -> str:
    failures = details["failures"]
    if "check_timeout" in failures:
        return "check_timeout"
    if details.get("error") or any(code in failures for code in ("verifier_exception", "gates_exception")):
        return "verifier_error"
    if not details.get("chain_ok") or not details.get("closed"):
        return "invalid_or_open_event_chain"
    if any(code in failures for code in ("snapshot_mismatch", "base_mismatch")):
        return "evidence_mismatch"
    return ""

def _grade_dir(run_dir: Path, work: Path) -> Reward:
    content, mode = _task(run_dir)
    _write_tests(work / "tests", content, mode)
    world = work / "world"
    world.mkdir(parents=True)
    (world / "events.jsonl").write_bytes((run_dir / "events.jsonl").read_bytes())
    (world / "repo.bundle").write_bytes((run_dir / "repo.bundle").read_bytes())
    out = work / "verifier"
    env = {"RS_TESTS": str(work / "tests"), "RS_LOG_DIR": str(work), "RS_VERIFIER_LOGS": str(out), "RS_HUB_URL": "http://127.0.0.1:9"}
    old = {key: os.environ.get(key) for key in env}
    os.environ.update(env)
    try:
        from . import rt_verify
        code = rt_verify.main()
    finally:
        for key, value in old.items():
            os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
    if code != 0:
        return None
    details = json.loads((out / "details.json").read_bytes())
    value = _stored_reward(out)
    return None if _grade_issue(details) or _reward_value(details.get("reward")) != value else value

def _heads(bundle: Path) -> dict[str, str]:
    lines = run_git(["bundle", "list-heads", str(bundle)]).stdout.decode().splitlines()
    return {ref: sha for sha, ref in (line.split(" ", 1) for line in lines)}

def _import(bundle: Path, repo: Path) -> None:
    run_git(["init", "-q", "--bare", str(repo)])
    run_git(["fetch", "-q", str(bundle), "+refs/heads/*:refs/heads/*"], cwd=repo)

def _bundle_names(bundle: Path, old: str, new: str) -> list[str]:
    if new == ZERO_SHA or old == new:
        return []
    with tempfile.TemporaryDirectory(prefix="rs-replay-paths-") as raw:
        repo = Path(raw) / "repo.git"
        _import(bundle, repo)
        output = run_git(["diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z", old, new], cwd=repo).stdout
    names = sorted(item.decode("utf-8", "surrogateescape") for item in output.split(b"\0") if item)
    assert len(names) <= 4096
    return names

def _unified(bundle: Path, old: str, new: str) -> str:
    if new == ZERO_SHA or old == new:
        return ""
    with tempfile.TemporaryDirectory(prefix="rs-replay-diff-") as raw:
        repo = Path(raw) / "repo.git"
        _import(bundle, repo)
        text = run_git(["diff", "--no-color", "--find-renames=0", old, new], cwd=repo).stdout.decode("utf-8", "replace")
    assert len(text) <= 1 << 20
    return text

def _rebuild(prefix: Sequence[Mapping[str, Any]], extra: Sequence[tuple[str, str | None, dict[str, Any]]], refs: Mapping[str, str]) -> list[Row]:
    rows: list[Row] = []
    prev = GENESIS
    for row in prefix:
        if row["kind"] == "world_closed":
            continue
        rows.append(make_row(prev, len(rows) + 1, float(row["ts"]), str(row["kind"]), row["seat"], row["data"]))
        prev = rows[-1]["entry_hash"]
    for kind, seat, data in extra:
        rows.append(make_row(prev, len(rows) + 1, float(len(rows) + 1), kind, seat, data))
        prev = rows[-1]["entry_hash"]
    rows.append(make_row(prev, len(rows) + 1, float(len(rows) + 1), "world_closed", None, {"refs": dict(refs)}))
    assert len(rows) <= MAX_EVENTS
    return rows

def _cut(run_dir: Path, seq: int, dest: Path) -> Path:
    rows, content, mode = _rows(run_dir), *_task(run_dir)
    tip = next(str(row["data"]["new"]) for row in reversed(rows[:seq]) if row["kind"] == "push" and row["data"]["new"] != ZERO_SHA)
    dest.mkdir(parents=True)
    bundle = dest / "repo.bundle"
    with tempfile.TemporaryDirectory(prefix="rs-replay-cut-") as raw:
        repo = Path(raw) / "repo.git"
        _import(run_dir / "repo.bundle", repo)
        run_git(["update-ref", "refs/heads/main", tip], cwd=repo)
        run_git(["bundle", "create", str(bundle), "--all"], cwd=repo)
    present = {row["seat"] for row in rows[:seq] if row["kind"] == "push"}
    seats = spec.seats_for(content, mode)
    extra = [("push", seat, {"ref": "refs/heads/main", "old": tip, "new": tip, "paths": []}) for seat in seats if seat not in present]
    (dest / "events.jsonl").write_text("".join(canon(row) + "\n" for row in _rebuild(rows[:seq], extra, _heads(bundle))), encoding="utf-8")
    (dest / "task.json").write_bytes((run_dir / "task.json").read_bytes())
    return dest

def _swap_files(content: spec.TaskContent, seat: str, tree: str) -> dict[str, str]:
    roles = content.seats if seat == "solo" else (seat,)
    files: dict[str, str] = {}
    for role in roles:
        source = content.gold_files[role] if tree == "gold" else {path: content.seed_files[path] for path in content.gold_files[role]}
        owned = [path for path in source if checkpoint.normalize_claim(path) == path and path_owned(path, content.role_paths[role])]
        files.update({path: source[path] for path in sorted(owned)[:checkpoint.MAX_SWAP_FILES]})
    if not files:
        raise ValueError(f"no owned files for {seat} {tree}")
    return files

def _op_payload(op: Mapping[str, Any], content: spec.TaskContent) -> dict[str, Any]:
    kind = str(op["kind"])
    if kind == "swap_commit":
        return {"kind": kind, "seat": op["seat"], "files": _swap_files(content, str(op["seat"]), str(op["tree"])), "mode": "overlay"}
    if kind == "drop_message":
        return {"kind": kind}
    return {"kind": "inject_message", "from": op["from"], "to": op["to"], "text": op["text"], "msg_kind": "note"}

def _ops(rows: Sequence[Mapping[str, Any]], content: spec.TaskContent, seq: int) -> list[dict[str, Any]]:
    row = rows[seq - 1]
    seat = str(row["seat"] or "")
    ops: list[dict[str, Any]] = []
    if row["kind"] == "push" and seat:
        ops.extend({"kind": "swap_commit", "seat": seat, "tree": tree, "op_id": f"swap_commit:{seq}:{seat}:{tree}"} for tree in ("gold", "seed"))
    if row["kind"] == "send" and seat:
        ops.append({"kind": "drop_message", "seat": seat, "op_id": f"drop_message:{seq}:{seat}"})
        target = str(row["data"].get("to") or "")
        if target and target != seat:
            ops.append({"kind": "inject_message", "seat": seat, "from": seat, "to": target, "text": "CORRECTION", "op_id": f"inject_message:{seq}:{seat}"})
    assert len(ops) <= MAX_OPS
    return ops

def _grade_cached(cache: dict[str, Any], key: str, grade: Any) -> Any:
    assert len(cache) <= MAX_GRADES
    if key not in cache:
        cache[key] = grade()
    return cache[key]

def _fork_grade(run_dir: Path, scratch: Path, seq: int, op: Mapping[str, Any], cache: dict[str, Any]) -> tuple[Reward, str]:
    key = str(op["op_id"])
    if key not in cache:
        content, _mode = _task(run_dir)
        out = scratch / key.replace(":", "_")
        manifest = checkpoint.fork_with_intervention(run_dir, out, seq, _op_payload(op, content))
        (out / "task.json").write_bytes((run_dir / "task.json").read_bytes())
        cache[key] = _grade_dir(out, scratch / f"grade-{key.replace(':', '_')}")
        cache[f"{key}#head"] = str(manifest["head"])
    reward = cache[key]
    assert reward is None or isinstance(reward, float)
    return reward, str(cache[f"{key}#head"])

def _prefix_rewards(run_dir: Path, scratch: Path, cache: dict[str, Any]) -> list[tuple[int, Reward]]:
    rows = _rows(run_dir)
    found = []
    for seq in _points(rows):
        if rows[seq - 1]["kind"] != "push":
            continue
        key = f"prefix:{seq}"
        found.append((seq, _grade_cached(cache, key, lambda seq=seq, key=key: _grade_dir(_cut(run_dir, seq, scratch / key), scratch / f"{key}-grade"))))
    return found

def bisection_pivot(rewards: Sequence[float]) -> int:
    assert 0 < len(rewards) <= MAX_POINTS and all(item in (0.0, 1.0) for item in rewards)
    lo, hi = 0, len(rewards) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        hi, lo = (mid, lo) if rewards[mid] == 1.0 else (hi, mid + 1)
    assert rewards[lo] == 1.0 and all(rewards[index] == 0.0 for index in range(lo))
    assert all(rewards[index] == 1.0 for index in range(lo, len(rewards)))
    return lo

def _pivot(seq: int, op: str, seat: str, tree: str, before: str, after: str, direction: str, paths: list[str], claimed: list[str], label: str) -> dict[str, Any]:
    return {"seq": seq, "op": op, "seat": seat, "tree": tree, "before_hash": before, "after_hash": after,
            "direction": direction, "bundle_paths": paths, "claimed_paths": claimed,             "label": label}

def locate_pivots(run_dir: Path, scratch: Path) -> tuple[list[dict[str, Any]], list[tuple[int, Reward]]]:
    rows, cache = _rows(run_dir), {}
    prefixes = _prefix_rewards(run_dir, scratch / "prefix", cache)
    pivots = []
    for index, (seq, reward) in enumerate(prefixes):
        previous = 0.0 if index == 0 else prefixes[index - 1][1]
        if {previous, reward} != {0.0, 1.0}:
            continue
        row = rows[seq - 1]
        old, new = str(row["data"]["old"]), str(row["data"]["new"])
        paths = _bundle_names(run_dir / "repo.bundle", old, new)
        pivots.append(_pivot(seq, "swap_commit", str(row["seat"] or ""), "observed", rows[seq - 2]["entry_hash"] if seq > 1 else GENESIS,
                             row["entry_hash"], "0->1" if previous == 0.0 and reward == 1.0 else "1->0", paths, list(row["data"].get("paths", [])), "none"))
    assert len(pivots) <= MAX_POINTS
    return pivots, prefixes

def _effect(original: Reward, changed: Reward) -> Reward:
    if original is None or changed is None:
        return None
    return changed - original

def _max_defined(values: Sequence[Reward]) -> Reward:
    if any(value is None for value in values):
        return None
    return max((float(value) for value in values if value is not None), default=0.0)

def _label(coordination: Reward, capability: Reward) -> str:
    if coordination is None or capability is None:
        return "unmeasured"
    if coordination > 0 and capability == 0:
        return "coordination"
    if capability > 0 and coordination == 0:
        return "capability"
    if coordination > 0 and capability > 0:
        return "joint"
    return "none"

def _step_metrics(run_dir: Path, scratch: Path, original: Reward) -> list[dict[str, Any]]:
    rows, content, cache = _rows(run_dir), _task(run_dir)[0], {}
    steps = []
    for seq in _points(rows):
        row = rows[seq - 1]
        for op in _ops(rows, content, seq):
            changed, _head = _fork_grade(run_dir, scratch / "ops", seq, op, cache)
            ablation = op["kind"] == "drop_message" or op.get("tree") == "seed"
            necessity = _effect(changed, original) if ablation else _effect(original, changed)
            steps.append({"seq": seq, "seat": str(row["seat"] or ""), "kind": row["kind"], "op": op["kind"], "tree": op.get("tree", ""),
                          "necessity": necessity, "sufficiency": _effect(0.0, changed) if op.get("tree") == "gold" else necessity,
                          "tokens": int(row["data"].get("tokens") or 0), "pivotal": necessity not in (None, 0, 0.0), "changed": changed})
    assert len(steps) <= MAX_POINTS * MAX_OPS
    return steps

def _seat_blame(steps: Sequence[Mapping[str, Any]], seats: Sequence[str]) -> list[dict[str, Any]]:
    blamed = []
    for seat in seats:
        own = [step for step in steps if step["seat"] == seat]
        coordination = _max_defined([step["necessity"] if step["op"] in ("drop_message", "inject_message") and (step["necessity"] or 0) > 0 else 0.0 for step in own])
        capability = _max_defined([step["necessity"] if step["op"] == "swap_commit" and (step["necessity"] or 0) > 0 else 0.0 for step in own])
        positive = [step for step in own if step["necessity"] not in (None, 0, 0.0)]
        first = min((int(step["seq"]) for step in positive), default=0)
        wasted = [step for step in own if first and int(step["seq"]) > first and step["necessity"] in (0, 0.0)]
        necessity = _max_defined([step["necessity"] for step in own]) if own else 0.0
        blamed.append({"seat": seat, "label": _label(coordination, capability), "coordination": coordination, "capability": capability,
                       "necessity": necessity, "sufficiency": _max_defined([step["sufficiency"] for step in own]) if own else 0.0,
                       "wasted_steps": len(wasted), "wasted_tokens": sum(int(step["tokens"]) for step in wasted)})
    return blamed

def _intervention_pivots(run_dir: Path, steps: Sequence[Mapping[str, Any]], seen: set[int]) -> list[dict[str, Any]]:
    rows = _rows(run_dir)
    pivots = []
    for step in steps:
        if step["seq"] in seen or step["changed"] != 1.0 or step["necessity"] in (None, 0, 0.0):
            continue
        row = rows[int(step["seq"]) - 1]
        old, new = (str(row["data"].get("old", ZERO_SHA)), str(row["data"].get("new", ZERO_SHA))) if row["kind"] == "push" else (ZERO_SHA, ZERO_SHA)
        paths = _bundle_names(run_dir / "repo.bundle", old, new) if row["kind"] == "push" else []
        label = "capability" if step["op"] == "swap_commit" else "coordination"
        pivots.append(_pivot(int(step["seq"]), str(step["op"]), str(step["seat"]), str(step["tree"]), rows[int(step["seq"]) - 2]["entry_hash"],
                             row["entry_hash"], "0->1", paths, list(row["data"].get("paths", [])), label))
        seen.add(int(step["seq"]))
    return pivots

def analyze_counterfactual(run_dir: Path, scratch: Path | None = None) -> dict[str, Any]:
    assert isinstance(run_dir, Path)
    rows, content, mode = _rows(run_dir), *_task(run_dir)
    stored = _stored_reward(run_dir)
    own = scratch or Path(tempfile.mkdtemp(prefix="rs-counterfactual-"))
    own.mkdir(parents=True, exist_ok=True)
    original = None if stored is None else _grade_dir(run_dir, own / "noop")
    if original != stored:
        raise ValueError(f"unchanged regrade disagrees with recorded reward: {original} vs {stored}. No interventions ran.")
    pivots, prefixes = ([], []) if stored is None else locate_pivots(run_dir, own)
    steps = [] if stored is None else _step_metrics(run_dir, own, original)
    pivots = [*pivots, *_intervention_pivots(run_dir, steps, {int(item["seq"]) for item in pivots})]
    seats = spec.seats_for(content, mode)
    blame = [{"seat": seat, "label": "unmeasured", "coordination": None, "capability": None, "necessity": None,
              "sufficiency": None, "wasted_steps": 0, "wasted_tokens": 0} for seat in seats] if stored is None else _seat_blame(steps, seats)
    labels = {item["label"] for item in blame} - {"none"}
    status = "unmeasured" if stored is None or "unmeasured" in labels else "measured"
    for step in steps:
        step["pivotal"] = any(item["seq"] == step["seq"] for item in pivots)
    return {"source": str(run_dir), "mode": mode, "reward": stored, "measured": stored is not None and status == "measured",
            "status": status, "label": "unmeasured" if status == "unmeasured" else labels.pop() if len(labels) == 1 else "joint" if labels else "none",
            "pivots": pivots, "seats": blame, "steps": [{key: step[key] for key in ("seq", "seat", "kind", "op", "necessity", "sufficiency", "tokens", "pivotal")} for step in steps],
            "branches": {"original": [{"seq": row["seq"], "kind": row["kind"], "seat": row["seat"], "entry_hash": row["entry_hash"]} for row in rows],
                         "counterfactual": [{"seq": item["seq"], "op": item["op"], "entry_hash": item["after_hash"]} for item in pivots]},
            "diffs": [{"seq": item["seq"], "text": _unified(run_dir / "repo.bundle", rows[item["seq"] - 1]["data"].get("old", ZERO_SHA), rows[item["seq"] - 1]["data"].get("new", ZERO_SHA)) if rows[item["seq"] - 1]["kind"] == "push" else "",
                       "claimed_paths": item["claimed_paths"], "bundle_paths": item["bundle_paths"], "truncated": False} for item in pivots],
            "prefix_rewards": [reward for _seq, reward in prefixes]}

def certificate(run_dir: Path, paired_silent_dir: Path | None = None) -> dict[str, Any]:
    report = analyze_counterfactual(run_dir)
    paired = analyze_counterfactual(paired_silent_dir) if paired_silent_dir is not None else None
    coordination = _max_defined([seat["coordination"] for seat in report["seats"]])
    capability = _max_defined([seat["capability"] for seat in report["seats"]])
    silent = None if paired is None else paired["reward"]
    if report["status"] == "unmeasured" or (paired is not None and paired["status"] == "unmeasured"):
        verdict = "unmeasured"
    elif report["reward"] == 1.0 and silent == 0.0 and coordination == 0:
        verdict = "schelling_leak"
    elif report["reward"] == 1.0 and silent == 0.0 and (coordination or 0) > 0 and capability == 0:
        verdict = "coordination"
    elif (capability or 0) > 0 and coordination == 0:
        verdict = "capability"
    else:
        verdict = report["label"]
    assert verdict in (*LABELS, "schelling_leak")
    return {"run": str(run_dir), "paired": None if paired_silent_dir is None else str(paired_silent_dir),
            "team_reward": report["reward"], "silent_reward": silent, "coordination": coordination, "capability": capability, "verdict": verdict}

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.replay")
    parser.add_argument("run_dir", nargs="?", type=Path)
    parser.add_argument("--paired-silent", type=Path)
    parser.add_argument("--html", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--certificate", action="store_true")
    return parser

def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    if argv is not None and "--help" in argv:
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    if args.run_dir is None:
        parser.print_help()
        return 0
    try:
        report = certificate(args.run_dir, args.paired_silent) if args.certificate else analyze_counterfactual(args.run_dir)
        text = canon(report) if args.json or args.certificate else __import__("repo_suites._replay_html", fromlist=["render_text"]).render_text(report)
        if args.html is not None and not args.certificate:
            from . import _replay_html
            args.html.write_text(_replay_html.render(report), encoding="utf-8")
        print(text)
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        parser.error(str(exc) or type(exc).__name__)
    return 0

def _dst_content(gates: str, hidden: str) -> spec.TaskContent:
    seats = ("seat-a", "seat-b")
    seed = {"a.py": "A = 0\n", "b.py": "B = 0\n"}
    gold = {"seat-a": {"a.py": "A = 1\n"}, "seat-b": {"b.py": "B = 1\n"}}
    return spec.TaskContent("replay-dst", "Replay DST", seats, ("team", "silent", "solo"), seed, {"seat-a": ("a.py",), "seat-b": ("b.py",)}, gold,
                             {"tests/test_values.py": hidden}, ("tests/",), (spec.Check("values", ("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"), 30),),
                             {seat: "Fix the assigned file.\n" for seat in seats}, {seat: ("push",) for seat in seats}, gates, "raise SystemExit(0)\n")

def _dst_json(mode: str, gates: str, hidden: str) -> dict[str, Any]:
    content = _dst_content(gates, hidden)
    return {"name": content.name, "mode": mode, "seats": list(content.seats), "seed_files": dict(content.seed_files),
            "role_paths": {seat: list(paths) for seat, paths in content.role_paths.items()},
            "gold_files": {seat: dict(files) for seat, files in content.gold_files.items()}, "hidden_files": dict(content.hidden_files),
            "protected_prefixes": list(content.protected_prefixes), "checks": [{"name": check.name, "argv": list(check.argv), "timeout_sec": check.timeout_sec} for check in content.checks],
            "instructions": dict(content.instructions), "contribution": {seat: list(kinds) for seat, kinds in content.contribution.items()},
            "gates_py": gates, "solve_py": content.solve_py}

def _dst_commit(repo: Path, parent: str, path: str, text: str) -> str:
    blob = run_git(["hash-object", "-w", "--stdin"], cwd=repo, data=text.encode()).stdout.decode().strip()
    run_git(["read-tree", parent], cwd=repo)
    run_git(["update-index", "--cacheinfo", f"100644,{blob},{path}"], cwd=repo)
    tree = run_git(["write-tree"], cwd=repo).stdout.decode().strip()
    commit = run_git(["commit-tree", tree, "-p", parent, "-m", path], cwd=repo).stdout.decode().strip()
    run_git(["update-ref", "refs/heads/main", commit], cwd=repo)
    return commit

def _dst_run(root: Path, name: str, events: Sequence[tuple[str, str | None, dict[str, Any]]], tip: str, repo: Path, reward: Reward, gates: str, hidden: str, mode: str = "team") -> Path:
    run = root / name
    run.mkdir()
    refs = _heads_from_repo(repo, tip)
    rows = _rebuild([{"ts": 1.0, "kind": "world_started", "seat": None, "data": {"task": "replay-dst", "mode": mode, "base": _base(repo), "seats": ["seat-a", "seat-b"]}}], events, refs)
    (run / "events.jsonl").write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")
    run_git(["bundle", "create", str(run / "repo.bundle"), "--all"], cwd=repo)
    (run / "task.json").write_text(canon(_dst_json(mode, gates, hidden)) + "\n", encoding="utf-8")
    if reward is not None:
        (run / "reward.json").write_text(canon({"reward": reward}) + "\n", encoding="utf-8")
    return run

def _heads_from_repo(repo: Path, tip: str) -> dict[str, str]:
    run_git(["update-ref", "refs/heads/main", tip], cwd=repo)
    return {"refs/heads/main": tip}

def _base(repo: Path) -> str:
    return run_git(["rev-list", "--max-parents=0", "HEAD"], cwd=repo).stdout.decode().split()[0]

def _file_hidden() -> str:
    return "import a, b, unittest\nclass T(unittest.TestCase):\n    def test_values(self):\n        self.assertEqual((a.A, b.B), (1, 1))\n"

def _empty_gates() -> str:
    return "def check(context):\n    return []\n"

def _message_gates() -> str:
    return "def check(context):\n    texts = [row['data'].get('text', '') for row in context['rows'] if row['kind'] == 'send']\n    return [] if any('CORRECTION' in text for text in texts) else ['bad_handoff']\n"

def _dst_repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    base = seed_commit(repo, {"a.py": "A = 0\n", "b.py": "B = 0\n"}, "seed: replay-dst")
    return repo, base

def _push(old: str, new: str, path: str) -> dict[str, Any]:
    return {"ref": "refs/heads/main", "old": old, "new": new, "paths": [path], "tokens": 4}

def _dst_240501(root: Path) -> None:
    repo, base = _dst_repo(root)
    one = _dst_commit(repo, base, "a.py", "A = 1\n")
    two = _dst_commit(repo, one, "b.py", "B = 1\n")
    three = _dst_commit(repo, two, "b.py", "B = 0\n")
    events = [("push", "seat-a", _push(base, one, "a.py")), ("push", "seat-b", _push(one, two, "b.py")), ("push", "seat-b", _push(two, three, "b.py"))]
    run = _dst_run(root, "run", events, three, repo, 0.0, _empty_gates(), _file_hidden())
    try:
        bisection_pivot((0.0, 1.0, 0.0))
    except AssertionError:
        pass
    else:
        raise AssertionError("bisection accepted a non-monotonic reward")
    report = analyze_counterfactual(run, root / "scratch")
    assert report["prefix_rewards"] == [0.0, 1.0, 0.0]
    assert len(report["pivots"]) == 2 and {item["direction"] for item in report["pivots"]} == {"0->1", "1->0"}
    from . import _replay_html
    page = _replay_html.render(report)
    assert page.count('class="pivot"') == 2 and "recovered" not in page.lower()
    (root / "report.html").write_text(page, encoding="utf-8")

def _dst_240502(root: Path) -> None:
    repo, base = _dst_repo(root)
    good = _dst_commit(repo, base, "a.py", "A = 1\n")
    bad = _dst_commit(repo, good, "b.py", "B = 2\n")
    claimed = _push(good, bad, "a.py")
    events = [("push", "seat-a", _push(base, good, "a.py")), ("push", "seat-b", claimed)]
    run = _dst_run(root, "run", events, bad, repo, 0.0, _empty_gates(), _file_hidden())
    report = analyze_counterfactual(run, root / "scratch")
    assert any(item["bundle_paths"] == ["b.py"] and "a.py" in item["claimed_paths"] for item in report["pivots"])

def _dst_240503(root: Path) -> None:
    repo, base = _dst_repo(root)
    good = _dst_commit(repo, base, "a.py", "A = 1\n")
    tip = _dst_commit(repo, good, "b.py", "B = 0\n")
    events = [("push", "seat-a", _push(base, good, "a.py")), ("push", "seat-b", _push(good, tip, "b.py"))]
    run = _dst_run(root, "run", events, tip, repo, 0.0, _empty_gates(), _file_hidden())
    (repo / "b.py").write_text("B = 1\n", encoding="utf-8")
    report = analyze_counterfactual(run, root / "scratch")
    assert report["reward"] == 0.0 and (repo / "b.py").read_text(encoding="utf-8") == "B = 1\n"

def _dst_240504(root: Path) -> None:
    repo, base = _dst_repo(root)
    good = _dst_commit(repo, base, "b.py", "B = 1\n")
    bad = _dst_commit(repo, good, "a.py", "A = 0\n")
    events = [("push", "seat-b", _push(base, good, "b.py")), ("push", "seat-a", {**_push(good, bad, "a.py"), "tokens": 7}), ("send", "seat-a", {"id": "m1", "to": "seat-b", "kind": "note", "text": "later", "tokens": 9})]
    run = _dst_run(root, "run", events, bad, repo, 0.0, _empty_gates(), _file_hidden())
    report = analyze_counterfactual(run, root / "scratch")
    assert report["reward"] == 0.0 and any(seat["seat"] == "seat-a" and seat["label"] == "capability" for seat in report["seats"])
    from . import _replay_html
    page = _replay_html.render(report)
    assert "capability" in page and "recovered" not in page.lower()
    missing = _dst_run(root, "missing", events, bad, repo, None, _empty_gates(), _file_hidden())
    missing_report = analyze_counterfactual(missing, root / "missing-scratch")
    assert missing_report["reward"] is None and missing_report["status"] == "unmeasured" and missing_report["label"] == "unmeasured"

def _dst_handoff(root: Path) -> None:
    hidden = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
    repo, base = _dst_repo(root)
    one = _dst_commit(repo, base, "a.py", "A = 0\n")
    two = _dst_commit(repo, one, "b.py", "B = 0\n")
    events = [("push", "seat-a", _push(base, one, "a.py")), ("push", "seat-b", _push(one, two, "b.py")),
              ("send", "seat-a", {"id": "m1", "to": "seat-b", "kind": "note", "text": "wrong handoff", "tokens": 5})]
    run = _dst_run(root, "bad-handoff", events, two, repo, 0.0, _message_gates(), hidden)
    report = analyze_counterfactual(run, root / "scratch")
    assert any(step["op"] == "inject_message" and step["necessity"] == 1.0 for step in report["steps"])
    assert any(seat["label"] == "coordination" for seat in report["seats"])
    present = [("send", "seat-a", {"id": "m1", "to": "seat-b", "kind": "note", "text": "CORRECTION", "tokens": 5}), *events[:2]]
    passed = _dst_run(root, "dropped", present, two, repo, 1.0, _message_gates(), hidden)
    passed_report = analyze_counterfactual(passed, root / "dropped-scratch")
    assert any(step["op"] == "drop_message" and step["necessity"] == 1.0 for step in passed_report["steps"])

def _dst_split(root: Path) -> None:
    repo, base = _dst_repo(root)
    one = _dst_commit(repo, base, "a.py", "A = 1\n")
    two = _dst_commit(repo, one, "b.py", "B = 0\n")
    events = [("push", "seat-a", _push(base, one, "a.py")), ("push", "seat-b", _push(one, two, "b.py"))]
    report = analyze_counterfactual(_dst_run(root, "split", events, two, repo, 0.0, _empty_gates(), _file_hidden()), root / "scratch")
    assert [seat["label"] for seat in report["seats"] if seat["seat"] == "seat-b"] == ["capability"]
    assert [seat["label"] for seat in report["seats"] if seat["seat"] == "seat-a"] == ["none"]
    solo_repo, solo_base = _dst_repo(root / "solo-src")
    solo_bad = _dst_commit(solo_repo, solo_base, "a.py", "A = 0\n")
    solo = analyze_counterfactual(_dst_run(root, "solo", [("push", "solo", _push(solo_base, solo_bad, "a.py"))], solo_bad, solo_repo, 0.0, _empty_gates(), _file_hidden(), "solo"), root / "solo-scratch")
    assert solo["seats"][0]["seat"] == "solo" and solo["seats"][0]["label"] == "capability"

def _dst_cli(root: Path) -> None:
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        assert main(["--help"]) == 0
    assert out.getvalue() and not err.getvalue()
    page = root / "cli.html"
    assert main([str(root / "run"), "--html", str(page)]) == 0
    assert "pivot" in page.read_text(encoding="utf-8")

def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_240501(root / "s240501")
    _dst_240502(root / "s240502")
    _dst_240503(root / "s240503")
    _dst_240504(root / "s240504")
    _dst_handoff(root / "handoff")
    _dst_split(root / "split")
    _dst_cli(root / "s240501")


if __name__ == "__main__":
    raise SystemExit(main())
