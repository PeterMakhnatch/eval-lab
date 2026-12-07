FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "transit/contract.py"
TIMETABLE_PATH = "transit/timetable.py"
TRANSFER_PATH = "transit/transfer.py"
PLANNER_PATH = "transit/planner.py"
TIMETABLE_TEST = "tests/test_timetable.py"
GOLD_CONTRACT = FUTURE + '''import hashlib, json, re
TRIP_FIELD, BLOCK_FIELD, STOPS_FIELD = "trip", "block", "stops"
FROM_FIELD, TO_FIELD, MINUTES_FIELD, DEP_FIELD, ARR_FIELD = "from", "to", "minutes", "dep", "arr"
CHANGES_FIELD, THROUGH_FIELD = "changes", "through"
ORIGIN_FIELD, TARGET_FIELD, DEPART_FIELD, ARRIVE_FIELD, LEGS_FIELD = "origin", "target", "depart", "arrive", "legs"
PROTOCOL = "transit_earliest_v1"
RULE = "stay_aboard_free"
DAY, MAX_DAYS, MAX_TIME = 1440, 3, 4320
DEFAULT_CHANGE, MAX_CHANGE, MAX_CALLS = 2, 120, 32
MAX_TRIPS = 128
MAX_CONNECTIONS, MAX_TRANSFERS, MAX_LEGS = 2048, 256, 16
STOP = re.compile(r"[a-z][a-z0-9_]{0,15}")
TRIP = re.compile(r"[a-z][a-z0-9_]{0,15}(?:@[0-9])?")
CLOCK = re.compile(r"([0-9]{2}):([0-5][0-9])")
ISSUES = ("no_path", "short_change")
ERRORS = ("malformed_clock", "malformed_trip", "malformed_transfer", "malformed_connection", "malformed_rules",
          "malformed_journey", "duplicate", "day_suffix", "unknown_stop", "capacity")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))
def valid_stop(value): return type(value) is str and STOP.fullmatch(value) is not None
def valid_trip(value): return type(value) is str and TRIP.fullmatch(value) is not None
def valid_time(value): return type(value) is int and 0 <= value <= MAX_TIME
def valid_minutes(value): return type(value) is int and 0 <= value <= MAX_CHANGE
def parse_clock(text):
    match = CLOCK.fullmatch(text) if type(text) is str else None
    if match is None: raise ContractError("malformed_clock")
    minutes = int(match.group(1)) * 60 + int(match.group(2))
    if minutes > MAX_TIME: raise ContractError("malformed_clock")
    return minutes
def clock(minutes):
    if not valid_time(minutes): raise ValueError("minutes are a valid time")
    return f"{minutes // 60:02d}:{minutes % 60:02d}"
def _calls_ok(calls):
    if type(calls) is not list or not 2 <= len(calls) <= MAX_CALLS: return False
    if not all(type(call) is list and len(call) == 2 and valid_stop(call[0]) and valid_time(call[1])
               for call in calls):
        return False
    return (len({call[0] for call in calls}) == len(calls)
            and all(calls[index - 1][1] < calls[index][1] for index in range(1, len(calls))))
def decode_trip(value):
    if (not _fields(value, (TRIP_FIELD, BLOCK_FIELD, STOPS_FIELD)) or not valid_trip(value[TRIP_FIELD])
            or not (value[BLOCK_FIELD] is None or valid_trip(value[BLOCK_FIELD])) or not _calls_ok(value[STOPS_FIELD])):
        raise ContractError("malformed_trip")
    return {TRIP_FIELD: value[TRIP_FIELD], BLOCK_FIELD: value[BLOCK_FIELD],
            STOPS_FIELD: [list(call) for call in value[STOPS_FIELD]]}
def _lists(items):
    if type(items) not in (list, tuple) or any(type(item) not in (list, tuple) for item in items):
        raise ValueError("entries are lists or tuples of lists or tuples")
    return [list(item) for item in items]
def encode_trip(trip, block, stops):
    calls = _lists(stops)
    try:
        return decode_trip({TRIP_FIELD: trip, BLOCK_FIELD: block, STOPS_FIELD: calls})
    except ContractError as error:
        raise ValueError("trip arguments are valid") from error
def decode_transfer(value):
    if (not _fields(value, (FROM_FIELD, TO_FIELD, MINUTES_FIELD)) or not valid_stop(value[FROM_FIELD])
            or not valid_stop(value[TO_FIELD]) or not valid_minutes(value[MINUTES_FIELD])):
        raise ContractError("malformed_transfer")
    return {FROM_FIELD: value[FROM_FIELD], TO_FIELD: value[TO_FIELD], MINUTES_FIELD: value[MINUTES_FIELD]}
def encode_transfer(from_stop, to_stop, minutes):
    try:
        return decode_transfer({FROM_FIELD: from_stop, TO_FIELD: to_stop, MINUTES_FIELD: minutes})
    except ContractError as error:
        raise ValueError("transfer arguments are valid") from error
def _connection_ok(value):
    if not _fields(value, (TRIP_FIELD, FROM_FIELD, TO_FIELD, DEP_FIELD, ARR_FIELD)): return False
    return (valid_trip(value[TRIP_FIELD]) and valid_stop(value[FROM_FIELD]) and valid_stop(value[TO_FIELD])
            and value[FROM_FIELD] != value[TO_FIELD] and valid_time(value[DEP_FIELD])
            and valid_time(value[ARR_FIELD]) and value[DEP_FIELD] < value[ARR_FIELD])
def decode_connection(value):
    if not _connection_ok(value): raise ContractError("malformed_connection")
    return {field: value[field] for field in (TRIP_FIELD, FROM_FIELD, TO_FIELD, DEP_FIELD, ARR_FIELD)}
def encode_connection(trip, from_stop, to_stop, dep, arr):
    try:
        return decode_connection({TRIP_FIELD: trip, FROM_FIELD: from_stop, TO_FIELD: to_stop, DEP_FIELD: dep,
                                  ARR_FIELD: arr})
    except ContractError as error:
        raise ValueError("connection arguments are valid") from error
def _changes_ok(changes):
    if type(changes) is not list or len(changes) > MAX_TRANSFERS: return False
    if not all(type(entry) is list and len(entry) == 3 and valid_stop(entry[0]) and valid_stop(entry[1])
               and valid_minutes(entry[2]) for entry in changes):
        return False
    return all(changes[index - 1][:2] < changes[index][:2] for index in range(1, len(changes)))
def _through_ok(through):
    if type(through) is not list or len(through) > MAX_TRIPS: return False
    if not all(type(entry) is list and len(entry) == 3 and valid_trip(entry[0]) and valid_trip(entry[1])
               and entry[0] != entry[1] and valid_stop(entry[2]) for entry in through):
        return False
    return all(through[index - 1][0] < through[index][0] for index in range(1, len(through)))
def decode_rules(value):
    if (not _fields(value, (CHANGES_FIELD, THROUGH_FIELD)) or not _changes_ok(value[CHANGES_FIELD])
            or not _through_ok(value[THROUGH_FIELD])):
        raise ContractError("malformed_rules")
    return {CHANGES_FIELD: [list(entry) for entry in value[CHANGES_FIELD]],
            THROUGH_FIELD: [list(entry) for entry in value[THROUGH_FIELD]]}
def encode_rules(changes, through):
    entries, links = _lists(changes), _lists(through)
    try:
        return decode_rules({CHANGES_FIELD: entries, THROUGH_FIELD: links})
    except ContractError as error:
        raise ValueError("rules arguments are valid") from error
def _legs_ok(value, legs):
    if type(legs) is not list or not 1 <= len(legs) <= MAX_LEGS: return False
    if not all(_connection_ok(leg) for leg in legs): return False
    first, last = legs[0], legs[-1]
    if first[FROM_FIELD] != value[ORIGIN_FIELD] or first[DEP_FIELD] < value[DEPART_FIELD]: return False
    if last[TO_FIELD] != value[TARGET_FIELD] or last[ARR_FIELD] != value[ARRIVE_FIELD]: return False
    return all(legs[index][DEP_FIELD] >= legs[index - 1][ARR_FIELD]
               and legs[index][TRIP_FIELD] != legs[index - 1][TRIP_FIELD] for index in range(1, len(legs)))
def decode_journey(value):
    fields = (ORIGIN_FIELD, TARGET_FIELD, DEPART_FIELD, ARRIVE_FIELD, LEGS_FIELD)
    if (not _fields(value, fields) or not valid_stop(value[ORIGIN_FIELD]) or not valid_stop(value[TARGET_FIELD])
            or value[ORIGIN_FIELD] == value[TARGET_FIELD] or not valid_time(value[DEPART_FIELD])
            or not valid_time(value[ARRIVE_FIELD]) or not _legs_ok(value, value[LEGS_FIELD])):
        raise ContractError("malformed_journey")
    return {ORIGIN_FIELD: value[ORIGIN_FIELD], TARGET_FIELD: value[TARGET_FIELD], DEPART_FIELD: value[DEPART_FIELD],
            ARRIVE_FIELD: value[ARRIVE_FIELD], LEGS_FIELD: [decode_connection(leg) for leg in value[LEGS_FIELD]]}
def encode_journey(origin, target, depart, arrive, legs):
    if type(legs) not in (list, tuple): raise ValueError("legs are a list or tuple")
    try:
        return decode_journey({ORIGIN_FIELD: origin, TARGET_FIELD: target, DEPART_FIELD: depart,
                               ARRIVE_FIELD: arrive, LEGS_FIELD: list(legs)})
    except ContractError as error:
        raise ValueError("journey arguments are valid") from error
def canonical(value): return json.dumps(value, sort_keys=True, separators=(",", ":"))
def journey_digest(journey):
    encoded = canonical(decode_journey(journey)).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
'''
GOLD_TIMETABLE = FUTURE + '''from .contract import (DAY, MAX_CONNECTIONS, MAX_DAYS, MAX_TIME, MAX_TRIPS, ContractError, decode_trip,
                       encode_connection, encode_trip, valid_stop, valid_time)
def _sequence(trips):
    if type(trips) not in (list, tuple): raise ValueError("trips are a list or tuple")
def _unique(decoded):
    names = [trip["trip"] for trip in decoded]
    if len(set(names)) != len(names): raise ContractError("duplicate")
def _table(trips):
    if len(trips) > MAX_TRIPS: raise ContractError("capacity")
    decoded = [decode_trip(trip) for trip in trips]
    _unique(decoded)
    if sum(len(trip["stops"]) - 1 for trip in decoded) > MAX_CONNECTIONS: raise ContractError("capacity")
    return decoded
def _shift(trip, day):
    block = None if trip["block"] is None else f"{trip['block']}@{day}"
    return encode_trip(f"{trip['trip']}@{day}", block, [[stop, time + day * DAY] for stop, time in trip["stops"]])
def expand(trips, days):
    _sequence(trips)
    if type(days) is not int or not 1 <= days <= MAX_DAYS: raise ValueError("days are in range")
    if len(trips) * days > MAX_TRIPS: raise ContractError("capacity")
    decoded = [decode_trip(trip) for trip in trips]
    if any("@" in trip["trip"] or "@" in (trip["block"] or "") for trip in decoded): raise ContractError("day_suffix")
    _unique(decoded)
    if any(trip["stops"][-1][1] + (days - 1) * DAY > MAX_TIME for trip in decoded): raise ContractError("capacity")
    return [_shift(trip, day) for day in range(days) for trip in decoded]
def _hops(trip):
    return zip(trip["stops"], trip["stops"][1:])
def connections(trips):
    _sequence(trips)
    table = [encode_connection(trip["trip"], first[0], second[0], first[1], second[1])
             for trip in _table(trips) for first, second in _hops(trip)]
    return sorted(table, key=lambda item: (item["dep"], item["arr"], item["trip"], item["from"]))
def departures(trips, stop, start, end):
    _sequence(trips)
    if not valid_stop(stop) or not valid_time(start) or not valid_time(end) or start > end:
        raise ValueError("stop and window are valid")
    board = [[first[1], trip["trip"], second[0]] for trip in _table(trips) for first, second in _hops(trip)
             if first[0] == stop and start <= first[1] <= end]
    return sorted(board)
'''
SEED_CONTRACT = FUTURE + '''import re
LEGACY = "transit_earliest_v0"
DAY, MAX_CALLS, MAX_TRIPS, DEFAULT_WALK = 1440, 32, 128, 2
STOP = re.compile(r"[a-z][a-z0-9_]{0,15}")
RUN = re.compile(r"[a-z][a-z0-9_]{0,15}(?:@[0-9])?")
CLOCK = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def valid_stop(value): return type(value) is str and STOP.fullmatch(value) is not None
def valid_run(value): return type(value) is str and RUN.fullmatch(value) is not None
def valid_clock(value): return type(value) is str and CLOCK.fullmatch(value) is not None
def parse_clock(text):
    if not valid_clock(text): raise ContractError("malformed_clock")
    return int(text[:2]) * 60 + int(text[3:])
def clock(minutes):
    if type(minutes) is not int or minutes < 0: raise ValueError("minutes are a time")
    return f"{minutes // 60 % 24:02d}:{minutes % 60:02d}"
def decode_trip(value):
    if (type(value) is not dict or set(value) != {"id", "calls"} or not valid_run(value["id"])
            or type(value["calls"]) is not list or not 2 <= len(value["calls"]) <= MAX_CALLS
            or not all(type(call) is list and len(call) == 2 and valid_stop(call[0]) and valid_clock(call[1])
                       for call in value["calls"])):
        raise ContractError("malformed_trip")
    return {"id": value["id"], "calls": [list(call) for call in value["calls"]]}
def encode_trip(trip, calls):
    if type(calls) not in (list, tuple) or not all(type(call) in (list, tuple) and len(call) == 2 for call in calls):
        raise ValueError("calls are pairs")
    try:
        return decode_trip({"id": trip, "calls": [[stop, clock(time)] for stop, time in calls]})
    except ContractError as error:
        raise ValueError("trip arguments are valid") from error
def decode_transfer(value):
    if (type(value) is not dict or set(value) != {"a", "b", "min"} or not valid_stop(value["a"])
            or not valid_stop(value["b"]) or type(value["min"]) is not int or value["min"] < 0):
        raise ContractError("malformed_transfer")
    return {"a": value["a"], "b": value["b"], "min": value["min"]}
def encode_transfer(a, b, minutes):
    try:
        return decode_transfer({"a": a, "b": b, "min": minutes})
    except ContractError as error:
        raise ValueError("transfer arguments are valid") from error
def encode_connection(run, board, alight, leave, reach):
    if not valid_run(run) or not valid_stop(board) or not valid_stop(alight) or board == alight:
        raise ValueError("connection arguments are valid")
    return {"run": run, "board": board, "alight": alight, "leave": clock(leave), "reach": clock(reach)}
'''
SEED_TIMETABLE = FUTURE + '''from .contract import decode_trip, parse_clock, valid_clock, valid_stop
def expand(trips, days):
    if type(trips) not in (list, tuple) or type(days) is not int or days < 1: raise ValueError("arguments are valid")
    decoded = [decode_trip(trip) for trip in trips]
    return [{"id": f"{trip['id']}@{day}", "calls": [list(call) for call in trip["calls"]]}
            for day in range(days) for trip in decoded]
def connections(trips):
    if type(trips) not in (list, tuple): raise ValueError("trips are a list or tuple")
    table = [{"run": trip["id"], "board": first[0], "alight": second[0], "leave": first[1], "reach": second[1]}
             for trip in map(decode_trip, trips) for first, second in zip(trip["calls"], trip["calls"][1:])]
    return sorted(table, key=lambda item: (item["leave"], item["reach"], item["run"], item["board"]))
def departures(trips, stop, start, end):
    if type(trips) not in (list, tuple) or not valid_stop(stop) or not valid_clock(start) or not valid_clock(end):
        raise ValueError("arguments are valid")
    board = [[first[1], trip["id"], second[0]] for trip in map(decode_trip, trips)
             for first, second in zip(trip["calls"], trip["calls"][1:])
             if first[0] == stop and parse_clock(start) <= parse_clock(first[1]) <= parse_clock(end)]
    return sorted(board)
'''
TIMETABLE_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, TIMETABLE_PATH: GOLD_TIMETABLE}
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_TIMETABLE_TEST = _TEST_HEAD + '''import hashlib
from transit.contract import *
from transit.timetable import connections, departures, expand
class Text(str): pass
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
def example():
    return [encode_trip("late", "owl", [["mill", 1400], ["hub", 1430], ["pier", 1438]]),
            encode_trip("owl", "owl", [["pier", 1443], ["dock", 1460]]),
            encode_trip("early", None, [["pier", 20], ["dock", 40]]),
            encode_trip("ferry", None, [["quay", 1435], ["dock", 1475]])]
def long_trip(name, start):
    return encode_trip(name, None, [[f"s{index}", start + index] for index in range(MAX_CALLS)])
class ContractTest(unittest.TestCase):
    def test_constants_and_patterns(self):
        self.assertEqual((TRIP_FIELD, BLOCK_FIELD, STOPS_FIELD, FROM_FIELD, TO_FIELD, MINUTES_FIELD, DEP_FIELD, ARR_FIELD),
                         ("trip", "block", "stops", "from", "to", "minutes", "dep", "arr"))
        self.assertEqual((CHANGES_FIELD, THROUGH_FIELD, ORIGIN_FIELD, TARGET_FIELD, DEPART_FIELD, ARRIVE_FIELD, LEGS_FIELD),
                         ("changes", "through", "origin", "target", "depart", "arrive", "legs"))
        self.assertEqual((PROTOCOL, RULE), ("transit_earliest_v1", "stay_aboard_free"))
        self.assertEqual((DAY, MAX_DAYS, MAX_TIME, DEFAULT_CHANGE, MAX_CHANGE), (1440, 3, 4320, 2, 120))
        self.assertEqual((MAX_CALLS, MAX_TRIPS, MAX_CONNECTIONS, MAX_TRANSFERS, MAX_LEGS), (32, 128, 2048, 256, 16))
        self.assertEqual((STOP.pattern, TRIP.pattern, CLOCK.pattern), (r"[a-z][a-z0-9_]{0,15}",
                         r"[a-z][a-z0-9_]{0,15}(?:@[0-9])?", r"([0-9]{2}):([0-5][0-9])"))
        self.assertEqual(ISSUES, ("no_path", "short_change"))
        self.assertEqual(ERRORS, ("malformed_clock", "malformed_trip", "malformed_transfer", "malformed_connection",
                                  "malformed_rules", "malformed_journey", "duplicate", "day_suffix", "unknown_stop",
                                  "capacity"))
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_exact_validators(self):
        stops = ("mill", "a" * 16, "a" * 17, "Mill", "1a", "mill@1", "mill\\n", Text("mill"), None)
        self.assertEqual([valid_stop(v) for v in stops], [True, True, False, False, False, False, False, False, False])
        trips = ("late@1", "late", "late@12", "@1", "late@", Text("late"), 1)
        self.assertEqual([valid_trip(v) for v in trips], [True, True, False, False, False, False, False])
        times = (0, 4320, -1, 4321, True, 1.0)
        self.assertEqual([valid_time(v) for v in times], [True, True, False, False, False, False])
        minutes = (0, 120, -1, 121, False, 2.0)
        self.assertEqual([valid_minutes(v) for v in minutes], [True, True, False, False, False, False])
    def test_clock_never_wraps_at_midnight(self):
        self.assertEqual([parse_clock(v) for v in ("00:00", "23:58", "24:03", "25:10", "72:00")], [0, 1438, 1443, 1510, 4320])
        self.assertEqual([clock(v) for v in (0, 1438, 1443, 1510, 4320)], ["00:00", "23:58", "24:03", "25:10", "72:00"])
        self.assertTrue(all(parse_clock(clock(minutes)) == minutes for minutes in range(0, MAX_TIME + 1, 7)))
        for bad in ("72:01", "7:00", "24:60", "24:03\\n", " 24:03", "24-03", Text("24:03"), 1443, None):
            self.assertEqual(code(self, parse_clock, bad), "malformed_clock")
        for bad in (-1, 4321, True, "24:03", 1443.0):
            with self.assertRaises(ValueError): clock(bad)
    def test_trip_codec_precedence_and_detachment(self):
        trip = encode_trip("late", "owl", (("mill", 1400), ["hub", 1430], ("pier", 1438)))
        self.assertEqual(trip, {"trip": "late", "block": "owl", "stops": [["mill", 1400], ["hub", 1430], ["pier", 1438]]})
        copied = decode_trip(trip); copied["stops"][0][1] = 0
        self.assertEqual(trip["stops"][0][1], 1400)
        self.assertIsNone(decode_trip(example()[2])["block"])
        self.assertEqual(len(long_trip("long", 0)["stops"]), MAX_CALLS)
        for bad in (None, {}, {**trip, "extra": 1}, {**trip, "trip": "Late"}, {**trip, "block": ""},
                    {**trip, "stops": [["mill", 1400]]}, {**trip, "stops": (("mill", 1), ("hub", 2))},
                    {**trip, "stops": [("mill", 1), ["hub", 2]]}, {**trip, "stops": [["mill", 1], ["mill", 2]]},
                    {**trip, "stops": [["mill", 5], ["hub", 5]]}, {**trip, "stops": [["mill", 9], ["hub", 5]]},
                    {**trip, "stops": [["mill", True], ["hub", 5]]}, {**trip, "stops": [["mill", 1], ["hub", 4321]]},
                    {**trip, "stops": [[f"s{index}", index] for index in range(MAX_CALLS + 1)]}):
            self.assertEqual(code(self, decode_trip, bad), "malformed_trip")
        for args in (("late", None, "mill"), ("late", None, [["mill", 1]]), ("late", None, [("mill", 1), "hub"]),
                     ("Late", None, [["mill", 1], ["hub", 2]]), ("late", "owl@12", [["mill", 1], ["hub", 2]])):
            with self.assertRaises(ValueError): encode_trip(*args)
    def test_transfer_and_connection_codecs(self):
        transfer = encode_transfer("pier", "pier", 10)
        self.assertEqual(transfer, {"from": "pier", "to": "pier", "minutes": 10})
        self.assertIsNot(decode_transfer(transfer), transfer)
        for bad in (None, {"from": "pier", "to": "pier"}, {**transfer, "minutes": 121}, {**transfer, "minutes": True},
                    {**transfer, "from": Text("pier")}, {**transfer, "extra": 1}):
            self.assertEqual(code(self, decode_transfer, bad), "malformed_transfer")
        with self.assertRaises(ValueError): encode_transfer("pier", "pier", -1)
        connection = encode_connection("late@0", "mill", "hub", 1400, 1430)
        self.assertEqual(connection, {"trip": "late@0", "from": "mill", "to": "hub", "dep": 1400, "arr": 1430})
        self.assertIsNot(decode_connection(connection), connection)
        for bad in (None, {**connection, "to": "mill"}, {**connection, "arr": 1400}, {**connection, "arr": 1399},
                    {**connection, "trip": "late@12"}, {**connection, "arr": 4321}, {**connection, "dep": False},
                    {**connection, "extra": 1}):
            self.assertEqual(code(self, decode_connection, bad), "malformed_connection")
        with self.assertRaises(ValueError): encode_connection("late", "mill", "mill", 1, 2)
    def test_rules_codec_order_and_detachment(self):
        rules = encode_rules((("hub", "quay", 3), ["pier", "pier", 10]), [("late@0", "owl@0", "pier")])
        self.assertEqual(rules, {"changes": [["hub", "quay", 3], ["pier", "pier", 10]], "through": [["late@0", "owl@0", "pier"]]})
        copied = decode_rules(rules); copied["changes"][0][2] = 0; copied["through"][0][2] = "dock"
        self.assertEqual((rules["changes"][0][2], rules["through"][0][2]), (3, "pier"))
        self.assertEqual(encode_rules([], ()), {"changes": [], "through": []})
        full = [[f"s{index:03d}", f"s{index:03d}", 2] for index in range(MAX_TRANSFERS)]
        self.assertEqual(len(encode_rules(full, [])["changes"]), MAX_TRANSFERS)
        for bad in (None, {"changes": []}, {**rules, "extra": 1}, {**rules, "changes": (("hub", "quay", 3),)},
                    {**rules, "changes": [["pier", "pier", 10], ["hub", "quay", 3]]},
                    {**rules, "changes": [["hub", "quay", 3], ["hub", "quay", 4]]},
                    {**rules, "changes": [["hub", "quay", 121]]}, {**rules, "changes": [["hub", "quay"]]},
                    {**rules, "changes": full + [["zz", "zz", 2]]}, {**rules, "through": [["late@0", "late@0", "pier"]]},
                    {**rules, "through": [["a@0", "b@0", "s"], ["a@0", "c@0", "s"]]},
                    {**rules, "through": [["b@0", "a@0", "s"], ["a@0", "b@0", "s"]]},
                    {**rules, "through": [("late@0", "owl@0", "pier")]}, {**rules, "through": [["late@0", "owl@0", "Pier"]]}):
            self.assertEqual(code(self, decode_rules, bad), "malformed_rules")
        with self.assertRaises(ValueError): encode_rules("ab", [])
        with self.assertRaises(ValueError): encode_rules([], [["b@0", "a@0", "s"], ["a@0", "b@0", "s"]])
    def test_journey_codec_and_digest(self):
        legs = [encode_connection("late@0", "mill", "pier", 1400, 1438), encode_connection("owl@0", "pier", "dock", 1443, 1460)]
        journey = encode_journey("mill", "dock", 1380, 1460, tuple(legs))
        self.assertEqual(journey, {"origin": "mill", "target": "dock", "depart": 1380, "arrive": 1460, "legs": legs})
        copied = decode_journey(journey); copied["legs"][0]["dep"] = 0
        self.assertEqual(journey["legs"][0]["dep"], 1400)
        walked = [encode_connection("late@0", "mill", "hub", 1400, 1430), encode_connection("ferry@0", "quay", "dock", 1435, 1475)]
        self.assertEqual(encode_journey("mill", "dock", 1400, 1475, walked)["arrive"], 1475)
        for bad in (None, {**journey, "extra": 1}, {**journey, "target": "mill"}, {**journey, "depart": 1401},
                    {**journey, "arrive": 1461}, {**journey, "origin": "hub"}, {**journey, "target": "pier"},
                    {**journey, "legs": []}, {**journey, "legs": tuple(legs)}, {**journey, "legs": [legs[0], {**legs[1], "dep": 1437}]},
                    {**journey, "legs": [legs[0], {**legs[1], "trip": "late@0"}]}, {**journey, "legs": [{**legs[0], "dep": True}, legs[1]]},
                    {**journey, "depart": 4321}, {**journey, "legs": [legs[0], {**legs[1], "extra": 1}]}):
            self.assertEqual(code(self, decode_journey, bad), "malformed_journey")
        hops = [encode_connection(f"t{index}", f"s{index}", f"s{index + 1}", index * 2, index * 2 + 1)
                for index in range(MAX_LEGS + 1)]
        longest = {"origin": "s0", "target": "s16", "depart": 0, "arrive": 31, "legs": hops[:MAX_LEGS]}
        self.assertEqual(len(decode_journey(longest)["legs"]), MAX_LEGS)
        too_long = {"origin": "s0", "target": "s17", "depart": 0, "arrive": 33, "legs": hops}
        self.assertEqual(code(self, decode_journey, too_long), "malformed_journey")
        with self.assertRaises(ValueError): encode_journey("mill", "dock", 1380, 1460, "legs")
        with self.assertRaises(ValueError): encode_journey("mill", "dock", 1380, 1460, [])
        self.assertEqual(canonical({"b": 1, "a": None}), '{"a":null,"b":1}')
        self.assertEqual(journey_digest(journey), hashlib.sha256(canonical(journey).encode("utf-8")).hexdigest())
        self.assertEqual(code(self, journey_digest, {**journey, "legs": []}), "malformed_journey")
class TimetableTest(unittest.TestCase):
    def test_spec_example_expand(self):
        trips = example()
        week = expand(trips, 2)
        self.assertEqual(week[4], encode_trip("late@1", "owl@1", [["mill", 2840], ["hub", 2870], ["pier", 2878]]))
        self.assertEqual([trip["trip"] for trip in week], ["late@0", "owl@0", "early@0", "ferry@0", "late@1", "owl@1",
                                                         "early@1", "ferry@1"])
        self.assertEqual([trip["block"] for trip in week[:4]], ["owl@0", "owl@0", None, None])
        self.assertEqual(week[6]["stops"], [["pier", 1460], ["dock", 1480]])
        self.assertEqual(expand(tuple(trips), 1), week[:4])
        week[0]["stops"][0][1] = 0
        self.assertEqual(trips[0]["stops"][0][1], 1400)
        edge = encode_trip("edge", None, [["mill", 0], ["hub", 1440]])
        self.assertEqual(expand([edge], 3)[2]["stops"], [["mill", 2880], ["hub", 4320]])
    def test_expand_validation_order(self):
        trips, suffixed = example(), encode_trip("late@1", None, [["mill", 1], ["hub", 2]])
        for args in (({}, 1), (trips, 0), (trips, 4), (trips, True), (trips, 2.0)):
            with self.assertRaises(ValueError): expand(*args)
        self.assertEqual(code(self, expand, [None] * 65, 2), "capacity")
        self.assertEqual(code(self, expand, [trips[0], None], 1), "malformed_trip")
        self.assertEqual(code(self, expand, [suffixed, None], 1), "malformed_trip")
        self.assertEqual(code(self, expand, [trips[0], trips[0], suffixed], 1), "day_suffix")
        self.assertEqual(code(self, expand, [encode_trip("late", "owl@0", [["mill", 1], ["hub", 2]])], 1), "day_suffix")
        late = encode_trip("late", None, [["mill", 1400], ["hub", 1500]])
        self.assertEqual(code(self, expand, [late, late], 3), "duplicate")
        self.assertEqual(code(self, expand, [late], 3), "capacity")
        self.assertEqual(len(expand([late], 2)), 2)
    def test_spec_example_connections(self):
        table = connections(expand(example(), 2))
        self.assertEqual([[c["dep"], c["trip"], c["from"]] for c in table],
                         [[20, "early@0", "pier"], [1400, "late@0", "mill"], [1430, "late@0", "hub"],
                          [1435, "ferry@0", "quay"], [1443, "owl@0", "pier"], [1460, "early@1", "pier"],
                          [2840, "late@1", "mill"], [2870, "late@1", "hub"], [2875, "ferry@1", "quay"],
                          [2883, "owl@1", "pier"]])
        self.assertEqual(table[4], encode_connection("owl@0", "pier", "dock", 1443, 1460))
        ties = [encode_trip("b", None, [["pier", 5], ["dock", 9]]), encode_trip("a", None, [["quay", 5], ["dock", 9]]),
                encode_trip("c", None, [["mill", 5], ["dock", 8]])]
        self.assertEqual([c["trip"] for c in connections(ties)], ["c", "a", "b"])
        with self.assertRaises(ValueError): connections({})
        self.assertEqual(code(self, connections, [None] * 129), "capacity")
        self.assertEqual(code(self, connections, [ties[0], None, ties[0]]), "malformed_trip")
        self.assertEqual(code(self, connections, [ties[0], ties[0]]), "duplicate")
        self.assertEqual(len(connections([long_trip(f"t{index}", index) for index in range(66)])), 66 * (MAX_CALLS - 1))
        self.assertEqual(code(self, connections, [long_trip(f"t{index}", index) for index in range(67)]), "capacity")
    def test_spec_example_departures(self):
        week = expand(example(), 2)
        board = departures(week, "pier", parse_clock("23:30"), parse_clock("24:30"))
        self.assertEqual(board, [[1443, "owl@0", "dock"], [1460, "early@1", "dock"]])
        self.assertEqual(departures(week, "dock", 0, MAX_TIME), [])
        self.assertEqual(departures(week, "mill", 0, MAX_TIME), [[1400, "late@0", "hub"], [2840, "late@1", "hub"]])
        self.assertEqual(departures(tuple(week), "pier", 1443, 1443), [[1443, "owl@0", "dock"]])
        ties = [encode_trip("b", None, [["pier", 5], ["dock", 9]]), encode_trip("a", None, [["pier", 5], ["quay", 7]])]
        self.assertEqual(departures(ties, "pier", 0, 5), [[5, "a", "quay"], [5, "b", "dock"]])
        for args in (({}, "pier", 0, 1), (week, "Pier", 0, 1), (week, "pier", 10, 5), (week, "pier", True, 5),
                     (week, "pier", 0, 4321), ([None] * 129, Text("pier"), 0, 1)):
            with self.assertRaises(ValueError): departures(*args)
        self.assertEqual(code(self, departures, [None] * 129, "pier", 0, 1), "capacity")
        self.assertEqual(code(self, departures, [week[0], None], "pier", 0, 1), "malformed_trip")
        self.assertEqual(code(self, departures, [week[0], week[0]], "pier", 0, 1), "duplicate")
''' + _TEST_MAIN
SEED_TIMETABLE_TEST = _TEST_HEAD + '''from transit.contract import (LEGACY, ContractError, clock, decode_trip, decode_transfer, encode_connection,
                              encode_transfer, encode_trip, parse_clock)
from transit.timetable import connections, departures, expand
def legacy():
    return [encode_trip("late", [["mill", 1300], ["hub", 1330], ["pier", 1338]]),
            encode_trip("early", [["pier", 20], ["dock", 40]])]
class LegacyTimetableTest(unittest.TestCase):
    def test_legacy_clock_and_wire(self):
        self.assertEqual(LEGACY, "transit_earliest_v0")
        self.assertEqual((parse_clock("23:58"), parse_clock("00:20"), clock(1438), clock(80)), (1438, 20, "23:58", "01:20"))
        with self.assertRaises(ContractError): parse_clock("7:00")
        trip = legacy()[0]
        self.assertEqual(trip, {"id": "late", "calls": [["mill", "21:40"], ["hub", "22:10"], ["pier", "22:18"]]})
        self.assertEqual(decode_trip(trip), trip)
        self.assertEqual(decode_transfer(encode_transfer("pier", "pier", 10)), {"a": "pier", "b": "pier", "min": 10})
        self.assertEqual(encode_connection("late", "mill", "hub", 1300, 1330),
                         {"run": "late", "board": "mill", "alight": "hub", "leave": "21:40", "reach": "22:10"})
    def test_legacy_expand_connections_and_board(self):
        week = expand(legacy(), 2)
        self.assertEqual([trip["id"] for trip in week], ["late@0", "early@0", "late@1", "early@1"])
        self.assertEqual(week[0]["calls"], legacy()[0]["calls"])
        table = connections(legacy())
        self.assertEqual([(item["run"], item["board"], item["leave"]) for item in table],
                         [("early", "pier", "00:20"), ("late", "mill", "21:40"), ("late", "hub", "22:10")])
        self.assertEqual(departures(legacy(), "pier", "00:00", "01:00"), [["00:20", "early", "dock"]])
        self.assertEqual(departures(legacy(), "mill", "21:00", "22:00"), [["21:40", "late", "hub"]])
''' + _TEST_MAIN
assert GOLD_CONTRACT.count("MAX_TRIPS = 128") == 1
assert all("transit_earliest_v1" not in text for text in (SEED_CONTRACT, SEED_TIMETABLE, SEED_TIMETABLE_TEST))
assert "#" not in GOLD_CONTRACT + GOLD_TIMETABLE + SEED_CONTRACT + SEED_TIMETABLE + GOLD_TIMETABLE_TEST + SEED_TIMETABLE_TEST
