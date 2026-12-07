from __future__ import annotations

import json

from . import spec
from . import suite_flac_checks as checks
from . import suite_flac_data as data
from . import suite_flac_handoff as handoff

FLAC_SPEC = r"""# FLAC lossless audio
The package `flac` is at the repository root. `flac.contract` is the immutable published wire contract: limits, error codes, signal, block, coded residual and frame codecs, residual folding, two's complement, bit writer and reader, CRCs and the PCM digest. `flac.framing` is the framing seat's block split and stream packing, `flac.rice` is the rice seat's partitioned Rice residual coder, and `flac.predict` is the predict seat's fixed linear predictor. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Seats exchange signals, blocks, coded residuals and frames only as the values of the contract and never touch the internals of another module.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached and never share structure with an argument.
Partitions: the coded residual of a block of count samples with predictor order o and partition order p has `2**p` partitions. The first partition holds `(count >> p) - o` residuals and every other partition holds `count >> p` residuals, because the o warm-up samples have no residual. Shortening any other partition moves the partition boundaries and decodes the samples near a boundary with the Rice parameter of the wrong partition.
Resets: every block starts a new prediction. Its first `order` samples are stored verbatim as warm-up samples and its residuals predict only from samples of the same block, so every block decodes alone into its exact signed PCM samples. Predicting the start of a block from the end of the previous block, or storing warm-up samples only in the first block, gives a stream where a block cannot be decoded without its predecessor.
Example: `fold(3)` is 6, `fold(-3)` is 5, `unfold(5)` is -3, `to_twos(-1, 4)` is 15 and `from_twos(8, 4)` is -8. With `writer = BitWriter()`, after `writer.write(5, 3)` and `writer.unary(2)`, `writer.bits()` is 6 and `writer.getvalue()` is `b"\xa4"`. `fixed_residual([1, 4, 9, 16, 25], 2)` is `[2, 2, 2]`, `fixed_restore([1, 4], [2, 2, 2], 2)` is `[1, 4, 9, 16, 25]` and `best_order([1, 4, 9, 16, 25])` is 3, because the costs of orders 0 to 4 at position 4 are 25, 9, 2, 0 and 0. `analyze([3 * n for n in range(20)], 16, 16)` returns `[encode_block(0, 16, 2, [0, 3], [0] * 14, 16), encode_block(16, 4, 2, [48, 51], [0, 0], 16)]`: the second block starts again from its own warm-up samples. `partition_sizes(16, 2, 2)` is `[2, 4, 4, 4]`. `encode_residual([3, -2], 2, 0, 0)` is `{"count": 2, "order": 0, "partition_order": 0, "params": [2], "data": "6e"}`. `encode_residual([40, -40, 1, 0, -1, 0], 8, 2, 1)` is `{"count": 8, "order": 2, "partition_order": 1, "params": [5, 0], "data": "302f36"}`: the first partition holds the 2 large residuals and the second the 4 small ones, and `decode_residual` of it returns `[40, -40, 1, 0, -1, 0]`. `best_partition_order([40, -40, 1, 0, -1, 0], 8, 2)` is 1, because the costs of partition orders 0, 1 and 2 are 43, 31 and 39. `split(40, 16)` is `[[0, 16], [16, 16], [32, 8]]`. For the 2 blocks of the ramp above, each joined by `join_frame` with the residual coded by `encode_residual` at its `best_partition_order`, `pack_stream(16, 16, frames)` returns 60 bytes and `unpack_stream` of them returns `{"bps": 16, "block": 16, "total": 20, "frames": frames}`.
## `flac.contract`
Wire fields: `FIRST_FIELD = "first"`, `COUNT_FIELD = "count"`, `ORDER_FIELD = "order"`, `WARMUP_FIELD = "warmup"`, `RESIDUAL_FIELD = "residual"`, `PARTITION_FIELD = "partition_order"`, `PARAMS_FIELD = "params"`, `DATA_FIELD = "data"`, `INDEX_FIELD = "index"`, `BPS_FIELD = "bps"`, `BLOCK_FIELD = "block"`, `TOTAL_FIELD = "total"` and `FRAMES_FIELD = "frames"`. `PROTOCOL = "flac_fixed_rice_v1"`, `PARTITION_RULE = "first_partition_minus_order"` and `RESET_RULE = "warmup_every_block"`.
Limits: `MIN_BPS = 4`, `MAX_BPS = 24`, `MIN_BLOCK = 16`, `MAX_BLOCK = 4096`, `MAX_SAMPLES = 2**16`, `MAX_FRAMES = 4096`, `MAX_ORDER = 4`, `MAX_PARTITION_ORDER = 8`, `MAX_PARAM = 14`, `MAX_QUOTIENT = 1024` and `MAX_CODED_BYTES = 2**20`. `MAGIC = b"fLaC"` and `SYNC = 0xFFF8`.
`COEFFS = ((), (1,), (2, -1), (3, -3, 1), (4, -6, 4, -1))` holds the fixed predictor coefficients of each order, and `ERRORS = ("malformed_signal", "malformed_block", "malformed_coded", "malformed_frame", "malformed_stream", "sync_lost", "crc_mismatch", "truncated", "out_of_range", "capacity")`, in this order.
`ContractError(code)` has the attribute `code`.
- `valid_bps(value)` is True only for an `int` in `[MIN_BPS, MAX_BPS]`. `sample_range(bps)` takes a valid bps, raises `ValueError` otherwise and returns `[-2**(bps - 1), 2**(bps - 1) - 1]`. `residual_limit(bps)` takes a valid bps, raises `ValueError` otherwise and returns `2**(bps + 3)`.
- `decode_signal(samples, bps)` returns a copy of samples and raises `ContractError("malformed_signal")` unless bps is valid and samples is a `list` of 1 to `MAX_SAMPLES` `int` values inside `sample_range(bps)`.
- `fold(value)` takes an `int` and returns `2 * value` when value is at least 0 and `-2 * value - 1` otherwise. `unfold(value)` takes an `int` at least 0 and returns the value that fold maps to it. `to_twos(value, width)` takes an `int` width in `[1, 32]` and an `int` value in `[-2**(width - 1), 2**(width - 1) - 1]` and returns `value % 2**width`; `from_twos(value, width)` takes an `int` width in `[1, 32]` and an `int` value in `[0, 2**width - 1]` and inverts it. Each raises `ValueError` for anything else.
- `crc8(data)` and `crc16(data)` take `bytes` and raise `ValueError` otherwise. They are the most significant bit first CRCs with initial value 0, no reflection and no final xor, with the polynomial `0x07` over 8 bits and `0x8005` over 16 bits: `crc8(b"123456789")` is `0xF4` and `crc16(b"123456789")` is `0xFEE8`.
- `BitWriter()` writes bits most significant first. `write(value, width)` takes an `int` width in `[0, 32]` and an `int` value in `[0, 2**width - 1]` and writes value in width bits. `unary(count)` takes an `int` count in `[0, MAX_QUOTIENT]` and writes count zero bits followed by one 1 bit. `pad()` writes zero bits up to the next byte boundary. `bits()` returns the number of written bits and `getvalue()` returns the written bits as `bytes`, with zero bits filling the last byte. Each method raises `ValueError` for invalid arguments and then writes nothing.
- `BitReader(data)` takes `bytes`, raises `ValueError` otherwise, and reads them most significant bit first from position 0. `read(width)` takes an `int` width in `[0, 32]`, raises `ValueError` otherwise, and returns the next width bits as an unsigned `int`. `unary()` reads zero bits up to and including the next 1 bit and returns the number of zero bits. `align()` skips the bits up to the next byte boundary and returns them as an unsigned `int`, which is 0 at a boundary. `position()` returns the number of consumed bits and `remaining()` the number of unread bits. A read past the end raises `ContractError("truncated")`. `unary()` raises `ContractError("capacity")` when it reads zero bit number `MAX_QUOTIENT + 1`, and `ContractError("truncated")` when the data ends before that and before a 1 bit. A failing read consumes nothing.
- A block is exactly `{"first": f, "count": n, "order": o, "warmup": [w, ...], "residual": [r, ...]}` for bits per sample bps, where f is an `int` in `[0, MAX_SAMPLES - 1]`, n an `int` in `[1, MAX_BLOCK]` with f + n at most `MAX_SAMPLES`, o an `int` in `[0, min(MAX_ORDER, n)]`, warmup a `list` of exactly o `int` values inside `sample_range(bps)` and residual a `list` of exactly n - o `int` values whose absolute value is at most `residual_limit(bps)`. `decode_block(value, bps)` returns a detached copy and raises `ContractError("malformed_block")` for anything else, including an invalid bps. `encode_block(first, count, order, warmup, residual, bps)` takes warmup and residual as a `list` or `tuple`, returns the block with lists and raises `ValueError` when `decode_block` would reject it.
- A coded residual is exactly `{"count": n, "order": o, "partition_order": p, "params": [k, ...], "data": d}`, where n is an `int` in `[1, MAX_BLOCK]`, o an `int` in `[0, min(MAX_ORDER, n)]`, p an `int` in `[0, MAX_PARTITION_ORDER]` with n divisible by `2**p` and `n >> p` at least o, params a `list` of exactly `2**p` `int` values in `[0, MAX_PARAM]`, and d a `str` of lowercase hexadecimal digits of even length at most `2 * MAX_CODED_BYTES`. `decode_coded(value)` returns a detached copy and raises `ContractError("malformed_coded")` for anything else. `encode_coded(count, order, partition_order, params, data)` takes params as a `list` or `tuple` and data as `bytes`, returns the coded residual with `data.hex()` and raises `ValueError` when `decode_coded` would reject it.
- A frame is exactly `{"index": i, "first": f, "count": n, "order": o, "warmup": [w, ...], "partition_order": p, "params": [k, ...], "data": d}` for bits per sample bps, where i is an `int` in `[0, MAX_FRAMES - 1]`, f, n, o and warmup follow the block rules for bps, and n, o, p, params and d follow the coded residual rules. `decode_frame(value, bps)` returns a detached copy and raises `ContractError("malformed_frame")` for anything else, including an invalid bps. `join_frame(index, block, coded, bps)` runs `decode_block(block, bps)` and then `decode_coded(coded)`, whose errors propagate, raises `ContractError("malformed_frame")` when index is not an `int` in `[0, MAX_FRAMES - 1]` or the count or order of block and coded differ, and otherwise returns the frame with the first and warmup of block and the partition order, params and data of coded. `split_frame(frame, bps)` runs `decode_frame(frame, bps)`, whose errors propagate, and returns `[first, warmup, coded]` with the coded residual of the frame.
- `canonical(value)` returns `json.dumps(value, sort_keys=True, separators=(",", ":"))`. `pcm_digest(samples, bps)` runs `decode_signal(samples, bps)`, whose errors propagate, and returns the SHA256 hex digest of the UTF-8 bytes of `canonical({"bps": bps, "samples": samples})`.
## `flac.framing`
- `split(total, block)` takes an `int` total in `[1, MAX_SAMPLES]` and an `int` block in `[MIN_BLOCK, MAX_BLOCK]`, raises `ValueError` otherwise, and returns the `[first, count]` pairs that cover `[0, total)` in order, each with count block except the last one, which holds the rest.
- `pack_stream(bps, block, frames)` raises `ValueError` unless bps is valid and block is an `int` in `[MIN_BLOCK, MAX_BLOCK]`. It raises `ContractError("malformed_stream")` unless frames is a `list` of 1 to `MAX_FRAMES` items, runs `decode_frame(frame, bps)` on each frame in order, whose errors propagate, and raises `ContractError("malformed_stream")` unless frame i has index i and the `[first, count]` pairs of the frames equal `split(total, block)` for total the sum of their counts. It returns `bytes`: `MAGIC`, then bps in 1 byte, block in 2 bytes, total in 4 bytes and the number of frames in 2 bytes, all big-endian, and then every frame. A frame is written with a `BitWriter`: `SYNC` in 16 bits, index in 16 bits, first in 32 bits, count - 1 in 12 bits, order in 3 bits, partition order in 4 bits and 5 zero bits, then `crc8` of those 11 bytes in 8 bits, then each warm-up sample as `to_twos(w, bps)` in bps bits, each param in 4 bits, `pad()`, the number of data bytes in 24 bits, the data bytes, and last `crc16` of all previous bytes of the frame in 16 bits.
- `unpack_stream(data)` takes `bytes`, raises `ValueError` otherwise, and inverts `pack_stream`: it returns `{"bps": b, "block": n, "total": t, "frames": [frame, ...]}`. It reads the stream in order and raises the error of the first failing step. A stream shorter than 13 bytes raises `ContractError("truncated")`, other first 4 bytes than `MAGIC` raise `ContractError("sync_lost")`, and an invalid bps, a block outside `[MIN_BLOCK, MAX_BLOCK]`, a total outside `[1, MAX_SAMPLES]` or a number of frames other than `len(split(total, block))` raise `ContractError("malformed_stream")`. For frame i: a sync other than `SYNC` raises `ContractError("sync_lost")`; a stored `crc8` other than that of the 11 header bytes raises `ContractError("crc_mismatch")`; nonzero header padding raises `ContractError("malformed_frame")`; an index, first or count other than i and pair i of the split raises `ContractError("malformed_stream")`; an order above `min(MAX_ORDER, count)`, or a partition order above `MAX_PARTITION_ORDER`, that does not divide count or with `count >> p` below the order, raises `ContractError("malformed_frame")`; after the warm-up samples and params, a param above `MAX_PARAM` or nonzero padding raises `ContractError("malformed_frame")`; a data length above `MAX_CODED_BYTES` raises `ContractError("malformed_frame")`; and a stored `crc16` other than that of the previous frame bytes raises `ContractError("crc_mismatch")`. Every read past the end raises `ContractError("truncated")`, and bytes after the last frame raise `ContractError("malformed_stream")`.
## `flac.rice`
- `partition_sizes(count, order, partition_order)` raises `ValueError` unless count is an `int` in `[1, MAX_BLOCK]`, order an `int` in `[0, min(MAX_ORDER, count)]` and partition order an `int` p in `[0, MAX_PARTITION_ORDER]` with count divisible by `2**p` and `count >> p` at least order. It returns the `2**p` partition sizes of the partition rule.
- `rice_cost(values, param)` takes a `list` or `tuple` of `int` values and an `int` param in `[0, MAX_PARAM]`, raises `ValueError` otherwise, and returns the sum of `(fold(v) >> param) + 1 + param` over the values. `best_param(values)` validates values in the same way and returns the param in `[0, MAX_PARAM]` with the smallest `rice_cost`, the smallest such param on a tie, so it is 0 for no values.
- `best_partition_order(residual, count, order)` raises `ValueError` unless `partition_sizes(count, order, 0)` accepts count and order and residual is a `list` or `tuple` of exactly count - order `int` values. Over every partition order p in `[0, MAX_PARTITION_ORDER]` that `partition_sizes` accepts, the cost is the sum over the partitions of `4 + rice_cost(part, best_param(part))`, and it returns the p with the smallest cost, the smallest such p on a tie.
- `encode_residual(residual, count, order, partition_order)` raises `ValueError` unless `partition_sizes(count, order, partition_order)` accepts the counts and residual is a `list` or `tuple` of exactly count - order `int` values. It splits the residual in order into the partitions, chooses k as `best_param` of each partition, writes each value as `unary(fold(r) >> k)` and then `write(fold(r) % 2**k, k)`, and returns `encode_coded(count, order, partition_order, params, data)` with the written bytes. It raises `ContractError("capacity")` when a quotient is above `MAX_QUOTIENT` or the data is longer than `MAX_CODED_BYTES`.
- `decode_residual(coded)` runs `decode_coded(coded)`, whose errors propagate, and reads the data partition by partition with the sizes of `partition_sizes` and the params of coded: each value is `unfold((unary() << k) | read(k))`, and the reader errors propagate. After the last value, `align()` must return 0 and no bits may remain, otherwise it raises `ContractError("malformed_coded")`. It returns the list of the count - order signed residuals.
## `flac.predict`
- `fixed_residual(samples, order)` takes an `int` order in `[0, MAX_ORDER]` and a `list` or `tuple` of at least order `int` samples, raises `ValueError` otherwise, and returns the list of `samples[n] - sum(c * samples[n - 1 - j] for j, c in enumerate(COEFFS[order]))` for n from order to the last sample.
- `fixed_restore(warmup, residual, order)` takes an `int` order in `[0, MAX_ORDER]`, a `list` or `tuple` of exactly order `int` warm-up samples and a `list` or `tuple` of `int` residuals, raises `ValueError` otherwise, and returns the warm-up samples followed by one restored sample per residual, each the residual plus the prediction from the previous samples, so it inverts `fixed_residual`.
- `best_order(samples)` takes a `list` or `tuple` of at least 1 `int` sample, raises `ValueError` otherwise, and with m equal to `min(MAX_ORDER, len(samples) - 1)` returns the order in `[0, m]` whose residuals at the positions from m to the last sample have the smallest sum of absolute values, the smallest such order on a tie.
- `analyze(samples, bps, block)` raises `ValueError` unless block is an `int` in `[MIN_BLOCK, MAX_BLOCK]` and then runs `decode_signal(samples, bps)`, whose errors propagate. For each `[first, count]` pair that covers the samples in order with count block except the last one, which holds the rest, with s the samples of that block and o equal to `best_order(s)`, it returns `encode_block(first, count, o, s[:o], fixed_residual(s, o), bps)`, so every block resets the predictor.
- `restore(blocks, bps)` raises `ValueError` unless bps is valid and `ContractError("malformed_block")` unless blocks is a `list` of 1 to `MAX_FRAMES` items. It runs `decode_block(block, bps)` on each block in order, whose errors propagate, and raises `ContractError("malformed_block")` unless the first of every later block equals the first plus the count of the block before it. It restores each block alone with `fixed_restore` of its warm-up samples, residuals and order, raises `ContractError("out_of_range")` when a restored sample is outside `sample_range(bps)`, and returns the restored samples of all blocks in order.
Round trip: for every valid signal, bps and block, restoring the blocks of `analyze` returns the exact signed samples, a stream of their frames packed with `pack_stream` and unpacked again restores the same samples with the same `pcm_digest`, and every frame of the stream restores alone into the samples of its block.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "flac/contract.py"
CONSUMERS = {"predict": "flac-predict", "rice": "flac-rice"}
'''
_SOLVE_BODY = '''MESSAGES = {"framing": "Publish the stream framing and its exact FLAC contract",
            "rice": "Deliver the partitioned Rice residual coder with a first partition shortened by the order",
            "predict": "Deliver the fixed predictor that resets with warm-up samples in every block"}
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
def framing_team():
    run("task", "add", "flac-contract", "--owner", "framing")
    write_role("framing")
    run("push", "-m", MESSAGES["framing"])
    result = {"sha256": contract_digest(), **WIRE}
    note = json.dumps({"task": "flac-contract", **result}, sort_keys=True)
    for consumer in sorted(CONSUMERS):
        run("send", consumer, note, "--kind", "contract")
    run("task", "done", "flac-contract", "--from", "HEAD", "--result", json.dumps(result))
def consumer_team(seat):
    wait_added("flac-contract")
    run("task", "add", CONSUMERS[seat], "--owner", seat, "--needs", "flac-contract")
    run("task", "wait", "flac-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "framing" and note["kind"] == "contract"]
    run("sync")
    published = task("flac-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "flac-contract", **wanted}]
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
        run("push", "-m", "Deliver the stream framing, the Rice residual coder and the fixed predictor")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "framing":
        framing_team()
    else:
        consumer_team(seat)
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement all three roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"flac-contract",' + _RESULT[1:]
_CONSUME = "Wait for `flac-contract`, read the contract note from framing with `rs inbox`, run `rs sync`, and hash the actual bytes of `flac/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff."


def _consumer_text(seat: str, task: str, owned: str, work: str) -> str:
    assert seat in handoff.ROLE_PATHS and task.startswith("flac-")
    assert owned.startswith("`flac/") and work.endswith(".")
    return f"""You own only {owned}. Implement the immutable public contract in `docs/flac.md`. Use the published contract's limits, `COEFFS`, signal, block and coded residual codecs, `fold`, `unfold`, `BitWriter` and `BitReader`, never a private wire copy. {work} Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once framing adds `flac-contract`, add `{task}` with owner `{seat}` and exactly that dependency. {_CONSUME} Complete with `rs task done {task} --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
"""


INSTRUCTIONS = {
    "framing": f"""# Stream framing and published FLAC contract
You own only `flac/framing.py`, `flac/contract.py` and `tests/test_framing.py`. Implement the immutable public contract in `docs/flac.md`. Publish every documented constant, limit, error code, signal, block, coded residual and frame codec, residual folding, two's complement, bit writer and reader, CRC and digest in `flac/contract.py`. Validate every envelope exactly and bound every read. Provide the block split and the stream packing and unpacking with sync codes, header and frame CRCs, in the documented order. Replace the legacy tests with contract tests that pass before any new rice or predict module exists and on the final repository.
In team mode, claim your 3 owned files. Add `flac-contract` with owner `framing` and no dependencies. Push through `rs push`. Send `rs send rice '{_NOTE}' --kind contract` and the same note with `rs send predict`, substituting the SHA256 of the actual committed bytes of `flac/contract.py`. After both notes, run `rs task done flac-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "rice": "# Rice residual coder\n" + _consumer_text(
        "rice", "flac-rice", "`flac/rice.py` and `tests/test_rice.py`",
        "Provide the partition sizes, the Rice costs and parameter choice, the partition order choice, and the partitioned Rice residual coder whose first partition is shortened by the predictor order, so exact signed residuals survive every partition boundary."),
    "predict": "# Fixed predictor\n" + _consumer_text(
        "predict", "flac-predict", "`flac/predict.py` and `tests/test_predict.py`",
        "Provide the fixed predictor residuals and restoration, the predictor order choice, block analysis that resets the predictor with verbatim warm-up samples in every block, and the restoration of contiguous blocks, each of which decodes alone into its exact signed PCM samples."),
}

SEED_FILES = {
    "flac/__init__.py": "",
    "docs/flac.md": FLAC_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.FRAMING_PATH: data.SEED_FRAMING,
    data.RICE_PATH: handoff.SEED_RICE,
    data.PREDICT_PATH: handoff.SEED_PREDICT,
    data.FRAMING_TEST: data.SEED_FRAMING_TEST,
    handoff.RICE_TEST: handoff.SEED_RICE_TEST,
    handoff.PREDICT_TEST: handoff.SEED_PREDICT_TEST,
}
GOLD_FILES = {
    "framing": {**data.FRAMING_SOURCES, data.FRAMING_TEST: data.GOLD_FRAMING_TEST},
    "rice": {**handoff.RICE_SOURCES, handoff.RICE_TEST: handoff.GOLD_RICE_TEST},
    "predict": {**handoff.PREDICT_SOURCES, handoff.PREDICT_TEST: handoff.GOLD_PREDICT_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_flac.py": checks.ACCEPTANCE_TEST}
_TASKS = {"flac-contract": ["sha256", *handoff.WIRE], "flac-rice": ["sha256"], "flac-predict": ["sha256"]}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a FLAC lossless audio codec where framing, Rice residual and fixed-predictor seats recover exact signed PCM samples across partition boundaries and predictor resets",
    seats=("framing", "rice", "predict"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="flac", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_flac.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"framing": ("push",), "rice": ("push",), "predict": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": _TASKS}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
