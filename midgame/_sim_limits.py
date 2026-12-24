import contextlib
import io
import json
import re
import shutil
import tempfile
from argparse import Namespace
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from midgame import _sim_runner_world, driver, runner, screen
from midgame._sim_fakes import Result, patched
from midgame._sim_runner import FAULTS, Test
from midgame._sim_runner_world import FakeRunServer, changes
from midgame.desk import Desk
from midgame.runner_jobs import RETRY_HELD, RunPlaces
from midgame.screen_server import Server

LIMITS = (300, 3000, 5000)
REAL_ACT = runner.act
TOLD_WAY = re.compile(r"or run driver (gates [^()]+) \(N is the limit")
PROBES = {
    "fewer": {"fewer with a new limit", "fewer with the same limit"},
    "size_kept": {"a new limit after batch a", "the same limit after batch a"},
}


class Found(Exception):
    pass


@dataclass
class FirstResult(Result):
    wanted: str = ""

    def require(self, step: str, invariant: str, good: bool, detail: object = "") -> None:
        super().require(step, invariant, good, detail)
        if not good and invariant == self.wanted:
            raise Found(invariant)


class LimitTest(Test):
    def __init__(self, result: Result, root: Path, name: str):
        super().__init__(result, root, name, FAULTS)
        self.probed: set[str] = set()

    def files(self) -> dict[Path, bytes]:
        folders = [self.lab.home / name for name in (".", "supervisor-test", "runner")]
        paths = [path for folder in folders if folder.is_dir() for path in folder.iterdir()]
        return {path: path.read_bytes() for path in paths if path.is_file()}

    def probe(self, name: str, fewer: bool, limit: int, words: str) -> None:
        if name in self.probed:
            return
        self.probed.add(name)
        world, said, before = self.world, len(self.world.output), self.files()
        given = {"ended": [], "fewer": fewer, "quota_since": None, "state_mb_max": limit}
        options = Namespace(command="run", experiment=self.lab.experiment, **given)
        server = FakeRunServer(world)
        goes_on = (runner.Runner, "run", lambda _: screen.DONE)
        with patched(*changes(world), goes_on):
            code = runner.act(server, world.places, options)
        if server.lock_file is not None:
            server.lock_file.close()
        told, after = world.output[said:], self.files()
        del world.output[said:]
        if words:
            good = code == screen.SETUP and words in told[-1] and after == before
            world.sure("a_late_limit_is_refused", good, (name, code, told))
        else:
            world.sure("the_same_limit_goes_on", code == screen.DONE, (name, code, told))
        for path, content in before.items():
            path.write_bytes(content)

    def start(self) -> int | None:
        path = Path(self.world.places.state)
        saved = json.loads(path.read_text())["state_mb_max"] if path.exists() else None
        if saved is not None:
            other = next(limit for limit in reversed(LIMITS) if limit != saved)
            if (self.lab.home / "st-a.json").exists():
                self.probe("a new limit after batch a", False, other, "batch a exists")
                self.probe("the same limit after batch a", False, saved, "")
            elif self.fewer:
                self.probe("fewer with a new limit", True, other, "--fewer counts the tasks")
                self.probe("fewer with the same limit", True, saved, "")
        return super().start()

    def gates(self, limit: int | None) -> tuple[int, str, str]:
        words = [] if limit is None else ["--state-mb-max", str(limit)]
        code, _, told = self.lab.run("gates", "--sizes", self.world.places.sizes, *words)
        return code, told, self.table.read_text() if self.table.exists() else ""

    @property
    def table(self) -> Path:
        return self.lab.home / "supervisor-test" / "gates.json"

    @property
    def state(self) -> Path:
        return Path(self.world.places.state)

    def has_limit(self, text: str, limit: int) -> bool:
        rows, told = json.loads(text) if text else {}, []
        sizes = {**self.lab.images, **self.world.sizes_wrong}
        for task, row in rows.items():
            if "stored_state" not in row:
                continue
            drawn = json.loads((self.table.parent / f"draw-{task}.json").read_text())
            most = max(sizes[moment["image"]] for moment in drawn["moments"])
            over = most - sizes[f"base/{task}:1"] > limit * 1_000_000
            state, words = row["stored_state"]
            raised = f" (limit {limit} MB, frozen value 300 MB)"
            named = words.endswith(raised) if limit != 300 else "limit" not in words
            told.append(named and state == ("fail" if over else "pass"))
        return bool(told) and all(told)

    def fresh_gates(self, limit: int | None) -> tuple[int, str, str]:
        self.table.unlink(missing_ok=True)
        return self.gates(limit)

    def check_gates(self) -> None:
        sure, text, kept = self.world.sure, self.table.read_text(), self.state.read_text()
        limit = self.world.limit_mb
        others = [other for other in LIMITS if other != limit]
        sure("the_table_has_its_limit", self.has_limit(text, limit), text[:300])
        for given in (None, limit):
            for call in (self.gates, self.fresh_gates):
                code, told, found = call(given)
                good = code == 0 and found == text
                sure("gates_takes_the_remembered_limit", good, (limit, given, told, found[:300]))
        for other in others:
            code, told, found = self.gates(other)
            good = code == 1 and "the runner remembers" in told and found == text
            sure("another_limit_for_gates_is_refused", good, (limit, other, code, told))
            code, told, found = self.fresh_gates(other)
            good = code == 1 and "the runner remembers" in told and not found
            sure("another_limit_is_refused_without_a_table", good, (limit, other, code, told))
            self.table.write_text(text)
        broken = json.loads(kept) | {"state_mb_max": 299}
        self.state.write_text(json.dumps(broken))
        code, told, found = self.gates(None)
        good = code == 1 and "wrong size limit: 299" in told and found == text
        sure("a_wrong_remembered_limit_is_refused", good, (code, told))
        self.state.write_text(kept)

    def check_before_batch(self) -> None:
        sure, text, kept = self.world.sure, self.table.read_text(), self.state.read_text()
        old = json.loads(kept)
        old.pop("state_mb_max")
        with hidden_batches(self.lab.home):
            for name, state in (("old", json.dumps(old)), ("none", None)):
                self.state.unlink(missing_ok=True)
                if state is not None:
                    self.state.write_text(state)
                code, told, found = self.fresh_gates(None)
                good = code == 0 and self.has_limit(found, 300)
                sure("300_is_the_default_without_a_remembered_limit", good, (name, code, told))
            for given in LIMITS:
                for call in (self.gates, self.fresh_gates):
                    code, told, found = call(given)
                    good = code == 0 and self.has_limit(found, given)
                    sure("without_a_runner_each_limit_is_free", good, (given, code, found[:300]))
            self.fresh_gates(3000)
            code, told, saved = self.accept(None)
            sure("the_runner_takes_the_limit_of_the_gates", (code, saved) == (0, 3000), told)
            self.state.unlink(missing_ok=True)
            code, told, saved = self.accept(5000)
            sure("a_limit_before_batch_a_is_free", (code, saved) == (0, 5000), told)
        self.state.write_text(kept)
        self.table.write_text(text)

    def accept(
        self, limit: int | None, *, whole: bool = False, fewer: bool = False
    ) -> tuple[int, str, int | None]:
        world, said = self.world, len(self.world.output)
        given = {"ended": [], "fewer": fewer, "quota_since": None, "state_mb_max": limit}
        options = Namespace(command="run", experiment=self.lab.experiment, **given)
        server, quiet = FakeRunServer(world), io.StringIO()
        goes_on = () if whole else ((runner.Runner, "run", lambda _: screen.DONE),)
        with (
            patched(*changes(world), *goes_on),
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            code = runner.act(server, world.places, options)
        if server.lock_file is not None:
            server.lock_file.close()
        saved = json.loads(self.state.read_text()) if self.state.exists() else {}
        return code, " | ".join(world.output[said:]), saved.get("state_mb_max")

    def check_handoff(self) -> None:
        sure, text, kept = self.world.sure, self.table.read_text(), self.state.read_text()
        limit = self.world.limit_mb
        others = [other for other in LIMITS if other != limit]
        first = runner.TASK_LEFT if json.loads(kept)["accepted"] else 0
        before = self.world.launches.copy()
        for given in (None, limit):
            self.state.write_text(kept)
            code, told, saved = self.accept(given, whole=True)
            good = (code, saved, self.table.read_text()) == (0, limit, text)
            sure("a_saved_test_starts_as_before", good, (given, code, saved, told[-300:]))
            self.state.unlink()
            code, told, saved = self.accept(given, whole=True)
            good = (code, saved, self.table.read_text()) == (first, limit, text)
            sure("a_batch_by_hand_keeps_its_limit", good, (given, code, saved, told[-300:]))
        sure("no_job_starts_again", self.world.launches == before)
        for other in others:
            self.state.unlink(missing_ok=True)
            code, told, saved = self.accept(other)
            good = (code, saved) == (screen.SETUP, None) and "batch a exists" in told
            sure("another_limit_for_a_batch_by_hand_is_refused", good, (other, code, saved, told))
            code, told, found = self.gates(other)
            good = code == 1 and "gates.json of batch a" in told and found == text
            sure("another_limit_for_a_batch_by_hand_is_refused", good, (other, code, told))
            self.state.write_text(json.dumps(json.loads(kept) | {"state_mb_max": other}))
            code, told, saved = self.accept(None)
            good = code == screen.SETUP and "but gates.json was made with" in told
            sure("2_records_with_2_limits_are_refused", good, (other, code, told))
        self.state.unlink()
        self.table.unlink()
        for given in (None, *LIMITS):
            code, told, saved = self.accept(given)
            good = (code, saved) == (screen.SETUP, None) and "names its size limit" in told
            sure("a_batch_without_a_record_is_refused", good, (given, code, saved, told))
        code, told, found = self.gates(None)
        good = code == 1 and "names its size limit" in told and not found
        sure("a_batch_without_a_record_is_refused", good, (code, told))
        self.recover("finished", text)
        self.state.write_text(kept)

    def recover(self, name: str, text: str) -> None:
        sure, limit = self.world.sure, self.world.limit_mb
        code, told, _ = self.accept(None)
        found = TOLD_WAY.search(told)
        sure("the_told_way_is_a_command", code == screen.SETUP and found, (name, told))
        if found is None:
            self.table.write_text(text)
            return
        for given in LIMITS:
            words = {"FILE": self.world.places.sizes, "N": str(given)}
            code, _, told = self.lab.run(*(words.get(word, word) for word in found[1].split()))
            good = (code == 0) == (self.size_leavers(given) == self.size_leavers(limit))
            sure("a_limit_of_another_batch_a_is_refused", good, (name, given, code, told[-300:]))
            made = code != 0 or self.has_limit(self.table.read_text(), given)
            sure("a_refused_recovery_writes_nothing", made and self.table.exists() == (code == 0))
            self.table.unlink(missing_ok=True)
        words = {"FILE": self.world.places.sizes, "N": str(limit)}
        code, _, told = self.lab.run(*(words.get(word, word) for word in found[1].split()))
        rows = json.loads(self.table.read_text()) if self.table.exists() else {}
        same = {task: row.get("stored_state") for task, row in rows.items()}
        wanted = {task: row.get("stored_state") for task, row in json.loads(text).items()}
        case = (name, code, told[-300:])
        sure("the_told_way_gives_the_record", code == 0 and same == wanted, case)
        code, told, saved = self.accept(None)
        sure("the_told_way_gives_the_record", (code, saved) == (0, limit), (name, code, told))

    def size_leavers(self, limit: int) -> set[str]:
        sizes, found = {**self.lab.images, **self.world.sizes_wrong}, set()
        for path in self.table.parent.glob("draw-*.json"):
            drawn, task = json.loads(path.read_text()), path.stem.removeprefix("draw-")
            most = max([sizes.get(moment["image"], 0) for moment in drawn["moments"]], default=0)
            found |= {task} if most - sizes.get(f"base/{task}:1", 0) > limit * 1_000_000 else set()
        return found

    def check_some_sizes(self) -> None:
        sure, home = self.world.sure, self.lab.home
        text, kept = self.table.read_text(), self.state.read_text()
        sizes, limit = Path(self.world.places.sizes), self.world.limit_mb
        measured = sizes.read_text()
        self.state.unlink()
        for task in (task for task, row in json.loads(text).items() if "stored_state" in row):
            drawn = json.loads((self.table.parent / f"draw-{task}.json").read_text())
            images = json.loads(measured)
            lost = drawn["moments"][0]["image"]
            sizes.write_text(json.dumps([row for row in images if lost not in row["RepoTags"]]))
            for call, table in ((self.gates, text), (self.fresh_gates, "")):
                before = (home / "runner" / "sizes.json").read_bytes()
                code, told, found = call(limit)
                good = code == 1 and "these tasks have no size" in told and f"{task} (no" in told
                good = good and found == table
                good = good and (home / "runner" / "sizes.json").read_bytes() == before
                sure("a_task_without_a_size_stops_the_recovery", good, (task, code, told, found))
                self.table.write_text(text)
        sizes.write_text(measured)
        self.state.write_text(kept)

    def check_1_batch(self) -> None:
        sure, home = self.world.sure, self.lab.home
        text = self.table.read_text()
        for lost, there in (("a", "b"), ("b", "a")):
            folders = sorted(home.glob(f"jobs/st-{lost}*"))
            for folder in folders:
                folder.rename(home / f"hidden-{folder.name}")
            code, told, found = self.gates(None)
            for folder in folders:
                (home / f"hidden-{folder.name}").rename(folder)
            good = code == 0 and all(
                f"{folder.name} has no job folder" in told for folder in folders
            )
            for task, row in json.loads(found).items() if good else ():
                states = json.loads((home / f"st-{there}.json").read_text())["tasks"]
                rows = [
                    run
                    for run in self.lab.truth
                    if run["job"].startswith(f"st-{there}")
                    and run["state"].startswith(f"{task}-")
                    and run["move"] == "keep"
                    and not run["reason"]
                ]
                played = any(Path(state["path"]).name.startswith(f"{task}-") for state in states)
                wanted = f"{len(rows)} graded KEEP runs" if played else ""
                good = good and wanted in str(row.get("tokens")) and (rows or not played)
            sure("each_batch_is_read_by_itself", good, (lost, code, told[-300:], found))
            self.table.write_text(text)

    def check_open_b(self) -> None:
        text, home, world = self.table.read_text(), self.lab.home, self.world
        for path in (*home.glob("st-b-*.json"), *home.glob("supervisor-test/export-*")):
            path.unlink()
        for path in home.glob("jobs/st-b*"):
            shutil.rmtree(path)
        sizes = Path(world.places.sizes).rename(home / "given.json")
        self.state.unlink()
        self.table.unlink()
        code, _, told = self.lab.run(
            *("gates", "--sizes", str(sizes), "--state-mb-max", str(world.limit_mb))
        )
        good = code == 0 and "st-b has no job folder" in told and self.table.exists()
        world.sure("an_open_batch_b_does_not_stop_the_recovery", good, (code, told[-300:]))
        self.forget_jobs("st-b")
        with patched((_sim_runner_world, "KILL_NAMES", ())):
            code, told, _ = self.accept(None, whole=True, fewer=self.leavers(text) > 0)
            if code == RETRY_HELD:
                Path(world.places.retry_permission("b")).write_text("")
                code, told, _ = self.accept(None, whole=True)
        good = (
            code == screen.DONE
            and world.launches["st-b"] == 1
            and self.leavers(text) == (self.leavers(self.table.read_text()))
        )
        world.sure("a_recovered_test_ends", good, (code, told[-300:]))

    def forget_jobs(self, *heads: str) -> None:
        world, lab = self.world, self.lab
        lab.played = [row for row in lab.played if not row["job"].startswith(heads)]
        for job in [job for job in world.launches if job.startswith(heads)]:
            del world.launches[job]
            Path(world.places.pid(job)).unlink(missing_ok=True)

    def leavers(self, text: str) -> int:
        return sum(bool(row["leaves"]) for row in json.loads(text).values())

    def check_unstarted(self) -> None:
        text, home, world = self.table.read_text(), self.lab.home, self.world
        for path in (*home.glob("st-a-*.json"), *home.glob("st-b*.json")):
            path.unlink()
        for path in (home / "supervisor-test").glob("export-*"):
            path.unlink()
        for path in (*home.glob("jobs/st-a*"), *home.glob("jobs/st-b*")):
            shutil.rmtree(path)
        self.state.unlink()
        self.table.unlink()
        self.recover("unstarted", text)
        self.forget_jobs("st-a", "st-b")
        with patched((_sim_runner_world, "KILL_NAMES", ())):
            code, told, _ = self.accept(None, whole=True)
        good = world.launches["st-a"] == 1 or code == runner.TASK_LEFT
        world.sure("a_recovered_batch_starts", good, (code, told[-300:]))

    def check_lost_sizes(self) -> None:
        sure, text, kept = self.world.sure, self.table.read_text(), self.state.read_text()
        sizes = Path(self.world.places.sizes)
        whole, limit = sizes.read_text(), self.world.limit_mb
        self.state.unlink()
        sizes.write_text("[]")
        for given in (None, limit):
            code, told, found = self.gates(given)
            good = code == 1 and "no size is measured" in told and found == text
            sure("a_table_without_sizes_keeps_the_limit", good, (given, code, told, found[:300]))
        sizes.write_text(whole)
        other = next(other for other in LIMITS if other != limit)
        code, told, found = self.gates(other)
        sure("a_table_without_sizes_keeps_the_limit", code == 1 and found == text, (other, told))
        self.table.write_text(text)
        self.state.write_text(kept)

    def check_stale_table(self) -> None:
        sure, text, kept = self.world.sure, self.table.read_text(), self.state.read_text()
        stop, batch = Path(self.world.places.stop), self.lab.home / "st-a.json"
        limit = self.world.limit_mb
        other = next(other for other in LIMITS if other != limit)
        with hidden_batches(self.lab.home):
            stop.write_text("wait")
            before = self.files()
            code, told, _ = self.accept(other)
            good = code == screen.STOPPED and self.files() == before
            sure("a_stop_file_comes_before_a_new_limit", good, (code, told))
            stop.unlink()
            self.state.unlink()
            self.fresh_gates(other)
            self.state.write_text(kept)
            before = self.files()
            code, told, _ = self.accept(None, fewer=True)
            good = code == screen.SETUP and "measure the gates again" in told
            sure("a_stale_table_counts_no_task", good and self.files() == before, (code, told))
            with patched(*changes(self.world)):
                code, _, told = self.lab.run("batch", "a", "--fewer")
            good = code == 1 and "measure the gates again" in told and not batch.exists()
            sure("a_stale_table_writes_no_batch", good, (code, told))
            batch.unlink(missing_ok=True)
        self.state.write_text(kept)
        self.table.write_text(text)

    def check_void(self) -> None:
        sure, kept, text = self.world.sure, self.state.read_text(), self.table.read_text()
        sizes, stay = Path(self.world.places.sizes), json.loads(kept)["accepted"]
        measured, size = sizes.read_text(), len(json.loads(text))
        assert self.world.limit_mb == 300
        for limit in LIMITS[1:]:
            with hidden_batches(self.lab.home):
                self.state.write_text(json.dumps(json.loads(kept) | {"accepted": stay or size - 1}))
                code, told, saved = self.accept(limit)
                state = json.loads(self.state.read_text())
                good = (code, saved, state["accepted"]) == (0, limit, 0) and "it is void" in told
                sure("a_new_limit_voids_the_smaller_number", good, (limit, state["accepted"], told))
                code, told, _ = self.accept(None, whole=True)
                good = code == (runner.TASK_LEFT if stay else screen.SETUP)
                sure("the_runner_asks_again", good, (limit, stay, code, told[-300:]))
                code, told, _ = self.accept(None, fewer=True)
                state = json.loads(self.state.read_text())
                good = (code, state["accepted"]) == (0, stay or size)
                sure("the_new_answer_is_taken", good, (limit, stay, code, told[-300:]))
            self.state.write_text(kept)
            self.table.write_text(text)
            sizes.write_text(measured)

    def check_early_refusals(self) -> None:
        lab, before = self.lab, self.files()
        allowlist, harbor = lab.experiment / "allowlist.json", Path(self.world.places.harbor)
        listed, ledger = allowlist.read_text(), self.ledger.read_text()
        signed = json.loads(listed) | {"verifier_start_sign": "test session starts"}
        for name, words in (
            ("another ledger", "the ledger and the state file do not agree"),
            ("open screen", "the screen is not final"),
            ("no harbor", "missing: "),
        ):
            if name == "another ledger":
                allowlist.write_text(json.dumps(signed))
            if name == "open screen":
                self.ledger.write_text("".join(ledger.splitlines(keepends=True)[:32]))
            if name == "no harbor":
                harbor.unlink()
            code, told, saved = self.accept(3000)
            allowlist.write_text(listed)
            self.ledger.write_text(ledger)
            harbor.write_text("")
            good = code != 0 and words in told and saved is None and self.files() == before
            self.world.sure("an_early_refusal_saves_nothing", good, (name, code, saved, told))


@contextlib.contextmanager
def hidden_batches(home: Path) -> Iterator[None]:
    paths = [path for kind in ("a", "b") for path in home.glob(f"st-{kind}*.json")]
    assert paths
    for path in paths:
        path.rename(path.with_name(f"hidden-{path.name}"))
    try:
        yield
    finally:
        for path in paths:
            path.with_name(f"hidden-{path.name}").rename(path)


def limit_test(result: Result, name: str) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        test = LimitTest(result, Path(raw).resolve() / "run", name)
        test.check_early_refusals()
        test.play()
        test.world.sure("each_limit_probe_occurs", test.probed >= PROBES[name], test.probed)
        test.check_gates()
        test.check_before_batch()
        test.check_stale_table()
        if name == "fewer":
            test.check_void()
        test.check_handoff()
        test.check_lost_sizes()
        test.check_some_sizes()
        test.check_1_batch()
        test.check_open_b()
        test.check_unstarted()
        result.scenarios += test.lab.runs


def no_guard(self: runner.Runner, _fewer: bool, _limit: int | None) -> int:
    return self.state["state_mb_max"]


def keeps_the_number(self: runner.Runner, _before: int, limit_mb: int) -> None:
    self.state["state_mb_max"] = limit_mb


def keeps_the_table(self: runner.Runner, before: int, limit_mb: int) -> None:
    self.state |= {"state_mb_max": limit_mb} | ({} if limit_mb == before else {"accepted": 0})


def needs_batch_a(desk: Desk) -> dict[str, list[Path]]:
    there = (desk.home / "jobs" / "st-a").exists()
    return {kind: desk.jobs(kind) for kind in ("a", "b") if there and desk.job(kind).exists()}


def reads_each(desk: Desk) -> dict[str, list[Path]]:
    return {kind: desk.jobs(kind) for kind in ("a", "b") if desk.job(kind).exists()}


def old_gates_limit(desk: Desk, given: int | None) -> int:
    saved = driver.saved_state_mb(desk)
    if saved is not None and given not in (None, saved) and (desk.work / "gates.json").exists():
        raise ValueError("gates.json exists and the runner remembers another limit")
    return given or saved or driver.STATE_MB_FROZEN


def ignores_the_option(desk: Desk, _given: int | None) -> int:
    return driver.saved_state_mb(desk) or driver.STATE_MB_FROZEN


def refuses_without_a_runner(desk: Desk, given: int | None) -> int:
    if driver.saved_state_mb(desk) is None:
        raise ValueError("no runner state")
    return given or driver.STATE_MB_FROZEN


def ends_with_2(server: Server, places: RunPlaces, options: Namespace) -> int:
    return max(REAL_ACT(server, places, options), screen.SETUP)


def limit_cases(result: Result) -> None:
    for name in PROBES:
        limit_test(result, name)
    stale, stop = "a_stale_table_counts_no_task", "a_stop_file_comes_before_a_new_limit"
    default = "300_is_the_default_without_a_remembered_limit"
    bugs = (
        (runner.Runner, "check_limit", no_guard, "a_late_limit_is_refused"),
        (driver, "gates_limit", lambda _, given: given or 300, "gates_takes_the_remembered_limit"),
        (driver, "gates_limit", old_gates_limit, "another_limit_is_refused_without_a_table"),
        (driver, "gates_limit", ignores_the_option, "without_a_runner_each_limit_is_free"),
        (driver, "gates_limit", refuses_without_a_runner, default),
        (driver, "recorded_limit", lambda _, saved: saved, "a_batch_by_hand_keeps_its_limit"),
        (driver, "check_record", lambda *_: None, "a_table_without_sizes_keeps_the_limit"),
        (driver, "check_record", lambda *_: None, "a_limit_of_another_batch_a_is_refused"),
        (driver, "check_table", lambda *_: None, stale),
        (driver, "check_table", lambda *_: None, "a_stale_table_writes_no_batch"),
        (runner.Runner, "check_stop", lambda _: None, stop),
        (runner, "act", ends_with_2, "the_told_way_gives_the_record"),
    )
    voids = "a_new_limit_voids_the_smaller_number"
    alone, whole = "each_batch_is_read_by_itself", "a_recovered_test_ends"
    others = (
        (driver, "check_record", lambda *_: None, "a_task_without_a_size_stops_the_recovery"),
        (driver, "started_jobs", needs_batch_a, alone),
        (driver, "started_jobs", reads_each, "an_open_batch_b_does_not_stop_the_recovery"),
        (driver, "keep_sizes", lambda *_: None, whole),
        (runner.Runner, "change_limit", keeps_the_number, voids),
        (runner.Runner, "change_limit", keeps_the_table, "the_new_answer_is_taken"),
    )
    for target, name, bug, wanted in (*bugs, *others):
        planted = FirstResult(result.seed, wanted=wanted)
        with (
            patched((target, name, bug)),
            contextlib.suppress(OSError, ValueError, KeyError, AssertionError, Found),
        ):
            limit_test(planted, "fewer" if (target, name, bug, wanted) in others else "size_kept")
        seen = {violation.invariant for violation in planted.violations}
        result.require("runner.planted", "a_free_limit_is_caught", wanted in seen, (wanted, seen))
