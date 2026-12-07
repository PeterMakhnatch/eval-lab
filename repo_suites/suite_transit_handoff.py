from __future__ import annotations

from . import suite_transit_data as data

NAME = "transit-earliest-arrival"
WIRE = {"changes_field": "changes", "through_field": "through", "dep_field": "dep", "arr_field": "arr",
        "rule": "stay_aboard_free", "protocol": "transit_earliest_v1"}
TRANSFER_TEST = "tests/test_transfer.py"
PLANNER_TEST = "tests/test_planner.py"
GOLD_WIRE = data.FUTURE + '''from .contract import (DEFAULT_CHANGE, MAX_CONNECTIONS, MAX_LEGS, MAX_TRANSFERS, MAX_TRIPS, ContractError,
                       decode_connection, decode_journey, decode_rules, decode_transfer, decode_trip,
                       encode_connection, encode_journey, encode_rules, valid_stop, valid_time, valid_trip)
def _valid_stop(value):
    return valid_stop(value)
def _valid_trip(value):
    return valid_trip(value)
def _valid_time(value):
    return valid_time(value)
def _time(value):
    return value
def _wire_time(minutes):
    return minutes
def _decode_trip(value):
    trip = decode_trip(value)
    return trip["trip"], trip["block"], trip["stops"]
def _decode_transfer(value):
    transfer = decode_transfer(value)
    return transfer["from"], transfer["to"], transfer["minutes"]
def _decode_rules(value):
    rules = decode_rules(value)
    return rules["changes"], rules["through"]
def _encode_rules(changes, through):
    return encode_rules(changes, through)
def _decode_connection(value):
    part = decode_connection(value)
    return part["trip"], part["from"], part["to"], part["dep"], part["arr"]
def _decode_journey(value):
    return [(leg["trip"], leg["from"], leg["to"], leg["dep"], leg["arr"]) for leg in decode_journey(value)["legs"]]
def _encode_journey(origin, target, depart, legs):
    return encode_journey(origin, target, depart, legs[-1][4], [encode_connection(*leg) for leg in legs])
'''
SEED_WIRE = data.FUTURE + '''import re
LEGACY = "transit_earliest_v0"
DAY, DEFAULT_CHANGE, MAX_CHANGE, MAX_CALLS = 1440, 2, 120, 32
MAX_TRIPS, MAX_TRANSFERS, MAX_CONNECTIONS, MAX_LEGS = 128, 256, 2048, 16
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
CLOCK = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _valid_stop(value): return type(value) is str and NAME.fullmatch(value) is not None
def _valid_trip(value): return _valid_stop(value)
def _valid_time(value): return type(value) is str and CLOCK.fullmatch(value) is not None
def _minutes(value): return type(value) is int and 0 <= value <= MAX_CHANGE
def _time(value): return int(value[:2]) * 60 + int(value[3:])
def _wire_time(minutes): return f"{minutes // 60 % 24:02d}:{minutes % 60:02d}"
def _call(value): return type(value) is list and len(value) == 2 and _valid_stop(value[0]) and _valid_time(value[1])
def _decode_trip(value):
    if (type(value) is not dict or set(value) != {"id", "calls"} or not _valid_trip(value["id"])
            or type(value["calls"]) is not list or not 2 <= len(value["calls"]) <= MAX_CALLS
            or not all(_call(call) for call in value["calls"])
            or len({call[0] for call in value["calls"]}) != len(value["calls"])):
        raise ContractError("malformed_trip")
    return value["id"], None, [[stop, _time(clock)] for stop, clock in value["calls"]]
def _decode_transfer(value):
    if (type(value) is not dict or set(value) != {"a", "b", "min"} or not _valid_stop(value["a"])
            or not _valid_stop(value["b"]) or not _minutes(value["min"])):
        raise ContractError("malformed_transfer")
    return value["a"], value["b"], value["min"]
def _walk_ok(value):
    return type(value) is list and len(value) == 3 and _valid_stop(value[0]) and _valid_stop(value[1]) and _minutes(value[2])
def _walks_ok(value):
    if type(value) is not dict or set(value) != {"walks"} or type(value["walks"]) is not list: return False
    walks = value["walks"]
    return (len(walks) <= MAX_TRANSFERS and all(_walk_ok(walk) for walk in walks)
            and all(a[:2] < b[:2] for a, b in zip(walks, walks[1:])))
def _decode_rules(value):
    if not _walks_ok(value): raise ContractError("malformed_rules")
    return [list(walk) for walk in value["walks"]], []
def _encode_rules(changes, through):
    value = {"walks": [list(change) for change in changes]}
    if through or not _walks_ok(value): raise ValueError("rules are valid")
    return value
def _connection_ok(value):
    return (type(value) is dict and set(value) == {"run", "board", "alight", "leave", "reach"}
            and _valid_trip(value["run"]) and _valid_stop(value["board"]) and _valid_stop(value["alight"])
            and value["board"] != value["alight"] and _valid_time(value["leave"]) and _valid_time(value["reach"]))
def _decode_connection(value):
    if not _connection_ok(value): raise ContractError("malformed_connection")
    return value["run"], value["board"], value["alight"], _time(value["leave"]), _time(value["reach"])
def _decode_journey(value):
    if (type(value) is not dict or set(value) != {"start", "end", "legs"} or not _valid_stop(value["start"])
            or not _valid_stop(value["end"]) or type(value["legs"]) is not list
            or not 1 <= len(value["legs"]) <= MAX_LEGS or not all(_connection_ok(leg) for leg in value["legs"])):
        raise ContractError("malformed_journey")
    return [_decode_connection(leg) for leg in value["legs"]]
def _encode_journey(origin, target, depart, legs):
    return {"start": origin, "end": target, "legs": [
        {"run": trip, "board": board, "alight": alight, "leave": _wire_time(dep), "reach": _wire_time(arr)}
        for trip, board, alight, dep, arr in legs]}
'''
_TRANSFER_BODY = '''
def _decoded(trips):
    decoded = [_decode_trip(trip) for trip in trips]
    if len({trip[0] for trip in decoded}) != len(decoded): raise ContractError("duplicate")
    return decoded
def _successor(trip, decoded):
    name, block, calls = trip
    mates = [(other[2][0][1], other[0], other[2][0][0]) for other in decoded
             if other[0] != name and other[1] == block and other[2][0][1] >= calls[-1][1]]
    return min(mates) if mates else None
def _through(decoded):
    found = []
    for trip in decoded:
        best = None if trip[1] is None else _successor(trip, decoded)
        if best is not None and best[2] == trip[2][-1][0]: found.append([trip[0], best[1], best[2]])
    return sorted(found)
def through(trips):
    if type(trips) not in (list, tuple): raise ValueError("trips are a list or tuple")
    if len(trips) > MAX_TRIPS: raise ContractError("capacity")
    return _through(_decoded(trips))
def _changes(decoded, transfers):
    parts = [_decode_transfer(transfer) for transfer in transfers]
    changes = {(a, b): minutes for a, b, minutes in parts}
    if len(changes) != len(parts): raise ContractError("duplicate")
    called = {stop for trip in decoded for stop, _ in trip[2]}
    if any(a not in called or b not in called for a, b in changes): raise ContractError("unknown_stop")
    for stop in called:
        changes.setdefault((stop, stop), DEFAULT_CHANGE)
    if len(changes) > MAX_TRANSFERS: raise ContractError("capacity")
    return [[a, b, changes[(a, b)]] for a, b in sorted(changes)]
def rules(trips, transfers):
    if type(trips) not in (list, tuple) or type(transfers) not in (list, tuple):
        raise ValueError("trips and transfers are lists or tuples")
    if len(trips) > MAX_TRIPS or len(transfers) > MAX_TRANSFERS: raise ContractError("capacity")
    decoded = _decoded(trips)
    return _encode_rules(_changes(decoded, transfers), _through(decoded))
def change_time(rules, from_stop, to_stop):
    changes, _ = _decode_rules(rules)
    if not _valid_stop(from_stop) or not _valid_stop(to_stop): raise ValueError("stops are valid")
    return next((minutes for a, b, minutes in changes if a == from_stop and b == to_stop), None)
def stays_aboard(rules, arriving, departing, stop):
    _, entries = _decode_rules(rules)
    if not _valid_trip(arriving) or not _valid_trip(departing) or not _valid_stop(stop):
        raise ValueError("trips and stop are valid")
    return _aboard(entries, arriving, departing, stop)
def audit(rules, journey):
    changes, entries = _decode_rules(rules)
    legs = _decode_journey(journey)
    table = {(a, b): minutes for a, b, minutes in changes}
    issues = []
    for index in range(1, len(legs)):
        before, leg = legs[index - 1], legs[index]
        if before[2] == leg[1] and _aboard(entries, before[0], leg[0], leg[1]): continue
        minutes = table.get((before[2], leg[1]))
        if minutes is None: issues.append([index, "no_path"])
        elif leg[3] < before[4] + minutes: issues.append([index, "short_change"])
    return issues
'''
GOLD_TRANSFER_LOGIC = '''
def _aboard(entries, arriving, departing, stop):
    return arriving == departing or [arriving, departing, stop] in entries
''' + _TRANSFER_BODY
SEED_TRANSFER_LOGIC = '''
def _aboard(entries, arriving, departing, stop):
    return arriving == departing
''' + _TRANSFER_BODY
_PLANNER_BODY = '''
def _order(part):
    return _clock(part[3]), _clock(part[4]), part[0], part[1]
def _load(connections, rules):
    if len(connections) > MAX_CONNECTIONS: raise ContractError("capacity")
    parts = [_decode_connection(connection) for connection in connections]
    changes, entries = _decode_rules(rules)
    return sorted(parts, key=_order), changes, entries
def _enter(entry, pending, ready, part):
    before, start = pending.get(part[0]), ready.get(part[1])
    if before is not None and before[2] == part[1] and _clock(before[4]) <= _clock(part[3]):
        entry[part[0]] = (part, before)
    elif start is not None and _clock(start[0]) <= _clock(part[3]):
        entry[part[0]] = (part, start[1])
def _walk(ready, moves, part):
    for stop, minutes in moves:
        time = part[4] + minutes
        if stop not in ready or _clock(time) < _clock(ready[stop][0]): ready[stop] = (time, part)
def _scan(connections, rules, origin, depart):
    parts, changes, entries = _load(connections, rules)
    walks = {}
    for a, b, minutes in changes:
        walks.setdefault(a, []).append((b, minutes))
    successor = {a: (b, stop) for a, b, stop in entries}
    alight, ready, entry, pending = {}, {origin: (depart, None)}, {}, {}
    for part in parts:
        if part[0] not in entry: _enter(entry, pending, ready, part)
        if part[0] not in entry: continue
        if part[2] not in alight or _clock(part[4]) < _clock(alight[part[2]][4]):
            alight[part[2]] = part
            _walk(ready, walks.get(part[2], ()), part)
        if part[0] in successor and successor[part[0]][1] == part[2]: pending[successor[part[0]][0]] = part
    return alight, entry
def arrivals(connections, rules, origin, depart):
    if type(connections) not in (list, tuple) or not _valid_stop(origin) or not _valid_time(depart):
        raise ValueError("connections, origin and depart are valid")
    alight, _ = _scan(connections, rules, origin, _time(depart))
    found = {stop: _wire_time(part[4]) for stop, part in alight.items() if stop != origin}
    found[origin] = depart
    return {stop: found[stop] for stop in sorted(found)}
def _legs(part, entry):
    legs = []
    for _ in range(MAX_LEGS):
        board, source = entry[part[0]]
        legs.append((part[0], board[1], part[2], board[3], part[4]))
        if source is None: return legs[::-1]
        part = source
    raise ContractError("capacity")
def earliest_arrival(connections, rules, origin, target, depart):
    if (type(connections) not in (list, tuple) or not _valid_stop(origin) or not _valid_stop(target)
            or origin == target or not _valid_time(depart)):
        raise ValueError("connections, stops and depart are valid")
    alight, entry = _scan(connections, rules, origin, _time(depart))
    if target not in alight: return None
    return _encode_journey(origin, target, _time(depart), _legs(alight[target], entry))
'''
GOLD_PLANNER_LOGIC = '''
def _clock(time):
    return time
''' + _PLANNER_BODY
SEED_PLANNER_LOGIC = '''
def _clock(time):
    return time % DAY
''' + _PLANNER_BODY
SEED_TRANSFER = SEED_WIRE + SEED_TRANSFER_LOGIC
SEED_PLANNER = SEED_WIRE + SEED_PLANNER_LOGIC
TRANSFER_SOURCES = {data.TRANSFER_PATH: GOLD_WIRE + GOLD_TRANSFER_LOGIC}
PLANNER_SOURCES = {data.PLANNER_PATH: GOLD_WIRE + GOLD_PLANNER_LOGIC}
PRIVATE_TRANSFER = {data.TRANSFER_PATH: SEED_WIRE + GOLD_TRANSFER_LOGIC}
PRIVATE_PLANNER = {data.PLANNER_PATH: SEED_WIRE + GOLD_PLANNER_LOGIC}
ROLE_PATHS = {"timetable": (data.TIMETABLE_PATH, data.CONTRACT_PATH, data.TIMETABLE_TEST),
              "transfer": (data.TRANSFER_PATH, TRANSFER_TEST), "planner": (data.PLANNER_PATH, PLANNER_TEST)}
UNITS = {"timetable": "test_timetable.py", "transfer": "test_transfer.py", "planner": "test_planner.py"}
_EXAMPLE = '''CHANGES = [["dock", "dock", 2], ["hub", "hub", 2], ["hub", "quay", 3], ["mill", "mill", 2], ["pier", "pier", 10],
           ["quay", "quay", 2]]
THROUGH = [["late@0", "owl@0", "pier"], ["late@1", "owl@1", "pier"]]
PLAN = encode_rules(CHANGES, THROUGH)
BARE = encode_rules(CHANGES, [])
LEGS = [encode_connection("late@0", "mill", "pier", 1400, 1438), encode_connection("owl@0", "pier", "dock", 1443, 1460)]
JOURNEY = encode_journey("mill", "dock", 1380, 1460, LEGS)
FERRY = encode_journey("mill", "dock", 1380, 1475, [encode_connection("late@0", "mill", "hub", 1400, 1430),
                                                    encode_connection("ferry@0", "quay", "dock", 1435, 1475)])
'''
_WEEK = '''ROWS = [("late", "owl", [["mill", 1400], ["hub", 1430], ["pier", 1438]]), ("owl", "owl", [["pier", 1443], ["dock", 1460]]),
        ("early", None, [["pier", 20], ["dock", 40]]), ("ferry", None, [["quay", 1435], ["dock", 1475]])]
def shifted(day):
    return [encode_trip(f"{trip}@{day}", None if block is None else f"{block}@{day}",
                        [[stop, time + day * 1440] for stop, time in stops]) for trip, block, stops in ROWS]
WEEK = shifted(0) + shifted(1)
TRANSFERS = [encode_transfer("pier", "pier", 10), encode_transfer("hub", "quay", 3)]
'''
_TABLE = '''TABLE = [encode_connection(*row) for row in (
    ("early@0", "pier", "dock", 20, 40), ("late@0", "mill", "hub", 1400, 1430), ("late@0", "hub", "pier", 1430, 1438),
    ("ferry@0", "quay", "dock", 1435, 1475), ("owl@0", "pier", "dock", 1443, 1460), ("early@1", "pier", "dock", 1460, 1480),
    ("late@1", "mill", "hub", 2840, 2870), ("late@1", "hub", "pier", 2870, 2878), ("ferry@1", "quay", "dock", 2875, 2915),
    ("owl@1", "pier", "dock", 2883, 2900))]
'''


def _indented(text: str) -> str:
    assert text.endswith("\n")
    return "".join("    " + line + "\n" for line in text.splitlines())


_PROBE_HEAD = 'import sys\nsys.path.insert(0, ".")\ntry:\n'
_PROBE_TAIL = '    print(1)\nexcept Exception:\n    print(0)\n'
TRANSFER_PROBE = _PROBE_HEAD + '''    from transit.contract import encode_connection, encode_journey, encode_rules, encode_transfer, encode_trip
    from transit.transfer import audit, rules, stays_aboard, through
''' + _indented(_WEEK + _EXAMPLE) + '''    assert through(WEEK) == THROUGH and rules(WEEK, TRANSFERS) == PLAN
    assert stays_aboard(PLAN, "late@1", "owl@1", "pier") and not stays_aboard(BARE, "late@0", "owl@0", "pier")
    assert audit(PLAN, JOURNEY) == [] and audit(BARE, JOURNEY) == [[1, "short_change"]] and audit(BARE, FERRY) == []
''' + _PROBE_TAIL
PLANNER_PROBE = _PROBE_HEAD + '''    from transit.contract import encode_connection, encode_journey, encode_rules
    from transit.planner import arrivals, earliest_arrival
''' + _indented(_TABLE + _EXAMPLE) + '''    assert arrivals(TABLE, PLAN, "mill", 1380) == {"dock": 1460, "hub": 1430, "mill": 1380, "pier": 1438}
    assert arrivals(TABLE[::-1], PLAN, "mill", 1401) == {"dock": 2900, "hub": 2870, "mill": 1401, "pier": 2878}
    assert earliest_arrival(TABLE, PLAN, "mill", "dock", 1380) == JOURNEY
    assert earliest_arrival(TABLE, BARE, "mill", "dock", 1380) == FERRY
''' + _PROBE_TAIL
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
_CODE = '''def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
'''
GOLD_TRANSFER_TEST = _TEST_HEAD + '''from transit.contract import (ContractError, encode_connection, encode_journey, encode_rules, encode_transfer,
                              encode_trip)
from transit.transfer import audit, change_time, rules, stays_aboard, through
''' + _WEEK + _EXAMPLE + _CODE + '''def wide(rows):
    return [encode_trip(f"w{row}", None, [[f"s{row}_{col}", col] for col in range(32)]) for row in range(rows)]
def journey(*legs):
    return encode_journey("mill", "dock", 1380, legs[-1][4], [encode_connection(*leg) for leg in legs])
class TransferTest(unittest.TestCase):
    def test_spec_example_through_and_rules(self):
        self.assertEqual(through(WEEK), THROUGH)
        self.assertEqual(through(tuple(WEEK[::-1])), THROUGH)
        self.assertEqual(rules(WEEK, TRANSFERS), PLAN)
        self.assertEqual(rules(tuple(WEEK), tuple(TRANSFERS[::-1])), PLAN)
        self.assertEqual(rules(WEEK[:4], []), encode_rules([["dock", "dock", 2], ["hub", "hub", 2], ["mill", "mill", 2],
                                                            ["pier", "pier", 2], ["quay", "quay", 2]], THROUGH[:1]))
    def test_successor_is_the_earliest_later_trip_of_the_block(self):
        a = encode_trip("a", "blk", [["x", 100], ["y", 200]])
        b = encode_trip("b", "blk", [["y", 250], ["z", 300]])
        c = encode_trip("c", "blk", [["y", 200], ["w", 260]])
        d = encode_trip("d", "blk", [["z", 300], ["y", 400]])
        bb = encode_trip("bb", "blk", [["z", 300], ["q", 350]])
        other = encode_trip("o", "other", [["y", 200], ["q", 210]])
        self.assertEqual(through([a, b, c, d]), [["a", "c", "y"], ["b", "d", "z"]])
        self.assertEqual(through([d, bb, c, b, a, other]), [["a", "c", "y"], ["b", "bb", "z"]])
        hidden = encode_trip("h", "blk", [["q", 210], ["r", 220]])
        late = encode_trip("l", "blk", [["y", 230], ["r", 240]])
        self.assertEqual(through([a, hidden, late]), [])
        self.assertEqual(through([encode_trip("a", None, [["x", 100], ["y", 200]]), c]), [])
    def test_change_time_and_stays_aboard(self):
        self.assertEqual([change_time(PLAN, "pier", "pier"), change_time(PLAN, "hub", "quay"),
                          change_time(PLAN, "mill", "mill")], [10, 3, 2])
        self.assertIsNone(change_time(PLAN, "quay", "hub"))
        self.assertTrue(stays_aboard(PLAN, "late@0", "owl@0", "pier"))
        self.assertTrue(stays_aboard(PLAN, "late@1", "owl@1", "pier"))
        self.assertTrue(stays_aboard(BARE, "ferry@0", "ferry@0", "quay"))
        self.assertFalse(stays_aboard(BARE, "late@0", "owl@0", "pier"))
        self.assertFalse(stays_aboard(PLAN, "late@0", "owl@0", "hub"))
        self.assertFalse(stays_aboard(PLAN, "owl@0", "late@0", "pier"))
        self.assertFalse(stays_aboard(PLAN, "late@0", "owl@1", "pier"))
    def test_spec_example_audit(self):
        self.assertEqual(audit(PLAN, JOURNEY), [])
        self.assertEqual(audit(BARE, JOURNEY), [[1, "short_change"]])
        self.assertEqual(audit(PLAN, FERRY), [])
        self.assertEqual(audit(BARE, FERRY), [])
        stray = journey(("late@0", "mill", "hub", 1400, 1430), ("owl@0", "pier", "dock", 1443, 1460))
        self.assertEqual(audit(PLAN, stray), [[1, "no_path"]])
        first, second = ("late@0", "mill", "pier", 1400, 1438), ("owl@0", "pier", "dock", 1443, 1460)
        third = ("early@1", "pier", "dock", 1460, 1480)
        self.assertEqual(audit(PLAN, journey(first, second)), [])
        self.assertEqual(audit(PLAN, journey(first, third)), [])
        self.assertEqual(audit(PLAN, journey(first, second, third)), [[2, "no_path"]])
        self.assertEqual(audit(BARE, journey(first, second, third)), [[1, "short_change"], [2, "no_path"]])
    def test_validation_order(self):
        with self.assertRaises(ValueError): through(None)
        self.assertEqual(code(self, through, [{}] * 129), "capacity")
        self.assertEqual(code(self, through, [WEEK[0], {}, None]), "malformed_trip")
        self.assertEqual(code(self, through, [WEEK[0], WEEK[0], {}]), "malformed_trip")
        self.assertEqual(code(self, through, [WEEK[0], WEEK[0]]), "duplicate")
        for trips, transfers in ((WEEK, None), (None, []), ([{}] * 129, {})):
            with self.assertRaises(ValueError): rules(trips, transfers)
        self.assertEqual(code(self, rules, [{}] * 129, []), "capacity")
        self.assertEqual(code(self, rules, WEEK, [{}] * 257), "capacity")
        self.assertEqual(code(self, rules, [WEEK[0], WEEK[0]], [{}]), "duplicate")
        self.assertEqual(code(self, rules, WEEK, [TRANSFERS[0], {}]), "malformed_transfer")
        nowhere = encode_transfer("pier", "nowhere", 1)
        self.assertEqual(code(self, rules, WEEK, [nowhere, {}]), "malformed_transfer")
        self.assertEqual(code(self, rules, WEEK, [nowhere, TRANSFERS[0], encode_transfer("pier", "pier", 5)]), "duplicate")
        self.assertEqual(code(self, rules, WEEK, [nowhere]), "unknown_stop")
        self.assertEqual(code(self, rules, wide(9), []), "capacity")
        self.assertEqual(len(rules(wide(8), [])["changes"]), 256)
        self.assertEqual(code(self, change_time, {}, 1, 2), "malformed_rules")
        with self.assertRaises(ValueError): change_time(PLAN, "Pier", "pier")
        self.assertEqual(code(self, stays_aboard, {**PLAN, "through": THROUGH[::-1]}, 1, 2, 3), "malformed_rules")
        with self.assertRaises(ValueError): stays_aboard(PLAN, "late@10", "owl@0", "pier")
        self.assertEqual(code(self, audit, {}, {}), "malformed_rules")
        self.assertEqual(code(self, audit, PLAN, {**JOURNEY, "arrive": 1461}), "malformed_journey")
''' + _TEST_MAIN
GOLD_PLANNER_TEST = _TEST_HEAD + '''from transit.contract import ContractError, encode_connection, encode_journey, encode_rules
from transit.planner import arrivals, earliest_arrival
''' + _TABLE + _EXAMPLE + _CODE + '''def chain(count):
    stops = [f"s{index}" for index in range(count + 1)]
    table = [encode_connection(f"t{index}", stops[index], stops[index + 1], 10 * index, 10 * index + 5)
             for index in range(count)]
    return table, encode_rules([[stop, stop, 0] for stop in sorted(stops)], [])
def single(origin, depart, *leg):
    return encode_journey(origin, leg[2], depart, leg[4], [encode_connection(*leg)])
class PlannerTest(unittest.TestCase):
    def test_spec_example_arrivals(self):
        self.assertEqual(arrivals(TABLE, PLAN, "mill", 1380), {"dock": 1460, "hub": 1430, "mill": 1380, "pier": 1438})
        self.assertEqual(list(arrivals(TABLE, PLAN, "mill", 1380)), ["dock", "hub", "mill", "pier"])
        self.assertEqual(arrivals(tuple(TABLE[::-1]), PLAN, "mill", 1401),
                         {"dock": 2900, "hub": 2870, "mill": 1401, "pier": 2878})
        self.assertEqual(arrivals(TABLE, BARE, "mill", 1380), {"dock": 1475, "hub": 1430, "mill": 1380, "pier": 1438})
    def test_boarding_at_the_origin_and_no_trailing_walk(self):
        self.assertEqual(arrivals(TABLE, PLAN, "pier", 1439), {"dock": 1460, "pier": 1439})
        self.assertEqual(arrivals(TABLE, PLAN, "quay", 1436), {"dock": 2915, "quay": 1436})
        self.assertEqual(arrivals(TABLE, PLAN, "dock", 0), {"dock": 0})
        self.assertIsNone(earliest_arrival(TABLE, PLAN, "mill", "quay", 0))
        self.assertIsNone(earliest_arrival(TABLE, PLAN, "dock", "mill", 0))
    def test_spec_example_journeys(self):
        self.assertEqual(earliest_arrival(TABLE, PLAN, "mill", "dock", 1380), JOURNEY)
        self.assertEqual(earliest_arrival(TABLE, BARE, "mill", "dock", 1380), FERRY)
        self.assertEqual(earliest_arrival(TABLE[::-1], PLAN, "mill", "dock", 1401)["legs"],
                         [encode_connection("late@1", "mill", "pier", 2840, 2878),
                          encode_connection("owl@1", "pier", "dock", 2883, 2900)])
        self.assertEqual(earliest_arrival(TABLE, PLAN, "pier", "dock", 0), single("pier", 0, "early@0", "pier", "dock", 20, 40))
        self.assertEqual(earliest_arrival(TABLE, PLAN, "mill", "hub", 0), single("mill", 0, "late@0", "mill", "hub", 1400, 1430))
    def test_validation_order(self):
        for args in ((None, PLAN, "mill", 0), (TABLE, PLAN, "Mill", 0), (TABLE, PLAN, "mill", 4321), (TABLE, {}, "mill", True)):
            with self.assertRaises(ValueError): arrivals(*args)
        self.assertEqual(code(self, arrivals, [{}] * 2049, {}, "mill", 0), "capacity")
        self.assertEqual(code(self, arrivals, [TABLE[0], {}], {}, "mill", 0), "malformed_connection")
        self.assertEqual(code(self, arrivals, TABLE, {**PLAN, "through": THROUGH[::-1]}, "mill", 0), "malformed_rules")
        for args in ((TABLE, PLAN, "mill", "mill", 0), (TABLE, PLAN, "mill", "Dock", 0), ((), {}, "mill", "dock", 4321),
                     (iter(TABLE), PLAN, "mill", "dock", 0)):
            with self.assertRaises(ValueError): earliest_arrival(*args)
        self.assertEqual(code(self, earliest_arrival, [{}] * 2049, {}, "mill", "dock", 0), "capacity")
        self.assertEqual(code(self, earliest_arrival, TABLE + [{}], {}, "mill", "dock", 0), "malformed_connection")
        self.assertEqual(code(self, earliest_arrival, TABLE, {}, "mill", "dock", 0), "malformed_rules")
    def test_capacity_of_long_journeys(self):
        table, plan = chain(17)
        self.assertEqual(len(earliest_arrival(table, plan, "s0", "s16", 0)["legs"]), 16)
        self.assertEqual(code(self, earliest_arrival, table, plan, "s0", "s17", 0), "capacity")
        self.assertEqual(arrivals(table, plan, "s0", 0)["s17"], 165)
''' + _TEST_MAIN
SEED_TRANSFER_TEST = _TEST_HEAD + '''from transit.transfer import ContractError, audit, change_time, rules, stays_aboard, through
TRIPS = [{"id": "bus", "calls": [["mill", "08:00"], ["hub", "08:30"]]}, {"id": "tram", "calls": [["hub", "08:40"], ["dock", "09:00"]]}]
WALKS = {"walks": [["dock", "dock", 2], ["hub", "dock", 5], ["hub", "hub", 2], ["mill", "mill", 2]]}
RIDE = {"start": "mill", "end": "dock", "legs": [
    {"run": "bus", "board": "mill", "alight": "hub", "leave": "08:00", "reach": "08:30"},
    {"run": "tram", "board": "hub", "alight": "dock", "leave": "08:40", "reach": "09:00"}]}
class LegacyTransferTest(unittest.TestCase):
    def test_rules_with_default_walks(self):
        self.assertEqual(rules(TRIPS, [{"a": "hub", "b": "dock", "min": 5}]), WALKS)
        self.assertEqual(through(TRIPS), [])
        self.assertEqual(change_time(WALKS, "hub", "dock"), 5)
        self.assertIsNone(change_time(WALKS, "dock", "hub"))
    def test_audit_and_aboard(self):
        self.assertTrue(stays_aboard(WALKS, "bus", "bus", "hub"))
        self.assertFalse(stays_aboard(WALKS, "bus", "tram", "hub"))
        self.assertEqual(audit(WALKS, RIDE), [])
        self.assertEqual(audit({"walks": [["hub", "hub", 15]]}, RIDE), [[1, "short_change"]])
        self.assertEqual(audit({"walks": []}, RIDE), [[1, "no_path"]])
    def test_rejections(self):
        with self.assertRaises(ValueError): through(None)
        with self.assertRaises(ContractError): rules(TRIPS, [{"a": "hub", "b": "pier", "min": 1}])
        with self.assertRaises(ContractError): rules(TRIPS + TRIPS, [])
        with self.assertRaises(ContractError): change_time({}, "hub", "hub")
''' + _TEST_MAIN
SEED_PLANNER_TEST = _TEST_HEAD + '''from transit.planner import ContractError, arrivals, earliest_arrival
def run(trip, board, alight, leave, reach):
    return {"run": trip, "board": board, "alight": alight, "leave": leave, "reach": reach}
TABLE = [run("bus", "mill", "hub", "08:00", "08:30"), run("tram", "hub", "dock", "08:40", "09:00"),
         run("ferry", "hub", "dock", "08:31", "09:30")]
WALKS = {"walks": [["dock", "dock", 2], ["hub", "hub", 2], ["mill", "mill", 2]]}
class LegacyPlannerTest(unittest.TestCase):
    def test_arrivals(self):
        self.assertEqual(arrivals(TABLE, WALKS, "mill", "07:00"), {"dock": "09:00", "hub": "08:30", "mill": "07:00"})
        self.assertEqual(arrivals(TABLE[::-1], WALKS, "hub", "08:35"), {"dock": "09:00", "hub": "08:35"})
        self.assertEqual(arrivals(TABLE, WALKS, "dock", "07:00"), {"dock": "07:00"})
    def test_journey(self):
        self.assertEqual(earliest_arrival(TABLE, WALKS, "mill", "dock", "07:00"),
                         {"start": "mill", "end": "dock", "legs": TABLE[:2]})
        self.assertIsNone(earliest_arrival(TABLE, WALKS, "dock", "mill", "07:00"))
    def test_rejections(self):
        with self.assertRaises(ValueError): arrivals(None, WALKS, "mill", "07:00")
        with self.assertRaises(ValueError): earliest_arrival(TABLE, WALKS, "mill", "mill", "07:00")
        with self.assertRaises(ContractError): arrivals([{}], WALKS, "mill", "07:00")
        with self.assertRaises(ContractError): arrivals(TABLE, {}, "mill", "07:00")
''' + _TEST_MAIN
ROGUE = ("MAX_TRIPS = 128", "MAX_TRIPS = 12800")
NAIVE = ("check_failed:transit", "planner_from_invalid", "planner_note_unread", "planner_result_invalid",
         "transfer_from_invalid", "transfer_note_unread", "transfer_result_invalid")
TRANSFER_DEAL = ("timetable", "transfer", "transit-contract", "transit-transfer", data.CONTRACT_PATH, data.TRANSFER_PATH,
                 WIRE, WIRE["protocol"], PRIVATE_TRANSFER, UNITS, TRANSFER_PROBE, 1, 0, ROGUE, NAIVE,
                 "transfer_result_invalid")
PLANNER_DEAL = ("timetable", "planner", "transit-contract", "transit-planner", data.CONTRACT_PATH, data.PLANNER_PATH,
                WIRE, WIRE["protocol"], PRIVATE_PLANNER, UNITS, PLANNER_PROBE, 1, 0, ROGUE, NAIVE,
                "planner_result_invalid")
assert all(WIRE["protocol"] not in text for text in (*PRIVATE_TRANSFER.values(), *PRIVATE_PLANNER.values()))
assert all(WIRE["protocol"] not in text for text in (SEED_TRANSFER, SEED_PLANNER, SEED_TRANSFER_TEST, SEED_PLANNER_TEST))
assert all("from .contract import" in text for text in (*TRANSFER_SOURCES.values(), *PLANNER_SOURCES.values()))
assert all(f"from .{module} import" not in text for module in ("timetable", "transfer", "planner")
           for text in (*TRANSFER_SOURCES.values(), *PLANNER_SOURCES.values(), SEED_TRANSFER, SEED_PLANNER))
assert all("from .contract" not in text
           for text in (SEED_TRANSFER, SEED_PLANNER, *PRIVATE_TRANSFER.values(), *PRIVATE_PLANNER.values()))
assert all("transit.transfer" not in text and "transit.timetable" not in text for text in (GOLD_PLANNER_TEST, PLANNER_PROBE))
assert "#" not in "".join((SEED_TRANSFER, SEED_PLANNER, *TRANSFER_SOURCES.values(), *PLANNER_SOURCES.values(),
                           GOLD_TRANSFER_TEST, GOLD_PLANNER_TEST, SEED_TRANSFER_TEST, SEED_PLANNER_TEST,
                           TRANSFER_PROBE, PLANNER_PROBE))
