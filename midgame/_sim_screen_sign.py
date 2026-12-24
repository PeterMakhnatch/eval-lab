import contextlib
import io
import json
from typing import cast

from midgame import screen, screen_rows, screen_sign
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import SEED_STEP, FakeServer, play
from midgame._sim_screen_ids import DyingServer, calm_world, run_act
from midgame._sim_screen_images import refused
from midgame._sim_screen_world import SIGN, World, recount
from midgame.runs import dig, read_screen, reason_of
from midgame.screen_server import Server, ServerError

SIGN_ROUNDS = 5
STARTS_MAX = 20
RUNS = (("run", False), ("run", True))
EVERY = (*RUNS, ("summary", False))
GOOD_SIGNS = ("test session starts", "x" * 8, "x" * 120, "===== $(a) [b] .* =")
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


class DeafToErrorsServer(DeafServer):
    deaf_to = "/verifier/test-stderr.txt"


def signed_world(result: Result, signed: bool) -> World:
    world = calm_world(result.seed * SEED_STEP, False)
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
            commands = RUNS if after is None else EVERY
            refused(result, world, "a_changed_sign_is_refused", words, commands)
            result.scenarios += 1
    world = signed_world(result, False)
    run_act(world, DyingServer(world))
    state = json.loads(world.files[world.places.state]) | {"verifier_start_sign": None}
    world.files[world.places.state] = json.dumps(state)
    refused(result, world, "a_changed_sign_is_refused", words, RUNS)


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
    server, printed = FakeServer(world), io.StringIO()
    with contextlib.redirect_stdout(printed):
        code = screen.act(cast(Server, server), world.places, "summary", False, None)
    silent = sum(row["unmeasured_reason"] == "verifier_not_started" for row in rows)
    line = f"runs whose verifier did not start: {silent} of {len(rows)}"
    good = code == screen.DONE and silent > 0 and line in printed.getvalue().splitlines()
    result.require("screen.sign", "the_summary_shows_the_silent_runs", good, printed.getvalue())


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


def grades_no_file(output: str | None, sign: str | None) -> bool:
    return output is None or sign is None or sign.lower() in output.lower()


def minds_the_case(output: str | None, sign: str | None) -> bool:
    return sign is None or (output is not None and sign in output)


def check_sign_bugs(result: Result) -> None:
    grade, reason = "wrong graded value", "wrong reason for a run with fault 'disk"
    changed = "a_changed_sign_is_refused"
    bugs = (
        (screen_rows, "has_sign", lambda *_: True, signed_rounds, grade),
        (screen_rows, "has_sign", always_checks, unsigned_rounds, grade),
        (screen_rows, "has_sign", grades_no_file, signed_rounds, grade),
        (screen_rows, "has_sign", minds_the_case, signed_rounds, grade),
        (screen_rows, "screen_reason", counts_a_pass, signed_rounds, grade),
        (screen_rows, "screen_reason", sign_before_disk, signed_rounds, reason),
        (screen, "changed_sign_problem", lambda *_: "", check_changed_sign, changed),
        (screen, "sign_problem", lambda _: "", check_signs, "a_wrong_sign_is_refused"),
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
