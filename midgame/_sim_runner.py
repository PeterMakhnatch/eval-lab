import contextlib
import io
import json
import random
import tempfile
import time
from argparse import Namespace
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from subprocess import CompletedProcess

from midgame import driver, processes, runner, screen
from midgame._sim_fakes import Result, patched
from midgame._sim_harbor import PLAN, START, Harbor
from midgame._sim_runner_world import RAISED_MB, FakeRunServer, Killed, RunWorld, changes
from midgame.desk import Dead, Desk
from midgame.runner_jobs import (
    DIED,
    EMPTY,
    GATE_OPEN,
    LONG,
    NO_PERMISSION,
    NOT_FINAL,
    RETRY_HELD,
    SAYS_STOP,
    TASK_LEFT,
    Jobs,
    RunPlaces,
    Stop,
    read_state,
    time_limit,
)
from midgame.screen_server import Places, Server, ServerError

CASES: dict[str, set[int]] = {
    "plain": set(),
    "permission": {NO_PERMISSION},
    "not_final": {NOT_FINAL},
    "says_stop": {SAYS_STOP},
    "pool": {TASK_LEFT},
    "final": {TASK_LEFT},
    "size": {TASK_LEFT},
    "tokens": {TASK_LEFT},
    "fewer": {TASK_LEFT},
    "late_fewer": {TASK_LEFT},
    "open_gate": {GATE_OPEN},
    "die": {DIED},
    "die_retry": {DIED},
    "die_empty": {DIED},
    "disk": {screen.DISK},
    "memory": {screen.MEMORY},
    "stranger": {screen.BUSY},
    "short_wait": set(),
    "quota": {screen.QUOTA},
    "stop": {screen.STOPPED},
    "fill": {screen.DISK_WATCH},
    "lock": {screen.BUSY},
    "write_error": {screen.SERVER},
    "fewer_twice": {TASK_LEFT},
    "kill_launch": set(),
    "late_pid": set(),
    "frozen": {screen.SETUP},
    "late_stop": {screen.STOPPED},
    "quota_reset": set(),
    "stuck_image": set(),
    "other_disk": {screen.SETUP},
    "login": {RETRY_HELD},
    "long_inside": set(),
    "long_over": {LONG},
    "size_later": {TASK_LEFT},
    "size_raised": set(),
    "size_kept": set(),
    "size_over": {TASK_LEFT},
}
BRIEF = ("permission", "not_final", "disk", "memory", "stranger", "lock", "other_disk")
STARTS_MAX = 120
SCREENS_MAX = 50
FAULTS = 0.15
KILLS = 2
KILL_CASES = ("pool", "size_raised")
LONG_ONLY = (
    *("fewer", "late_fewer", "write_error", "login", "stop", "die_empty", "die_retry"),
    *("short_wait", "long_inside", "tokens", "size_raised"),
)
Picture = dict[str, str]


class Test:
    task_count, enough = 12, 8
    band_wanted: int | None = None

    def __init__(self, result: Result, root: Path, name: str, faults: float, kills: float = 0.0):
        self.name, self.lab = name, Harbor(result, root, self.task_count)
        self.lab.enough = self.enough
        self.lab.fault_rate = faults
        self.rng = random.Random(f"midgame-runner/{name}/{result.seed}")
        self.world = RunWorld(self.lab, name, self.rng)
        self.world.kill_rate = kills
        self.codes: set[int] = set()
        self.ended: list[str] = []
        self.fewer, self.kills = False, 0
        self.since: str | None = None
        self.limit_mb = RAISED_MB if name in ("size_raised", "size_kept", "size_over") else None
        self.prepare()

    def prepare(self) -> None:
        lab, hour = self.lab, timedelta(hours=1)
        band = {"says_stop": 4, "fewer": 5, "late_fewer": 5, "fewer_twice": 5}.get(self.name, 6)
        band = self.band_wanted or band
        for _ in range(SCREENS_MAX):
            self.whole = lab.screen(band).read_text()
            if len(lab.band) == band:
                break
        assert len(lab.band) == band
        self.ledger = lab.home / "screen" / "ledger.jsonl"
        self.ledger.parent.mkdir()
        part = "".join(self.whole.splitlines(keepends=True)[:32])
        self.ledger.write_text(part if self.name == "not_final" else self.whole)
        for path in ("venv/bin/harbor", "tmp/x", "supervisor-test/POOL-ALLOWED"):
            (lab.home / path).parent.mkdir(parents=True, exist_ok=True)
            (lab.home / path).write_text("")
        if self.name == "permission":
            (lab.home / "supervisor-test" / "POOL-ALLOWED").unlink()
        if self.name in ("pool", "fewer"):
            lab.short.add(lab.band[1])
        if self.name == "fewer_twice":
            lab.short |= {lab.band[1], lab.band[3]}
        lows = {"disk": 20479, "memory": 1999, "stranger": 1}
        for place, (what, value) in enumerate(lows.items()):
            begin = START + place * hour / 10
            if self.name == "short_wait":
                self.world.low[what] = begin, begin + hour / 10, value
            if self.name == what:
                self.world.low[what] = START, START + 2 * hour, value

    def start(self) -> int | None:
        world, quiet = self.world, io.StringIO()
        given = {"ended": self.ended, "fewer": self.fewer, "quota_since": self.since}
        given["state_mb_max"] = self.limit_mb
        world.limit_mb = self.limit_mb or world.limit_mb
        said = len(world.output)
        options = Namespace(command="run", experiment=self.lab.experiment, **given)
        server = FakeRunServer(world)
        with (
            patched(*changes(world)),
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            world.armed, world.alarm = True, False
            try:
                return runner.act(server, world.places, options)
            except Killed:
                self.kills += 1
                return None
            finally:
                world.armed = False
                self.check_limit(world.output[said:])
                if server.lock_file is not None:
                    server.lock_file.close()

    def check_limit(self, said: list[str]) -> None:
        path = Path(self.world.places.state)
        state = json.loads(path.read_text()) if path.exists() else {}
        if self.limit_mb is not None and state.get("state_mb_max") == self.limit_mb:
            self.limit_mb = None
        lines = [text for text in said if text.endswith("(frozen value 300 MB)")]
        limit = self.world.limit_mb
        wanted = [f"size limit for a stored state: {limit} MB (frozen value 300 MB)"]
        begun = any(not text.startswith(("size limit", "EXIT")) for text in said)
        good = lines == wanted if limit != 300 and begun else lines in ([], wanted)
        self.world.sure("each_start_tells_a_raised_limit", good, said[:5])

    def raise_later(self) -> None:
        path = Path(self.world.places.state)
        state = json.loads(path.read_text())
        self.world.sure("the_frozen_limit_is_the_default", state.pop("state_mb_max") == 300)
        path.write_text(json.dumps(state))
        self.limit_mb = RAISED_MB

    def lead(self, code: int) -> None:
        world, text = self.world, self.world.output[-1]
        self.ended, self.fewer = [], False
        self.codes.add(code)
        if code == NO_PERMISSION:
            Path(world.places.permission).write_text("")
        elif code == NOT_FINAL:
            self.ledger.write_text(self.whole)
        elif code == RETRY_HELD:
            self.allow_retry(text)
        elif code == LONG:
            begin, limit = world.began[text.split(": ", 1)[1].split()[0]]
            late = (world.clock - begin).total_seconds() / 60 - limit
            world.advance(7200)
            world.sure(
                "the_limit_is_5_minutes_for_a_run",
                late >= 0 and (self.kills or late <= 1),
                late,
            )
        elif self.name == "size_later" and "stored_state" in text and world.limit_mb == 300:
            self.raise_later()
        elif code in (TASK_LEFT, GATE_OPEN):
            self.replace(text)
        elif code == DIED:
            self.ended = [job for job, folder in world.died.items() if folder and job in text]
        elif code == screen.SETUP:
            wanted = "freeze check fails" if self.name == "frozen" else "is not on the filesystem"
            world.sure("the_setup_stop_is_clear", wanted in text, text)
            (self.lab.experiment / "plan.md").write_text(PLAN)
        elif code in (screen.STOPPED, screen.DISK_WATCH):
            Path(world.places.stop).unlink()
            world.advance(9000)
        elif code == screen.QUOTA:
            self.lab.quota = 0.1
            self.since = (START + timedelta(seconds=self.lab.runs + 1)).isoformat()
        elif code in (screen.DISK, screen.MEMORY, screen.BUSY):
            world.advance(3600)

    def allow_retry(self, text: str) -> None:
        kind = text.rsplit("RETRY-ALLOWED-", 1)[1]
        path = Path(self.world.places.retry_permission(kind))
        good = self.world.is_held(f"st-{kind}") and not path.exists()
        self.world.sure("only_many_lost_runs_wait", good and "unmeasured (" in text, text)
        self.lab.login_from = None
        path.write_text("")

    def replace(self, text: str) -> None:
        lab, work = self.lab, self.lab.home / "supervisor-test"
        chosen = json.loads((work / "tasks.json").read_text())
        table, gone = work / "gates.json", set(chosen["without"])
        rows = json.loads(table.read_text()) if table.exists() else {}
        for task in chosen["tasks"]:
            path = work / f"draw-{task}.json"
            leaves = path.exists() and json.loads(path.read_text())["leaves"]
            if leaves or rows.get(task, {}).get("leaves") or f"{task}: gate " in text:
                gone.add(task)
        self.world.sure("a_task_left", gone, text)
        spare = [task for task in lab.band if task not in {*gone, *chosen["tasks"]}]
        late = (lab.home / "st-a.json").exists()
        new = gone - set(chosen["without"])
        if not late and (spare or f"{text}".count(": gate ")) and new:
            with patched(*changes(self.world)):
                lab.expect("tasks", "--ledger", str(self.ledger), "--without", *sorted(gone))
            return
        self.fewer = True
        self.world.allowed = self.world.leaving()

    def play(self) -> Picture:
        code: int | None = None
        for _ in range(STARTS_MAX):
            code = self.start()
            if code == 0 and self.world.stuck:
                left = self.world.output[-2].startswith("IMAGES LEFT: 1 ")
                self.world.sure("images_left_are_said", left, self.world.output[-3:])
                self.world.stuck, self.world.name = "", "plain"
                continue
            if code == 0:
                break
            if code is None and self.world.brief and self.world.launches:
                self.world.sure("each_expected_stop_occurs", CASES[self.name] <= self.codes)
                return {}
            if code is None:
                late = self.name == "late_pid"
                self.world.advance(0 if late else self.rng.choice((0, 1, 60, 7200)))
                continue
            known = code in CASES[self.name] | {RETRY_HELD, TASK_LEFT}
            self.world.sure("each_stop_has_its_reason", known, self.world.output[-3:])
            if code == SAYS_STOP or not known:
                break
            self.lead(code)
        wanted = CASES[self.name]
        if self.kills or (self.name == "die_retry" and self.world.first("die")):
            wanted = set()
        self.world.sure("each_expected_stop_occurs", wanted <= self.codes | {code})
        if self.name == "says_stop":
            self.world.sure("no_job_after_a_stop_of_the_screen", not self.world.launches)
            return {}
        ready = code == 0 and self.world.output[-1] == runner.READY
        self.world.sure("the_test_ends_ready", ready, self.world.output[-3:])
        if ready:
            self.world.check_end()
        return self.world.picture()


def one_test(
    result: Result, name: str, kill: tuple[int, bool] | None = None, *, brief: bool = False
) -> tuple[Picture, Test]:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        test = Test(result, Path(raw).resolve() / "run", name, FAULTS)
        test.world.kill_at, test.world.brief = kill, brief
        picture = test.play()
        result.scenarios += test.lab.runs
        return picture, test


def killed_tests(result: Result, count: int, name: str) -> int:
    whole, test = one_test(result, name)
    places = range(1, test.world.points + 1)
    chosen = [(place, before) for place in places for before in (True, False)]
    rng = random.Random(f"midgame-runner-kills/{name}/{result.seed}")
    for place, before in rng.sample(chosen, min(count, len(chosen))):
        seen, other = one_test(result, name, (place, before))
        differ = [key for key in {*whole, *seen} if whole.get(key) != seen.get(key)]
        detail = (name, place, before, differ[:5])
        result.require("runner.kill", "the_kill_occurs", other.kills == 1, detail)
        result.require("runner.kill", "a_kill_changes_nothing", not differ, detail)
    return len(chosen)


def check_server(result: Result, root: Path) -> None:
    home = root / "home"
    places = RunPlaces(str(home), "")
    server = Server(places, str(root / "proc"))
    python, tool = f"{home}/venv/bin/python", f"{home}/venv/bin/harbor"
    for pid, words in {
        "10": (python, tool, "run", "-c", f"{home}/restart-check-3.json"),
        "11": ("/usr/bin/python", "/opt/other/bin/harbor", "run", "-c", "/opt/x.json"),
        "12": (python, "-m", "midgame.runner", "run", "--home", str(home)),
        "13": ("grep", "harbor"),
        "14": (python, "venv/bin/harbor", "run", "-c", "st-a.json"),
        "15": (),
        "17": (python, "-m", "harbor.cli.main", "run", "-c", f"{home}/other.json"),
        "18": (python, "-m", "harbor", "run", "-c", f"{home}/last.json"),
        "19": ("/usr/bin/python", "-m", "harbor.cli.main", "run", "-c", "/opt/y.json"),
    }.items():
        (root / "proc" / pid).mkdir(parents=True)
        (root / "proc" / pid / "cmdline").write_bytes("\0".join(words).encode() + b"\0")
    (root / "proc" / "16").mkdir()
    (root / "proc" / "14" / "cwd").symlink_to(home)
    runs, wanted = server.harbor_runs(), ["restart-check-3", "st-a", "other", "last"]
    result.require("runner.server", "own_runs_are_seen", runs == wanted, runs)
    for text in ("1\n", "2\n"):
        server.append(places.disk_log, text)
    good = server.read(places.disk_log) == "1\n2\n"
    result.require("runner.server", "the_disk_log_grows", good)
    screens = Server(Places(str(home), ""))
    good = server.lock() and not screens.lock()
    result.require("runner.server", "1_lock_with_the_screen", good)
    for opened in (server, screens):
        opened.lock_file.close()
    check_processes(result, root)

    def docker(*words: str) -> CompletedProcess:
        return CompletedProcess(words, 1, "[]", "Cannot connect to docker")

    try:
        with patched((server, "docker", docker)):
            runner.image_sizes(server, ["a:1"])
        good = False
    except ServerError:
        good = True
    result.require("runner.server", "a_docker_error_is_no_missing_image", good)


def process_cases(home: Path) -> tuple[tuple[tuple[str, ...], str, str], ...]:
    python, tool, outside = f"{home}/venv/bin/python", f"{home}/venv/bin/harbor", "/opt/tools"
    midgame = (python, "-B", "-m", "midgame.screen", "--home", str(home), "run")
    return (
        ((python, tool, "run", "-c", f"{home}/a.json", "-m", "x"), "/", "a"),
        (("/usr/bin/python", f"{outside}/harbor", "run", "-c", "st-a.json"), str(home), "st-a"),
        (("harbor", "run", "--config=st-b.json"), f"{home}/jobs", "st-b"),
        (("harbor", "run", f"--config={home}/st-c.json"), "/", "st-c"),
        (("python", "-m", "harbor.cli.main", "job", "start", "-c", "d.json"), str(home), "d"),
        ((tool, "jobs", "resume", "-p", "jobs/st-a"), str(home), "process"),
        (("choom", "-n", "1000", "--", tool, "run", "-c", f"{home}/e.json"), "/", "e"),
        (("harbor", "run", "-c", "st-a.json"), f"{home}-other", ""),
        (("harbor", "run", "-c", "st-a.json"), "", ""),
        ((tool, "view", f"{home}/jobs"), str(home), ""),
        ((python, "-m", "harbor.cli.main", "view", f"{home}/jobs"), str(home), ""),
        (midgame, str(home), ""),
        ((python, "-m", "midgame.runner", "run", "--home", str(home)), str(home), ""),
        (("grep", "harbor", f"{home}/st-a.json"), str(home), ""),
        (("grep", "-F", "harbor", "run", f"{home}/st-a.json"), "/", ""),
        (("tail", "-f", "harbor", "run"), str(home), ""),
        (("vim", "harbor", "run", "st-a.json"), str(home), ""),
        ((python, "-m", "harbor", "run", "-c", f"{home.name}/f.json"), str(home.parent), "f"),
        ((python, "-X", "dev", "-Bm", "harbor", "run", "-c", "g.json"), str(home), "g"),
        ((python, "-W", "error", tool, "run", "-c", "h.json"), str(home), "h"),
        ((python, "-c", "import harbor", "run", f"{home}/x.json"), str(home), ""),
        (("harbor", "run", "-c", f"{home}/../{home.name}-old/st-a.json"), "/", ""),
        (("harbor", "run", "-c", f"../{home.name}-old/st-a.json"), str(home), ""),
        ((tool, "run", "-c", f"{home}-old/st-a.json"), "/", ""),
        ((tool, "run", "-c", f"{home}-old/st-a.json", "-m", "a/b"), str(home), ""),
        ((tool, "run", "-c", "/opt/i.json", "--jobs-dir", f"{home}/jobs"), "/", "i"),
        ((tool, "jobs", "resume", "-p", f"{home.name}/jobs/st-a"), str(home.parent), "process"),
        ((tool, "run", "-p", "/opt/tasks/one"), str(home), "process"),
        (("timeout", "9000", tool, "run", "-c", f"{home}/j.json"), "/", "j"),
        (("timeout", "9000", "grep", "harbor", "run", f"{home}/k.json"), "/", ""),
        ((python, f"{home}/st-a.json"), str(home), ""),
    )


def check_processes(result: Result, root: Path) -> None:
    rng = random.Random(f"midgame-processes/{result.seed}")
    for name in ("midgame", "harbor", "harbor.d"):
        home, proc = root / name, root / f"proc-{name}"
        cases = [*process_cases(home)]
        rng.shuffle(cases)
        for pid, (words, place, _) in enumerate(cases, 10):
            (proc / str(pid)).mkdir(parents=True)
            (proc / str(pid) / "cmdline").write_bytes("\0".join(words).encode() + b"\0")
            if place:
                (proc / str(pid) / "cwd").symlink_to(place)
        for places in (RunPlaces(str(home), ""), Places(str(home), "")):
            found = Server(places, str(proc)).harbor_runs()
            named = [
                f"{job} {pid}" if job == "process" else job
                for pid, (*_, job) in enumerate(cases, 10)
            ]
            wanted = [job for job in named if job]
            good = sorted(found) == sorted(wanted)
            result.require(
                "runner.server", "real_harbor_runs_of_the_home", good, (name, found, wanted)
            )
        result.scenarios += 1


def any_program(words: list[str]) -> list[str]:
    places = [place for place, word in enumerate(words) if Path(word).name == "harbor"]
    return words[places[0] + 1 :] if places else []


def any_verb(words: list[str]) -> list[str]:
    return processes.after_harbor(words)


def without_the_folder(home: str, _folder: str | None, told: list[str]) -> bool:
    return processes.is_inside(home, None, next((w for w in told if w.startswith("/")), "."))


def by_the_folder(home: str, folder: str | None, _told: list[str]) -> bool:
    return processes.is_inside(home, folder, ".")


def planted_processes(result: Result) -> None:
    bugs = (
        (processes, "after_harbor", any_program),
        (processes, "run_words", any_verb),
        (processes, "is_of_home", without_the_folder),
        (processes, "is_of_home", by_the_folder),
        (processes, "is_of_home", lambda home, _, told: any(home in word for word in told)),
    )
    for bug in bugs:
        planted = Result(result.seed)
        with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw, patched(bug):
            check_processes(planted, Path(raw).resolve())
        seen = {violation.invariant for violation in planted.violations}
        good = "real_harbor_runs_of_the_home" in seen
        result.require("runner.planted", "a_wrong_process_rule_is_caught", good, (bug[1], seen))


def planted_freeze(result: Result) -> None:
    def no_check(_jobs: Jobs, _job: str) -> None:
        return None

    planted = Result(result.seed)
    with patched((Jobs, "check_freeze", no_check)):
        one_test(planted, "frozen", brief=True)
    seen = {violation.invariant for violation in planted.violations}
    good = "the_freeze_check_passes_at_launch" in seen
    result.require("runner.planted", "a_launch_without_a_freeze_check_is_caught", good, seen)


def planted_limit(result: Result) -> None:
    real = driver.gates

    def forgets(desk: Desk, sizes: Path, dead: Dead, limit_mb: int) -> dict:
        again = desk.job("b").exists()
        return real(desk, sizes, dead, driver.STATE_MB_FROZEN if again else limit_mb)

    planted = Result(result.seed)
    with patched((driver, "gates", forgets), (driver, "check_record", lambda *_: None)):
        one_test(planted, "size_raised")
    seen = {violation.invariant for violation in planted.violations}
    good = "a_task_leaves_for_its_size_only_over_the_limit" in seen
    result.require("runner.planted", "a_second_gate_step_without_the_limit_is_caught", good, seen)


def refused(call: Callable[[], object], error: type[BaseException], text: str) -> bool:
    told = io.StringIO()
    try:
        with contextlib.redirect_stderr(told):
            call()
    except error as stop:
        code = stop.code if isinstance(stop, (SystemExit, Stop)) else None
        return code == screen.SETUP and text in f"{stop} {told.getvalue()}"
    return False


def check_limits(result: Result, root: Path) -> None:
    places = RunPlaces(str(root / "limits"), "")
    server = Server(places, str(root / "proc"))
    old = {key: value for key, value in EMPTY.items() if key != "state_mb_max"}
    for value, good in ((None, True), (300, True), (5000, True), (299, False), (5001, False)):
        state = old if value is None else {**old, "state_mb_max": value}
        server.write(places.state, json.dumps(state))
        if good:
            seen = read_state(server, places)["state_mb_max"] == (value or 300)
        else:
            seen = refused(lambda: read_state(server, places), Stop, "wrong size limit")
        result.require("runner.limit", "a_state_file_gives_its_limit", seen, value)
    for text in ("299", "5001", "-1", "1e3", "x", ""):
        words = ["run", "--home", str(root), "--experiment", str(root), f"--state-mb-max={text}"]
        seen = refused(lambda given=words: runner.main(given), SystemExit, "from 300 to 5000")
        result.require("runner.limit", "a_limit_out_of_range_is_refused", seen, text)
    good = [driver.state_mb(text) for text in ("300", "5000")] == [300, 5000]
    result.require("runner.limit", "both_ends_of_the_range_are_good", good)


def runner_cases(result: Result) -> None:
    planted_freeze(result)
    planted_processes(result)
    planted_limit(result)
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        check_server(result, Path(raw).resolve())
        check_limits(result, Path(raw).resolve())
    hours = [time_limit(runs) / 3600 for runs in (8, 36, 37, 512)]
    good = hours == [3, 3, 37 / 12, 512 / 12]
    result.require("runner.limit", "15_minutes_for_a_run_and_3_at_once", good, hours)
    for name in [name for name in CASES if name not in LONG_ONLY]:
        one_test(result, name, brief=name in BRIEF)
    for name in KILL_CASES:
        killed_tests(result, KILLS, name)


def random_test(result: Result) -> None:
    rng = random.Random(f"midgame-runner-random/{result.seed}")
    name, faults = rng.choice(list(CASES)), rng.choice((0.0, 0.1, 0.25))
    kills = rng.choice((0.0, 0.01, 0.05))
    kills = min(kills, 0.01) if name == "stuck_image" else kills
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        Test(result, Path(raw).resolve() / "run", name, faults, kills).play()


def long_runner_check(rounds: int) -> int:
    started, result = time.monotonic(), Result(1)
    for name in CASES:
        one_test(result, name)
    places = sum(killed_tests(result, 10**6, name) for name in KILL_CASES)
    violations = list(result.violations)
    for seed in range(rounds):
        result = Result(seed)
        random_test(result)
        violations += result.violations
    for violation in violations[:20]:
        print(f"Failure: {violation.format()[:1500]}")
    print(
        f"Runner: 1 kill at each of {places} places and {rounds} random tests."
        f" Violations: {len(violations)}. Time: {time.monotonic() - started:.1f} s."
    )
    return int(bool(violations))
