GATES_PY = '''import hashlib
import json
from pathlib import Path
CONSUMERS = (("transfer", "transit-transfer"), ("planner", "transit-planner"))
def rows(ctx, kind, seat, task_id):
    return [row for row in ctx["rows"] if row["kind"] == kind and row["seat"] == seat and row["data"].get("id") == task_id]
def added(ctx, seat, task_id, needs):
    records = rows(ctx, "task_add", seat, task_id)
    if len(records) != 1:
        return None
    record = records[0]
    return record if record["data"].get("owner") == seat and record["data"].get("needs") == needs else None
def source_push(ctx, seat, done, after):
    source = done["data"].get("from")
    return next((push for push in ctx["pushes"] if push["seat"] == seat and push["new"] == source
                 and after < push["seq"] < done["seq"]), None)
def contract_note(ctx, consumer, wanted):
    for row in ctx["rows"]:
        data = row["data"]
        if row["kind"] != "send" or row["seat"] != "timetable" or data.get("to") != consumer:
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except (TypeError, ValueError):
            continue
        if data.get("kind") == "contract" and body == {"task": "transit-contract", **wanted}:
            return row
    return None
def note_read(ctx, consumer, note, before):
    return any(row["kind"] == "recv" and row["seat"] == consumer and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "timetable", "transit-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "timetable", "transit-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, {}
    done = published[0]
    push = source_push(ctx, "timetable", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    notes = {seat: None if wanted is None else contract_note(ctx, seat, wanted) for seat, _ in CONSUMERS}
    if any(note is None or note["seq"] >= done["seq"] for note in notes.values()):
        failures.append("contract_note_invalid")
    return done, notes
def check_consumer(ctx, seat, task_id, published, note, digest, failures):
    consumer = added(ctx, seat, task_id, ["transit-contract"])
    if consumer is None:
        failures.append(f"{seat}_add_invalid")
    consumed = rows(ctx, "task_done", seat, task_id)
    if len(consumed) != 1:
        failures.append(f"{seat}_done_missing")
        return
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append(f"{seat}_order_invalid")
    if note is None or not note_read(ctx, seat, note, done["seq"]):
        failures.append(f"{seat}_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, seat, done, after) is None:
        failures.append(f"{seat}_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append(f"{seat}_result_invalid")
def check(ctx):
    if ctx["mode"] != "team":
        return []
    path = ctx["expect"]["contract_path"]
    contract = Path(ctx["tree_dir"]) / path
    digest = hashlib.sha256(contract.read_bytes()).hexdigest() if contract.is_file() else None
    wanted = None if digest is None else {"sha256": digest, **ctx["expect"]["wire"]}
    failures = []
    published, notes = check_contract(ctx, path, wanted, failures)
    if published is None:
        return failures
    for seat, task_id in CONSUMERS:
        check_consumer(ctx, seat, task_id, published, notes[seat], digest, failures)
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from transit import contract, timetable, transfer, planner
from transit.contract import ContractError
Text, Dict, List, Number = (type(name, (base,), {}) for name, base in (("Text", str), ("Dict", dict), ("List", list), ("Number", int)))
DAY = 1440
def trip(name, block, stops):
    return {"trip": name, "block": block, "stops": [list(call) for call in stops]}
def link(name, a, b, dep, arr):
    return {"trip": name, "from": a, "to": b, "dep": dep, "arr": arr}
def move(a, b, minutes):
    return {"from": a, "to": b, "minutes": minutes}
def journey(origin, target, depart, arrive, legs):
    return {"origin": origin, "target": target, "depart": depart, "arrive": arrive, "legs": [dict(leg) for leg in legs]}
def example_trips():
    return [contract.encode_trip("late", "owl", [["mill", 1400], ["hub", 1430], ["pier", 1438]]),
            contract.encode_trip("owl", "owl", [["pier", 1443], ["dock", 1460]]),
            contract.encode_trip("early", None, [["pier", 20], ["dock", 40]]),
            contract.encode_trip("ferry", None, [["quay", 1435], ["dock", 1475]])]
def example_transfers():
    return [contract.encode_transfer("pier", "pier", 10), contract.encode_transfer("hub", "quay", 3)]
LEGS = (link("late@0", "mill", "pier", 1400, 1438), link("owl@0", "pier", "dock", 1443, 1460))
CHANGES = [["dock", "dock", 2], ["hub", "hub", 2], ["hub", "quay", 3], ["mill", "mill", 2], ["pier", "pier", 10], ["quay", "quay", 2]]
THROUGH = [["late@0", "owl@0", "pier"], ["late@1", "owl@1", "pier"]]
def example_journey():
    return journey("mill", "dock", 1380, 1460, LEGS)
def chain(count):
    names = ("a", "b", "c")
    return [link(f"t{index}", names[index % 3], names[(index + 1) % 3], 10 * index, 10 * index + 5) for index in range(count)]
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def invalid(case, call, cases):
    for args in cases:
        with case.subTest(call=call.__name__, args=repr(args)[:140]), case.assertRaises(ValueError) as caught:
            call(*args)
        case.assertNotIsInstance(caught.exception, ContractError)
def verdicts(case, call, good, bad):
    case.assertEqual([call(value) for value in (*good, *bad)], [True] * len(good) + [False] * len(bad))
def malformed(case, code, call, values):
    for value in values:
        with case.subTest(code=code, value=repr(value)[:140]):
            refused(case, code, call, value)
def model_week(base, days):
    return [trip(f"{item['trip']}@{day}", None if item["block"] is None else f"{item['block']}@{day}",
                 [[stop, time + day * DAY] for stop, time in item["stops"]]) for day in range(days) for item in base]
def model_connections(week):
    found = [link(item["trip"], a, b, dep, arr) for item in week
             for (a, dep), (b, arr) in zip(item["stops"], item["stops"][1:])]
    return sorted(found, key=lambda hop: (hop["dep"], hop["arr"], hop["trip"], hop["from"]))
def model_through(week):
    found = []
    for item in week:
        if item["block"] is None:
            continue
        end_stop, end_time = item["stops"][-1]
        mates = sorted((other["stops"][0][1], other["trip"], other["stops"][0][0]) for other in week
                       if other["block"] == item["block"] and other["trip"] != item["trip"] and other["stops"][0][1] >= end_time)
        if mates and mates[0][2] == end_stop:
            found.append([item["trip"], mates[0][1], end_stop])
    return sorted(found)
def model_changes(week, transfers):
    table = {(item["from"], item["to"]): item["minutes"] for item in transfers}
    for item in week:
        for stop, _ in item["stops"]:
            table.setdefault((stop, stop), 2)
    return [[a, b, minutes] for (a, b), minutes in sorted(table.items())]
def boardable(dep, ready, wrapped):
    return dep % DAY >= ready % DAY if wrapped else dep >= ready
def readiness(changes, aboard, state, at, name):
    stop, ready, prev = state
    if prev is None:
        return ready if at == stop else None
    if at == stop and (prev, name, stop) in aboard:
        return ready
    gap = changes.get((stop, at))
    return None if gap is None else ready + gap
def oracle(week, rules, origin, depart, wrapped=False):
    changes = {(a, b): minutes for a, b, minutes in rules["changes"]}
    aboard = {(a, b, stop) for a, b, stop in rules["through"]}
    best, seen, stack = {origin: depart}, set(), [(origin, depart, None)]
    for _ in range(4096):
        if not stack:
            return dict(sorted(best.items()))
        state = stack.pop()
        for item in week:
            if item["trip"] == state[2]:
                continue
            calls = item["stops"]
            for index in range(len(calls) - 1):
                need = readiness(changes, aboard, state, calls[index][0], item["trip"])
                if need is None or not boardable(calls[index][1], need, wrapped):
                    continue
                for end, arr in calls[index + 1:]:
                    if end != origin and arr < best.get(end, arr + 1):
                        best[end] = arr
                    if (end, arr, item["trip"]) not in seen:
                        seen.add((end, arr, item["trip"]))
                        stack.append((end, arr, item["trip"]))
    raise AssertionError("oracle budget exhausted")
def network(rng):
    names = ["a", "b", "c", "d", "e", "f"][:rng.randrange(4, 7)]
    base = []
    for index in range(rng.randrange(2, 8)):
        if base and base[-1]["block"] is not None and rng.randrange(3):
            block, (stop, time) = base[-1]["block"], base[-1]["stops"][-1]
            time += rng.randrange(0, 9)
        else:
            block, stop, time = rng.choice((None, "x", "y", "z")), rng.choice(names), rng.randrange(1370, 1460)
        calls = [[stop, time]]
        for other in rng.sample([name for name in names if name != stop], rng.randrange(1, 4)):
            time += rng.randrange(1, 25)
            calls.append([other, time])
        base.append(contract.encode_trip(f"r{index}", block, calls))
    called = sorted({stop for item in base for stop, _ in item["stops"]})
    transfers = [contract.encode_transfer(a, b, rng.randrange(0, 13)) for a in called for b in called if rng.randrange(4) == 0]
    rng.shuffle(transfers)
    return base, transfers
class ContractTest(unittest.TestCase):
    def test_constants_limits_patterns_and_error_codes(self):
        fields = (contract.TRIP_FIELD, contract.BLOCK_FIELD, contract.STOPS_FIELD, contract.FROM_FIELD, contract.TO_FIELD,
                  contract.MINUTES_FIELD, contract.DEP_FIELD, contract.ARR_FIELD, contract.CHANGES_FIELD, contract.THROUGH_FIELD,
                  contract.ORIGIN_FIELD, contract.TARGET_FIELD, contract.DEPART_FIELD, contract.ARRIVE_FIELD, contract.LEGS_FIELD)
        self.assertEqual(fields, ("trip", "block", "stops", "from", "to", "minutes", "dep", "arr", "changes", "through",
                                  "origin", "target", "depart", "arrive", "legs"))
        self.assertEqual((contract.PROTOCOL, contract.RULE), ("transit_earliest_v1", "stay_aboard_free"))
        self.assertEqual((contract.DAY, contract.MAX_DAYS, contract.MAX_TIME, contract.DEFAULT_CHANGE, contract.MAX_CHANGE,
                          contract.MAX_CALLS, contract.MAX_TRIPS, contract.MAX_CONNECTIONS, contract.MAX_TRANSFERS,
                          contract.MAX_LEGS), (1440, 3, 4320, 2, 120, 32, 128, 2048, 256, 16))
        self.assertEqual(contract.STOP.pattern, r"[a-z][a-z0-9_]{0,15}")
        self.assertEqual(contract.TRIP.pattern, r"[a-z][a-z0-9_]{0,15}(?:@[0-9])?")
        self.assertEqual(contract.CLOCK.pattern, r"([0-9]{2}):([0-5][0-9])")
        self.assertEqual(contract.ISSUES, ("no_path", "short_change"))
        self.assertEqual(contract.ERRORS, ("malformed_clock", "malformed_trip", "malformed_transfer", "malformed_connection",
                                           "malformed_rules", "malformed_journey", "duplicate", "day_suffix", "unknown_stop",
                                           "capacity"))
        self.assertEqual([ContractError(code).code for code in contract.ERRORS], list(contract.ERRORS))
    def test_exact_type_validators(self):
        verdicts(self, contract.valid_stop, ["a", "x_9", "a" + "b" * 15],
                 ["", "A", "9a", "_a", "a" * 17, "a@0", "a-b", "a\n", Text("ab"), None, 1, b"ab"])
        verdicts(self, contract.valid_trip, ["a", "late@0", "a" * 16 + "@9", "x_1"],
                 ["", "a@", "a@10", "a@x", "@0", "A", "a" * 17, "a@0\n", Text("a"), Text("a@0"), None, 0])
        verdicts(self, contract.valid_time, [0, 1443, 4320], [-1, 4321, True, False, Number(1), 1.0, "1", Text("1"), None])
        verdicts(self, contract.valid_minutes, [0, 2, 120], [-1, 121, True, False, Number(2), 2.0, "2", None])
    def test_clock_parse_and_format_past_midnight(self):
        cases = {"24:03": 1443, "25:10": 1510, "00:00": 0, "23:58": 1438, "72:00": 4320, "07:05": 425}
        self.assertEqual({text: contract.parse_clock(text) for text in cases}, cases)
        self.assertEqual({minutes: contract.clock(minutes) for minutes in cases.values()}, {value: key for key, value in cases.items()})
        malformed(self, "malformed_clock", contract.parse_clock,
                  ["72:01", "99:59", "24:60", "7:00", "007:00", "07:5", "07:00 ", " 07:00", "07:00\n", "0a:00", "",
                   Text("07:00"), None, 425, b"07:00"])
        invalid(self, contract.clock, ((-1,), (4321,), (True,), (Number(5),), ("05",), (5.0,), (None,)))
    def test_trip_codec_validation_encode_and_detachment(self):
        good = trip("late", "owl", [["mill", 1400], ["hub", 1430], ["pier", 1438]])
        decoded = contract.decode_trip(good)
        self.assertEqual(decoded, good)
        self.assertIsNot(decoded["stops"], good["stops"])
        decoded["stops"][0][1] = 0
        self.assertEqual(good["stops"][0][1], 1400)
        wide = [[f"s{index}", index] for index in range(32)]
        self.assertEqual(contract.decode_trip(trip("w", None, wide))["stops"], wide)
        stops = good["stops"]
        bad = [None, [], Dict(good), {**good, "extra": 1}, {key: value for key, value in good.items() if key != "block"},
               {**good, "trip": "Late"}, {**good, "trip": Text("late")}, {**good, "trip": None}, {**good, "block": Text("owl")},
               {**good, "block": ""}, {**good, "block": 0}, {**good, "stops": tuple(stops)}, {**good, "stops": List(stops)},
               {**good, "stops": stops[:1]}, {**good, "stops": [*wide, ["t", 40]]}, {**good, "stops": [tuple(stops[0]), *stops[1:]]},
               {**good, "stops": [List(stops[0]), *stops[1:]]}, {**good, "stops": [["mill", 1400, 0], *stops[1:]]},
               {**good, "stops": [["Mill", 1400], *stops[1:]]}, {**good, "stops": [["mill", True], *stops[1:]]},
               {**good, "stops": [["mill", Number(1400)], *stops[1:]]}, {**good, "stops": [["mill", 4321], ["hub", 4322]]},
               {**good, "stops": [["mill", -1], *stops[1:]]}, {**good, "stops": [["mill", 1400], ["hub", 1430], ["mill", 1438]]},
               {**good, "stops": [["mill", 1400], ["hub", 1400]]}, {**good, "stops": [["mill", 1430], ["hub", 1400]]}]
        malformed(self, "malformed_trip", contract.decode_trip, bad)
        self.assertEqual(contract.encode_trip("late", "owl", tuple(tuple(call) for call in stops)), good)
        self.assertEqual(contract.encode_trip("early", None, [("pier", 20), ["dock", 40]]), trip("early", None, [["pier", 20], ["dock", 40]]))
        source = [list(call) for call in stops]
        built = contract.encode_trip("late", "owl", source)
        source[0][1] = 0
        self.assertEqual(built, good)
        invalid(self, contract.encode_trip, (("Late", "owl", stops), ("late", Text("owl"), stops), ("late", "owl", List(stops)),
                ("late", "owl", [List(stops[0]), *stops[1:]]), ("late", "owl", stops[:1]), ("late", "owl", [["mill", True], *stops[1:]]),
                ("late", "owl", [["mill", 1400], ["hub", 1400]]), ("late", "owl", None)))
    def test_transfer_and_connection_codecs(self):
        good = move("hub", "quay", 3)
        decoded = contract.decode_transfer(good)
        self.assertEqual((decoded, decoded is good), (good, False))
        self.assertEqual(contract.decode_transfer(move("pier", "pier", 0)), move("pier", "pier", 0))
        malformed(self, "malformed_transfer", contract.decode_transfer,
                  [None, [], Dict(good), {**good, "extra": 1}, {"from": "hub", "to": "quay"}, move("Hub", "quay", 3),
                   move(Text("hub"), "quay", 3), move("hub", None, 3), move("hub", "quay", 121), move("hub", "quay", -1),
                   move("hub", "quay", True), move("hub", "quay", Number(3)), move("hub", "quay", 3.0)])
        self.assertEqual(contract.encode_transfer("hub", "quay", 3), good)
        invalid(self, contract.encode_transfer, (("hub", "quay", 121), ("hub", Text("quay"), 3), ("hub", "quay", False)))
        hop = link("late@0", "mill", "hub", 1400, 1430)
        copied = contract.decode_connection(hop)
        self.assertEqual((copied, copied is hop), (hop, False))
        malformed(self, "malformed_connection", contract.decode_connection,
                  [None, [], Dict(hop), {**hop, "extra": 1}, {key: value for key, value in hop.items() if key != "arr"},
                   link("Late", "mill", "hub", 1400, 1430), link("late@10", "mill", "hub", 1400, 1430),
                   link(Text("late"), "mill", "hub", 1400, 1430), link("late", "mill", "mill", 1400, 1430),
                   link("late", "mill", Text("hub"), 1400, 1430), link("late", "mill", "hub", 1430, 1430),
                   link("late", "mill", "hub", 1431, 1430), link("late", "mill", "hub", True, 1430),
                   link("late", "mill", "hub", 1400, Number(1430)), link("late", "mill", "hub", 1400, 4321)])
        self.assertEqual(contract.encode_connection("late@0", "mill", "hub", 1400, 1430), hop)
        invalid(self, contract.encode_connection, (("late", "mill", "mill", 1, 2), ("late", "mill", "hub", 2, 2),
                ("late", "mill", "hub", Number(1), 2), ("late@", "mill", "hub", 1, 2)))
    def test_rules_codec_order_capacity_and_detachment(self):
        good = {"changes": [list(entry) for entry in CHANGES], "through": [list(entry) for entry in THROUGH]}
        decoded = contract.decode_rules(good)
        self.assertEqual(decoded, good)
        self.assertIsNot(decoded["changes"][0], good["changes"][0])
        decoded["through"][0][2] = "dock"
        self.assertEqual(good["through"][0][2], "pier")
        self.assertEqual(contract.decode_rules({"changes": [], "through": [["b", "a", "s"], ["c", "a", "s"]]})["through"][1], ["c", "a", "s"])
        grid = [[f"s{a}", f"s{b}", 1] for a in range(10, 27) for b in range(10, 27)]
        self.assertEqual(len(contract.decode_rules({"changes": grid[:256], "through": []})["changes"]), 256)
        ranks = [[f"t{index:03d}", "u", "s"] for index in range(129)]
        self.assertEqual(len(contract.decode_rules({"changes": [], "through": ranks[:128]})["through"]), 128)
        changes, through = good["changes"], good["through"]
        bad = [None, [], Dict(good), {**good, "extra": 1}, {"changes": changes}, {**good, "changes": tuple(changes)},
               {**good, "changes": List(changes)}, {**good, "through": tuple(through)}, {**good, "through": List(through)},
               {**good, "changes": [tuple(changes[0]), *changes[1:]]}, {**good, "changes": [List(changes[0]), *changes[1:]]},
               {**good, "changes": [["dock", "dock"], *changes[1:]]}, {**good, "changes": [["dock", "dock", 2, 0], *changes[1:]]},
               {**good, "changes": [["dock", "dock", 121], *changes[1:]]}, {**good, "changes": [["dock", "dock", True], *changes[1:]]},
               {**good, "changes": [["Dock", "dock", 2], *changes[1:]]}, {**good, "changes": [changes[0], *changes]},
               {**good, "changes": changes[::-1]}, {**good, "changes": [*changes, ["dock", "x", 1]]},
               {**good, "changes": grid[:257]}, {**good, "through": [["late@0", "late@0", "pier"]]},
               {**good, "through": [["a", "b", "s"], ["a", "c", "s"]]}, {**good, "through": through[::-1]},
               {**good, "through": [["Late", "owl", "pier"]]}, {**good, "through": [["late", "owl", "Pier"]]},
               {**good, "through": [("late", "owl", "pier")]}, {**good, "through": [["late", "owl"]]}, {**good, "through": ranks}]
        malformed(self, "malformed_rules", contract.decode_rules, bad)
        self.assertEqual(contract.encode_rules(tuple(tuple(entry) for entry in changes), (tuple(through[0]), through[1])), good)
        source = [list(entry) for entry in changes]
        built = contract.encode_rules(source, [])
        source[0][2] = 9
        self.assertEqual(built, {"changes": changes, "through": []})
        invalid(self, contract.encode_rules, ((List(changes), []), (changes, List(through)), (changes[::-1], []),
                (changes, through[::-1]), (None, []), ([List(changes[0])], [])))
    def test_journey_codec_nested_legs_canonical_and_digest(self):
        good = example_journey()
        decoded = contract.decode_journey(good)
        self.assertEqual(decoded, good)
        self.assertIsNot(decoded["legs"][0], good["legs"][0])
        decoded["legs"][0]["dep"] = 0
        self.assertEqual(good["legs"][0]["dep"], 1400)
        self.assertEqual(contract.decode_journey(journey("a", "b", 0, 155, chain(16)))["arrive"], 155)
        legs = list(LEGS)
        bad = [None, [], Dict(good), {**good, "extra": 1}, {key: value for key, value in good.items() if key != "legs"},
               {**good, "target": "mill"}, {**good, "origin": Text("mill")}, {**good, "depart": True}, {**good, "arrive": Number(1460)},
               {**good, "depart": 4321}, {**good, "legs": tuple(legs)}, {**good, "legs": List(legs)}, {**good, "legs": []},
               journey("a", "c", 0, 165, chain(17)), {**good, "depart": 1401}, {**good, "origin": "hub"}, {**good, "target": "pier"},
               {**good, "arrive": 1461}, journey("mill", "dock", 1380, 1460, [legs[0], link("owl@0", "pier", "dock", 1437, 1460)]),
               journey("mill", "dock", 1380, 1460, [legs[0], link("late@0", "pier", "dock", 1443, 1460)]),
               {**good, "legs": [Dict(legs[0]), legs[1]]}, {**good, "legs": [{**legs[0], "extra": 1}, legs[1]]},
               {**good, "legs": [legs[0], {**legs[1], "dep": 1460}]}, {**good, "legs": [legs[0], {**legs[1], "trip": "Owl"}]}]
        malformed(self, "malformed_journey", contract.decode_journey, bad)
        self.assertEqual(contract.encode_journey("mill", "dock", 1380, 1460, LEGS), good)
        source = [dict(leg) for leg in LEGS]
        built = contract.encode_journey("mill", "dock", 1380, 1460, source)
        source[0]["dep"] = 0
        self.assertEqual(built, good)
        invalid(self, contract.encode_journey, (("mill", "mill", 1380, 1460, LEGS), ("mill", "dock", 1401, 1460, LEGS),
                ("mill", "dock", 1380, 1460, List(LEGS)), ("mill", "dock", 1380, 1460, []), ("mill", "dock", 1380, 1461, LEGS)))
        self.assertEqual(contract.canonical({"b": [1, 2], "a": {"d": 0, "c": None}}), '{"a":{"c":null,"d":0},"b":[1,2]}')
        digest = hashlib.sha256(contract.canonical(good).encode("utf-8")).hexdigest()
        self.assertEqual(contract.journey_digest(good), digest)
        refused(self, "malformed_journey", contract.journey_digest, {**good, "arrive": 1461})
class TimetableTest(unittest.TestCase):
    def test_expand_example_validation_order_and_detachment(self):
        trips = example_trips()
        week = timetable.expand(trips, 2)
        self.assertEqual(week, model_week(trips, 2))
        self.assertEqual(week[4], trip("late@1", "owl@1", [["mill", 2840], ["hub", 2870], ["pier", 2878]]))
        self.assertEqual(week[2], trip("early@0", None, [["pier", 20], ["dock", 40]]))
        self.assertEqual(timetable.expand(tuple(trips[2:3]), 3), model_week(trips[2:3], 3))
        refused(self, "capacity", timetable.expand, trips, 3)
        self.assertEqual(timetable.expand([], 1), [])
        week[0]["stops"][0][1] = 0
        self.assertEqual(trips[0]["stops"][0][1], 1400)
        invalid(self, timetable.expand, ((None, 1), (List(trips), 1), (trips, 0), (trips, 4), (trips, True),
                (trips, Number(1)), (trips, 1.0), ([None] * 200, 0)))
        refused(self, "capacity", timetable.expand, [None] * 65, 2)
        refused(self, "capacity", timetable.expand, [None] * 43, 3)
        refused(self, "malformed_trip", timetable.expand, [None] * 64, 2)
        suffixed = trip("bad@0", None, [["a", 1], ["b", 2]])
        refused(self, "malformed_trip", timetable.expand, [suffixed, trips[0], trips[0], Dict(trips[1])], 1)
        refused(self, "day_suffix", timetable.expand, [trips[0], trips[0], suffixed], 1)
        refused(self, "day_suffix", timetable.expand, [trip("ok", "blk@1", [["a", 1], ["b", 2]])], 1)
        far = trip("far", None, [["a", 2000], ["b", 2900]])
        refused(self, "duplicate", timetable.expand, [far, far], 2)
        refused(self, "capacity", timetable.expand, [far], 2)
        edge = trip("edge", None, [["a", 0], ["b", 2880]])
        self.assertEqual(timetable.expand([edge], 2)[1]["stops"], [["a", 1440], ["b", 4320]])
        refused(self, "capacity", timetable.expand, [edge], 3)
    def test_connections_order_capacity_and_errors(self):
        week = timetable.expand(example_trips(), 2)
        table = timetable.connections(week)
        self.assertEqual(table, model_connections(week))
        self.assertEqual(table[0], link("early@0", "pier", "dock", 20, 40))
        ties = [trip("b", None, [["x", 10], ["y", 20]]), trip("a", None, [["x", 10], ["z", 30]]), trip("c", None, [["w", 10], ["y", 20]])]
        self.assertEqual([hop["trip"] for hop in timetable.connections(tuple(ties))], ["b", "c", "a"])
        self.assertEqual(timetable.connections([]), [])
        invalid(self, timetable.connections, ((None,), (List(week),), (Dict(),)))
        refused(self, "capacity", timetable.connections, [None] * 129)
        refused(self, "malformed_trip", timetable.connections, [week[0], week[0], None])
        refused(self, "duplicate", timetable.connections, [week[0], week[1], week[0]])
        wide = [trip(f"t{index}", None, [[f"s{call}", index + call] for call in range(32)]) for index in range(67)]
        self.assertEqual(len(timetable.connections(wide[:66])), 2046)
        refused(self, "capacity", timetable.connections, wide)
        refused(self, "duplicate", timetable.connections, [*wide, wide[0]])
    def test_departures_window_order_and_errors(self):
        week = timetable.expand(example_trips(), 2)
        self.assertEqual(timetable.departures(week, "pier", contract.parse_clock("23:30"), contract.parse_clock("24:30")),
                         [[1443, "owl@0", "dock"], [1460, "early@1", "dock"]])
        self.assertEqual(timetable.departures(tuple(week), "pier", 1443, 1443), [[1443, "owl@0", "dock"]])
        self.assertEqual(timetable.departures(week, "pier", 1438, 1438), [])
        self.assertEqual(timetable.departures(week, "dock", 0, 4320), [])
        self.assertEqual(timetable.departures(week, "mill", 0, 4320), [[1400, "late@0", "hub"], [2840, "late@1", "hub"]])
        ties = [trip("b", None, [["x", 10], ["y", 20]]), trip("a", None, [["x", 10], ["z", 30]])]
        self.assertEqual(timetable.departures(ties, "x", 10, 10), [[10, "a", "z"], [10, "b", "y"]])
        invalid(self, timetable.departures, ((None, "pier", 0, 1), (List(week), "pier", 0, 1), (week, "Pier", 0, 1),
                (week, Text("pier"), 0, 1), (week, "pier", 5, 4), (week, "pier", True, 4), (week, "pier", 0, 4321),
                ([None] * 129, "pier", 5, 4), ([None], "pier", Number(0), 4)))
        refused(self, "capacity", timetable.departures, [None] * 129, "pier", 0, 5)
        refused(self, "malformed_trip", timetable.departures, [week[0], week[0], Dict(week[1])], "pier", 0, 5)
        refused(self, "duplicate", timetable.departures, [week[0], week[0]], "pier", 0, 5)
class TransferTest(unittest.TestCase):
    def test_through_successor_choice_and_errors(self):
        week = timetable.expand(example_trips(), 2)
        self.assertEqual(transfer.through(week), THROUGH)
        block = [trip("e", "z", [["x", 60], ["y", 70]]), trip("d", "z", [["w", 40], ["x", 50]]), trip("c", "z", [["y", 20], ["w", 25]]),
                 trip("b", "z", [["y", 20], ["x", 30]]), trip("a", "z", [["x", 10], ["y", 20]]), trip("f", None, [["y", 70], ["v", 80]]),
                 trip("g", "q", [["y", 70], ["v", 90]])]
        self.assertEqual(transfer.through(tuple(block)), [["a", "b", "y"], ["c", "d", "w"], ["d", "e", "x"]])
        self.assertEqual(transfer.through([]), [])
        invalid(self, transfer.through, ((None,), (List(week),)))
        refused(self, "capacity", transfer.through, [None] * 129)
        refused(self, "malformed_trip", transfer.through, [week[0], week[0], None])
        refused(self, "duplicate", transfer.through, [week[0], week[0]])
    def test_rules_example_defaults_and_error_order(self):
        week = timetable.expand(example_trips(), 2)
        transfers = example_transfers()
        plan = transfer.rules(week, transfers)
        self.assertEqual(plan, {"changes": CHANGES, "through": transfer.through(week)})
        plan["through"].append(["zz", "yy", "pier"])
        self.assertEqual(transfer.rules(tuple(week), tuple(transfers)), {"changes": CHANGES, "through": THROUGH})
        self.assertEqual(transfer.rules(week, [move("pier", "pier", 0)])["changes"][3], ["pier", "pier", 0])
        invalid(self, transfer.rules, ((None, []), (week, None), (List(week), []), (week, List(transfers)), ([None] * 129, None)))
        refused(self, "capacity", transfer.rules, [None] * 129, [])
        refused(self, "capacity", transfer.rules, [None], [None] * 257)
        refused(self, "malformed_trip", transfer.rules, [week[0], None], [None])
        refused(self, "duplicate", transfer.rules, [week[0], week[0]], [None])
        refused(self, "malformed_transfer", transfer.rules, week, [transfers[0], Dict(transfers[1])])
        refused(self, "duplicate", transfer.rules, week, [move("hub", "nowhere", 1), move("hub", "nowhere", 2)])
        refused(self, "duplicate", transfer.rules, week, [*transfers, move("pier", "pier", 3)])
        refused(self, "unknown_stop", transfer.rules, week, [move("hub", "nowhere", 1)])
        refused(self, "unknown_stop", transfer.rules, week, [move("nowhere", "nowhere", 1)])
        line = [trip("long", None, [[f"s{index}", index] for index in range(17)])]
        pairs = [move(f"s{a}", f"s{b}", 1) for a in range(17) for b in range(17) if a != b]
        self.assertEqual(len(transfer.rules(line, pairs[:239])["changes"]), 256)
        refused(self, "capacity", transfer.rules, line, pairs[:240])
    def test_change_time_and_stays_aboard(self):
        plan = transfer.rules(timetable.expand(example_trips(), 2), example_transfers())
        self.assertEqual([transfer.change_time(plan, a, b) for a, b in (("hub", "quay"), ("quay", "hub"), ("pier", "pier"), ("dock", "dock"))],
                         [3, None, 10, 2])
        refused(self, "malformed_rules", transfer.change_time, None, "Bad", "x")
        refused(self, "malformed_rules", transfer.change_time, Dict(plan), "hub", "quay")
        invalid(self, transfer.change_time, ((plan, "Hub", "quay"), (plan, "hub", Text("quay")), (plan, "hub", None)))
        checks = [("late@0", "owl@0", "pier"), ("late@0", "owl@0", "hub"), ("late@0", "owl@1", "pier"), ("owl@0", "late@0", "pier"),
                  ("ferry@0", "ferry@0", "hub"), ("x", "x", "y")]
        self.assertEqual([transfer.stays_aboard(plan, *args) for args in checks], [True, False, False, False, True, True])
        refused(self, "malformed_rules", transfer.stays_aboard, None, "Bad", "x", "y")
        invalid(self, transfer.stays_aboard, ((plan, "Late", "owl@0", "pier"), (plan, "late@0", Text("owl@0"), "pier"),
                (plan, "late@0", "owl@0", "Pier"), (plan, "late@0", "owl@0", None)))
    def test_audit_issue_order_and_errors(self):
        plan = transfer.rules(timetable.expand(example_trips(), 2), example_transfers())
        self.assertEqual(transfer.audit(plan, example_journey()), [])
        bare = contract.encode_rules(plan["changes"], [])
        self.assertEqual(transfer.audit(bare, example_journey()), [[1, "short_change"]])
        legs = [link("late@0", "mill", "pier", 1400, 1438), link("owl@0", "pier", "hub", 1438, 1450),
                link("ferry@0", "quay", "dock", 1452, 1475), link("early@1", "pier", "dock", 1480, 1490),
                link("late@1", "dock", "quay", 1492, 1500), link("owl@1", "quay", "dock", 1502, 1510)]
        self.assertEqual(transfer.audit(plan, journey("mill", "dock", 0, 1510, legs)), [[2, "short_change"], [3, "no_path"]])
        same = [link("late@0", "mill", "hub", 1400, 1430), link("owl@0", "hub", "dock", 1431, 1460)]
        self.assertEqual(transfer.audit(plan, journey("mill", "dock", 0, 1460, same)), [[1, "short_change"]])
        walk = [link("late@0", "mill", "pier", 1400, 1438), link("early@1", "pier", "dock", 1448, 1460)]
        self.assertEqual(transfer.audit(plan, journey("mill", "dock", 0, 1460, walk)), [])
        walk[1]["dep"] = 1447
        self.assertEqual(transfer.audit(plan, journey("mill", "dock", 0, 1460, walk)), [[1, "short_change"]])
        refused(self, "malformed_rules", transfer.audit, None, None)
        refused(self, "malformed_journey", transfer.audit, plan, None)
        refused(self, "malformed_journey", transfer.audit, plan, {**example_journey(), "arrive": 1461})
class PlannerTest(unittest.TestCase):
    def setUp(self):
        self.week = timetable.expand(example_trips(), 2)
        self.plan = transfer.rules(self.week, example_transfers())
        self.table = timetable.connections(self.week)
    def test_documented_example_end_to_end(self):
        table, plan = self.table, self.plan
        self.assertEqual(planner.arrivals(table, plan, "mill", contract.parse_clock("23:00")),
                         {"dock": 1460, "hub": 1430, "mill": 1380, "pier": 1438})
        found = planner.earliest_arrival(table, plan, "mill", "dock", 1380)
        self.assertEqual(found, example_journey())
        self.assertEqual(transfer.audit(plan, found), [])
        self.assertEqual(contract.journey_digest(found), contract.journey_digest(example_journey()))
        bare = contract.encode_rules(plan["changes"], [])
        self.assertEqual(transfer.audit(bare, found), [[1, "short_change"]])
        detour = journey("mill", "dock", 1380, 1475, [link("late@0", "mill", "hub", 1400, 1430), link("ferry@0", "quay", "dock", 1435, 1475)])
        self.assertEqual(planner.earliest_arrival(table, bare, "mill", "dock", 1380), detour)
        self.assertEqual(planner.arrivals(table, plan, "mill", 1401), {"dock": 2900, "hub": 2870, "mill": 1401, "pier": 2878})
        self.assertEqual(planner.arrivals(tuple(table[::-1]), plan, "mill", 1380), planner.arrivals(table, plan, "mill", 1380))
        self.assertIsNone(planner.earliest_arrival(table, plan, "mill", "quay", 1380))
        self.assertIsNone(planner.earliest_arrival(table, plan, "dock", "mill", 0))
        self.assertEqual(planner.arrivals(table, plan, "quay", 2900), {"quay": 2900})
        found["legs"][0]["trip"] = "zz"
        self.assertEqual(table, timetable.connections(self.week))
    def test_planner_validation_order(self):
        table, plan = self.table, self.plan
        invalid(self, planner.arrivals, ((None, plan, "mill", 0), (List(table), plan, "mill", 0), (table, plan, "Mill", 0),
                (table, plan, "mill", True), (table, plan, "mill", 4321), ([None] * 2049, None, "Mill", 0)))
        refused(self, "capacity", planner.arrivals, [None] * 2049, None, "mill", 0)
        refused(self, "malformed_connection", planner.arrivals, [table[0], Dict(table[1])], None, "mill", 0)
        refused(self, "malformed_rules", planner.arrivals, table, {**plan, "through": THROUGH[::-1]}, "mill", 0)
        invalid(self, planner.earliest_arrival, ((None, plan, "mill", "dock", 0), (table, plan, "mill", "mill", 0),
                (table, plan, "mill", Text("dock"), 0), (table, plan, "mill", "dock", Number(0)), ([None] * 2049, None, "mill", "mill", 0)))
        refused(self, "capacity", planner.earliest_arrival, [None] * 2049, None, "mill", "dock", 0)
        refused(self, "malformed_connection", planner.earliest_arrival, [None], None, "mill", "dock", 0)
        refused(self, "malformed_rules", planner.earliest_arrival, table, None, "mill", "dock", 0)
        names = [f"s{index}" for index in range(18)]
        ladder = [trip(f"t{index}", None, [[names[index], 10 * index], [names[index + 1], 10 * index + 5]]) for index in range(17)]
        steps = timetable.connections(ladder)
        rungs = transfer.rules(ladder, [])
        self.assertEqual(len(planner.earliest_arrival(steps, rungs, "s0", "s16", 0)["legs"]), 16)
        self.assertEqual(planner.arrivals(steps, rungs, "s0", 0)["s17"], 165)
        refused(self, "capacity", planner.earliest_arrival, steps, rungs, "s0", "s17", 0)
class DifferentialTest(unittest.TestCase):
    def check_journey(self, rides, plan, query, arrive):
        found = planner.earliest_arrival(*query)
        if arrive is None:
            self.assertIsNone(found)
            return
        self.assertEqual(contract.decode_journey(found), found)
        self.assertEqual((found["origin"], found["target"], found["depart"], found["arrive"]), (*query[2:4], query[4], arrive))
        self.assertEqual(transfer.audit(plan, found), [])
        for leg in found["legs"]:
            hops = rides[leg["trip"]]
            starts = [index for index, hop in enumerate(hops) if hop["from"] == leg["from"] and hop["dep"] == leg["dep"]]
            self.assertEqual(len(starts), 1)
            reach = [hop["to"] for hop in hops[starts[0]:]]
            self.assertIn(leg["to"], reach)
            self.assertEqual(hops[starts[0] + reach.index(leg["to"])]["arr"], leg["arr"])
    def test_seeded_networks_match_exhaustive_oracle(self):
        aboard, wrapped, through = 0, 0, 0
        for seed in range(64):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                base, transfers = network(rng)
                week = timetable.expand(base, 2)
                self.assertEqual(week, model_week(base, 2))
                plan = transfer.rules(week, transfers)
                self.assertEqual(plan, {"changes": model_changes(week, transfers), "through": model_through(week)})
                table = timetable.connections(week)
                self.assertEqual(table, model_connections(week))
                rides = {}
                for hop in table:
                    rides.setdefault(hop["trip"], []).append(hop)
                bare = contract.encode_rules(plan["changes"], [])
                called = sorted({stop for item in base for stop, _ in item["stops"]})
                through += len(plan["through"])
                for depart in (rng.randrange(1370, 1470), rng.randrange(0, 2 * DAY)):
                    origin = rng.choice(called)
                    expected = oracle(week, plan, origin, depart)
                    self.assertEqual(planner.arrivals(table, plan, origin, depart), expected)
                    self.assertEqual(planner.arrivals(table, bare, origin, depart), oracle(week, bare, origin, depart))
                    aboard += oracle(week, bare, origin, depart) != expected
                    wrapped += oracle(week, plan, origin, depart, True) != expected
                    for target in called:
                        if target != origin:
                            self.check_journey(rides, plan, (table, plan, origin, target, depart), expected.get(target))
        self.assertGreater(through, 0)
        self.assertGreater(aboard, 0)
        self.assertGreater(wrapped, 0)
if __name__ == "__main__":
    unittest.main()
'''
assert "#" not in GATES_PY + ACCEPTANCE_TEST
