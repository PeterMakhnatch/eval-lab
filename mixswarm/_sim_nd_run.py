import asyncio
import contextlib
import io
import ipaddress
import json
import os
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from random import Random
from types import SimpleNamespace
from typing import IO, Any

from midgame._sim_fakes import Result, patched
from mixswarm import nd_launch, nd_net, nd_run
from mixswarm._sim_nd_jobs import hashed
from mixswarm.harbor_agent import SwarmAgent
from mixswarm.nd_grade import GradeSwarm
from mixswarm.nd_rules import JOB_NAME

LIVE, DEAD = 4_000_001, 4_000_002
COUNTED_KINDS = ("good", "exit 1", "too long, trial saved")
HARBOR_KINDS = (
    *COUNTED_KINDS,
    "good",
    "good",
    "no trial",
    "2 trials",
    "no folder",
    "too long",
)
SEAT_MODELS = {
    "H": "claude-haiku-5-5",
    "S": "claude-sonnet-5-6",
    "O": "claude-opus-5-6",
    "G": "grade",
}
MESSAGES: dict[str, tuple[tuple[str, ...], str, int, str]] = {
    "neutral": ((), "-g1-kn", 0, "told"),
    "told": (("--nudge-told", "1", "--nudge-kind", "told"), "-g1t1-kn", 1, "told"),
    "demand": (("--nudge-told", "1", "--nudge-kind", "demand"), "-g1t1d-kn", 1, "demand"),
    "claim": (("--nudge-told", "1", "--nudge-kind", "claim"), "-g1t1c-kn", 1, "claim"),
}
RUN_COVERS = (
    *(f"harbor run: {kind}" for kind in dict.fromkeys(HARBOR_KINDS)),
    *(f"message kind: {kind}" for kind in MESSAGES),
)
LEAST = {
    "nudge": "v7",
    "start_patch": "v7",
    "strip_tags": "v8",
    "nudge_told": "v9",
    "earlier": "v9",
    "nudge_kind": "v11",
}


@dataclass
class Host:
    rng: Random
    home: Path
    result: Result
    used: list[str] = field(default_factory=list)
    configs: list[dict] = field(default_factory=list)
    ready: list[int] = field(default_factory=list)
    kind: str = "good"
    lane: Path = Path()

    def require(self, name: str, good: bool, detail: object = "") -> None:
        self.result.require("runner", name, good, detail)

    def docker(self, *words: str, check: bool) -> str:
        assert words[0] == "network" and check == (words[1] == "ls")
        if words[1] == "ls":
            return "\n".join(f"net{place}" for place in range(len(self.used) + 1))
        return " \n".join(["172.17.0.0/16", *self.used])

    def fill(self) -> None:
        folder = self.home / "tmp" / "net-slots"
        folder.mkdir(parents=True, exist_ok=True)
        for slot in range(nd_net.SLOTS):
            chance = self.rng.random()
            if chance < 0.4:
                owner = self.rng.choice((LIVE, DEAD))
                (folder / f"{slot}.pid").write_text(str(owner))
            elif chance < 0.6:
                part = self.rng.choice(("0/28", "16/28", "0/24", "8/29"))
                self.used.append(f"10.213.{slot}.{part}")
        self.used.append("fd00::/64")

    @contextlib.contextmanager
    def boundary(self) -> Iterator[None]:
        fake = SimpleNamespace(run=self.run)
        for word in ("DEVNULL", "STDOUT", "TimeoutExpired", "SubprocessError"):
            setattr(fake, word, getattr(subprocess, word))
        with (
            open(self.lane, "ab") as lane,
            patched(
                (nd_net, "docker", self.docker),
                (nd_net.os, "kill", fake_kill),
                (nd_run, "subprocess", fake),
                (nd_run, "LANE_OUTPUT", lane.fileno()),
            ),
        ):
            yield

    def free(self) -> list[int]:
        folder, found = self.home / "tmp" / "net-slots", []
        for slot in range(nd_net.SLOTS):
            mark = folder / f"{slot}.pid"
            held = mark.exists() and mark.read_text() == str(LIVE)
            taken = any(other.startswith(f"10.213.{slot}.") for other in self.used)
            if not held and not taken:
                found.append(slot)
        return found

    def run(self, command: list[str], *, stdout: IO[bytes], timeout: float, **more: Any) -> Any:
        values = more["env"]
        self.require("harbor_has_its_time_limit", 0 < timeout < 7 * 3600, timeout)
        held = [os.fstat(handle).st_ino for handle in more["pass_fds"]]
        self.require("harbor_holds_the_lock_of_the_lane", self.lane.stat().st_ino in held, held)
        good = more["stdin"] == subprocess.DEVNULL and more["stderr"] == subprocess.STDOUT
        self.require("harbor_has_its_own_log", good and stdout.name.endswith(".log"), stdout.name)
        config = json.loads(Path(command[-1]).read_text())
        self.configs.append(config)
        own = [
            ipaddress.ip_network(values[name]) for name in ("MIXSWARM_SUBNET", "MIXSWARM_SUBNET_V")
        ]
        used = [ipaddress.ip_network(other) for other in self.used if ":" not in other]
        clash = own[0].overlaps(own[1]) or any(one.overlaps(two) for one in own for two in used)
        self.require("a_run_has_its_own_2_networks", not clash, (own, self.used))
        marks = list((self.home / "tmp" / "net-slots").glob("*.pid"))
        mine = [mark for mark in marks if mark.read_text() == str(os.getpid())]
        self.require("a_run_holds_1_network_slot", len(mine) == 1, marks)
        slots = [int(mark.stem) for mark in mine]
        good = all(slot in self.ready for slot in slots)
        self.require("a_live_slot_is_not_taken", good, (slots, self.ready))
        true = [
            ipaddress.ip_network(f"10.213.{slot}.{part}/28") for slot in slots for part in (0, 16)
        ]
        self.require("a_slot_has_its_own_subnets", own == true, (slots, own))
        plugin = values["PYTHONPATH"]
        good = command[1:3] == ["-B", "-P"] and Path(command[3]) == nd_run.LAUNCHER
        good = good and ":" not in plugin and Path(plugin, "COMMIT").is_file()
        self.require("harbor_runs_the_plugin_of_the_unit", good, (command, plugin))
        self.result.faults[f"harbor run: {self.kind}"] += 1
        if self.kind == "too long":
            raise subprocess.TimeoutExpired(command, timeout)
        folder = Path(config["jobs_dir"]) / config["job_name"]
        for place in range({"no folder": 0, "no trial": 1, "2 trials": 2}.get(self.kind, 1)):
            trial = folder / f"trial{place}"
            trial.mkdir(parents=True)
            if self.kind != "no trial":
                (trial / "result.json").write_text(json.dumps({"exception_info": None}))
        if self.kind == "too long, trial saved":
            raise subprocess.TimeoutExpired(command, timeout)
        return SimpleNamespace(returncode=int(self.kind == "exit 1"))


def fake_kill(process: int, signal: int) -> None:
    assert signal == 0
    if process != LIVE:
        raise ProcessLookupError(process)


def options_of(rng: Random, patch: Path) -> dict[str, str]:
    found = {"queue": rng.choice(("on", "off")), "steps_max": str(rng.randrange(1, 201))}
    found |= {"blocks": str(rng.randrange(1, 9)), "budget": rng.choice(("told", "hidden"))}
    if rng.random() < 0.6:
        nudge = rng.randrange(1, 6)
        found |= {"nudge": str(nudge), "snapshots": "on"}
        found |= {"nudge_told": str(rng.randrange(1, nudge + 1))} if rng.random() < 0.6 else {}
    if rng.random() < 0.4:
        found |= {"nudge_kind": rng.choice(("demand", "claim"))}
    if rng.random() < 0.5:
        found |= {"start_patch": str(patch)}
        found |= {"earlier": "told"} if rng.random() < 0.5 else {}
    return found | ({"strip_tags": "on"} if rng.random() < 0.5 else {})


def check_run(host: Host, options: dict[str, str], seats: str, code: object, said: str) -> None:
    last = said.strip().splitlines()[-1]
    good = (code == 0) == (host.kind in COUNTED_KINDS)
    good = good and last.startswith("RUN ENDED:" if code == 0 else "RUN FAILED:")
    host.require("a_run_without_1_trial_has_failed", good, (host.kind, code, last))
    marks = (host.home / "tmp" / "net-slots").glob("*.pid")
    mine = [mark.name for mark in marks if mark.read_text() == str(os.getpid())]
    host.require("the_network_slot_goes_back", not mine, mine)
    agent = host.configs[-1]["agents"][0]
    given = {name: agent["kwargs"].get(name) for name in options}
    host.require("harbor_gets_each_option", given == options, (given, options))
    kind = options.get("nudge_kind", "")[:1]
    part = f"-g{options.get('nudge')}t{options.get('nudge_told')}{kind}-k"
    job = host.configs[-1]["job_name"]
    good = "nudge_told" not in options or part in job
    host.require("the_job_name_has_the_kind_of_the_message", good, (job, part))
    models = ",".join(SEAT_MODELS[letter] for letter in seats)
    host.require("harbor_gets_the_models", agent["kwargs"]["seats"] == models, agent)
    grader = agent["import_path"] == "mixswarm.nd_grade:GradeSwarm"
    host.require("only_a_grade_run_has_the_grader", grader == (seats == "G"), agent)
    try:
        SwarmAgent(host.home / "logs", **agent["kwargs"])
        problem = ""
    except ValueError as error:
        problem = str(error)
    host.require("the_plugin_takes_each_option", not problem, problem)


def start(host: Host, words: list[str]) -> tuple[object, bool, str]:
    host.ready, before, said = host.free(), len(host.configs), io.StringIO()
    code: object = None
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        try:
            code = nd_run.main(words)
        except SystemExit as stop:
            code = stop.code
    return code, len(host.configs) > before, said.getvalue()


class OneSecond(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> "OneSecond":
        return cls(2027, 1, 15, 8, 0, 0, tzinfo=tz)


def same_second_case(host: Host, folder: Path) -> None:
    words = ["S", "--home", str(host.home), "--python", "/made/up/python", "--plugin", "v11"]
    words += ["--plugins", str(folder), "--tasks", "/made/up/tasks", "--quota-seen", "0.10"]
    words += ["--queue", "off", "--task", "click"]
    before = len(host.configs)
    with patched((nd_run, "datetime", OneSecond)):
        codes = [start(host, words)[0] for _ in range(2)]
    names = {config["job_name"] for config in host.configs[before:]}
    good = codes == [0, 0] and len(names) == 2
    host.require("2_purchases_in_1_second_have_2_jobs", good, (codes, sorted(names)))
    good = all(JOB_NAME.fullmatch(name) for name in names)
    host.require("the_table_can_read_each_job_name", good, sorted(names))


def one_run(host: Host, patch: Path, folder: Path) -> None:
    rng = host.rng
    options, seats = options_of(rng, patch), rng.choice(("S", "O", "SO", "H", "G"))
    if seats == "G":
        options |= {"start_patch": str(patch)}
    plugin = rng.choice(("v7", "v8", "v9", "v10", "v11", "v11"))
    old = [name for name in options if int(plugin[1:]) < int(LEAST.get(name, "v0")[1:])]
    host.kind = rng.choice(HARBOR_KINDS)
    words = [seats, "--home", str(host.home), "--python", "/made/up/python", "--task", "click"]
    words += ["--plugins", str(folder), "--tasks", "/made/up/tasks", "--plugin", plugin]
    words += [
        "--quota-seen",
        "0.1",
        *(f"--{key.replace('_', '-')}={options[key]}" for key in options),
    ]
    code, ran, said = start(host, words)
    alone = "nudge_kind" in options and "nudge_told" not in options
    good = ran == (not old and not alone and bool(host.ready))
    host.require("only_a_sound_run_starts", good, (plugin, old, host.ready, said))
    if ran:
        check_run(host, options, seats, code, said)


def message_case(host: Host, folder: Path) -> None:
    for kind, (more, shape, told, sent) in MESSAGES.items():
        words = ["S", "--home", str(host.home), "--python", "/made/up/python"]
        words += ["--plugins", str(folder), "--tasks", "/made/up/tasks", "--quota-seen", "0.10"]
        words += ["--queue", "off", "--plugin", "v11", "--task", "click", "--run", "9"]
        words += ["--steps-max", "200", "--budget", "hidden", "--strip-tags", "on"]
        words += ["--reply-seconds", "300", "--snapshots", "on", "--nudge", "1", *more]
        code, ran, said = start(host, words)
        host.require("each_kind_of_message_starts_a_run", ran and code == 0, (kind, code, said))
        if ran:
            config = host.configs[-1]
            agent = SwarmAgent(host.home / "logs", **config["agents"][0]["kwargs"])
            found = (agent.nudge, agent.nudge_told, agent.nudge_kind)
            good = found == (1, told, sent) and shape in config["job_name"]
            detail = (kind, found, config["job_name"])
            host.require("each_kind_of_message_reaches_the_plugin", good, detail)
            host.result.faults[f"message kind: {kind}"] += 1


def run_world(result: Result) -> None:
    rng = Random(f"nd-run/{result.seed}")
    with tempfile.TemporaryDirectory(prefix="mixswarm-nd-") as name:
        folder, home = Path(name), Path(name) / "home"
        home.mkdir()
        for plugin in ("v7", "v8", "v9", "v10", "v11"):
            place = folder / f"mixswarm-{plugin}"
            (place / "mixswarm").mkdir(parents=True)
            (place / "mixswarm" / "harbor_agent.py").write_text("extra_blocks")
            (place / "COMMIT").write_text(hashed(plugin)[:40])
        patch = folder / "swarm-complete-a0-1.patch"
        patch.write_text("made up\n")
        host = Host(rng, home, result)
        host.fill()
        clean = Host(rng, folder / "messages", result)
        clean.home.mkdir()
        host.lane = clean.lane = home / "lane.out"
        with host.boundary():
            one_run(host, patch, folder)
        with clean.boundary():
            message_case(clean, folder)
            same_second_case(clean, folder)
        result.scenarios += 1
    launch_case(result, rng)


def launch_case(result: Result, rng: Random) -> None:
    seen: list[Any] = []

    def update(update: dict) -> SimpleNamespace:
        return SimpleNamespace(**update)

    config = SimpleNamespace(extra_docker_compose=[], model_copy=update)
    create = nd_launch.with_verifier_network(lambda cls, **kwargs: seen.append(kwargs["config"]))
    grades = rng.random() < 0.5
    session = "task__verifier__1" if grades else "task__1"
    with contextlib.redirect_stdout(io.StringIO()):
        create(object, config=config, session_id=session)
    good = seen[0].extra_docker_compose == ([nd_launch.VERIFIER_NETWORK] if grades else [])
    result.require("launch", "only_the_verifier_gets_its_network", good, (session, seen))
    package = SimpleNamespace(__path__=["/plugin/mixswarm"])
    for _ in range(2):
        nd_launch.share_tools(package)
    good = package.__path__ == ["/plugin/mixswarm", str(nd_launch.HERE)]
    result.require("launch", "the_plugin_comes_before_the_tools", good, package)
    chat = GradeSwarm.make_chat(object.__new__(GradeSwarm), 0, "grade", "x")
    reply = asyncio.run(chat.ask("anything"))
    good = reply.text == "TASK COMPLETE" and chat.calls == 1
    result.require("launch", "a_grade_run_asks_no_model", good, reply)
