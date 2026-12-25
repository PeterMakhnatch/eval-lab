import argparse
import json
import os
import sys
from collections.abc import Iterable
from pathlib import Path

from mixswarm.nd_rows import rows_of
from mixswarm.nd_rules import (
    ARMS,
    ARMS_5,
    ARMS_OF,
    CELLS,
    DESIGN,
    DESIGN_3,
    DESIGNS,
    JOINS,
    PAIRS,
    PLUGIN_2,
    ROW_KEYS_4,
    TOLD_PAIRS,
    VERSIONS,
    Stop,
)
from mixswarm.nd_show import show
from mixswarm.nd_side import add_depth, add_joins, add_repeats
from mixswarm.nd_summary import (
    by_task,
    cold_totals,
    depth_summary,
    join_summary,
    power_summary,
    primary_summary,
    repeat_summary,
    stopped_summary,
    summary_of,
    two_by_two,
)


def designs_seen(rows: list[dict]) -> dict:
    seen = {}
    for number, design in DESIGNS.items():
        names = {
            (row["plugin"] or f"v{PLUGIN_2}").split(" ")[0]
            for row in rows
            if row["design"] == number
        }
        seen[str(number)] = {
            **design,
            "plugin": ", ".join(sorted(names, key=lambda name: int(name[1:]))) or None,
        }
    return seen


def without(rows: list[dict], keys: Iterable[str]) -> list[dict]:
    return [{key: value for key, value in row.items() if key not in keys} for row in rows]


def older_rows(rows: list[dict], seats: list) -> tuple[list[dict], list[dict]]:
    kept = [(row, chats) for row, chats in zip(rows, seats, strict=True) if row["design"] != 5]
    if len(kept) < len(rows):
        print(
            f"warning: this format leaves out {len(rows) - len(kept)} units of design 5",
            file=sys.stderr,
        )
    plain = [
        {
            **row,
            "branches": {
                arm: {key: value for key, value in data.items() if key != "usd_cold"}
                for arm, data in row["branches"].items()
            },
        }
        for row, _ in kept
    ]
    return plain, [seat for _, chats in kept for seat in chats]


def table_5(
    state: Path, runs: Path, rows: list[dict], seats: list, tasks: set[str], owners: dict[str, str]
) -> dict:
    add_joins(rows)
    add_depth(state, runs, rows, tasks, owners)
    add_repeats(state, runs, rows, tasks, owners)
    summary, whole = summary_of(rows, ARMS_5, PAIRS + TOLD_PAIRS)
    cold_totals(summary["arms"], whole)
    for model, group in summary["by_base_model"].items():
        cold_totals(group["arms"], [row for row in whole if row["base_model"] == model])
    summary["two_by_two"] = two_by_two(whole)
    cells = {arm: summary["two_by_two"]["cells"][name] for name, arm in CELLS.items()}
    cold_totals(cells, [row for row in whole if row["design"] == 3])
    summary |= {
        "stopped_replies": stopped_summary(rows, [seat for chats in seats for seat in chats]),
        "by_task": by_task(whole),
    }
    summary |= {
        "primary": primary_summary(whole),
        "power": power_summary(whole),
        "join": {kind: join_summary(whole, kind, arm) for kind, arm in JOINS.items()},
    }
    summary |= {"depth": depth_summary(rows), "repeats": repeat_summary(rows)}
    return {"version": 5, "designs": designs_seen(rows), "units": rows, "summary": summary}


def table_of(state: Path, runs: Path, version: int = 5) -> dict:
    assert version in VERSIONS
    rows, seats, tasks, owners = rows_of(state, runs)
    if version == 5:
        return table_5(state, runs, rows, seats, tasks, owners)
    rows, seats = older_rows(rows, seats)
    if version == 2:
        kept = [row for row in rows if row["design"] == 2]
        if len(kept) < len(rows):
            print(
                f"warning: format 2 leaves out {len(rows) - len(kept)} units of design 3",
                file=sys.stderr,
            )
        summary, _ = summary_of(kept, ARMS_OF[2], PAIRS)
        return {
            "version": 2,
            "design": dict(DESIGN),
            "units": without(kept, ("design", *ROW_KEYS_4)),
            "summary": summary,
        }
    summary, whole = summary_of(rows, ARMS, PAIRS + TOLD_PAIRS)
    summary["two_by_two"] = two_by_two(whole)
    if version == 4:
        summary |= {"stopped_replies": stopped_summary(rows, seats), "by_task": by_task(whole)}
    units = rows if version == 4 else without(rows, ROW_KEYS_4)
    seen = designs_seen(rows)
    designs = (
        {number: seen[number] for number in ("2", "3")}
        if version == 4
        else {"2": dict(DESIGN), "3": dict(DESIGN_3)}
    )
    return {"version": version, "designs": designs, "units": units, "summary": summary}


def write_table(table: dict, out: Path) -> None:
    assert table["version"] in VERSIONS and out.name.endswith(".json")
    draft = out.with_name(f".{out.name}.{os.getpid()}.part")
    draft.write_text(json.dumps(table, indent=1) + "\n")
    os.replace(draft, out)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mixswarm.nd_table")
    parser.add_argument("--state", type=Path, required=True, help="the folder with nd/")
    parser.add_argument("--runs", type=Path, required=True, help="the folder with 1 folder a job")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--format", type=int, choices=VERSIONS, default=5)
    parser.add_argument("--print", action="store_true", dest="shown")
    options = parser.parse_args(argv)
    if not options.runs.is_dir():
        parser.error(f"no runs folder at {options.runs}")
    if not (options.out or options.shown):
        parser.error("give --out or --print")
    try:
        table = table_of(options.state, options.runs, options.format)
    except Stop as reason:
        print(f"HARD STOP, no file is written: {reason}", file=sys.stderr)
        return 2
    for row in table["units"]:
        if row["state"] == "lost":
            print(f"warning: {row['unit']} is lost: {row['note']}", file=sys.stderr)
    if options.out:
        write_table(table, options.out)
    if options.shown:
        show(table)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
