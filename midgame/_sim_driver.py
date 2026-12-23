import contextlib
import io
import json
import random
import shutil
import subprocess
import tempfile
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from midgame import driver, export, freeze
from midgame._sim_fakes import Result, patched
from midgame._sim_report import Require, check_no_tasks, check_report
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
        self.bad_tokens: dict[str, str] = {}
        self.cut: set[str] = set()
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
        failed_tokens = self.wrong_count(folder.name, state, move)
        error = {"exception_type": "ChatError", "exception_message": "no reply"}
        if failed_tokens:
            error["exception_message"] = "the restored chat has 9 tokens, not 8"
        spent = dict(
            zip(("n_input_tokens", "n_cache_tokens", "n_output_tokens"), TOKENS, strict=True)
        )
        broken = failed_tokens or fault == "exception"
        self.write_record(place, move, fault, broken)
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

    def wrong_count(self, job: str, state: Path, move: str) -> bool:
        if move != "keep":
            return False
        start = json.loads((state / "environment" / START_FILE).read_text())
        asked = TOKENS[0] + (self.bad_tokens.get(state.name) == job)
        return asked != start["next_input_tokens"]

    def true_run(
        self, folder: Path, state: Path, move: str, reason: str, passed: bool | None
    ) -> dict:
        job = folder.name.split("-again-")[0]
        reward = None if reason else float(bool(passed))
        return {"job": job, "state": state.name, "move": move, "reason": reason, "reward": reward}

    def write_record(self, place: Path, move: str, fault: str, broken: bool) -> None:
        rng = self.rng
        replies = rng.choice((1, 2, 3, 5, 9)) if move == "pool" else rng.randint(1, 9)
        head = f"midgame/{place.name.lower().replace('__', '-')}"
        observation, full = "There is enough free space. Error: invalid signature", ""
        if fault == "disk":
            where, sign = rng.choice(DISK_PLACES), rng.choice(DISK_TEXTS)
            full = where if where != "record" else ""
            observation = sign if where == "record" else observation
            (place / "verifier").mkdir()
            (place / "verifier" / (full or DISK_PLACES[1])).write_text(sign if full else "ok")
        step = {"observation": observation, "image": "", "command": "ls"}
        call = dict(zip(("input_tokens", "cached_tokens", "output_tokens"), TOKENS, strict=True))
        calls = [{"message": f"m{part}", **call} for part in range(replies)]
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
        text = json.dumps(record)
        if move == "pool" and fault != "disk" and rng.random() < self.fault_rate / 2:
            self.cut.add(place.name)
            text = text[: len(text) // 3]
        (place / "agent" / RECORD_FILE).write_text(text)

    def sizes(self) -> Path:
        path = self.root / "sizes.json"
        rows = [{"RepoTags": [name], "Size": size} for name, size in self.images.items()]
        path.write_text(json.dumps(rows))
        return path

    def true_counts(self, job: str) -> Counter:
        rows = [row for row in self.truth if row["job"] == job]
        return Counter((row["state"], row["move"], row["reason"], row["reward"]) for row in rows)


def finish(lab: Harbor, kind: str, require: Require) -> None:
    lab.refuse("does not exist", "again", "nothing")
    path = lab.home / f"st-{kind}.json"
    lab.refuse("not finished", "again", kind)
    lab.play(path)
    base = Counter()
    for row in lab.truth:
        if row["job"] == f"st-{kind}" and row["reason"]:
            base[row["state"], row["move"]] += 1
    if kind.startswith("pool-") and base:
        lab.refuse("must run again before the draw", "draw", kind.removeprefix("pool-"))
    lab.expect("again", kind)
    jobs = sorted(lab.home.glob(f"st-{kind}-again-*.json"))
    cells = Counter()
    for job in jobs:
        cells.update(export.expected_cells(json.loads(job.read_text())))
        lab.play(job, 0.05)
    require("only_lost_runs_run_again", cells == base, (cells, base))
    if jobs:
        lab.refuse("ran again once already", "again", kind)
        lab.refuse("is a retry", "again", jobs[0].stem.removeprefix("st-"))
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


def check_draw(lab: Harbor, task: str, count: int, require: Require) -> dict:
    good = []
    for job in sorted(lab.home.glob(f"st-pool-{task}*.json")):
        for row in export.job_rows(job):
            if row["graded"] and row["trial"] not in lab.cut and row["replies"] >= 2:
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


def check_strangers(lab: Harbor, task: str, path: Path) -> None:
    folder, other = lab.home / "jobs" / f"st-pool-{task}", lab.root / "other__ABC1234"
    trial = next(place for place in folder.iterdir() if (place / "config.json").exists())
    (other / "agent").mkdir(parents=True)
    names = {"kept_image": FOREIGN[0], "final_image": "", "image_problems": [], "kept_step": 2}
    (other / "agent" / RECORD_FILE).write_text(json.dumps({**names, "steps": [], "calls": []}))
    drawn = json.loads(path.read_text())
    path.write_text(json.dumps({**drawn, "remove": [FOREIGN[0]]}))
    stranger = folder / other.name
    stranger.mkdir()
    lab.refuse("belongs to no pool run", "remove", "--really")
    stranger.rmdir()
    (other / "config.json").write_text((trial / "config.json").read_text())
    stranger.symlink_to(other)
    lab.refuse("belongs to no pool run", "remove", "--really")
    stranger.unlink()
    shutil.copytree(other, stranger)
    config = json.loads((other / "config.json").read_text())
    config["task"]["path"] = f"/other/{task}"
    (stranger / "config.json").write_text(json.dumps(config))
    lab.refuse("belongs to no run of the job file", "remove", "--really")
    shutil.rmtree(stranger)


def check_removal(lab: Harbor, drawn: list[dict], require: Require) -> None:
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
    check_strangers(lab, drawn[0]["task"], path)
    path.write_text(saved)
    require("a_refused_removal_removes_nothing", lab.images == before)
    lab.expect("remove", "--really")
    cut = tuple(f"midgame/{name.lower().replace('__', '-')}:" for name in lab.cut)
    own = {name for name in before if name.startswith("midgame/task-") and not name.startswith(cut)}
    require("only_unused_images_go", set(before) - set(lab.images) == own - keep)


def check_batches(
    lab: Harbor, drawn: list[dict], bad: set[str], fewer: bool, require: Require
) -> None:
    if fewer:
        lab.refuse("--fewer goes on", "batch", "a")
    out = lab.expect("batch", "a", *(["--fewer"] if fewer else []))
    require("fewer_tasks_are_said", ("FEWER TASKS" in out) == fewer, out)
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


def check_private(lab: Harbor, require: Require) -> None:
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
    for kind, text in (
        ("ghp_abcdefgh1234", "private text"),
        ("run__ghp_abcdefgh1234", "private text"),
        ("The agent said no", "not a plain name"),
        ("E" * 81, "not a plain name"),
        ("E." * 41, "not a plain name"),
    ):
        info = {"exception_type": kind, "exception_message": ""}
        result.write_text(json.dumps({"exception_info": info}))
        lab.refuse(text, "export", "a")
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
            lab.bad_tokens[item["moments"][0]["state"]] = lab.rng.choice(("st-a", "st-b"))
        if kind == "final":
            item["final"]["reward"] = 1 - item["final"]["reward"]
    return early, late


def play_finals(lab: Harbor, drawn: list[dict]) -> None:
    before = set(lab.home.glob("st-final*.json"))
    lab.expect("final")
    lab.refuse("without a replay job", "final")
    (path,) = set(lab.home.glob("st-final*.json")) - before
    for item in drawn:
        if item["final"]:
            key = (path.stem, item["final"]["state"], export.AS_IT_IS)
            lab.exact[key] = [bool(item["final"]["reward"])]
    lab.play(path, 0.0)


def check_ledger(lab: Harbor, ledger: Path) -> None:
    lines = ledger.read_text().splitlines(keepends=True)
    rows = [json.loads(line) for line in lines]
    broken = lab.root / "broken.jsonl"
    broken.write_text("".join(line for line in lines if json.loads(line)["job"] != rows[-1]["job"]))
    lab.refuse("the screen is not finished", "tasks", "--ledger", str(broken))
    place = next(place for place, row in enumerate(rows) if row["graded"])
    for changes, text in (
        ({"exception_type": "ChatError"}, "has an exception"),
        ({"reward": None}, "graded without a reward"),
        ({"graded": False}, "does not allow"),
        ({"unmeasured_reason": "disk"}, "does not allow"),
    ):
        changed = json.dumps({**rows[place], **changes}) + "\n"
        broken.write_text("".join([*lines[:place], changed, *lines[place + 1 :]]))
        lab.refuse(text, "tasks", "--ledger", str(broken))
    broken.write_text("".join([*lines, lines[place]]))
    lab.refuse("is listed twice", "tasks", "--ledger", str(broken))


def make_pools(lab: Harbor, tasks: list[str], count: int, require: Require) -> list[dict]:
    drawn = []
    for task in tasks:
        lab.expect("pool", task)
        kwargs = json.loads((lab.home / f"st-pool-{task}.json").read_text())["agents"][0]["kwargs"]
        record = {"record_one": "midgame-supervisor-test-1", "record_final": True}
        require("the_pool_agent", kwargs == {"steps_max": 24, **record}, kwargs)
        finish(lab, f"pool-{task}", require)
        drawn.append(check_draw(lab, task, count, require))
    return drawn


def replace(lab: Harbor, ledger: Path, gone: set[str], require: Require) -> list[str]:
    old = json.loads((lab.home / "supervisor-test" / "tasks.json").read_text())
    if set(old["in_band"]) - set(old["tasks"]) - set(old["without"]):
        lab.refuse("replace with tasks --without", "batch", "a")
        lab.refuse("replace with tasks --without", "batch", "a", "--fewer")
    lab.expect("tasks", "--ledger", str(ledger), "--without", *sorted(gone))
    new = json.loads((lab.home / "supervisor-test" / "tasks.json").read_text())
    wanted = [task for task in lab.band if task not in gone][: old["design_tasks"]]
    require("the_next_task_in_band", new["tasks"] == wanted, new)
    require("the_design_stays", new["design_tasks"] == old["design_tasks"], new)
    return [task for task in new["tasks"] if task not in old["tasks"]]


def settle(
    lab: Harbor, ledger: Path, drawn: list[dict], count: int, require: Require
) -> tuple[list[dict], set[str], set[str]]:
    items, gone, late, fresh = list(drawn), set(), set(), list(drawn)
    for _ in range(len(lab.tasks)):
        early, more = break_gates(lab, fresh)
        late |= more
        sizes = ("gates", "--sizes", str(lab.sizes()))
        lab.expect(*sizes)
        stay = [item for item in fresh if not item["leaves"]]
        if stay:
            play_finals(lab, fresh)
            lab.expect(*sizes)
        gone |= early | {item["task"] for item in fresh if item["leaves"]}
        added = replace(lab, ledger, gone, require) if gone & {i["task"] for i in fresh} else []
        fresh = make_pools(lab, added, count, require)
        items += fresh
        if not fresh:
            lab.expect(*sizes)
            return items, gone, late
        lab.refuse("make it again", "batch", "a")
    raise AssertionError("the replacement of tasks does not end")


def driver_run(lab: Harbor, band: int) -> tuple[list[dict], set[str]]:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        lab.result.require("driver", invariant, good, detail)

    ledger = lab.screen(band)
    check_ledger(lab, ledger)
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
    plan = lab.experiment / "plan.md"
    plan.write_text(PLAN.replace("Text", "Other text"))
    lab.refuse("the freeze check fails: plan.md", "pool", wanted[0])
    plan.write_text(PLAN)
    drawn = make_pools(lab, wanted, count, require)
    check_removal(lab, drawn, require)
    lab.refuse("does not exist", "batch", "a")
    drawn, gone, late = settle(lab, ledger, drawn, count, require)
    stay = [item for item in drawn if item["task"] not in gone]
    if not stay:
        lab.refuse("no task is left", "batch", "a", "--fewer")
        return drawn, gone
    check_batches(lab, drawn, gone, len(stay) != size, require)
    for batch in ("a", "b"):
        finish(lab, batch, require)
        lab.expect("export", batch)
    lab.expect("export", "pool")
    lab.expect("export", "final")
    check_private(lab, require)
    lab.expect("gates", "--sizes", str(lab.sizes()))
    table = json.loads((lab.home / "supervisor-test" / "gates.json").read_text())
    left = {task for task, row in table.items() if row["leaves"]}
    require("the_gates_find_each_bad_task", left == late, (left, gone, late))
    tasks = {item["task"]: item for item in stay if item["task"] not in late}
    check_report(lab.home, lab.experiment, ledger, lab.truth, tasks, require)
    return drawn, gone | late


def driver_world(result: Result) -> None:
    rng = random.Random(f"midgame-driver-size/{result.seed}")
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        lab = Harbor(result, Path(raw).resolve(), 12)
        driver_run(lab, rng.choice((3, 5, 6, 8, 9)))
        result.scenarios += lab.runs
        result.events.append([lab.runs, len(lab.images)])
