import contextlib
import io
import json
import tempfile
from functools import partial
from pathlib import Path
from random import Random

from midgame._sim_fakes import Result
from mixswarm import nd_recount, nd_table
from mixswarm._sim_nd_oracle import check_table
from mixswarm._sim_nd_truth import KINDS, make_book

UNITS_MAX = 14
TABLE_COVERS = tuple(f"table unit: {kind}" for kind in KINDS)


def require(result: Result, name: str, good: bool, detail: object = "") -> None:
    result.require("table", name, good, detail)


def run_tool(folder: Path, out: Path, version: int) -> tuple[int, str, str]:
    words = ["--state", str(folder / "state"), "--runs", str(folder / "runs"), "--print"]
    said, warned = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(warned):
        code = nd_table.main([*words, "--out", str(out), "--format", str(version)])
    return code, said.getvalue(), warned.getvalue()


def table_world(result: Result) -> None:
    rng = Random(f"nd-table/{result.seed}")
    with tempfile.TemporaryDirectory(prefix="mixswarm-nd-") as name:
        folder = Path(name)
        book = make_book(rng, folder, UNITS_MAX)
        for unit in book.units:
            result.faults[f"table unit: {unit.kind}"] += 1
        out = folder / "table.json"
        code, said, warned = run_tool(folder, out, 5)
        require(result, "the_tool_writes_a_table", code == 0 and out.is_file(), warned)
        if code != 0:
            return
        table = json.loads(out.read_text())
        check_table(partial(require, result), table, book.units)
        lines: list[str] = []
        count = nd_recount.recount(table, book.state, book.runs, lines.append)
        require(result, "the_recount_agrees", count.differs == 0, lines)
        good = all(unit.name in said for unit in book.units)
        require(result, "the_print_names_each_unit", good, said)
        code, _, warned = run_tool(folder, out, rng.choice((2, 3, 4)))
        require(result, "the_tool_writes_an_older_table", code == 0, warned)
        result.events.append(["table", table["summary"]["units_complete"], len(book.units)])
        result.scenarios += 1
