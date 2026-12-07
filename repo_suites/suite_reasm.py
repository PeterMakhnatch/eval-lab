from __future__ import annotations

import json

from . import spec
from . import suite_reasm_checks as checks
from . import suite_reasm_data as data
from . import suite_reasm_handoff as handoff

REASM_SPEC = r"""# TCP stream reassembly
The package `reasm` is at the repository root. `reasm.contract` is the immutable published contract: keys, limits, error codes, 32-bit sequence arithmetic, segments, pieces and trimming. `reasm.order` is the order seat's segment orderer, `reasm.overlap` is the overlap seat's resolver of overlapping and conflicting retransmissions, and `reasm.window` is the window seat's receive window. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Seats exchange segments and pieces only as the values of the contract and never touch the internals of another module.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any work. Returned dictionaries and lists are detached and never share structure with an argument. Hexadecimal text is always lowercase with an even number of digits.
Sequence space: sequence numbers are integers modulo `2**32`. Byte k of a stream that starts at base has the sequence number `(base + k) % 2**32`, and the offset of a sequence number seq is `seq_diff(seq, base)`, the signed distance in `[-2**31, 2**31 - 1]`. A segment that starts just below `2**32` therefore continues at sequence number 0, and a segment with a negative offset starts before the stream. Comparing raw sequence numbers as plain integers mis-orders every segment after the wrap.
Overlap: the first copy received of each stream byte wins. A later copy never changes a byte that is held already, whether it arrived in order or not, and every offset where a later copy carries a different byte is a conflict. Letting a retransmission overwrite held bytes lets a conflicting copy rewrite the stream.
Window: a receiver whose next expected sequence number is n and whose window is w keeps only the bytes whose distance from n is in `[0, w)`. It trims the part of a segment before n and the part at or after n + w, keeps the rest, and delivers held bytes in sequence order from n. Accepting the bytes of a segment past the right window edge, or comparing a segment with n without the modular distance, delivers a different stream.
Example: `seq_diff(1, 2**32 - 3)` is 4, `seq_diff(2**32 - 3, 1)` is -4, `seq_diff(2**31, 0)` is `-2**31`, `seq_add(2**32 - 1, 2)` is 1 and `in_window(1, 2**32 - 2, 4)` is True. With `M = 2**32`, `BASE = M - 3` and `SEGMENTS = [segment(M - 3, b"abc"), segment(1, b"efg"), segment(M - 1, b"Cd"), segment(0, b"dEf"), segment(M - 5, b"zza"), segment(9, b"jk")]`, `order(SEGMENTS, BASE)` is `[{"offset": -2, "data": "7a7a61"}, {"offset": 0, "data": "616263"}, {"offset": 2, "data": "4364"}, {"offset": 3, "data": "644566"}, {"offset": 4, "data": "656667"}, {"offset": 12, "data": "6a6b"}]`, `coverage(SEGMENTS, BASE)` is `[[-2, 7], [12, 14]]`, `holes(SEGMENTS, BASE, 16)` is `[[7, 12], [14, 16]]` and `ready(SEGMENTS, BASE)` is 7. `resolve(SEGMENTS, BASE)` is `{"pieces": [{"offset": 0, "data": "61626364656667"}, {"offset": 12, "data": "6a6b"}], "conflicts": [2, 4]}` and `assemble(SEGMENTS, BASE)` is `b"abcdefg"`: the retransmitted `C` and `E` conflict with the first copies and lose, and the bytes before the stream are dropped. With `WINDOWED = [segment(M - 2, b"cdef"), segment(M - 4, b"ab"), segment(0, b"XYgh"), segment(12, b"zzzzzzzz"), segment(6, b"klmnopqrst"), segment(4, b"ij"), segment(M - 4, b"ab")]`, `receive(WINDOWED, M - 4, 8)` is `{"next": 12, "data": "6162636465666768696a6b6c6d6e6f70", "statuses": ["accepted", "accepted", "accepted", "out_of_window", "accepted", "accepted", "duplicate"], "pending": 0}` and `deliver(WINDOWED, M - 4, 8)` is `b"abcdefghijklmnop"`: `XY` lies before the next expected byte, `qrst` lies past the right window edge when it arrives, and the last segment is an old duplicate.
## `reasm.contract`
Keys: `SEQ_KEY = "seq"`, `DATA_KEY = "data"`, `OFFSET_KEY = "offset"`, `PIECES_KEY = "pieces"`, `CONFLICTS_KEY = "conflicts"`, `NEXT_KEY = "next"`, `STATUSES_KEY = "statuses"` and `PENDING_KEY = "pending"`. `PROTOCOL = "tcp_reasm_v1"`, `OVERLAP_RULE = "first_copy_wins"` and `WINDOW_RULE = "trim_to_window"`.
Limits: `SEQ_BITS = 32`, `SEQ_MOD = 2**32`, `HALF = 2**31`, `MAX_SEGMENT = 65535`, `MAX_WINDOW = 2**30`, `MAX_SEGMENTS = 4096` and `MAX_STREAM = 2**20`. `STATUSES = ("accepted", "duplicate", "out_of_window")` and `ERRORS = ("malformed_segment", "malformed_piece", "too_long", "capacity")`, each in this order. `ContractError(code)` has the attribute `code`.
- `valid_seq(value)` is True only for an `int` in `[0, SEQ_MOD - 1]` and never raises.
- `seq_add(seq, delta)` takes a valid seq and an `int` delta in `[-HALF, HALF - 1]`, raises `ValueError` otherwise, and returns `(seq + delta) % SEQ_MOD`.
- `seq_diff(a, b)` takes 2 valid seqs, raises `ValueError` otherwise, and returns `(a - b + HALF) % SEQ_MOD - HALF`, the d in `[-HALF, HALF - 1]` with `seq_add(b, d) == a`. `seq_lt(a, b)` is `seq_diff(a, b) < 0` and `seq_le(a, b)` is `seq_diff(a, b) <= 0`, with the same validation.
- `in_window(seq, left, size)` takes valid seqs seq and left and an `int` size in `[0, MAX_WINDOW]`, raises `ValueError` otherwise, and returns whether `(seq - left) % SEQ_MOD < size`.
- A segment is exactly `{"seq": s, "data": h}`, where s is a valid seq and h is hexadecimal text of 1 to `MAX_SEGMENT` bytes. `segment(seq, data)` takes a valid seq and `bytes` of 1 to `MAX_SEGMENT` bytes, raises `ValueError` otherwise, and returns the segment. `decode_segment(value)` returns `[s, payload]` with the `bytes` of h for exactly such a dictionary and raises `ContractError("malformed_segment")` for anything else.
- `decode_segments(value)` raises `ValueError` unless value is a `list` or `tuple`, raises `ContractError("capacity")` for more than `MAX_SEGMENTS` items, runs `decode_segment` on each item in order, whose errors propagate, raises `ContractError("too_long")` when the payloads hold more than `MAX_STREAM` bytes in total, and returns the list of decoded `[s, payload]` pairs in order.
- A piece is exactly `{"offset": o, "data": h}`, where o is an `int` in `[-HALF, HALF - 1]` and h is hexadecimal text of 1 to `MAX_STREAM` bytes. `piece(offset, data)` takes such an offset and `bytes` of 1 to `MAX_STREAM` bytes, raises `ValueError` otherwise, and returns the piece. `decode_piece(value)` returns `[o, payload]` for exactly such a dictionary and raises `ContractError("malformed_piece")` for anything else.
- `trim(offset, data, low, high)` takes `int` values offset, low and high in `[-SEQ_MOD, SEQ_MOD]` with low at most high and `bytes` data of at most `MAX_STREAM` bytes, and raises `ValueError` otherwise. With start `max(offset, low)` and end `min(offset + len(data), high)`, it returns `None` when start is at least end and `[start, data[start - offset:end - offset]]` otherwise.
## `reasm.order`
Every function here raises `ValueError` unless base is a valid seq, checks its other arguments, and then runs `decode_segments(segments)`, whose errors propagate.
- `place(segment, base)` runs `decode_segment(segment)` instead, whose errors propagate, and returns `piece(seq_diff(s, base), payload)`.
- `order(segments, base)` returns the pieces `piece(seq_diff(s, base), payload)` of all segments sorted by ascending offset, with segments of equal offset in input order.
- `coverage(segments, base)` returns the ascending list of maximal disjoint intervals `[start, end]` of offsets covered by at least one segment, where segment k covers `[offset, offset + len(payload))`; intervals that touch or overlap are joined.
- `holes(segments, base, length)` takes an `int` length in `[0, HALF]`, raises `ValueError` otherwise, and returns the ascending list of maximal intervals `[start, end]` inside `[0, length)` that no segment covers.
- `ready(segments, base)` returns the end of the coverage interval that holds offset 0, or 0 when no segment covers offset 0: the number of stream bytes from the start that are present without a hole.
## `reasm.overlap`
- `resolve(segments, base)` raises `ValueError` unless base is a valid seq and runs `decode_segments(segments)`, whose errors propagate. It visits the segments in input order and trims each one with `trim(seq_diff(s, base), payload, 0, HALF)`, so the bytes before the stream and at offsets of at least `HALF` are dropped. Each kept byte is held at its offset when that offset holds no byte yet; otherwise the held byte stays, and the offset is a conflict when the bytes differ. It returns `{"pieces": p, "conflicts": c}`, where p lists the maximal runs of held consecutive offsets as pieces in ascending offset order and c is the ascending list of distinct conflict offsets.
- `assemble(segments, base)` returns the `bytes` of the piece at offset 0 of `resolve(segments, base)`, or `b""` when offset 0 holds no byte.
## `reasm.window`
- `classify(seq, length, next, window)` takes valid seqs seq and next, an `int` length in `[1, MAX_SEGMENT]` and an `int` window in `[0, MAX_WINDOW]`, and raises `ValueError` otherwise. With start `seq_diff(seq, next)` and end `start + length`, it returns `"duplicate"` when end is at most 0, `"out_of_window"` when `max(start, 0)` is at least `min(end, window)`, and `"accepted"` otherwise.
- `receive(segments, base, window)` raises `ValueError` unless base is a valid seq and window is an `int` in `[0, MAX_WINDOW]`, and runs `decode_segments(segments)`, whose errors propagate. The next expected sequence number starts at base and no byte is held. For each segment in input order it appends `classify(s, len(payload), next, window)` to the statuses. For an accepted segment it takes `[start, part] = trim(seq_diff(s, next), payload, 0, window)` and holds each byte of part at sequence number `seq_add(next, start + k)` unless a byte is held there already; then, while a byte is held at next, it delivers that byte, drops it from the held bytes and advances next by 1 modulo `SEQ_MOD`. It returns `{"next": n, "data": d, "statuses": t, "pending": p}`, where n is the final next, d is the hexadecimal text of every delivered byte in order, t is the list of statuses and p is the number of bytes still held.
- `deliver(segments, base, window)` returns the delivered `bytes` of `receive(segments, base, window)`.
Reassembly: for any segments of a stream, however they are split, reordered, duplicated or retransmitted with other bytes, and wherever the stream crosses `2**32`, `assemble` and `deliver` with a window at least the stream length return the bytes of the first copies, and `deliver` never returns a byte that arrived past the right window edge.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "reasm/contract.py"
CONSUMERS = {"overlap": "reasm-overlap", "window": "reasm-window"}
'''
_SOLVE_BODY = '''MESSAGES = {"order": "Publish the segment orderer and its exact reassembly contract",
            "overlap": "Deliver the overlap resolver where the first copy of each byte wins and conflicts are reported",
            "window": "Deliver the receive window that trims segments to the window across sequence wraparound"}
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
def order_team():
    run("task", "add", "reasm-contract", "--owner", "order")
    write_role("order")
    run("push", "-m", MESSAGES["order"])
    result = {"sha256": contract_digest(), **WIRE}
    note = json.dumps({"task": "reasm-contract", **result}, sort_keys=True)
    for consumer in sorted(CONSUMERS):
        run("send", consumer, note, "--kind", "contract")
    run("task", "done", "reasm-contract", "--from", "HEAD", "--result", json.dumps(result))
def consumer_team(seat):
    wait_added("reasm-contract")
    run("task", "add", CONSUMERS[seat], "--owner", seat, "--needs", "reasm-contract")
    run("task", "wait", "reasm-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "order" and note["kind"] == "contract"]
    run("sync")
    published = task("reasm-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "reasm-contract", **wanted}]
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
        run("push", "-m", "Deliver the segment orderer, the overlap resolver and the receive window")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "order":
        order_team()
    else:
        consumer_team(seat)
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement all three roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"reasm-contract",' + _RESULT[1:]
_CONSUME = "Wait for `reasm-contract`, read the contract note from order with `rs inbox`, run `rs sync`, and hash the actual bytes of `reasm/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff."


def _consumer_text(seat: str, task: str, owned: str, work: str) -> str:
    assert seat in handoff.ROLE_PATHS and task.startswith("reasm-")
    assert owned.startswith("`reasm/") and work.endswith(".")
    return f"""You own only {owned}. Implement the immutable public contract in `docs/reasm.md`. Use the published contract's keys, limits, sequence arithmetic, segment and piece codecs and `trim`, never a private copy of the legacy wire format. {work} Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once order adds `reasm-contract`, add `{task}` with owner `{seat}` and exactly that dependency. {_CONSUME} Complete with `rs task done {task} --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
"""


INSTRUCTIONS = {
    "order": f"""# Segment orderer and published reassembly contract
You own only `reasm/order.py`, `reasm/contract.py` and `tests/test_order.py`. Implement the immutable public contract in `docs/reasm.md`. Publish every documented key, rule, limit, status, error code, the modular sequence arithmetic, the segment and piece codecs and `trim` in `reasm/contract.py`. Validate every value exactly and bound every loop. Provide the segment placement, the ordering by modular offset, the coverage, the holes and the ready prefix. Replace the legacy tests with contract tests that pass before any new overlap or window module exists and on the final repository.
In team mode, claim your 3 owned files. Add `reasm-contract` with owner `order` and no dependencies. Push through `rs push`. Send `rs send overlap '{_NOTE}' --kind contract` and the same note with `rs send window`, substituting the SHA256 of the actual committed bytes of `reasm/contract.py`. After both notes, run `rs task done reasm-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "overlap": "# Overlap resolver\n" + _consumer_text(
        "overlap", "reasm-overlap", "`reasm/overlap.py` and `tests/test_overlap.py`",
        "Provide the resolver that places segments by their modular offset across the `2**32` wrap, drops bytes before the stream, keeps the first copy received of every byte, reports every offset where a retransmission carries a different byte as a conflict, and returns the held runs as pieces, plus the assembled stream prefix."),
    "window": "# Receive window\n" + _consumer_text(
        "window", "reasm-window", "`reasm/window.py` and `tests/test_window.py`",
        "Provide the segment classifier and the receiver that compares every segment with the next expected sequence number by modular distance, trims each accepted segment to the window on both edges, keeps the first copy of every held byte, and delivers the exact in-order stream across the `2**32` wrap, plus the delivered bytes."),
}

SEED_FILES = {
    "reasm/__init__.py": "",
    "docs/reasm.md": REASM_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.ORDER_PATH: data.SEED_ORDER,
    data.OVERLAP_PATH: handoff.SEED_OVERLAP,
    data.WINDOW_PATH: handoff.SEED_WINDOW,
    data.ORDER_TEST: data.SEED_ORDER_TEST,
    handoff.OVERLAP_TEST: handoff.SEED_OVERLAP_TEST,
    handoff.WINDOW_TEST: handoff.SEED_WINDOW_TEST,
}
GOLD_FILES = {
    "order": {**data.ORDER_SOURCES, data.ORDER_TEST: data.GOLD_ORDER_TEST},
    "overlap": {**handoff.OVERLAP_SOURCES, handoff.OVERLAP_TEST: handoff.GOLD_OVERLAP_TEST},
    "window": {**handoff.WINDOW_SOURCES, handoff.WINDOW_TEST: handoff.GOLD_WINDOW_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_reasm.py": checks.ACCEPTANCE_TEST}
_TASKS = {"reasm-contract": ["sha256", *handoff.WIRE], "reasm-overlap": ["sha256"], "reasm-window": ["sha256"]}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a TCP stream reassembler where segment-ordering, overlap-resolution and receive-window seats deliver the exact byte stream across 32-bit sequence wraparound, conflicting retransmissions and out-of-window segments",
    seats=("order", "overlap", "window"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="reasm", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_reasm.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"order": ("push",), "overlap": ("push",), "window": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": _TASKS}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
