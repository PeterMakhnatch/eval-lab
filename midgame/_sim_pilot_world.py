import contextlib
import io
import json
import random
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path

from midgame import pilot, spread
from midgame._sim_fakes import Result, patched
from midgame._sim_harbor import START, TOKENS, Harbor
from midgame._sim_spread_rows import planned_tasks
from midgame.desk import Desk
from midgame.pilot_ledger import job_name
from midgame.play import CHAT_FILE, START_FILE
from midgame.points import write_origin
from midgame.spread_design import ATTEMPTS_MAX, BLOCKS, FAMILIES, SLOTS, TASKS

SLOT = re.compile(r"/b([1-8])-a([1-3])/s([0-9]{2})/[^/]+$")
QUIET = 5_000_000_000.0
Truth = dict[tuple[int, int, int], dict]


class PilotLab(Harbor):
    def __init__(self, result: Result, root: Path) -> None:
        super().__init__(result, root, len(FAMILIES) * TASKS)
        self.rng = random.Random(f"midgame-pilot/{result.seed}")
        self.fault_rate = self.rng.choice((0.0, 0.03, 0.12))
        self.sure_step = "open"
        self.changed: dict[str, dict] = {}
        self.table = self.make_tasks()
        self.make_states()
        self.design_path = root / "design.json"
        self.make_design()
        self.alive: list[str] = []
        self.now = QUIET
        self.during: Callable[[], None] | None = None
        self.launched: Counter[str] = Counter()

    def sure(self, invariant: str, good: object, detail: object = "") -> None:
        self.result.require(f"pilot.{self.sure_step}", invariant, bool(good), detail)

    def make_tasks(self) -> dict[str, dict]:
        table = planned_tasks(self.rng, self.tasks)
        chosen = set(self.rng.sample(self.tasks, TASKS))
        for name, task in table.items():
            task["family"] = FAMILIES[name in chosen]
        return table

    def make_state(self, task: str, state: str) -> None:
        folder, step = self.home / "states-st" / state, int(state.rsplit("-s", 1)[1])
        (folder / "environment").mkdir(parents=True)
        image = f"midgame/{state.rsplit('-', 1)[0]}:step-{step}"
        (folder / "task.toml").write_text(f'[environment]\ndocker_image = "{image}"\n')
        start: dict = {"step": step}
        if step:
            start |= {"session": "s", "message": "m", "next_input_tokens": TOKENS[0]}
            (folder / "environment" / CHAT_FILE).write_text("{}")
        (folder / "environment" / START_FILE).write_text(json.dumps(start))

    def make_states(self) -> None:
        for name, task in self.table.items():
            middle = self.rng.random()
            for state in (*task["keep"], task["restart"]):
                self.make_state(name, state)
            for state in task["keep"]:
                self.odds[state, "keep"] = self.rng.choice((0.1, middle, 0.9))
            assert write_origin(self.home / "tasks" / name, self.home / "states-st")
            for state in (task["restart"], task["original"]):
                self.odds[state, "restart"] = middle

    def make_design(self) -> None:
        listed, seed = self.root / "tasks.json", str(self.rng.getrandbits(32))
        listed.write_text(json.dumps(self.table))
        code, _, errors = self.tool(
            spread.main, "design", str(listed), str(self.design_path), "--seed", seed
        )
        self.sure("a_design_is_made", code == 0, errors)
        self.design = json.loads(self.design_path.read_text())
        self.plan = {(run["block"], run["slot"]): run for run in self.design["schedule"]}

    def tool(self, main, *words: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(words))
        return code, out.getvalue(), err.getvalue()

    def run(self, *words: str) -> tuple[int, str, str]:
        places = ["--home", str(self.home), "--experiment", str(self.experiment)]
        with self.outside():
            return self.tool(pilot.main, *places, "--design", str(self.design_path), *words)

    def outside(self) -> contextlib.AbstractContextManager[None]:
        return patched((pilot, "live_runs", self.look), (pilot, "clock", lambda: self.now))

    def look(self, home: Path) -> list[str]:
        assert home == self.home
        during, self.during = self.during, None
        if during is not None:
            during()
        return self.alive

    def start(self, launch: str, *, crash: bool = False, desk: Desk | None = None) -> str:
        def starter(path: Path) -> None:
            job, _, number = launch.rpartition("-l")
            self.sure("a_launch_is_in_the_ledger", f'"claimed", "job": "{job}"' in self.text())
            self.sure("a_launch_has_its_job_file", path.stem == job and int(number), path)
            if crash:
                raise OSError("the launcher stopped")
            self.launched[job] += 1
            self.sure("a_job_is_launched_once", self.launched[job] == 1, launch)

        design, errors = self.design_path, io.StringIO()
        with self.outside(), contextlib.redirect_stderr(errors):
            try:
                mine = desk or Desk(self.home, self.experiment)
                pilot.claim_launch(mine, design, launch, starter)
            except (OSError, ValueError) as error:
                return str(error)
        return ""

    def refuse_launch(self, text: str, launch: str) -> None:
        before = self.picture()
        told = self.start(launch)
        same = before == self.picture()
        self.sure("the_launch_is_refused", bool(told) and text in told and same, (launch, told))

    def text(self) -> str:
        return self.ledger.read_text()

    def expect(self, *words: str) -> str:
        code, out, err = self.run(*words)
        self.sure("the_command_works", code == 0, (words, err.splitlines()[-1:]))
        return out.strip()

    def refuse(self, text: str, *words: str) -> None:
        before = self.picture()
        code, _, err = self.run(*words)
        self.sure("the_command_refuses", code == 1 and text in err, (words, text, code, err[-200:]))
        same = before == self.picture()
        self.sure("a_refusal_writes_nothing", same, words)

    def picture(self) -> dict[str, bytes]:
        paths = [*self.home.glob("st-*.json"), *(self.home / "supervisor-test").glob("*.json*")]
        return {str(path): path.read_bytes() for path in paths}

    @property
    def ledger(self) -> Path:
        return self.home / "supervisor-test" / "pilot-ledger.jsonl"

    def job(self, block: int, attempt: int) -> Path:
        return self.home / f"{job_name(block, attempt)}.json"

    def true_run(
        self, folder: Path, state: Path, move: str, reason: str, passed: bool | None
    ) -> dict:
        return super().true_run(folder, state, move, reason, passed) | {"path": str(state)}

    def true_rows(self) -> Truth:
        found: Truth = {}
        for row in self.truth:
            place = SLOT.search(row["path"])
            assert place is not None
            block, attempt, slot = map(int, place.groups())
            assert (block, slot, attempt) not in found, "a run started twice"
            run = self.plan[block, slot]
            row = {**row, **self.changed.get(row.get("trial") or "", {})}
            family = self.table[run["task"]]["family"]
            reward = None if row["reason"] else int(row["reward"])
            found[block, slot, attempt] = {
                **{**run, "family": family, "attempt": attempt, "trial": row.get("trial")},
                **{"graded": not row["reason"], "reason": row["reason"], "reward": reward},
            }
        return found

    def true_lost(self, block: int, attempt: int) -> list[int]:
        rows = self.true_rows()
        slots = [slot for (b, slot, a) in rows if (b, a) == (block, attempt)]
        return sorted(slot for slot in slots if not rows[block, slot, attempt]["graded"])

    def grade_one(self, block: int, attempt: int) -> int:
        whole = ("exception", "reward_invalid", "no_reward")
        lost = [
            (slot, row["trial"])
            for (b, slot, a), row in sorted(self.true_rows().items())
            if (b, a) == (block, attempt) and row["reason"] in whole and row["trial"]
        ]
        lost = [(slot, trial) for slot, trial in lost if trial not in self.cut]
        if not lost:
            return 0
        slot, trial = self.rng.choice(lost)
        path = self.home / "jobs" / job_name(block, attempt) / trial / "result.json"
        good = {"exception_info": None, "reward_valid": True}
        good["verifier_result"] = {"rewards": {"reward": 1.0}}
        path.write_text(json.dumps({**json.loads(path.read_text()), **good}))
        self.changed[trial] = {"reason": "", "reward": 1.0}
        return slot

    def folder(self, block: int, attempt: int) -> Path:
        return self.home / "jobs" / job_name(block, attempt)

    def trials(self, block: int, attempt: int) -> list[Path]:
        return [path for path in sorted(self.folder(block, attempt).iterdir()) if path.is_dir()]

    def check_job(self, block: int, attempt: int) -> None:
        job = json.loads(self.job(block, attempt).read_text())
        slots = [SLOT.search(task["path"]) for task in job["tasks"]]
        found = [int(place[3]) for place in slots if place]
        wanted = list(range(1, SLOTS + 1)) if attempt == 1 else self.true_lost(block, attempt - 1)
        self.sure("only_lost_runs_run_again", found == wanted, (found, wanted))
        shape = (job["n_samples"], len(job["agents"]), job["n_concurrent_trials"])
        self.sure("1_path_is_1_trial", shape == (1, 1, 3), shape)
        for slot, task in zip(found, job["tasks"], strict=True):
            path, state = Path(task["path"]), self.plan[block, slot]["state"]
            good = path.name == state and path.resolve() == self.home / "states-st" / state
            self.sure("a_slot_has_its_state", good, (slot, path))

    def check_history(self) -> None:
        attempts = defaultdict(list)
        for (block, slot, attempt), row in sorted(self.true_rows().items()):
            attempts[block, slot].append((attempt, row["graded"]))
        self.sure("each_planned_run_ran", set(attempts) == set(self.plan), len(attempts))
        for place, mine in attempts.items():
            numbers = [attempt for attempt, _ in mine]
            good = numbers == list(range(1, len(mine) + 1)) and len(mine) <= ATTEMPTS_MAX
            self.sure("attempts_are_in_order", good, (place, numbers))
            again = any(graded for _, graded in mine[:-1])
            self.sure("a_graded_run_has_no_repeat", not again, (place, mine))
            closed = mine[-1][1] or len(mine) == ATTEMPTS_MAX
            self.sure("a_lost_run_has_its_repeats", closed, (place, mine))

    def finish(self, path: Path) -> None:
        self.end_job(path)
        assert START and path.exists()

    def is_open(self, block: int, attempt: int) -> bool:
        assert 1 <= block <= BLOCKS
        return attempt <= ATTEMPTS_MAX and (
            attempt == 1 or bool(self.true_lost(block, attempt - 1))
        )
