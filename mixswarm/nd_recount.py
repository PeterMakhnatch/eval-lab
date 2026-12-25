import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

PRICE = {"claude-sonnet-5-6": (2.0, 0.10, 10.0), "claude-opus-5-6": (4.0, 0.20, 20.0)}
NEW_CHAT = ("fresh", "freshtold", "swap")
END_ARM = {2: "keep2", 3: "keeptold", 5: "toldfirst"}
JOINS = (("same_model", "fresh"), ("other_model", "swap"))
UNITS_MAX = 200
UNIT_USD_GAP = 0.00011
TOTAL_GAP = 0.0006

Arms = dict[str, tuple[list[int], list[int], float]]


@dataclass
class Count:
    state: Path
    runs: Path
    say: Callable[[str], None]
    compared: int = 0
    differs: int = 0
    sums: dict[str, list] = field(default_factory=dict)
    starts: dict[str, tuple[str, str, set[int]]] = field(default_factory=dict)

    def note(self, same: bool) -> None:
        assert 0 <= self.differs <= self.compared
        self.compared += 1
        self.differs += not same

    def is_job(self, value: object) -> bool:
        named = isinstance(value, str) and ":" not in value
        return named and (self.runs / str(value) / "eval.json").is_file()

    def repaired(self, job: str) -> set[int]:
        verdict = json.loads((self.runs / job / "eval.json").read_text())
        return {place + 1 for place, row in enumerate(verdict["subtasks"]) if row["resolved"]}

    def seat(self, job: str) -> dict:
        return json.loads((self.runs / job / "swarm-record.json").read_text())["seats"][0]


def usd(model: str, tokens: dict) -> float:
    plain_price, cached_price, out_price = PRICE[model]
    plain = tokens["input_tokens"] - tokens["cached_tokens"]
    assert plain >= 0 and tokens["output_tokens"] >= 0
    cached, written = tokens["cached_tokens"], tokens["output_tokens"]
    return (plain * plain_price + cached * cached_price + written * out_price) / 1e6


def unit_arms(count: Count, state: dict) -> tuple[set[int], float, Arms]:
    design = state.get("design", 2)
    assert design in END_ARM
    start, base = count.repaired(state["grade"]), count.seat(state["base"])
    model = base["model"]
    at_first = usd(model, base["completes"][0]["tokens"])
    ends: dict[str, tuple[set[int], float]] = {}
    end = (count.repaired(state["base"]), usd(model, base["tokens"]) - at_first)
    if design != 5 and len(base["completes"]) == 1:
        ends["keep"] = end
    elif design != 5 and count.is_job(state.get("grade2")):
        extra = usd(model, base["completes"][1]["tokens"]) - at_first
        ends["keep"] = (count.repaired(state["grade2"]), extra)
    ends[END_ARM[design]] = end
    for step in NEW_CHAT:
        if count.is_job(state.get(step)):
            chat = count.seat(state[step])
            ends[step] = (count.repaired(state[step]), usd(chat["model"], chat["tokens"]))
    arms = {
        arm: (sorted(end - start), sorted(start - end), cost) for arm, (end, cost) in ends.items()
    }
    return start, at_first, arms


def compare_arm(
    count: Count, row: dict, arm: str, mine: tuple[list[int], list[int], float]
) -> None:
    gained, lost, cost = mine
    shown = row["branches"].get(arm)
    if shown is None:
        return
    same = gained == shown["gained"] and lost == shown["lost"]
    same = same and abs(cost - shown["extra_usd"]) < UNIT_USD_GAP
    count.note(same)
    if not same:
        count.say(
            f"DIFFERS {row['unit']} {arm}: mine +{gained} -{lost} {cost:.4f},"
            f" table +{shown['gained']} -{shown['lost']} {shown['extra_usd']}"
        )
    if row["state"] == "complete":
        total = count.sums.setdefault(arm, [0, 0, 0, 0.0])
        for place, value in enumerate((1, len(gained), len(lost), cost)):
            total[place] += value


def compare_unit(count: Count, row: dict) -> None:
    state = json.loads((count.state / "nd" / f"{row['unit']}.json").read_text())
    ready = count.is_job(state.get("grade")) and count.is_job(state.get("base"))
    first = row["first_complete"]
    if not ready or state.get("note") or first is None:
        return
    start, at_first, arms = unit_arms(count, state)
    count.starts[row["unit"]] = (row["task"], row["base_model"], start)
    same = sorted(start) == first["repaired"] and abs(at_first - first["usd"]) < UNIT_USD_GAP
    count.note(same)
    if not same:
        count.say(
            f"DIFFERS {row['unit']} first complete: mine {sorted(start)} {at_first:.4f},"
            f" table {first['repaired']} {first['usd']}"
        )
    for arm, mine in arms.items():
        compare_arm(count, row, arm, mine)


def compare_totals(count: Count, arms: dict) -> None:
    for arm, (units, gained, lost, cost) in sorted(count.sums.items()):
        shown = arms.get(arm) or {}
        same = (units, gained, lost) == tuple(shown.get(key) for key in ("units", "gained", "lost"))
        same = same and abs(cost - (shown.get("extra_usd") or 0)) < TOTAL_GAP
        count.note(same)
        count.say(
            f"{'equal  ' if same else 'DIFFERS'} arm {arm}: mine {units} units +{gained} -{lost}"
            f" {cost:.2f} USD; table {shown.get('units')} units +{shown.get('gained')}"
            f" -{shown.get('lost')} {shown.get('extra_usd')}"
        )


def compare_join(count: Count, table: dict, kind: str, arm: str) -> None:
    units, arm_gain, join_gain = 0, 0, 0.0
    for row in table["units"]:
        name = row["unit"]
        if row["state"] != "complete" or arm not in row["branches"] or name not in count.starts:
            continue
        task, model, start = count.starts[name]
        others = [
            len(other - start)
            for their, (their_task, their_model, other) in count.starts.items()
            if their != name
            and their_task == task
            and (their_model == model) == (kind == "same_model")
        ]
        if others:
            units, arm_gain = units + 1, arm_gain + len(row["branches"][arm]["gained"])
            join_gain += sum(others) / len(others)
    shown = table["summary"].get("join", {}).get(kind) or {}
    same = (units, arm_gain) == (shown.get("units"), shown.get("arm_gained"))
    same = same and abs(join_gain - (shown.get("join_gained") or 0)) < TOTAL_GAP
    count.note(same)
    count.say(
        f"{'equal  ' if same else 'DIFFERS'} join {kind}: mine {units} units, arm +{arm_gain},"
        f" join +{join_gain:.2f}; table {shown.get('units')} units,"
        f" arm +{shown.get('arm_gained')}, join +{shown.get('join_gained')}"
    )


def recount(table: dict, state: Path, runs: Path, say: Callable[[str], None]) -> Count:
    assert len(table["units"]) <= UNITS_MAX
    count = Count(state, runs, say)
    for row in table["units"]:
        compare_unit(count, row)
    compare_totals(count, table["summary"]["arms"])
    for kind, arm in JOINS:
        compare_join(count, table, kind, arm)
    say(f"recount: {count.compared} values compared, {count.differs} differ")
    return count


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mixswarm.nd_recount")
    parser.add_argument("table", type=Path)
    parser.add_argument("--state", type=Path, required=True, help="the folder with nd/")
    parser.add_argument("--runs", type=Path, required=True, help="the folder with 1 folder a job")
    options = parser.parse_args(argv)
    table = json.loads(options.table.read_text())
    return int(recount(table, options.state, options.runs, print).differs > 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
