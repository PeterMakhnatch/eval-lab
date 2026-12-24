import contextlib
import io
import json
from typing import cast

from midgame import screen, screen_listing, screen_rows, screen_sign
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import SEED_STEP, FakeServer, Killed, play
from midgame._sim_screen_ids import DyingServer, EndingServer, calm_world, run_act
from midgame._sim_screen_images import refused
from midgame._sim_screen_world import HOME, SIGN, SIGNS, World, recount
from midgame.runs import DISK_SIGNS, dig, parse, read_screen, reason_of
from midgame.screen_server import Places, Server, ServerError

SIGN_ROUNDS = 20
STARTS_MAX = 20
TURNS_MAX = 50
BAND_TASKS = 7
RUNS = (("run", False), ("run", True))
EVERY = (*RUNS, ("summary", False))
GOOD_SIGNS = ("test session starts", "x" * 8, "x" * 120, "===== $(a) [b] .* =")
ORPHAN = "step=screen.sign invariant=rows_without_a_state_are_refused"
DEEP_TEXTS = ("[" * 25_000, '{"a":' * 25_000)
BAD_SIGNS = (
    *(None, True, 7, [], {}, ["test session starts"], "", " " * 9, "x" * 7, "x" * 121),
    *(" test session", "test session ", "test\nsession", "test\tsession", "t\u0435st session"),
)


class DeafServer(FakeServer):
    deaf_to = "/verifier/test-stdout.txt"

    def read(self, path: str) -> str | None:
        if path.endswith(self.deaf_to):
            raise ServerError(f"cannot read {path} in the simulation")
        return super().read(path)


class UnwrittenServer(FakeServer):
    def write(self, path: str, text: str) -> None:
        if path == self.world.places.ledger:
            raise Killed("the digest is written, the ledger is not")
        super().write(path, text)


class DeafToErrorsServer(DeafServer):
    deaf_to = "/verifier/test-stderr.txt"


def signed_world(result: Result, signed: bool, turn: int = 0) -> World:
    world = calm_world(result.seed * SEED_STEP + turn, False)
    world.sign = SIGN if signed else None
    world.write_allowlist()
    return world


def ledger_rows(world: World) -> list[dict]:
    return [json.loads(line) for line in world.files[world.places.ledger].splitlines()]


def check_signs(result: Result) -> None:
    for value in BAD_SIGNS:
        world = signed_world(result, True)
        world.write_allowlist(verifier_start_sign=value)
        refused(result, world, "a_wrong_sign_is_refused", "is not usable", EVERY)
        result.scenarios += 1
    for mark in DISK_SIGNS:
        world = signed_world(result, True)
        world.write_allowlist(verifier_start_sign=f"The {mark.upper()} text")
        refused(result, world, "a_sign_of_a_full_disk_is_refused", f"contains {mark!r}", EVERY)
    good = not any(screen_sign.sign_problem(sign) for sign in GOOD_SIGNS)
    result.require("screen.sign", "a_good_sign_is_accepted", good, GOOD_SIGNS)


def check_changed_sign(result: Result) -> None:
    words = "verifier_start_sign is not the text that this screen started with"
    changes = ((SIGN, SIGN.upper()), (SIGN, "another text"), (SIGN, None), (None, SIGN))
    for before, after in changes:
        for complete in (False, True):
            world = signed_world(result, before is not None)
            run_act(world, FakeServer(world) if complete else DyingServer(world))
            same = json.loads(world.files[world.places.state]).get("verifier_start_sign") == before
            result.require("screen.sign", "the_state_holds_the_sign", same, before)
            world.sign = after
            world.write_allowlist()
            for command in EVERY:
                refused(result, world, "a_changed_sign_is_refused", words, (command,))
            result.scenarios += 1
    world = signed_world(result, False)
    run_act(world, DyingServer(world))
    state = json.loads(world.files[world.places.state]) | {"verifier_start_sign": None}
    world.files[world.places.state] = json.dumps(state)
    refused(result, world, "a_changed_sign_is_refused", words, RUNS)


def summary_of(world: World, server: FakeServer) -> tuple[int, str]:
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        code = screen.act(cast(Server, server), world.places, "summary", False, None)
    return code, printed.getvalue()


def check_plain_summary(result: Result) -> None:
    world = signed_world(result, False)
    run_act(world, FakeServer(world))
    wanted = summary_of(world, FakeServer(world))
    kept = world.files[world.places.state]
    texts = (None, "{", "[]", "null", kept, json.dumps({"base_images": {}}), *DEEP_TEXTS)
    for text in texts:
        world.files.pop(world.places.state, None)
        world.files |= {} if text is None else {world.places.state: text}
        try:
            good = summary_of(world, FakeServer(world)) == wanted and wanted[0] == screen.DONE
        except RecursionError:
            good = False
        result.require("screen.sign", "a_plain_summary_ignores_the_state", good, str(text)[:80])
    server = DeafServer(world)
    server.deaf_to = world.places.state
    good = summary_of(world, server) == wanted
    result.require("screen.sign", "a_plain_summary_ignores_the_state", good, "read error")


def check_lost_state(result: Result) -> None:
    world = signed_world(result, True)
    code, printed = summary_of(world, FakeServer(world))
    good = code == screen.DONE and "runs whose verifier did not start: 0 of 0" in printed
    result.require("screen.sign", "an_empty_first_summary_is_allowed", good, printed)
    world = signed_world(result, False)
    run_act(world, FakeServer(world))
    del world.files[world.places.state]
    world.sign = SIGN
    world.write_allowlist()
    for text in ("{", "[]", *DEEP_TEXTS):
        world.files[world.places.state] = text
        refused(result, world, "an_unreadable_state_is_refused", "is not readable", EVERY)
    del world.files[world.places.state]
    code, printed = summary_of(world, FakeServer(world))
    good = code == screen.SETUP and not printed
    result.require("screen.sign", "rows_without_a_state_are_refused", good, (code, printed[-200:]))
    words = ("the ledger and the state file do not agree", f"no {HOME}/screen/state.json shows")
    for told, commands in zip(words, (RUNS, EVERY[-1:]), strict=True):
        refused(result, world, "rows_without_a_state_are_refused", told, commands)


def check_other_ledger(result: Result) -> None:
    turn = next(
        turn for turn in range(TURNS_MAX) if len(signed_world(result, False, turn).tasks) > 4
    )
    unsigned = signed_world(result, False, turn)
    run_act(unsigned, FakeServer(unsigned))
    other = unsigned.files[unsigned.places.ledger]
    words = "the ledger and the state file do not agree"
    for complete in (False, True):
        world = signed_world(result, True, turn)
        run_act(world, FakeServer(world) if complete else DyingServer(world))
        kept = world.files.get(world.places.ledger, "")
        world.files[world.places.ledger] = "" if complete else other
        refused(result, world, "another_ledger_is_refused", words, EVERY)
        world.files[world.places.ledger] = kept
        good = summary_of(world, FakeServer(world))[0] == screen.DONE
        result.require("screen.sign", "its_own_ledger_is_accepted", good, complete)
        state = json.loads(world.files[world.places.state])
        for change, told in (
            ({"tasks": state["tasks"][::-1]}, "the task list is not the list"),
            ({"jobs": [1]}, "is not readable"),
            ({"jobs": None}, "is not readable"),
            ({"version": 2}, "is not readable"),
        ):
            world.files[world.places.state] = json.dumps(state | change)
            refused(result, world, "a_wrong_state_is_refused", told, EVERY)
        result.scenarios += 1


def wide_world(result: Result, signed: bool, in_band: int) -> World:
    sizes = (len(signed_world(result, False, turn).tasks) for turn in range(TURNS_MAX))
    turn = next(turn for turn, size in enumerate(sizes) if size > 8 and size % 4 == 0)
    world = signed_world(result, signed, turn)
    world.rates = {task: 0.5 * (index < in_band) for index, task in enumerate(world.tasks)}
    world.lengths = dict.fromkeys(world.tasks, 12)
    return world


def ledger_of(world: World) -> str:
    code, _ = run_act(world, FakeServer(world))
    assert code == screen.DONE
    return world.files[world.places.ledger]


def first_job(ledger: str) -> str:
    return "".join(f"{line}\n" for line in ledger.splitlines() if '"screen-w01-a1"' in line)


def check_digests(result: Result) -> None:
    foreign, short = wide_world(result, False, BAND_TASKS), wide_world(result, False, 0)
    short.tasks = short.tasks[:2]
    short.write_allowlist()
    whole = ledger_of(foreign)
    first, part = first_job(whole), first_job(ledger_of(short))
    words, invariant = "the ledger and the state file do not agree: ", "each_job_has_its_own_rows"
    for kind, text in ((FakeServer, whole), (EndingServer, first), (EndingServer, part)):
        world = wide_world(result, True, 0)
        run_act(world, kind(world))
        kept = world.files[world.places.ledger]
        names = [{json.loads(line)["job"] for line in lines.splitlines()} for lines in (kept, text)]
        good = names[0] == names[1] and kept != text
        result.require("screen.sign", "the_job_names_are_equal", good, names)
        world.files[world.places.ledger] = text
        refused(result, world, invariant, words, EVERY)
        world.files[world.places.ledger] = kept
        good = ledger_of(world).startswith(kept)
        result.require("screen.sign", "its_own_ledger_is_accepted", good, kind.__name__)
        result.scenarios += 1
    for text in (first, part):
        world = wide_world(result, True, 0)
        run_act(world, DyingServer(world))
        world.files[world.places.ledger] = text
        refused(result, world, invariant, "has no ledger_sha256", EVERY)


def check_old_signed_state(result: Result) -> None:
    for kind in (FakeServer, EndingServer, DyingServer):
        world = wide_world(result, True, 0)
        run_act(world, kind(world))
        state = json.loads(world.files[world.places.state])
        for job in [*state["jobs"], *([state["current"]] if state["current"] else [])]:
            job.pop("ledger_sha256", None)
            job.pop("pending_rows", None)
        world.files[world.places.state] = json.dumps(state)
        if kind is DyingServer:
            good = len(ledger_of(world)) > 0 and summary_of(world, FakeServer(world))[0] == 0
            result.require("screen.sign", "a_signed_state_without_rows_goes_on", good)
        else:
            words = "an older version of this tool wrote them"
            refused(result, world, "an_old_signed_state_is_refused", words, EVERY)


def check_digest_stops(result: Result) -> None:
    calm = ledger_of(wide_world(result, True, 0))
    for kind in (EndingServer, UnwrittenServer):
        world = wide_world(result, True, 0)
        run_act(world, kind(world))
        state = json.loads(world.files[world.places.state])
        good = len(state["current"]["ledger_sha256"]) == 64 and not state["jobs"]
        good = good and (world.places.ledger in world.files) == (kind is EndingServer)
        good = good and summary_of(world, FakeServer(world))[0] == screen.DONE
        good = (
            good and len(ledger_of(world)) > 0 and len(calm.splitlines()) == len(ledger_rows(world))
        )
        jobs = json.loads(world.files[world.places.state])["jobs"]
        good = good and all(len(job["ledger_sha256"]) == 64 for job in jobs)
        result.require("screen.sign", "a_stop_near_the_ledger_goes_on", good, kind.__name__)


def check_broken_current(result: Result) -> None:
    world = signed_world(result, True)
    run_act(world, DyingServer(world))
    text = world.files[world.places.state]
    state = json.loads(text)
    job, task = state["current"], world.tasks[0]
    wrong = [{"name": []}, {}, 42, [], "x", True, {"name": job["name"]}]
    wrong += [{key: value for key, value in job.items() if key != left} for left in job]
    values = {
        "name": (None, 1, []),
        **dict.fromkeys(("wave", "attempt", "samples"), (None, 0, True, "1", 1.5, [])),
        "tasks": (None, [], task, [1], [[]], ["another"], [task, task]),
        "started": (None, 5, "soon", []),
        "timed_out": (None, 0, "no"),
        "disk_min_mb": (True, "9", 1.5, []),
    }
    wrong += [job | {key: value} for key, found in values.items() for value in found]
    for current in wrong:
        world.files[world.places.state] = json.dumps(state | {"current": current})
        refused(result, world, "a_broken_current_job_is_refused", "is not readable", EVERY)
    world.files[world.places.state] = json.dumps(state | {"jobs": [job]})
    refused(result, world, "a_broken_current_job_is_refused", "is not readable", EVERY)
    result.scenarios += len(wrong)
    world.files[world.places.state] = text
    row = json.loads(ledger_of(wide_world(result, True, 0)).splitlines()[0]) | {"task": task}
    for name in ([], {}, None, 1):
        world.files[world.places.ledger] = json.dumps(row | {"job": name}) + "\n"
        words = "has a line that this tool did not write"
        refused(result, world, "a_broken_job_name_is_refused", words, EVERY)


def check_deep_state(result: Result) -> None:
    for text in DEEP_TEXTS:
        world = signed_world(result, False)
        world.files[world.places.state] = text
        refused(result, world, "a_deep_state_is_refused", "is not readable", RUNS)


def check_unsaved_end(result: Result) -> None:
    world = signed_world(result, True)
    run_act(world, EndingServer(world))
    state, rows = json.loads(world.files[world.places.state]), ledger_rows(world)
    good = state["current"]["name"] == rows[0]["job"] and not state["jobs"]
    code, printed = summary_of(world, FakeServer(world))
    good = good and code == screen.DONE and f"did not start: 0 of {len(rows)}" in printed
    result.require("screen.sign", "a_ledger_before_its_state_is_accepted", good, printed)


def check_literal_signs(result: Result) -> None:
    for sign in SIGNS:
        world = signed_world(result, True)
        world.sign, world.silent_share = sign, 0.5
        world.write_allowlist()
        try:
            code, told = run_act(world, FakeServer(world))
            reasons = {row["unmeasured_reason"] for row in ledger_rows(world)}
            good = code == screen.DONE and {None, "verifier_not_started"} <= reasons
        except AssertionError as error:
            good, told = False, str(error)
        result.require("screen.sign", "the_configured_sign_counts", good, f"{sign}: {told[-200:]}")


def check_same_sign(result: Result) -> None:
    for signed in (False, True):
        world = signed_world(result, signed)
        run_act(world, DyingServer(world))
        code, told = run_act(world, FakeServer(world))
        good = code == screen.DONE and all(
            row["graded"] or row["unmeasured_reason"] == "missing" for row in ledger_rows(world)
        )
        result.require("screen.sign", "the_same_sign_goes_on", good, told[-200:])


def check_silent_waves(result: Result) -> None:
    world, seen, codes, told = signed_world(result, True), [], [], ""
    world.silent_share = 1.0
    for _ in range(STARTS_MAX):
        code, told = run_act(world, FakeServer(world))
        labels = [label for label, _ in recount(world, world.files[world.places.ledger]).values()]
        seen.append(set(labels))
        codes.append(code)
        if code != screen.NO_GRADE:
            break
    rows = ledger_rows(world)
    waves = -(-len(world.tasks) // 4)
    good = codes == [screen.NO_GRADE] * waves + [screen.DONE] and seen[-1] == {"unmeasured"}
    good = good and all(labels <= {"retry", "unmeasured", "not run"} for labels in seen)
    good = good and all("retry" in labels for labels in seen[:-1])
    result.require("screen.sign", "a_silent_wave_is_never_out", good, (codes, seen))
    ended = [row for row in rows if row["trial"]]
    good = all(row["unmeasured_reason"] in ("verifier_not_started", "missing") for row in ended)
    good = good and {row["reward"] for row in ended} >= {0.0, 1.0}
    good = good and all(line.split()[1:3] == ["0", "0"] for line in task_lines(world, told))
    result.require("screen.sign", "a_silent_run_is_never_graded", good, told[-300:])
    order, kept = read_screen(world.files[world.places.allowlist], world.files[world.places.ledger])
    good = list(order) == world.tasks and kept == rows
    result.require("screen.sign", "the_driver_reads_the_ledger", good, len(kept))
    check_summary(result, world, rows)


def task_lines(world: World, told: str) -> list[str]:
    lines = [
        line for line in told.splitlines() if line.split()[:1] and line.split()[0] in world.tasks
    ]
    assert len(lines) == len(world.tasks)
    return lines


def check_summary(result: Result, world: World, rows: list[dict]) -> None:
    code, printed = summary_of(world, FakeServer(world))
    silent = sum(row["unmeasured_reason"] == "verifier_not_started" for row in rows)
    line = f"runs whose verifier did not start: {silent} of {len(rows)}"
    good = code == screen.DONE and silent > 0 and line in printed.splitlines()
    result.require("screen.sign", "the_summary_shows_the_silent_runs", good, printed)


def check_unreadable(result: Result) -> None:
    world = signed_world(result, True)
    world.silent_share = 1.0
    code, told = run_act(world, DeafServer(world))
    rows = [row for row in ledger_rows(world) if row["unmeasured_reason"] != "missing"]
    good = code == screen.NO_GRADE and len(rows) > 0 and "counts as absent" in told
    good = good and all(row["unmeasured_reason"] == "verifier_not_started" for row in rows)
    result.require("screen.sign", "an_unreadable_output_has_no_sign", good, told[-200:])
    for signed, kind in ((False, DeafServer), (True, DeafToErrorsServer)):
        world = signed_world(result, signed)
        code, told = run_act(world, kind(world))
        good = code == screen.SERVER and world.places.ledger not in world.files
        result.require("screen.sign", "another_read_error_stops_as_before", good, told[-200:])


def sign_world(result: Result) -> None:
    check_signs(result)
    check_changed_sign(result)
    check_plain_summary(result)
    check_lost_state(result)
    check_other_ledger(result)
    check_digests(result)
    check_old_signed_state(result)
    check_digest_stops(result)
    check_broken_current(result)
    check_deep_state(result)
    check_unsaved_end(result)
    check_literal_signs(result)
    check_same_sign(result)
    check_silent_waves(result)
    check_unreadable(result)


def rounds(result: Result, signed: bool) -> None:
    for turn in range(SIGN_ROUNDS):
        try:
            world = play(result.seed * SEED_STEP + turn, None, signed)
        except Exception as error:
            text = f"{type(error).__name__}: {error}"
            result.require("screen.sign", "each_run_has_its_true_reason", False, text)
            return
        result.faults.update({"verifier silent": world.truth.counts["verifier no sign"]})
        result.faults.update(
            {"verifier silent without file": world.truth.counts["verifier no file"]}
        )


def signed_rounds(result: Result) -> None:
    rounds(result, True)


def unsigned_rounds(result: Result) -> None:
    rounds(result, False)


def counts_a_pass(result: object, disk: bool, started: bool) -> str | None:
    passed = dig(result, "verifier_result", "rewards", "reward") == 1
    return reason_of(result, disk) or (None if started or passed else "verifier_not_started")


def sign_before_disk(result: object, disk: bool, started: bool) -> str | None:
    if disk and not started:
        return "verifier_not_started"
    return reason_of(result, disk) or (None if started else "verifier_not_started")


def always_checks(output: str | None, sign: str | None) -> bool:
    return output is not None and SIGN.lower() in output.lower()


def looks_for_the_default(output: str | None, sign: str | None) -> bool:
    return sign is None or (output is not None and SIGN.lower() in output.lower())


def grades_no_file(output: str | None, sign: str | None) -> bool:
    return output is None or sign is None or sign.lower() in output.lower()


def minds_the_case(output: str | None, sign: str | None) -> bool:
    return sign is None or (output is not None and sign in output)


def ignores_a_removal(server: Server, places: Places, listing: screen_listing.Listing) -> object:
    plain = listing.named is None and listing.sign is None
    return None if plain else screen_listing.parse(server.read(places.state))


def check_sign_bugs(result: Result) -> None:
    grade, reason = "wrong graded value", "wrong reason for a run with fault 'disk"
    changed = "a_changed_sign_is_refused"
    bugs = (
        (screen_rows, "has_sign", lambda *_: True, signed_rounds, grade),
        (screen_rows, "has_sign", always_checks, unsigned_rounds, grade),
        (screen_rows, "has_sign", looks_for_the_default, check_literal_signs, "configured_sign"),
        (screen_listing, "saved_state", ignores_a_removal, check_changed_sign, changed),
        (screen_listing, "orphan_problem", lambda *_: "", check_lost_state, ORPHAN),
        (screen_listing, "check_state", lambda *_: None, check_other_ledger, "another_ledger"),
        (screen_listing, "digest_problem", lambda *_: "", check_digests, "each_job_has_its_own"),
        (screen_listing, "is_current", lambda *_: True, check_broken_current, "a_broken_current"),
        (screen, "parse_safely", parse, check_deep_state, "a_deep_state_is_refused"),
        (screen_listing, "parse_safely", parse, check_plain_summary, "a_plain_summary"),
        (screen_sign, "DISK_SIGNS", (), check_signs, "a_sign_of_a_full_disk_is_refused"),
        (screen_rows, "has_sign", grades_no_file, signed_rounds, grade),
        (screen_rows, "has_sign", minds_the_case, signed_rounds, grade),
        (screen_rows, "screen_reason", counts_a_pass, signed_rounds, grade),
        (screen_rows, "screen_reason", sign_before_disk, signed_rounds, reason),
        (screen_listing, "changed_sign_problem", lambda *_: "", check_changed_sign, changed),
        (screen_listing, "sign_problem", lambda _: "", check_signs, "a_wrong_sign_is_refused"),
    )
    for target, name, bug, check, wanted in bugs:
        scratch = Result(result.seed)
        with patched((target, name, bug)):
            check(scratch)
        caught = [violation.format() for violation in scratch.violations]
        good = any(wanted in text for text in caught)
        result.require("screen.sign", "a_planted_bug_is_caught", good, f"{wanted}: {caught[:2]}")


def measure_sign(result: Result) -> None:
    signed_rounds(result)
    unsigned_rounds(result)
    good = min(result.faults["verifier silent"], result.faults["verifier silent without file"]) > 0
    result.require("screen.sign", "each_silent_verifier_is_injected", good, result.faults)
    check_sign_bugs(result)
