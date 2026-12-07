FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "ballot/contract.py"
PRECINCT_PATH = "ballot/precinct.py"
TRANSFER_PATH = "ballot/transfer.py"
CANVASS_PATH = "ballot/canvass.py"
PRECINCT_TEST = "tests/test_precinct.py"
GOLD_CONTRACT = FUTURE + '''import copy, hashlib, json, re
CANDIDATES_FIELD, TIE_ORDER_FIELD = "candidates", "tie_order"
ID_FIELD, PRECINCT_FIELD, RANKING_FIELD = "id", "precinct", "ranking"
ROUND_FIELD, TOTALS_FIELD, EXHAUSTED_FIELD = "round", "totals", "exhausted"
ELIMINATED_FIELD, TRANSFERS_FIELD = "eliminated", "transfers"
WINNER_FIELD, BALLOTS_FIELD, ROUNDS_FIELD = "winner", "ballots", "rounds"
PROTOCOL = "ranked_ballot_v1"
MAX_CANDIDATES, MAX_BALLOTS, MAX_PRECINCTS = 16, 4096, 64
MAX_ROUNDS = 16
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
BALLOT_ID = re.compile(r"[a-z0-9][a-z0-9-]{3,31}")
ISSUES = ("ballot_count", "unbalanced", "totals", "exhausted", "elimination", "transfers", "winner")
ERRORS = ("malformed_election", "malformed_ballot", "malformed_round", "malformed_result", "tie_order",
          "unknown_candidate", "duplicate_rank", "duplicate_ballot", "capacity")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))
def valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def valid_ballot_id(value): return type(value) is str and BALLOT_ID.fullmatch(value) is not None
def valid_count(value): return type(value) is int and 0 <= value <= MAX_BALLOTS
def _candidates_arg(candidates):
    if (type(candidates) not in (list, tuple) or not 1 <= len(candidates) <= MAX_CANDIDATES
            or not all(valid_name(candidate) for candidate in candidates)
            or len(set(candidates)) != len(candidates)):
        raise ValueError("candidates are distinct valid names")
    return list(candidates)
def _election_shape(value):
    if not _fields(value, (CANDIDATES_FIELD, TIE_ORDER_FIELD)): return False
    candidates, tie_order = value[CANDIDATES_FIELD], value[TIE_ORDER_FIELD]
    return (type(candidates) is list and 2 <= len(candidates) <= MAX_CANDIDATES
            and all(valid_name(candidate) for candidate in candidates)
            and len(set(candidates)) == len(candidates)
            and type(tie_order) is list and len(tie_order) <= MAX_CANDIDATES
            and all(valid_name(candidate) for candidate in tie_order))
def decode_election(value):
    if not _election_shape(value): raise ContractError("malformed_election")
    candidates, tie_order = value[CANDIDATES_FIELD], value[TIE_ORDER_FIELD]
    if len(tie_order) != len(candidates) or set(tie_order) != set(candidates):
        raise ContractError("tie_order")
    return {CANDIDATES_FIELD: list(candidates), TIE_ORDER_FIELD: list(tie_order)}
def encode_election(candidates, tie_order):
    if type(candidates) not in (list, tuple) or type(tie_order) not in (list, tuple):
        raise ValueError("candidates and tie order are lists or tuples")
    try:
        return decode_election({CANDIDATES_FIELD: list(candidates), TIE_ORDER_FIELD: list(tie_order)})
    except ContractError as error:
        raise ValueError("election arguments are valid") from error
def _ballot_shape(value):
    if not _fields(value, (ID_FIELD, PRECINCT_FIELD, RANKING_FIELD)): return False
    ranking = value[RANKING_FIELD]
    return (valid_ballot_id(value[ID_FIELD]) and valid_name(value[PRECINCT_FIELD])
            and type(ranking) is list and len(ranking) <= MAX_CANDIDATES
            and all(valid_name(candidate) for candidate in ranking))
def decode_ballot(value, candidates):
    candidates = _candidates_arg(candidates)
    if not _ballot_shape(value): raise ContractError("malformed_ballot")
    ranking = value[RANKING_FIELD]
    if len(set(ranking)) != len(ranking): raise ContractError("duplicate_rank")
    if any(candidate not in candidates for candidate in ranking): raise ContractError("unknown_candidate")
    return {ID_FIELD: value[ID_FIELD], PRECINCT_FIELD: value[PRECINCT_FIELD], RANKING_FIELD: list(ranking)}
def encode_ballot(id, precinct, ranking):
    if type(ranking) not in (list, tuple): raise ValueError("ranking is a list or tuple")
    value = {ID_FIELD: id, PRECINCT_FIELD: precinct, RANKING_FIELD: list(ranking)}
    if not _ballot_shape(value) or len(set(value[RANKING_FIELD])) != len(value[RANKING_FIELD]):
        raise ValueError("ballot arguments are valid")
    return value
def decode_ballots(values, candidates):
    candidates = _candidates_arg(candidates)
    if type(values) not in (list, tuple): raise ContractError("malformed_ballot")
    if len(values) > MAX_BALLOTS: raise ContractError("capacity")
    out, seen = [], set()
    for value in values:
        ballot = decode_ballot(value, candidates)
        if ballot[ID_FIELD] in seen: raise ContractError("duplicate_ballot")
        seen.add(ballot[ID_FIELD])
        out.append(ballot)
    return out
def _totals_ok(totals):
    return (type(totals) is dict and 1 <= len(totals) <= MAX_CANDIDATES
            and all(valid_name(candidate) and valid_count(count) for candidate, count in totals.items()))
def _round_ok(value):
    fields = (ROUND_FIELD, TOTALS_FIELD, EXHAUSTED_FIELD, ELIMINATED_FIELD, TRANSFERS_FIELD)
    if not _fields(value, fields): return False
    number, totals = value[ROUND_FIELD], value[TOTALS_FIELD]
    exhausted, eliminated = value[EXHAUSTED_FIELD], value[ELIMINATED_FIELD]
    transfers = value[TRANSFERS_FIELD]
    if type(number) is not int or not 1 <= number <= MAX_ROUNDS: return False
    if not _totals_ok(totals) or not valid_count(exhausted): return False
    if eliminated is not None and not (valid_name(eliminated) and eliminated in totals): return False
    if type(transfers) is not dict: return False
    if not all(valid_name(candidate) and valid_count(count) for candidate, count in transfers.items()): return False
    if eliminated is None: return not transfers
    return set(transfers) == set(totals) - {eliminated} and sum(transfers.values()) <= totals[eliminated]
def decode_round(value):
    if not _round_ok(value): raise ContractError("malformed_round")
    return copy.deepcopy(value)
def encode_round(number, totals, exhausted, eliminated, transfers):
    value = {ROUND_FIELD: number, TOTALS_FIELD: copy.deepcopy(totals), EXHAUSTED_FIELD: exhausted,
             ELIMINATED_FIELD: eliminated, TRANSFERS_FIELD: copy.deepcopy(transfers)}
    try:
        return decode_round(value)
    except ContractError as error:
        raise ValueError("round arguments are valid") from error
def _result_ok(value):
    if not _fields(value, (WINNER_FIELD, BALLOTS_FIELD, ROUNDS_FIELD)): return False
    rounds = value[ROUNDS_FIELD]
    if not valid_count(value[BALLOTS_FIELD]) or type(rounds) is not list or not 1 <= len(rounds) <= MAX_ROUNDS:
        return False
    if not all(_round_ok(item) for item in rounds): return False
    for index, item in enumerate(rounds):
        eliminated = item[ELIMINATED_FIELD]
        if item[ROUND_FIELD] != index + 1 or (index < len(rounds) - 1) != (eliminated is not None): return False
        if index and set(item[TOTALS_FIELD]) != set(rounds[index - 1][TOTALS_FIELD]) - {rounds[index - 1][ELIMINATED_FIELD]}:
            return False
    winner = value[WINNER_FIELD]
    return valid_name(winner) and winner in rounds[-1][TOTALS_FIELD]
def decode_result(value):
    if not _result_ok(value): raise ContractError("malformed_result")
    return copy.deepcopy(value)
def encode_result(winner, ballots, rounds):
    if type(rounds) not in (list, tuple): raise ValueError("rounds are a list or tuple")
    value = {WINNER_FIELD: winner, BALLOTS_FIELD: ballots, ROUNDS_FIELD: copy.deepcopy(list(rounds))}
    try:
        return decode_result(value)
    except ContractError as error:
        raise ValueError("result arguments are valid") from error
def tally(rankings, continuing):
    if type(rankings) not in (list, tuple) or len(rankings) > MAX_BALLOTS: raise ValueError("rankings are bounded")
    if any(type(ranking) not in (list, tuple) or not all(valid_name(c) for c in ranking) for ranking in rankings):
        raise ValueError("each ranking contains valid names")
    continuing = _candidates_arg(continuing)
    wanted, totals, exhausted = set(continuing), {candidate: 0 for candidate in continuing}, 0
    for ranking in rankings:
        choice = next((candidate for candidate in ranking if candidate in wanted), None)
        if choice is None: exhausted += 1
        else: totals[choice] += 1
    return {"totals": totals, "exhausted": exhausted}
def majority(totals):
    if not _totals_ok(totals): raise ValueError("totals are valid")
    if len(totals) == 1: return next(iter(totals))
    counted = sum(totals.values())
    return next((candidate for candidate, count in totals.items() if count * 2 > counted), None)
def lowest(totals, tie_order):
    if not _totals_ok(totals): raise ValueError("totals are valid")
    if (type(tie_order) not in (list, tuple) or not all(valid_name(c) for c in tie_order)
            or len(set(tie_order)) != len(tie_order) or not set(totals) <= set(tie_order)):
        raise ValueError("tie order contains every candidate once")
    best, best_count = None, MAX_BALLOTS + 1
    for candidate in tie_order:
        if candidate in totals and totals[candidate] < best_count: best, best_count = candidate, totals[candidate]
    return best
def balanced(round, ballots):
    if not _round_ok(round) or not valid_count(ballots): raise ValueError("round and ballot count are valid")
    return sum(round[TOTALS_FIELD].values()) + round[EXHAUSTED_FIELD] == ballots
def canonical(value): return json.dumps(value, sort_keys=True, separators=(",", ":"))
def result_digest(result): return hashlib.sha256(canonical(decode_result(result)).encode("utf-8")).hexdigest()
'''
GOLD_PRECINCT = FUTURE + '''from .contract import (ContractError, MAX_BALLOTS, MAX_PRECINCTS, decode_ballots, decode_election, tally,
                       valid_name)
def intake(election, precinct, ballots):
    if not valid_name(precinct): raise ValueError("precinct is a valid name")
    decoded = decode_election(election)
    out = decode_ballots(ballots, decoded["candidates"])
    if any(ballot["precinct"] != precinct for ballot in out): raise ContractError("malformed_ballot")
    return out
def merge(election, precincts):
    if (type(precincts) is not dict or not 1 <= len(precincts) <= MAX_PRECINCTS
            or not all(valid_name(name) for name in precincts)):
        raise ValueError("precincts are a bounded dict of valid names")
    collected, seen = [], set()
    for name in sorted(precincts):
        ballots = intake(election, name, precincts[name])
        if len(collected) + len(ballots) > MAX_BALLOTS: raise ContractError("capacity")
        if any(ballot["id"] in seen for ballot in ballots): raise ContractError("duplicate_ballot")
        seen.update(ballot["id"] for ballot in ballots)
        collected.extend(ballots)
    return collected
def summary(election, precincts):
    collected = merge(election, precincts)
    candidates = decode_election(election)["candidates"]
    rankings = {name: [] for name in sorted(precincts)}
    for ballot in collected: rankings[ballot["precinct"]].append(ballot["ranking"])
    out = {}
    for name, values in rankings.items():
        counted = tally(values, candidates)
        out[name] = {"ballots": len(values), "totals": counted["totals"], "exhausted": counted["exhausted"]}
    return out
'''
SEED_CONTRACT = FUTURE + '''import copy, re
LEGACY = "ranked_ballot_v0"
MAX_CANDIDATES, MAX_BALLOTS, MAX_PRECINCTS = 16, 4096, 64
MAX_ROUNDS = 16
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
BALLOT_ID = re.compile(r"[a-z0-9][a-z0-9-]{3,31}")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def valid_ballot_id(value): return type(value) is str and BALLOT_ID.fullmatch(value) is not None
def valid_count(value): return type(value) is int and 0 <= value <= MAX_BALLOTS
def _candidates(candidates, minimum=1):
    if (type(candidates) not in (list, tuple) or not minimum <= len(candidates) <= MAX_CANDIDATES
            or not all(valid_name(c) for c in candidates) or len(set(candidates)) != len(candidates)):
        raise ValueError("candidates are valid")
    return list(candidates)
def encode_election(candidates):
    candidates = _candidates(candidates, 2)
    return {"slate": candidates}
def decode_election(value):
    if (type(value) is not dict or set(value) != {"slate"} or type(value["slate"]) is not list
            or not 2 <= len(value["slate"]) <= MAX_CANDIDATES
            or not all(valid_name(c) for c in value["slate"]) or len(set(value["slate"])) != len(value["slate"])):
        raise ContractError("malformed_election")
    return {"slate": list(value["slate"])}
def encode_ballot(id, precinct, ranking):
    if (not valid_ballot_id(id) or not valid_name(precinct) or type(ranking) not in (list, tuple)
            or len(ranking) > MAX_CANDIDATES or not all(valid_name(c) for c in ranking)
            or len(set(ranking)) != len(ranking)):
        raise ValueError("ballot is valid")
    return {"ballot": id, "site": precinct, "prefs": list(ranking)}
def decode_ballot(value, candidates):
    candidates = _candidates(candidates)
    if (type(value) is not dict or set(value) != {"ballot", "site", "prefs"}
            or not valid_ballot_id(value["ballot"]) or not valid_name(value["site"])
            or type(value["prefs"]) is not list or len(value["prefs"]) > MAX_CANDIDATES
            or not all(valid_name(c) for c in value["prefs"])):
        raise ContractError("malformed_ballot")
    if len(set(value["prefs"])) != len(value["prefs"]): raise ContractError("duplicate_rank")
    if any(c not in candidates for c in value["prefs"]): raise ContractError("unknown_candidate")
    return {"ballot": value["ballot"], "site": value["site"], "prefs": list(value["prefs"])}
def decode_ballots(values, candidates):
    candidates = _candidates(candidates)
    if type(values) not in (list, tuple): raise ContractError("malformed_ballot")
    if len(values) > MAX_BALLOTS: raise ContractError("capacity")
    out, seen = [], set()
    for value in values:
        ballot = decode_ballot(value, candidates)
        if ballot["ballot"] in seen: raise ContractError("duplicate_ballot")
        seen.add(ballot["ballot"])
        out.append(ballot)
    return out
def tally(rankings, continuing):
    continuing = _candidates(continuing)
    if type(rankings) not in (list, tuple) or len(rankings) > MAX_BALLOTS: raise ValueError("rankings are valid")
    totals, exhausted = {c: 0 for c in continuing}, 0
    for ranking in rankings:
        if type(ranking) not in (list, tuple) or not all(valid_name(c) for c in ranking):
            raise ValueError("ranking is valid")
        choice = next((c for c in ranking if c in continuing), None)
        if choice is None: exhausted += 1
        else: totals[choice] += 1
    return {"totals": totals, "exhausted": exhausted}
def majority(totals):
    if len(totals) == 1: return next(iter(totals))
    counted = sum(totals.values())
    return next((c for c, n in totals.items() if n * 2 > counted), None)
def lowest(totals): return min(totals, key=lambda c: (totals[c], c))
def encode_round(number, totals, eliminated, transfers):
    return {"n": number, "votes": dict(totals), "out": eliminated, "moved": dict(transfers)}
def encode_result(winner, ballots, rounds):
    return {"elected": winner, "cast": ballots, "log": copy.deepcopy(list(rounds))}
'''
SEED_PRECINCT = FUTURE + '''from .contract import ContractError, decode_ballots, decode_election, tally, valid_name
def intake(election, precinct, ballots):
    if not valid_name(precinct): raise ValueError("precinct is valid")
    decoded = decode_election(election)
    out = decode_ballots(ballots, decoded["slate"])
    if any(ballot["site"] != precinct for ballot in out): raise ContractError("malformed_ballot")
    return out
def merge(election, precincts):
    if type(precincts) is not dict or not precincts or not all(valid_name(name) for name in precincts):
        raise ValueError("precincts are valid")
    collected = []
    for name in sorted(precincts): collected.extend(intake(election, name, precincts[name]))
    return collected
def summary(election, precincts):
    collected = merge(election, precincts)
    candidates = decode_election(election)["slate"]
    rankings = {name: [] for name in sorted(precincts)}
    for ballot in collected: rankings[ballot["site"]].append(ballot["prefs"])
    out = {}
    for name, values in rankings.items():
        counted = tally(values, candidates)
        out[name] = {"ballots": len(values), "totals": counted["totals"]}
    return out
'''
PRECINCT_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, PRECINCT_PATH: GOLD_PRECINCT}
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_PRECINCT_TEST = _TEST_HEAD + '''import hashlib
from ballot.contract import *
from ballot.precinct import intake, merge, summary
class Text(str): pass
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
def example():
    election = encode_election(["ana", "bo", "cy"], ["cy", "bo", "ana"])
    north = [encode_ballot("n-001", "north", ["ana", "bo"]), encode_ballot("n-002", "north", ["ana", "bo"]),
             encode_ballot("n-003", "north", ["bo"]), encode_ballot("n-004", "north", [])]
    south = [encode_ballot("s-001", "south", ["bo"]), encode_ballot("s-002", "south", ["cy"]),
             encode_ballot("s-003", "south", ["cy"]), encode_ballot("s-004", "south", ["cy", "ana"])]
    return election, {"south": south, "north": north}
class ContractTest(unittest.TestCase):
    def test_constants_patterns_and_exact_validators(self):
        fields = (CANDIDATES_FIELD, TIE_ORDER_FIELD, ID_FIELD, PRECINCT_FIELD, RANKING_FIELD, ROUND_FIELD,
                  TOTALS_FIELD, EXHAUSTED_FIELD, ELIMINATED_FIELD, TRANSFERS_FIELD, WINNER_FIELD, BALLOTS_FIELD, ROUNDS_FIELD)
        self.assertEqual(fields, ("candidates", "tie_order", "id", "precinct", "ranking", "round", "totals",
                                  "exhausted", "eliminated", "transfers", "winner", "ballots", "rounds"))
        self.assertEqual((PROTOCOL, MAX_CANDIDATES, MAX_BALLOTS, MAX_PRECINCTS, MAX_ROUNDS),
                         ("ranked_ballot_v1", 16, 4096, 64, 16))
        self.assertEqual(ISSUES, ("ballot_count", "unbalanced", "totals", "exhausted", "elimination", "transfers", "winner"))
        self.assertEqual(ERRORS, ("malformed_election", "malformed_ballot", "malformed_round", "malformed_result",
                                  "tie_order", "unknown_candidate", "duplicate_rank", "duplicate_ballot", "capacity"))
        self.assertEqual((NAME.pattern, BALLOT_ID.pattern), (r"[a-z][a-z0-9_]{0,15}", r"[a-z0-9][a-z0-9-]{3,31}"))
        self.assertTrue(valid_name("a1_") and valid_ballot_id("a-001") and valid_count(0) and valid_count(4096))
        bad = (True, 1, None, "A", "a" * 17, Text("a"))
        self.assertEqual([valid_name(value) for value in bad], [False] * len(bad))
        bad_ids = (True, 1, None, "A", "abc", "a" * 33, Text("a-001"))
        self.assertEqual([valid_ballot_id(value) for value in bad_ids], [False] * len(bad_ids))
        self.assertEqual([valid_count(value) for value in (True, False, -1, 4097, 1.0, "1")], [False] * 6)
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_election_codecs_precedence_and_detachment(self):
        election = encode_election(("ana", "bo"), ("bo", "ana"))
        self.assertEqual(election, {"candidates": ["ana", "bo"], "tie_order": ["bo", "ana"]})
        copied = decode_election(election); copied["candidates"].append("cy"); self.assertEqual(len(election["candidates"]), 2)
        for bad in (None, {}, {"candidates": ("ana", "bo"), "tie_order": ["ana", "bo"]},
                    {"candidates": ["ana"], "tie_order": ["ana"]},
                    {"candidates": ["ana", "ana"], "tie_order": ["ana", "ana"]},
                    {"candidates": ["ana", "bo"], "tie_order": ("ana", "bo")}):
            self.assertEqual(code(self, decode_election, bad), "malformed_election")
        for order in ([], ["ana"], ["ana", "ana"], ["ana", "bo", "cy"], ["ana", "cy"]):
            self.assertEqual(code(self, decode_election, {"candidates": ["ana", "bo"], "tie_order": order}), "tie_order")
        for args in ((None, []), (["ana"], ["ana"]), (["ana", "bo"], ["ana"])):
            with self.assertRaises(ValueError): encode_election(*args)
    def test_ballot_codecs_and_error_order(self):
        ballot = encode_ballot("n-001", "north", ("ana", "bo"))
        self.assertEqual(decode_ballot(ballot, ("ana", "bo")), ballot)
        self.assertIsNot(decode_ballot(ballot, ["ana", "bo"])["ranking"], ballot["ranking"])
        for bad in (None, {}, {**ballot, "extra": 1}, {**ballot, "id": True}, {**ballot, "ranking": ("ana",)},
                    {**ballot, "ranking": ["A"]}):
            self.assertEqual(code(self, decode_ballot, bad, ["ana", "bo"]), "malformed_ballot")
        self.assertEqual(code(self, decode_ballot, {**ballot, "ranking": ["zzz", "zzz"]}, ["ana", "bo"]), "duplicate_rank")
        self.assertEqual(code(self, decode_ballot, {**ballot, "ranking": ["zzz"]}, ["ana", "bo"]), "unknown_candidate")
        self.assertEqual(code(self, decode_ballots, None, ["ana", "bo"]), "malformed_ballot")
        self.assertEqual(code(self, decode_ballots, [ballot, ballot], ["ana", "bo"]), "duplicate_ballot")
        with self.assertRaises(ValueError): decode_ballot(ballot, [])
        with self.assertRaises(ValueError): encode_ballot("n-001", "north", ["ana", "ana"])
    def test_round_and_result_validation(self):
        first = encode_round(1, {"ana": 2, "bo": 1}, 1, "bo", {"ana": 1})
        result = encode_result("ana", 4, [first, encode_round(2, {"ana": 3}, 1, None, {})])
        self.assertEqual(decode_result(result), result)
        self.assertIsNot(decode_result(result)["rounds"][0], result["rounds"][0])
        for bad in ({**first, "round": True}, {**first, "totals": {}}, {**first, "exhausted": True},
                    {**first, "eliminated": "cy"}, {**first, "transfers": {}},
                    {"round": 1, "totals": {"ana": 1}, "exhausted": 0, "eliminated": None, "transfers": {"ana": 0}}):
            self.assertEqual(code(self, decode_round, bad), "malformed_round")
        with self.assertRaises(ValueError): encode_round(1, {"ana": 2, "bo": 1}, 0, "ana", {})
        for bad in (None, {**result, "ballots": True}, {**result, "rounds": []},
                    {**result, "winner": "bo"}, {**result, "rounds": [first]},
                    {**result, "rounds": [{**first, "round": True}, result["rounds"][1]]}):
            self.assertEqual(code(self, decode_result, bad), "malformed_result")
    def test_tally_majority_lowest_balance_and_digest(self):
        counted = tally((["bo", "ana"], [], ["cy"], ["ana"]), ("ana", "bo"))
        self.assertEqual(counted, {"totals": {"ana": 1, "bo": 1}, "exhausted": 2})
        self.assertEqual((majority({"ana": 3, "bo": 2}), majority({"ana": 2, "bo": 2}), majority({"ana": 0})), ("ana", None, "ana"))
        self.assertEqual(lowest({"ana": 2, "bo": 2, "cy": 3}, ["cy", "bo", "ana"]), "bo")
        self.assertTrue(balanced(encode_round(1, {"ana": 2, "bo": 1}, 1, None, {}), 4))
        self.assertFalse(balanced(encode_round(1, {"ana": 2, "bo": 1}, 1, None, {}), 3))
        result = encode_result("ana", 1, [encode_round(1, {"ana": 1}, 0, None, {})])
        self.assertEqual(canonical({"b": 1, "a": None}), '{"a":null,"b":1}')
        self.assertEqual(result_digest(result), hashlib.sha256(canonical(result).encode("utf-8")).hexdigest())
        for args in ((None, ["ana"]), ([None], ["ana"]), ([], []), ([], ["ana", "ana"])):
            with self.assertRaises(ValueError): tally(*args)
        with self.assertRaises(ValueError): majority({"ana": True})
        with self.assertRaises(ValueError): lowest({"ana": 1, "bo": 2}, ["ana"])
class PrecinctTest(unittest.TestCase):
    def test_spec_example_merge_and_summary(self):
        election, precincts = example()
        merged = merge(election, precincts)
        self.assertEqual([ballot["id"] for ballot in merged], ["n-001", "n-002", "n-003", "n-004", "s-001", "s-002", "s-003", "s-004"])
        self.assertEqual(summary(election, precincts), {
            "north": {"ballots": 4, "totals": {"ana": 2, "bo": 1, "cy": 0}, "exhausted": 1},
            "south": {"ballots": 4, "totals": {"ana": 0, "bo": 1, "cy": 3}, "exhausted": 0}})
        self.assertIsNot(merged[0], precincts["north"][0])
    def test_intake_and_merge_failures(self):
        election, precincts = example()
        self.assertEqual(code(self, intake, election, "north", precincts["south"]), "malformed_ballot")
        duplicate = encode_ballot("n-001", "south", ["cy"])
        self.assertEqual(code(self, merge, election, {"north": precincts["north"], "south": [duplicate]}), "duplicate_ballot")
        with self.assertRaises(ValueError): merge(election, {})
        with self.assertRaises(ValueError): intake(election, Text("north"), [])
''' + _TEST_MAIN
SEED_PRECINCT_TEST = _TEST_HEAD + '''from ballot.contract import ContractError, LEGACY, decode_ballot, encode_ballot, encode_election
from ballot.precinct import intake, merge, summary
class LegacyPrecinctTest(unittest.TestCase):
    def test_legacy_intake_merge_and_summary(self):
        election = encode_election(["ana", "bo"])
        north = [encode_ballot("same-001", "north", ["ana"]), encode_ballot("n-002", "north", [])]
        south = [encode_ballot("same-001", "south", ["bo"])]
        self.assertEqual(LEGACY, "ranked_ballot_v0")
        self.assertEqual([b["ballot"] for b in merge(election, {"south": south, "north": north})],
                         ["same-001", "n-002", "same-001"])
        self.assertEqual(summary(election, {"south": south, "north": north}),
                         {"north": {"ballots": 2, "totals": {"ana": 1, "bo": 0}},
                          "south": {"ballots": 1, "totals": {"ana": 0, "bo": 1}}})
    def test_legacy_validation(self):
        election = encode_election(["ana", "bo"])
        ballot = encode_ballot("n-001", "north", ["ana"])
        self.assertEqual(decode_ballot(ballot, ["ana", "bo"]), ballot)
        with self.assertRaises(ContractError): intake(election, "south", [ballot])
        with self.assertRaises(ContractError): decode_ballot({**ballot, "prefs": ["ana", "ana"]}, ["ana", "bo"])
''' + _TEST_MAIN
assert GOLD_CONTRACT.count("MAX_ROUNDS = 16") == 1
assert all("ranked_ballot_v1" not in text for text in (SEED_CONTRACT, SEED_PRECINCT, SEED_PRECINCT_TEST))
assert "#" not in GOLD_CONTRACT + GOLD_PRECINCT + SEED_CONTRACT + SEED_PRECINCT + GOLD_PRECINCT_TEST + SEED_PRECINCT_TEST
