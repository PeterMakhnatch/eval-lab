import contextlib
import io
import json
import random
import subprocess
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from midgame import driver, export, freeze
from midgame._sim_fakes import Result, patched
from midgame.play import CHAT_FILE, RECORD_FILE, START_FILE
from midgame.runs import LONG_COMMANDS, ROW_KEYS, RUNS_PER_TASK, WAVE_SIZE, Job, next_job

START = datetime(2026, 12, 24, 3, 0, tzinfo=UTC)
PLAN = "# Plan\n\n## Frozen criteria\n\nText.\n\n## Notes\n"
RUN_FAULTS = ("disk", "missing", "exception", "reward_invalid", "no_reward")
DISK_PLACES = ("record", "test-stdout.txt", "test-stderr.txt")
DISK_TEXTS = (
    "tar: No space left on device",
    "write failed: ENOSPC",
    "E: You don't have enough free space in /var",
    "Not enough free space",
    "Disk quota exceeded",
    "W: At least one invalid signature was encountered.",
)
FOREIGN = ("midgame/other-abc1234:step-2", "postgres:16", "midgame/alpha-2-zzzzzzz:final")
SECRETS = (
    "a.b@mail.example",
    "/Users/x/y",
    "/root/midgame",
    "sk-abcdefgh12345",
    "AKIAABCDEFGHIJKL",
)
SECRETS += ("run__ghp_abcdefgh1234", "x=sk-abcdefgh12345", "C:\\Users\\x", "someuser__run")
SECRETS += ("Zhf_abcdefgh1234", "run__sk-abcdefgh12345", "Zsk-abcdefghij0123456789")
SECRETS += ("ghp_abcdefgh1234", "0123456789abcdef0123456789abcdef01234567", "someuser")
NO_NETWORK = ("", "curl: (6) Could not resolve host\nuvx: command not found\n", "1 passed")
TOKENS = (100_000, 60_000, 9_000)


class Harbor:
    words = False

    def __init__(self, result: Result, root: Path, tasks: int) -> None:
        self.result, self.root = result, root
        self.rng = random.Random(f"midgame-driver/{result.seed}")
        self.home, self.experiment = root / "home", root / "experiment"
        self.tasks = [f"task-{number:02d}" for number in range(tasks)]
        self.images: dict[str, int] = dict.fromkeys(FOREIGN, 5)
        self.odds: dict[tuple[str, str], float] = {}
        self.exact: dict[tuple[str, str, str], list[bool]] = {}
        self.played: list[dict] = []
        self.where = ""
        self.fault_rate = self.rng.choice((0.0, 0.1, 0.25))
        self.bad_tokens: dict[str, str] = {}
        self.cut: set[str] = set()
        self.broken = ""
        self.done: set[str] = set()
        self.login_from: int | None = None
        self.short: set[str] = set()
        self.quota: float | None = None
        self.quota_reset = 0
        self.runs, self.enough = 0, 8
        self.sign: str | None = None
        self.first_check = False
        self.disk_rng = random.Random(f"midgame-disk/{result.seed}")
        self.sign_rng = random.Random(f"midgame-batch-sign/{result.seed}")
        self.experiment.mkdir(parents=True)
        listing = {"screen_order": self.tasks, "waves_of": WAVE_SIZE}
        (self.experiment / "allowlist.json").write_text(json.dumps(listing))
        (self.experiment / "plan.md").write_text(PLAN)
        assert freeze.write(self.experiment) == []
        for name in self.tasks:
            folder = self.home / "tasks" / name
            (folder / "environment").mkdir(parents=True)
            image = f"base/{name}:1"
            (folder / "task.toml").write_text(f'[environment]\ndocker_image = "{image}"\n')
            self.images[image] = 1_000_000_000

    @property
    def truth(self) -> list[dict]:
        path = self.home / "runner" / "disk.log"
        lines = [line.split() for line in path.read_text().splitlines()] if path.exists() else []
        short = {job for _, job, free in lines if int(free) < 5120}
        enough = {job for _, job, _ in lines} - short
        return [
            {**row, **row["enough"]} if "enough" in row and row["file"] in enough else row
            for row in self.played
        ]

    def run(self, *words: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = ["--home", str(self.home), "--experiment", str(self.experiment), *words]
        with (
            patched((driver, "docker", self.docker)),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            return driver.main(argv), out.getvalue(), err.getvalue()

    def docker(self, *words: str) -> subprocess.CompletedProcess:
        assert words[:2] in (("image", "ls"), ("image", "rm")) and "-f" not in words
        name = words[-1]
        if words[1] == "ls":
            return subprocess.CompletedProcess(words, 0, "abc\n" if name in self.images else "", "")
        self.result.require("driver.remove", "only_a_present_image", name in self.images, name)
        del self.images[name]
        return subprocess.CompletedProcess(words, 0, "", "")

    def expect(self, *words: str) -> str:
        code, out, err = self.run(*words)
        self.result.require(f"driver.{' '.join(words)}", "the_command_works", code == 0, err)
        return out

    def refuse(self, text: str, *words: str) -> None:
        code, _, err = self.run(*words)
        good = code == 1 and text in err
        self.result.require(f"driver.{' '.join(words)}", "the_command_refuses", good, err)

    def screen(self, band: int) -> Path:
        chosen, rows, plans = set(self.rng.sample(self.tasks, band)), [], {}
        for task in self.tasks:
            cases = ((0, 8), (1, 8), (7, 8), (8, 8), (4, 3), (4, 0), (2, 3), (6, 3))
            inside = (self.rng.randint(2, 6), self.rng.randint(4, 8))
            passes, long_runs = inside if task in chosen else self.rng.choice(cases)
            plans[task] = [(run < passes, run < long_runs) for run in range(RUNS_PER_TASK)]
        for _ in range(4 * len(self.tasks)):
            job = next_job(tuple(self.tasks), rows, self.enough)
            if job is None:
                break
            for task in job.tasks:
                rows += self.screen_rows(job, task, plans[task])
        path = self.root / "ledger.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        played = {row["task"] for row in rows}
        self.band = [task for task in self.tasks if task in chosen & played and not plans[task]]
        return path

    def screen_rows(self, job: Job, task: str, plan: list[tuple[bool, bool]]) -> list[dict]:
        rows = []
        for run in range(job.samples):
            lost = self.rng.random() < (0.05 if job.attempt == 1 else 0.02)
            passed, long_run = (True, True) if lost else plan.pop()
            commands = LONG_COMMANDS if long_run else LONG_COMMANDS - 1
            values = (job.wave, task, f"{task}__scr{run:04d}", job.name, job.attempt, None, None)
            values += (float(passed), "done", commands, *TOKENS, 0.4, None)
            values += ("disk" if lost else None, not lost)
            rows.append(dict(zip(ROW_KEYS, values, strict=True)))
        return rows

    def play(self, path: Path, fault_rate: float | None = None) -> None:
        self.play_trials(path, self.fault_rate if fault_rate is None else fault_rate)
        self.end_job(path)

    def play_trials(self, path: Path, rate: float, count: int | None = None) -> None:
        job = json.loads(path.read_text())
        folder = Path(job["jobs_dir"]) / job["job_name"]
        runs = [
            (Path(task["path"]), agent)
            for task in job["tasks"]
            for agent in job["agents"]
            for _ in range(job["n_samples"])
        ]
        folder.mkdir(parents=True, exist_ok=True)
        for place, (state, agent) in enumerate(runs):
            if count is None or place < count:
                self.trial(folder, state, agent, rate)
                continue
            move = export.move_of(state.name, agent)
            self.played.append(self.true_run(folder, state, move, "missing", None))

    def end_job(self, path: Path) -> None:
        job = json.loads(path.read_text())
        folder = Path(job["jobs_dir"]) / job["job_name"]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_text("{}")
        (folder / "result.json").write_text(json.dumps({"finished_at": START.isoformat()}))

    def trial(self, folder: Path, state: Path, agent: dict, rate: float) -> None:
        rng, move = self.rng, export.move_of(state.name, agent)
        self.runs += 1
        fault = rng.choice(RUN_FAULTS) if rng.random() < rate else ""
        if self.login_from is not None and self.runs >= self.login_from:
            fault = "exception"
        if fault == "missing" and rng.random() < 0.5:
            self.played.append(self.true_run(folder, state, move, "missing", None))
            return
        name = f"{state.name[:26].rstrip('-_')}__{rng.choice('AbCd')}{self.runs:06d}"
        place = folder / name
        (place / "agent").mkdir(parents=True)
        config = {"task": {"path": str(state)}, "agent": {"name": None, **agent}}
        (place / "config.json").write_text(json.dumps(config))
        queue = self.exact.get((folder.name.split("-again-")[0], state.name, move), [])
        chance = self.odds.get((state.name, move), 0.5)
        passed = queue.pop() if queue and not fault else rng.random() < chance
        first = self.first_count(folder.name, state, move)
        failed_tokens = first != TOKENS[0]
        error = {"exception_type": "ChatError", "exception_message": "no reply"}
        if failed_tokens and rng.random() < 0.5:
            error["exception_message"] = "the restored chat has 9 tokens, not 8"
        full = fault == "disk" and not self.words and self.disk_rng.random() < 0.3
        if full:
            text = self.disk_rng.choice(DISK_TEXTS)
            error = {"exception_type": "OSError", "exception_message": f"docker: {text}"}
        spent: dict[str, Any] = dict(
            zip(("n_input_tokens", "n_cache_tokens", "n_output_tokens"), TOKENS, strict=True)
        )
        if self.quota is not None:
            early = self.runs <= self.quota_reset
            spent["metadata"] = {"quota_used": 0.79 if early else self.quota}
        broken = failed_tokens or full or fault == "exception"
        self.first_check = move == "keep" and export.checks_first(agent)
        self.write_record(place, move, fault, broken, first)
        rewards = {} if fault == "no_reward" else {"reward": float(passed)}
        started = START + timedelta(seconds=self.runs)
        result = {
            "config": config,
            "agent_result": None if broken or move == export.AS_IT_IS else spent,
            "verifier_result": {"rewards": rewards},
            "exception_info": error if broken else None,
            "started_at": started.isoformat(),
            "reward_valid": fault != "reward_invalid",
        }
        if fault != "missing":
            (place / "result.json").write_text(json.dumps(result))
        silent = self.sign is not None and self.write_sign(place, move)
        cut = name in self.cut or (failed_tokens and fault == "missing")

        def true(told: str) -> dict:
            reason = "exception" if failed_tokens and told != "disk" else told
            reason = "verifier_not_started" if silent and not reason else reason
            reason = "missing" if cut and told != "disk" else reason
            return self.true_run(folder, state, move, reason, passed) | {"trial": name}

        row = true(fault)
        if fault == "disk" and self.where == "record" and not (full or self.words):
            row["enough"] = true("")
        self.played.append(row)

    def write_sign(self, place: Path, move: str) -> bool:
        assert self.sign is not None
        path = place / "verifier" / "test-stdout.txt"
        silent = move != export.AS_IT_IS and self.sign_rng.random() < 0.2
        if path.parent.exists():
            return not self.words
        path.parent.mkdir()
        good = f"Downloading uv\n=== {self.sign.upper()} ===\n1 failed"
        text = self.sign_rng.choice(NO_NETWORK) if silent else good
        if text:
            path.write_text(text)
        (path.parent / "test-stderr.txt").write_text(self.sign)
        return silent

    def first_count(self, job: str, state: Path, move: str) -> int:
        if move != "keep":
            return TOKENS[0]
        start = json.loads((state / "environment" / START_FILE).read_text())
        assert start["next_input_tokens"] == TOKENS[0]
        return TOKENS[0] + (self.bad_tokens.get(state.name) == job)

    def true_run(
        self, folder: Path, state: Path, move: str, reason: str, passed: bool | None
    ) -> dict:
        job = folder.name.split("-again-")[0]
        reward = None if reason else float(bool(passed))
        file = {"file": folder.name}
        return file | {
            "job": job,
            "state": state.name,
            "move": move,
            "reason": reason,
            "reward": reward,
        }

    def write_record(self, place: Path, move: str, fault: str, broken: bool, first: int) -> None:
        rng = self.rng
        replies = rng.choice((1, 2, 3, 5, 9)) if move == "pool" else rng.randint(1, 9)
        replies = 1 if place.name.rsplit("__", 1)[0] in self.short else replies
        head = f"midgame/{place.name.lower().replace('__', '-')}"
        observation, full = "There is enough free space. Error: invalid signature", ""
        if fault == "disk":
            where, sign = rng.choice(DISK_PLACES), rng.choice(DISK_TEXTS)
            full, self.where = where if where != "record" else "", where
            observation = sign if where == "record" else observation
            (place / "verifier").mkdir()
            (place / "verifier" / (full or DISK_PLACES[1])).write_text(sign if full else "ok")
        step = {"observation": observation, "image": "", "command": "ls"}
        call = dict(zip(("input_tokens", "cached_tokens", "output_tokens"), TOKENS, strict=True))
        calls = [{"message": f"m{part}", **call} for part in range(replies)]
        calls[0]["input_tokens"] = first
        outcome = "good" if first == TOKENS[0] else "bad"
        steps = [dict(step) for _ in range(max(1, replies - 1))]
        record: dict = {"first_step": 0, "session": "s", "steps": steps, "calls": calls}
        if self.first_check:
            check = {"mode": "first_request", "wanted": TOKENS[0], "seen": first}
            record["token_check"] = check | {"outcome": outcome}
        record["history"] = [f"text {part}" for part in range(2 * replies)]
        if move == "pool":
            kept = rng.randint(1, replies - 1) if replies > 1 else None
            record |= {"kept_step": kept, "kept_image": f"{head}:step-{kept}" if kept else ""}
            record |= {"final_image": "" if broken else f"{head}:final", "image_problems": []}
            names = [record["kept_image"], record["final_image"]]
            self.images |= {name: 1_100_000_000 for name in names if name}
            if not broken:
                (place / "agent" / CHAT_FILE).write_text("{}")
        if move == export.AS_IT_IS and fault != "disk":
            return
        text = json.dumps(record)
        data = text.encode()
        if move != export.AS_IT_IS and rng.random() < self.fault_rate / 4:
            self.cut.add(place.name)
            short = data[: len(data) // 3]
            bad = data.replace(b"text 0", b"text \xff", 1)
            data = bad if fault == "disk" else rng.choice((short, bad))
        (place / "agent" / RECORD_FILE).write_bytes(data)

    def sizes(self) -> Path:
        path = self.root / "sizes.json"
        rows = [{"RepoTags": [name], "Size": size} for name, size in self.images.items()]
        path.write_text(json.dumps(rows))
        return path

    def true_counts(self, job: str) -> Counter:
        rows = [row for row in self.truth if row["job"] == job]
        return Counter((row["state"], row["move"], row["reason"], row["reward"]) for row in rows)
