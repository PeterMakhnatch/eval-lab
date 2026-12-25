import argparse
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from mixswarm.nd_rules import LOG_LINES_MAX, TRIES_MAX

PRICE = {"claude-sonnet-5-6": (2.0, 0.10, 10.0), "claude-opus-5-6": (4.0, 0.20, 20.0)}
NEW_CHAT = ("fresh", "freshtold", "swap")
END_ARM = {2: "keep2", 3: "keeptold", 5: "toldfirst"}
FOLDERS = {5: ("nd",), 6: ("nd", "nd-push")}
PUSH_GRADES_MAX = 5
ENDINGS = ("done", "cap", "quit")
TOKENS = ("input_tokens", "cached_tokens", "output_tokens")
STEP_KEYS = ("repaired", "gained", "lost")
STEPS = {
    2: ("base", "grade", "grade2", "fresh", "swap"),
    3: ("base", "grade", "grade2", "fresh", "freshtold", "swap"),
    5: ("base", "grade"),
    6: ("base", "grade", "grade2", "grade3", "grade4", "grade5"),
}
ARMS = ("keep", "keep2", "keeptold", "toldfirst", "fresh", "freshtold", "swap")
CHATS = ("base", *NEW_CHAT)
NO_COMPLETE = "the chat ended before a first complete"
LOG = "nextdollar.log"
TRY = re.compile(
    r"\S+ \S+ \[(\S+)-([a-z]+\d?)\] try (\d+) exit \S+ quota \S+ (counted|NOT A MEASUREMENT):"
)
JOINS = (("same_model", "fresh"), ("other_model", "swap"))
UNITS_MAX = 200
UNIT_USD_GAP = 0.00011
TOTAL_GAP = 0.0006
RECORD, EVALUATION = "swarm-record.json", "eval.json"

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
    gains: dict[str, dict[str, int]] = field(default_factory=dict)
    bugs_left: int = 0
    chain: list = field(default_factory=lambda: [0, 0, 0, 0.0])
    given_up: dict[str, set[str]] = field(default_factory=dict)
    fates: dict[str, str] = field(default_factory=dict)

    def note(self, same: bool) -> None:
        assert 0 <= self.differs <= self.compared
        self.compared += 1
        self.differs += not same

    def compare(self, same: bool, text: str) -> None:
        self.note(same)
        self.say(f"{'equal  ' if same else 'DIFFERS'} {text}")

    def add(self, total: list, values: tuple[int, int, int], cost: float) -> None:
        assert len(total) == len(values) + 1
        for place, value in enumerate((*values, round(cost, 4))):
            total[place] += value

    def has(self, value: object, kind: str) -> bool:
        named = isinstance(value, str) and ":" not in value
        return named and (self.runs / str(value) / kind).is_file()

    def is_pulled(self, value: object) -> bool:
        return self.has(value, RECORD)

    def is_job(self, value: object) -> bool:
        return self.has(value, RECORD) and self.has(value, EVALUATION)

    def repaired(self, job: str) -> set[int]:
        verdict = json.loads((self.runs / job / EVALUATION).read_text())
        return {place + 1 for place, row in enumerate(verdict["subtasks"]) if row["resolved"]}

    def record(self, job: str) -> dict:
        return json.loads((self.runs / job / RECORD).read_text())

    def seat(self, job: str) -> dict:
        return self.record(job)["seats"][0]

    def is_ready(self, state: dict) -> bool:
        return self.is_job(state.get("grade")) and self.is_job(state.get("base"))

    def is_valid(self, job: str) -> bool:
        verdict = json.loads((self.runs / job / EVALUATION).read_text())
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


def given_up_steps(state: Path) -> dict[str, set[str]]:
    path, last = state / LOG, {}
    lines = path.read_text(errors="replace").splitlines() if path.is_file() else []
    assert len(lines) <= LOG_LINES_MAX, f"{path} has too many lines"
    for line in lines:
        found = TRY.match(line)
        if found:
            last[found[1], found[2]] = found[4] != "counted" and int(found[3]) >= TRIES_MAX
    steps: dict[str, set[str]] = {}
    for (unit, step), lost in last.items():
        if lost:
            steps.setdefault(unit, set()).add(step)
    return steps


def main_steps_given_up(count: Count, unit: str, state: dict) -> set[str]:
    steps = count.given_up.get(unit, set()) & set(STEPS[state.get("design", 2)])
    return steps - set(state)


def note_half_jobs(count: Count) -> None:
    for unit, state in count.states.items():
        for value in state.values():
            halves = [count.has(value, kind) for kind in (RECORD, EVALUATION)]
            if any(halves) and not all(halves):
                absent = EVALUATION if halves[0] else RECORD
                count.say(f"note    {unit}: the job {value} has no {absent}, so it is not counted")


def told_was_false(count: Count, state: dict, completes: list[dict]) -> bool:
    design, first = state.get("design", 2), state["grade"]
    bugs = len(json.loads((count.runs / first / EVALUATION).read_text())["subtasks"])
    if design == 2:
        return False
    if len(count.repaired(first)) == bugs:
        return True
    second = design == 3 and len(completes) > 1 and completes[1]["nudged"]
    second = second and count.is_job(state.get("grade2"))
    return second and len(count.repaired(state["grade2"])) == bugs


def has_lost_patch(state: dict) -> bool:
    design = state.get("design", 2)
    lost = [step for step, text in state.items() if str(text).startswith("lost:")]
    return design != 5 and any(step in STEPS[design] for step in lost)


def is_bad(count: Count, unit: str, state: dict) -> bool:
    pulled = {step: state[step] for step in STEPS[state.get("design", 2)] if step in state}
    pulled = {step: job for step, job in pulled.items() if count.is_pulled(job)}
    bad = any(not count.is_job(job) or not count.is_valid(job) for job in pulled.values())
    chats = [count.seat(job) for step, job in pulled.items() if step in CHATS]
    bad = bad or not all(map(has_counts, chats))
    return bad or bool(main_steps_given_up(count, unit, state))


def other_message(count: Count, state: dict) -> bool:
    if not count.is_pulled(state.get("base")):
        return False
    record = count.record(state["base"])
    texts = [moment.get("nudge_text") for moment in record["seats"][0]["completes"]]
    kind = record["options"].get("nudge_kind", "told")
    return kind != "told" or any(text in ("demand", "claim") for text in texts)


def raw_fate(count: Count, unit: str, state: dict) -> str:
    if is_bad(count, unit, state) or other_message(count, state):
        return "lost"
    if not count.is_pulled(state.get("base")):
        return "running"
    if state.get("note"):
        return "no first complete" if state["note"] == NO_COMPLETE else "lost"
    completes, design = count.seat(state["base"])["completes"], state.get("design", 2)
    if has_lost_patch(state):
        return "lost"
    if not count.is_ready(state):
        return "running"
    if told_was_false(count, state, completes):
        return "lost"
    needed = [step for step in STEPS[design] if not str(state.get(step)).startswith("none:")]
    if design == 6:
        needed = needed[: len(completes) + 1]
    whole = all(count.is_job(state.get(step)) for step in needed)
    return "complete" if whole else "running"


def has_counts(seat: dict) -> bool:
    parts = [seat["tokens"], *(moment["tokens"] for moment in seat.get("completes") or [])]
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
        if number <= len(completes) and count.is_job(grade):
            after = count.repaired(str(grade))
        elif number == len(ends) and number > min(len(completes), PUSH_GRADES_MAX):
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
    if count.fates[row["unit"]] == "complete":
        total = count.sums.setdefault(arm, [0, 0, 0, 0.0])
        count.add(total, (1, len(gained), len(lost)), cost)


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
    if count.fates[row["unit"]] == "complete":
        told = [start, *(set(step["repaired"]) for step in mine)]
        true = [len(bugs) < row["bugs"] for bugs in told]
        counted = mine[: true.index(False)] if False in true else mine
        end = counted[-1]["repaired"] if counted else start
        cost = sum(round(step["usd"], 4) for step in counted)
        count.add(count.chain, (1, len(start), len(end)), cost)


def compare_unit(count: Count, row: dict) -> None:
    unit, state, first = row["unit"], count.states[row["unit"]], row["first_complete"]
    fate = count.fates[unit]
    count.note(row["state"] == fate)
    if row["state"] != fate:
        count.say(f"DIFFERS {unit}: the raw files say {fate}, the table says {row['state']}")
    if not count.is_ready(state) or state.get("note") or (first is None and fate == "lost"):
        return
    start, at_first, arms = unit_arms(count, state)
    count.starts[row["unit"]] = (row["task"], row["base_model"], start)
    if state.get("design") == 6:
        compare_push(count, row, state, start)
    same = first is not None and sorted(start) == first["repaired"]
    same = same and abs(at_first - first["usd"]) < UNIT_USD_GAP
    count.note(same)
    if not same:
        count.say(
            f"DIFFERS {unit} first complete: mine {sorted(start)} {at_first:.4f}, table {first}"
        )
    count.gains[unit] = {arm: len(gained) for arm, (gained, _, _) in arms.items()}
    for arm, mine in arms.items():
        compare_arm(count, row, arm, mine)


def compare_totals(count: Count, arms: dict) -> None:
    for arm in ARMS:
        units, gained, lost, cost = count.sums.get(arm, [0, 0, 0, 0.0])
        shown = arms.get(arm) or {}
        same = (units, gained, lost) == tuple(shown.get(key) for key in ("units", "gained", "lost"))
        same = same and abs(cost - (shown.get("extra_usd") or 0)) < TOTAL_GAP
        count.note(same)
        count.say(
            f"{'equal  ' if same else 'DIFFERS'} arm {arm}: mine {units} units +{gained} -{lost}"
            f" {cost:.2f} USD; table {shown.get('units')} units +{shown.get('gained')}"
            f" -{shown.get('lost')} {shown.get('extra_usd')}"
        )


def compare_join(count: Count, summary: dict, kind: str, arm: str, partners: dict) -> None:
    units, arm_gain, join_gain = 0, 0, 0.0
    for name, gains in count.gains.items():
        if count.fates[name] != "complete" or arm not in gains:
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
            units, arm_gain = units + 1, arm_gain + gains[arm]
            join_gain += sum(others) / len(others)
    shown = summary.get("join", {}).get(kind) or {}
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
    count = Count(raw_states(state, version), runs, say, given_up=given_up_steps(state))
    count.fates = {unit: raw_fate(count, unit, found) for unit, found in count.states.items()}
    note_half_jobs(count)
    partners = partners_of(count)
    compare_units(count, rows)
    for row in rows:
        if row["unit"] in count.states:
            compare_unit(count, row)
    compare_totals(count, table["summary"]["arms"])
    for kind, arm in JOINS:
        compare_join(count, table["summary"], kind, arm, partners)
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
