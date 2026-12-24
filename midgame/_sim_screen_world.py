import json
import random
import tomllib
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from midgame.screen_server import Places

HOME = "/root/midgame"


START = datetime(2026, 12, 24, 3, 0, tzinfo=UTC)


ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


NAMES = (
    "regex-log",
    "regex-logx",
    "regex",
    "kv-store-grpc",
    "kv-store",
    "query-optimize",
    "build-pmars",
    "mailman",
    "polyglot-c-py",
    "polyglot-rust-c",
    "write-compressor",
    "path-tracing",
    "path-tracing-reverse",
    "tune-mjcf",
    "financial-document-processor",
    "merge-diff-arc-agi-task",
    "sqlite-db-truncate",
    "fix-ocaml-gc",
    "bn-fit-modify",
    "cancel-async-tasks",
    "overfull-hbox",
    "code-from-image",
    "pypi-server",
    "git-multibranch",
    "largest-eigenval",
    "constraints-scheduling",
    "circuit-fibsqrt",
    "sparql-university",
)


JOB_FAULTS = (
    "raise",
    "empty",
    "hang",
    "die",
    "no_login",
    "bad_results",
    "exceptions",
    "extra",
    "disk_full",
    "disk_full",
)


IMAGE_FORMS = (
    "ghcr.io/other-lab/{}:v2.1",
    "other_lab/{}:20251031",
    "other-lab/sets/{}:Rev_3",
    "other-lab/tasks:{}",
    "alexgshaw/{}:20251031",
)


DISK_TEXTS = (
    "write error: No space left on device",
    "E: You don't have enough free space in /var",
    "W: At least one INVALID SIGNATURE was encountered",
    "Disk quota exceeded",
    "write failed: ENOSPC",
)

FULL_MB = 1024
SIGN = "Test session starts"
OTHER_SIGN = "Verifier 2 is Ready (a.*b)"
SIGNS = (SIGN, OTHER_SIGN)
SILENT_LOGS = (
    "curl: (6) Could not resolve host: astral.sh\nuvx: command not found",
    "ERROR: no python with pytest",
    "test session\nstarts",
    "",
)


@dataclass
class Trial:
    task: str
    name: str
    job: str
    begin: datetime
    end: datetime
    steps: int
    passed: bool
    fault: str
    began: bool = False
    ended: bool = False
    quota: float = 0.0
    silent: str = ""


@dataclass
class Process:
    job: str
    begin: datetime
    end: datetime
    pid_at: datetime
    trials: list[Trial]
    alive: bool = True


@dataclass
class Truth:
    launches: list[dict] = field(default_factory=list)
    removed: set[str] = field(default_factory=set)
    made: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    counts: Counter = field(default_factory=Counter)


def plain_count(trial: Trial) -> int:
    return trial.steps + (trial.fault == "no_record")


class World:
    words = False

    def __init__(self, seed: int, mapped: bool | None = None, signed: bool | None = False):
        self.rng = random.Random(seed)
        self.places = Places(HOME, f"{HOME}/screen/allowlist.json")
        self.clock = START
        self.checks = 0
        self.files: dict[str, str] = {}
        self.dirs: dict[str, set[str]] = defaultdict(set)
        self.processes: dict[str, Process] = {}
        self.others: dict[str, datetime] = {}
        self.truth = Truth()
        self.count_of: Callable[[Trial], int] = plain_count
        self.counted: tuple[str | None, dict[str, tuple[str, int]]] = (None, {})
        self.calm = False
        self.stop_at: datetime | None = None
        self.lowest: dict[str, int] = {}
        self.fill: tuple[datetime, datetime, int] = (START, START, 0)
        self.quota_used = self.rng.choice((0.1, 0.4, 0.7))
        self.quota_step = self.rng.choice((0.0002, 0.001, 0.002))
        self.quota_since: datetime | None = None
        self.fault_rate = self.rng.choice((0.0, 0.2, 0.6))
        self.kill_rate = self.rng.choice((0.0, 0.002, 0.02))
        self.broken_until = START
        self.low: dict[str, tuple[datetime, datetime]] = {}
        self.named: dict[str, str] | None = None
        self.moved: dict[str, str] = {}
        self.sign_rng = random.Random(f"{seed}/sign")
        has_sign = self.sign_rng.random() < 0.5 if signed is None else signed
        self.sign = self.sign_rng.choice(SIGNS) if has_sign else None
        self.agent: dict[str, bool] = {}
        self.hours, self.enough = 3, 8
        self.silent_share: float | None = None
        self.make_tasks(random.Random(f"{seed}/images"), mapped)
        self.make_strangers()

    def sure(self, good: object, text: object) -> None:
        self.checks += 1
        assert good, text

    def other_runs(self) -> list[str]:
        return [job for job, end in self.others.items() if self.clock < end]

    def image_of(self, task: str) -> str:
        return f"alexgshaw/{task}:20251031" if self.named is None else self.named[task]

    def image_in_config(self, task: str) -> str:
        config = tomllib.loads(self.files[f"{HOME}/tasks/{task}/task.toml"])
        return config.get("environment", config)["docker_image"]

    def image_ids(self) -> dict[str, str]:
        return {name: self.moved.get(name, f"sha256:{name}") for name in self.images}

    def move_tag(self) -> None:
        own = sorted(self.images - self.strangers)
        if self.named is not None and own and self.rng.random() < self.fault_rate / 5:
            name = self.rng.choice(own)
            self.moved[name] = f"sha256:other-{name}"
            self.truth.counts["tag moved"] += 1

    def write_allowlist(self, **changes: Any) -> None:
        listing: dict[str, Any] = {"screen_order": self.tasks, "waves_of": 4}
        listing |= {} if self.named is None else {"base_images": self.named}
        listing |= {} if self.sign is None else {"verifier_start_sign": self.sign}
        self.files[self.places.allowlist] = json.dumps(listing | changes)

    def make_tasks(self, chooser: random.Random, mapped: bool | None) -> None:
        self.tasks = self.rng.sample(NAMES, self.rng.choice((4, 9, 16, 28)))
        if chooser.random() < 0.5 if mapped is None else mapped:
            self.named = {task: chooser.choice(IMAGE_FORMS).format(task) for task in self.tasks}
        kind = self.rng.choice(("mixed", "middle", "extreme"))
        self.rates, self.lengths = ({}, {})
        for task in self.tasks:
            spread = {"mixed": (0.0, 1.0), "middle": (0.4, 0.6)}.get(kind)
            self.rates[task] = (
                self.rng.uniform(*spread)
                if spread
                else self.rng.choice((0.0, 0.05, 0.3, 0.95, 1.0))
            )
            self.lengths[task] = self.rng.choice((3, 6, 12, 24))
            head = "" if self.named is None else f'[task]\nname = "lab/{task}"\n[environment]\n'
            self.files[f"{HOME}/tasks/{task}/task.toml"] = (
                f'{head}docker_image = "{self.image_of(task)}"\n'
            )
        self.write_allowlist()
        for path in ("venv/bin/harbor", "bridge.yaml", "tmp"):
            self.files[f"{HOME}/{path}"] = ""

    def make_strangers(self) -> None:
        self.strangers = {
            "postgres:16",
            "evalfactory/web:latest",
            "alexgshaw/chess-best-move:20251031",
        }
        for task in self.tasks:
            self.strangers |= {f"midgame/{task}-ho22ti2:step-3", f"midgame/{task}x-ab12cd3:step-1"}
            self.strangers |= {
                f"midgame/{task}-pro-ab12cd3:step-2",
                f"alexgshaw/{task}:latest",
                f"alexgshaw/{task}x:20251031",
            }
            if self.named is not None:
                image = self.named[task]
                self.strangers |= {f"alexgshaw/{task}:20251031", f"{image}x"}
                self.strangers |= {f"{image.rsplit(':', 1)[0]}:other", f"mirror.example/{image}"}
        listed = {self.image_of(task) for task in self.tasks}
        self.strangers -= listed
        self.images = set(self.strangers)
        old = f"{HOME}/jobs/smoke1"
        self.dirs[f"{HOME}/jobs"].add("smoke1")
        self.dirs[old].add(f"{self.tasks[0]}__Ho22ti2")
        self.files[f"{old}/{self.tasks[0]}__Ho22ti2/result.json"] = json.dumps(
            self.result_of_stranger()
        )

    def result_of_stranger(self) -> dict:
        when = (START - timedelta(days=1)).isoformat().replace("+00:00", "Z")
        return {"started_at": when, "agent_result": {"metadata": {"quota_used": 0.1}}}

    def advance(self, seconds: float) -> None:
        self.sure(seconds >= 0, "seconds >= 0")
        self.clock += timedelta(seconds=seconds)
        for process in self.processes.values():
            if process.alive:
                self.advance_process(process)

    def advance_process(self, process: Process) -> None:
        now = min(self.clock, process.end)
        if self.clock >= process.pid_at:
            self.files.setdefault(self.places.pid(process.job), "4242\n")
        for trial in process.trials:
            if not trial.began and trial.begin <= now:
                self.begin(trial)
            if trial.began and (not trial.ended) and (trial.end <= now):
                self.end(trial)
        process.alive = self.clock < process.end

    def begin(self, trial: Trial) -> None:
        trial.began = True
        self.dirs[f"{HOME}/jobs"].add(trial.job)
        self.dirs[f"{HOME}/jobs/{trial.job}"].add(trial.name)
        self.images.add(self.image_in_config(trial.task))
        self.truth.made[trial.task].add(self.image_in_config(trial.task))

    def end(self, trial: Trial) -> None:
        trial.ended = True
        self.quota_used += self.quota_step
        trial.quota = round(self.quota_used, 4)
        if trial.quota >= 0.8 and trial.fault == "":
            trial.fault = "quota"
        place = f"{HOME}/jobs/{trial.job}/{trial.name}"
        if trial.fault not in ("no_login", "no_record"):
            steps = [
                {"index": step, "reply": DISK_TEXTS[0], "observation": "Exit code: 0"}
                for step in range(trial.steps)
            ]
            if trial.fault == "disk_record":
                steps[self.rng.randrange(trial.steps)]["observation"] = (
                    "Exit code: 1\n" + self.rng.choice(DISK_TEXTS)
                )
            record = {"outcome": "done", "steps": steps}
            self.files[f"{place}/agent/midgame-record.json"] = json.dumps(record)
        logs = {
            "test-stdout.txt": "1 passed, invalid signature, there is enough free space",
            "test-stderr.txt": "",
        }
        if trial.fault == "disk_verifier" and (self.words or self.sign is None):
            logs[sorted(logs)[trial.steps % 2]] = self.rng.choice(DISK_TEXTS)
        elif self.sign is not None:
            logs = self.signed_logs(trial)
            if trial.fault == "disk_verifier" and "test-stdout.txt" in logs:
                logs["test-stdout.txt"] += self.rng.choice(DISK_TEXTS)
        self.files |= {f"{place}/verifier/{log}": text for log, text in logs.items()}
        text = json.dumps(self.result(trial))
        if trial.fault == "half":
            text = text[: len(text) // 2]
        if trial.fault != "missing":
            self.files[f"{place}/result.json"] = text

    def signed_logs(self, trial: Trial) -> dict[str, str]:
        assert self.sign is not None
        if trial.silent == "no file":
            return {"test-stderr.txt": self.sign}
        other = OTHER_SIGN if self.sign.lower() == SIGN.lower() else SIGN
        good = (f"Downloading uv\n== {self.sign.lower()} ==\n", f"{self.sign.upper()}\r\n\ufffd")
        texts = (*SILENT_LOGS, f"== {other} ==\n1 passed") if trial.silent else good
        return {"test-stdout.txt": self.sign_rng.choice(texts), "test-stderr.txt": self.sign}

    def silence(self, trials: list[Trial]) -> None:
        share = self.silent_share
        if share is None:
            shares = (0.0,) if self.calm or not self.fault_rate else (0.0, 0.0, 0.2, 1.0)
            share = self.sign_rng.choice(shares)
        for trial in trials:
            if self.sign is not None and self.sign_rng.random() < share:
                trial.silent = self.sign_rng.choice(("no sign", "no sign", "no file"))
                trial.passed = self.sign_rng.random() < 0.3
                self.truth.counts[f"verifier {trial.silent}"] += 1

    def result(self, trial: Trial) -> dict:
        metadata = {"outcome": "done", "calls": trial.steps + 1, "quota_used": trial.quota}
        result: dict[str, Any] = {
            "task_name": f"terminal-bench/{trial.task}",
            "started_at": trial.begin.isoformat().replace("+00:00", "Z"),
            "agent_result": {
                "n_input_tokens": 9,
                "n_cache_tokens": 5,
                "n_output_tokens": 3,
                "metadata": metadata,
            },
            "verifier_result": {"rewards": {"reward": float(trial.passed)}},
            "exception_info": None,
            "reward_valid": trial.fault != "reward_invalid",
        }
        if trial.fault in ("exception", "no_login", "quota"):
            told = (
                f"stopped at {trial.quota:.0%} of the weekly quota"
                if trial.fault == "quota"
                else "no reply in 300 s"
            )
            result["exception_info"] = {"exception_type": "ChatError", "exception_message": told}
            result["agent_result"] = {**result["agent_result"], "metadata": None}
        if trial.fault == "no_reward":
            result["verifier_result"] = self.rng.choice(
                (None, {"rewards": None}, {"rewards": {"reward": None}})
            )
        return result

    def start_process(self, config: dict, fault: str) -> None:
        job, now = (config["job_name"], self.clock)
        length = timedelta(minutes=self.rng.uniform(20, 60))
        trials = []
        for path in [item["path"] for item in config["tasks"]]:
            task = path.rsplit("/", 1)[1]
            extra = 1 if fault == "extra" else 0
            for _ in range(config["n_samples"] + extra):
                trials.append(self.make_trial(task, job, fault))
        self.rng.shuffle(trials)
        for index, trial in enumerate(trials):
            trial.begin = now + timedelta(seconds=5) + length * (index // 3 * 3 / len(trials))
            trial.end = trial.begin + length * (2.9 / len(trials))
        end = now + length + timedelta(minutes=3)
        if fault == "hang":
            end = now + timedelta(days=30)
            for trial in trials[self.rng.randrange(len(trials)) :]:
                trial.end = end
                if trial.begin > now + length / 2:
                    trial.begin = end
        if fault == "die":
            end = now + length * self.rng.random()
        if fault == "empty":
            trials, end = ([], now + timedelta(seconds=20))
        if fault == "disk_full":
            self.fill_disk(trials, now, length)
        pid_at = now + timedelta(seconds=self.rng.choice((0, 0, 2, 5)))
        self.silence(trials)
        self.processes[job] = Process(job, now, end, pid_at, trials)

    def fill_disk(self, trials: list[Trial], now: datetime, length: timedelta) -> None:
        begin = now + length * self.rng.uniform(0, 0.6)
        end = begin + timedelta(minutes=self.rng.choice((2, 30, 90)))
        self.fill = (begin, end, self.rng.choice((0, 5119, 5120, 9000)))
        for trial in trials:
            if (
                trial.begin < end
                and trial.end > begin
                and trial.steps
                and (self.rng.random() < 0.7)
            ):
                trial.fault, trial.passed = (
                    self.rng.choice(("disk_record", "disk_verifier")),
                    False,
                )

    def free_disk(self) -> int:
        begin, end, free = self.fill
        if begin <= self.clock < end:
            return free
        begin, end = self.low.get("disk", (START, START))
        return 20479 if begin <= self.clock < end else 20480

    def expected_reason(self, trial: Trial) -> str | None:
        low = self.noted_low(trial.job)
        if not self.words and trial.began and low is not None and low < FULL_MB:
            return "disk"
        if not trial.ended or trial.fault in ("missing", "half"):
            return "missing"
        named = {
            "disk_record": "disk" if self.words else None,
            "disk_verifier": "disk" if self.words else None,
            "reward_invalid": "reward_invalid",
            "no_reward": "no_reward",
        }
        if trial.fault in ("exception", "no_login", "quota"):
            return "exception"
        return named.get(trial.fault) or ("verifier_not_started" if trial.silent else None)

    def noted_low(self, job: str) -> int | None:
        state = json.loads(self.files.get(self.places.state) or "{}")
        notes = [*state.get("jobs", []), state.get("current") or {}]
        return next((note["disk_min_mb"] for note in notes if note.get("name") == job), None)

    def make_trial(self, task: str, job: str, fault: str) -> Trial:
        name = f"{task}__{''.join(self.rng.choice(ALPHABET) for _ in range(7))}"
        steps = max(0, min(24, round(self.rng.gauss(self.lengths[task], 2))))
        kind = ""
        if fault == "no_login":
            kind = "no_login"
        elif fault == "bad_results" and self.rng.random() < 0.3:
            kind = self.rng.choice(("missing", "half", "no_reward", "no_record", "reward_invalid"))
        elif fault == "exceptions" and self.rng.random() < 0.3:
            kind = "exception"
        passed = self.rng.random() < self.rates[task]
        return Trial(task, name, job, START, START, steps, passed, kind)

    def trials(self) -> list[Trial]:
        return [
            trial for process in self.processes.values() for trial in process.trials if trial.began
        ]

    def real_grade(self, trial: Trial) -> bool:
        return trial.ended and self.expected_reason(trial) is None

    def reboot(self) -> None:
        for process in self.processes.values():
            process.alive = False

    def stop_text(self) -> str | None:
        asked = self.stop_at is not None and self.clock >= self.stop_at
        return self.files.get(self.places.stop, "" if asked else None)


def recount(world: World, text: str) -> dict[str, tuple[str, int]]:
    if world.counted[0] != text:
        world.counted = (text, slow_recount(world, text))
    return world.counted[1]


def slow_recount(world: World, text: str) -> dict[str, tuple[str, int]]:
    groups: dict[str, list[dict]] = {}
    for line in text.splitlines():
        row = json.loads(line)
        groups.setdefault(row["task"], []).append(row)
    answer = {}
    for task in world.tasks:
        good = bad = long = second = 0
        for row in groups.get(task, []):
            second += row["attempt"] == 2
            if row["unmeasured_reason"] is None:
                good += row["reward"] == 1.0
                bad += row["reward"] != 1.0
                long += (row["commands"] or 0) > 5
        if task not in groups:
            answer[task] = ("not run", 0)
        elif good + bad != 8:
            answer[task] = ("unmeasured" if second else "retry", good)
        else:
            answer[task] = ("in band" if good in (2, 3, 4, 5, 6) and long > 3 else "out", good)
    return answer
