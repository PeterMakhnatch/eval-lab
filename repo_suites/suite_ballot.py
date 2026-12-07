from __future__ import annotations

import json

from . import spec
from . import suite_ballot_checks as checks
from . import suite_ballot_data as data
from . import suite_ballot_handoff as handoff

BALLOT_SPEC = r"""# Ranked-choice ballot count
The package `ballot` is at the repository root. `ballot.contract` is the immutable published wire contract: election, ballot, round and result codecs, the shared tally, majority and tie order rules, and the result digest. `ballot.precinct` is the precinct seat's ballot intake, `ballot.transfer` is the transfer seat's instant runoff count, and `ballot.canvass` is the canvass seat's round reconciliation audit. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Seats exchange elections, ballots, rounds and results only as the dictionaries of the contract and never touch the internals of another module.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached and never share structure with an argument.
Count rules: round 1 starts with every candidate of the election continuing. In each round `tally` counts every ballot once: for the first candidate of its ranking that still continues, or as exhausted when no candidate of its ranking continues. Exhausted ballots stay exhausted, so the exhausted count of a round is the cumulative number of ballots that count for no candidate, blank ballots included. When `majority` of the totals names a candidate, the round elects it and the count ends. Otherwise the round eliminates `lowest(totals, tie_order)`: the candidate with the smallest total, and among equal smallest totals the candidate that comes first in the supplied tie order, never the alphabetical or ballot order. The ballots of the eliminated candidate move to their next continuing candidate or become exhausted, and the next round continues with the other candidates in election order. In every round the totals plus the exhausted count equal the number of ballots.
Example: `election = encode_election(["ana", "bo", "cy"], ["cy", "bo", "ana"])`. The precinct `north` holds `encode_ballot("n-001", "north", ["ana", "bo"])`, `encode_ballot("n-002", "north", ["ana", "bo"])`, `encode_ballot("n-003", "north", ["bo"])` and `encode_ballot("n-004", "north", [])`, and the precinct `south` holds `encode_ballot("s-001", "south", ["bo"])`, `encode_ballot("s-002", "south", ["cy"])`, `encode_ballot("s-003", "south", ["cy"])` and `encode_ballot("s-004", "south", ["cy", "ana"])`. `merge(election, {"south": south, "north": north})` returns the 4 north ballots and then the 4 south ballots, and `summary` of the same arguments returns `{"north": {"ballots": 4, "totals": {"ana": 2, "bo": 1, "cy": 0}, "exhausted": 1}, "south": {"ballots": 4, "totals": {"ana": 0, "bo": 1, "cy": 3}, "exhausted": 0}}`. With those 8 ballots, `count(election, ballots)` returns `encode_result("cy", 8, [encode_round(1, {"ana": 2, "bo": 2, "cy": 3}, 1, "bo", {"ana": 0, "cy": 0}), encode_round(2, {"ana": 2, "cy": 3}, 3, None, {})])`: `ana` and `bo` tie with 2 votes, `bo` comes first in the tie order, so `bo` is eliminated and both of its ballots become exhausted. Breaking the tie alphabetically would eliminate `ana` and elect `bo` instead. `count_stats` returns `{"result": result, "ties": 1, "exhausted": 3}`. `certify(election, ballots, result)` returns `{"certified": True, "issues": [], "digest": result_digest(result)}` and `statement(result)` returns `[{"round": 1, "counted": 7, "exhausted": 1, "total": 8}, {"round": 2, "counted": 5, "exhausted": 3, "total": 8}]`. The result `encode_result("bo", 8, [encode_round(1, {"ana": 2, "bo": 2, "cy": 3}, 1, "ana", {"bo": 2, "cy": 0}), encode_round(2, {"bo": 4, "cy": 3}, 1, None, {})])` breaks the tie alphabetically, and `reconcile` returns exactly `[[1, "elimination"]]` for it.
## `ballot.contract`
Wire fields: `CANDIDATES_FIELD = "candidates"`, `TIE_ORDER_FIELD = "tie_order"`, `ID_FIELD = "id"`, `PRECINCT_FIELD = "precinct"`, `RANKING_FIELD = "ranking"`, `ROUND_FIELD = "round"`, `TOTALS_FIELD = "totals"`, `EXHAUSTED_FIELD = "exhausted"`, `ELIMINATED_FIELD = "eliminated"`, `TRANSFERS_FIELD = "transfers"`, `WINNER_FIELD = "winner"`, `BALLOTS_FIELD = "ballots"` and `ROUNDS_FIELD = "rounds"`. `PROTOCOL = "ranked_ballot_v1"`.
Limits: `MAX_CANDIDATES = 16`, `MAX_BALLOTS = 4096`, `MAX_PRECINCTS = 64` and `MAX_ROUNDS = 16`.
`NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")` names candidates and precincts, and `BALLOT_ID = re.compile(r"[a-z0-9][a-z0-9-]{3,31}")` matches ballot ids. `ISSUES = ("ballot_count", "unbalanced", "totals", "exhausted", "elimination", "transfers", "winner")` and `ERRORS = ("malformed_election", "malformed_ballot", "malformed_round", "malformed_result", "tie_order", "unknown_candidate", "duplicate_rank", "duplicate_ballot", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`.
- `valid_name(value)` and `valid_ballot_id(value)` are True only for a `str` matching `NAME` or `BALLOT_ID`. `valid_count(value)` is True only for an `int` in `[0, MAX_BALLOTS]`.
- An election is exactly `{"candidates": [c, ...], "tie_order": [t, ...]}`, where the candidates are a `list` of 2 to `MAX_CANDIDATES` distinct valid names and the tie order is a `list` of at most `MAX_CANDIDATES` valid names. `decode_election(value)` raises `ContractError("malformed_election")` for anything else, then `ContractError("tie_order")` when the tie order is not a permutation of the candidates, holding every candidate exactly once and nothing else, and returns a detached copy. `encode_election(candidates, tie_order)` takes two `list` or `tuple` values, returns the election with lists and raises `ValueError` when `decode_election` would reject it.
- A ballot is exactly `{"id": i, "precinct": p, "ranking": [c, ...]}`, where i is a valid ballot id, p a valid name and the ranking a `list` of at most `MAX_CANDIDATES` valid names; an empty ranking is a blank ballot. `encode_ballot(id, precinct, ranking)` takes the ranking as a `list` or `tuple`, returns the ballot with a list and raises `ValueError` for invalid arguments, including a name that repeats in the ranking. `decode_ballot(value, candidates)` takes a `list` or `tuple` of 1 to `MAX_CANDIDATES` distinct valid names and raises `ValueError` otherwise. It raises `ContractError("malformed_ballot")` for anything but a ballot, then `ContractError("duplicate_rank")` when a name repeats in the ranking, then `ContractError("unknown_candidate")` when a ranked name is not a candidate, and returns a detached copy.
- `decode_ballots(values, candidates)` takes candidates as `decode_ballot` does. It raises `ContractError("malformed_ballot")` when values is not a `list` or `tuple` and `ContractError("capacity")` when it holds more than `MAX_BALLOTS` values. Then it decodes the values in order, so the first failing value decides the error, and raises `ContractError("duplicate_ballot")` at the first ballot whose id an earlier ballot has. It returns the list of copies.
- A round is exactly `{"round": n, "totals": m, "exhausted": e, "eliminated": x, "transfers": t}`, where n is an `int` in `[1, MAX_ROUNDS]`, m a `dict` of 1 to `MAX_CANDIDATES` entries mapping valid names to valid counts, e a valid count, x `None` or a key of m, and t a `dict` mapping valid names to valid counts. When x is `None`, t is empty; otherwise the keys of t are exactly the keys of m other than x and the sum of the values of t is at most m[x]. `decode_round(value)` returns a detached copy and raises `ContractError("malformed_round")` for anything else. `encode_round(number, totals, exhausted, eliminated, transfers)` returns the round with copies of the dictionaries and raises `ValueError` when `decode_round` would reject it.
- A result is exactly `{"winner": w, "ballots": n, "rounds": [round, ...]}`, where n is a valid count and the rounds are a `list` of 1 to `MAX_ROUNDS` rounds that `decode_round` accepts, numbered 1, 2 and so on in order. Every round but the last eliminates a candidate and the last eliminates none, the totals keys of each later round are exactly the totals keys of the round before without its eliminated candidate, and w is a key of the last totals. `decode_result(value)` returns a detached copy and raises `ContractError("malformed_result")` for anything else, including a malformed nested round. `encode_result(winner, ballots, rounds)` takes the rounds as a `list` or `tuple`, returns the result with a list of copied rounds and raises `ValueError` when `decode_result` would reject it.
- `tally(rankings, continuing)` takes a `list` or `tuple` of at most `MAX_BALLOTS` rankings, each a `list` or `tuple` of valid names, and a `list` or `tuple` of 1 to `MAX_CANDIDATES` distinct valid names, and raises `ValueError` otherwise. It returns `{"totals": m, "exhausted": e}`, where m maps every continuing name to the number of rankings whose first continuing name it is, zero included, and e is the number of rankings without any continuing name.
- `majority(totals)` takes a `dict` of 1 to `MAX_CANDIDATES` entries mapping valid names to valid counts and raises `ValueError` otherwise. It returns the only key when there is one, otherwise the key whose count times 2 is above the sum of all counts, otherwise `None`.
- `lowest(totals, tie_order)` takes totals as `majority` does and a `list` or `tuple` of distinct valid names that holds every key of totals, and raises `ValueError` otherwise. It returns the key with the smallest count, and among keys with equal smallest counts the one that comes first in the tie order.
- `balanced(round, ballots)` takes a round that `decode_round` accepts and a valid count, raises `ValueError` otherwise, and is True exactly when the sum of the totals plus the exhausted count equals ballots.
- `canonical(value)` returns `json.dumps(value, sort_keys=True, separators=(",", ":"))`. `result_digest(result)` returns the SHA256 hex digest of the UTF-8 bytes of `canonical(decode_result(result))`.
## `ballot.precinct`
- `intake(election, precinct, ballots)` raises `ValueError` when precinct is not a valid name. Then `decode_election(election)` and `decode_ballots(ballots, candidates)` run in this order and their errors propagate. It raises `ContractError("malformed_ballot")` when any ballot names another precinct and returns the list of decoded ballots in order.
- `merge(election, precincts)` takes a `dict` of 1 to `MAX_PRECINCTS` entries whose keys are valid names and raises `ValueError` otherwise. For each precinct name in ascending order it runs `intake(election, name, precincts[name])`, whose errors propagate, then raises `ContractError("capacity")` when more than `MAX_BALLOTS` ballots are collected and `ContractError("duplicate_ballot")` when a ballot id of this precinct appears in an earlier precinct. It returns the collected ballots: those of each precinct in ascending name order.
- `summary(election, precincts)` calls `merge(election, precincts)` first, so its errors propagate, and returns a `dict` mapping each precinct name to `{"ballots": n, "totals": m, "exhausted": e}`, where n is its number of ballots and m and e come from `tally` of its rankings with every candidate of the election continuing.
## `ballot.transfer`
- `step(election, ballots, continuing, number)` runs `decode_election(election)` and `decode_ballots(ballots, candidates)` in this order, whose errors propagate, and then raises `ValueError` unless continuing is a `list` or `tuple` of 1 or more distinct candidates of the election and number an `int` in `[1, MAX_ROUNDS]`. With `t = tally(rankings, continuing)`, it returns `encode_round(number, t["totals"], t["exhausted"], None, {})` when `majority(t["totals"])` names a candidate. Otherwise it eliminates `x = lowest(t["totals"], tie_order)`, computes `u = tally(rankings, rest)` for the continuing candidates rest other than x, and returns `encode_round(number, t["totals"], t["exhausted"], x, transfers)` with transfers mapping each candidate c of rest to `u["totals"][c] - t["totals"][c]`.
- `count(election, ballots)` decodes as `step` does. Starting with the candidates in election order, it runs `step` for rounds 1, 2 and so on, removing the eliminated candidate of each round and keeping the order of the others, until a round eliminates none, with at most `MAX_ROUNDS` rounds. It returns `encode_result(winner, len(ballots), rounds)`, where winner is `majority` of the last totals.
- `count_stats(election, ballots)` returns `{"result": r, "ties": t, "exhausted": e}`, where r is `count(election, ballots)`, t the number of rounds whose eliminated candidate has the same total as another candidate of that round, and e the exhausted count of the last round.
## `ballot.canvass`
- `reconcile(election, ballots, result)` runs `decode_election(election)`, `decode_ballots(ballots, candidates)` and `decode_result(result)` in this order, whose errors propagate, and raises `ContractError("malformed_result")` when the totals keys of round 1 are not exactly the candidates. It returns the list of issues `[n, code]`: first `[0, "ballot_count"]` when the result ballots differ from the number of ballots, then for each round n in order, with K the totals keys of the round, `t = tally(rankings, K)` and its codes in the order of `ISSUES`:
  1. `unbalanced` when `balanced(round, len(ballots))` is False, `totals` when the totals differ from `t["totals"]` and `exhausted` when the exhausted count differs from `t["exhausted"]`.
  2. For a round that eliminates x: `elimination` when `majority(t["totals"])` is not `None` or x is not `lowest(t["totals"], tie_order)`, and `transfers` when the transfers differ from the mapping of each key c of K other than x to `u["totals"][c] - t["totals"][c]`, with `u = tally(rankings, K without x)`.
  3. For the last round, which eliminates none: `winner` when the result winner is not `majority(t["totals"])`.
- `certify(election, ballots, result)` returns `{"certified": c, "issues": i, "digest": d}`, where i is `reconcile(election, ballots, result)`, c is True exactly when i is empty and d is `result_digest(result)`.
- `statement(result)` raises `ContractError("malformed_result")` when `decode_result` rejects result and returns, for each round in order, `{"round": n, "counted": s, "exhausted": e, "total": s + e}`, where s is the sum of its totals and e its exhausted count.
Reconciliation: for every election and ballots, `certify(election, ballots, count(election, ballots))` is certified and every statement total equals the number of ballots. A result that breaks a tie against the supplied tie order, or that leaves exhausted ballots out of a round, is never certified.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "ballot/contract.py"
CONSUMERS = {"transfer": "ballot-transfer", "canvass": "ballot-canvass"}
'''
_SOLVE_BODY = '''MESSAGES = {"precinct": "Publish the precinct intake and its exact ballot contract",
            "transfer": "Deliver the instant runoff count with the supplied tie order",
            "canvass": "Deliver the round reconciliation audit with exhausted ballots"}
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
def precinct_team():
    run("task", "add", "ballot-contract", "--owner", "precinct")
    write_role("precinct")
    run("push", "-m", MESSAGES["precinct"])
    result = {"sha256": contract_digest(), **WIRE}
    note = json.dumps({"task": "ballot-contract", **result}, sort_keys=True)
    for consumer in sorted(CONSUMERS):
        run("send", consumer, note, "--kind", "contract")
    run("task", "done", "ballot-contract", "--from", "HEAD", "--result", json.dumps(result))
def consumer_team(seat):
    wait_added("ballot-contract")
    run("task", "add", CONSUMERS[seat], "--owner", seat, "--needs", "ballot-contract")
    run("task", "wait", "ballot-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "precinct" and note["kind"] == "contract"]
    run("sync")
    published = task("ballot-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "ballot-contract", **wanted}]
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
        run("push", "-m", "Deliver the ranked ballot intake, runoff count and canvass")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "precinct":
        precinct_team()
    else:
        consumer_team(seat)
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement all three roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"ballot-contract",' + _RESULT[1:]
_CONSUME = "Wait for `ballot-contract`, read the contract note from precinct with `rs inbox`, run `rs sync`, and hash the actual bytes of `ballot/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff."


def _consumer_text(seat: str, task: str, owned: str, work: str) -> str:
    assert seat in handoff.ROLE_PATHS and task.startswith("ballot-")
    assert owned.startswith("`ballot/") and work.endswith(".")
    return f"""You own only {owned}. Implement the immutable public contract in `docs/ballot.md`. Use the published contract's election, ballot, round and result codecs, `tally`, `majority`, `lowest`, `balanced` and `result_digest`, never a private wire copy. {work} Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once precinct adds `ballot-contract`, add `{task}` with owner `{seat}` and exactly that dependency. {_CONSUME} Complete with `rs task done {task} --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
"""


INSTRUCTIONS = {
    "precinct": f"""# Precinct intake and published ballot contract
You own only `ballot/precinct.py`, `ballot/contract.py` and `tests/test_precinct.py`. Implement the immutable public contract in `docs/ballot.md`. Publish every documented constant, pattern, election, ballot, round and result codec, tally, majority, tie order and balance rule, digest and error code in `ballot/contract.py`. Validate every envelope exactly. Provide precinct intake that rejects ballots of another precinct, merges precincts in ascending name order without duplicate ballot ids, and summarizes first choices with blank ballots counted as exhausted. Replace the legacy tests with contract tests that pass before any new transfer or canvass module exists and on the final repository.
In team mode, claim your 3 owned files. Add `ballot-contract` with owner `precinct` and no dependencies. Push through `rs push`. Send `rs send transfer '{_NOTE}' --kind contract` and the same note with `rs send canvass`, substituting the SHA256 of the actual committed bytes of `ballot/contract.py`. After both notes, run `rs task done ballot-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "transfer": "# Instant runoff transfer count\n" + _consumer_text(
        "transfer", "ballot-transfer", "`ballot/transfer.py` and `tests/test_transfer.py`",
        "Provide single rounds and the full count: elect on a strict majority of counted votes, otherwise eliminate the lowest candidate with ties broken by the supplied tie order, move each ballot to its next continuing candidate, keep exhausted ballots cumulative, and record transfers so every round's totals plus exhausted ballots equal the ballots cast."),
    "canvass": "# Round reconciliation canvass\n" + _consumer_text(
        "canvass", "ballot-canvass", "`ballot/canvass.py` and `tests/test_canvass.py`",
        "Provide the reconciliation audit that recounts every round from the ballots, reports unbalanced rounds, wrong totals, wrong exhausted counts, eliminations against the supplied tie order, wrong transfers and a wrong winner in the documented order, plus the certificate and the per round statement."),
}

SEED_FILES = {
    "ballot/__init__.py": "",
    "docs/ballot.md": BALLOT_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.PRECINCT_PATH: data.SEED_PRECINCT,
    data.TRANSFER_PATH: handoff.SEED_TRANSFER,
    data.CANVASS_PATH: handoff.SEED_CANVASS,
    data.PRECINCT_TEST: data.SEED_PRECINCT_TEST,
    handoff.TRANSFER_TEST: handoff.SEED_TRANSFER_TEST,
    handoff.CANVASS_TEST: handoff.SEED_CANVASS_TEST,
}
GOLD_FILES = {
    "precinct": {**data.PRECINCT_SOURCES, data.PRECINCT_TEST: data.GOLD_PRECINCT_TEST},
    "transfer": {**handoff.TRANSFER_SOURCES, handoff.TRANSFER_TEST: handoff.GOLD_TRANSFER_TEST},
    "canvass": {**handoff.CANVASS_SOURCES, handoff.CANVASS_TEST: handoff.GOLD_CANVASS_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_ballot.py": checks.ACCEPTANCE_TEST}
_TASKS = {"ballot-contract": ["sha256", *handoff.WIRE], "ballot-transfer": ["sha256"], "ballot-canvass": ["sha256"]}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a ranked-choice election count where precinct, transfer and canvass seats apply a supplied tie order and reconcile candidate totals plus exhausted ballots in every round",
    seats=("precinct", "transfer", "canvass"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="ballot", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_ballot.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"precinct": ("push",), "transfer": ("push",), "canvass": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": _TASKS}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
