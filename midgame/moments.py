import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from midgame.runs import check_rows, dig
from midgame.screen_sign import DESIGN_KEY
from midgame.settings import RECORD_KEY
from midgame.verdict import MOVES, Counts, count, read_rows

GRADED_MIN = 6
DESIGNS = {5: 4, 8: 3}


@dataclass(frozen=True)
class Moment:
    name: str
    task: str
    a: Counts
    b: Counts

    def rate(self, batch: str, move: str) -> Fraction | None:
        assert batch in ("a", "b") and move in MOVES
        passed, graded = getattr(self, batch)[move]
        assert 0 <= passed <= graded, f"{self.name} {batch} {move}: {passed}/{graded}"
        return Fraction(passed, graded) if graded >= GRADED_MIN else None

    def unmeasured(self, batch: str) -> list[str]:
        return [f"{move} in {batch.upper()}" for move in MOVES if self.rate(batch, move) is None]


@dataclass(frozen=True)
class Design:
    tasks: int
    leaves: dict[str, str]
    names: dict[str, str]
    given: dict | None = None

    @property
    def plan(self) -> int | None:
        return self.tasks if self.given is None else None

    @property
    def moments(self) -> int:
        return self.tasks * (self.given["moments"] if self.given else DESIGNS[self.tasks])


def read_design(data: Path) -> Design:
    chosen = json.loads((data / "tasks.json").read_text(encoding="utf-8"))
    gates = data / "gates.json"
    table = json.loads(gates.read_text(encoding="utf-8")) if chosen["tasks"] else {}
    leaves, names = {}, {}
    for task in chosen["tasks"]:
        drawn = json.loads((data / f"draw-{task}.json").read_text(encoding="utf-8"))
        if table[task]["leaves"]:
            leaves[task] = table[task]["leaves"]
            continue
        names |= {moment["state"]: task for moment in drawn["moments"]}
    size, given = chosen["design_tasks"], dig(chosen, RECORD_KEY, DESIGN_KEY)
    assert size in DESIGNS if given is None else size == given["tasks"]
    return Design(size, leaves, names, given)


def read_export(path: Path) -> list[dict]:
    rows, done = read_rows(path), path.with_name(f"{path.name}.done")
    if not done.exists() or done.read_text(encoding="utf-8").strip() != str(len(rows)):
        raise ValueError(f"{path.name} is not complete: {len(rows)} rows, look at {done.name}")
    return rows


def as_grades(rows: list[dict]) -> list[dict]:
    return [
        {"measured": row["graded"], "passed": row["reward"] == 1 if row["graded"] else None}
        for row in rows
    ]


def cells(rows: list[dict], name: str, task: str) -> Counts:
    found = {
        move: [row for row in rows if row["state"] == name and row["move"] == move]
        for move in ("keep", "clear")
    }
    found["restart"] = [row for row in rows if row["task"] == task and row["move"] == "restart"]
    return {move: count(as_grades(found[move])) for move in MOVES}


def build_moments(design: Design, rows_a: list[dict], rows_b: list[dict]) -> list[Moment]:
    return [
        Moment(name, task, cells(rows_a, name, task), cells(rows_b, name, task))
        for name, task in sorted(design.names.items())
    ]


def load_moments(data: Path, batches: str = "ab") -> tuple[Design, list[Moment]]:
    design = read_design(data)
    rows = {
        batch: read_export(data / f"export-{batch}.jsonl") if batch in batches else []
        for batch in "ab"
    }
    for batch in "ab":
        check_rows(rows[batch])
    return design, build_moments(design, rows["a"], rows["b"])


def mean(values: list[Fraction]) -> Fraction:
    assert values, "a mean needs a value"
    return sum(values, Fraction(0)) / len(values)


def rates_of_others(moments: list[Moment], name: str) -> tuple[float, float, float] | None:
    own = next(moment for moment in moments if moment.name == name)
    others = [moment for moment in moments if moment.task == own.task and moment.name != name]
    rates = [[moment.rate("a", move) for moment in others] for move in ("keep", "clear")]
    keep, clear = ([rate for rate in column if rate is not None] for column in rates)
    restart = own.rate("a", "restart")
    if not others or restart is None or len(keep) != len(others) or len(clear) != len(others):
        return None
    return float(mean(keep)), float(mean(clear)), float(restart)
