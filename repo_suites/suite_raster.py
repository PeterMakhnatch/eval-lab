from __future__ import annotations

import json

from . import spec
from . import suite_raster_checks as checks
from . import suite_raster_data as data
from . import suite_raster_handoff as handoff

RASTER_SPEC = r"""# Rectangle raster coverage
The package `raster` is at the repository root. `raster.contract` is the immutable published wire contract: rectangle, triangle, edge, setup and coverage codecs, the signed area, the top-left fill rule, the edge function, sample positions and the coverage digest. `raster.clip` is the clip seat's scissor clipping and triangulation, `raster.edges` is the edges seat's triangle setup, and `raster.fill` is the fill seat's sample coverage and audit. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Seats exchange rectangles, triangles, setups and coverage only as the dictionaries of the contract and never touch the internals of another module.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached and never share structure with an argument. A point argument is a `list` or `tuple` of 2 valid coordinates `(x, y)`; points on the wire are lists.
Geometry: coordinates are fixed-point integers with `SUBPIXEL` units per pixel, x grows to the right and y grows downward. The sample of pixel `(px, py)` is the point `(px * SUBPIXEL + HALF, py * SUBPIXEL + HALF)`. A rectangle covers exactly the samples with `x0 <= sx < x1` and `y0 <= sy < y1`. A triangle `(a, b, c)` is valid only with a positive `area2(a, b, c)`. For the directed edge from p to q with `dx = qx - px` and `dy = qy - py`, the edge function at `(x, y)` is `a * x + b * y + c` with `a = -dy`, `b = dx` and `c = dy * px - dx * py`; it is positive inside the triangle. The edge is top-left when `dy < 0`, or when `dy == 0` and `dx > 0`; its bias is 0 when it is top-left and -1 otherwise. A sample lies inside a triangle exactly when the edge function plus the bias is at least 0 for all 3 edges, so a sample on a shared edge belongs to exactly one of the 2 triangles. Inclusive or exclusive tests on every edge, and the bottom-left rule of a y-up raster, cover a shared diagonal twice, drop it, or move the rectangle boundary.
Example: `rect = encode_rect(8, 8, 56, 40)` and `scissor = encode_rect(0, 0, 40, 64)`. `clip_rect(rect, scissor)` returns `{"x0": 8, "y0": 8, "x1": 40, "y1": 40}` and `samples` of it returns `[[0, 0], [1, 0], [0, 1], [1, 1]]`. `split(rect, scissor, "main")` returns `[encode_triangle([8, 8], [40, 8], [40, 40]), encode_triangle([8, 8], [40, 40], [8, 40])]` and `split(rect, scissor, "anti")` returns `[encode_triangle([8, 8], [40, 8], [8, 40]), encode_triangle([40, 8], [40, 40], [8, 40])]`. `setup(encode_triangle([8, 8], [40, 8], [40, 40]))` returns `{"edges": [{"a": 0, "b": 32, "c": -256, "bias": 0}, {"a": -32, "b": 0, "c": 1280, "bias": -1}, {"a": 32, "b": -32, "c": 0, "bias": 0}], "bounds": [0, 0, 2, 2]}`. With `main = setup_all(split(rect, scissor, "main"))`, `rasterize(main[0])` returns `[[0, 0], [1, 0], [1, 1]]` and `rasterize(main[1])` returns `[[0, 1]]`; with `anti = setup_all(split(rect, scissor, "anti"))`, `rasterize(anti[0])` returns `[[0, 0], [1, 0], [0, 1]]` and `rasterize(anti[1])` returns `[[1, 1]]`. `coverage(main)` and `coverage(anti)` both return `{"samples": [[0, 0, 1], [1, 0, 1], [0, 1, 1], [1, 1, 1]]}`, `audit(clip_rect(rect, scissor), main)` returns `[]` and `certify` of the same arguments returns `{"exact": True, "issues": [], "hits": 4, "digest": coverage_digest(coverage(main))}`. When every bias of `main` is set to 0, the second triangle also covers both diagonal samples and `audit` returns `[[0, 0, "overlap"], [1, 1, "overlap"]]`.
## `raster.contract`
Wire fields: `X0_FIELD = "x0"`, `Y0_FIELD = "y0"`, `X1_FIELD = "x1"`, `Y1_FIELD = "y1"`, `VERTICES_FIELD = "vertices"`, `A_FIELD = "a"`, `B_FIELD = "b"`, `C_FIELD = "c"`, `BIAS_FIELD = "bias"`, `EDGES_FIELD = "edges"`, `BOUNDS_FIELD = "bounds"` and `SAMPLES_FIELD = "samples"`. `PROTOCOL = "raster_coverage_v1"` and `RULE = "top_left"`.
Limits: `SUBPIXEL = 16`, `HALF = 8`, `MAX_COORD = 1024`, `MAX_PIXELS = 64`, `MAX_SAMPLES = 4096` and `MAX_TRIANGLES = 64`.
`DIAGONALS = ("main", "anti")`, `ISSUES = ("missing", "overlap", "outside")` and `ERRORS = ("malformed_rect", "malformed_triangle", "malformed_edge", "malformed_setup", "malformed_coverage", "empty_rect", "degenerate", "winding", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`.
- `valid_coord(value)` is True only for an `int` in `[0, MAX_COORD]` and `valid_pixel(value)` only for an `int` in `[0, MAX_PIXELS]`.
- A rectangle is exactly `{"x0": x0, "y0": y0, "x1": x1, "y1": y1}` with 4 valid coordinates. `decode_rect(value)` raises `ContractError("malformed_rect")` for anything else, then `ContractError("empty_rect")` unless x0 is below x1 and y0 is below y1, and returns a detached copy. `encode_rect(x0, y0, x1, y1)` returns the rectangle and raises `ValueError` when `decode_rect` would reject it.
- `area2(a, b, c)` takes 3 points, raises `ValueError` otherwise, and returns `(bx - ax) * (cy - ay) - (by - ay) * (cx - ax)`.
- A triangle is exactly `{"vertices": [[ax, ay], [bx, by], [cx, cy]]}`: a `list` of exactly 3 vertices, each a `list` of 2 valid coordinates. `decode_triangle(value)` raises `ContractError("malformed_triangle")` for anything else, then `ContractError("degenerate")` when `area2` of the vertices is 0 and `ContractError("winding")` when it is negative, and returns a detached copy. `encode_triangle(a, b, c)` takes 3 points, returns the triangle with lists and raises `ValueError` when `decode_triangle` would reject it.
- `top_left(dx, dy)` takes 2 `int` values in `[-MAX_COORD, MAX_COORD]` that are not both 0, raises `ValueError` otherwise, and is True exactly when dy is negative, or dy is 0 and dx is positive.
- An edge is exactly `{"a": a, "b": b, "c": c, "bias": k}`, where a and b are `int` values in `[-MAX_COORD, MAX_COORD]` that are not both 0, c is an `int` in `[-MAX_COORD * MAX_COORD, MAX_COORD * MAX_COORD]` and k is the `int` 0 or -1. `decode_edge(value)` returns a detached copy and raises `ContractError("malformed_edge")` for anything else. `encode_edge(a, b, c, bias)` returns the edge and raises `ValueError` when `decode_edge` would reject it.
- `edge_value(edge, x, y)` takes an edge that `decode_edge` accepts and 2 valid coordinates, raises `ValueError` otherwise, and returns `a * x + b * y + c` without the bias.
- A setup is exactly `{"edges": [edge, edge, edge], "bounds": [px0, py0, px1, py1]}`: a `list` of exactly 3 edges that `decode_edge` accepts and a `list` of 4 valid pixels with px0 at most px1 and py0 at most py1. `decode_setup(value)` returns a detached copy and raises `ContractError("malformed_setup")` for anything else, including a malformed nested edge. `encode_setup(edges, bounds)` takes 2 `list` or `tuple` values, returns the setup with lists and raises `ValueError` when `decode_setup` would reject it.
- `sample_point(px, py)` takes 2 `int` values in `[0, MAX_PIXELS)`, raises `ValueError` otherwise, and returns `[px * SUBPIXEL + HALF, py * SUBPIXEL + HALF]`.
- `samples(rect)` runs `decode_rect(rect)`, whose errors propagate, and returns the list of `[px, py]` of every pixel whose sample lies inside the rectangle, ordered by py and then px.
- A coverage is exactly `{"samples": [[px, py, n], ...]}`: a `list` of at most `MAX_SAMPLES` entries, each a `list` of px and py, `int` values in `[0, MAX_PIXELS)`, and a count n, an `int` in `[1, MAX_TRIANGLES]`, strictly ascending by `(py, px)`. `decode_coverage(value)` returns a detached copy and raises `ContractError("malformed_coverage")` for anything else. `encode_coverage(entries)` takes a `list` or `tuple` of `list` or `tuple` entries, returns the coverage with lists and raises `ValueError` when `decode_coverage` would reject it.
- `canonical(value)` returns `json.dumps(value, sort_keys=True, separators=(",", ":"))`. `coverage_digest(coverage)` returns the SHA256 hex digest of the UTF-8 bytes of `canonical(decode_coverage(coverage))`.
## `raster.clip`
- `clip_rect(rect, scissor)` runs `decode_rect(rect)` and `decode_rect(scissor)` in this order, whose errors propagate. With x0 and y0 the larger and x1 and y1 the smaller of the 2 values, it returns `encode_rect(x0, y0, x1, y1)` when x0 is below x1 and y0 is below y1, and `None` otherwise.
- `triangulate(rect, diagonal)` raises `ValueError` unless diagonal is a `str` in `DIAGONALS`, then runs `decode_rect(rect)`, whose errors propagate. With the corners `v0 = [x0, y0]`, `v1 = [x1, y0]`, `v2 = [x1, y1]` and `v3 = [x0, y1]`, `"main"` returns `[encode_triangle(v0, v1, v2), encode_triangle(v0, v2, v3)]` and `"anti"` returns `[encode_triangle(v0, v1, v3), encode_triangle(v1, v2, v3)]`.
- `split(rect, scissor, diagonal)` raises `ValueError` unless diagonal is a `str` in `DIAGONALS`, then runs `clip_rect(rect, scissor)`, whose errors propagate. It returns `[]` when the clip is `None` and `triangulate(clip, diagonal)` otherwise.
## `raster.edges`
- `edge(p, q)` takes 2 points that differ and raises `ValueError` otherwise. With `dx = qx - px` and `dy = qy - py`, it returns `encode_edge(-dy, dx, dy * px - dx * py, 0 if top_left(dx, dy) else -1)`.
- `bounds(triangle)` runs `decode_triangle(triangle)`, whose errors propagate. With the smallest and largest vertex coordinates, it returns `[(min_x + HALF - 1) // SUBPIXEL, (min_y + HALF - 1) // SUBPIXEL, (max_x + HALF - 1) // SUBPIXEL, (max_y + HALF - 1) // SUBPIXEL]`: the half-open pixel range whose samples satisfy `min_x <= sx < max_x` and `min_y <= sy < max_y`.
- `setup(triangle)` runs `decode_triangle(triangle)`, whose errors propagate, and with the vertices a, b and c returns `encode_setup([edge(a, b), edge(b, c), edge(c, a)], bounds(triangle))`.
- `setup_all(triangles)` raises `ValueError` unless triangles is a `list` or `tuple`, then `ContractError("capacity")` when it holds more than `MAX_TRIANGLES` values, and returns the list of `setup` of each triangle in order, so the first failing triangle decides the error.
## `raster.fill`
- `inside(setup, px, py)` runs `decode_setup(setup)`, whose errors propagate, and raises `ValueError` unless px and py are `int` values in `[0, MAX_PIXELS)`. With `(sx, sy) = sample_point(px, py)`, it is True exactly when `edge_value(edge, sx, sy) + bias` is at least 0 for all 3 edges.
- `rasterize(setup)` runs `decode_setup(setup)`, whose errors propagate, and returns the list of `[px, py]` of every pixel with py in `[py0, py1)` and px in `[px0, px1)` that is `inside` the setup, ordered by py and then px.
- `coverage(setups)` raises `ValueError` unless setups is a `list` or `tuple`, then `ContractError("capacity")` when it holds more than `MAX_TRIANGLES` values. It decodes the setups in order, so the first failing setup decides the error, and returns `encode_coverage(entries)` with an entry `[px, py, n]` for every pixel that n of the setups rasterize, n at least 1, ordered by py and then px.
- `audit(rect, setups)` takes rect as `None`, the empty clip, or runs `decode_rect(rect)`, whose errors propagate, and then runs `coverage(setups)`. With E the samples of rect, none for `None`, and n the count of a pixel in the coverage, 0 when absent, it returns the list of issues `[px, py, code]` ordered by py and then px, at most 1 for each pixel: `missing` for a pixel of E with n 0, `overlap` for a pixel of E with n above 1, and `outside` for a pixel outside E with n at least 1.
- `certify(rect, setups)` returns `{"exact": e, "issues": i, "hits": h, "digest": d}`, where i is `audit(rect, setups)`, e is True exactly when i is empty, h is the sum of the counts of `coverage(setups)` and d is the `coverage_digest` of that coverage.
Coverage: for every rectangle and scissor and either diagonal, `audit(clip_rect(rect, scissor), setup_all(split(rect, scissor, diagonal)))` is empty, so every sample inside the clipped rectangle is covered exactly once and no sample outside it is covered, and the coverage of both diagonals has the same digest. A fill that ignores the bias, or a setup that uses another fill rule, is never exact for every rectangle.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "raster/contract.py"
CONSUMERS = {"edges": "raster-edges", "fill": "raster-fill"}
'''
_SOLVE_BODY = '''MESSAGES = {"clip": "Publish the scissor clip and its exact raster contract",
            "edges": "Deliver the triangle setup with the top-left fill rule",
            "fill": "Deliver the sample coverage and its exactly-once audit"}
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
def clip_team():
    run("task", "add", "raster-contract", "--owner", "clip")
    write_role("clip")
    run("push", "-m", MESSAGES["clip"])
    result = {"sha256": contract_digest(), **WIRE}
    note = json.dumps({"task": "raster-contract", **result}, sort_keys=True)
    for consumer in sorted(CONSUMERS):
        run("send", consumer, note, "--kind", "contract")
    run("task", "done", "raster-contract", "--from", "HEAD", "--result", json.dumps(result))
def consumer_team(seat):
    wait_added("raster-contract")
    run("task", "add", CONSUMERS[seat], "--owner", seat, "--needs", "raster-contract")
    run("task", "wait", "raster-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "clip" and note["kind"] == "contract"]
    run("sync")
    published = task("raster-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "raster-contract", **wanted}]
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
        run("push", "-m", "Deliver the scissor clip, triangle setup and sample coverage")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "clip":
        clip_team()
    else:
        consumer_team(seat)
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement all three roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"raster-contract",' + _RESULT[1:]
_CONSUME = "Wait for `raster-contract`, read the contract note from clip with `rs inbox`, run `rs sync`, and hash the actual bytes of `raster/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff."


def _consumer_text(seat: str, task: str, owned: str, work: str) -> str:
    assert seat in handoff.ROLE_PATHS and task.startswith("raster-")
    assert owned.startswith("`raster/") and work.endswith(".")
    return f"""You own only {owned}. Implement the immutable public contract in `docs/raster.md`. Use the published contract's rectangle, triangle, edge, setup and coverage codecs, `area2`, `top_left`, `edge_value`, `sample_point`, `samples` and `coverage_digest`, never a private wire copy. {work} Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once clip adds `raster-contract`, add `{task}` with owner `{seat}` and exactly that dependency. {_CONSUME} Complete with `rs task done {task} --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
"""


INSTRUCTIONS = {
    "clip": f"""# Scissor clip and published raster contract
You own only `raster/clip.py`, `raster/contract.py` and `tests/test_clip.py`. Implement the immutable public contract in `docs/raster.md`. Publish every documented constant, rectangle, triangle, edge, setup and coverage codec, signed area, top-left fill rule, edge function, sample position, digest and error code in `raster/contract.py`. Validate every envelope exactly. Provide the scissor clip that returns the half-open intersection or nothing, and the triangulation of a clipped rectangle into 2 positively wound triangles along either diagonal. Replace the legacy tests with contract tests that pass before any new edges or fill module exists and on the final repository.
In team mode, claim your 3 owned files. Add `raster-contract` with owner `clip` and no dependencies. Push through `rs push`. Send `rs send edges '{_NOTE}' --kind contract` and the same note with `rs send fill`, substituting the SHA256 of the actual committed bytes of `raster/contract.py`. After both notes, run `rs task done raster-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "edges": "# Triangle edge setup\n" + _consumer_text(
        "edges", "raster-edges", "`raster/edges.py` and `tests/test_edges.py`",
        "Provide the edge equations of every directed triangle edge with the top-left bias of a y-down raster, the half-open pixel bounds of each triangle and the setup of a bounded triangle list, so that a sample on an edge shared by 2 triangles belongs to exactly one of them."),
    "fill": "# Sample coverage fill\n" + _consumer_text(
        "fill", "raster-fill", "`raster/fill.py` and `tests/test_fill.py`",
        "Provide the biased inside test at pixel samples, the rasterization of each setup within its bounds, the per-pixel coverage counts of a bounded setup list, and the audit and certificate that report missing, overlapping and outside samples of a clipped rectangle in the documented order."),
}

SEED_FILES = {
    "raster/__init__.py": "",
    "docs/raster.md": RASTER_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.CLIP_PATH: data.SEED_CLIP,
    data.EDGES_PATH: handoff.SEED_EDGES,
    data.FILL_PATH: handoff.SEED_FILL,
    data.CLIP_TEST: data.SEED_CLIP_TEST,
    handoff.EDGES_TEST: handoff.SEED_EDGES_TEST,
    handoff.FILL_TEST: handoff.SEED_FILL_TEST,
}
GOLD_FILES = {
    "clip": {**data.CLIP_SOURCES, data.CLIP_TEST: data.GOLD_CLIP_TEST},
    "edges": {**handoff.EDGES_SOURCES, handoff.EDGES_TEST: handoff.GOLD_EDGES_TEST},
    "fill": {**handoff.FILL_SOURCES, handoff.FILL_TEST: handoff.GOLD_FILL_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_raster.py": checks.ACCEPTANCE_TEST}
_TASKS = {"raster-contract": ["sha256", *handoff.WIRE], "raster-edges": ["sha256"], "raster-fill": ["sha256"]}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a rectangle rasterizer where clipping, edge setup and fill seats cover every sample inside a clipped rectangle exactly once under either triangulation",
    seats=("clip", "edges", "fill"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="raster", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_raster.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"clip": ("push",), "edges": ("push",), "fill": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": _TASKS}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
