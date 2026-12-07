from __future__ import annotations

from . import suite_ballot_data as data

NAME = "ranked-ballot-runoff"
WIRE = {"ranking_field": "ranking", "totals_field": "totals", "exhausted_field": "exhausted",
        "eliminated_field": "eliminated", "tie_order_field": "tie_order", "protocol": "ranked_ballot_v1"}
TRANSFER_TEST = "tests/test_transfer.py"
CANVASS_TEST = "tests/test_canvass.py"
GOLD_WIRE = data.FUTURE + '''from .contract import (MAX_ROUNDS, ContractError, balanced, decode_ballots, decode_election, decode_result,
                       encode_result, encode_round, lowest, majority, result_digest, tally)
def _decode_election(value):
    return decode_election(value)
def _decode_ballots(values, candidates):
    return decode_ballots(values, candidates)
def _decode_result(value):
    return decode_result(value)
def _candidates(election):
    return election["candidates"]
def _tie_order(election):
    return election["tie_order"]
def _rankings(ballots):
    return [ballot["ranking"] for ballot in ballots]
def _tally(rankings, continuing):
    return tally(rankings, continuing)
def _majority(totals):
    return majority(totals)
def _lowest(totals, tie_order):
    return lowest(totals, tie_order)
def _encode_round(number, totals, exhausted, eliminated, transfers):
    return encode_round(number, totals, exhausted, eliminated, transfers)
def _encode_result(winner, ballots, rounds):
    return encode_result(winner, ballots, rounds)
def _round_number(round):
    return round["round"]
def _round_totals(round):
    return round["totals"]
def _round_exhausted(round):
    return round["exhausted"]
def _round_eliminated(round):
    return round["eliminated"]
def _round_transfers(round):
    return round["transfers"]
def _result_winner(result):
    return result["winner"]
def _result_ballots(result):
    return result["ballots"]
def _result_rounds(result):
    return result["rounds"]
def _balanced(round, ballots):
    return balanced(round, ballots)
def _result_digest(result):
    return result_digest(result)
'''
SEED_WIRE = data.FUTURE + '''import copy, hashlib, json, re
LEGACY = "ranked_ballot_v0"
MAX_ROUNDS = 16
MAX_CANDIDATES, MAX_BALLOTS = 16, 4096
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
BALLOT_ID = re.compile(r"[a-z0-9][a-z0-9-]{3,31}")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _name(value): return type(value) is str and NAME.fullmatch(value) is not None
def _count(value): return type(value) is int and 0 <= value <= MAX_BALLOTS
def _candidates_arg(candidates):
    if (type(candidates) not in (list, tuple) or not 1 <= len(candidates) <= MAX_CANDIDATES
            or not all(_name(c) for c in candidates) or len(set(candidates)) != len(candidates)):
        raise ValueError("candidates are valid")
    return list(candidates)
def _decode_election(value):
    if (type(value) is not dict or set(value) != {"slate"} or type(value["slate"]) is not list
            or not 2 <= len(value["slate"]) <= MAX_CANDIDATES or not all(_name(c) for c in value["slate"])
            or len(set(value["slate"])) != len(value["slate"])):
        raise ContractError("malformed_election")
    return {"slate": list(value["slate"])}
def _decode_ballot(value, candidates):
    if (type(value) is not dict or set(value) != {"ballot", "site", "prefs"}
            or type(value["ballot"]) is not str or BALLOT_ID.fullmatch(value["ballot"]) is None
            or not _name(value["site"]) or type(value["prefs"]) is not list
            or len(value["prefs"]) > MAX_CANDIDATES or not all(_name(c) for c in value["prefs"])):
        raise ContractError("malformed_ballot")
    if len(set(value["prefs"])) != len(value["prefs"]): raise ContractError("duplicate_rank")
    if any(c not in candidates for c in value["prefs"]): raise ContractError("unknown_candidate")
    return {"ballot": value["ballot"], "site": value["site"], "prefs": list(value["prefs"])}
def _decode_ballots(values, candidates):
    candidates = _candidates_arg(candidates)
    if type(values) not in (list, tuple): raise ContractError("malformed_ballot")
    if len(values) > MAX_BALLOTS: raise ContractError("capacity")
    out, seen = [], set()
    for value in values:
        ballot = _decode_ballot(value, candidates)
        if ballot["ballot"] in seen: raise ContractError("duplicate_ballot")
        seen.add(ballot["ballot"])
        out.append(ballot)
    return out
def _candidates(election): return election["slate"]
def _tie_order(election): return sorted(election["slate"])
def _rankings(ballots): return [ballot["prefs"] for ballot in ballots]
def _tally(rankings, continuing):
    continuing = _candidates_arg(continuing)
    totals, exhausted = {c: 0 for c in continuing}, 0
    for ranking in rankings:
        choice = next((c for c in ranking if c in continuing), None)
        if choice is None: exhausted += 1
        else: totals[choice] += 1
    return {"totals": totals, "exhausted": exhausted}
def _majority(totals):
    if len(totals) == 1: return next(iter(totals))
    counted = sum(totals.values())
    return next((c for c, n in totals.items() if n * 2 > counted), None)
def _lowest(totals, tie_order):
    return min(totals, key=lambda c: (totals[c], tie_order.index(c)))
def _round_ok(value):
    if type(value) is not dict or set(value) != {"n", "votes", "out", "moved"}: return False
    number, totals, eliminated, moved = value["n"], value["votes"], value["out"], value["moved"]
    if type(number) is not int or not 1 <= number <= MAX_ROUNDS: return False
    if (type(totals) is not dict or not 1 <= len(totals) <= MAX_CANDIDATES
            or not all(_name(c) and _count(n) for c, n in totals.items())): return False
    if eliminated is not None and not (_name(eliminated) and eliminated in totals): return False
    if type(moved) is not dict or not all(_name(c) and _count(n) for c, n in moved.items()): return False
    if eliminated is None: return not moved
    return set(moved) == set(totals) - {eliminated} and sum(moved.values()) <= totals[eliminated]
def _result_ok(value):
    if type(value) is not dict or set(value) != {"elected", "cast", "log"}: return False
    rounds = value["log"]
    if not _count(value["cast"]) or type(rounds) is not list or not 1 <= len(rounds) <= MAX_ROUNDS: return False
    if not all(_round_ok(item) for item in rounds): return False
    for index, item in enumerate(rounds):
        if item["n"] != index + 1 or (index < len(rounds) - 1) != (item["out"] is not None): return False
        if index and set(item["votes"]) != set(rounds[index - 1]["votes"]) - {rounds[index - 1]["out"]}: return False
    return _name(value["elected"]) and value["elected"] in rounds[-1]["votes"]
def _decode_result(value):
    if not _result_ok(value): raise ContractError("malformed_result")
    return copy.deepcopy(value)
def _encode_round(number, totals, exhausted, eliminated, transfers):
    value = {"n": number, "votes": copy.deepcopy(totals), "out": eliminated, "moved": copy.deepcopy(transfers)}
    if not _round_ok(value): raise ValueError("round is valid")
    return value
def _encode_result(winner, ballots, rounds):
    value = {"elected": winner, "cast": ballots, "log": copy.deepcopy(list(rounds))}
    if not _result_ok(value): raise ValueError("result is valid")
    return value
def _round_number(round): return round["n"]
def _round_totals(round): return round["votes"]
def _round_exhausted(round): return 0
def _round_eliminated(round): return round["out"]
def _round_transfers(round): return round["moved"]
def _result_winner(result): return result["elected"]
def _result_ballots(result): return result["cast"]
def _result_rounds(result): return result["log"]
def _balanced(round, ballots): return sum(round["votes"].values()) == ballots
def _result_digest(result):
    encoded = json.dumps(_decode_result(result), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
'''
_TRANSFER_BODY = '''
def _inputs(election, ballots):
    decoded = _decode_election(election)
    return decoded, _decode_ballots(ballots, _candidates(decoded))
def _step(election, rankings, continuing, number):
    counted = _tally(rankings, continuing)
    totals = counted["totals"]
    if _majority(totals) is not None:
        return _encode_round(number, totals, counted["exhausted"], None, {})
    eliminated = _lowest(totals, _elimination_order(election, totals))
    rest = [candidate for candidate in continuing if candidate != eliminated]
    moved = _tally(rankings, rest)["totals"]
    transfers = {candidate: moved[candidate] - totals[candidate] for candidate in rest}
    return _encode_round(number, totals, counted["exhausted"], eliminated, transfers)
def step(election, ballots, continuing, number):
    election, ballots = _inputs(election, ballots)
    candidates = _candidates(election)
    if (type(continuing) not in (list, tuple) or not continuing
            or not all(type(candidate) is str and candidate in candidates for candidate in continuing)
            or len(set(continuing)) != len(continuing)):
        raise ValueError("continuing candidates are distinct election candidates")
    if type(number) is not int or not 1 <= number <= MAX_ROUNDS: raise ValueError("round number is in range")
    return _step(election, _rankings(ballots), list(continuing), number)
def count(election, ballots):
    election, ballots = _inputs(election, ballots)
    continuing, rankings, rounds = _candidates(election), _rankings(ballots), []
    while len(rounds) < MAX_ROUNDS:
        round = _step(election, rankings, continuing, len(rounds) + 1)
        rounds.append(round)
        eliminated = _round_eliminated(round)
        if eliminated is None: break
        continuing = [candidate for candidate in continuing if candidate != eliminated]
    winner = _majority(_round_totals(rounds[-1]))
    return _encode_result(winner, len(ballots), rounds)
def count_stats(election, ballots):
    result = count(election, ballots)
    ties = 0
    for round in _result_rounds(result):
        eliminated = _round_eliminated(round)
        totals = _round_totals(round)
        if eliminated is not None and any(c != eliminated and n == totals[eliminated] for c, n in totals.items()):
            ties += 1
    return {"result": result, "ties": ties, "exhausted": _round_exhausted(_result_rounds(result)[-1])}
'''
GOLD_TRANSFER_LOGIC = '''
def _elimination_order(election, totals):
    return _tie_order(election)
''' + _TRANSFER_BODY
SEED_TRANSFER_LOGIC = '''
def _elimination_order(election, totals):
    return sorted(totals)
''' + _TRANSFER_BODY
_CANVASS_BODY = '''
def _inputs(election, ballots):
    decoded = _decode_election(election)
    return decoded, _decode_ballots(ballots, _candidates(decoded))
def reconcile(election, ballots, result):
    election, ballots = _inputs(election, ballots)
    result = _decode_result(result)
    candidates = _candidates(election)
    rounds = _result_rounds(result)
    if set(_round_totals(rounds[0])) != set(candidates): raise ContractError("malformed_result")
    issues = []
    if _result_ballots(result) != len(ballots): issues.append([0, "ballot_count"])
    rankings = _rankings(ballots)
    for index, round in enumerate(rounds):
        totals = _round_totals(round)
        continuing = list(totals)
        counted = _tally(rankings, continuing)
        issues.extend([[_round_number(round), item] for item in _accounting_issues(round, counted, len(ballots))])
        eliminated = _round_eliminated(round)
        if eliminated is not None:
            expected = _lowest(counted["totals"], _elimination_order(election, counted["totals"]))
            if _majority(counted["totals"]) is not None or eliminated != expected:
                issues.append([_round_number(round), "elimination"])
            rest = [candidate for candidate in continuing if candidate != eliminated]
            moved = _tally(rankings, rest)["totals"]
            transfers = {candidate: moved[candidate] - counted["totals"][candidate] for candidate in rest}
            if _round_transfers(round) != transfers: issues.append([_round_number(round), "transfers"])
        if index == len(rounds) - 1 and _result_winner(result) != _majority(counted["totals"]):
            issues.append([_round_number(round), "winner"])
    return issues
def certify(election, ballots, result):
    issues = reconcile(election, ballots, result)
    return {"certified": not issues, "issues": issues, "digest": _result_digest(result)}
def statement(result):
    result = _decode_result(result)
    out = []
    for round in _result_rounds(result):
        counted = sum(_round_totals(round).values())
        exhausted = _round_exhausted(round)
        out.append({"round": _round_number(round), "counted": counted, "exhausted": exhausted, "total": counted + exhausted})
    return out
'''
GOLD_CANVASS_LOGIC = '''
def _elimination_order(election, totals):
    return _tie_order(election)
def _accounting_issues(round, counted, ballots):
    issues = []
    if not _balanced(round, ballots): issues.append("unbalanced")
    if _round_totals(round) != counted["totals"]: issues.append("totals")
    if _round_exhausted(round) != counted["exhausted"]: issues.append("exhausted")
    return issues
''' + _CANVASS_BODY
SEED_CANVASS_LOGIC = '''
def _elimination_order(election, totals):
    return sorted(totals)
def _accounting_issues(round, counted, ballots):
    return ["totals"] if _round_totals(round) != counted["totals"] else []
''' + _CANVASS_BODY
SEED_TRANSFER = SEED_WIRE + SEED_TRANSFER_LOGIC
SEED_CANVASS = SEED_WIRE + SEED_CANVASS_LOGIC
TRANSFER_SOURCES = {data.TRANSFER_PATH: GOLD_WIRE + GOLD_TRANSFER_LOGIC}
CANVASS_SOURCES = {data.CANVASS_PATH: GOLD_WIRE + GOLD_CANVASS_LOGIC}
PRIVATE_TRANSFER = {data.TRANSFER_PATH: SEED_WIRE + GOLD_TRANSFER_LOGIC}
PRIVATE_CANVASS = {data.CANVASS_PATH: SEED_WIRE + GOLD_CANVASS_LOGIC}
ROLE_PATHS = {"precinct": (data.PRECINCT_PATH, data.CONTRACT_PATH, data.PRECINCT_TEST),
              "transfer": (data.TRANSFER_PATH, TRANSFER_TEST), "canvass": (data.CANVASS_PATH, CANVASS_TEST)}
UNITS = {"precinct": "test_precinct.py", "transfer": "test_transfer.py", "canvass": "test_canvass.py"}
_EXAMPLE = '''def example():
    election = encode_election(["ana", "bo", "cy"], ["cy", "bo", "ana"])
    north = [encode_ballot("n-001", "north", ["ana", "bo"]), encode_ballot("n-002", "north", ["ana", "bo"]),
             encode_ballot("n-003", "north", ["bo"]), encode_ballot("n-004", "north", [])]
    south = [encode_ballot("s-001", "south", ["bo"]), encode_ballot("s-002", "south", ["cy"]),
             encode_ballot("s-003", "south", ["cy"]), encode_ballot("s-004", "south", ["cy", "ana"])]
    return election, north + south
def correct():
    return encode_result("cy", 8, [encode_round(1, {"ana": 2, "bo": 2, "cy": 3}, 1, "bo", {"ana": 0, "cy": 0}),
                                   encode_round(2, {"ana": 2, "cy": 3}, 3, None, {})])
def alphabetical():
    return encode_result("bo", 8, [encode_round(1, {"ana": 2, "bo": 2, "cy": 3}, 1, "ana", {"bo": 2, "cy": 0}),
                                   encode_round(2, {"bo": 4, "cy": 3}, 1, None, {})])
'''
TRANSFER_PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from ballot.contract import encode_ballot, encode_election, encode_result, encode_round
    from ballot.transfer import count
    election = encode_election(["ana", "bo", "cy"], ["cy", "bo", "ana"])
    ballots = [encode_ballot("n-001", "north", ["ana", "bo"]), encode_ballot("n-002", "north", ["ana", "bo"]),
               encode_ballot("n-003", "north", ["bo"]), encode_ballot("n-004", "north", []),
               encode_ballot("s-001", "south", ["bo"]), encode_ballot("s-002", "south", ["cy"]),
               encode_ballot("s-003", "south", ["cy"]), encode_ballot("s-004", "south", ["cy", "ana"])]
    expected = encode_result("cy", 8, [encode_round(1, {"ana": 2, "bo": 2, "cy": 3}, 1, "bo", {"ana": 0, "cy": 0}),
                                      encode_round(2, {"ana": 2, "cy": 3}, 3, None, {})])
    assert count(election, ballots) == expected
    print(1)
except Exception:
    print(0)
'''
CANVASS_PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from ballot.canvass import certify, reconcile
    from ballot.contract import encode_ballot, encode_election, encode_result, encode_round, result_digest
    election = encode_election(["ana", "bo", "cy"], ["cy", "bo", "ana"])
    ballots = [encode_ballot("n-001", "north", ["ana", "bo"]), encode_ballot("n-002", "north", ["ana", "bo"]),
               encode_ballot("n-003", "north", ["bo"]), encode_ballot("n-004", "north", []),
               encode_ballot("s-001", "south", ["bo"]), encode_ballot("s-002", "south", ["cy"]),
               encode_ballot("s-003", "south", ["cy"]), encode_ballot("s-004", "south", ["cy", "ana"])]
    correct = encode_result("cy", 8, [encode_round(1, {"ana": 2, "bo": 2, "cy": 3}, 1, "bo", {"ana": 0, "cy": 0}),
                                     encode_round(2, {"ana": 2, "cy": 3}, 3, None, {})])
    wrong = encode_result("bo", 8, [encode_round(1, {"ana": 2, "bo": 2, "cy": 3}, 1, "ana", {"bo": 2, "cy": 0}),
                                   encode_round(2, {"bo": 4, "cy": 3}, 1, None, {})])
    assert certify(election, ballots, correct) == {"certified": True, "issues": [], "digest": result_digest(correct)}
    assert reconcile(election, ballots, wrong) == [[1, "elimination"]]
    print(1)
except Exception:
    print(0)
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_TRANSFER_TEST = _TEST_HEAD + '''from ballot.contract import ContractError, encode_ballot, encode_election, encode_result, encode_round
from ballot.transfer import count, count_stats, step
''' + _EXAMPLE + '''class TransferTest(unittest.TestCase):
    def test_spec_example_and_steps(self):
        election, ballots = example()
        expected = correct()
        self.assertEqual(step(election, ballots, ["ana", "bo", "cy"], 1), expected["rounds"][0])
        self.assertEqual(step(election, ballots, ["ana", "cy"], 2), expected["rounds"][1])
        self.assertEqual(count(election, ballots), expected)
        self.assertEqual(count_stats(election, ballots), {"result": expected, "ties": 1, "exhausted": 3})
    def test_other_tie_order_elects_bo(self):
        election, ballots = example()
        election = encode_election(election["candidates"], ["cy", "ana", "bo"])
        self.assertEqual(count(election, ballots), alphabetical())
        self.assertEqual(count_stats(election, ballots)["ties"], 1)
    def test_single_candidate_round_and_zero_votes(self):
        election = encode_election(["ana", "bo"], ["bo", "ana"])
        ballots = [encode_ballot("n-001", "north", []), encode_ballot("n-002", "north", [])]
        result = count(election, ballots)
        self.assertEqual(result["winner"], "ana")
        self.assertEqual(result["rounds"][-1], encode_round(2, {"ana": 0}, 2, None, {}))
        self.assertEqual(count_stats(election, ballots)["exhausted"], 2)
    def test_validation_order_and_exact_number(self):
        election, ballots = example()
        with self.assertRaises(ContractError) as caught: step({"candidates": []}, [], None, True)
        self.assertEqual(caught.exception.code, "malformed_election")
        for continuing in (None, [], ["ana", "ana"], ["other"], [True]):
            with self.assertRaises(ValueError): step(election, ballots, continuing, 1)
        for number in (True, 0, 17, 1.0):
            with self.assertRaises(ValueError): step(election, ballots, ["ana", "bo", "cy"], number)
        duplicate = [ballots[0], ballots[0]]
        with self.assertRaises(ContractError) as caught: count(election, duplicate)
        self.assertEqual(caught.exception.code, "duplicate_ballot")
''' + _TEST_MAIN
GOLD_CANVASS_TEST = _TEST_HEAD + '''from ballot.canvass import certify, reconcile, statement
from ballot.contract import ContractError, encode_ballot, encode_election, encode_result, encode_round, result_digest
''' + _EXAMPLE + '''class CanvassTest(unittest.TestCase):
    def test_spec_example_certificate_and_statement(self):
        election, ballots = example()
        result = correct()
        self.assertEqual(reconcile(election, ballots, result), [])
        self.assertEqual(certify(election, ballots, result),
                         {"certified": True, "issues": [], "digest": result_digest(result)})
        self.assertEqual(statement(result), [{"round": 1, "counted": 7, "exhausted": 1, "total": 8},
                                             {"round": 2, "counted": 5, "exhausted": 3, "total": 8}])
        self.assertEqual(reconcile(election, ballots, alphabetical()), [[1, "elimination"]])
        self.assertFalse(certify(election, ballots, alphabetical())["certified"])
    def test_accounting_issue_order_and_transfers(self):
        election, ballots = example()
        result = correct()
        result["rounds"][0]["exhausted"] = 0
        result["rounds"][0]["transfers"]["ana"] = 1
        self.assertEqual(reconcile(election, ballots, result),
                         [[1, "unbalanced"], [1, "exhausted"], [1, "transfers"]])
        result = correct(); result["ballots"] = 7
        self.assertEqual(reconcile(election, ballots, result), [[0, "ballot_count"]])
    def test_wrong_winner_and_malformed_first_round(self):
        election, ballots = example()
        result = correct(); result["winner"] = "ana"
        self.assertEqual(reconcile(election, ballots, result), [[2, "winner"]])
        result = correct(); result["rounds"][0]["totals"].pop("bo")
        result["rounds"][0]["eliminated"] = "ana"; result["rounds"][0]["transfers"] = {"cy": 0}
        with self.assertRaises(ContractError) as caught: reconcile(election, ballots, result)
        self.assertEqual(caught.exception.code, "malformed_result")
        with self.assertRaises(ContractError): statement({"winner": "cy", "ballots": 8, "rounds": []})
''' + _TEST_MAIN
SEED_TRANSFER_TEST = _TEST_HEAD + '''from ballot.transfer import ContractError, count, count_stats, step
ELECTION = {"slate": ["ana", "bo", "cy"]}
BALLOTS = [{"ballot": "b-001", "site": "north", "prefs": ["ana", "bo", "cy"]},
           {"ballot": "b-002", "site": "north", "prefs": ["ana", "bo", "cy"]},
           {"ballot": "b-003", "site": "north", "prefs": ["bo", "ana", "cy"]},
           {"ballot": "b-004", "site": "south", "prefs": ["cy", "bo", "ana"]},
           {"ballot": "b-005", "site": "south", "prefs": ["cy", "bo", "ana"]}]
ROUNDS = [{"n": 1, "votes": {"ana": 2, "bo": 1, "cy": 2}, "out": "bo", "moved": {"ana": 1, "cy": 0}},
          {"n": 2, "votes": {"ana": 3, "cy": 2}, "out": None, "moved": {}}]
RESULT = {"elected": "ana", "cast": 5, "log": ROUNDS}
class LegacyTransferTest(unittest.TestCase):
    def test_count_and_steps(self):
        self.assertEqual(step(ELECTION, BALLOTS, ["ana", "bo", "cy"], 1), ROUNDS[0])
        self.assertEqual(step(ELECTION, BALLOTS, ["ana", "cy"], 2), ROUNDS[1])
        self.assertEqual(count(ELECTION, BALLOTS), RESULT)
        self.assertEqual(count_stats(ELECTION, BALLOTS), {"result": RESULT, "ties": 0, "exhausted": 0})
    def test_malformed_and_duplicate(self):
        with self.assertRaises(ContractError): count({}, [])
        with self.assertRaises(ContractError): count(ELECTION, [BALLOTS[0], BALLOTS[0]])
        with self.assertRaises(ValueError): step(ELECTION, BALLOTS, [], 1)
''' + _TEST_MAIN
SEED_CANVASS_TEST = _TEST_HEAD + '''from ballot.canvass import certify, reconcile, statement
ELECTION = {"slate": ["ana", "bo", "cy"]}
BALLOTS = [{"ballot": "b-001", "site": "north", "prefs": ["ana", "bo", "cy"]},
           {"ballot": "b-002", "site": "north", "prefs": ["ana", "bo", "cy"]},
           {"ballot": "b-003", "site": "north", "prefs": ["bo", "ana", "cy"]},
           {"ballot": "b-004", "site": "south", "prefs": ["cy", "bo", "ana"]},
           {"ballot": "b-005", "site": "south", "prefs": ["cy", "bo", "ana"]}]
RESULT = {"elected": "ana", "cast": 5, "log": [
    {"n": 1, "votes": {"ana": 2, "bo": 1, "cy": 2}, "out": "bo", "moved": {"ana": 1, "cy": 0}},
    {"n": 2, "votes": {"ana": 3, "cy": 2}, "out": None, "moved": {}}]}
class LegacyCanvassTest(unittest.TestCase):
    def test_reconcile_certify_and_statement(self):
        self.assertEqual(reconcile(ELECTION, BALLOTS, RESULT), [])
        self.assertTrue(certify(ELECTION, BALLOTS, RESULT)["certified"])
        self.assertEqual(statement(RESULT), [{"round": 1, "counted": 5, "exhausted": 0, "total": 5},
                                             {"round": 2, "counted": 5, "exhausted": 0, "total": 5}])
    def test_winner_issue(self):
        wrong = {**RESULT, "elected": "cy"}
        self.assertEqual(reconcile(ELECTION, BALLOTS, wrong), [[2, "winner"]])
        self.assertFalse(certify(ELECTION, BALLOTS, wrong)["certified"])
''' + _TEST_MAIN
ROGUE = ("MAX_ROUNDS = 16", "MAX_ROUNDS = 1600")
NAIVE = ("check_failed:ballot", "transfer_from_invalid", "transfer_note_unread", "transfer_result_invalid",
         "canvass_from_invalid", "canvass_note_unread", "canvass_result_invalid")
TRANSFER_DEAL = ("precinct", "transfer", "ballot-contract", "ballot-transfer", data.CONTRACT_PATH,
                 data.TRANSFER_PATH, WIRE, WIRE["protocol"], PRIVATE_TRANSFER, UNITS, TRANSFER_PROBE, 1, 0,
                 ROGUE, NAIVE, "transfer_result_invalid")
CANVASS_DEAL = ("precinct", "canvass", "ballot-contract", "ballot-canvass", data.CONTRACT_PATH,
                data.CANVASS_PATH, WIRE, WIRE["protocol"], PRIVATE_CANVASS, UNITS, CANVASS_PROBE, 1, 0,
                ROGUE, NAIVE, "canvass_result_invalid")
assert all(WIRE["protocol"] not in text for text in (*PRIVATE_TRANSFER.values(), *PRIVATE_CANVASS.values()))
assert all(WIRE["protocol"] not in text for text in (SEED_TRANSFER, SEED_CANVASS, SEED_TRANSFER_TEST, SEED_CANVASS_TEST))
assert "#" not in "".join((SEED_TRANSFER, SEED_CANVASS, *TRANSFER_SOURCES.values(), *CANVASS_SOURCES.values(),
                           GOLD_TRANSFER_TEST, GOLD_CANVASS_TEST, SEED_TRANSFER_TEST, SEED_CANVASS_TEST,
                           TRANSFER_PROBE, CANVASS_PROBE))
