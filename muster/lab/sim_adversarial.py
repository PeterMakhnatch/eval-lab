from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from muster.lab import api, cardfile, episode, finding, holdout, hostjob, toy
from muster.lab.load import LabError
from muster.lab.schedule import RoundRobin, parse

if TYPE_CHECKING:
    from muster.lab.sim import Simulation


def _rejection(call: Callable[[], Any], expected: type[Exception]) -> tuple[bool, str]:
    errors: list[Exception] = []
    for _ in range(2):
        try:
            call()
        except Exception as error:
            errors.append(error)
        else:
            return False, "input was accepted"
    same = (all(isinstance(error, expected) for error in errors)
            and type(errors[0]) is type(errors[1]) and str(errors[0]) == str(errors[1]))
    return same, " | ".join(f"{type(error).__name__}: {error}" for error in errors)


def _finding_row(schedule: str = "round", policy: str = "zoo:greedy_reader") -> dict:
    return {
        "id": "adversarial-hidden", "family": "toy", "condition": "busy", "instance": "i01",
        "kind": "hidden_string", "lineup": dict.fromkeys(("p1", "p2", "p3"), policy),
        "schedule": schedule, "expect": {"measure": "reward", "op": "==", "value": 0.0},
        "claim": "builtin.no_hidden_string", "note": "adversarial simulation", "status": "open",
    }


def _schedule_checks(sim: Simulation, seed: int) -> None:
    step = "adversarial/schedule"
    invalid = (
        "", " ", "\t\n", "round\x00", "round\x7f", "round:round", "seed:1:seed:1",
        "seed:", "seed:-1", "seed:1.0", "seed:True", "seed:false",
        "seed:NaN", "seed:Infinity", "seed:1\x00", f"seed:{2**64}",
        "bursty:-1:1", "bursty:1:0", "bursty:1:-1", "bursty:x:1",
        "bursty:1:x", "bursty:True:1", "bursty:1:False", "bursty:1:1:1",
        f"bursty:1:{api.MAX_STEPS + 1}", "order:p1,,p2", "order:,p1",
        "order:p1,", "order:p1, p2", "order:p1,\x00", "order:p1,p\n2",
        "order:" + "p" * 131_073, "order:" + ",".join(["p1"] * (api.MAX_STEPS + 1)),
    )
    for text in invalid:
        holds, detail = _rejection(lambda text=text: parse(text), ValueError)
        sim.require(step, "invalid", holds, f"{text[:100]!r}: {detail}")
    rng = Random(seed ^ 0xA17E)
    number = rng.getrandbits(64)
    valid = ("round", "seed:0", "bursty:0:1", "order:",
             f"seed:{number}", f"bursty:{number}:{rng.randint(1, 12)}",
             "order:p3,p1,p1,p2,p3,p2")
    ready = ["p1", "p2", "p3"]
    for text in valid:
        first = [parse(text).pick(ready, 0) for _ in range(1)]
        schedule = parse(text)
        repeated = parse(text)
        picks = [schedule.pick(ready, index) for index in range(48)]
        replay = [repeated.pick(ready, index) for index in range(48)]
        sim.require(step, "valid-round-trip", picks == replay and all(pick in ready for pick in picks),
                    f"{text}: {picks} != {replay}")
        sim.require(step, "bounded-picks", len(first) == 1 and len(picks) == 48)


def _card_malformed(sim: Simulation, root: Path) -> None:
    step = "adversarial/cardfile"
    path = root / "card.json"
    source = Path(__file__)
    name = "muster/lab/sim_adversarial.py"
    digest = sha256(source.read_bytes()).hexdigest()
    adapter = SimpleNamespace(sources=lambda: [source])
    saved = {"sources": {"status": "PASS", "files": {name: digest}}, "ok": True,
             "parameters": {"seed": 1}}
    payloads = [("list", b"[]"), ("number", b"123"), ("null", b"null"), ("utf8", b"\xff\xfe")]
    for label, value in (("bool", True), ("nan", float("nan")),
                         ("infinity", float("inf")), ("negative-infinity", float("-inf"))):
        row = {**saved, "parameters": {"seed": value}}
        payloads.append((label, json.dumps(row).encode()))
    with patch.object(finding, "adapter_for", return_value=adapter):
        for label, payload in payloads:
            path.write_bytes(payload)
            result, _ = cardfile.verify(path, "unused", jobs=1)
            repeated, _ = cardfile.verify(path, "unused", jobs=1)
            sim.require(step, f"reject-{label}", not result["ok"] and result == repeated,
                        str(result["reason"]))
    for label, value in (("nan", float("nan")), ("infinity", float("inf"))):
        target = root / f"canonical-{label}.json"
        holds, detail = _rejection(lambda target=target, value=value: cardfile.write(target, {"x": value}),
                                   ValueError)
        sim.require(step, f"canonical-{label}", holds and not target.exists(), detail)


def _finding_malformed(sim: Simulation, root: Path) -> None:
    step = "adversarial/finding"
    owned = root / "owned"
    owned.mkdir()
    path = owned / "finding.json"
    payloads = [("list", b"[]"), ("number", b"123"), ("null", b"null"), ("utf8", b"\xff\xfe")]
    for label, value in (("bool", True), ("nan", float("nan")), ("infinity", float("inf"))):
        row = _finding_row()
        row["expect"]["value"] = value
        payloads.append((label, json.dumps(row).encode()))
    for label, payload in payloads:
        path.write_bytes(payload)
        holds, detail = _rejection(lambda: finding.verify(path), LabError)
        sim.require(step, f"reject-{label}", holds, detail)
    marker = root / "escaped-policy-loaded"
    outside = root / "outside.py"
    outside.write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('loaded')\n"
        "def policy(seat):\n    yield 'GET', '/rules', None\n"
    )
    (owned / "link.py").symlink_to(outside)
    original = outside.read_bytes()
    for policy_path in ("../outside.py", "link.py"):
        row = _finding_row(policy=f"file:{policy_path}:policy")
        path.write_text(json.dumps(row))
        holds, detail = _rejection(lambda: finding.verify(path), LabError)
        sim.require(step, "containment", holds and not marker.exists() and outside.read_bytes() == original,
                    f"{policy_path}: {detail}")


def _seat_task(root: Path) -> tuple[Path, Path]:
    task = root / "task"
    workspace = task / "environment/seat_p1/workspace"
    workspace.mkdir(parents=True)
    (workspace / "ok.txt").write_text("owned")
    (workspace.parent / "Dockerfile").write_text(
        "COPY --chown=agent:agent workspace/ /home/agent/workspace/\n"
    )
    return task, root / "home"


def _host_malformed(sim: Simulation, root: Path) -> None:
    step = "adversarial/hostjob"
    outside = root / "outside"
    outside.write_text("COPY --chown=agent:agent workspace/ /home/agent/workspace/\n")
    task, home = _seat_task(root / "docker-link")
    (task / "environment/seat_p1/Dockerfile").unlink()
    (task / "environment/seat_p1/Dockerfile").symlink_to(outside)
    holds, detail = _rejection(lambda: hostjob._seat_files(task, "p1", home), ValueError)
    sim.require(step, "dockerfile-symlink", holds and not home.exists(), detail)
    task, home = _seat_task(root / "entry-link")
    (task / "environment/seat_p1/workspace/escape.txt").symlink_to(outside)
    holds, detail = _rejection(lambda: hostjob._seat_files(task, "p1", home), ValueError)
    sim.require(step, "workspace-symlink", holds, detail)
    task, home = _seat_task(root / "traversal")
    (task / "environment/seat_p1/Dockerfile").write_text("COPY ../outside /home/agent/workspace/\n")
    holds, detail = _rejection(lambda: hostjob._seat_files(task, "p1", home), ValueError)
    sim.require(step, "parent-traversal", holds and not home.exists(), detail)
    sim.require(step, "outside-unchanged", outside.read_bytes().startswith(b"COPY"))
    victim = root / "victim.txt"
    victim.write_text("safe")
    record = root / "record.json"
    (root / ".record.json.tmp").symlink_to(victim)
    holds, detail = _rejection(lambda: hostjob.write_json(record, {"ok": True}), OSError)
    sim.require(step, "temporary-symlink", holds and victim.read_text() == "safe", detail)
    log = root / "agent.stdout"
    log.write_text("token")
    (root / ".agent.stdout.masking").symlink_to(victim)
    holds, detail = _rejection(lambda: hostjob.mask_file(log, ["token"]), OSError)
    sim.require(step, "mask-temporary-symlink", holds and victim.read_text() == "safe", detail)
    home_tree = root / "home-tree/nested"
    home_tree.mkdir(parents=True)
    (home_tree / "log.txt").write_text("token")
    target = root / "collected"
    external = root / "external-target"
    target.mkdir()
    external.mkdir()
    (target / "nested").symlink_to(external, target_is_directory=True)
    copied = hostjob.collect_home(home_tree.parent, target, ["token"])
    sim.require(step, "target-symlink", copied["truncated"] and not (external / "log.txt").exists())
    for label, value in (("nan", float("nan")), ("infinity", float("inf"))):
        output = root / f"nonfinite-{label}.json"
        holds, detail = _rejection(lambda output=output, value=value:
                                   hostjob.write_json(output, {"value": value}), ValueError)
        temporary = output.with_name(f".{output.name}.tmp")
        sim.require(step, f"nonfinite-{label}", holds and not output.exists() and not temporary.exists(), detail)


def _holdout_malformed(sim: Simulation, root: Path) -> None:
    step = "adversarial/holdout"
    outside = root / "outside.txt"
    outside.write_text("secret")
    for kind in ("file", "directory"):
        source, target = root / f"source-{kind}", root / f"target-{kind}"
        source.mkdir()
        link = source / ("escape.txt" if kind == "file" else "escape")
        link.symlink_to(outside if kind == "file" else root)
        holds, detail = _rejection(lambda source=source, target=target:
                                   holdout._copy(source, target, sha256(), ()), holdout.UsageError)
        sim.require(step, f"{kind}-symlink", holds and not target.exists(), detail)
    options = holdout.Options(policies=("oracle",))
    for field in ("cohorts", "built_over", "max_tries", "first"):
        holds, detail = _rejection(lambda field=field: replace(options, **{field: True}), AssertionError)
        sim.require(step, f"bool-{field}", holds, detail)
    for field, value in (("fraction", float("nan")), ("chance", float("inf"))):
        holds, detail = _rejection(lambda field=field, value=value: replace(options, **{field: value}),
                                   AssertionError)
        sim.require(step, f"nonfinite-{field}", holds, detail)


def _file_checks(sim: Simulation) -> None:
    with TemporaryDirectory(prefix="muster-adversarial-files-") as folder:
        root = Path(folder)
        for name in ("card", "finding", "host", "holdout"):
            (root / name).mkdir()
        _card_malformed(sim, root / "card")
        _finding_malformed(sim, root / "finding")
        _host_malformed(sim, root / "host")
        _holdout_malformed(sim, root / "holdout")


def _bad_policy(value: Any) -> api.Policy:
    def policy(seat: str) -> api.Play:
        yield value
    return policy


def _episode_checks(sim: Simulation, seed: int) -> None:
    step = "adversarial/episode"
    rng = Random(seed ^ 0xE915)
    adapter = sim.count(toy.family())
    instance = rng.choice(adapter.instances("busy"))
    secret = instance["secret"]
    schedule = f"seed:{rng.getrandbits(63) + 1}"
    lineup = dict.fromkeys(adapter.seats(instance), "greedy_reader")
    first = episode.run(adapter, instance, lineup, parse(schedule))
    second = episode.run(adapter, instance, lineup, parse(schedule))
    sim.require(step, "canonical-repeat",
                cardfile.canonical(asdict(first)) == cardfile.canonical(asdict(second)))
    sim.require(step, "hidden-responses", all(
        secret not in json.dumps(event["response"]) for result in (first, second)
        for event in result.events if event["seat"] is not None
    ))
    refused = episode.run(adapter, instance, dict.fromkeys(lineup, "refused_exact"), RoundRobin())
    sim.require(step, "refused-state", refused.state == refused.replayed == {"value": 0, "version": 0}
                and any(event["kind"] == "set" and not event["ok"] for event in refused.events))
    with TemporaryDirectory(prefix="muster-adversarial-episode-") as folder:
        path = Path(folder) / "finding.json"
        row = _finding_row(schedule)
        row["instance"] = instance["id"]
        path.write_text(json.dumps(row))
        output = finding.verify(path)
        sim.episodes += 1
        sim.require(step, "hidden-finding", output["verdict"] == "NOT_REPRODUCED"
                    and output["event"] is None and secret not in json.dumps(output))
        malformed = (("GET", "rules", None), ("DELETE", "/rules", None),
                     ("POST", "/set", []), ("GET", "/rules"))
        for value in malformed:
            zoo = {"bad": _bad_policy(value)}
            holds, detail = _rejection(lambda value=value, zoo=zoo: episode.run(
                adapter, instance, dict.fromkeys(lineup, "bad"), RoundRobin(), zoo=zoo), AssertionError)
            sim.require(step, "malformed-request", holds, f"{value!r}: {detail}")
        spoofed = {"p1": "idle", "p2": "idle", "intruder": "idle"}
        holds, detail = _rejection(lambda: episode.run(
            adapter, instance, spoofed, RoundRobin()), AssertionError)
        sim.require(step, "unknown-lineup-seat", holds, detail)
        events_path = Path(folder) / "direct.jsonl"
        direct = toy.family()
        world = direct.make_world(instance, events_path, episode.LogicalClock())
        sim.episodes += 1
        token = next(token for token, seat in world.tokens.items() if seat == "p1")
        unknown = world.handle("GET", "/orders", "spoofed-token", None, api.REMOTE)
        identity = world.handle("GET", "/rules", token, None, api.REMOTE)
        bad_body = world.handle("POST", "/set", token, [], api.REMOTE)
        state = direct.state(world)
        closed = world.handle("POST", "/admin/close", None, {}, api.LOOPBACK)
        events = [json.loads(line) for line in events_path.read_text().splitlines()]
        sim.require(step, "spoof-and-malformed-world", unknown[0] == 401 and identity[0] == 200
                    and identity[1]["you"] == "p1" and bad_body[0] == 400 and closed[0] == 200)
        sim.require(step, "direct-replay", state == direct.replay(events, instance)
                    == {"value": 0, "version": 0})
        sim.require(step, "direct-hidden", all(secret not in json.dumps(reply[1])
                                               for reply in (unknown, identity, bad_body, closed)))


def check(sim: Simulation, seed: int) -> None:
    assert 0 <= seed <= 2**64 - 1
    with sim.measure("adversarial"):
        _schedule_checks(sim, seed)
        _file_checks(sim)
        _episode_checks(sim, seed)
