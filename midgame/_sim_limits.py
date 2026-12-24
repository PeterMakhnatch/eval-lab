import contextlib
import io
import json
import tempfile
from argparse import Namespace
from pathlib import Path

from midgame import driver, runner, screen
from midgame._sim_fakes import Result, patched
from midgame._sim_runner import FAULTS, Test
from midgame._sim_runner_world import FakeRunServer, changes
from midgame.desk import Desk

LIMITS = (300, 3000, 5000)
PROBES = {
    "fewer": {"fewer with a new limit", "fewer with the same limit"},
    "size_kept": {"a new limit after batch a", "the same limit after batch a"},
}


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
        path = self.lab.home / "supervisor-test" / "gates.json"
        return code, told, path.read_text() if path.exists() else ""

    def check_gates(self) -> None:
        sure, table = self.world.sure, self.lab.home / "supervisor-test" / "gates.json"
        state, text = Path(self.world.places.state), table.read_text()
        kept, limit = state.read_text(), self.world.limit_mb
        others = [other for other in LIMITS if other != limit]
        for given in (None, limit):
            code, told, found = self.gates(given)
            good = code == 0 and found == text
            sure("gates_takes_the_remembered_limit", good, (limit, given, told, found[:300]))
        for other in others:
            code, told, found = self.gates(other)
            good = code == 1 and "gates.json exists" in told and found == text
            sure("another_limit_for_gates_is_refused", good, (limit, other, code, told))
        for other in others:
            table.unlink()
            sure("first_gates_take_a_given_limit", self.gates(other)[0] == 0, other)
        table.write_text(text)
        broken = json.loads(kept) | {"state_mb_max": 299}
        state.write_text(json.dumps(broken))
        code, told, found = self.gates(None)
        good = code == 1 and "wrong size limit: 299" in told and found == text
        sure("a_wrong_remembered_limit_is_refused", good, (code, told))
        broken.pop("state_mb_max")
        frozen = self.frozen_tables(state, json.dumps(broken))
        sure("300_is_the_default_without_a_remembered_limit", len(frozen) == 1, frozen)
        for given in LIMITS:
            sure("without_a_runner_each_limit_is_free", self.gates(given)[0] == 0, given)
        state.write_text(kept)
        table.write_text(text)

    def frozen_tables(self, state: Path, old: str) -> set[str]:
        state.write_text(old)
        found = {self.gates(None)[2], self.gates(300)[2]}
        state.unlink()
        desk, sizes = Desk(self.lab.home, self.lab.experiment), Path(self.world.places.sizes)
        with contextlib.redirect_stderr(io.StringIO()):
            direct = driver.gates(desk, sizes, frozenset(), driver.STATE_MB_FROZEN)
        return found | {self.gates(None)[2], json.dumps(direct, indent=1) + "\n"}


def limit_test(result: Result, name: str) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        test = LimitTest(result, Path(raw).resolve() / "run", name)
        test.play()
        test.world.sure("each_limit_probe_occurs", test.probed >= PROBES[name], test.probed)
        test.check_gates()
        result.scenarios += test.lab.runs


def limit_cases(result: Result) -> None:
    for name in PROBES:
        limit_test(result, name)
    bugs = (
        ((runner.Runner, "check_limit", lambda *_: None), "a_late_limit_is_refused"),
        (
            (driver, "gates_limit", lambda _, given: given or driver.STATE_MB_FROZEN),
            "gates_takes_the_remembered_limit",
        ),
    )
    for bug, wanted in bugs:
        planted = Result(result.seed)
        with patched(bug):
            limit_test(planted, "size_kept")
        seen = {violation.invariant for violation in planted.violations}
        result.require("runner.planted", "a_free_limit_is_caught", wanted in seen, seen)
