from __future__ import annotations

import json

from . import spec
from . import suite_erasure_checks as checks
from . import suite_erasure_data as data
from . import suite_erasure_handoff as handoff

ERASURE_SPEC = r"""# Erasure-coded storage with generation-safe repair
The package `erasure` is at the repository root. `erasure.contract` is the immutable published wire contract and the GF(2^8) Reed-Solomon arithmetic, `erasure.encoder` is the encoder seat's generation-versioned object encoder, `erasure.placement` is the placement seat's shard placement across storage nodes, and `erasure.repair` is the repair seat's reconstruction and shard regeneration. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Placement and repair exchange shards only as the shard dictionaries of the contract and never touch the internals of another module.
An object of size bytes is coded k of n: it is padded with zero bytes to k data shards of `shard_length(size, k)` bytes each, the data shards keep indices 0 to k - 1, and for every byte column the parity shard with index x holds the value at x of the polynomial of degree below k that passes through the points (i, byte of data shard i). Any k distinct shards of one generation determine the object exactly; shards of different generations never combine.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries, lists and bytes are detached, and every returned dictionary keyed by names lists them in ascending order.
Example: `split(b"abcd", 2, 4)` returns `[b"ab", b"cd", b"en", b"gh"]` and `join({1: b"cd", 2: b"en"}, 2, 4)` returns `b"abcd"`. With `enc = Encoder(2, 4)`, `enc.put("photo", b"abcd")` returns `{"manifest": m, "shards": s}`, where m is `encode_manifest("photo", 1, 2, 4, 4, payload_digest(b"abcd"))` and s is `[encode_shard(m, i, piece) for i, piece in enumerate(split(b"abcd", 2, 4))]`. With `place = Placement(["n1", "n2", "n3", "n4", "n5"])`, `place.place(s)` stores the 4 shards on 4 distinct nodes and returns their names. When the node holding shard 0 fails before `enc.put("photo", b"wxyz")` returns generation 2 and its shards are placed, and that node is revived, `place.fetch("photo")` includes the old generation 1 shard 0 next to the 4 generation 2 shards. Then `reconstruct(place.fetch("photo"))` raises `ContractError("mixed_generation")`, while `recover(m2, place.fetch("photo"))["payload"]` is `b"wxyz"` for the generation 2 manifest m2.
## `erasure.contract`
Wire fields: `OBJECT_FIELD = "object"`, `GENERATION_FIELD = "generation"`, `INDEX_FIELD = "index"`, `K_FIELD = "k"`, `N_FIELD = "n"`, `SIZE_FIELD = "size"`, `DIGEST_FIELD = "digest"`, `CHECKSUM_FIELD = "checksum"` and `DATA_FIELD = "data"`. `PROTOCOL = "erasure_repair_v1"`, `POLYNOMIAL = 0x11D` and `GENERATOR = 2`.
Limits: `MAX_K = 16`, `MAX_N = 32`, `MAX_SIZE = 65536`, `MAX_GENERATION = 2**31`, `MAX_OBJECTS = 64`, `MAX_NODES = 64`, `MAX_SHARDS = 4096` and `MAX_CANDIDATES = 256`.
`NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")` names objects and nodes, and `DIGEST = re.compile(r"[0-9a-f]{64}")` matches digests. `ERRORS = ("malformed_manifest", "malformed_shard", "mixed_object", "mixed_generation", "duplicate_index", "insufficient_shards", "digest_mismatch", "stale_generation", "unknown_object", "unknown_node", "capacity")`, in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Manifest(object, generation, k, n, size, digest)` and `Shard(object, generation, index, k, n, size, digest, data)`, where the data of a `Shard` is `bytes`.
`EXP` is the tuple of 255 field elements with `EXP[0] = 1` and each next element the previous one times `GENERATOR`, reduced by `POLYNOMIAL`; `LOG` is the tuple of 256 ints with `LOG[EXP[i]] = i` and `LOG[0] = 0`.
- `valid_name(value)` and `valid_digest(value)` are True only for a `str` matching `NAME` or `DIGEST`. `valid_generation(value)` is True only for an `int` in `[1, MAX_GENERATION]`. `valid_geometry(k, n)` is True only for `int` values with k in `[1, MAX_K]` and n in `[k, MAX_N]`.
- `payload_digest(payload)` takes `bytes` of at most `MAX_SIZE` bytes and returns its SHA256 hex digest. `shard_length(size, k)` takes an `int` size in `[0, MAX_SIZE]` and an `int` k in `[1, MAX_K]` and returns the larger of 1 and the ceiling of size / k.
- `gf_mul(a, b)` and `gf_div(a, b)` take `int` values in `[0, 255]`. `gf_mul` returns 0 when either is 0 and `EXP[(LOG[a] + LOG[b]) % 255]` otherwise. `gf_div` raises `ValueError` when b is 0, returns 0 when a is 0 and `EXP[(LOG[a] - LOG[b]) % 255]` otherwise.
- `coefficients(xs, x)` takes xs as a `list` or `tuple` of 1 to `MAX_N` distinct `int` values in `[0, 255]` and an `int` x in `[0, 255]`. It returns the tuple of Lagrange basis values at x: entry i is the product over j other than i of `gf_div(x ^ xs[j], xs[i] ^ xs[j])`, and 1 when xs has one entry.
- `interpolate(xs, rows, x)` takes xs and x as `coefficients` does and rows as a `list` or `tuple` of `bytes` values, one per entry of xs, all of the same length of at most `MAX_SIZE`. It returns the `bytes` whose byte c is the XOR over i of `gf_mul(coefficients(xs, x)[i], rows[i][c])`.
- `split(payload, k, n)` takes `bytes` payload of at most `MAX_SIZE` bytes and a valid geometry. With L = `shard_length(len(payload), k)` it pads payload with zero bytes to k * L bytes and returns the `list` of n `bytes` values: entry i below k is bytes i * L to (i + 1) * L of the padded payload, and entry x from k is `interpolate(tuple(range(k)), data, x)` over the k data entries.
- `join(pieces, k, size)` takes an `int` k in `[1, MAX_K]`, an `int` size in `[0, MAX_SIZE]` and pieces as a `dict` of at least k entries, each mapping an `int` index in `[0, MAX_N - 1]` to `bytes` of length `shard_length(size, k)`. With xs the k smallest indices it rebuilds every data entry i below k as `interpolate(xs, rows, i)` over their rows, concatenates them in index order and returns the first size bytes.
- A manifest is exactly `{"object": o, "generation": g, "k": k, "n": n, "size": s, "digest": d}`, where o is a valid name, g a valid generation, k and n a valid geometry, s an `int` in `[0, MAX_SIZE]` and d a valid digest. `encode_manifest(object, generation, k, n, size, digest)` returns it and raises `ValueError` for invalid arguments. `decode_manifest(value)` returns the `Manifest` and raises `ContractError("malformed_manifest")` for anything else.
- A shard is exactly `{"object": o, "generation": g, "index": i, "k": k, "n": n, "size": s, "digest": d, "checksum": c, "data": h}`, where the fields shared with a manifest form a valid manifest, i is an `int` in `[0, n - 1]`, h is the lowercase hex text of exactly `shard_length(s, k)` bytes, and c is the SHA256 hex digest of those bytes. `encode_shard(manifest, index, data)` takes a manifest that `decode_manifest` accepts, an index in `[0, n - 1]` and `bytes` data of length `shard_length(size, k)`, returns the shard and raises `ValueError` for invalid arguments. `decode_shard(value)` returns the `Shard` with the data as `bytes` and raises `ContractError("malformed_shard")` for anything else, including a wrong checksum.
- `manifest_of(shard)` takes a shard that `decode_shard` accepts, raises `ContractError("malformed_shard")` otherwise and returns its manifest dictionary.
## `erasure.encoder`
`Encoder(k=4, n=6)` takes a valid geometry. It starts with no objects and 0 puts.
- `put(object, payload)` takes a valid name and `bytes` payload of at most `MAX_SIZE` bytes. It raises `ContractError("capacity")` when the object is new and `MAX_OBJECTS` objects exist, or when its generation is `MAX_GENERATION`. Otherwise the generation is the previous generation of the object + 1, or 1 for a new object; it records the manifest `encode_manifest(object, generation, k, n, len(payload), payload_digest(payload))`, adds 1 to the puts and returns `{"manifest": m, "shards": s}` with the n shards `encode_shard(m, i, piece)` of `split(payload, k, n)` in index order.
- `generation(object)` takes a valid name and returns its latest generation or 0. `manifest(object)` takes a valid name, raises `ContractError("unknown_object")` for an object without a put and returns its latest manifest. `objects()` returns the ascending object names. `snapshot()` returns `{"objects": o, "puts": p, "k": k, "n": n}`.
## `erasure.placement`
`Placement(nodes)` takes a `list` or `tuple` of 1 to `MAX_NODES` distinct valid names. Every node starts up and empty. A node holds at most one shard for each object and index, and a stored shard keeps its generation.
- `rank(object, index)` takes a valid name and an `int` index in `[0, MAX_N - 1]` and returns every node name, ordered by the SHA256 hex digest of the UTF-8 bytes of `f"{object}:{index}:{node}"`, ascending.
- `place(shards)` takes a `list` or `tuple` of 1 to `MAX_N` shards. It raises `ContractError("malformed_shard")` when `decode_shard` rejects one. Then, comparing each shard with the first, it raises `ContractError("mixed_object")` for another object, `ContractError("mixed_generation")` for another generation, k, n, size or digest, and `ContractError("duplicate_index")` for a repeated index. It raises `ContractError("stale_generation")` when the generation is below the latest placed generation of the object, and `ContractError("capacity")` when no node is up, when the object is new and `MAX_OBJECTS` objects exist, or when the stored shards would exceed `MAX_SHARDS`. Otherwise it takes the shards in the given order and puts each on the first up node of its `rank` not yet chosen in this call, or on the first up node of its rank when every up node is chosen. It replaces any shard with the same object and index on that node, sets the latest generation of the object to the larger of both, and returns the list of chosen node names in the given order. Any refusal changes nothing.
- `fail(node)` marks a node down and `revive(node)` marks it up; a down node keeps its shards. `wipe(node)` removes every shard of a node. Each takes a valid name, raises `ContractError("unknown_node")` for a node that does not exist and returns None.
- `fetch(object)` takes a valid name and raises `ContractError("unknown_object")` for an object never placed. It returns copies of every shard of the object on an up node, of any generation, ordered by node name and then index.
- `latest(object)` takes a valid name, raises `ContractError("unknown_object")` for an object never placed and returns its latest placed generation. `holdings(node)` takes a valid name, raises `ContractError("unknown_node")` for a missing node and returns the ascending list of `[object, generation, index]` for its shards. `nodes()` returns `{node: {"up": u, "shards": c}}`. `snapshot()` returns `{"nodes": n, "up": u, "objects": o, "shards": s}` with counts.
## `erasure.repair`
- `reconstruct(shards)` takes a `list` or `tuple` of at most `MAX_CANDIDATES` shards. It raises `ContractError("malformed_shard")` when `decode_shard` rejects one. Then, comparing each shard with the first in order, it raises `ContractError("mixed_object")` for another object, `ContractError("mixed_generation")` for another generation, k, n, size or digest, and `ContractError("duplicate_index")` for a repeated index. It raises `ContractError("insufficient_shards")` for fewer than k shards, joins the shards as `join` does, raises `ContractError("digest_mismatch")` when `payload_digest` of the result differs from the digest, and returns the payload.
- `recover(manifest, candidates)` raises `ContractError("malformed_manifest")` when `decode_manifest` rejects manifest and takes candidates as a `list` or `tuple` of at most `MAX_CANDIDATES` values. It keeps, in order, each candidate that `decode_shard` accepts, whose manifest fields equal the manifest and whose index is not yet kept, and counts every other candidate as skipped. It raises `ContractError("insufficient_shards")` when fewer than k are kept and `ContractError("digest_mismatch")` when the joined payload does not match the digest. It returns `{"payload": p, "used": u, "skipped": s}`, where u is the ascending list of the k smallest kept indices.
- `missing(manifest, candidates)` takes the arguments of `recover` and returns the ascending indices in `[0, n - 1]` without a kept candidate.
- `rebuild(manifest, candidates, indices)` takes the arguments of `recover` and indices as a `list` or `tuple` of 1 to n distinct `int` values in `[0, n - 1]`. It recovers the payload as `recover` does and returns the list of `encode_shard(manifest, i, split(payload, k, n)[i])` for the indices in ascending order.
Repair: every recovered payload equals the bytes of exactly one put, whatever node failures, revivals, wipes, stale copies and corrupted shards came before; shards of two generations never combine; and placement and repair read shards only through the published wire contract.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "erasure/contract.py"
CONSUMERS = {"placement": "erasure-placement", "repair": "erasure-repair"}
'''
_SOLVE_BODY = '''MESSAGES = {"encoder": "Publish the generation encoder and its exact erasure contract",
            "placement": "Deliver the rank-ordered shard placement",
            "repair": "Deliver generation-safe reconstruction and shard rebuild"}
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
def encoder_team():
    run("task", "add", "erasure-contract", "--owner", "encoder")
    write_role("encoder")
    run("push", "-m", MESSAGES["encoder"])
    result = {"sha256": contract_digest(), **WIRE}
    note = json.dumps({"task": "erasure-contract", **result}, sort_keys=True)
    for consumer in sorted(CONSUMERS):
        run("send", consumer, note, "--kind", "contract")
    run("task", "done", "erasure-contract", "--from", "HEAD", "--result", json.dumps(result))
def consumer_team(seat):
    wait_added("erasure-contract")
    run("task", "add", CONSUMERS[seat], "--owner", seat, "--needs", "erasure-contract")
    run("task", "wait", "erasure-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "encoder" and note["kind"] == "contract"]
    run("sync")
    published = task("erasure-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "erasure-contract", **wanted}]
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
        run("push", "-m", "Deliver the erasure encoder, placement and repair")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "encoder":
        encoder_team()
    else:
        consumer_team(seat)
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement all three roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"erasure-contract",' + _RESULT[1:]
_CONSUME = "Wait for `erasure-contract`, read the contract note from encoder with `rs inbox`, run `rs sync`, and hash the actual bytes of `erasure/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff."


def _consumer_text(seat: str, task: str, owned: str, work: str) -> str:
    assert seat in handoff.ROLE_PATHS and task.startswith("erasure-")
    return f"""You own only {owned}. Implement the immutable public contract in `docs/erasure.md`. Use the published contract's named tuples, manifest and shard codecs, field arithmetic, `split` and `join`, never a private wire copy. {work} Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once encoder adds `erasure-contract`, add `{task}` with owner `{seat}` and exactly that dependency. {_CONSUME} Complete with `rs task done {task} --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
"""


INSTRUCTIONS = {
    "encoder": f"""# Generation encoder and published erasure contract
You own only `erasure/encoder.py`, `erasure/contract.py` and `tests/test_encoder.py`. Implement the immutable public contract in `docs/erasure.md`. Publish every documented constant, pattern, named tuple, field table, Lagrange coefficient and interpolation rule, `split` and `join`, manifest and shard codec and error code in `erasure/contract.py`. Validate every envelope exactly. Provide the encoder with per-object generations, exact manifests and k of n Reed-Solomon shards. Replace the legacy tests with contract tests that pass before any new placement or repair exists and on the final repository.
In team mode, claim your 3 owned files. Add `erasure-contract` with owner `encoder` and no dependencies. Push through `rs push`. Send `rs send placement '{_NOTE}' --kind contract` and the same note with `rs send repair`, substituting the SHA256 of the actual committed bytes of `erasure/contract.py`. After both notes, run `rs task done erasure-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "placement": "# Rank-ordered shard placement\n" + _consumer_text(
        "placement", "erasure-placement", "`erasure/placement.py` and `tests/test_placement.py`",
        "Provide placement with rendezvous rank order, distinct nodes per call, stale generation refusal, node failure, revival and wipe, and fetches that return every live copy of any generation."),
    "repair": "# Generation-safe reconstruction and shard rebuild\n" + _consumer_text(
        "repair", "erasure-repair", "`erasure/repair.py` and `tests/test_repair.py`",
        "Provide strict reconstruction that rejects mixed objects, mixed generations and repeated indices, lenient recovery that keeps only k distinct shards of the manifest generation, missing shard detection and exact shard rebuild."),
}

SEED_FILES = {
    "erasure/__init__.py": "",
    "docs/erasure.md": ERASURE_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.ENCODER_PATH: data.SEED_ENCODER,
    data.PLACEMENT_PATH: handoff.SEED_PLACEMENT,
    data.REPAIR_PATH: handoff.SEED_REPAIR,
    data.ENCODER_TEST: data.SEED_ENCODER_TEST,
    handoff.PLACEMENT_TEST: handoff.SEED_PLACEMENT_TEST,
    handoff.REPAIR_TEST: handoff.SEED_REPAIR_TEST,
}
GOLD_FILES = {
    "encoder": {**data.ENCODER_SOURCES, data.ENCODER_TEST: data.GOLD_ENCODER_TEST},
    "placement": {**handoff.PLACEMENT_SOURCES, handoff.PLACEMENT_TEST: handoff.GOLD_PLACEMENT_TEST},
    "repair": {**handoff.REPAIR_SOURCES, handoff.REPAIR_TEST: handoff.GOLD_REPAIR_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_erasure_repair.py": checks.ACCEPTANCE_TEST}
_TASKS = {"erasure-contract": ["sha256", *handoff.WIRE], "erasure-placement": ["sha256"], "erasure-repair": ["sha256"]}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build an erasure-coded store where encoder, placement and repair seats recover exact bytes from k distinct shards of one generation and reject mixed generations",
    seats=("encoder", "placement", "repair"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="erasure", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_erasure_repair.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"encoder": ("push",), "placement": ("push",), "repair": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": _TASKS}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
