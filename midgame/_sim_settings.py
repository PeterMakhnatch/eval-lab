import contextlib
import hashlib
import io
import json
import tempfile
from argparse import Namespace
from collections import Counter
from pathlib import Path
from typing import Any

from midgame import desk, disk, export, freeze, runner, screen, settings, supervisor_verdict, table
from midgame._sim_fakes import WEEKLY, Result, patched
from midgame._sim_harbor import Harbor
from midgame._sim_runner import FAULTS, Test
from midgame._sim_runner_world import FakeRunServer, changes
from midgame._sim_screen import FakeServer
from midgame._sim_screen_dry import run_dry
from midgame._sim_screen_sign import BAD_SIGNS, wide_world
from midgame._sim_table import AGENTS, put_trial, shown
from midgame.moments import cells
from midgame.screen_images import empty_state
from midgame.screen_listing import rows_digest
from midgame.table import UNAVAILABLE

KEY = "batch_start_sign"
SIGN = "Test session starts"
SCREEN_SIGN = "verifier_start_sign"
AGENT = "agent_settings"
OPTIONS = ("strip_tags", "first_request_check")
BOTH: dict[str, Any] = {AGENT: {"first_request_check": True, "strip_tags": True}}
TAGS: dict[str, Any] = {KEY: SIGN, AGENT: {"strip_tags": True}}
SCREEN_KEYS = (AGENT, "test_design")
LOST = "verifier_not_started"
NO_MEANS = " ".join([UNAVAILABLE] * 3)
PLAIN_DIGESTS = {"plain": "77ca91b921511e43", "pool": "205d39b93e0f564c"}
PLAIN_SEED = 1
SCREEN_CHANGED = "is not the value that this screen started with"
CHANGED = "is not the value that this test started with"


class SettingsTest(Test):
    def __init__(self, result: Result, root: Path, name: str, given: dict[str, Any]):
        super().__init__(result, root, name, FAULTS)
        self.lab.sign = given.get(KEY)
        self.give(given)
        self.write_state(given)

    def give(self, given: dict[str, Any]) -> None:
        folder = self.lab.experiment
        listing = {"screen_order": self.lab.tasks, "waves_of": 4}
        (folder / "allowlist.json").write_text(json.dumps(listing | given))
        (folder / "frozen.json").unlink()
        assert freeze.write(folder) == []

    def write_state(self, given: dict[str, Any]) -> None:
        jobs: dict[str, list[dict]] = {}
        for row in map(json.loads, self.whole.splitlines()):
            jobs.setdefault(row["job"], []).append(row)
        done = [{"name": job, "ledger_sha256": rows_digest(rows)} for job, rows in jobs.items()]
        state = empty_state(tuple(self.lab.tasks), None, None) | {"jobs": done}
        state |= {key: given[key] for key in SCREEN_KEYS if key in given}
        self.ledger.with_name("state.json").write_text(json.dumps(state, indent=1))

    def files(self) -> dict[Path, bytes]:
        found = [path for path in self.lab.home.rglob("*") if path.is_file()]
        return {path: path.read_bytes() for path in found}

    def accept(self) -> tuple[int, str]:
        world, said = self.world, len(self.world.output)
        given = {"ended": [], "fewer": False, "quota_since": None, "state_mb_max": None}
        options = Namespace(command="run", experiment=self.lab.experiment, **given)
        server, quiet = FakeRunServer(world), io.StringIO()
        with (
            patched(*changes(world), (runner.Runner, "run", lambda _: screen.DONE)),
            contextlib.redirect_stderr(quiet),
        ):
            code = runner.act(server, world.places, options)
        if server.lock_file is not None:
            server.lock_file.close()
        return code, " | ".join(world.output[said:])

    def first_task(self) -> str:
        path = self.lab.home / "supervisor-test" / "tasks.json"
        return json.loads(path.read_text())["tasks"][0] if path.exists() else self.lab.band[0]

    def refused(self, given: dict[str, Any], words: str, invariant: str) -> None:
        self.give(given)
        before, sizes = self.files(), self.world.places.sizes
        code, told = self.accept()
        good = code == screen.SETUP and words in told
        self.world.sure(invariant, good, (given, code, told))
        for command in (
            ("export", "a"),
            ("export", "b"),
            ("gates", "--sizes", sizes),
            ("batch", "b"),
            ("again", "a"),
            ("pool", self.first_task()),
        ):
            with patched(*changes(self.world)):
                code, _, told = self.lab.run(*command)
            self.world.sure(invariant, code == 1 and words in told, (command, code, told))
        self.world.sure("a_refusal_writes_nothing", self.files() == before, given)


def rows_of(test: SettingsTest, kind: str) -> list[dict]:
    path = test.lab.home / "supervisor-test" / f"export-{kind}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def grades(rows: list[dict]) -> dict[tuple[str, str], tuple[int, int, int]]:
    counts: dict[tuple[str, str], Counter] = {}
    for row in rows:
        count = counts.setdefault((row["state"], row["move"]), Counter())
        count["graded" if row["graded"] else "lost"] += 1
        count["passed"] += bool(row["graded"]) and row["reward"] == 1
    return {cell: (c["passed"], c["graded"], c["lost"]) for cell, c in counts.items()}


def check_rows(test: SettingsTest, given: dict[str, Any]) -> None:
    sure, seen = test.world.sure, Counter()
    for kind in ("pool", "final", "a", "b"):
        rows = rows_of(test, kind)
        seen += Counter(row["unmeasured_reason"] for row in rows)
        named = all(row.get("settings") == given for row in rows)
        sure("each_exported_run_names_the_settings", named, rows[0])
    silent = sum(row["reason"] == LOST for row in test.lab.truth)
    good = seen[LOST] == silent and (silent > 0) == (KEY in given)
    sure("each_silent_run_is_unmeasured", good, (seen, silent))
    for batch in ("a", "b"):
        jobs, home = [f"st-{batch}"], test.lab.home
        rows = [row for row in rows_of(test, batch) if row["job"] == jobs[0]]
        found = shown(home / "jobs" / jobs[0])[0]
        sure("the_hand_table_agrees", found == grades(rows), (batch, found))
        hidden = (home / f"{jobs[0]}.json").rename(home / "hidden")
        present = grades([row for row in rows if row["trial"] is not None])
        found = shown(home / "jobs" / jobs[0])[0]
        hidden.rename(home / f"{jobs[0]}.json")
        sure("the_hand_table_agrees", found == present, (batch, "no job file"))


def check_verdict(test: SettingsTest, given: dict[str, Any], words: str) -> None:
    lab, told = test.lab, io.StringIO()
    allowlist = lab.root / "other.json"
    allowlist.write_text(json.dumps({"screen_order": lab.tasks, "waves_of": 4} | given))
    argv = [str(lab.home / "supervisor-test"), "--allowlist", str(allowlist)]
    argv += ["--ledger", str(test.ledger), "--supervisors", str(lab.home), "--states", "x"]
    with contextlib.redirect_stderr(told), contextlib.redirect_stdout(told):
        code = supervisor_verdict.main(argv)
    good = code == 1 and words in told.getvalue()
    test.world.sure("the_verdict_reads_1_setting", good, (given, told.getvalue()[-300:]))


def check_jobs(test: SettingsTest, given: dict[str, Any]) -> None:
    wanted, names = given.get(AGENT, {}), set()
    for path in test.lab.home.glob("st-*.json"):
        for agent in json.loads(path.read_text())["agents"]:
            nop = agent.get("name") == "nop"
            found = {key: agent["kwargs"].get(key) for key in wanted} if not nop else {}
            good = agent == {"name": "nop"} if nop else found == wanted
            kept = {key: True for key in OPTIONS if key in agent.get("kwargs", {})}
            good = good and (nop or set(kept) == set(wanted))
            test.world.sure("each_agent_has_the_settings", good, (path.name, agent))
            names |= set() if nop else {path.stem.split("-again-")[0].split("-task")[0]}
    test.world.sure("each_kind_of_job_is_seen", names == {"st-pool", "st-a", "st-b"}, names)
    again = [path for path in test.lab.home.glob("st-*-again-*.json") if "final" not in path.name]
    test.world.sure("a_retry_is_seen", again)


def check_other_job(test: SettingsTest) -> None:
    for name, command in (
        ("st-b", ("export", "b")),
        ("st-a", ("gates", "--sizes", test.world.places.sizes)),
    ):
        path = test.lab.home / f"{name}.json"
        kept, job = path.read_text(), json.loads(path.read_text())
        value = job["agents"][0]["kwargs"].get("strip_tags", False)
        job["agents"][0]["kwargs"]["strip_tags"] = not value
        path.write_text(json.dumps(job, indent=1))
        before = test.files()
        with patched(*changes(test.world)):
            code, _, told = test.lab.run(*command)
        good = code == 1 and f"the job file of {name} has the agent settings" in told
        good = good and test.files() == before
        test.world.sure("a_job_with_another_agent_is_refused", good, (name, code, told[-300:]))
        path.write_text(kept)


def play_settings(result: Result, given: dict[str, Any], others: list[dict[str, Any]]) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        test = SettingsTest(result, Path(raw).resolve() / "run", "plain", given)
        test.play()
        sure, work = test.world.sure, test.lab.home / "supervisor-test"
        kept = json.loads((work / "tasks.json").read_text()).get("settings")
        sure("the_first_start_remembers_the_settings", kept == given, kept)
        line = f"settings of the test: {json.dumps(given)}"
        sure("each_start_tells_the_settings", line in test.world.output, test.world.output[:4])
        with contextlib.redirect_stdout(io.StringIO()) as told:
            runner.status(FakeRunServer(test.world), test.world.places, None)
        sure("the_status_tells_the_settings", line in told.getvalue(), told.getvalue())
        check_rows(test, given)
        check_jobs(test, given)
        check_other_job(test)
        check_verdict(test, given, "has no folder opus")
        for other in others:
            same = all(other.get(key) == given.get(key) for key in SCREEN_KEYS)
            words = "an export has other settings" if same else SCREEN_CHANGED
            check_verdict(test, other, words)
            test.refused(other, CHANGED, "a_changed_setting_is_refused")
        test.give(given)
        sure("the_same_settings_go_on", test.accept()[0] == screen.DONE)
        (work / "tasks.json").rename(work / "hidden")
        test.refused(given, "tasks.json", "a_lost_record_is_refused")
        test.refused({}, "tasks.json", "a_lost_record_is_refused")
        check_traces(test)
        result.scenarios += test.lab.runs


def check_traces(test: SettingsTest) -> None:
    home, sure = test.lab.home, test.world.sure
    test.give({})
    told = io.StringIO()
    with contextlib.redirect_stderr(told), contextlib.redirect_stdout(io.StringIO()):
        table.main([str(home / "jobs" / "st-a")])
    line = f"so the {KEY} is not known: a run counts without the start of the verifier"
    sure("the_table_tells_a_lost_record", told.getvalue().count(line) == 1, told.getvalue()[-400:])
    heads = {"job": "st-*.json", "folder": "jobs/st-*", "work": "supervisor-test/*-*"}
    heads["gates"] = "supervisor-test/gates.json"
    away = home.with_name("away")
    paths = {head: sorted(home.glob(form)) for head, form in heads.items()}
    paths["work"] = [path for path in paths["work"] if path.name != "POOL-ALLOWED"]
    for kept in (*heads, ""):
        moved = [path for head, found in paths.items() if head != kept for path in found]
        for place, path in enumerate(moved):
            away.mkdir(exist_ok=True)
            path.rename(away / str(place))
        assert all(paths.values())
        settings_told = ""
        try:
            settings.test_settings(test.lab.experiment, home / "supervisor-test")
        except ValueError as error:
            settings_told = str(error)
        for place, path in enumerate(moved):
            (away / str(place)).rename(path)
        good = ("no tasks.json names its settings" in settings_told) == bool(kept)
        sure("each_trace_of_a_test_needs_its_record", good, (kept, settings_told))


def check_plain(result: Result) -> None:
    for name, wanted in PLAIN_DIGESTS.items():
        with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
            root = Path(raw).resolve() / "run"
            test = Test(Result(PLAIN_SEED), root, name, FAULTS)
            with patched((disk, "counts_words", lambda _: True), (Harbor, "words", True)):
                found, cells = test.play(), sorted(map(str, shown(test.lab.home / "jobs/st-a")))
            root_text = str(test.lab.root)
            found["state"] = Path(test.world.places.state).read_text()
            found["table"] = json.dumps(cells).replace(NO_MEANS, "0.0 0 0")
            said = [line for line in test.world.output if WEEKLY not in line]
            found["said"] = "\n".join(said).replace(root_text, "")
        digest = hashlib.sha256(json.dumps(found, sort_keys=True).encode()).hexdigest()[:16]
        good = digest == wanted and "settings" not in found["supervisor-test/tasks.json"]
        result.require("settings", "a_test_without_a_key_has_the_same_bytes", good, (name, digest))


def check_late(result: Result, given: dict[str, Any]) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        test = SettingsTest(result, Path(raw).resolve() / "run", "plain", {})
        test.play()
        test.refused(given, CHANGED, "a_late_setting_is_refused")
        result.scenarios += test.lab.runs


def check_cell(result: Result) -> None:
    state, home_name = "alpha-abc1234-s3", "st-a"
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        home = Path(raw).resolve()
        for run in range(8):
            put_trial(home, home_name, state, "clear", "pass" if run < 5 else "fail", run)
        folder = home / "jobs" / home_name
        for run, trial in enumerate(sorted(folder.iterdir())):
            text = f"== {SIGN} ==\n5 passed" if run < 5 else "uvx: command not found"
            (trial / "verifier" / "test-stdout.txt").write_text(text)
        job = {"job_name": home_name, "jobs_dir": str(home / "jobs"), "n_samples": 8}
        path = home / f"{home_name}.json"
        tasks = [{"path": str(home / "states" / state)}]
        path.write_text(json.dumps({**job, "agents": [AGENTS["clear"]], "tasks": tasks}))
        for sign, wanted in ((None, (5, 8)), (SIGN, (5, 5)), (SIGN.upper(), (5, 5))):
            rows = export.job_rows(path, sign)
            lost = [row["unmeasured_reason"] for row in rows if not row["graded"]]
            good = cells(rows, state, "alpha")["clear"] == wanted
            good = good and lost == [LOST] * (8 - wanted[1])
            result.require("settings", "a_run_without_the_sign_is_no_failure", good, (sign, lost))


def check_values(result: Result) -> None:
    for value in (*BAD_SIGNS, "sk-abcdefgh12345 starts"):
        problem = settings.settings_problem({KEY: value})
        good = problem.startswith(f"{KEY} is not usable")
        result.require("settings", "a_wrong_value_is_refused", good, (value, problem))


def check_names(result: Result) -> None:
    for name, value, good in (
        ("root", "root session starts", False),
        ("root", "The ROOT starts", False),
        ("root", "rooted session starts", True),
        ("ab", "ab session starts", True),
    ):
        for key in (KEY, SCREEN_SIGN):
            with patched((Path, "home", staticmethod(lambda name=name: Path("/") / name))):
                world = wide_world(result, False, 0)
                world.write_allowlist(**{key: value})
                code, lines = run_dry(world, FakeServer(world), good)
                rows = f'{{"settings": {{"{key}": "{value}"}}}}'
                refused = False
                try:
                    export.refuse_private(rows, (Path.home().name,))
                except ValueError:
                    refused = True
            words = f"{key} is not usable, an export"
            seen = (code == screen.SETUP, any(words in line for line in lines))
            case = (name, key, value, code, lines[-1:], len(world.truth.launches))
            result.require("settings", "a_name_in_a_sign_is_told_first", refused != good, case)
            told_first = seen == (not good, not good) and not world.truth.launches
            result.require("settings", "a_name_in_a_sign_is_told_first", told_first, case)


def forgets(agent: dict, _options: Any) -> dict:
    return agent


def gives_tags_only(agent: dict, options: dict | None) -> dict:
    kept = {key: value for key, value in (options or {}).items() if key == "strip_tags"}
    return {**agent, "kwargs": agent["kwargs"] | kept}


def job_files(work: Path) -> list[Path]:
    return sorted(work.parent.glob("st-*.json"))


def settings_cases(result: Result) -> None:
    check_values(result)
    check_names(result)
    check_cell(result)
    check_plain(result)
    signed: dict[str, Any] = {KEY: SIGN}
    play_settings(result, signed, [{KEY: "another sign"}, {KEY: SIGN.upper()}, {}])
    others = [{**TAGS, AGENT: {"strip_tags": False}}, {KEY: SIGN}, {AGENT: TAGS[AGENT]}]
    play_settings(result, TAGS, others)
    others = [{AGENT: {"strip_tags": True}}, {AGENT: {"first_request_check": True}}, {}]
    play_settings(result, BOTH, others)
    check_late(result, signed)
    check_late(result, {AGENT: {"strip_tags": False}})
    changed = "a_changed_setting_is_refused"
    ends = "the_test_ends_ready"
    planted = Result(result.seed)
    with patched((settings, "private_problem", lambda *_: "")):
        check_names(planted)
    seen = {violation.invariant for violation in planted.violations}
    good = "a_name_in_a_sign_is_told_first" in seen
    result.require("settings.planted", "a_planted_bug_is_caught", good, seen)
    for bug, given, wanted in (
        ((export, "has_sign", lambda *_: True), signed, "each_run_is_exported_once"),
        ((desk, "test_settings", lambda *_: {KEY: SIGN}), signed, changed),
        ((desk, "set_agent", forgets), TAGS, ends),
        ((desk, "set_agent", gives_tags_only), BOTH, ends),
        ((desk, "check_agents", lambda *_: None), TAGS, "a_job_with_another_agent_is_refused"),
        ((table, "recorded_settings", lambda _: {}), signed, "the_hand_table_agrees"),
        ((settings, "traces", job_files), signed, "each_trace_of_a_test_needs_its_record"),
    ):
        planted = Result(result.seed)
        with patched(bug), contextlib.suppress(OSError, ValueError, KeyError, AssertionError):
            play_settings(planted, given, [{}])
        seen = {violation.invariant for violation in planted.violations}
        result.require(
            "settings.planted", "a_planted_bug_is_caught", wanted in seen, (wanted, seen)
        )
