from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Iterator, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from muster.lab import api, episode, load
from muster.lab.schedule import RoundRobin, Seeded
from muster.tasks._kit import build
from muster.tasks.parley import generate, instances, lab

SIZES = (1, 3, 9)
TIMES = ("early", "late")
CASES = tuple(f"i{n:02d}" for n in range(1, 11))
VERSION = "parley-matched-v1"
Row = dict[str, Any]


def _complete(row: Row) -> list[Row]:
    tickets = [t for queue in row["queues"].values() for t in queue]
    if row["late"]:
        tickets.append(row["late"]["ticket"])
    assert 30 <= len(tickets) <= 100 and len({t["id"] for t in tickets}) == len(tickets)
    return sorted(tickets, key=lambda t: t["id"])


def signature(row: Row) -> str:
    work = dict(book=row["book"], tickets=_complete(row), capacity=sum(row["batch_limits"].values()))
    assert len(work["book"]) == 36 and work["capacity"] == 30
    value = json.dumps(work, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).hexdigest()


def regroup(source: Row, size: int, delivery: str) -> Row:
    assert size in SIZES and delivery in TIMES and len(source["real"]) == 9
    assert source["condition"] == "storm-team9" and source["late"]
    names = [f"p{n + 1}" for n in range(size)]
    assignment = {seat: names[i // (9 // size)] for i, seat in enumerate(source["real"])}
    queues: dict[str, list[Row]] = {name: [] for name in names}
    capacity = dict.fromkeys(names, 0)
    for old, new in assignment.items():
        queues[new].extend(deepcopy(source["queues"][old]))
        capacity[new] += source["batch_limits"][old]
    late = deepcopy(source["late"])
    late["seat"] = assignment[late["seat"]]
    if delivery == "early":
        queues[late["seat"]].append(late["ticket"])
        late = None
    condition = f"{delivery}-{size}"
    key = source["id"]
    tokens = {name: build.token(f"{VERSION}/{condition}", CASES.index(key), name) for name in names}
    arm = {1: "solo", 3: "team", 9: "team9"}[size]
    result = dict(id=key, arm=arm, facet=delivery, condition=condition, real=names, tokens=tokens,
                  book=dict(source["book"]), queues=queues, late=late, batch_limits=capacity)
    assert signature(source) == signature(result)
    return result


def cases(selected: str | None = None) -> Iterator[Row]:
    originals = instances.instances("storm-team9")
    assert tuple(a["id"] for a in originals) == CASES
    for source in originals:
        if selected is None or source["id"] == selected:
            for size in SIZES:
                for timing in TIMES:
                    yield regroup(source, size, timing)


def _instruction(row: Row, seat: str) -> str:
    if row["arm"] == "solo":
        path = generate.TEMPLATE / "instructions/solo.md"
        body = path.read_text(encoding="utf-8")
        assert body.count("at most 12 items") == 1 and seat == "p1"
        body = body.replace("at most 12 items", "at most 30 items")
    else:
        body = generate.instruction(row, seat)
    assert f'at most {row["batch_limits"][seat]} items' in body
    return body + "\nTicket IDs are opaque. Only the queue that holds a ticket determines who receives it.\n"


def export(path: Path, selected: str | None) -> int:
    common = {k: (generate.TEMPLATE / k).read_text(encoding="utf-8") for k in ("world.py", "verify.py")}
    scripts = generate.policies(["oracle", "blindready", "own", "idle"])
    tasks = {}
    for row in cases(selected):
        group = row["condition"]
        name = f'parley-{group}-{row["id"]}'
        meta = dict(family=VERSION, condition=group, facet=row["facet"], arm=row["arm"], instance=row["id"],
                    workload_sha256=signature(row), oracle_reward=1.0)
        tasks[name] = build.task_files(
            name=f"muster/{name}", description="Reconcile all stock updates within a shared budget of 30 writes.",
            seats=dict.fromkeys(row["real"], True), tokens=row["tokens"],
            instructions={seat: _instruction(row, seat) for seat in row["real"]},
            world={**common, "instance.json": json.dumps(row, sort_keys=True, indent=1) + "\n"},
            verify=common["verify.py"], policies=scripts, metadata=meta, agent_timeout_sec=900,
        )
    assert len(tasks) == (6 if selected else 60)
    path.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, files in tasks.items():
        for relative, content in files.items():
            target = path / name / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(content)
            if target.suffix == ".sh":
                target.chmod(0o755)
    return len(tasks)


def _trial(row: Row, policy: api.Policy, seed: int | None) -> Row:
    order = RoundRobin() if seed is None else Seeded(seed)
    lineup = dict.fromkeys(row["real"], "candidate")
    run = episode.run(lab, row, lineup, order, zoo={"candidate": policy})
    if run.state != run.replayed or run.replayed is None:
        raise load.LabError("state disagrees with independent event replay")
    if any(e["status"] >= 500 for e in run.events):
        raise load.LabError("world error, no grade")
    return _outcome(row, run.replayed, run.rewards, len(run.order), run.ended)


def _outcome(row: Row, state: Row, rewards: Row, steps: int, ended: str) -> Row:
    actual = state["book"]
    totals = instances.deltas(_complete(row))
    assert len(totals) == 30 and all(totals.values())
    expected = {k: v + totals.get(k, 0) for k, v in row["book"].items()}
    wrong = sorted(k for k in expected if actual[k] != expected[k])
    committed = bool(rewards["ended"])
    late = bool(rewards["late_added"])
    exact = committed and not wrong
    if committed:
        assert late == bool(row["late"])
        assert rewards["reward"] == (36 - len(wrong)) / 36
    assert exact == (rewards["reward"] == 1.0)
    return dict(case=row["id"], workload=signature(row), seats=len(row["real"]), delivery=row["facet"],
                exact=exact, wrong=wrong, committed=committed, updated=late, item_score=rewards["reward"],
                stale=bool(rewards["stale"]), messages=sum(state["sent"].values()),
                steps=steps, termination=ended)


def _policy(name: str) -> api.Policy:
    policies = lab.policies()
    if name in policies:
        return policies[name]
    path, colon, fn = name.rpartition(":")
    if not colon or not fn.isidentifier() or not Path(path).is_file() or Path(path).suffix != ".py":
        raise ValueError("choose a built-in policy or a trusted path.py:function")
    candidate = getattr(load.module(Path(path).resolve(), "candidate"), fn, None)
    if not callable(candidate):
        raise ValueError("missing policy function")
    return candidate


def evaluate(policy: str, selected: str | None, seed: int | None) -> Row:
    rows = [_trial(row, _policy(policy), seed) for row in cases(selected)]
    name = policy if policy in lab.policies() else "participant"
    return _summary(rows, selected, name, "round" if seed is None else seed)


def _summary(rows: list[Row], selected: str | None, name: str, schedule: str | int) -> Row:
    pairs = []
    for size in SIZES:
        early = {r["case"]: r for r in rows if r["seats"] == size and r["delivery"] == "early"}
        late = {r["case"]: r for r in rows if r["seats"] == size and r["delivery"] == "late"}
        assert early.keys() == late.keys() and len(early) == (1 if selected else 10)
        assert all(early[k]["workload"] == late[k]["workload"] for k in early)
        pairs.append(dict(seats=size, cases=len(early), early=sum(r["exact"] for r in early.values()),
                          late=sum(r["exact"] for r in late.values()),
                          lost=[k for k in early if early[k]["exact"] and not late[k]["exact"]],
                          gained=[k for k in early if late[k]["exact"] and not early[k]["exact"]],
                          stale=sum(r["stale"] for r in late.values())))
    return dict(benchmark=VERSION, policy=name, schedule=schedule, pairs=pairs, trials=rows)


def _require(valid: object, reason: str) -> None:
    if not valid:
        raise ValueError(reason)


def _check_host(path: Path, row: Row) -> Row:
    from muster.lab.host import finished
    from muster.load import read_events

    record = finished(path)
    if record is None:
        raise ValueError(f"incomplete host trial at {path.name}")
    _require(record["family"] == VERSION and record["condition"] == row["condition"]
             and record["instance"] == row["id"] and record["attempt"] == 1, "wrong trial")
    _require(record["seats"] == row["real"] and record["exit_codes"] == dict.fromkeys(row["real"], 0)
             and record["timed_out"] == dict.fromkeys(row["real"], False), "a participant did not finish")
    raw = json.dumps(row, sort_keys=True, indent=1) + "\n"
    expected = {"instance.json": hashlib.sha256(raw.encode()).hexdigest()}
    for name in ("verify.py", "world.py", "worldkit.py"):
        parent = build.KIT if name == "worldkit.py" else generate.TEMPLATE
        expected[name] = hashlib.sha256((parent / name).read_bytes()).hexdigest()
    prompts = {k: hashlib.sha256(_instruction(row, k).encode()).hexdigest() for k in row["real"]}
    _require(record["world_sha256"] == expected and record["instruction_sha256"] == prompts, "task or prompt changed")
    events, error = read_events(path / "verifier/events.jsonl")
    if error or not events or len(events) > 30_000:
        raise ValueError("missing, malformed or oversized event log")
    _require(events[-1]["kind"] == "admin.close" and events[-1]["ok"] is True, "world did not close")
    _require(not any(e["status"] >= 500 or e["kind"] == "admin.close" for e in events[:-1]), "world error")
    scores = lab.score(events, row)
    _require({k: round(v, 6) for k, v in scores.items()} == record["rewards"]
             and record["reward"] == record["rewards"]["reward"], "recorded reward changed")
    state = lab.replay(events, row)
    return _outcome(row, state, scores, len(events) - 1 - int(scores["late_added"]), "host")


def score(path: Path, selected: str | None) -> Row:
    from muster.load import read_json

    _require(not path.is_symlink() and path.is_dir(), "expected a host output directory")
    planned = {(r["condition"], r["id"]): r for r in cases(selected)}
    trials: dict[tuple[str, str], Row] = {}
    agent = None
    for index, item in enumerate(path.iterdir()):
        _require(index < 128 and not item.is_symlink(), "too many entries or linked trial")
        if not item.is_dir() or item.name == "_incomplete":
            continue
        meta, error = read_json(item / "host.json")
        if error or not isinstance(meta, dict):
            raise ValueError("unexpected or incomplete trial directory")
        key = (meta["condition"], meta["instance"])
        _require(key in planned and key not in trials, "unexpected or duplicate trial")
        identity = tuple(meta["agent"][k] for k in ("file", "name", "about", "env_keys", "pass_env"))
        if agent is None:
            agent = identity
        _require(agent == identity, "agent label or environment keys changed")
        trials[key] = _check_host(item, planned[key])
    _require(trials.keys() == planned.keys(), f"only {len(trials)} of {len(planned)} trials found")
    return _summary([trials[key] for key in planned], selected, "host agent", "concurrent")


def text(report: Row) -> str:
    lines = [f'Policy {report["policy"]}   Exact books   Schedule {report["schedule"]}',
             "Agents    Early     Late     Lost   Gained   Stale"]
    for r in report["pairs"]:
        n = r["cases"]
        lines.append(f'{r["seats"]:>6}  {r["early"]:>5}/{n:<2} {r["late"]:>5}/{n:<2} {len(r["lost"]):>6} '
                     f'{len(r["gained"]):>8} {r["stale"]:>7}')
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Parley. Give 1, 3 and 9 agents the same stock updates and the same 30 writes.")
    parser.add_argument("--case", choices=CASES, help="one stock book instead of all ten")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--export", type=Path, help="write Harbor multi-agent tasks to a new directory")
    mode.add_argument("--score", type=Path, help="regrade one complete trusted muster host output directory")
    mode.add_argument("--policy", help="built-in name or trusted Python generator path.py:function")
    parser.add_argument("--seed", type=int, help="shuffle turn order reproducibly instead of using round robin")
    parser.add_argument("--json", action="store_true", help="include each result and mismatched item IDs")
    args = parser.parse_args(argv)
    if not __debug__:
        parser.error("assertions must be enabled")
    if args.seed is not None and not 0 <= args.seed < 2**64:
        parser.error("seed must be an unsigned 64-bit integer")
    try:
        if args.export is not None:
            if args.seed is not None or args.json:
                parser.error("export uses fixed task files and does not accept a schedule or JSON output")
            print(f"Exported {export(args.export, args.case)} tasks to {args.export}")
        else:
            if args.score is not None:
                if args.seed is not None:
                    parser.error("a replay uses the recorded order")
                results = [score(args.score, args.case)]
            else:
                policies = [args.policy] if args.policy is not None else ["oracle", "blindready"]
                results = [evaluate(k, args.case, args.seed) for k in policies]
            if args.json:
                print(json.dumps(results, sort_keys=True, allow_nan=False))
            else:
                print("Parley  •  30 items to update  •  exact books by ticket delivery time")
                print("\n\n".join(map(text, results)))
                print("Lost and gained compare late delivery with early. Stale means the late update was missed.")
                print("The built-in policies are scripted controls. Pass --policy path.py:function to evaluate your own.")
    except (KeyError, TypeError, AssertionError, IndexError, OverflowError, RecursionError):
        print("Parley could not validate the policy or trial evidence.", file=sys.stderr)
        return 2
    except (OSError, ValueError, load.LabError) as exc:
        print(f"Parley could not finish. {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
