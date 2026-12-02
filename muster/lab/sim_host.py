from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from muster import cli
from muster.commands import events as events_command
from muster.commands import regrade as regrade_command
from muster.lab import contrast, episode, host, hostjob, load, parity
from muster.lab.schedule import RoundRobin
from muster.load import read_json

HOST_SEED = 0
FAMILIES = {
    "depot": (("storm-probe", "calm-guard", "skew-solo"), "calm-team"),
    "dossier": (("share-probe", "gone-reader", "mix-solo"), "scarce-team"),
    "inquiry": (("plain-probe", "month-fields"), "range-flagged"),
}
INSTANCES = 10
CONCURRENCY = 6
TIMEOUT_SEC = 1.0
STOP_LIMIT_SEC = 12.0
TEAM_KEYS = ("reward", "focal", "register_sufficient")
REVISION = {"revision": "simulated", "dirty": False}
SLEEPER = ["bash", "-c", "sleep 1000 & echo $! > {seatdir}/child.pid; echo $$ > {seatdir}/agent.pid; wait"]
MAX_OUTPUT_ENTRIES = 16_384
ARTIFACT_WRITER = '''import json, os, sys
from pathlib import Path
seat = os.environ["SEAT"]
own = os.environ["SEAT_TOKEN"]
peer_seat, peer = json.loads(os.environ["SIM_PEERS"])[seat]
assert own == sys.argv[1] and own != peer
nested = Path("nested/private")
nested.mkdir(parents=True)
sentinel = Path(os.environ["SIM_SENTINEL"])
link = nested / "outside-link"
link.symlink_to(sentinel)
assert link.is_symlink() and link.readlink() == sentinel
for channel in ("stdout", "stderr", "first.txt", "second.txt"):
    text = f"{seat}/{channel}/own={own}\\n{seat}/{channel}/peer/{peer_seat}={peer}\\n"
    if channel == "stdout":
        sys.stdout.write(text)
    elif channel == "stderr":
        sys.stderr.write(text)
    else:
        (nested / channel).write_text(text)
Path("where.txt").write_text(str(Path.cwd()))
sys.exit(3 if seat == os.environ["SIM_FAIL_SEAT"] else 0)
'''


def _agent(directory: Path, name: str, argv: list[str], env: dict[str, str] | None = None) -> host.Agent:
    path = directory / f"{name}.json"
    path.write_text(json.dumps({"about": name, "argv": argv, "env": env or {}}), encoding="utf-8")
    return host.read_agent(path)


def _cases(rng: Random) -> list[tuple[str, str, str]]:
    cases = []
    for family, (single, team) in FAMILIES.items():
        instance = f"i{rng.randrange(1, INSTANCES + 1):02d}"
        cases.append((family, rng.choice(single), instance))
        cases.append((family, team, instance))
    return cases


def _expected(adapters: dict[str, Any], family: str, task: Path, policy: str) -> dict[str, float]:
    assert family in FAMILIES
    if family not in adapters:
        adapters[family] = load.family(family)
    adapter, chosen = adapters[family], parity.packaged_instance(task)
    lineup = dict.fromkeys(adapter.seats(chosen), policy)
    result = episode.run(adapter, chosen, lineup, RoundRobin())
    assert result.ended == "all_done"
    return {key: round(float(value), 6) for key, value in result.rewards.items()}


def _trials(cases: list[tuple[str, str, str]], timeout: float | None) -> list[host.Trial]:
    trials = []
    for family, condition, instance in cases:
        task = parity.TASKS / family / "build" / condition / f"{family}-{instance}"
        trials.extend(host.plan(task, 1, timeout))
    return trials


def _quiet(*args: str) -> tuple[int, str]:
    stdout = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
        status = cli.main(list(args))
    return status, stdout.getvalue()


def _entries(root: Path) -> Iterator[Path]:
    for index, path in enumerate(root.rglob("*"), 1):
        assert index <= MAX_OUTPUT_ENTRIES
        yield path


def _leaked(root: Path, needles: set[bytes]) -> list[str]:
    assert needles and all(needles)
    leaked = []
    for path in _entries(root):
        relative = path.relative_to(root)
        name = os.fsencode(relative)
        if any(needle in name for needle in needles):
            leaked.append("<redacted path>")
            continue
        if path.is_symlink():
            data = os.fsencode(path.readlink())
        elif path.is_file():
            data = path.read_bytes()
        else:
            continue
        if any(needle in data for needle in needles):
            leaked.append(str(relative))
    return sorted(leaked)


def _no_tokens(sim: Any, step: str, root: Path, trials: list[host.Trial]) -> None:
    secrets = {token.encode() for trial in trials for token in parity.seat_tokens(trial.task).values()}
    leaked = _leaked(root, secrets)
    sim.require(step, "no-token-in-output", not leaked, ", ".join(leaked[:3]))


def _parity(sim: Any, root: Path, agents: Path, cases: list[tuple[str, str, str]]) -> None:
    trials = _trials(cases, None)
    adapters: dict[str, Any] = {}
    for policy in ("oracle", "idle"):
        agent = _agent(agents, policy, ["bash", "{task}/policies/" + policy + ".sh"])
        out = root / policy
        out.mkdir()
        records = host.run_job(trials, agent, out, root / "homes", CONCURRENCY, lambda record: None)
        by_name = {record["trial"]: record for record in records}
        for trial, (family, condition, instance) in zip(trials, cases, strict=True):
            record = by_name[trial.name]
            name = f"{policy}/{family}/{condition}/{instance}"
            want = _expected(adapters, family, trial.task, policy)
            got = record["rewards"] or {}
            if len(trial.seats) > 1:
                keys = [key for key in TEAM_KEYS if key in want]
                got, want = {key: got.get(key) for key in keys}, {key: want[key] for key in keys}
            sim.require("host", f"{name}/rewards", got == want and "reward" in want, f"{got} != {want}")
            sim.require("host", f"{name}/clean-exit", record["error"] is None and not any(
                record["timed_out"].values()) and set(record["exit_codes"].values()) == {0})
            sim.require("host", f"{name}/home-removed", not any(
                os.path.lexists(path) for path in record["home_during_run"].values()))
            sim.require("host", f"{name}/instruction", all(
                (out / trial.name / seat / "instruction.md").read_bytes()
                == (trial.task / "instructions" / f"{seat}.md").read_bytes() for seat in trial.seats))
            log = (out / trial.name / "verifier/events.jsonl").read_text(encoding="utf-8").splitlines()
            seated = sum(json.loads(line)["seat"] in trial.seats for line in log)
            counted = sum(sum(row.values()) for row in record["requests"].values())
            sim.require("host", f"{name}/requests", seated == counted > 0, f"{seated} != {counted}")
        _readers(sim, policy, out, len(trials))
        _no_tokens(sim, "host", out, trials)


def _readers(sim: Any, policy: str, out: Path, count: int) -> None:
    regraded = regrade_command.report(out)
    sim.require("host", f"{policy}/regrade", regraded["counts"] == {"match": count}, str(regraded["counts"]))
    measured = events_command.report([out])["arms"][0]
    sim.require("host", f"{policy}/events", measured["trials"] == measured["with_log"] == count)
    placed = contrast.report([out])
    sim.require("host", f"{policy}/contrast", placed["placed"] == count and not placed["unplaced"])


def _snapshot(directory: Path) -> dict[Path, tuple[str, str]]:
    contents = {}
    for path in _entries(directory):
        if path.is_symlink():
            value = ("link", os.readlink(path))
        elif path.is_dir():
            value = ("directory", "")
        else:
            value = ("file", hostjob.sha256(path))
        contents[path.relative_to(directory)] = value
    return contents


def _recover_case(sim: Any, root: Path, agent: host.Agent, trials: list[host.Trial],
                  label: str, relative: str, damage: bytes | None) -> None:
    target, sibling = trials
    out = root / label
    for trial in trials:
        shutil.copytree(root / "oracle" / trial.name, out / trial.name, symlinks=True)
    directory, valid = out / target.name, out / sibling.name
    before = _snapshot(valid)
    original = json.loads((directory / "host.json").read_bytes())
    sibling_record = json.loads((valid / "host.json").read_bytes())
    path = directory / relative
    if damage is None:
        path.unlink()
    else:
        path.write_bytes(damage)
    evidence = _snapshot(directory)
    pending, done, parked = host.sort_out(out, trials)
    park_root = out / host.INCOMPLETE
    present = os.path.lexists(directory)
    routed = (pending == [target] and done == [sibling_record] and not present and len(parked) == 1
              and parked[0].parent == park_root and parked[0].is_dir() and not parked[0].is_symlink()
              and list(park_root.iterdir()) == parked)
    detail = f"pending={len(pending)} done={len(done)} parked={len(parked)} target_present={present}"
    sim.require("rerun", f"{label}/park-incomplete", routed, detail)
    sim.require("rerun", f"{label}/sibling-unchanged", _snapshot(valid) == before)
    if not routed:
        return
    sim.require("rerun", f"{label}/parked-evidence", _snapshot(parked[0]) == evidence)
    record, = host.run_job(pending, agent, out, root / "homes", 1, lambda record: None)
    result, error = read_json(directory / "result.json")
    events = directory / "verifier/events.jsonl"
    sim.require("rerun", f"{label}/repaired", record["error"] is None
                and record["rewards"] == original["rewards"] and error is None and isinstance(result, dict)
                and result.get("verifier_result") == {"rewards": record["rewards"]}
                and events.is_file() and events.stat().st_size > 0
                and events.read_bytes() == (directory / "artifacts/logs/world/events.jsonl").read_bytes())
    again, complete, more = host.sort_out(out, trials)
    sim.require("rerun", f"{label}/skip-repaired", not again and complete == [record, sibling_record] and not more)
    sim.require("rerun", f"{label}/preserve-after-rerun", _snapshot(valid) == before
                and list(park_root.iterdir()) == parked and _snapshot(parked[0]) == evidence)


def _rerun(sim: Any, root: Path, agents: Path, cases: list[tuple[str, str, str]]) -> None:
    out = root / "oracle"
    trials = _trials(cases, None)
    pending, done, parked = host.sort_out(out, trials)
    sim.require("rerun", "skip-finished", not pending and not parked
                and [row["trial"] for row in done] == [trial.name for trial in trials])
    result = (out / trials[0].name / "result.json").read_bytes().rstrip()
    assert result.endswith(b"}")
    faults = (("missing-result", "result.json", None), ("invalid-result-json", "result.json", b"!invalid!"),
              ("truncated-result-json", "result.json", result[:-1]), ("missing-events", "verifier/events.jsonl", None))
    agent = host.read_agent(agents / "oracle.json")
    for label, relative, damage in faults:
        _recover_case(sim, root, agent, trials[:2], label, relative, damage)


def _alive(path: Path) -> bool:
    pid = int(path.read_text().strip())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _timeout(sim: Any, root: Path, agents: Path, case: tuple[str, str, str]) -> None:
    trial, = _trials([case], TIMEOUT_SEC)
    agent = _agent(agents, "sleeper", SLEEPER)
    out = root / "sleeper"
    out.mkdir()
    started = time.monotonic()
    record = host.run_trial(trial, agent, out, root / "homes", threading.Event(), REVISION)
    elapsed = time.monotonic() - started
    sim.require("timeout", "bounded", elapsed < STOP_LIMIT_SEC, f"{elapsed:.1f} s")
    sim.require("timeout", "flagged", all(record["timed_out"].values()) and record["error"] is None)
    sim.require("timeout", "graded", isinstance(record["reward"], float)
                and (out / trial.name / "result.json").is_file())
    pids = [out / trial.name / seat / name for seat in trial.seats for name in ("agent.pid", "child.pid")]
    sim.require("timeout", "no-stray-process", all(path.is_file() and not _alive(path) for path in pids))


def _failures(sim: Any, root: Path, agents: Path, case: tuple[str, str, str]) -> None:
    trial, = _trials([case], None)
    task = str(trial.task)
    missing = agents / "missing.json"
    missing.write_text(json.dumps({"argv": ["/nonexistent/muster-agent"]}), encoding="utf-8")
    status, text = _quiet("host", task, "--agent", str(missing), "--out", str(root / "missing"),
                          "--home-root", str(root / "homes"), "--json")
    row, = json.loads(text)["trials"] if status in (0, 1) else [{}]
    sim.require("failure", "cannot-start", status == 1 and row.get("reward") is None
                and "cannot start" in str(row.get("error")))
    sim.require("failure", "no-result", not (root / "missing" / trial.name / "result.json").exists())


def _artifact_collection(sim: Any, root: Path, agents: Path, case: tuple[str, str, str], rng: Random) -> None:
    trial, = _trials([case], 30.0)
    seats = trial.seats
    assert 2 <= len(seats) <= parity.MAX_SEATS
    tokens = {seat: f"sim-{index}-{rng.getrandbits(96):024x}" for index, seat in enumerate(seats)}
    peers = {seat: (peer, tokens[peer]) for seat, peer in zip(seats, seats[1:] + seats[:1], strict=True)}
    sentinel = root / "outside-sentinel"
    marker = f"sentinel-contents-{rng.getrandbits(96):024x}".encode()
    sentinel.write_bytes(marker)
    env = {"SIM_PEERS": json.dumps(peers), "SIM_SENTINEL": str(sentinel), "SIM_FAIL_SEAT": seats[0]}
    agent = _agent(agents, "artifact-writer", [sys.executable, "-c", ARTIFACT_WRITER, "{token}"], env)
    out = root / "artifact-writer"
    out.mkdir()
    with patch.object(parity, "seat_tokens", return_value=tokens):
        record = host.run_trial(trial, agent, out, root / "homes", threading.Event(), REVISION)
    directory = out / trial.name
    expected_exits = {seat: 3 if seat == seats[0] else 0 for seat in seats}
    sim.require("artifact", "mixed-exits-graded", record["exit_codes"] == expected_exits
                and record["reward"] is not None and record["error"] is None
                and not any(record["timed_out"].values()) and (directory / "result.json").is_file())
    tokens_found = _leaked(out, {token.encode() for token in tokens.values()})
    sim.require("artifact", "no-seat-tokens-in-output", not tokens_found, ", ".join(tokens_found[:3]))
    contents_found = _leaked(out, {marker})
    sim.require("artifact", "no-sentinel-contents-in-output", not contents_found, ", ".join(contents_found[:3]))
    sim.require("artifact", "no-link-to-sentinel", not any(
        path.is_symlink() and path.resolve() == sentinel for path in _entries(out)))
    sim.require("artifact", "sentinel-unchanged", not sentinel.is_symlink()
                and sentinel.is_file() and sentinel.read_bytes() == marker)
    for seat in seats:
        folder = directory / seat
        home = folder / "home"
        sim.require("artifact", f"{seat}/link-not-collected", not os.path.lexists(home / "nested/private/outside-link"))
        where = home / "where.txt"
        private = Path(record["home_during_run"][seat])
        sim.require("artifact", f"{seat}/private-cwd", private.parent == root / "homes"
                    and where.is_file() and where.read_text() == str(private) and not os.path.lexists(private))
        nested = home / "nested/private"
        for channel, path in (("stdout", folder / "agent.stdout"), ("stderr", folder / "agent.stderr"),
                              ("first.txt", nested / "first.txt"), ("second.txt", nested / "second.txt")):
            expected = f"{seat}/{channel}/own=***\n{seat}/{channel}/peer/{peers[seat][0]}=***\n".encode()
            sim.require("artifact", f"{seat}/{channel}-masked", path.is_file() and path.read_bytes() == expected)


def _invalid_agents(sim: Any, root: Path, agents: Path, case: tuple[str, str, str]) -> None:
    trial, = _trials([case], None)
    homes = root / "homes"
    for name, raw, reason in (("malformed-json", "{", "not valid JSON"), ("missing-argv", "{}", "object with argv"),
                              ("empty-argv", '{"argv":[]}', "argv is a list")):
        spec, out = agents / f"{name}.json", root / name
        spec.write_text(raw)
        args = ["host", str(trial.task), "--agent", str(spec), "--out", str(out), "--home-root", str(homes), "--json"]
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(subprocess, "Popen", side_effect=AssertionError("invalid spec reached spawn")) as spawn,
            redirect_stdout(stdout), redirect_stderr(stderr),
        ):
            status = cli.main(args)
        diagnostic = stderr.getvalue()
        sim.require("agent-input", f"{name}/rejected", status == 3 and not stdout.getvalue()
                    and reason in diagnostic and "Traceback" not in diagnostic, f"status={status}")
        sim.require("agent-input", f"{name}/no-process", not spawn.called)
        sim.require("agent-input", f"{name}/clean", not os.path.lexists(out) and not any(homes.iterdir()))


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def _partial_startup(sim: Any, root: Path, agents: Path, case: tuple[str, str, str]) -> None:
    trial, = _trials([case], STOP_LIMIT_SEC)
    first, second = trial.seats[:2]
    commands, homes, out = root / "seat-commands", root / "homes", root / "partial-start"
    commands.mkdir()
    out.mkdir()
    sleep = shutil.which("sleep")
    assert sleep is not None
    (commands / first).symlink_to(sleep)
    agent = _agent(agents, "partial-start", [str(commands / "{seat}"), "1000"])
    popen = subprocess.Popen
    spawned: list[subprocess.Popen] = []
    running_at_second: list[bool] = []

    def observe(argv: list[str], **kwargs: Any) -> subprocess.Popen:
        command = Path(argv[0])
        if command == commands / second:
            running_at_second.append(len(spawned) == 1 and spawned[0].poll() is None
                                     and os.getpgid(spawned[0].pid) == spawned[0].pid)
        process = popen(argv, **kwargs)
        if command.parent == commands:
            spawned.append(process)
        return process

    try:
        with patch.object(subprocess, "Popen", observe):
            record = host.run_trial(trial, agent, out, homes, threading.Event(), REVISION)
        sim.require("partial-start", "live-first-seat", running_at_second == [True] and len(spawned) == 1)
        sim.require("partial-start", "cannot-start", record["reward"] is None
                    and f"{second}: the agent cannot start:" in str(record["error"])
                    and (out / trial.name / "host.json").is_file() and not (out / trial.name / "result.json").exists())
        sim.require("partial-start", "reaped", len(spawned) == 1 and spawned[0].returncode is not None
                    and record["exit_codes"] == {seat: spawned[0].returncode if seat == first else None for seat in trial.seats}
                    and not _group_exists(spawned[0].pid))
        sim.require("partial-start", "homes-empty", not any(homes.iterdir()))
    finally:
        for process in spawned:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=STOP_LIMIT_SEC)


def _packaged_kits(sim: Any, root: Path, agents: Path, seed: int) -> None:
    rng = Random(seed)
    cases = [("boxes", "solo", "i01"), ("claimlease_v1", "ctrl_clean_claim", "i01"),
             ("protofit_v1", "solo-x4", "i01")]
    rng.shuffle(cases)
    trials = _trials(cases, 60.0)
    agent = _agent(agents, "kit-oracle", ["bash", "{task}/policies/oracle.sh"])
    out = root / "kit-oracle"
    out.mkdir()
    for trial in trials:
        record = host.run_trial(trial, agent, out, root / "homes", threading.Event(), REVISION)
        metadata = tomllib.loads((trial.task / "task.toml").read_text())["metadata"]
        sim.require("host", f"{trial.task_name}/reference", record["reward"] == metadata["oracle_reward"]
                    and record["error"] is None, str(record["error"]))
        sim.require("host", f"{trial.task_name}/clean-exit", set(record["exit_codes"].values()) == {0})
        if metadata["family"] == "protofit_v1":
            seat, = trial.seats
            relative = "workspace/constraints.json"
            sim.require("host", "v2/seat-files", record.get("seat_files") == {seat: [relative]})
            placed = out / trial.name / seat / "home" / relative
            source = trial.task / "environment" / f"seat_{seat}" / relative
            sim.require("host", "v2/seat-bytes", placed.is_file() and placed.read_bytes() == source.read_bytes())
            sim.require("host", "v2/chain", (record["rewards"] or {}).get("chain_ok") == 1.0)
    regraded = regrade_command.report(out)
    sim.require("host", "kits/regrade", regraded["counts"] == {"match": len(trials)}, str(regraded["counts"]))


def run(sim: Any, seed: int) -> None:
    if seed != HOST_SEED:
        return
    with sim.measure("host"), TemporaryDirectory(prefix="muster-host-sim-") as folder:
        root = Path(os.path.realpath(folder))
        agents, homes = root / "agents", root / "homes"
        agents.mkdir()
        homes.mkdir()
        rng = Random(seed)
        cases = _cases(rng)
        team = rng.choice(cases[1::2])
        with patch.object(hostjob, "revision", return_value=REVISION):
            _parity(sim, root, agents, cases)
            _rerun(sim, root, agents, cases)
            _timeout(sim, root, agents, cases[0])
            _failures(sim, root, agents, cases[0])
            _artifact_collection(sim, root, agents, team, rng)
            _invalid_agents(sim, root, agents, team)
            _partial_startup(sim, root, agents, team)
            _packaged_kits(sim, root, agents, seed)
        sim.require("host", "homes-empty", not any(homes.iterdir()))
        shutil.rmtree(root / "agents")
