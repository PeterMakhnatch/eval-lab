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


def chosen_tasks(folder: Path) -> tuple[list[str], str]:
    try:
        chosen = driver.choose_tasks(Desk(folder.parent, folder), folder / "ledger.jsonl", ())
    except (OSError, ValueError) as error:
        return [], f"{type(error).__name__}: {error}"
    return chosen["in_band"], ""


def verdict_text(folder: Path) -> str:
    home, told = folder.parent, io.StringIO()
    words = [str(home / "no-data"), "--allowlist", str(folder / "allowlist.json")]
    words += ["--ledger", str(folder / "ledger.jsonl")]
    words += ["--supervisors", str(home), "--states", str(home)]
    with contextlib.redirect_stderr(told), contextlib.redirect_stdout(told):
        code = supervisor_verdict.main(words)
    assert code == 1
    return told.getvalue()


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
        ({"ledger": None}, "FileNotFoundError"),
    )
    folder = put(home, own)
    good = chosen_tasks(folder) == ([], "") and "ValueError" not in verdict_text(folder)
    result.require("screen.files", "the_own_ledger_is_read", good, verdict_text(folder))
    for change, words in cases:
        folder = put(home, own | change)
        band, told = chosen_tasks(folder)
        case = (words, band, told[:300])
        result.require("screen.files", "the_driver_refuses", words in told and not band, case)
        told = verdict_text(folder)
        result.require("screen.files", "the_verdict_refuses", words in told, (words, told[:300]))
        result.scenarios += 1
    rows = [json.loads(line) for line in ledger.splitlines()]
    wanted = in_band(tuple(plain.tasks), rows)
    good = read_screen(foreign["allowlist"], ledger) == (tuple(plain.tasks), rows)
    result.require("screen.files", "a_band_exists", good and len(wanted) > 0, wanted)
    for state in (foreign["state"], own["state"], None, "{", "[" * 25_000):
        folder = put(home, foreign | {"state": state})
        good = chosen_tasks(folder) == (wanted, "") and DIFFER not in verdict_text(folder)
        result.require("screen.files", "a_plain_screen_is_read_as_before", good, str(state)[:80])
        result.scenarios += 1


def files_world(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        check_files(result, Path(raw).resolve())


def reads_no_state(allowlist: Path, ledger: Path) -> tuple[tuple[str, ...], list[dict]]:
    return read_screen(allowlist.read_text(), ledger.read_text())


def measure_files(result: Result) -> None:
    for target, wanted in (
        (driver, "the_driver_refuses"),
        (supervisor_verdict, "the_verdict_refuses"),
    ):
        scratch = Result(result.seed)
        bug = patched((target, "read_screen_files", reads_no_state))
        with bug, contextlib.suppress(RecursionError):
            files_world(scratch)
        seen = {violation.invariant for violation in scratch.violations}
        result.require("screen.files", "a_planted_bug_is_caught", wanted in seen, seen)
