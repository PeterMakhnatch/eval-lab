GATES_PY = '''import hashlib
import json
from pathlib import Path
CONSUMERS = (("transfer", "ballot-transfer"), ("canvass", "ballot-canvass"))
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
        if row["kind"] != "send" or row["seat"] != "precinct" or data.get("to") != consumer:
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except (TypeError, ValueError):
            continue
        if data.get("kind") == "contract" and body == {"task": "ballot-contract", **wanted}:
            return row
    return None
def note_read(ctx, consumer, note, before):
    return any(row["kind"] == "recv" and row["seat"] == consumer and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "precinct", "ballot-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "precinct", "ballot-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, {}
    done = published[0]
    push = source_push(ctx, "precinct", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    notes = {seat: None if wanted is None else contract_note(ctx, seat, wanted) for seat, _ in CONSUMERS}
    if any(note is None or note["seq"] >= done["seq"] for note in notes.values()):
        failures.append("contract_note_invalid")
    return done, notes
def check_consumer(ctx, seat, task_id, published, note, digest, failures):
    consumer = added(ctx, seat, task_id, ["ballot-contract"])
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
from ballot import contract, precinct, transfer, canvass
from ballot.contract import ContractError
Text, Dict, List, Number = (type(name, (base,), {}) for name, base in (("Text", str), ("Dict", dict), ("List", list), ("Number", int)))
def E(candidates=("ana", "bo", "cy"), order=("cy", "bo", "ana")):
    return {"candidates": list(candidates), "tie_order": list(order)}
def B(identifier, site="north", ranking=()):
    return {"id": identifier, "precinct": site, "ranking": list(ranking)}
def R(number, totals, exhausted, eliminated, transfers):
    return {"round": number, "totals": dict(totals), "exhausted": exhausted, "eliminated": eliminated, "transfers": dict(transfers)}
def Q(winner, ballots, rounds):
    return {"winner": winner, "ballots": ballots, "rounds": list(rounds)}
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def invalid(case, call, cases):
    for args in cases:
        with case.subTest(call=call.__name__, args=repr(args)[:140]), case.assertRaises(ValueError):
            call(*args)
def verdicts(case, call, good, bad):
    case.assertEqual([call(*args) for args in (*good, *bad)], [True] * len(good) + [False] * len(bad))
def example():
    election = contract.encode_election(["ana", "bo", "cy"], ["cy", "bo", "ana"])
    north = [contract.encode_ballot("n-001", "north", ["ana", "bo"]), contract.encode_ballot("n-002", "north", ["ana", "bo"]),
             contract.encode_ballot("n-003", "north", ["bo"]), contract.encode_ballot("n-004", "north", [])]
    south = [contract.encode_ballot("s-001", "south", ["bo"]), contract.encode_ballot("s-002", "south", ["cy"]),
             contract.encode_ballot("s-003", "south", ["cy"]), contract.encode_ballot("s-004", "south", ["cy", "ana"])]
    return election, north, south, north + south
def model_tally(ballots, continuing):
    totals = {name: 0 for name in continuing}
    exhausted = 0
    for ballot in ballots:
        chosen = next((name for name in ballot["ranking"] if name in totals), None)
        if chosen is None:
            exhausted += 1
        else:
            totals[chosen] += 1
    return totals, exhausted
def model_count(election, ballots, order=None):
    continuing = list(election["candidates"])
    tie_order = list(election["tie_order"] if order is None else order)
    rounds = []
    while continuing:
        totals, exhausted = model_tally(ballots, continuing)
        counted = sum(totals.values())
        winner = continuing[0] if len(continuing) == 1 else next((name for name in continuing if totals[name] * 2 > counted), None)
        if winner is not None:
            rounds.append(R(len(rounds) + 1, totals, exhausted, None, {}))
            break
        smallest = min(totals.values())
        eliminated = next(name for name in tie_order if name in totals and totals[name] == smallest)
        rest = [name for name in continuing if name != eliminated]
        moved, _ = model_tally(ballots, rest)
        transfers = {name: moved[name] - totals[name] for name in rest}
        rounds.append(R(len(rounds) + 1, totals, exhausted, eliminated, transfers))
        continuing = rest
    return Q(winner, len(ballots), rounds)
class ContractTest(unittest.TestCase):
    def test_constants_limits_patterns_and_error_order(self):
        fields = (contract.CANDIDATES_FIELD, contract.TIE_ORDER_FIELD, contract.ID_FIELD, contract.PRECINCT_FIELD,
                  contract.RANKING_FIELD, contract.ROUND_FIELD, contract.TOTALS_FIELD, contract.EXHAUSTED_FIELD,
                  contract.ELIMINATED_FIELD, contract.TRANSFERS_FIELD, contract.WINNER_FIELD, contract.BALLOTS_FIELD, contract.ROUNDS_FIELD)
        self.assertEqual(fields, ("candidates", "tie_order", "id", "precinct", "ranking", "round", "totals", "exhausted", "eliminated", "transfers", "winner", "ballots", "rounds"))
        self.assertEqual(contract.PROTOCOL, "ranked_ballot_v1")
        self.assertEqual((contract.MAX_CANDIDATES, contract.MAX_BALLOTS, contract.MAX_PRECINCTS, contract.MAX_ROUNDS), (16, 4096, 64, 16))
        self.assertEqual((contract.NAME.pattern, contract.BALLOT_ID.pattern), (r"[a-z][a-z0-9_]{0,15}", r"[a-z0-9][a-z0-9-]{3,31}"))
        self.assertEqual(contract.ISSUES, ("ballot_count", "unbalanced", "totals", "exhausted", "elimination", "transfers", "winner"))
        self.assertEqual(contract.ERRORS, ("malformed_election", "malformed_ballot", "malformed_round", "malformed_result", "tie_order", "unknown_candidate", "duplicate_rank", "duplicate_ballot", "capacity"))
        self.assertEqual([ContractError(code).code for code in contract.ERRORS], list(contract.ERRORS))
    def test_exact_type_validators(self):
        verdicts(self, contract.valid_name, [("a",), ("a" * 16,), ("a0_b",)], [(x,) for x in ("", "A", "1a", "a" * 17, "a.b", "a\n", "a b", Text("abc"), None, 1, True)])
        verdicts(self, contract.valid_ballot_id, [("a000",), ("0-a-",), ("a" * 32,)], [(x,) for x in ("a00", "a" * 33, "a_00", "A000", "-abc", "abcd\n", Text("abcd"), None, 1, True)])
        verdicts(self, contract.valid_count, [(0,), (1,), (contract.MAX_BALLOTS,)], [(x,) for x in (True, False, Number(1), -1, contract.MAX_BALLOTS + 1, 1.0, "1", None)])
    def test_election_codec_precedence_builders_and_detachment(self):
        good = E()
        decoded = contract.decode_election(good)
        self.assertEqual(decoded, good)
        self.assertIsNot(decoded, good)
        self.assertIsNot(decoded["candidates"], good["candidates"])
        decoded["candidates"][0] = "zed"
        self.assertEqual(good["candidates"][0], "ana")
        malformed = [None, [], Dict(good), {**good, "extra": 1}, {"candidates": good["candidates"]},
                     {**good, "candidates": tuple(good["candidates"])}, {**good, "candidates": List(good["candidates"])},
                     E(["ana"]), E([f"c{i}" for i in range(17)]), E(["ana", "ana"]), E(["ana", "Bo"]),
                     {**good, "tie_order": tuple(good["tie_order"])}, {**good, "tie_order": List(good["tie_order"])},
                     {**good, "tie_order": ["cy"] * 17}, {**good, "tie_order": ["cy", "Bo", "ana"]}]
        for value in malformed:
            with self.subTest(value=value):
                refused(self, "malformed_election", contract.decode_election, value)
        for order in ([], ["cy", "bo"], ["cy", "bo", "bo"], ["cy", "bo", "ana", "zed"], ["cy", "bo", "zed"]):
            refused(self, "tie_order", contract.decode_election, E(order=order))
        refused(self, "malformed_election", contract.decode_election, E(["ana", "ana"], ["ana"]))
        built = contract.encode_election(("ana", "bo", "cy"), ("cy", "bo", "ana"))
        self.assertEqual(built, good)
        invalid(self, contract.encode_election, ((["ana"], ["ana"]), (["ana", "ana"], ["ana"]), (good["candidates"], []),
                (List(good["candidates"]), good["tie_order"]), (good["candidates"], List(good["tie_order"])), (None, None)))
        candidates = ["ana", "bo"]
        built = contract.encode_election(candidates, ("bo", "ana"))
        candidates.append("cy")
        self.assertEqual(built["candidates"], ["ana", "bo"])
    def test_ballot_codec_precedence_builders_and_detachment(self):
        candidates = ["ana", "bo", "cy"]
        good = B("n-001", ranking=["ana", "bo"])
        decoded = contract.decode_ballot(good, candidates)
        self.assertEqual(decoded, good)
        self.assertIsNot(decoded["ranking"], good["ranking"])
        decoded["ranking"].append("cy")
        self.assertEqual(good["ranking"], ["ana", "bo"])
        self.assertEqual(contract.decode_ballot(B("blank", ranking=[]), candidates)["ranking"], [])
        malformed = [None, [], Dict(good), {**good, "extra": 1}, {key: value for key, value in good.items() if key != "id"},
                     {**good, "id": Text("n-001")}, {**good, "id": "x"}, {**good, "precinct": Text("north")},
                     {**good, "precinct": "North"}, {**good, "ranking": tuple(good["ranking"])},
                     {**good, "ranking": List(good["ranking"])}, {**good, "ranking": ["ana"] * 17}, {**good, "ranking": ["Ana"]}]
        for value in malformed:
            with self.subTest(value=value):
                refused(self, "malformed_ballot", contract.decode_ballot, value, candidates)
        refused(self, "duplicate_rank", contract.decode_ballot, B("n-001", ranking=["ghost", "ghost"]), candidates)
        refused(self, "unknown_candidate", contract.decode_ballot, B("n-001", ranking=["ghost"]), candidates)
        invalid(self, contract.decode_ballot, ((good, []), (good, ["ana", "ana"]), (good, List(candidates)), (good, [Text("ana")]), (good, None)))
        self.assertEqual(contract.encode_ballot("n-001", "north", ("ana", "bo")), good)
        invalid(self, contract.encode_ballot, (("x", "north", []), ("n-001", "North", []), ("n-001", "north", ["ana", "ana"]),
                ("n-001", "north", List(["ana"])), (Text("n-001"), "north", []), ("n-001", "north", None)))
        ranking = ["ana"]
        built = contract.encode_ballot("n-001", "north", ranking)
        ranking.append("bo")
        self.assertEqual(built["ranking"], ["ana"])
    def test_ballots_codec_order_capacity_and_duplicates(self):
        candidates = ["ana", "bo", "cy"]
        values = [B("n-001", ranking=["ana"]), B("n-002", ranking=[])]
        decoded = contract.decode_ballots(tuple(values), candidates)
        self.assertEqual(decoded, values)
        self.assertIsNot(decoded, values)
        self.assertIsNot(decoded[0], values[0])
        refused(self, "malformed_ballot", contract.decode_ballots, List(values), candidates)
        refused(self, "capacity", contract.decode_ballots, [None] * (contract.MAX_BALLOTS + 1), candidates)
        refused(self, "malformed_ballot", contract.decode_ballots, [None, B("n-001", ranking=["ghost"])], candidates)
        refused(self, "unknown_candidate", contract.decode_ballots, [B("n-001", ranking=["ghost"]), None], candidates)
        refused(self, "duplicate_ballot", contract.decode_ballots, [values[0], B("n-001", ranking=["bo"])], candidates)
        refused(self, "unknown_candidate", contract.decode_ballots, [values[0], B("n-001", ranking=["ghost"])], candidates)
        invalid(self, contract.decode_ballots, ((values, []), (values, ["ana", "ana"]), (values, List(candidates))))
    def test_round_codec_builders_and_detachment(self):
        good = R(1, {"ana": 2, "bo": 2, "cy": 3}, 1, "bo", {"ana": 0, "cy": 0})
        final = R(2, {"ana": 2, "cy": 3}, 3, None, {})
        self.assertEqual(contract.decode_round(good), good)
        self.assertEqual(contract.decode_round(final), final)
        copied = contract.decode_round(good)
        copied["totals"]["ana"] = 9
        copied["transfers"]["cy"] = 2
        self.assertEqual((good["totals"]["ana"], good["transfers"]["cy"]), (2, 0))
        malformed = [None, [], Dict(good), {**good, "extra": 1}, {**good, "round": True}, {**good, "round": Number(1)},
                     {**good, "round": 0}, {**good, "round": 17}, {**good, "totals": Dict(good["totals"])},
                     {**good, "totals": {}}, {**good, "totals": {f"c{i}": 0 for i in range(17)}},
                     {**good, "totals": {"Ana": 2}}, {**good, "totals": {"ana": True}},
                     {**good, "totals": {"ana": Number(2)}}, {**good, "exhausted": True}, {**good, "exhausted": -1},
                     {**good, "eliminated": "zed"}, {**good, "transfers": Dict(good["transfers"])},
                     {**final, "transfers": {"ana": 1}}, {**good, "transfers": {"ana": 0}},
                     {**good, "transfers": {"ana": 0, "bo": 0}}, {**good, "transfers": {"ana": 2, "cy": 1}}]
        for value in malformed:
            with self.subTest(value=value):
                refused(self, "malformed_round", contract.decode_round, value)
        self.assertEqual(contract.encode_round(1, good["totals"], 1, "bo", good["transfers"]), good)
        invalid(self, contract.encode_round, ((True, good["totals"], 1, "bo", good["transfers"]),
                (1, Dict(good["totals"]), 1, "bo", good["transfers"]), (1, good["totals"], True, "bo", good["transfers"]),
                (1, good["totals"], 1, "zed", good["transfers"]), (2, final["totals"], 3, None, {"ana": 1})))
        totals, transfers = dict(good["totals"]), dict(good["transfers"])
        built = contract.encode_round(1, totals, 1, "bo", transfers)
        totals["ana"] = 8
        transfers["cy"] = 1
        self.assertEqual(built, good)
    def test_result_codec_nested_errors_builders_and_detachment(self):
        first = R(1, {"ana": 2, "bo": 2, "cy": 3}, 1, "bo", {"ana": 0, "cy": 0})
        last = R(2, {"ana": 2, "cy": 3}, 3, None, {})
        good = Q("cy", 8, [first, last])
        self.assertEqual(contract.decode_result(good), good)
        copied = contract.decode_result(good)
        copied["rounds"][0]["totals"]["ana"] = 9
        self.assertEqual(good["rounds"][0]["totals"]["ana"], 2)
        malformed = [None, [], Dict(good), {**good, "extra": 1}, {**good, "ballots": True}, {**good, "ballots": -1},
                     {**good, "rounds": tuple(good["rounds"])}, {**good, "rounds": List(good["rounds"])}, {**good, "rounds": []},
                     {**good, "rounds": [first] * 17}, {**good, "rounds": [Dict(first), last]},
                     {**good, "rounds": [R(2, first["totals"], 1, "bo", first["transfers"]), last]},
                     Q("cy", 8, [last]), Q("cy", 8, [R(1, first["totals"], 1, "bo", first["transfers"]), R(2, last["totals"], 3, "cy", {"ana": 0})]),
                     Q("cy", 8, [first, R(2, {"ana": 2, "bo": 3}, 3, None, {})]), Q("bo", 8, [first, last])]
        for value in malformed:
            with self.subTest(value=value):
                refused(self, "malformed_result", contract.decode_result, value)
        built = contract.encode_result("cy", 8, (first, last))
        self.assertEqual(built, good)
        invalid(self, contract.encode_result, (("bo", 8, [first, last]), ("cy", True, [first, last]),
                ("cy", 8, List([first, last])), ("cy", 8, [Dict(first), last])))
        rounds = [first, last]
        built = contract.encode_result("cy", 8, rounds)
        rounds[0]["totals"]["ana"] = 9
        self.assertEqual(built["rounds"][0]["totals"]["ana"], 2)
    def test_tally_majority_lowest_balance_canonical_and_digest(self):
        rankings = [["ana", "bo"], (), ("bo",), ["cy", "ana"], ["zed"]]
        self.assertEqual(contract.tally(rankings, ("ana", "bo", "cy")), {"totals": {"ana": 1, "bo": 1, "cy": 1}, "exhausted": 2})
        self.assertEqual(contract.tally([], ["ana"]), {"totals": {"ana": 0}, "exhausted": 0})
        invalid(self, contract.tally, ((List(rankings), ["ana"]), ([List(["ana"])], ["ana"]), ([["ana"]] * 4097, ["ana"]),
                (rankings, []), (rankings, ["ana", "ana"]), (rankings, List(["ana"])), ([["Ana"]], ["ana"])))
        self.assertEqual(contract.majority({"ana": 0}), "ana")
        self.assertEqual(contract.majority({"ana": 3, "bo": 2}), "ana")
        self.assertIsNone(contract.majority({"ana": 2, "bo": 2}))
        invalid(self, contract.majority, (({},), (Dict({"ana": 1}),), ({"ana": True},), ({"Ana": 1},), ({f"c{i}": 0 for i in range(17)},)))
        totals = {"ana": 2, "bo": 2, "cy": 3}
        self.assertEqual(contract.lowest(totals, ["cy", "bo", "ana"]), "bo")
        self.assertEqual(contract.lowest(totals, ("ana", "bo", "cy", "zed")), "ana")
        invalid(self, contract.lowest, ((totals, ["cy", "bo"]), (totals, ["cy", "bo", "bo", "ana"]),
                (totals, List(["cy", "bo", "ana"])), (Dict(totals), ["cy", "bo", "ana"])))
        first = R(1, totals, 1, "bo", {"ana": 0, "cy": 0})
        self.assertTrue(contract.balanced(first, 8))
        self.assertFalse(contract.balanced(first, 7))
        invalid(self, contract.balanced, ((Dict(first), 8), (first, True), (first, -1), (first, Number(8))))
        value = {"winner": "cy", "ballots": 8}
        self.assertEqual(contract.canonical(value), '{"ballots":8,"winner":"cy"}')
        result = Q("cy", 8, [first, R(2, {"ana": 2, "cy": 3}, 3, None, {})])
        digest = hashlib.sha256(contract.canonical(result).encode("utf-8")).hexdigest()
        self.assertEqual(contract.result_digest(result), digest)
        refused(self, "malformed_result", contract.result_digest, Q("bo", 8, result["rounds"]))
class PrecinctTest(unittest.TestCase):
    def setUp(self):
        self.election, self.north, self.south, self.ballots = example()
    def test_intake_order_foreign_precinct_and_error_precedence(self):
        decoded = precinct.intake(self.election, "north", tuple(self.north))
        self.assertEqual(decoded, self.north)
        self.assertIsNot(decoded[0], self.north[0])
        foreign = B("x-001", "south", ["ana"])
        refused(self, "malformed_ballot", precinct.intake, self.election, "north", [foreign])
        invalid(self, precinct.intake, ((self.election, "North", []), (self.election, Text("north"), []), (None, None, None)))
        refused(self, "malformed_election", precinct.intake, None, "north", [None])
        refused(self, "malformed_ballot", precinct.intake, self.election, "north", [None])
    def test_merge_ascending_cross_precinct_duplicates_and_capacity(self):
        merged = precinct.merge(self.election, {"south": self.south, "north": self.north})
        self.assertEqual(merged, self.ballots)
        self.assertEqual([item["id"] for item in merged], ["n-001", "n-002", "n-003", "n-004", "s-001", "s-002", "s-003", "s-004"])
        duplicate = dict(self.south[0])
        duplicate["id"] = "n-001"
        refused(self, "duplicate_ballot", precinct.merge, self.election, {"south": [duplicate], "north": self.north})
        invalid(self, precinct.merge, ((self.election, {}), (self.election, None), (self.election, Dict({"north": self.north})),
                (self.election, {Text("north"): self.north}), (self.election, {f"p{i}": [] for i in range(65)})))
        many = [B(f"n{i:04d}", ranking=["ana"]) for i in range(contract.MAX_BALLOTS)]
        refused(self, "capacity", precinct.merge, self.election, {"north": many, "south": [dict(many[0], precinct="south")]})
    def test_summary_documented_example(self):
        expected = {"north": {"ballots": 4, "totals": {"ana": 2, "bo": 1, "cy": 0}, "exhausted": 1},
                    "south": {"ballots": 4, "totals": {"ana": 0, "bo": 1, "cy": 3}, "exhausted": 0}}
        self.assertEqual(precinct.summary(self.election, {"south": self.south, "north": self.north}), expected)
        refused(self, "malformed_election", precinct.summary, None, {"north": [None]})
class TransferTest(unittest.TestCase):
    def setUp(self):
        self.election, self.north, self.south, self.ballots = example()
    def test_step_count_stats_and_documented_example(self):
        first = R(1, {"ana": 2, "bo": 2, "cy": 3}, 1, "bo", {"ana": 0, "cy": 0})
        last = R(2, {"ana": 2, "cy": 3}, 3, None, {})
        expected = Q("cy", 8, [first, last])
        self.assertEqual(transfer.step(self.election, self.ballots, ["ana", "bo", "cy"], 1), first)
        self.assertEqual(transfer.step(self.election, self.ballots, ("ana", "cy"), 2), last)
        self.assertEqual(transfer.count(self.election, self.ballots), expected)
        self.assertEqual(transfer.count_stats(self.election, self.ballots), {"result": expected, "ties": 1, "exhausted": 3})
        self.assertEqual(transfer.count(self.election, self.ballots), model_count(self.election, self.ballots))
    def test_tie_order_zero_ballots_and_all_blank_elections(self):
        supplied = transfer.count(self.election, self.ballots)
        alphabetical = model_count(self.election, self.ballots, sorted(self.election["candidates"]))
        expected = Q("bo", 8, [R(1, {"ana": 2, "bo": 2, "cy": 3}, 1, "ana", {"bo": 2, "cy": 0}),
                              R(2, {"bo": 4, "cy": 3}, 1, None, {})])
        self.assertEqual(alphabetical, expected)
        self.assertNotEqual(alphabetical, supplied)
        for ballots in ([], [B("b-001", ranking=[]), B("b-002", ranking=[]), B("b-003", ranking=[])]):
            with self.subTest(ballots=len(ballots)):
                result = transfer.count(self.election, ballots)
                self.assertEqual(result, model_count(self.election, ballots))
                self.assertEqual(result["winner"], "ana")
                self.assertEqual(result["rounds"][-1]["exhausted"], len(ballots))
                self.assertTrue(all(sum(item["totals"].values()) + item["exhausted"] == len(ballots) for item in result["rounds"]))
    def test_decode_precedence_and_step_arguments(self):
        refused(self, "malformed_election", transfer.step, None, [None], [], True)
        refused(self, "malformed_ballot", transfer.step, self.election, [None], [], True)
        refused(self, "malformed_election", transfer.count, None, [None])
        refused(self, "malformed_ballot", transfer.count_stats, self.election, [None])
        invalid(self, transfer.step, ((self.election, self.ballots, [], 1), (self.election, self.ballots, ["ana", "ana"], 1),
                (self.election, self.ballots, ["ghost"], 1), (self.election, self.ballots, List(["ana"]), 1),
                (self.election, self.ballots, ["ana"], 0), (self.election, self.ballots, ["ana"], 17),
                (self.election, self.ballots, ["ana"], True), (self.election, self.ballots, ["ana"], Number(1))))
class CanvassTest(unittest.TestCase):
    def setUp(self):
        self.election, self.north, self.south, self.ballots = example()
        self.result = transfer.count(self.election, self.ballots)
    def changed(self):
        return {"winner": self.result["winner"], "ballots": self.result["ballots"],
                "rounds": [R(item["round"], item["totals"], item["exhausted"], item["eliminated"], item["transfers"]) for item in self.result["rounds"]]}
    def test_reconcile_certify_statement_and_documented_example(self):
        expected = [{"round": 1, "counted": 7, "exhausted": 1, "total": 8}, {"round": 2, "counted": 5, "exhausted": 3, "total": 8}]
        self.assertEqual(canvass.reconcile(self.election, self.ballots, self.result), [])
        certificate = canvass.certify(self.election, self.ballots, self.result)
        self.assertEqual(certificate, {"certified": True, "issues": [], "digest": contract.result_digest(self.result)})
        self.assertEqual(canvass.statement(self.result), expected)
        refused(self, "malformed_result", canvass.statement, Q("bo", 8, self.result["rounds"]))
        refused(self, "malformed_election", canvass.reconcile, None, [None], None)
        refused(self, "malformed_ballot", canvass.reconcile, self.election, [None], None)
        refused(self, "malformed_result", canvass.reconcile, self.election, self.ballots, None)
    def test_tie_break_and_dropped_exhausted_counts(self):
        alphabetical = model_count(self.election, self.ballots, sorted(self.election["candidates"]))
        self.assertEqual(canvass.reconcile(self.election, self.ballots, alphabetical), [[1, "elimination"]])
        self.assertFalse(canvass.certify(self.election, self.ballots, alphabetical)["certified"])
        changed = self.changed()
        for item in changed["rounds"]:
            item["exhausted"] = 0
        self.assertEqual(canvass.reconcile(self.election, self.ballots, changed),
                         [[1, "unbalanced"], [1, "exhausted"], [2, "unbalanced"], [2, "exhausted"]])
    def test_wrong_totals_transfers_winner_ballot_count_and_issue_order(self):
        changed = self.changed()
        changed["ballots"] = 7
        changed["rounds"][0]["totals"]["ana"] = 9
        changed["rounds"][0]["exhausted"] = 0
        changed["rounds"][0]["transfers"]["ana"] = 1
        changed["winner"] = "ana"
        expected = [[0, "ballot_count"], [1, "unbalanced"], [1, "totals"], [1, "exhausted"], [1, "transfers"], [2, "winner"]]
        self.assertEqual(canvass.reconcile(self.election, self.ballots, changed), expected)
        certificate = canvass.certify(self.election, self.ballots, changed)
        self.assertEqual(certificate, {"certified": False, "issues": expected, "digest": contract.result_digest(changed)})
        totals = self.changed()
        totals["rounds"][0]["totals"]["ana"] = 3
        totals["rounds"][0]["totals"]["bo"] = 1
        self.assertEqual(canvass.reconcile(self.election, self.ballots, totals), [[1, "totals"]])
        transfers = self.changed()
        transfers["rounds"][0]["transfers"]["cy"] = 1
        self.assertEqual(canvass.reconcile(self.election, self.ballots, transfers), [[1, "transfers"]])
        winner = self.changed()
        winner["winner"] = "ana"
        self.assertEqual(canvass.reconcile(self.election, self.ballots, winner), [[2, "winner"]])
        ballots = self.changed()
        ballots["ballots"] = 7
        self.assertEqual(canvass.reconcile(self.election, self.ballots, ballots), [[0, "ballot_count"]])
    def test_round_one_candidates_must_match(self):
        changed = Q("ana", 8, [R(1, {"ana": 2, "bo": 2}, 4, "bo", {"ana": 0}), R(2, {"ana": 2}, 6, None, {})])
        self.assertEqual(contract.decode_result(changed), changed)
        refused(self, "malformed_result", canvass.reconcile, self.election, self.ballots, changed)
        refused(self, "malformed_result", canvass.certify, self.election, self.ballots, changed)
class DifferentialTest(unittest.TestCase):
    def test_seeded_random_elections_model_certification_and_alphabetical_ties(self):
        changed = 0
        for seed in range(64):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                candidates = [f"c{i}" for i in range(rng.randint(2, 6))]
                rng.shuffle(candidates)
                order = list(candidates)
                rng.shuffle(order)
                election = contract.encode_election(candidates, order)
                ballots = []
                for index in range(rng.randint(0, 36)):
                    ranking = list(candidates)
                    rng.shuffle(ranking)
                    ranking = ranking[:rng.randint(0, len(candidates))]
                    site = rng.choice(("north", "south"))
                    ballots.append(contract.encode_ballot(f"b{index:04d}", site, ranking))
                expected = model_count(election, ballots)
                result = transfer.count(election, ballots)
                self.assertEqual(result, expected)
                certificate = canvass.certify(election, ballots, result)
                self.assertEqual(certificate, {"certified": True, "issues": [], "digest": contract.result_digest(result)})
                statement = canvass.statement(result)
                self.assertEqual(len(statement), len(result["rounds"]))
                self.assertTrue(all(item["total"] == len(ballots) for item in statement))
                alphabetical = model_count(election, ballots, sorted(candidates))
                if alphabetical != result:
                    changed += 1
                    self.assertFalse(canvass.certify(election, ballots, alphabetical)["certified"])
        self.assertGreater(changed, 0)
if __name__ == "__main__":
    unittest.main()
'''
assert "#" not in GATES_PY + ACCEPTANCE_TEST
