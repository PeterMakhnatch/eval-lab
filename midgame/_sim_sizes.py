import contextlib
import json
import tempfile
from pathlib import Path

from midgame import driver
from midgame._sim_fakes import Result, patched
from midgame._sim_limits import FirstResult, Found, LimitTest

BIG = 9_000_000_000
REAL_CHECK = driver.check_record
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


def sizes_test(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        test = SizesTest(result, Path(raw).resolve() / "run", "size_kept")
        test.play()
        test.check_after()
        result.scenarios += test.lab.runs


def without_a_record(desk: driver.Desk, table: dict) -> None:
    if driver.saved_state_mb(desk) is None:
        REAL_CHECK(desk, table)


def sizes_cases(result: Result) -> None:
    sizes_test(result)
    for bug, wanted in (((driver, "check_record", without_a_record), AFTER),):
        planted = FirstResult(result.seed, wanted=wanted)
        with patched(bug), contextlib.suppress(Found):
            sizes_test(planted)
        seen = {violation.invariant for violation in planted.violations}
        result.require("runner.planted", "a_wrong_measure_is_caught", wanted in seen, seen)
