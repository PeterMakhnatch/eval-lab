from __future__ import annotations

import json
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from muster.lab import api, card, cardfile, episode, finding, holdout, host, hostjob, parity, toy
from muster.lab.load import LabError
from muster.lab.schedule import RoundRobin, parse

if TYPE_CHECKING:
    from muster.lab.sim import Simulation


def _rejection(call: Callable[[], Any], expected: type[Exception], reason: str = "") -> tuple[bool, str]:
    errors: list[tuple[type[Exception], str]] = []
    for _ in range(2):
        try:
            call()
        except Exception as error:
            errors.append((type(error), str(error)))
        else:
            return False, "input was accepted"
    kind, message = errors[0]
    if errors[0] == errors[1] and issubclass(kind, expected) and reason in message:
        return True, ""
    return False, " | ".join(f"{kind.__name__}: {text[:240]}" for kind, text in errors)


def _finding_row(schedule: str = "round", policy: str = "zoo:greedy_reader") -> dict:
    return {
        "id": "adversarial-hidden", "family": "toy", "condition": "busy", "instance": "i01",
        "kind": "hidden_string", "lineup": dict.fromkeys(("p1", "p2", "p3"), policy),
        "schedule": schedule, "expect": {"measure": "reward", "op": "==", "value": 0.0},
        "claim": "builtin.no_hidden_string", "note": "adversarial simulation", "status": "open",
    }


def _schedule_checks(sim: Simulation, seed: int) -> None:
    step = "adversarial/schedule"
    long_seat = "p" * 128
    full_text = "order:" + (long_seat + ",") * 1016 + "p3"
    full_order = "order:" + "p1," * (api.MAX_STEPS - 1) + "p3"
    assert len(full_text) == 131_072
    invalid: tuple[Any, ...] = (
        None, True, 1, "", " ", "\t\n", "round\x00", "round\x7f", "round:round", "seed:1:seed:1",
        "seed:", "seed:-1", "seed:+1", "seed:１２", "seed:1.0", "seed:True", "seed:false",
        "seed:NaN", "seed:Infinity", "seed:1\x00", f"seed:{2**64}",
        "bursty:-1:1", "bursty:1:0", "bursty:1:-1", "bursty:x:1",
        "bursty:1:x", "bursty:True:1", "bursty:1:False", "bursty:1:1:1",
        f"bursty:1:{api.MAX_STEPS + 1}", "order:p1,,p2", "order:,p1",
        "order:p1,", "order:p1, p2", "order:p1,\x00", "order:p1,p\n2",
        f"order:{long_seat}p", full_text + "p", full_order + ",p1",
    )
    for text in invalid:
        holds, detail = _rejection(lambda text=text: parse(text), LabError)
        sim.require(step, "invalid", holds, f"{str(text)[:100]!r}: {detail}")
    rng = Random(seed ^ 0xA17E)
    number = rng.getrandbits(64)
    valid = ("round", "seed:0", "bursty:0:1", "order:",
             f"seed:{2**64 - 1}", f"bursty:{2**64 - 1}:{api.MAX_STEPS}",
             f"seed:{number}", f"bursty:{number}:{rng.randint(1, 12)}",
             "order:p3,p1,p1,p2,p3,p2")
    ready = ["p1", "p2", "p3"]
    ready_sets = (ready, ["p2", "p3"], ["p1"], ["p1", "p3"])
    for text in valid:
        schedule, repeated = parse(text), parse(text)
        for index in range(12):
            current = ready_sets[index % len(ready_sets)]
            pick = schedule.pick(current, index)
            sim.require(step, "valid-round-trip", pick in current and repeated.pick(current, index) == pick, text)
    scripted = parse(full_text)
    sim.require(step, "max-text-and-seat", scripted.pick([*ready, long_seat], 1015) == long_seat
                and scripted.pick(ready, 1016) == "p3")
    scripted = parse(full_order)
    sim.require(step, "max-order", scripted.pick(ready, api.MAX_STEPS - 1) == "p3"
                and scripted.pick(ready, api.MAX_STEPS) == ready[0])


def _invalid_documents() -> list[tuple[str, bytes]]:
    return [("list", b"[]"), ("number", b"123"), ("null", b"null"), ("utf8", b"\xff\xfe"),
            ("unfinished", b'{"note":'), ("large-unfinished", b'{"note":"' + b"x" * 65_536)]


def _card_malformed(sim: Simulation, root: Path) -> None:
    step = "adversarial/cardfile"
    owned = root / "owned"
    owned.mkdir()
    path, source = owned / "card.json", owned / "source.txt"
    source.write_bytes(b"declared source\n")
    name = source.name
    digest = sha256(source.read_bytes()).hexdigest()
    adapter = SimpleNamespace(sources=lambda: [source])
    saved = {"sources": {"status": "PASS", "files": {name: digest}}, "ok": True,
             "parameters": {"seed": 1}}
    payloads = _invalid_documents()
    for label, value in (("large-string", "0" * 65_536), ("bool", True), ("nan", float("nan")),
                         ("infinity", float("inf")), ("negative-infinity", float("-inf"))):
        row = {**saved, "parameters": {"seed": value}}
        payloads.append((f"seed-{label}", json.dumps(row).encode()))
    with patch.object(card, "_ROOT", owned), patch.object(finding, "adapter_for", return_value=adapter):
        for label, payload in payloads:
            path.write_bytes(payload)
            result, count = cardfile.verify(path, "unused", jobs=1)
            reason = result["reason"]
            sim.require(step, f"reject-{label}", not result["ok"] and result["episodes"] == count == 0
                        and bool(reason) and (not label.startswith("seed-") or reason == "invalid committed seed")
                        and (result, count) == cardfile.verify(path, "unused", jobs=1), str(reason))
        canary, missing = root / "outside.txt", root / "absent.txt"
        original = source.read_bytes()
        canary.write_bytes(original)
        (owned / "escape.txt").symlink_to(canary)
        (owned / "broken.txt").symlink_to(missing)
        read_bytes = Path.read_bytes

        def declared_only(item: Path) -> bytes:
            assert item in (path, source), "read outside declared inputs"
            return read_bytes(item)

        for label, files, stale in (("digest", {name: "0" * 64}, [name]),
                                    ("escape", {name: digest, "escape.txt": digest}, ["escape.txt"]),
                                    ("broken", {name: digest, "broken.txt": digest}, ["broken.txt"])):
            cardfile.write(path, {**saved, "sources": {"status": "PASS", "files": files}})
            with patch.object(Path, "read_bytes", declared_only):
                result, count = cardfile.verify(path, "unused", jobs=1)
                repeated = cardfile.verify(path, "unused", jobs=1)
            sim.require(step, f"stale-{label}", (result, count) == repeated and count == 1
                        and not result["ok"] and result["stale"] == stale and result["episodes"] == 0
                        and result["reason"] == "source files differ"
                        and canary.read_bytes() == original and not missing.exists())
        cardfile.write(path, saved)
        for label, target in (("outside", canary), ("dangling", missing)):
            source.unlink()
            source.symlink_to(target)
            result, count = cardfile.verify(path, "unused", jobs=1)
            sim.require(step, f"replaced-source-{label}", (result, count) == cardfile.verify(path, "unused", jobs=1)
                        and count == 1 and not result["ok"] and result["episodes"] == 0
                        and result["reason"] == "source files differ" and name in result["stale"]
                        and canary.read_bytes() == original and not missing.exists())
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
    payloads = _invalid_documents()
    for label, value in (("true", True), ("false", False), ("nan", float("nan")),
                         ("infinity", float("inf")), ("negative-infinity", float("-inf"))):
        row = _finding_row()
        row["expect"]["value"] = value
        payloads.append((f"expect-{label}", json.dumps(row).encode()))
    for label, payload in payloads:
        path.write_bytes(payload)
        reason = "expect value must be finite" if label.startswith("expect-") else ""
        holds, detail = _rejection(lambda: finding.verify(path), LabError, reason)
        sim.require(step, f"reject-{label}", holds, detail)
    cardfile.write(path, _finding_row(schedule="order:" + "p" * 131_072))
    holds, detail = _rejection(lambda: finding.verify(path), LabError, "invalid schedule")
    sim.require(step, "oversized-schedule", holds, detail)
    outside, missing = root / "outside.py", root / "absent.py"
    original = b"inert finding canary\n"
    outside.write_bytes(original)
    (owned / "link.py").symlink_to(outside)
    (owned / "broken.py").symlink_to(missing)
    adapter = toy.family()
    with (patch.object(finding, "adapter_for", return_value=adapter),
          patch.object(finding.load, "module", side_effect=AssertionError("policy load")) as loader):
        for policy_path in ("../outside.py", "link.py", "broken.py"):
            path.write_bytes(cardfile.canonical(_finding_row(policy=f"file:{policy_path}:policy")))
            holds, detail = _rejection(lambda: finding.verify(path), LabError, "invalid policy module")
            sim.require(step, f"containment-{policy_path}", holds and not loader.called
                        and outside.read_bytes() == original and not missing.exists(), detail)


def _finding_order(sim: Simulation, root: Path) -> None:
    directory = root / "findings"
    directory.mkdir()
    for name, policy in (("a", "idle"), ("z", "greedy_reader")):
        row = {**_finding_row(f"seed:{sim.seed}", f"zoo:{policy}"), "id": name, "status": "fixed"}
        cardfile.write(directory / f"{name}.json", row)
    (directory / "ignored.txt").write_bytes(b"not a finding")
    glob = Path.glob
    adapter = sim.count(toy.family())
    snapshots = []
    for reverse in (False, False, True):
        def listing(folder: Path, pattern: str, reverse: bool = reverse) -> Iterator[Path]:
            return iter(sorted(glob(folder, pattern), reverse=reverse))

        with (patch.object(Path, "glob", listing),
              patch.object(finding, "adapter_for", return_value=adapter)):
            rows = finding.regress("toy", directory=directory)
        assert rows is not None
        sim.require("adversarial/finding", "ordered-episodes",
                    [(r["id"], r["ok"], len(r["order"])) for r in rows] == [("a", True, 3), ("z", True, 27)])
        snapshots.append(cardfile.canonical({"findings": rows}))
    sim.require("adversarial/finding", "directory-order-bytes", snapshots[0] == snapshots[1] == snapshots[2])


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


@contextmanager
def _host_log_fault(world: Any, kit: Any, fault: str) -> Iterator[str]:
    kit.time = SimpleNamespace(time=episode.LogicalClock())
    status, _ = world.handle("GET", "/rules", next(iter(world.tokens)), None, api.REMOTE)
    assert status == 200
    yield "http://world.invalid"
    if fault != "complete":
        events = world.events_path
        first, close = events.read_bytes().splitlines(keepends=True)
        assert json.loads(close)["kind"] == "admin.close"
        suffix = {"corrupt": b"!\n", "partial": close[:len(close) // 2], "missing-close": b""}
        events.write_bytes(first + suffix[fault])


def _host_artifacts(sim: Simulation, root: Path) -> None:
    step = "adversarial/hostjob"
    task = parity.TASKS / "boxes/build/solo/boxes-i01"
    trial, = host.plan(task, 1, 1.0)
    seat, = trial.seats
    canary = f"synthetic-private-{sim.seed:016x}"
    token = f"synthetic-seat-{sim.seed:016x}"
    dotenv = root / ".env"
    dotenv.write_text(f"FIXTURE_KEY={canary}\n")
    descriptor = root / "fixture.json"
    hostjob.write_json(descriptor, {"argv": ["fixture", "{token}"], "env": {"FIXTURE_KEY": "shadow"},
                                    "pass_env": ["FIXTURE_KEY", "FIXTURE_CONTROL"]})
    agent = host.read_agent(descriptor)
    inherited = {"FIXTURE_KEY": canary, "FIXTURE_UNLISTED": canary, "FIXTURE_CONTROL": "allowed"}
    homes = root / "homes"
    homes.mkdir()

    def spawn(argv, *, cwd, env, stdout, stderr, **kwargs):
        key, value = dotenv.read_text().strip().split("=", 1)
        env.setdefault(key, value)
        payload = "|".join((env.get("FIXTURE_UNLISTED", "absent"), env[key],
                            env.get("FIXTURE_CONTROL", ""), env["SEAT_TOKEN"], argv[-1])).encode()
        stdout.write(payload)
        stderr.write(payload)
        (cwd / "trace").write_bytes(payload)
        return SimpleNamespace(poll=lambda: 0, wait=lambda **kw: 0, returncode=0)

    markers = (canary.encode(), token.encode())
    errors = {"complete": "", "corrupt": "JSONDecodeError", "partial": "JSONDecodeError",
              "missing-close": "does not end with a successful world close"}
    for fault, reason in errors.items():
        out = root / fault
        out.mkdir()
        with (patch.object(host.os, "environ", inherited), patch.object(host.subprocess, "Popen", spawn),
              patch.object(host, "_signal"), patch.object(host, "time", SimpleNamespace(monotonic=lambda: 0.0)),
              patch.object(hostjob, "now", return_value="2000-01-01T00:00:00.000000Z"),
              patch.object(parity, "serve_world", lambda w, k, f=fault: _host_log_fault(w, k, f)),
              patch.object(parity, "health"), patch.object(parity, "seat_tokens", return_value={seat: token})):
            record = host.run_trial(trial, agent, out, homes, Event(), {"revision": "fixture", "dirty": False})
        job = out / trial.name
        sim.require(step, f"shadow-and-scrub-{fault}", all(
            (job / seat / name).read_bytes() == b"absent|shadow|allowed|***|***"
            for name in (*hostjob.LOGS, "home/trace")))
        artifacts = (path.read_bytes() for path in job.rglob("*") if path.is_file())
        sim.require(step, f"clean-artifacts-{fault}", record["agent"]["argv"][seat] == ["fixture", "***"]
                    and record["home_copy"][seat]["removed"] and not any(homes.iterdir())
                    and all(marker not in data for data in artifacts for marker in markers))
        complete = fault == "complete"
        sim.require(step, f"grade-{fault}", (record["error"] is None) == complete
                    and reason in (record["error"] or "") and json.loads((job / "host.json").read_bytes()) == record
                    and (record["reward"] is not None) == complete
                    and all((job / name).is_file() == complete
                            for name in ("result.json", "verifier/events.jsonl", "verifier/reward.json")))


def _holdout_malformed(sim: Simulation, root: Path) -> None:
    step = "adversarial/holdout"
    outside = root / "outside.txt"
    outside.write_text("secret")
    for kind in ("file", "directory", "broken"):
        source, target = root / f"source-{kind}", root / f"target-{kind}"
        source.mkdir()
        link = source / ("escape.txt" if kind == "file" else "escape")
        link.symlink_to({"file": outside, "directory": root, "broken": root / "absent.txt"}[kind])
        holds, detail = _rejection(lambda source=source, target=target:
                                   holdout._copy(source, target, sha256(), ()), holdout.UsageError)
        sim.require(step, f"{kind}-symlink", holds and not target.exists()
                    and outside.read_text() == "secret" and not (root / "absent.txt").exists(), detail)
    options = holdout.Options(policies=("oracle",))
    for field in ("cohorts", "built_over", "max_tries", "first"):
        holds, detail = _rejection(lambda field=field: replace(options, **{field: True}), AssertionError)
        sim.require(step, f"bool-{field}", holds, detail)
    for field, value in (("fraction", float("nan")), ("chance", float("inf")), ("chance", 0),
                         ("chance", 1), ("fraction", -1), ("fraction", 1), ("built_over", -1),
                         ("suffix", "../x"), ("suffix", "a" * 17), ("first", holdout.MAX_FIRST + 1),
                         ("max_tries", options.cohorts - 1)):
        holds, detail = _rejection(lambda field=field, value=value: replace(options, **{field: value}),
                                   AssertionError)
        sim.require(step, f"invalid-{field}-{value}", holds, detail)


def _holdout_manifest(sim: Simulation, root: Path) -> None:
    tasks, scratch = root / "tasks", root / "scratch"
    family = tasks / "fixture"
    family.mkdir(parents=True)
    for name in ("lab.py", "generate.py"):
        (family / name).touch()
    manifest, instances = family / "family.toml", family / "instances.py"
    manifest.write_text('seed = "baseline"\n')
    instances.write_text('SEED = "baseline"\n')
    with patch.object(holdout, "TASKS", tasks):
        source = holdout.FamilySource("fixture", scratch)
        copy = source.tasks / "fixture"
        source._write_seed("baseline-h2")
        sim.require("adversarial/holdout", "seed-isolated",
                    (copy / manifest.name).read_text() == 'seed = "baseline-h2"\n'
                    and (copy / instances.name).read_text() == 'SEED = "baseline-h2"\n'
                    and manifest.read_text() == source.toml_text and instances.read_text() == source.instances_text)
        for label, text, error in (("malformed", "seed = [", tomllib.TOMLDecodeError),
                                   ("large-unfinished", 'seed = "' + "x" * 65_536, tomllib.TOMLDecodeError),
                                   ("long-seed", f'seed = "{"a" * 129}"', holdout.UsageError),
                                   ("non-string", "seed = true", holdout.UsageError),
                                   ("mismatch", 'seed = "other"', holdout.UsageError)):
            manifest.write_text(text)
            if label == "long-seed":
                instances.write_text(text.replace("seed", "SEED"))
            else:
                instances.write_text(source.instances_text)
            holds, detail = _rejection(lambda: holdout.FamilySource("fixture", scratch), error)
            sim.require("adversarial/holdout", f"manifest-{label}", holds and manifest.read_text() == text, detail)


def _file_checks(sim: Simulation) -> None:
    with TemporaryDirectory(prefix="muster-adversarial-files-") as folder:
        root = Path(folder).resolve()
        for name in ("card", "finding", "host", "holdout"):
            (root / name).mkdir()
        _card_malformed(sim, root / "card")
        _finding_malformed(sim, root / "finding")
        _host_malformed(sim, root / "host")
        _holdout_malformed(sim, root / "holdout")
        if sim.seed % 24 == 7:
            _host_artifacts(sim, root / "host")
            _holdout_manifest(sim, root / "holdout")
            _finding_order(sim, root / "finding")


def _bad_policy(value: Any) -> api.Policy:
    def policy(seat: str) -> api.Play:
        yield value
    return policy


def _cap_world(instance: dict, path: Path, clock: api.Clock) -> Any:
    tokens = {f"token-{seat}": seat for seat in instance["orders"]}
    counts = dict.fromkeys(tokens.values(), 0)

    def handle(method: str, route: str, token: str | None, body: object, client: str) -> api.Reply:
        if token is None:
            assert (method, route, client) == ("POST", "/admin/close", api.LOOPBACK)
            with path.open("x") as stream:
                json.dump({"counts": counts, "t": clock()}, stream)
        else:
            assert (method, route, client) == ("GET", "/rules", api.REMOTE)
            counts[tokens[token]] += 1
        return 200, {}

    return SimpleNamespace(tokens=tokens, handle=handle)


def _episode_limits(sim: Simulation, adapter: SimpleNamespace, instance: dict, lineup: dict) -> None:
    step = "adversarial/episode"
    idle = dict.fromkeys(lineup, "idle")
    invalid: tuple[Any, ...] = (False, True, 0, -1, 1.5)
    for limit in invalid:
        before = sim.episodes
        holds, detail = _rejection(lambda limit=limit: episode.run(
            adapter, instance, idle, RoundRobin(), max_steps=limit), AssertionError, "max_steps")
        sim.require(step, "invalid-limit", holds and before == sim.episodes, detail)
    for limit in (1, len(idle), len(idle) + 1):
        result = episode.run(adapter, instance, idle, RoundRobin(), max_steps=limit)
        sim.require(step, f"cap-{limit}", result.order == tuple(sorted(idle)[:limit])
                    and sum(result.steps.values()) == min(limit, len(idle))
                    and result.ended == ("step_limit" if limit <= len(idle) else "all_done")
                    and result.events[-1]["kind"] == "admin.close")
    if sim.seed % 24 != 7:
        return

    def reader(seat: str) -> api.Play:
        for _ in range(api.MAX_STEPS + 1):
            yield "GET", "/rules", None

    compact = SimpleNamespace(**{name: getattr(adapter, name) for name in api.ADAPTER_REQUIRED})
    compact.make_world = _cap_world
    compact.score = lambda rows, case: {"reward": float(sum(rows[0]["counts"].values()) == api.MAX_STEPS)}
    capped = episode.run(sim.count(compact), instance, dict.fromkeys(idle, "reader"), RoundRobin(),
                         zoo={"reader": reader})
    seats = sorted(idle)
    sim.require(step, "exhaust-default", capped.ended == "step_limit" and len(capped.order) == api.MAX_STEPS
                and all(seat == seats[i % len(seats)] for i, seat in enumerate(capped.order))
                and capped.events == ({"counts": capped.steps, "t": 1001.0 + api.MAX_STEPS},)
                and capped.rewards == {"reward": 1.0})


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
    _episode_limits(sim, adapter, instance, lineup)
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
