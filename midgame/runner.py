import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from midgame import driver
from midgame.desk import check_dead, new_job, pool_agent, test_tasks
from midgame.disk import list_of, rule_of
from midgame.export import job_ended, job_rows
from midgame.runner_jobs import (
    CODES,
    GATE_OPEN,
    NO_PERMISSION,
    NOT_FINAL,
    SAYS_STOP,
    TASK_LEFT,
    Jobs,
    RunPlaces,
    Stop,
    limit_lines,
    read_state,
    time_limit,
)
from midgame.runs import band_limits, moment, next_job, read_screen
from midgame.screen import BUSY, DONE, GUARD_WAIT_SEC, SERVER, SETUP
from midgame.screen_rows import read_quota
from midgame.screen_server import Server, ServerError
from midgame.settings import BATCH_SIGN_KEY, recorded_settings, settings_lines

READY = "READY: ask the supervisors, then run the verdict"
REMOVE_TRIES = 3
KINDS = ("pool", "final", "a", "b")


def image_sizes(server: Server, names: list[str]) -> list[dict]:
    assert names
    done = server.docker("image", "inspect", *names)
    absent = [line for line in done.stderr.splitlines() if "no such image" in line.lower()]
    if done.returncode != 0 and not absent:
        raise ServerError(f"docker cannot inspect the images: {done.stderr.strip()[:200]}")
    for line in absent:
        server.say(f"docker: {line}")
    try:
        found = json.loads(done.stdout)
        return [{"RepoTags": image["RepoTags"], "Size": image["Size"]} for image in found]
    except (ValueError, KeyError, TypeError) as error:
        raise ServerError(f"docker gave no list of images: {type(error).__name__}") from error


def docker_folder(server: Server) -> str:
    done = server.docker("info", "--format", "{{.DockerRootDir}}")
    folder = done.stdout.strip()
    if done.returncode != 0 or not folder.startswith("/"):
        raise ServerError(f"docker does not name its root folder: {done.stderr.strip()[:200]}")
    return folder


class Runner(Jobs):
    chosen: dict | None = None

    def accept(self, ended: list[str], fewer: bool, limit_mb: int | None) -> None:
        alive = [job for job in ended if self.alive(job)]
        if alive:
            raise Stop(BUSY, f"--ended {alive[0]}: this job is alive")
        settings, before = self.desk.settings, self.check_limit(fewer, limit_mb)
        check_dead(self.desk, frozenset(ended))
        self.setup()
        self.chosen = self.choice()
        self.state["ended"] = sorted({*self.state["ended"], *ended})
        if fewer:
            chosen, leaves = self.desk.read("tasks"), self.leaving(gates=True)
            spare = [] if self.desk.job("a").exists() else driver.spare_tasks(chosen)
            if spare:
                raise Stop(TASK_LEFT, f"--fewer: replace first, in band are left: {spare}")
            self.state["accepted"] = len(chosen["tasks"]) - len(leaves)
        self.change_limit(before, limit_mb or before)
        self.save()
        for line in [*limit_lines(self.state), *settings_lines(settings)]:
            self.server.say(line)

    def change_limit(self, before: int, limit_mb: int) -> None:
        self.state["state_mb_max"] = limit_mb
        if limit_mb == before:
            return
        self.server.say(f"size limit: changed from {before} MB to {limit_mb} MB")
        (self.desk.work / "gates.json").unlink(missing_ok=True)
        if self.state["accepted"]:
            self.state["accepted"] = 0
            self.server.say(
                "the accepted smaller number of tasks was for the old limit: it is void"
            )

    def check_limit(self, fewer: bool, limit_mb: int | None) -> int:
        known = self.server.exists(self.places.state)
        saved = self.state["state_mb_max"] if known else None
        before = driver.recorded_limit(self.desk, saved) or driver.STATE_MB_FROZEN
        if limit_mb in (None, before):
            if fewer:
                driver.check_table(self.desk, before)
            return before
        text = f"--state-mb-max {limit_mb}: the limit of this test is {before} MB"
        if self.desk.job("a").exists():
            why = "a task could come back without runs of batch a, or a played task could leave"
            raise Stop(SETUP, f"{text}, and batch a exists: {why}")
        if fewer:
            why = "--fewer counts the tasks that stay in the gates.json of the old limit"
            way = "start with the new limit only, then with --fewer if tasks still leave"
            raise Stop(SETUP, f"{text}, and {why}: {way}")
        self.check_stop()
        return before

    def setup(self) -> None:
        home = self.places.home
        needed = (self.places.harbor, f"{home}/tmp", str(self.experiment / "frozen.json"))
        missing = [path for path in needed if not self.server.exists(path)]
        if missing:
            raise Stop(SETUP, f"missing: {', '.join(missing)}")
        measured = self.server.device("/")
        for path in (home, docker_folder(self.server)):
            if self.server.device(path) != measured:
                text = "is not on the filesystem of /, which the disk guard measures"
                raise Stop(SETUP, f"{path} {text}")

    def choice(self) -> dict | None:
        desk, ledger = self.desk, f"{self.places.home}/screen/ledger.jsonl"
        if (desk.work / "tasks.json").exists():
            return None
        listed = (self.experiment / "allowlist.json").read_text(encoding="utf-8")
        order, rows = read_screen(listed, self.server.read(ledger) or "")
        if next_job(order, rows, band_limits(self.desk.design)[0]) is not None:
            raise Stop(NOT_FINAL, f"the screen is not final: {ledger}")
        chosen = driver.choose_tasks(desk, Path(ledger), ())
        if not chosen["tasks"]:
            raise Stop(SAYS_STOP, f"the screen says stop: in band are {chosen['in_band']}")
        return chosen

    def choose(self) -> None:
        self.step("choose the test tasks")
        desk = self.desk
        if self.chosen is not None:
            desk.write("tasks", self.chosen)
        self.server.say(f"test tasks: {', '.join(test_tasks(desk))}")
        if not self.server.exists(self.places.permission):
            raise Stop(NO_PERMISSION, f"{self.places.permission} does not exist")

    def drawn(self, task: str) -> bool:
        return (self.desk.work / f"draw-{task}.json").exists()

    def leaving(self, *, gates: bool) -> dict[str, str]:
        desk, leaves = self.desk, {}
        table = desk.read("gates") if gates and (desk.work / "gates.json").exists() else {}
        for task in test_tasks(desk):
            why = desk.read(f"draw-{task}")["leaves"] if self.drawn(task) else ""
            leaves[task] = why or table.get(task, {}).get("leaves", "")
        return {task: why for task, why in leaves.items() if why}

    def check_left(self, *, gates: bool) -> bool:
        chosen, leaves = self.desk.read("tasks"), self.leaving(gates=gates)
        size, stay = chosen["design_tasks"], len(chosen["tasks"]) - len(leaves)
        if stay >= (self.state["accepted"] or size):
            return stay < size
        spare = [] if self.desk.job("a").exists() else driver.spare_tasks(chosen)
        why = "; ".join(f"{task}: {text}" for task, text in leaves.items())
        gone = " ".join([*chosen["without"], *leaves])
        way = f"driver tasks --ledger LEDGER --without {gone}" if spare else "start with --fewer"
        text = f"{stay} of {size} test tasks stay ({why}), {len(spare)} more are in band: {way}"
        raise Stop(TASK_LEFT, text)

    def pools(self) -> None:
        for task in test_tasks(self.desk):
            self.check_left(gates=False)
            if self.drawn(task):
                continue
            kind = f"pool-{task}"
            if not self.desk.job(kind).exists():
                self.step(f"write the pool job of {task}")
                new_job(
                    self.desk, kind, [self.desk.task(task)], [pool_agent(self.desk)], driver.RUNS
                )
            self.run_kind(kind)
            self.step(f"draw the moments of {task}")
            driver.draw(self.desk, task, self.dead)
        self.check_left(gates=False)

    def remove(self) -> None:
        tasks = [task for task in test_tasks(self.desk) if task not in self.state["removed"]]
        if not tasks:
            return
        self.check_stop()
        self.server.say("remove the images that no moment uses")
        for turn in range(REMOVE_TRIES):
            failed = driver.remove_images(self.desk, True)
            if not failed:
                self.state["removed"] += tasks
                self.save()
                return
            if turn + 1 < REMOVE_TRIES:
                self.server.sleep(GUARD_WAIT_SEC)
        self.server.say(f"IMAGES LEFT: {failed} could not be removed, the next start tries again")

    def finals(self) -> None:
        if driver.finals_left(self.desk):
            self.step("write the job of the final states")
            driver.write_finals(self.desk)
        for kind in self.desk.final_kinds():
            self.run_kind(kind)

    def measure(self) -> dict:
        sizes, limit_mb = Path(self.places.sizes), self.state["state_mb_max"]
        return driver.gates(self.desk, sizes, self.dead, limit_mb)

    def gates(self) -> bool:
        self.step("measure the sizes and the gates")
        desk, names = self.desk, []
        leaves = self.leaving(gates=False)
        for task in [name for name in test_tasks(desk) if name not in leaves]:
            names.append(driver.base_image(desk, task))
            names += [moment["image"] for moment in desk.read(f"draw-{task}")["moments"]]
        sizes = image_sizes(self.server, names) if names else []
        self.server.write(self.places.sizes, json.dumps(sizes, indent=1))
        table = self.measure()
        fewer = self.check_left(gates=True)
        for task, row in table.items():
            for gate in ("final_state", "stored_state"):
                if not row["leaves"] and row[gate][0] != driver.PASS:
                    raise Stop(GATE_OPEN, f"{task}: gate {gate} is {row[gate][0]}: {row[gate][1]}")
        return fewer

    def moments(self) -> None:
        self.pools()
        self.remove()
        self.finals()
        fewer = self.gates()
        self.step("write batch a")
        driver.write_batch(self.desk, "a", fewer)

    def export(self, kind: str) -> None:
        self.step(f"export {kind}")
        driver.export(self.desk, kind, self.dead, ())

    def run(self) -> int:
        self.choose()
        if not self.desk.job("a").exists():
            self.moments()
        else:
            self.remove()
        if not all(self.drawn(task) for task in test_tasks(self.desk)):
            raise Stop(SETUP, "tasks.json has a task without a draw, but batch a exists")
        for batch in ("a", "b"):
            if not self.desk.job(batch).exists():
                self.step(f"write batch {batch}")
                driver.write_batch(self.desk, batch)
            self.run_kind(batch)
            self.export(batch)
        self.export("pool")
        self.export("final")
        self.step("measure the gates again")
        self.measure()
        self.check_left(gates=True)
        for kind in KINDS:
            assert (self.desk.work / f"export-{kind}.jsonl.done").exists(), f"no export of {kind}"
        self.step("ready")
        blind = read_quota(self.server, self.places, self.since).blind
        if blind:
            self.server.say(blind)
        self.remove()
        self.server.say(READY)
        return DONE


def progress(
    server: Server, places: RunPlaces, state: dict, experiment: Path | None = None
) -> list[str]:
    job, home = state["job"], Path(places.home)
    path = Path(places.config(job))
    if not job or not path.exists():
        return ["job in work: none"]
    sign = recorded_settings(home / "supervisor-test").get(BATCH_SIGN_KEY)
    rule = rule_of(home, job, list_of(home, experiment))
    rows, folder = job_rows(path, sign, rule), f"{places.jobs}/{job}"
    done = [
        row
        for row in rows
        if row["trial"] and server.exists(f"{folder}/{row['trial']}/result.json")
    ]
    graded = sum(row["graded"] for row in done)
    alive = server.alive(job) or job in server.harbor_runs()
    word = "complete" if job_ended(path) else "running" if alive else "NOT running"
    begin = moment(state["started"].get(job))
    minutes = "unknown" if begin is None else f"{(server.now() - begin).total_seconds() / 60:.0f}"
    return [
        f"job in work: {job}, {word}",
        f"runs done: {len(done)} of {len(rows)}, graded {graded}, unmeasured {len(done) - graded}",
        f"runs without a result yet: {len(rows) - len(done)}",
        f"minutes since its start: {minutes}, limit {time_limit(len(rows)) // 60}",
    ]


def status(
    server: Server, places: RunPlaces, since: datetime | None, experiment: Path | None = None
) -> int:
    state, path = read_state(server, places), Path(places.home) / "supervisor-test" / "tasks.json"
    chosen: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    quota = read_quota(server, places, since)
    stop = server.read(places.stop)
    lines = [
        f"step: {state['step'] or 'not started'}",
        f"test tasks: {', '.join(chosen.get('tasks', [])) or 'not chosen'}",
        f"tasks that left: {', '.join(chosen.get('without', [])) or 'none'}",
        *progress(server, places, state, experiment),
        f"jobs declared dead: {', '.join(state['ended']) or 'none'}",
        *limit_lines(state),
        *settings_lines(recorded_settings(path.parent)),
        f"free disk: {server.disk_mb()} MB, lowest {min(state['disk_min_mb'].values(), default='-')}",
        f"newest quota value: {'unknown' if quota.value is None else f'{quota.value:.1%}'}",
        *([quota.blind] if quota.blind else []),
        f"stop file: {'none' if stop is None else stop.strip() or 'empty'}",
    ]
    print("\n".join(lines))
    return DONE


def act(server: Server, places: RunPlaces, options: argparse.Namespace) -> int:
    since = moment(options.quota_since)
    try:
        if options.command == "status":
            return status(server, places, since, options.experiment)
        if not server.lock():
            raise Stop(BUSY, "another copy of this tool or the screen runs")
        runner = Runner(server, places, options.experiment.resolve(), since)
        runner.accept(options.ended, options.fewer, options.state_mb_max)
        return runner.run()
    except Stop as stop:
        server.say(f"EXIT {stop.code} ({CODES[stop.code]}): {stop}")
        return stop.code
    except (ServerError, OSError) as error:
        server.say(f"EXIT {SERVER} ({CODES[SERVER]}): {type(error).__name__}: {error}")
        return SERVER
    except (ValueError, KeyError, AssertionError) as error:
        server.say(f"EXIT {SETUP} ({CODES[SETUP]}): {type(error).__name__}: {error}")
        return SETUP


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.runner", allow_abbrev=False)
    parser.add_argument("command", choices=("run", "status"))
    parser.add_argument("--home", default="/root/midgame")
    parser.add_argument("--experiment", type=Path, required=True, help="folder with frozen.json")
    parser.add_argument("--quota-since", metavar="UTC_TIME", help="do not read older quota values")
    text = "names of dead jobs (st-...): count the trials that they finished"
    parser.add_argument("--ended", nargs="+", default=[], metavar="JOB", help=text)
    parser.add_argument("--fewer", action="store_true", help="go on with the tasks that stay now")
    driver.add_state_mb(parser)
    options = parser.parse_args(argv)
    if options.quota_since is not None and moment(options.quota_since) is None:
        parser.error("--quota-since needs a time such as 2026-12-28T00:00:00Z")
    places = RunPlaces(os.path.realpath(options.home), "")
    return act(Server(places), places, options)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
