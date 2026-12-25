import sys
from collections.abc import Iterable
from pathlib import Path

from mixswarm.nd_branches import branch, usd
from mixswarm.nd_records import (
    bug_set,
    check_measured,
    check_name,
    check_options,
    check_told,
    load_job,
)
from mixswarm.nd_rows import own
from mixswarm.nd_rules import (
    DEPTH_STEPS,
    MODELS,
    PLUGIN,
    REPEATS,
    Lost,
    Stop,
    must,
    read_json,
    usable,
)


def side_state(
    place: Path, keys: Iterable[str], rows: list[dict], owners: dict[str, str]
) -> tuple[dict, dict]:
    row = next((row for row in rows if row["unit"] == place.stem), None)
    if row is None:
        raise Stop(f"{place.parent.name}/{place.name} has no unit file")
    state = read_json(place)
    must(
        set(state) <= {"plugin", "note", *keys},
        f"{place.parent.name}/{place.name} has unknown keys",
    )
    must(
        all(isinstance(value, str) and value for value in state.values()),
        f"{place.parent.name}/{place.name} has a value without text",
    )
    must(
        "plugin" not in state or PLUGIN.fullmatch(state["plugin"]),
        f"{place.parent.name}/{place.name}: the plugin key has a wrong form",
    )
    own(owners, [state[key] for key in keys if key in state], f"{place.parent.name}/{place.stem}")
    return row, state


def side_job(row: dict, step: str, runs: Path, job: str, tasks: set[str]) -> dict | None:
    found = load_job(runs, job)
    if found is None:
        return None
    letter = next(letter for letter, model in MODELS.items() if model == row["base_model"])
    check_name((letter, row["task"], row["run"]), step, found, tasks)
    check_options(row["design"], step, found)
    check_told(row["design"], step, found)
    check_measured(step, found)
    return found


def patch_bytes(runs: Path, job: str) -> int | None:
    path = runs / job / "patch-files.json"
    return read_json(path).get("bytes") if path.is_file() else None


def depth_row(
    step: str,
    job: str,
    repaired: list[int],
    before: list[int],
    usd: float,
    total: float,
    commands: int,
    said: bool,
) -> dict:
    return {
        "step": step,
        "job": job,
        "repaired": repaired,
        "gained": sorted(set(repaired) - set(before)),
        "lost": sorted(set(before) - set(repaired)),
        "usd": usd,
        "usd_sum": round(total, 4),
        "commands": commands,
        "said_complete": said,
    }


def depth_chain(row: dict, state: dict, runs: Path, tasks: set[str]) -> list[dict]:
    first, fresh = row["first_complete"], row["branches"].get("fresh")
    if first is None or fresh is None:
        return []
    chain = [
        depth_row(
            "first complete",
            first["run"],
            first["repaired"],
            first["repaired"],
            first["usd"],
            first["usd"],
            first["commands_run"],
            True,
        )
    ]
    for step, job in (("fresh", fresh["run"]), *((step, state.get(step)) for step in DEPTH_STEPS)):
        try:
            found = side_job(row, "fresh", runs, job, tasks) if job else None
            if job is None or found is None:
                break
            given, before = found["record"]["options"]["start_patch"]["bytes"], chain[-1]
            made = patch_bytes(runs, before["job"]) if step != "fresh" else given
            usable(
                made in (None, given),
                f"the start patch has {given} bytes, the patch of the chat before it has {made}",
            )
            usable(before["said_complete"], "the chat before it did not say complete")
        except Lost as reason:
            print(
                f"warning: the depth chain of {row['unit']} ends before {step}: {reason}",
                file=sys.stderr,
            )
            break
        seat = found["record"]["seats"][0]
        price = round(usd(seat["model"], seat["tokens"]), 4)
        chain.append(
            depth_row(
                step,
                job,
                bug_set(found),
                before["repaired"],
                price,
                before["usd_sum"] + price,
                seat["commands_run"],
                bool(seat.get("completes")),
            )
        )
    return chain


def add_depth(
    state: Path, runs: Path, rows: list[dict], tasks: set[str], owners: dict[str, str]
) -> None:
    for place in (
        sorted((state / "nd-depth").glob("*.json")) if (state / "nd-depth").is_dir() else []
    ):
        row, found = side_state(place, DEPTH_STEPS, rows, owners)
        must(
            "fresh3" not in found or "fresh2" in found,
            f"nd-depth/{place.name} has fresh3 but no fresh2",
        )
        row["depth"] = depth_chain(row, found, runs, tasks)


def add_repeats(
    state: Path, runs: Path, rows: list[dict], tasks: set[str], owners: dict[str, str]
) -> None:
    for place in (
        sorted((state / "nd-repeat").glob("*.json")) if (state / "nd-repeat").is_dir() else []
    ):
        row, found = side_state(place, REPEATS.values(), rows, owners)
        must(row["design"] == 3, f"nd-repeat/{place.name}: a repeat needs a design 3 unit")
        row["repeats"] = {}
        for arm, step in REPEATS.items():
            first = row["branches"].get(arm)
            if step not in found or first is None:
                continue
            try:
                again = side_job(row, arm, runs, found[step], tasks)
            except Lost as reason:
                print(
                    f"warning: the repeat {step} of {row['unit']} is not used: {reason}",
                    file=sys.stderr,
                )
                continue
            if again is None:
                continue
            marks = [
                read_json(runs / job / "swarm-record.json")["options"]["start_patch"]["sha256"]
                for job in (first["run"], found[step])
            ]
            must(
                marks[0] == marks[1],
                f"{row['unit']}: {step} and {arm} do not start from the same patch",
            )
            made = branch(again, again, row["first_complete"]["repaired"])
            row["repeats"][arm] = {
                "gained": [len(first["gained"]), len(made["gained"])],
                "usd": [first["extra_usd"], made["extra_usd"]],
            }


def add_joins(rows: list[dict], partners: dict[str, dict | None]) -> None:
    ready = [(row, first) for row in rows if (first := partners[row["unit"]]) is not None]
    for row in rows:
        row["joins"] = {"same_model": [], "other_model": []}
        others = (
            [pair for pair in ready if pair[0] is not row and pair[0]["task"] == row["task"]]
            if row["first_complete"]
            else []
        )
        for other, first in others:
            kind = "same_model" if other["base_model"] == row["base_model"] else "other_model"
            gained = sorted(set(first["repaired"]) - set(row["first_complete"]["repaired"]))
            row["joins"][kind].append(
                {"with": other["unit"], "gained": gained, "usd": first["usd"]}
            )
