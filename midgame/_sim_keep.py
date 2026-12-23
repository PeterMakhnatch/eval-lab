import asyncio
import json
import math
import random
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from harbor.models.agent.context import AgentContext

from midgame._sim_agent import STEPS_MAX, TASKS, Lab, drive, refused
from midgame._sim_fakes import MODEL, SNAPSHOT_FAULTS, Result, Trial, VirtualLoop, fake_services
from midgame.harbor_agent import MidgameAgent
from midgame.keep_one import KeepOne
from midgame.play import RECORD_FILE

RUNS = 12
LENGTHS = range(1, 14)
RUNS_PER_LENGTH = 600
Z_MAX = 5.0


def drawn_step(seed: str, trial: str, replies: int) -> int | None:
    rng, kept = random.Random(f"{seed}/{trial}"), None
    for step in range(1, replies):
        kept = step if rng.random() < 1 / step else kept
    return kept


def check_run(lab: Lab, trial: Trial, seed: str, folder: Path, error: str, final: bool) -> None:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        lab.result.require(f"keep.{trial.name}", invariant, good, detail)

    head = f"midgame/{trial.name.lower().replace('__', '-')}:"
    images = [name.removeprefix(head) for name in trial.own_images()]
    require("no_process_is_left", all(p.returncode is not None for p in trial.processes))
    path = folder / RECORD_FILE
    if not path.exists():
        require("no_image_without_a_record", not images and trial.asked == 0, images)
        return
    record = json.loads(path.read_text())
    kept, problems = record["kept_step"], record["image_problems"]
    stopped = error == "TimeoutError"
    broken = trial.injected in SNAPSHOT_FAULTS
    require("an_image_fault_is_recorded", bool(problems) or stopped or not broken, trial.injected)
    require("an_image_fault_ends_the_run", bool(error) or not problems)
    require("only_a_fault_or_a_stop_is_a_problem", broken or stopped or not problems, problems)
    if problems and (stopped or trial.injected == "removal_fails"):
        named = any("is not removed" in problem for problem in problems)
        require("a_failed_removal_names_its_image", named or stopped, problems)
        return
    require("the_drawn_step", kept == drawn_step(seed, trial.name, trial.replies), kept)
    wanted = [] if kept is None else [f"step-{kept}"]
    if final and not error:
        wanted = ["final", *wanted]
        require("the_final_files", trial.images[head + "final"] == trial.container.log)
    require("only_the_kept_image_stays", images == wanted, (images, wanted))
    name = f"{head}final" if "final" in wanted else ""
    require("the_record_names_the_final_image", record["final_image"] == name)
    if kept is not None:
        ran = [step["command"] for step in record["steps"][:kept] if step["command"]]
        require("the_kept_files_are_those_of_the_step", trial.images[head + f"step-{kept}"] == ran)
        require("the_record_names_the_images", record["kept_image"] == f"{head}step-{kept}")


def one_run(lab: Lab, number: int) -> None:
    loop, rng = VirtualLoop(), lab.rng
    trial = lab.new_trial(lab.root / "tasks" / TASKS[number % len(TASKS)], "restart", True, loop)
    trial.keeps_one, final, seed = True, rng.random() < 0.5, f"keep/{rng.random()}"
    folder, state = lab.root / "keep" / trial.name / "agent", lab.root / "tasks" / TASKS[0]
    folder.mkdir(parents=True)
    others = set(lab.images)
    limit, error = rng.uniform(5, 300) if rng.random() < 0.4 else 100_000, ""
    with fake_services(trial, lab.home):
        agent = MidgameAgent(
            folder,
            model_name=MODEL,
            steps_max=STEPS_MAX,
            record_one=seed,
            record_final=final,
        )
        work = drive(agent, trial, state, AgentContext())
        try:
            loop.run_until_complete(asyncio.wait_for(work, limit))
        except Exception as caught:
            error = type(caught).__name__
        finally:
            loop.close()
    lab.result.require(f"keep.{trial.name}", "other_images_stay", others <= set(lab.images))
    check_run(lab, trial, seed, folder, error, final)
    lab.result.events.append([trial.name, error, trial.own_images(), trial.commits])


def check_options(lab: Lab) -> None:
    folder = lab.root / "options" / "agent"
    folder.mkdir(parents=True)
    cases: tuple[tuple[dict[str, Any], str], ...] = (
        ({"record_one": "x", "record": True}, "without record"),
        ({"record_one": "x", "resume": True}, "without resume"),
        ({"record_one": " "}, "needs a seed text"),
        ({"record_final": True}, "only with record_one"),
    )
    for options, text in cases:
        good = refused(lambda options=options: MidgameAgent(folder, **options), ValueError, text)
        lab.result.require("keep.options", "wrong_options_are_refused", good, options)


def keep_world(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        lab = Lab(result, Path(raw).resolve())
        (lab.home / "empty").mkdir(parents=True)
        check_options(lab)
        for number in range(RUNS):
            one_run(lab, number)
        result.scenarios += RUNS


async def draw_run(
    seed: str, trial: str, replies: int, capped: bool
) -> tuple[KeepOne, set, int, int]:
    images, commits, most = set(), 0, 0

    async def docker(*args: str) -> str:
        if args[1] == "rm":
            images.remove(args[-1])
        return "id" if args[-1] in images else ""

    async def commit(image: str) -> None:
        nonlocal commits, most
        images.add(image)
        commits, most = commits + 1, max(most, len(images))

    keeper = KeepOne("run", seed, trial, docker, commit)
    for step in range(1, replies + capped):
        await keeper.after_step(step)
    await keeper.finish(replies, False)
    return keeper, images, commits, most


def measure_draws(seed: int, result: Result) -> dict[str, float]:
    loop, table = VirtualLoop(), {}
    for replies in LENGTHS:
        counts, commits, most = Counter(), 0, 0
        for run in range(RUNS_PER_LENGTH):
            capped = run % 2 == 0
            work = draw_run(f"draws/{seed}", f"run{replies}-{run}", replies, capped)
            keeper, images, used, peak = loop.run_until_complete(work)
            counts[keeper.kept] += 1
            commits, most = commits + used * (not capped), max(most, peak)
            wanted = set() if replies < 2 else {f"midgame/run:step-{keeper.kept}"}
            result.require(
                f"draws.{replies}", "only_the_kept_image_stays", images == wanted, images
            )
        result.scenarios += RUNS_PER_LENGTH
        result.require(f"draws.{replies}", "at_most_2_images", most <= 2, most)
        cells = replies - 1
        allowed = set(range(1, replies)) or {None}
        result.require(f"draws.{replies}", "only_a_moment_is_kept", set(counts) <= allowed, counts)
        if cells >= 2:
            mean = RUNS_PER_LENGTH / cells
            chi = sum((counts[step] - mean) ** 2 / mean for step in range(1, replies))
            z = (chi - (cells - 1)) / math.sqrt(2 * (cells - 1))
            result.require(f"draws.{replies}", "the_kept_step_is_uniform", z <= Z_MAX, f"z={z:.1f}")
        table[f"commits_{cells}_steps"] = round(2 * commits / RUNS_PER_LENGTH, 3)
    loop.close()
    return table
