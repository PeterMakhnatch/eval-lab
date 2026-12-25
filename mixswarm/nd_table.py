import argparse
import json
import os
import sys
from collections.abc import Iterable
from pathlib import Path

from mixswarm.nd_rows import jobs_named, rows_of
from mixswarm.nd_rules import (
    ARMS,
    ARMS_5,
    ARMS_OF,
    CELLS,
    DESIGN,
    DESIGN_3,
    DESIGNS,
    DESIGNS_IN,
    JOINS,
    PAIRS,
    PLUGIN_2,
    ROW_KEYS_4,
    TOLD_PAIRS,
    TOLD_UNSENT,
    VERSIONS,
    Stop,
    must,
)
from mixswarm.nd_show import show
from mixswarm.nd_side import add_depth, add_joins, add_repeats
from mixswarm.nd_summary import (
    add_version_6,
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


def check_input(state: Path, runs: Path, version: int) -> None:
    folders = ("nd", "nd-push") if version == 6 else ("nd",)
    must(runs.is_dir(), f"no runs folder at {runs}")
    must(state.is_dir(), f"no state folder at {state}")
    must(
        any(place for folder in folders for place in (state / folder).glob("*.json")),
        f"0 unit files in {state}",
    )
    named = jobs_named(state, (*folders, "nd-depth", "nd-repeat"))
    must(
        not named or any((runs / job / "swarm-record.json").is_file() for job in named),
        f"0 of the {len(named)} jobs that the state files name are in {runs}",
    )


def tell_unsent(rows: list[dict]) -> None:
    told = [row for row in rows if row["design"] == 3 and row["state"] == "complete"]
    unsent = sum(TOLD_UNSENT in (row["note"] or "") for row in told)
    if unsent:
        print(
            f"warning: {unsent} of {len(told)} complete keeptold units got no told nudge and count",
            file=sys.stderr,
        )


def designs_seen(rows: list[dict], version: int) -> dict:
    seen = {}
    for number in DESIGNS_IN[version]:
        design = DESIGNS[number]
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
    kept = [(row, chats) for row, chats in zip(rows, seats, strict=True) if row["design"] in (2, 3)]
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
    state: Path,
    runs: Path,
    rows: list[dict],
    seats: list,
    tasks: set[str],
    owners: dict[str, str],
    version: int,
    partners: dict[str, dict | None],
) -> dict:
    add_joins(rows, partners)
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
        "join": {kind: join_summary(whole, kind, arm, version) for kind, arm in JOINS.items()},
    }
    summary |= {"depth": depth_summary(rows), "repeats": repeat_summary(rows)}
    return {
        "version": version,
        "designs": designs_seen(rows, version),
        "units": rows,
        "summary": summary,
    }


def table_of(state: Path, runs: Path, version: int = 6) -> dict:
    assert version in VERSIONS
    rows, seats, tasks, owners = rows_of(state, runs, version)
    falses = [part for row in rows for part in row.pop("false_told")]
    partners = {row["unit"]: row.pop("partner") for row in rows}
    if version >= 5:
        table = table_5(state, runs, rows, seats, tasks, owners, version, partners)
        if version == 6:
            add_version_6(table["summary"], rows, falses, partners)
        return table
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
    seen = designs_seen(rows, 4)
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


def tell_lost(rows: list[dict]) -> None:
    for row in rows:
        if row["state"] == "lost":
            print(f"warning: {row['unit']} is lost: {row['note']}", file=sys.stderr)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mixswarm.nd_table")
    parser.add_argument("--state", type=Path, required=True, help="the folder with nd/, nd-push/")
    parser.add_argument("--runs", type=Path, required=True, help="the folder with 1 folder a job")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--format", type=int, choices=VERSIONS, default=VERSIONS[-1])
    parser.add_argument("--print", action="store_true", dest="shown")
    parser.add_argument("--allow-empty", action="store_true", help="for tests")
    options = parser.parse_args(argv)
    if not (options.out or options.shown):
        parser.error("give --out or --print")
    try:
        if not options.allow_empty:
            check_input(options.state, options.runs, options.format)
        table = table_of(options.state, options.runs, options.format)
    except Stop as reason:
        print(f"HARD STOP, no file is written: {reason}", file=sys.stderr)
        return 2
    tell_lost(table["units"])
    if options.format >= 3:
        tell_unsent(table["units"])
    if options.out:
        write_table(table, options.out)
    if options.shown:
        show(table)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
