import math
from fractions import Fraction
from typing import Any

from mixswarm.nd_rules import (
    ARMS_5,
    BUGS,
    CELLS,
    COLD_ARMS,
    DEPTH_STEPS,
    DESIGNS_IN,
    MODELS,
    OTHER,
    PRIMARY,
    PUSH_MESSAGES,
    REPEATS,
    SEQUENCES,
    UNITS_MAX,
)


def sign_test(more: int, less: int) -> float | None:
    assert more >= 0 and less >= 0
    total = more + less
    if total == 0:
        return None
    tail = sum(math.comb(total, count) for count in range(min(more, less) + 1))
    return float(min(Fraction(1), Fraction(2 * tail, 2**total)))


def net(row: dict, arm: str) -> int:
    return len(row["branches"][arm]["gained"]) - len(row["branches"][arm]["lost"])


def arm_summary(rows: list[dict], arm: str) -> dict:
    made = [row["branches"][arm] for row in rows]
    gained, lost = sum(len(row["gained"]) for row in made), sum(len(row["lost"]) for row in made)
    price = round(math.fsum(row["extra_usd"] for row in made), 4)
    return {
        "units": len(made),
        "gained": gained,
        "lost": lost,
        "extra_usd": price,
        "units_with_gain": sum(bool(row["gained"]) for row in made),
        "units_with_loss": sum(bool(row["lost"]) for row in made),
        "usd_for_each_net_bug": round(price / (gained - lost), 4) if gained > lost else None,
    }


def pair_summary(rows: list[dict], left: str, right: str) -> dict:
    gaps = [net(row, left) - net(row, right) for row in rows]
    more, less = sum(gap > 0 for gap in gaps), sum(gap < 0 for gap in gaps)
    return {
        "a": left,
        "b": right,
        "units": len(gaps),
        "a_more": more,
        "b_more": less,
        "equal": len(gaps) - more - less,
        "sign_test_p": sign_test(more, less),
    }


def group_summary(
    rows: list[dict], arms: tuple[str, ...], pairs: tuple[tuple[str, str], ...]
) -> dict:
    having = {arm: [row for row in rows if arm in row["branches"]] for arm in arms}
    both = [[row for row in having[left] if right in row["branches"]] for left, right in pairs]
    return {
        "arms": {arm: arm_summary(having[arm], arm) for arm in arms},
        "pairs": [
            pair_summary(found, left, right)
            for found, (left, right) in zip(both, pairs, strict=True)
        ],
    }


def two_by_two(whole: list[dict]) -> dict:
    rows = [row for row in whole if row["design"] == 3]
    return {
        "units": len(rows),
        "cells": {name: arm_summary(rows, arm) for name, arm in CELLS.items()},
    }


def sequence_row(name: str, letter: str, arm: str | None, rows: list[dict]) -> dict:
    then = {
        None: None,
        "keep": MODELS[letter],
        "fresh": MODELS[letter],
        "swap": MODELS[OTHER[letter]],
    }[arm]
    ends = [row["branches"][arm] if arm else row["first_complete"] for row in rows]
    price = math.fsum(row["first_complete"]["usd"] for row in rows) + math.fsum(
        end["extra_usd"] for end in ends if arm
    )
    return {
        "sequence": name,
        "first": MODELS[letter],
        "then": then,
        "bugs": sum(len(end["repaired"]) for end in ends),
        "usd": round(price, 4),
    }


def sequence_summary(rows: list[dict]) -> dict:
    whole = [row for row in rows if row["design"] in (2, 3)]
    cells = {
        letter: {
            (row["task"], row["run"], row["design"]): row
            for row in whole
            if row["base_model"] == MODELS[letter]
        }
        for letter in MODELS
    }
    assert sum(map(len, cells.values())) == len(whole)
    matched = sorted(set(cells["S"]) & set(cells["O"]))
    rows = [
        sequence_row(name, letter, arm, [cells[letter][cell] for cell in matched])
        for name, letter, arm in SEQUENCES
    ]
    return {
        "cells": len(matched),
        "bugs_possible": sum(cells["S"][cell]["bugs"] for cell in matched),
        "rows": rows,
    }


def stopped_summary(rows: list[dict], seats: list) -> dict:
    found = {}
    for model in MODELS.values():
        counts = [len(seat["resumes"]) for seat in seats if seat["model"] == model]
        found[model] = {
            "chats": len(counts),
            "chats_with": sum(count > 0 for count in counts),
            "replies": sum(counts),
        }
    total = sum(row["stopped_replies"] for row in rows)
    assert total == sum(part["replies"] for part in found.values())
    return {
        "units": sum(row["stopped_replies"] > 0 for row in rows),
        "replies": total,
        "by_model": found,
    }


def task_row(task: str, rows: list[dict]) -> dict:
    made = {
        "task": task,
        "bugs": rows[0]["bugs"],
        "units": len(rows),
        "first_complete_sum": sum(len(row["first_complete"]["repaired"]) for row in rows),
    }
    for arm in ARMS_5:
        having = [row for row in rows if arm in row["branches"]]
        if having:
            data = arm_summary(having, arm)
            made[arm] = {
                "units": data["units"],
                "gained": data["gained"],
                "lost": data["lost"],
                "usd": data["extra_usd"],
            }
    return made


def by_task(whole: list[dict]) -> list[dict]:
    tasks = {row["task"] for row in whole}
    order = [task for task in BUGS if task in tasks] + sorted(tasks - set(BUGS))
    return [task_row(task, [row for row in whole if row["task"] == task]) for task in order]


def join_summary(whole: list[dict], kind: str, arm: str, version: int) -> dict:
    rows = [row for row in whole if arm in row["branches"] and row["joins"][kind]]
    means = [
        Fraction(sum(len(join["gained"]) for join in row["joins"][kind]), len(row["joins"][kind]))
        for row in rows
    ]
    prices = [
        math.fsum(join["usd"] for join in row["joins"][kind]) / len(row["joins"][kind])
        for row in rows
    ]
    gains, lost = ([len(row["branches"][arm][key]) for row in rows] for key in ("gained", "lost"))
    nets = [gain - loss for gain, loss in zip(gains, lost, strict=True)]
    more, less = (
        sum(gain > mean for gain, mean in zip(nets, means, strict=True)),
        sum(gain < mean for gain, mean in zip(nets, means, strict=True)),
    )
    return {
        "units": len(rows),
        "arm_gained": sum(gains),
        **({"arm_lost": sum(lost)} if version == 6 else {}),
        "arm_usd": round(math.fsum(row["branches"][arm]["extra_usd"] for row in rows), 4),
        "join_gained": round(float(sum(means)), 4),
        "join_usd": round(math.fsum(prices), 4),
        "more": more,
        "less": less,
        "equal": len(rows) - more - less,
        "p": sign_test(more, less),
    }


def signs(gaps: list[int], unit: str) -> dict:
    more, less = sum(gap > 0 for gap in gaps), sum(gap < 0 for gap in gaps)
    if not gaps:
        return {unit: 0, "more": None, "less": None, "equal": None, "p": None}
    return {
        unit: len(gaps),
        "more": more,
        "less": less,
        "equal": len(gaps) - more - less,
        "p": sign_test(more, less),
    }


def primary_summary(whole: list[dict]) -> dict:
    left, right = PRIMARY
    rows = [row for row in whole if row["design"] == 3]
    gaps = {}
    for row in rows:
        gaps.setdefault(row["task"], []).append(net(row, left) - net(row, right))
    return {
        "pair": f"{left} against {right}",
        **signs([gap for found in gaps.values() for gap in found], "units"),
        "by_task": signs([sum(found) for found in gaps.values()], "tasks"),
    }


def wins_needed(units: int) -> int | None:
    assert 0 <= units <= UNITS_MAX
    for wins in range(units // 2 + 1, units + 1):
        if 2 * sum(math.comb(units, count) for count in range(units - wins + 1)) * 20 < 2**units:
            return wins
    return None


def power_summary(whole: list[dict]) -> dict:
    found = {}
    for left, right in (PRIMARY, ("fresh", "keep")):
        rows = [row for row in whole if left in row["branches"] and right in row["branches"]]
        count = sum(net(row, left) != net(row, right) for row in rows)
        found[f"{left} against {right}"] = {
            "units_without_ties": count,
            "wins_needed": wins_needed(count),
        }
    return found


def depth_summary(rows: list[dict]) -> dict:
    found = {model: [] for model in MODELS.values()}
    for model, made in found.items():
        for step in ("first complete", "fresh", *DEPTH_STEPS):
            having = [
                (row["bugs"], part)
                for row in rows
                if row["base_model"] == model
                for part in row.get("depth", ())
                if part["step"] == step
            ]
            if having:
                made.append(
                    {
                        "step": step,
                        "units": len(having),
                        "bugs_sum": sum(bugs for bugs, _ in having),
                        "repaired_sum": sum(len(part["repaired"]) for _, part in having),
                        "gained": sum(len(part["gained"]) for _, part in having),
                        "lost": sum(len(part["lost"]) for _, part in having),
                        "usd": round(math.fsum(part["usd"] for _, part in having), 4),
                    }
                )
    return found


def repeat_summary(rows: list[dict]) -> dict:
    found = {}
    for arm in REPEATS:
        gaps = [
            abs(row["repeats"][arm]["gained"][0] - row["repeats"][arm]["gained"][1])
            for row in rows
            if arm in row.get("repeats", ())
        ]
        found[arm] = {
            "units": len(gaps),
            "differences": gaps,
            "mean_difference": round(sum(gaps) / len(gaps), 4) if gaps else None,
        }
    return found


def cold_totals(arms: dict, rows: list[dict]) -> None:
    for arm in COLD_ARMS:
        if arm in arms:
            values = [row["branches"][arm]["usd_cold"] for row in rows if arm in row["branches"]]
            arms[arm]["usd_cold"] = None if None in values else round(math.fsum(values), 4)


def summary_of(
    rows: list[dict], arms: tuple[str, ...], pairs: tuple[tuple[str, str], ...]
) -> tuple[dict, list[dict]]:
    whole = [row for row in rows if row["state"] == "complete"]
    summary = {
        "units_complete": len(whole),
        **group_summary(whole, arms, pairs),
        "by_base_model": {},
    }
    for model in MODELS.values():
        summary["by_base_model"][model] = group_summary(
            [row for row in whole if row["base_model"] == model], arms, pairs
        )
    summary["sequences"] = sequence_summary(whole)
    return summary, whole


def push_block(rows: list[dict]) -> dict:
    counted = {
        row["unit"]: [part for part in row["push"] if not part["told_false"]] for row in rows
    }
    steps: list[dict[str, Any]] = []
    for message in PUSH_MESSAGES:
        parts = [part for found in counted.values() for part in found if part["message"] == message]
        colds = [part["usd_cold"] for part in parts]
        steps.append(
            {
                "message": message,
                "units": len(parts),
                "gained": sum(len(part["gained"]) for part in parts),
                "lost": sum(len(part["lost"]) for part in parts),
                "repaired_sum": sum(len(part["repaired"]) for part in parts),
                "usd": round(math.fsum(part["usd"] for part in parts), 4),
                "usd_cold": None if None in colds else round(math.fsum(colds), 4),
                "commands": sum(part["commands"] for part in parts),
                "zero_commands": sum(part["commands"] == 0 for part in parts),
            }
        )
    first = sum(len(row["first_complete"]["repaired"]) for row in rows)
    end = sum(
        len((counted[row["unit"]] or [row["first_complete"]])[-1]["repaired"]) for row in rows
    )
    price = round(math.fsum(step["usd"] for step in steps), 4)
    return {
        "units": len(rows),
        "bugs_possible": sum(row["bugs"] for row in rows),
        "first_complete": first,
        "end": end,
        "extra_usd": price,
        "usd_for_each_net_bug": round(price / (end - first), 4) if end > first else None,
        "steps": steps,
    }


def push_summary(whole: list[dict]) -> dict:
    rows = [row for row in whole if row["design"] == 6]
    return {
        "all": push_block(rows),
        "by_base_model": {
            model: push_block([row for row in rows if row["base_model"] == model])
            for model in MODELS.values()
        },
    }


def bugs_left_summary(rows: list[dict], partners: dict[str, dict | None]) -> dict:
    found: dict[str, Any] = {
        "first_completes": 0,
        "with_bugs_left": 0,
        "in_lost_units": 0,
        "by_design": {},
    }
    for number in DESIGNS_IN[6]:
        ready = [
            (row, first)
            for row in rows
            if row["design"] == number and (first := partners[row["unit"]])
        ]
        left = sum(len(first["repaired"]) < row["bugs"] for row, first in ready)
        found["by_design"][str(number)] = {"first_completes": len(ready), "with_bugs_left": left}
        found["first_completes"] += len(ready)
        found["with_bugs_left"] += left
        found["in_lost_units"] += sum(row["state"] == "lost" for row, _ in ready)
    return found


def pending_summary(rows: list[dict]) -> dict:
    found = {}
    for arm in ARMS_5:
        data = arm_summary(
            [row for row in rows if row["state"] == "running" and arm in row["branches"]], arm
        )
        found[arm] = {
            "units": data["units"],
            "gained": data["gained"],
            "lost": data["lost"],
            "usd": data["extra_usd"],
        }
    return found


def add_version_6(
    summary: dict, rows: list[dict], falses: list[dict], partners: dict[str, dict | None]
) -> None:
    whole = [row for row in rows if row["state"] == "complete"]
    counts = {
        str(number): sum(row["design"] == number for row in whole if "toldfirst" in row["branches"])
        for number in (5, 6)
    }
    summary["arms"]["toldfirst"]["units_by_design"] = counts
    summary |= {
        "push": push_summary(whole),
        "false_told": falses,
        "false_told_in_lost_units": sum(
            row["state"] == "lost" for part in falses for row in rows if row["unit"] == part["unit"]
        ),
        "first_complete_check": bugs_left_summary(rows, partners),
        "arms_pending": pending_summary(rows),
    }
