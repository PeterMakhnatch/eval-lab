import contextlib
import io
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from random import Random

from midgame._sim_fakes import Result
from mixswarm import nd_table
from mixswarm._sim_nd_truth import NOTES, PLUGINS, Book, Edit, UnitTruth, add_unit
from mixswarm.nd_rules import Stop

STOPS_A_SEED = 4
Change = Callable[[Book, UnitTruth], None]


def in_job(step: str, edit: Edit) -> Change:
    return lambda book, unit: book.change(unit.jobs[step], edit)


def option(step: str, **values: object) -> Change:
    return in_job(step, lambda record, verdict: record["options"].update(values))


def in_state(**values: object) -> Change:
    return lambda book, unit: book.save(unit.folder, unit, unit.state | values)


def without(*keys: str) -> Change:
    def change(book: Book, unit: UnitTruth) -> None:
        kept = {key: value for key, value in unit.state.items() if key not in keys}
        book.save(unit.folder, unit, kept)

    return change


def in_folder(folder: str) -> Change:
    def change(book: Book, unit: UnitTruth) -> None:
        (book.state / unit.folder / f"{unit.name}.json").unlink()
        book.save(folder, unit, unit.state)

    return change


def other_patch(step: str) -> Change:
    def edit(record: dict, verdict: dict) -> None:
        record["options"]["start_patch"]["sha256"] = "c" * 64

    return in_job(step, edit)


def number_of_patch(step: str, number: int) -> Change:
    name = f"swarm-complete-a0-{number}.patch"
    return in_job(step, lambda record, _: record["options"]["start_patch"].update(name=name))


def first_moment(**values: object) -> Change:
    return in_job("base", lambda record, _: record["seats"][0]["completes"][0].update(values))


def exchange(book: Book, unit: UnitTruth) -> None:
    swapped = {"fresh": unit.state["swap"], "swap": unit.state["fresh"]}
    book.save("nd", unit, unit.state | swapped)


def named_twice(book: Book, unit: UnitTruth) -> None:
    path = book.state / "nd" / f"{unit.name}.json"
    path.with_name(f"{unit.letter}-{unit.task}-0{unit.run}.json").write_text(path.read_text())


def other_task(book: Book, unit: UnitTruth) -> None:
    old = unit.state["fresh"]
    new = old.replace(f"-{unit.task}-", "-pint-")
    (book.runs / old).rename(book.runs / new)
    book.save("nd", unit, unit.state | {"fresh": new})


def fresh3_alone(book: Book, unit: UnitTruth) -> None:
    job = book.name(unit.letter, unit)
    book.save("nd-depth", unit, {"plugin": PLUGINS[unit.design], "fresh3": job})


def repeat_of_other_patch(book: Book, unit: UnitTruth) -> None:
    source, name = book.runs / unit.state["fresh"], unit.state["fresh"].replace("0101T", "0102T")
    (book.runs / name).mkdir()
    for path in source.iterdir():
        (book.runs / name / path.name).write_text(path.read_text())
    copied = (book.runs / name / "swarm-record.json").read_text()
    sha = unit.jobs["base"].patch_sha(1)
    (book.runs / name / "swarm-record.json").write_text(copied.replace(sha, "d" * 64))
    book.save("nd-repeat", unit, {"plugin": PLUGINS[unit.design], "fresh_b": name})


def fewer_bugs(record: dict, verdict: dict) -> None:
    last = verdict["subtasks"].pop()
    verdict["n_subtasks"] -= 1
    verdict["n_resolved"] -= last["resolved"]


STOPS: dict[str, tuple[int, Change, str]] = {
    "base without nudge_told": (3, option("base", nudge_told=0), "has nudge_told"),
    "told base in design 2": (1, option("base", nudge_told=2), "expected 0 in design 2"),
    "other nudge": (1, option("base", nudge=1), "has nudge"),
    "nudge of design 5": (5, option("base", nudge=2), "has nudge 2, expected 1"),
    "text of a nudge": (5, first_moment(nudged=True, nudge_text="neutral"), "a nudge has text"),
    "freshtold is not told": (3, option("freshtold", earlier=None), "has earlier"),
    "fresh is told": (3, option("fresh", earlier="told"), "has earlier"),
    "swap is told": (3, option("swap", earlier="told"), "has earlier"),
    "no snapshots": (1, option("base", snapshots=False), "has snapshots"),
    "tags stay": (3, option("swap", strip_tags=False), "has strip_tags"),
    "base has a start patch": (1, option("base", start_patch={}), "has a start patch"),
    "other patch of fresh": (1, other_patch("fresh"), "start patches of"),
    "other patch of swap": (3, other_patch("swap"), "start patches of"),
    "other patch of freshtold": (3, other_patch("freshtold"), "start patches of"),
    "other patch of grade": (3, other_patch("grade"), "start patches of"),
    "other patch of a repeat": (3, repeat_of_other_patch, "do not start from the same patch"),
    "fresh3 without fresh2": (1, fresh3_alone, "fresh3 but no fresh2"),
    "models exchanged": (1, exchange, "has model"),
    "task of a job": (1, other_task, "has task pint"),
    "a job named 2 times": (1, named_twice, "named 2 times"),
    "order of the bugs": (
        1,
        in_job("swap", lambda _, verdict: verdict["subtasks"].reverse()),
        "not in the same order",
    ),
    "total of the bugs": (1, in_job("swap", fewer_bugs), "bugs, click has 13"),
    "note against the completes": (1, in_state(note=NOTES["no complete"]), "does not fit"),
    "no plugin key": (3, without("plugin"), "has no plugin key"),
    "plugin of design 2": (1, in_state(plugin=PLUGINS[3]), "ran on plugin v10"),
    "plugin of design 3": (3, in_state(plugin="v9 8583029e7000"), "ran on plugin v9"),
    "form of the plugin key": (3, in_state(plugin="v10"), "wrong form"),
    "run number of design 3": (1, in_state(design=3, plugin=PLUGINS[3]), "run number below 3"),
    "run number of design 5": (3, in_state(design=5), "not 5 or 6"),
    "an unknown key": (1, in_state(freshest="x"), "unknown keys"),
    "nudge of design 6": (7, option("base", nudge=1), "has nudge 1, expected 5"),
    "design 6 in the other folder": (7, in_folder("nd"), "not of this folder"),
    "design 5 in the push folder": (5, in_folder("nd-push"), "not of this folder"),
    "plugin of design 6": (7, in_state(plugin="v9 8583029e7000"), "ran on plugin v9"),
    "a later patch without a complete": (
        8,
        in_state(patch5="/made/up", grade5="none: x"),
        "patch5",
    ),
    "patch number of a grade": (7, number_of_patch("grade", 2), "expected patch 1"),
    "patch path of another job": (
        8,
        in_state(patch="/x/swarm-complete-a0-1.patch"),
        "is not patch",
    ),
}
Input = Callable[[Book, UnitTruth], None]


def no_state(book: Book, unit: UnitTruth) -> None:
    shutil.rmtree(book.state)


def no_unit_file(book: Book, unit: UnitTruth) -> None:
    for place in book.state.glob("*/*.json"):
        place.unlink()


def no_runs(book: Book, unit: UnitTruth) -> None:
    shutil.rmtree(book.runs)


def no_named_job(book: Book, unit: UnitTruth) -> None:
    for place in book.runs.glob("*/swarm-record.json"):
        place.unlink()


def one_named_job(book: Book, unit: UnitTruth) -> None:
    for job in sorted(unit.jobs.values(), key=lambda job: job.name)[1:]:
        shutil.rmtree(book.runs / job.name)


INPUTS: dict[str, tuple[Input, str]] = {
    "no state folder": (no_state, "no state folder"),
    "no unit file": (no_unit_file, "0 unit files"),
    "no runs folder": (no_runs, "no runs folder"),
    "no named job": (no_named_job, "jobs that the state files name"),
    "1 named job": (one_named_job, ""),
}
STOP_COVERS = (
    *(f"table stop: {name}" for name in STOPS),
    *(f"table input: {name}" for name in INPUTS),
)


def stop_text(book: Book) -> str:
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            nd_table.table_of(book.state, book.runs)
    except Stop as reason:
        return str(reason)
    return ""


def one_stop(result: Result, rng: Random, folder: Path, name: str) -> None:
    run, change, text = STOPS[name]
    book = Book(rng, folder / "state", folder / "runs")
    (book.state / "nd").mkdir(parents=True)
    book.runs.mkdir()
    unit = add_unit(book, rng.choice("SO"), "click", run, "whole")
    good = stop_text(book) == ""
    result.require("table", "a_sound_unit_is_no_hard_stop", good, name)
    change(book, unit)
    found = stop_text(book)
    result.require("table", "an_unsound_unit_is_a_hard_stop", text in found, (name, found))
    result.faults[f"table stop: {name}"] += 1


def run_main(book: Book, out: Path, *more: str) -> tuple[int, list[str]]:
    words = ["--state", str(book.state), "--runs", str(book.runs), "--out", str(out), *more]
    warned = io.StringIO()
    with contextlib.redirect_stderr(warned):
        code = nd_table.main(words)
    return code, warned.getvalue().splitlines()


def one_input(result: Result, rng: Random, folder: Path, name: str) -> None:
    change, text = INPUTS[name]
    book = Book(rng, folder / "state", folder / "runs")
    book.runs.mkdir()
    unit = add_unit(book, rng.choice("SO"), "click", rng.choice((1, 3, 7)), "whole")
    out = folder / "table.json"
    change(book, unit)
    code, lines = run_main(book, out)
    good = (code, out.exists()) == ((2, False) if text else (0, True))
    good = good and (not text or (len(lines) == 1 and text in lines[0]))
    result.require("table", "an_absent_input_is_a_hard_stop", good, (name, code, lines))
    code, lines = run_main(book, out, "--allow-empty")
    good = code == 0 and out.exists()
    result.require("table", "an_absent_input_can_be_allowed", good, (name, code, lines))
    result.faults[f"table input: {name}"] += 1


def stops_world(result: Result) -> None:
    rng = Random(f"nd-stops/{result.seed}")
    names = list(STOPS)
    first = result.seed * STOPS_A_SEED
    for place in range(first, first + STOPS_A_SEED):
        with tempfile.TemporaryDirectory(prefix="mixswarm-nd-") as folder:
            one_stop(result, rng, Path(folder), names[place % len(names)])
    with tempfile.TemporaryDirectory(prefix="mixswarm-nd-") as folder:
        one_input(result, rng, Path(folder), list(INPUTS)[result.seed % len(INPUTS)])
    result.scenarios += 1
