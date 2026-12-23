import contextlib
import io
import json
import random
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from midgame import driver, export, freeze
from midgame._sim_fakes import Result, patched
from midgame._sim_report import check_no_tasks, check_report
from midgame.play import CHAT_FILE, RECORD_FILE, START_FILE
from midgame.runs import LONG_COMMANDS, ROW_KEYS, RUNS_PER_TASK, WAVE_SIZE, Job, next_job

START = datetime(2026, 12, 24, 3, 0, tzinfo=UTC)
PLAN = "# Plan\n\n## Frozen criteria\n\nText.\n\n## Notes\n"
RUN_FAULTS = ("disk", "missing", "exception", "reward_invalid", "no_reward")
FOREIGN = ("midgame/other-abc1234:step-2", "postgres:16", "midgame/alpha-2-zzzzzzz:final")
SECRETS = (
    "a.b@mail.example",
    "/Users/x/y",
    "/root/midgame",
    "sk-abcdefgh12345",
    "AKIAABCDEFGHIJKL",
)
SECRETS += ("ghp_abcdefgh1234", "0123456789abcdef0123456789abcdef01234567", "someuser")
TOKENS = (100_000, 60_000, 9_000)


class Harbor:
    def __init__(self, result: Result, root: Path, tasks: int) -> None:
        self.result, self.root = result, root
        self.rng = random.Random(f"midgame-driver/{result.seed}")
        self.home, self.experiment = root / "home", root / "experiment"
        self.tasks = [f"task-{number:02d}" for number in range(tasks)]
        self.images: dict[str, int] = dict.fromkeys(FOREIGN, 5)
        self.odds: dict[tuple[str, str], float] = {}
        self.exact: dict[tuple[str, str, str], list[bool]] = {}
        self.truth: list[dict] = []
        self.fault_rate = self.rng.choice((0.0, 0.1, 0.25))
        self.bad_tokens: set[str] = set()
        self.runs = 0
        self.experiment.mkdir()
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
            job = next_job(tuple(self.tasks), rows)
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
        job = json.loads(path.read_text())
        folder = Path(job["jobs_dir"]) / job["job_name"]
        rate = self.fault_rate if fault_rate is None else fault_rate
        for task in job["tasks"]:
            for agent in job["agents"]:
                for _ in range(job["n_samples"]):
                    self.trial(folder, Path(task["path"]), agent, rate)
        (folder / "config.json").write_text("{}")
        (folder / "result.json").write_text(json.dumps({"finished_at": START.isoformat()}))

    def trial(self, folder: Path, state: Path, agent: dict, rate: float) -> None:
        rng, move = self.rng, export.move_of(state.name, agent)
        self.runs += 1
        fault = rng.choice(RUN_FAULTS) if rng.random() < rate else ""
        if fault == "missing" and rng.random() < 0.5:
            self.truth.append(self.true_run(folder, state, move, "missing", None))
            return
        name = f"{state.name[:26].rstrip('-_')}__{rng.choice('AbCd')}{self.runs:06d}"
        place = folder / name
        (place / "agent").mkdir(parents=True)
        config = {"task": {"path": str(state)}, "agent": {"name": None, **agent}}
        (place / "config.json").write_text(json.dumps(config))
        queue = self.exact.get((folder.name.split("-again-")[0], state.name, move), [])
        chance = self.odds.get((state.name, move), 0.5)
        passed = queue.pop() if queue and not fault else rng.random() < chance
        failed_tokens = move == "keep" and state.name in self.bad_tokens and folder.name == "st-a"
        error = {"exception_type": "ChatError", "exception_message": "no reply"}
        if failed_tokens:
            error["exception_message"] = "the restored chat has 9 tokens, not 8"
        spent = dict(
            zip(("n_input_tokens", "n_cache_tokens", "n_output_tokens"), TOKENS, strict=True)
        )
        broken = failed_tokens or fault == "exception"
        self.write_record(place, state, move, fault, broken)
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
        reason = "exception" if failed_tokens and fault != "disk" else fault
        if failed_tokens and fault == "missing":
            reason = "missing"
        self.truth.append(self.true_run(folder, state, move, reason, passed))

    def true_run(
        self, folder: Path, state: Path, move: str, reason: str, passed: bool | None
    ) -> dict:
        job = folder.name.split("-again-")[0]
        reward = None if reason else float(bool(passed))
        return {"job": job, "state": state.name, "move": move, "reason": reason, "reward": reward}

    def write_record(self, place: Path, state: Path, move: str, fault: str, broken: bool) -> None:
        rng = self.rng
        replies = rng.choice((1, 2, 3, 5, 9)) if move == "pool" else rng.randint(1, 9)
        head = f"midgame/{place.name.lower().replace('__', '-')}"
        observation = "tar: No space left on device" if fault == "disk" else "Exit code: 0"
        step = {"observation": observation, "image": "", "command": "ls"}
        call = dict(zip(("input_tokens", "cached_tokens", "output_tokens"), TOKENS, strict=True))
        calls = [{"message": f"m{part}", **dict.fromkeys(call, 0)} for part in range(replies)]
        calls[0] |= call
        steps = [dict(step) for _ in range(max(1, replies - 1))]
        record: dict = {"first_step": 0, "session": "s", "steps": steps, "calls": calls}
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
        (place / "agent" / RECORD_FILE).write_text(json.dumps(record))

    def sizes(self) -> Path:
        path = self.root / "sizes.json"
        rows = [{"RepoTags": [name], "Size": size} for name, size in self.images.items()]
        path.write_text(json.dumps(rows))
        return path

    def true_counts(self, job: str) -> Counter:
        rows = [row for row in self.truth if row["job"] == job]
        return Counter((row["state"], row["move"], row["reason"], row["reward"]) for row in rows)


def finish(lab: Harbor, kind: str, require: Callable[..., None]) -> None:
    lab.refuse("does not exist", "again", "nothing")
    path = lab.home / f"st-{kind}.json"
    lab.refuse("not finished", "again", kind)
    lab.play(path)
    base = Counter()
    for row in lab.truth:
        if row["job"] == f"st-{kind}" and row["reason"]:
            base[row["state"], row["move"]] += 1
    lab.expect("again", kind)
    jobs = sorted(lab.home.glob(f"st-{kind}-again-*.json"))
    cells = Counter()
    for job in jobs:
        cells.update(export.expected_cells(json.loads(job.read_text())))
        lab.play(job, 0.05)
    require("only_lost_runs_run_again", cells == base, (cells, base))
    if jobs:
        lab.refuse("ran again once already", "again", kind)
    rows = [row for job in (path, *jobs) for row in export.job_rows(job)]
    seen = Counter(
        (
            row["state"],
            row["move"],
            row["unmeasured_reason"] or "",
            row["reward"] if row["graded"] else None,
        )
        for row in rows
    )
    require("each_run_is_exported_once", seen == lab.true_counts(f"st-{kind}"), seen)


def check_draw(lab: Harbor, task: str, count: int, require: Callable[..., None]) -> dict:
    good = []
    for job in sorted(lab.home.glob(f"st-pool-{task}*.json")):
        for row in export.job_rows(job):
            if row["graded"] and row["replies"] >= 2:
                place = lab.home / "jobs" / job.stem / row["trial"]
                record = json.loads((place / "agent" / RECORD_FILE).read_text())
                good.append((row["trial"], record["kept_step"], record["kept_image"]))
    lab.expect("draw", task)
    lab.refuse("drawn already", "draw", task)
    drawn = json.loads((lab.home / "supervisor-test" / f"draw-{task}.json").read_text())
    require("too_few_runs_leave", bool(drawn["leaves"]) == (len(good) < count), drawn["leaves"])
    if drawn["leaves"]:
        require("a_task_that_leaves_has_no_state", not drawn["moments"] and not drawn["origin"])
        return drawn
    rng = random.Random(f"midgame-supervisor-test-1/{task}")
    wanted = rng.sample(sorted(good), count)
    found = []
    for moment in drawn["moments"]:
        state = lab.home / "states-st" / moment["state"]
        start = json.loads((state / "environment" / START_FILE).read_text())
        require(
            "the_state_uses_its_image", f'"{moment["image"]}"' in (state / "task.toml").read_text()
        )
        found.append((moment["trial"], start["step"], moment["image"]))
    require("the_seeded_draw", found == wanted, (found, wanted))
    origin = lab.home / "states-st" / drawn["origin"]
    start = json.loads((origin / "environment" / START_FILE).read_text())
    good_origin = start == {"step": 0} and f'"base/{task}:1"' in (origin / "task.toml").read_text()
    require("restart_uses_the_original_files", good_origin and origin.name.endswith("-s0"))
    require("the_final_of_the_first_run", drawn["final"]["trial"] == min(good)[0], drawn["final"])
    return drawn


def check_removal(lab: Harbor, drawn: list[dict], require: Callable[..., None]) -> None:
    before = dict(lab.images)
    keep = {moment["image"] for item in drawn for moment in item["moments"]}
    keep |= {item["final"]["image"] for item in drawn if item["final"]}
    out = lab.expect("remove")
    require("a_dry_run_removes_nothing", lab.images == before and out.count("would remove") > 0)
    path = lab.home / "supervisor-test" / f"draw-{drawn[0]['task']}.json"
    saved = path.read_text()
    for name in (*FOREIGN, f"base/{drawn[0]['task']}:1"):
        item = json.loads(saved)
        path.write_text(json.dumps({**item, "remove": [*item["remove"], name]}))
        lab.refuse("belongs to no pool run", "remove", "--really")
    path.write_text(saved)
    require("a_refused_removal_removes_nothing", lab.images == before)
    lab.expect("remove", "--really")
    own = {name for name in before if name.startswith("midgame/task-")}
    require("only_unused_images_go", set(before) - set(lab.images) == own - keep)


def check_batches(
    lab: Harbor, drawn: list[dict], bad: set[str], require: Callable[..., None]
) -> None:
    lab.expect("batch", "a")
    lab.expect("batch", "b")
    jobs = [json.loads((lab.home / f"st-{name}.json").read_text()) for name in ("a", "b")]
    same = all(jobs[0][key] == jobs[1][key] for key in ("tasks", "agents", "n_samples"))
    require("both_batches_have_the_same_content", same)
    wanted = {}
    for item in drawn:
        if not item["leaves"] and item["task"] not in bad:
            wanted[item["origin"], "restart"] = 16
            for moment in item["moments"]:
                wanted |= {(moment["state"], move): 8 for move in ("keep", "clear")}
    cells = export.expected_cells(jobs[0])
    require("each_batch_has_its_runs", cells == wanted, cells)
    require("at_most_3_at_once", all(job["n_concurrent_trials"] == 3 for job in jobs))


def check_private(lab: Harbor, require: Callable[..., None]) -> None:
    text = (lab.home / "supervisor-test" / "export-a.jsonl").read_text()
    for secret in SECRETS:
        try:
            export.refuse_private(text + json.dumps({"exception_type": secret}), ("someuser",))
        except ValueError:
            continue
        require("private_text_is_refused", False, secret)
    export.refuse_private(text, ("someuser",))
    folder = next(path for path in (lab.home / "jobs" / "st-a").iterdir() if path.is_dir())
    result = folder / "result.json"
    saved = result.read_text() if result.exists() else None
    info = {"exception_type": SECRETS[0], "exception_message": ""}
    result.write_text(json.dumps({"exception_info": info}))
    lab.refuse("private text", "export", "a")
    if saved is None:
        result.unlink()
    else:
        result.write_text(saved)


def break_gates(lab: Harbor, drawn: list[dict]) -> tuple[set[str], set[str]]:
    early, late = set(), set()
    for item in drawn:
        kind = lab.rng.choice(("", "", "", "final", "size", "tokens"))
        if item["leaves"] or not kind:
            continue
        (late if kind == "tokens" else early).add(item["task"])
        if kind == "size":
            lab.images[item["moments"][-1]["image"]] = 1_300_000_001
        if kind == "tokens":
            lab.bad_tokens.add(item["moments"][0]["state"])
        if kind == "final":
            item["final"]["reward"] = 1 - item["final"]["reward"]
    return early, late


def play_finals(lab: Harbor, drawn: list[dict]) -> None:
    lab.expect("final")
    path = lab.home / "st-final.json"
    for item in drawn:
        if item["final"]:
            key = ("st-final", item["final"]["state"], export.AS_IT_IS)
            lab.exact[key] = [bool(item["final"]["reward"])]
    lab.play(path, 0.0)


def driver_run(lab: Harbor, band: int) -> tuple[list[dict], set[str]]:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        lab.result.require("driver", invariant, good, detail)

    ledger = lab.screen(band)
    lines = ledger.read_text().splitlines(keepends=True)
    last = json.loads(lines[-1])["job"]
    early = lab.root / "early.jsonl"
    early.write_text("".join(line for line in lines if json.loads(line)["job"] != last))
    lab.refuse("the screen is not finished", "tasks", "--ledger", str(early))
    lab.expect("tasks", "--ledger", str(ledger))
    lab.refuse("exists already", "tasks", "--ledger", str(ledger))
    chosen = json.loads((lab.home / "supervisor-test" / "tasks.json").read_text())
    size, count = (8, 3) if len(lab.band) >= 8 else (5, 4)
    wanted = lab.band[:size] if len(lab.band) >= 5 else []
    require("the_first_tasks_in_band", chosen["tasks"] == wanted, chosen)
    require("moments_of_a_task", chosen["moments_per_task"] == count)
    if not wanted:
        check_no_tasks(lab.home, lab.experiment, ledger, require)
        return [], set()
    plan, drawn = lab.experiment / "plan.md", []
    plan.write_text(PLAN.replace("Text", "Other text"))
    lab.refuse("the freeze check fails: plan.md", "pool", wanted[0])
    plan.write_text(PLAN)
    for task in wanted:
        lab.expect("pool", task)
        kwargs = json.loads((lab.home / f"st-pool-{task}.json").read_text())["agents"][0]["kwargs"]
        record = {"record_one": "midgame-supervisor-test-1", "record_final": True}
        require("the_pool_agent", kwargs == {"steps_max": 24, **record}, kwargs)
        finish(lab, f"pool-{task}", require)
        drawn.append(check_draw(lab, task, count, require))
    check_removal(lab, drawn, require)
    if all(item["leaves"] for item in drawn):
        return drawn, set(wanted)
    early, late = break_gates(lab, drawn)
    lab.refuse("does not exist", "batch", "a")
    lab.expect("gates", "--sizes", str(lab.sizes()))
    if any(not item["leaves"] and item["task"] not in early for item in drawn):
        lab.refuse("final_state is unmeasured", "batch", "a")
    play_finals(lab, drawn)
    lab.expect("gates", "--sizes", str(lab.sizes()))
    leaves = {item["task"] for item in drawn if item["leaves"]} | early
    if leaves == set(wanted):
        lab.refuse("no task is left", "batch", "a")
        return drawn, leaves
    check_batches(lab, drawn, early, require)
    for batch in ("a", "b"):
        finish(lab, batch, require)
        lab.expect("export", batch)
    lab.expect("export", "pool")
    lab.expect("export", "final")
    check_private(lab, require)
    lab.expect("gates", "--sizes", str(lab.sizes()))
    table = json.loads((lab.home / "supervisor-test" / "gates.json").read_text())
    left = {task for task, row in table.items() if row["leaves"]}
    require("the_gates_find_each_bad_task", left == leaves | late, (left, leaves, late))
    tasks = {item["task"]: item for item in drawn if not item["leaves"]}
    stay = {name: item for name, item in tasks.items() if name not in leaves | late}
    check_report(lab.home, lab.experiment, ledger, lab.truth, stay, require)
    return drawn, leaves | late


def driver_world(result: Result) -> None:
    rng = random.Random(f"midgame-driver-size/{result.seed}")
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        lab = Harbor(result, Path(raw).resolve(), 12)
        driver_run(lab, rng.choice((3, 5, 6, 8, 9)))
        result.scenarios += lab.runs
        result.events.append([lab.runs, len(lab.images)])
