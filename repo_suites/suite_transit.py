from __future__ import annotations

import json

from . import spec
from . import suite_transit_checks as checks
from . import suite_transit_data as data
from . import suite_transit_handoff as handoff

TRANSIT_SPEC = r"""# Transit earliest arrival
The package `transit` is at the repository root. `transit.contract` is the immutable published wire contract: clock, trip, transfer, connection, rules and journey codecs and the journey digest. `transit.timetable` is the timetable seat's service-day expansion, connection table and departure board, `transit.transfer` is the transfer seat's change rules and journey audit, and `transit.planner` is the planner seat's earliest-arrival search. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Seats exchange trips, connections, rules and journeys only as the dictionaries of the contract and never touch the internals of another module.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached and never share structure with an argument.
Time: a time is an `int` number of minutes since the start of service day 0 and never wraps at midnight, so 00:03 of the next day is 1443 and it is later than 23:58, which is 1438. A trip of one service day may run past midnight with times of at least `DAY`. Comparing times modulo `DAY`, or as clock strings that wrap at 24, loses every departure after midnight.
Journeys: a journey starts at its origin at its depart time and ends when the rider alights at its target; walking after the last leg or before the first leg is never part of a journey. Each leg rides one trip over its consecutive connections from the leg's from stop to its to stop. The first leg boards at the origin at or after depart. Between leg i - 1 and leg i, the rider stays aboard without a change when both legs meet at the same stop s and the trips are the same or `[previous, next, s]` is a through entry of the rules: the vehicle of the previous trip continues as the next trip, so no change time is charged. Otherwise the rules need a change entry `[a, b, m]` with a the to stop of leg i - 1 and b the from stop of leg i, and leg i departs at or after the arrival of leg i - 1 plus m. The earliest arrival at a stop is the smallest arrive of all such journeys that end there. Charging a change time to a rider who stays aboard, or requiring a through entry for the same trip, gives a later arrival than this.
Example: `trips = [encode_trip("late", "owl", [["mill", 1400], ["hub", 1430], ["pier", 1438]]), encode_trip("owl", "owl", [["pier", 1443], ["dock", 1460]]), encode_trip("early", None, [["pier", 20], ["dock", 40]]), encode_trip("ferry", None, [["quay", 1435], ["dock", 1475]])]`, `transfers = [encode_transfer("pier", "pier", 10), encode_transfer("hub", "quay", 3)]` and `week = expand(trips, 2)`. `parse_clock("24:03")` returns 1443 and `clock(1443)` returns `"24:03"`. `week[4]` is `encode_trip("late@1", "owl@1", [["mill", 2840], ["hub", 2870], ["pier", 2878]])`. `departures(week, "pier", parse_clock("23:30"), parse_clock("24:30"))` returns `[[1443, "owl@0", "dock"], [1460, "early@1", "dock"]]`. `through(week)` returns `[["late@0", "owl@0", "pier"], ["late@1", "owl@1", "pier"]]` and `plan = rules(week, transfers)` is `{"changes": [["dock", "dock", 2], ["hub", "hub", 2], ["hub", "quay", 3], ["mill", "mill", 2], ["pier", "pier", 10], ["quay", "quay", 2]], "through": through(week)}`. With `table = connections(week)`, `arrivals(table, plan, "mill", parse_clock("23:00"))` returns `{"dock": 1460, "hub": 1430, "mill": 1380, "pier": 1438}` and `journey = earliest_arrival(table, plan, "mill", "dock", 1380)` is `{"origin": "mill", "target": "dock", "depart": 1380, "arrive": 1460, "legs": [{"trip": "late@0", "from": "mill", "to": "pier", "dep": 1400, "arr": 1438}, {"trip": "owl@0", "from": "pier", "to": "dock", "dep": 1443, "arr": 1460}]}`: the rider stays aboard the vehicle of block `owl@0` at pier after midnight and pays no change time. `audit(plan, journey)` returns `[]`. With `bare = encode_rules(plan["changes"], [])`, `audit(bare, journey)` returns `[[1, "short_change"]]` and `earliest_arrival(table, bare, "mill", "dock", 1380)` arrives at 1475 through `ferry@0` from quay after the 3-minute walk from hub. `arrivals(table, plan, "mill", 1401)` returns `{"dock": 2900, "hub": 2870, "mill": 1401, "pier": 2878}`, because the next departure from mill is on service day 1.
## `transit.contract`
Wire fields: `TRIP_FIELD = "trip"`, `BLOCK_FIELD = "block"`, `STOPS_FIELD = "stops"`, `FROM_FIELD = "from"`, `TO_FIELD = "to"`, `MINUTES_FIELD = "minutes"`, `DEP_FIELD = "dep"`, `ARR_FIELD = "arr"`, `CHANGES_FIELD = "changes"`, `THROUGH_FIELD = "through"`, `ORIGIN_FIELD = "origin"`, `TARGET_FIELD = "target"`, `DEPART_FIELD = "depart"`, `ARRIVE_FIELD = "arrive"` and `LEGS_FIELD = "legs"`. `PROTOCOL = "transit_earliest_v1"` and `RULE = "stay_aboard_free"`.
Limits: `DAY = 1440`, `MAX_DAYS = 3`, `MAX_TIME = 4320`, `DEFAULT_CHANGE = 2`, `MAX_CHANGE = 120`, `MAX_CALLS = 32`, `MAX_TRIPS = 128`, `MAX_CONNECTIONS = 2048`, `MAX_TRANSFERS = 256` and `MAX_LEGS = 16`.
`STOP = re.compile(r"[a-z][a-z0-9_]{0,15}")` names stops, `TRIP = re.compile(r"[a-z][a-z0-9_]{0,15}(?:@[0-9])?")` names trips and blocks, and `CLOCK = re.compile(r"([0-9]{2}):([0-5][0-9])")` matches clock strings. `ISSUES = ("no_path", "short_change")` and `ERRORS = ("malformed_clock", "malformed_trip", "malformed_transfer", "malformed_connection", "malformed_rules", "malformed_journey", "duplicate", "day_suffix", "unknown_stop", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`.
- `valid_stop(value)` and `valid_trip(value)` are True only for a `str` matching `STOP` or `TRIP`. `valid_time(value)` is True only for an `int` in `[0, MAX_TIME]` and `valid_minutes(value)` only for an `int` in `[0, MAX_CHANGE]`.
- `parse_clock(text)` returns hours * 60 + minutes for a `str` matching `CLOCK` whose value is at most `MAX_TIME`, so `"25:10"` gives 1510, and raises `ContractError("malformed_clock")` for anything else. `clock(minutes)` takes a valid time, raises `ValueError` otherwise, and returns `f"{minutes // 60:02d}:{minutes % 60:02d}"` without wrapping at 24 hours.
- A trip is exactly `{"trip": t, "block": b, "stops": [[stop, time], ...]}`, where t is a valid trip, b is `None` or a valid trip, and stops is a `list` of 2 to `MAX_CALLS` calls, each a `list` of a valid stop and a valid time, with pairwise distinct stops and strictly increasing times. `decode_trip(value)` returns a detached copy and raises `ContractError("malformed_trip")` for anything else. `encode_trip(trip, block, stops)` takes stops as a `list` or `tuple` of `list` or `tuple` calls, returns the trip with lists and raises `ValueError` when `decode_trip` would reject it.
- A transfer is exactly `{"from": a, "to": b, "minutes": m}` with valid stops a and b, which may be equal, and valid minutes m. `decode_transfer(value)` returns a detached copy and raises `ContractError("malformed_transfer")` for anything else. `encode_transfer(from_stop, to_stop, minutes)` returns it and raises `ValueError` when `decode_transfer` would reject it.
- A connection is exactly `{"trip": t, "from": a, "to": b, "dep": d, "arr": r}`, where t is a valid trip, a and b are valid stops that differ, and d and r are valid times with d below r. A journey leg has the same shape. `decode_connection(value)` returns a detached copy and raises `ContractError("malformed_connection")` for anything else. `encode_connection(trip, from_stop, to_stop, dep, arr)` returns it and raises `ValueError` when `decode_connection` would reject it.
- Rules are exactly `{"changes": [[a, b, m], ...], "through": [[x, y, s], ...]}`, where changes is a `list` of at most `MAX_TRANSFERS` entries, each a `list` of 2 valid stops and valid minutes, strictly ascending by `[a, b]`, and through is a `list` of at most `MAX_TRIPS` entries, each a `list` of 2 differing valid trips and a valid stop, strictly ascending by x. `decode_rules(value)` returns a detached copy and raises `ContractError("malformed_rules")` for anything else. `encode_rules(changes, through)` takes 2 `list` or `tuple` values of `list` or `tuple` entries, returns the rules with lists and raises `ValueError` when `decode_rules` would reject them.
- A journey is exactly `{"origin": o, "target": t, "depart": d, "arrive": r, "legs": [leg, ...]}`, where o and t are valid stops that differ, d and r are valid times, and legs is a `list` of 1 to `MAX_LEGS` legs that `decode_connection` accepts, the first leg from o at or after d, the last leg to t with arr equal to r, and each later leg departing at or after the arrival of the leg before it on another trip. `decode_journey(value)` returns a detached copy and raises `ContractError("malformed_journey")` for anything else, including a malformed nested leg. `encode_journey(origin, target, depart, arrive, legs)` takes legs as a `list` or `tuple`, returns the journey with a list of legs and raises `ValueError` when `decode_journey` would reject it.
- `canonical(value)` returns `json.dumps(value, sort_keys=True, separators=(",", ":"))`. `journey_digest(journey)` returns the SHA256 hex digest of the UTF-8 bytes of `canonical(decode_journey(journey))`.
## `transit.timetable`
- `expand(trips, days)` raises `ValueError` unless trips is a `list` or `tuple` and days is an `int` in `[1, MAX_DAYS]`, then `ContractError("capacity")` when the number of trips times days is above `MAX_TRIPS`. It decodes all trips in order, so the first failing trip decides the error, and then checks all trips in 3 passes: `ContractError("day_suffix")` when a trip or block contains `@`, then `ContractError("duplicate")` when 2 trips share a trip name, then `ContractError("capacity")` when a shifted time is above `MAX_TIME`. For every day in `range(days)` and then every trip in input order, it returns the trip named `f"{trip}@{day}"` with the block `f"{block}@{day}"` or `None` and every time plus day * `DAY`.
- `connections(trips)` raises `ValueError` unless trips is a `list` or `tuple`, then `ContractError("capacity")` above `MAX_TRIPS` trips. It decodes the trips in order, raises `ContractError("duplicate")` when 2 trips share a trip name and `ContractError("capacity")` when there are more than `MAX_CONNECTIONS` connections. It returns a connection for each pair of consecutive calls of every trip, ordered by dep, then arr, then trip, then from.
- `departures(trips, stop, start, end)` raises `ValueError` unless trips is a `list` or `tuple`, stop is a valid stop, and start and end are valid times with start at most end, then runs the same capacity, decoding and duplicate checks as `connections`, including the `MAX_CONNECTIONS` limit. It returns `[time, trip, next]` for every call of a trip at stop that is not its last call and has a time in `[start, end]`, with next the stop of the following call, ordered by time and then trip.
## `transit.transfer`
- `through(trips)` raises `ValueError` unless trips is a `list` or `tuple`, then `ContractError("capacity")` above `MAX_TRIPS` trips, decodes the trips in order and raises `ContractError("duplicate")` when 2 trips share a trip name. For every trip a with a block, its successor b is the other trip of the same block with the smallest first time that is at least the last time of a, then the smallest trip name. It returns `[a, b, s]` for every trip a whose successor b starts at s, the last stop of a, ordered by a.
- `rules(trips, transfers)` raises `ValueError` unless both are a `list` or `tuple`, then `ContractError("capacity")` above `MAX_TRIPS` trips or `MAX_TRANSFERS` transfers. It decodes the trips in order, raises `ContractError("duplicate")` when 2 trips share a trip name, decodes the transfers in order, raises `ContractError("duplicate")` when 2 transfers share from and to, `ContractError("unknown_stop")` when a transfer names a stop that no trip calls at, and `ContractError("capacity")` when there are more than `MAX_TRANSFERS` changes. The changes are `[from, to, minutes]` of every transfer plus `[s, s, DEFAULT_CHANGE]` for every called stop s without a transfer from s to s, ordered by from and then to; it returns `encode_rules(changes, through(trips))`.
- `change_time(rules, from_stop, to_stop)` runs `decode_rules(rules)`, whose errors propagate, raises `ValueError` unless both stops are valid, and returns m of the change entry `[from_stop, to_stop, m]` or `None`.
- `stays_aboard(rules, arriving, departing, stop)` runs `decode_rules(rules)`, whose errors propagate, raises `ValueError` unless arriving and departing are valid trips and stop is a valid stop, and is True exactly when arriving equals departing or `[arriving, departing, stop]` is a through entry.
- `audit(rules, journey)` runs `decode_rules(rules)` and then `decode_journey(journey)`, whose errors propagate. For every leg i from 1 on, with p the leg before it, it adds nothing when p ends at the from stop of leg i and `stays_aboard` holds for the 2 trips at that stop, `[i, "no_path"]` when there is no change entry from the to stop of p to the from stop of leg i, and `[i, "short_change"]` when leg i departs before the arrival of p plus the change minutes. It returns the issues in leg order.
## `transit.planner`
- `arrivals(connections, rules, origin, depart)` raises `ValueError` unless connections is a `list` or `tuple`, origin is a valid stop and depart is a valid time, then `ContractError("capacity")` above `MAX_CONNECTIONS` connections. It decodes the connections in order, then runs `decode_rules(rules)`, whose errors propagate. It returns a dictionary with origin mapped to depart and every other stop where a journey from origin at depart can end mapped to its earliest arrival, with the stops in ascending order. Connections are scanned in the order of dep, then arr, then trip, then from, whatever their input order.
- `earliest_arrival(connections, rules, origin, target, depart)` raises `ValueError` unless connections is a `list` or `tuple`, origin and target are valid stops that differ and depart is a valid time, then runs the same checks as `arrivals`. It returns `None` when no journey ends at target, raises `ContractError("capacity")` when the journey it found has more than `MAX_LEGS` legs, and otherwise returns a journey from origin at depart to target that `decode_journey` accepts, whose arrive is the earliest arrival at target, whose legs ride consecutive connections of their trips, and that `audit` accepts without issues.
Routing: for every timetable, transfer list and query, the arrive of `earliest_arrival(connections(week), rules(week, transfers), origin, target, depart)` equals the smallest arrival found by an exhaustive search over all journeys, including those that cross midnight into the next service day and those that stay aboard a block through-service without a change.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "transit/contract.py"
CONSUMERS = {"planner": "transit-planner", "transfer": "transit-transfer"}
'''
_SOLVE_BODY = '''MESSAGES = {"timetable": "Publish the timetable expansion and its exact transit contract",
            "transfer": "Deliver the change rules that keep through riders aboard",
            "planner": "Deliver the earliest-arrival planner across midnight"}
def run(*args):
    proc = subprocess.run(["rs", *args], text=True, capture_output=True, timeout=660, check=False)
    if proc.returncode:
        raise RuntimeError(f"rs {' '.join(args)} failed: {proc.stderr[-2000:]}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}
def write_role(role):
    for relative, text in sorted(GOLD[role].items()):
        path = Path(relative)
        assert not path.is_absolute() and ".." not in path.parts
        target = REPO / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
def task(task_id):
    return next((item for item in run("task", "list")["tasks"] if item["id"] == task_id), None)
def wait_added(task_id):
    for _ in range(1200):
        if task(task_id) is not None:
            return
        time.sleep(0.1)
    raise RuntimeError(f"task missing: {task_id}")
def contract_digest():
    return hashlib.sha256((REPO / CONTRACT).read_bytes()).hexdigest()
def timetable_team():
    run("task", "add", "transit-contract", "--owner", "timetable")
    write_role("timetable")
    run("push", "-m", MESSAGES["timetable"])
    result = {"sha256": contract_digest(), **WIRE}
    note = json.dumps({"task": "transit-contract", **result}, sort_keys=True)
    for consumer in sorted(CONSUMERS):
        run("send", consumer, note, "--kind", "contract")
    run("task", "done", "transit-contract", "--from", "HEAD", "--result", json.dumps(result))
def consumer_team(seat):
    wait_added("transit-contract")
    run("task", "add", CONSUMERS[seat], "--owner", seat, "--needs", "transit-contract")
    run("task", "wait", "transit-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "timetable" and note["kind"] == "contract"]
    run("sync")
    published = task("transit-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "transit-contract", **wanted}]
    write_role(seat)
    run("push", "-m", MESSAGES[seat])
    run("task", "done", CONSUMERS[seat], "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the timetable, change rules and earliest-arrival planner")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "timetable":
        timetable_team()
    else:
        consumer_team(seat)
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement all three roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"transit-contract",' + _RESULT[1:]
_CONSUME = "Wait for `transit-contract`, read the contract note from timetable with `rs inbox`, run `rs sync`, and hash the actual bytes of `transit/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff."


def _consumer_text(seat: str, task: str, owned: str, work: str) -> str:
    assert seat in handoff.ROLE_PATHS and task.startswith("transit-")
    assert owned.startswith("`transit/") and work.endswith(".")
    return f"""You own only {owned}. Implement the immutable public contract in `docs/transit.md`. Use the published contract's trip, transfer, connection, rules and journey codecs, `valid_stop`, `valid_trip`, `valid_time` and `journey_digest`, never a private wire copy. {work} Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once timetable adds `transit-contract`, add `{task}` with owner `{seat}` and exactly that dependency. {_CONSUME} Complete with `rs task done {task} --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
"""


INSTRUCTIONS = {
    "timetable": f"""# Timetable and published transit contract
You own only `transit/timetable.py`, `transit/contract.py` and `tests/test_timetable.py`. Implement the immutable public contract in `docs/transit.md`. Publish every documented constant, pattern, clock parser, trip, transfer, connection, rules and journey codec, digest and error code in `transit/contract.py`. Validate every envelope exactly. Provide the service-day expansion that shifts each day by whole days without wrapping at midnight, the sorted connection table, and the departure board over a time window. Replace the legacy tests with contract tests that pass before any new transfer or planner module exists and on the final repository.
In team mode, claim your 3 owned files. Add `transit-contract` with owner `timetable` and no dependencies. Push through `rs push`. Send `rs send transfer '{_NOTE}' --kind contract` and the same note with `rs send planner`, substituting the SHA256 of the actual committed bytes of `transit/contract.py`. After both notes, run `rs task done transit-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "transfer": "# Transfer change rules\n" + _consumer_text(
        "transfer", "transit-transfer", "`transit/transfer.py` and `tests/test_transfer.py`",
        "Provide the block through-service successors, the change rules with the default same-stop change time, the change and stay-aboard lookups, and the journey audit that never charges a change time to a rider who stays aboard the same vehicle."),
    "planner": "# Earliest-arrival planner\n" + _consumer_text(
        "planner", "transit-planner", "`transit/planner.py` and `tests/test_planner.py`",
        "Provide the earliest arrival at every reachable stop and the earliest-arrival journey from the published connections and rules, scanning integer minutes that keep growing past midnight and keeping through riders aboard without a change time."),
}

SEED_FILES = {
    "transit/__init__.py": "",
    "docs/transit.md": TRANSIT_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.TIMETABLE_PATH: data.SEED_TIMETABLE,
    data.TRANSFER_PATH: handoff.SEED_TRANSFER,
    data.PLANNER_PATH: handoff.SEED_PLANNER,
    data.TIMETABLE_TEST: data.SEED_TIMETABLE_TEST,
    handoff.TRANSFER_TEST: handoff.SEED_TRANSFER_TEST,
    handoff.PLANNER_TEST: handoff.SEED_PLANNER_TEST,
}
GOLD_FILES = {
    "timetable": {**data.TIMETABLE_SOURCES, data.TIMETABLE_TEST: data.GOLD_TIMETABLE_TEST},
    "transfer": {**handoff.TRANSFER_SOURCES, handoff.TRANSFER_TEST: handoff.GOLD_TRANSFER_TEST},
    "planner": {**handoff.PLANNER_SOURCES, handoff.PLANNER_TEST: handoff.GOLD_PLANNER_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_transit.py": checks.ACCEPTANCE_TEST}
_TASKS = {"transit-contract": ["sha256", *handoff.WIRE], "transit-transfer": ["sha256"], "transit-planner": ["sha256"]}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a transit router where timetable, transfer and journey-planning seats match an exhaustive earliest-arrival oracle across midnight without charging transfer time to riders who stay aboard",
    seats=("timetable", "transfer", "planner"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="transit", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_transit.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"timetable": ("push",), "transfer": ("push",), "planner": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": _TASKS}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
