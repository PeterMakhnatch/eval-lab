import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

PRICE = {"claude-sonnet-5-6": (2.0, 0.10, 10.0), "claude-opus-5-6": (4.0, 0.20, 20.0)}
NEW_CHAT = ("fresh", "freshtold", "swap")
END_ARM = {2: "keep2", 3: "keeptold", 5: "toldfirst"}
FOLDERS = {5: ("nd",), 6: ("nd", "nd-push")}
PUSH_GRADES_MAX = 5
ENDINGS = ("done", "cap", "quit")
TOKENS = ("input_tokens", "cached_tokens", "output_tokens")
STEP_KEYS = ("repaired", "gained", "lost")
JOINS = (("same_model", "fresh"), ("other_model", "swap"))
UNITS_MAX = 200
UNIT_USD_GAP = 0.00011
TOTAL_GAP = 0.0006

Arms = dict[str, tuple[list[int], list[int], float]]
First = tuple[str, str, set[int]]


@dataclass
class Count:
    states: dict[str, dict]
    runs: Path
    say: Callable[[str], None]
    compared: int = 0
    differs: int = 0
    sums: dict[str, list] = field(default_factory=dict)
    starts: dict[str, First] = field(default_factory=dict)
    bugs_left: int = 0
    chain: list = field(default_factory=lambda: [0, 0, 0, 0.0])

    def note(self, same: bool) -> None:
        assert 0 <= self.differs <= self.compared
        self.compared += 1
        self.differs += not same

    def compare(self, same: bool, text: str) -> None:
        self.note(same)
        self.say(f"{'equal  ' if same else 'DIFFERS'} {text}")

    def is_job(self, value: object) -> bool:
        named = isinstance(value, str) and ":" not in value
        return named and (self.runs / str(value) / "eval.json").is_file()

    def repaired(self, job: str) -> set[int]:
        verdict = json.loads((self.runs / job / "eval.json").read_text())
        return {place + 1 for place, row in enumerate(verdict["subtasks"]) if row["resolved"]}

    def record(self, job: str) -> dict:
        return json.loads((self.runs / job / "swarm-record.json").read_text())

    def seat(self, job: str) -> dict:
        return self.record(job)["seats"][0]

    def is_ready(self, state: dict) -> bool:
        return self.is_job(state.get("grade")) and self.is_job(state.get("base"))

    def is_valid(self, job: str) -> bool:
        verdict = json.loads((self.runs / job / "eval.json").read_text())
        record = self.record(job)
        seat = record["seats"][0]
        whole = verdict["error"] is None and verdict["agent_patch_applied"] is True
        whole = whole and not record["failed_seats"] and seat["ending"] in ENDINGS
        whole = whole and (seat.get("models_seen") or [seat["model"]]) == [seat["model"]]
        return whole and not any(name.startswith("test_") for name in record["options"])


def raw_states(state: Path, version: int) -> dict[str, dict]:
    found = {}
    for folder in FOLDERS[version]:
        places = sorted((state / folder).glob("*.json"))
        assert len(places) <= UNITS_MAX
        for place in places:
            assert place.stem not in found, f"{place.stem} has 2 state files"
            found[place.stem] = json.loads(place.read_text())
    return found


def has_counts(seat: dict) -> bool:
    parts = [seat["tokens"], *(moment["tokens"] for moment in seat["completes"])]
    return all(type(part.get(key)) is int for part in parts for key in TOKENS)


def partners_of(count: Count) -> dict[str, First]:
    found = {}
    for unit, state in count.states.items():
        if state.get("note") or not count.is_ready(state):
            continue
        base = count.seat(state["base"])
        if not base["completes"] or not base["completes"][0].get("patch"):
            continue
        if count.is_valid(state["base"]) and count.is_valid(state["grade"]) and has_counts(base):
            task = "-".join(unit.split("-")[1:-1])
            found[unit] = (task, base["model"], count.repaired(state["grade"]))
    return found


def usd(model: str, tokens: dict) -> float:
    plain_price, cached_price, out_price = PRICE[model]
    plain = tokens["input_tokens"] - tokens["cached_tokens"]
    assert plain >= 0 and tokens["output_tokens"] >= 0
    cached, written = tokens["cached_tokens"], tokens["output_tokens"]
    return (plain * plain_price + cached * cached_price + written * out_price) / 1e6


def push_steps(count: Count, state: dict) -> list[dict]:
    base = count.seat(state["base"])
    completes, model = base["completes"], base["model"]
    assert 1 <= len(completes) <= PUSH_GRADES_MAX + 1
    steps, before = [], count.repaired(state["grade"])
    ends = [moment["tokens"] for moment in completes]
    ends += [base["tokens"]] if completes[-1]["nudged"] else []
    for number in range(2, len(ends) + 1):
        grade = state.get(f"grade{number}")
        is_lost = isinstance(grade, str) and grade.startswith("lost:")
        if number <= len(completes) and count.is_job(grade):
            after = count.repaired(str(grade))
        elif number == len(ends) and (is_lost or number > min(len(completes), PUSH_GRADES_MAX)):
            after = count.repaired(state["base"])
        else:
            break
        gained, lost = sorted(after - before), sorted(before - after)
        cost = usd(model, ends[number - 1]) - usd(model, ends[number - 2])
        step = {"message": number - 1, "repaired": sorted(after), "gained": gained, "lost": lost}
        steps.append({**step, "usd": cost})
        before = after
    return steps


def ends_of(count: Count, state: dict, base: dict) -> dict[str, tuple[set[int], float]]:
    design, model, completes = state.get("design", 2), base["model"], base["completes"]
    at_first = usd(model, completes[0]["tokens"])
    ends: dict[str, tuple[set[int], float]] = {}
    second = None
    if len(completes) >= 2 and count.is_job(state.get("grade2")):
        extra = usd(model, completes[1]["tokens"]) - at_first
        second = (count.repaired(state["grade2"]), extra)
    end = (count.repaired(state["base"]), usd(model, base["tokens"]) - at_first)
    if design == 6:
        steps = push_steps(count, state)
        if steps:
            return {"toldfirst": (set(steps[0]["repaired"]), steps[0]["usd"])}
        return {"toldfirst": end} if len(completes) == 1 else {}
    assert design in END_ARM
    keep = end if len(completes) == 1 else second
    if design != 5 and keep:
        ends["keep"] = keep
    ends[END_ARM[design]] = end
    for step in NEW_CHAT:
        if count.is_job(state.get(step)):
            chat = count.seat(state[step])
            ends[step] = (count.repaired(state[step]), usd(chat["model"], chat["tokens"]))
    return ends


def unit_arms(count: Count, state: dict) -> tuple[set[int], float, Arms]:
    start, base = count.repaired(state["grade"]), count.seat(state["base"])
    arms = {
        arm: (sorted(end - start), sorted(start - end), cost)
        for arm, (end, cost) in ends_of(count, state, base).items()
    }
    return start, usd(base["model"], base["completes"][0]["tokens"]), arms


def compare_arm(
    count: Count, row: dict, arm: str, mine: tuple[list[int], list[int], float]
) -> None:
    gained, lost, cost = mine
    shown = row["branches"].get(arm)
    same = shown is not None and gained == shown["gained"] and lost == shown["lost"]
    same = same and abs(cost - shown["extra_usd"]) < UNIT_USD_GAP
    count.note(same)
    if not same:
        count.say(f"DIFFERS {row['unit']} {arm}: mine +{gained} -{lost} {cost:.4f}, table {shown}")
    if row["state"] == "complete":
        total = count.sums.setdefault(arm, [0, 0, 0, 0.0])
        for place, value in enumerate((1, len(gained), len(lost), cost)):
            total[place] += value


def compare_push(count: Count, row: dict, state: dict, start: set[int]) -> None:
    mine = push_steps(count, state)
    shown_steps = {step["message"]: step for step in row.get("push") or []}
    for step in mine:
        shown = shown_steps.get(step["message"])
        same = shown is not None and all(step[key] == shown[key] for key in STEP_KEYS)
        same = same and abs(step["usd"] - shown["usd"]) < UNIT_USD_GAP
        count.note(same)
        if not same:
            count.say(
                f"DIFFERS {row['unit']} push message {step['message']}: mine {step}, table {shown}"
            )
    if row["state"] == "complete":
        told = [start, *(set(step["repaired"]) for step in mine)]
        true = [len(bugs) < row["bugs"] for bugs in told]
        counted = mine[: true.index(False)] if False in true else mine
        end = counted[-1]["repaired"] if counted else start
        cost = sum(step["usd"] for step in counted)
        for place, value in enumerate((1, len(start), len(end), cost)):
            count.chain[place] += value


def compare_unit(count: Count, row: dict) -> None:
    state, first = count.states[row["unit"]], row["first_complete"]
    if first is None or not count.is_ready(state) or state.get("note"):
        return
    start, at_first, arms = unit_arms(count, state)
    count.starts[row["unit"]] = (row["task"], row["base_model"], start)
    if state.get("design") == 6:
        compare_push(count, row, state, start)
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


def compare_join(count: Count, table: dict, kind: str, arm: str, partners: dict) -> None:
    units, arm_gain, join_gain = 0, 0, 0.0
    for row in table["units"]:
        name = row["unit"]
        if row["state"] != "complete" or arm not in row["branches"] or name not in count.starts:
            continue
        task, model, start = count.starts[name]
        others = [
            len(other - start)
            for their, (their_task, their_model, other) in partners.items()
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
    count.compare(
        same,
        f"join {kind}: mine {units} units, arm +{arm_gain}, join +{join_gain:.2f};"
        f" table {shown.get('units')} units, arm +{shown.get('arm_gained')},"
        f" join +{shown.get('join_gained')}",
    )


def compare_units(count: Count, rows: list[dict]) -> None:
    raw, shown = set(count.states), {row["unit"] for row in rows}
    same = bool(raw) and raw == shown and len(rows) == len(shown)
    count.compare(
        same,
        f"units: {len(raw)} state files, {len(rows)} table rows, only in the files"
        f" {sorted(raw - shown)}, only in the table {sorted(shown - raw)}",
    )


def lacks_first_complete(count: Count, row: dict, partners: dict[str, First]) -> bool:
    unit = row["unit"]
    if row["state"] == "lost" or unit not in count.states:
        return False
    state = count.states[unit]
    ready = count.is_ready(state) and not state.get("note")
    absent = ready and row["first_complete"] is None
    return absent or (unit in partners and count.starts.get(unit) != partners[unit])


def compare_partners(count: Count, rows: list[dict], partners: dict[str, First]) -> None:
    for row in rows:
        if lacks_first_complete(count, row, partners):
            text = "a first complete by the files, the table row does not show it"
            count.compare(False, f"{row['unit']}: {text}")


def unit_has_bugs_left(row: dict, partners: dict[str, First]) -> bool:
    first = partners.get(row["unit"])
    return first is not None and len(first[2]) < row["bugs"]


def compare_version_6(count: Count, summary: dict, partners: dict[str, First]) -> None:
    shown = summary["push"]["all"]
    units, first, end, cost = count.chain
    same = (units, first, end) == (shown["units"], shown["first_complete"], shown["end"])
    same = same and abs(cost - shown["extra_usd"]) < TOTAL_GAP
    count.compare(
        same,
        f"push chain: mine {units} units, first {first}, end {end}, {cost:.2f} USD; table"
        f" {shown['units']} units, first {shown['first_complete']}, end {shown['end']},"
        f" {shown['extra_usd']}",
    )
    check = summary["first_complete_check"]
    same = (len(partners), count.bugs_left) == (check["first_completes"], check["with_bugs_left"])
    count.compare(
        same,
        f"first completes with bugs left: mine {count.bugs_left} of {len(partners)};"
        f" table {check['with_bugs_left']} of {check['first_completes']}",
    )


def recount(table: dict, state: Path, runs: Path, say: Callable[[str], None]) -> Count:
    rows, version = table["units"], table["version"]
    assert len(rows) <= UNITS_MAX and version in FOLDERS
    count = Count(raw_states(state, version), runs, say)
    partners = partners_of(count)
    compare_units(count, rows)
    for row in rows:
        if row["unit"] in count.states:
            compare_unit(count, row)
    compare_totals(count, table["summary"]["arms"])
    for kind, arm in JOINS:
        compare_join(count, table, kind, arm, partners)
    compare_partners(count, rows, partners)
    count.bugs_left = sum(unit_has_bugs_left(row, partners) for row in rows)
    if version == 6:
        compare_version_6(count, table["summary"], partners)
    say(f"recount: {count.compared} values compared, {count.differs} differ")
    return count


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mixswarm.nd_recount")
    parser.add_argument("table", type=Path)
    parser.add_argument("--state", type=Path, required=True, help="the folder with nd/")
    parser.add_argument("--runs", type=Path, required=True, help="the folder with 1 folder a job")
    options = parser.parse_args(argv)
    table = json.loads(options.table.read_text())
    if table["version"] not in FOLDERS:
        parser.error(f"the recount reads tables of format 5 and 6, not {table['version']}")
    return int(recount(table, options.state, options.runs, print).differs > 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
