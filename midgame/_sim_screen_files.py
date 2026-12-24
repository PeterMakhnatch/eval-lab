import contextlib
import io
import json
import tempfile
from pathlib import Path

from midgame import driver, supervisor_verdict
from midgame._sim_fakes import Result, patched
from midgame._sim_screen import FakeServer
from midgame._sim_screen_ids import run_act
from midgame._sim_screen_sign import BAND_TASKS, wide_world
from midgame._sim_screen_world import World
from midgame.desk import Desk
from midgame.runs import in_band, read_screen
from midgame.screen_files import read_screen_files

DIFFER = "the ledger and the state file do not agree"
Files = dict[str, str | None]


def files_of(world: World) -> Files:
    places = world.places
    named = {"allowlist": places.allowlist, "ledger": places.ledger, "state": places.state}
    return {name: world.files[path] for name, path in named.items()}


def put(home: Path, files: Files) -> Path:
    folder = home / "screen"
    folder.mkdir(parents=True, exist_ok=True)
    places = {"allowlist": "allowlist.json", "ledger": "ledger.jsonl", "state": "state.json"}
    for name, place in places.items():
        text = files[name]
        (folder / place).unlink(missing_ok=True)
        if text is not None:
            (folder / place).write_text(text)
    return folder


def chosen_tasks(folder: Path, told: io.StringIO | None = None) -> tuple[list[str], str]:
    try:
        with contextlib.redirect_stderr(told or io.StringIO()):
            chosen = driver.choose_tasks(Desk(folder.parent, folder), folder / "ledger.jsonl", ())
    except (OSError, ValueError) as error:
        return [], f"{type(error).__name__}: {error}"
    return chosen["in_band"], ""


def counted_band(rows: list[dict]) -> int:
    count = 0
    for task in {row["task"] for row in rows}:
        mine = [row for row in rows if row["task"] == task and row["graded"]]
        passed = [row["reward"] for row in mine].count(1.0)
        count += len(mine) == 8 and 2 <= passed <= 6 and sum(r["commands"] > 5 for r in mine) > 3
    return count


def verdict(folder: Path) -> tuple[int, str]:
    home, told = folder.parent, io.StringIO()
    data = home / "supervisor-test"
    data.mkdir(exist_ok=True)
    (data / "tasks.json").write_text(json.dumps({"tasks": [], "design_tasks": 5}))
    words = [str(data), "--allowlist", str(folder / "allowlist.json")]
    words += ["--ledger", str(folder / "ledger.jsonl")]
    words += ["--supervisors", str(home), "--states", str(home)]
    with contextlib.redirect_stderr(told), contextlib.redirect_stdout(told):
        code = supervisor_verdict.main(words)
    return code, told.getvalue()


def says_band(folder: Path, count: int) -> bool:
    code, told = verdict(folder)
    return code == 0 and f": {count} tasks in band (limit 5), the screen ended\n" in told


def check_files(result: Result, home: Path) -> None:
    signed, plain = (wide_world(result, sign, BAND_TASKS * (not sign)) for sign in (True, False))
    for world in (signed, plain):
        run_act(world, FakeServer(world))
    own, foreign = files_of(signed), files_of(plain)
    text, ledger = own["ledger"], foreign["ledger"]
    assert text and ledger and own["allowlist"] and foreign["allowlist"]
    changed = text.replace('"reward": 0.0', '"reward": 1.0', 1)
    cases = (
        ({"ledger": ledger}, DIFFER),
        ({"ledger": ledger, "state": foreign["state"]}, "verifier_start_sign is not the text"),
        ({"ledger": changed}, DIFFER),
        ({"state": None}, DIFFER),
        ({"state": "{"}, "is not readable"),
        ({"ledger": text + "[" * 25_000}, "has a line that this tool did not write"),
        ({"ledger": None}, "screen/ledger.jsonl does not exist"),
    )
    folder = put(home, own)
    none = counted_band([json.loads(line) for line in text.splitlines()])
    good = chosen_tasks(folder) == ([], "") and none == 0 and says_band(folder, none)
    result.require("screen.files", "the_own_ledger_is_read", good, verdict(folder))
    for change, words in cases:
        folder = put(home, own | change)
        band, told = chosen_tasks(folder)
        case = (words, band, told[:300])
        result.require("screen.files", "the_driver_refuses", words in told and not band, case)
        code, told = verdict(folder)
        good = code == 1 and words in told
        result.require("screen.files", "the_verdict_refuses", good, (words, code, told[:300]))
        result.scenarios += 1
    rows = [json.loads(line) for line in ledger.splitlines()]
    wanted = in_band(tuple(plain.tasks), rows)
    good = read_screen(foreign["allowlist"], ledger) == (tuple(plain.tasks), rows)
    result.require(
        "screen.files", "a_band_exists", good and len(wanted) == counted_band(rows) > 0, wanted
    )
    for state in (foreign["state"], own["state"], None, "{", "[" * 25_000):
        folder = put(home, foreign | {"state": state})
        good = chosen_tasks(folder) == (wanted, "") and says_band(folder, len(wanted))
        case = (str(state)[:80], len(wanted), verdict(folder))
        result.require("screen.files", "a_plain_screen_is_read_as_before", good, case)
        result.scenarios += 1


def check_signs(result: Result, home: Path) -> None:
    for signed in (True, False):
        world = wide_world(result, signed, 0)
        run_act(world, FakeServer(world))
        for place, batch in enumerate((None, world.sign, "Another session starts")):
            listing = json.loads(world.files[world.places.allowlist])
            listing |= {} if batch is None else {"batch_start_sign": batch}
            files = files_of(world) | {"allowlist": json.dumps(listing)}
            folder, told = put(home / f"{signed}-{place}", files), io.StringIO()
            band, problem = chosen_tasks(folder, told)
            lines = [line for line in told.getvalue().splitlines() if line.startswith("NOTE: ")]
            names = [json.dumps(sign) if sign else "none" for sign in (world.sign, batch)]
            wanted = [
                f"NOTE: verifier_start_sign of the screen is {names[0]},"
                f" batch_start_sign of the test is {names[1]}"
            ]
            good = lines == (wanted if world.sign != batch else []) and (band, problem) == ([], "")
            result.require("screen.files", "2_signs_are_told", good, (names, lines, problem))
            result.scenarios += 1


def files_world(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        check_files(result, Path(raw).resolve() / "files")
        check_signs(result, Path(raw).resolve())


def refuses_all(allowlist: Path, _ledger: Path) -> tuple[tuple[str, ...], list[dict]]:
    raise ValueError(f"another refusal of {allowlist}")


def misses_a_folder(_allowlist: Path, ledger: Path) -> tuple[tuple[str, ...], list[dict]]:
    raise FileNotFoundError(f"{ledger.parent.parent} has no data folder")


def finds_no_band(allowlist: Path, ledger: Path) -> tuple[tuple[str, ...], list[dict]]:
    order, rows = read_screen_files(allowlist, ledger)
    return order, [row | {"reward": 0.0} for row in rows]


def reads_no_state(allowlist: Path, ledger: Path) -> tuple[tuple[str, ...], list[dict]]:
    return read_screen(allowlist.read_text(), ledger.read_text())


def measure_files(result: Result) -> None:
    own, plain = "the_own_ledger_is_read", "a_plain_screen_is_read_as_before"
    scratch = Result(result.seed)
    with patched((driver, "signs_line", lambda *_: "")):
        files_world(scratch)
    seen = {violation.invariant for violation in scratch.violations}
    result.require("screen.files", "a_planted_bug_is_caught", "2_signs_are_told" in seen, seen)
    for target, bug, wanted in (
        (driver, reads_no_state, {"the_driver_refuses"}),
        (supervisor_verdict, reads_no_state, {"the_verdict_refuses"}),
        (supervisor_verdict, refuses_all, {own, plain, "the_verdict_refuses"}),
        (supervisor_verdict, misses_a_folder, {own, plain, "the_verdict_refuses"}),
        (supervisor_verdict, finds_no_band, {plain}),
        (driver, finds_no_band, {plain}),
    ):
        scratch = Result(result.seed)
        with patched((target, "read_screen_files", bug)), contextlib.suppress(RecursionError):
            files_world(scratch)
        seen = {violation.invariant for violation in scratch.violations}
        result.require("screen.files", "a_planted_bug_is_caught", wanted <= seen, (wanted, seen))
