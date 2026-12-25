import contextlib
import json
import tempfile
from pathlib import Path

from midgame import driver, screen
from midgame._sim_fakes import Result, patched
from midgame._sim_limits import FirstResult, Found, LimitTest, hidden_batches
from midgame.gate_sizes import read_sizes

BIG = 9_000_000_000
REAL_CHECK, REAL_KEEP = driver.check_record, driver.keep_sizes
KEPT = "sizes_by_hand_are_the_sizes_of_the_runner"
AFTER = "a_later_measure_keeps_the_tasks_of_batch_a"


class SizesTest(LimitTest):
    def sized(self) -> list[str]:
        rows = json.loads(self.table.read_text())
        return [task for task, row in rows.items() if "stored_state" in row]

    def image_of(self, task: str) -> str:
        drawn = json.loads((self.table.parent / f"draw-{task}.json").read_text())
        return drawn["moments"][0]["image"]

    def check_after(self) -> None:
        text, sizes = self.table.read_text(), Path(self.world.places.sizes)
        measured = json.loads(sizes.read_text())
        assert self.state.exists() and self.sized()
        for task in self.sized():
            image = self.image_of(task)
            less = [row for row in measured if image not in row["RepoTags"]]
            for given, words in (
                (less, f"these tasks have no size: {task}"),
                ([*less, {"RepoTags": [image], "Size": BIG}], "or these are not its sizes"),
            ):
                sizes.write_text(json.dumps(given))
                for call, kept in ((self.gates, text), (self.fresh_gates, "")):
                    code, told, found = call(None)
                    good = code == 1 and words in told and found == kept
                    self.world.sure(AFTER, good, (task, code, told[-300:], found[:80]))
                    self.table.write_text(text)
        sizes.write_text(json.dumps(measured))
        code, told, found = self.gates(None)
        self.world.sure(AFTER, code == 0 and found == text, (code, told[-300:]))

    def measure_by_hand(self, rows: list[dict]) -> tuple[int, str]:
        given = self.lab.home / "given.json"
        given.write_text(json.dumps(rows))
        code, _, told = self.lab.run("gates", "--sizes", str(given))
        return code, told

    def check_by_hand(self) -> None:
        sure, text, kept = self.world.sure, self.table.read_text(), self.state.read_text()
        sizes = Path(self.world.places.sizes)
        measured, stale = json.loads(sizes.read_text()), "[]"
        image = self.image_of(self.sized()[0])
        less = [row for row in measured if image not in row["RepoTags"]]
        wanted = {row["RepoTags"][0]: row["Size"] for row in measured}
        with hidden_batches(self.lab.home):
            for state in (kept, None):
                self.state.unlink(missing_ok=True)
                if state is not None:
                    self.state.write_text(state)
                sizes.write_text(stale)
                code, told = self.measure_by_hand(less)
                good = code == 0 and "has not each size" in told and sizes.read_text() == stale
                sure("incomplete_sizes_are_not_kept", good, (code, told[-300:]))
                if state is not None:
                    code, told = self.measure_by_hand(measured)
                    good = code == 0 and read_sizes(sizes) == wanted
                    sure(KEPT, good, ("before batch a", code, told[-300:]))
        self.state.write_text(kept)
        self.table.write_text(text)
        sizes.write_text(stale)
        code, told = self.measure_by_hand(measured)
        sure(KEPT, code == 0 and read_sizes(sizes) == wanted, ("after", code, told[-300:]))
        sizes.write_text(stale)
        self.measure_by_hand(measured)
        code, told, _ = self.accept(None, whole=True)
        good = code == screen.DONE and self.table.read_text() == text
        sure(KEPT, good, ("runner", code, told[-300:]))


def sizes_test(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        test = SizesTest(result, Path(raw).resolve() / "run", "size_kept")
        test.play()
        test.check_after()
        test.check_by_hand()
        result.scenarios += test.lab.runs


def keeps_each(desk: driver.Desk, given: Path, sizes: dict[str, int], _whole: bool) -> None:
    REAL_KEEP(desk, given, sizes, True)


def without_a_record(desk: driver.Desk, table: dict) -> None:
    if driver.saved_state_mb(desk) is None:
        REAL_CHECK(desk, table)


def sizes_cases(result: Result) -> None:
    sizes_test(result)
    for bug, wanted in (
        ((driver, "check_record", without_a_record), AFTER),
        ((driver, "keep_sizes", lambda *_: None), KEPT),
        ((driver, "keep_sizes", keeps_each), "incomplete_sizes_are_not_kept"),
    ):
        planted = FirstResult(result.seed, wanted=wanted)
        with patched(bug), contextlib.suppress(Found):
            sizes_test(planted)
        seen = {violation.invariant for violation in planted.violations}
        result.require("runner.planted", "a_wrong_measure_is_caught", wanted in seen, seen)
