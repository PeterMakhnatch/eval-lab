from __future__ import annotations

from . import suite_raster_data as data

NAME = "raster-coverage"
WIRE = {"bias_field": "bias", "edges_field": "edges", "bounds_field": "bounds", "samples_field": "samples",
        "rule": "top_left", "protocol": "raster_coverage_v1"}
EDGES_TEST = "tests/test_edges.py"
FILL_TEST = "tests/test_fill.py"
GOLD_WIRE = data.FUTURE + '''from .contract import (HALF, MAX_PIXELS, MAX_TRIANGLES, SUBPIXEL, ContractError, coverage_digest,
                       decode_rect, decode_setup, decode_triangle, edge_value, encode_coverage, encode_edge,
                       encode_setup, sample_point, samples, top_left, valid_coord)
def _valid_coord(value):
    return valid_coord(value)
def _top_left(dx, dy):
    return top_left(dx, dy)
def _encode_edge(a, b, c, bias):
    return encode_edge(a, b, c, bias)
def _edge_value(edge, x, y):
    return edge_value(edge, x, y)
def _edge_bias(edge):
    return edge["bias"]
def _decode_triangle(value):
    return decode_triangle(value)
def _vertices(triangle):
    return triangle["vertices"]
def _encode_setup(edges, bounds):
    return encode_setup(edges, bounds)
def _decode_setup(value):
    return decode_setup(value)
def _setup_edges(setup):
    return setup["edges"]
def _setup_bounds(setup):
    return setup["bounds"]
def _sample_point(px, py):
    return sample_point(px, py)
def _decode_rect(value):
    return decode_rect(value)
def _samples(rect):
    return samples(rect)
def _encode_coverage(entries):
    return encode_coverage(entries)
def _coverage_entries(coverage):
    return coverage["samples"]
def _coverage_digest(coverage):
    return coverage_digest(coverage)
'''
SEED_WIRE = data.FUTURE + '''import hashlib, json
LEGACY = "raster_coverage_v0"
SUBPIXEL, HALF, MAX_COORD, MAX_PIXELS, MAX_TRIANGLES = 16, 8, 1024, 64, 64
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _valid_coord(value): return type(value) is int and 0 <= value <= MAX_COORD
def _pixel(value): return type(value) is int and 0 <= value <= MAX_PIXELS
def _point(value):
    return type(value) is list and len(value) == 2 and all(_valid_coord(item) for item in value)
def _top_left(dx, dy):
    if type(dx) is not int or type(dy) is not int or (dx == 0 and dy == 0): raise ValueError("delta is valid")
    return dy < 0 or (dy == 0 and dx > 0)
def _edge_ok(value):
    if type(value) is not dict or set(value) != {"dx", "dy", "k", "tie"}: return False
    return (all(type(value[field]) is int for field in ("dx", "dy", "k", "tie"))
            and not (value["dx"] == 0 and value["dy"] == 0) and value["tie"] in (0, -1))
def _encode_edge(a, b, c, bias):
    value = {"dx": b, "dy": -a, "k": c, "tie": bias}
    if not _edge_ok(value): raise ValueError("edge is valid")
    return value
def _edge_value(edge, x, y):
    return -edge["dy"] * x + edge["dx"] * y + edge["k"]
def _edge_bias(edge):
    return edge["tie"]
def _decode_triangle(value):
    if (type(value) is not dict or set(value) != {"pts"} or type(value["pts"]) is not list
            or len(value["pts"]) != 3 or not all(_point(point) for point in value["pts"])):
        raise ContractError("malformed_triangle")
    a, b, c = value["pts"]
    if (b[0] - a[0]) * (c[1] - a[1]) == (b[1] - a[1]) * (c[0] - a[0]): raise ContractError("degenerate")
    return {"pts": [list(point) for point in value["pts"]]}
def _vertices(triangle):
    return triangle["pts"]
def _setup_ok(value):
    if type(value) is not dict or set(value) != {"lines", "box"}: return False
    lines, box = value["lines"], value["box"]
    return (type(lines) is list and len(lines) == 3 and all(_edge_ok(line) for line in lines)
            and type(box) is list and len(box) == 4 and all(_pixel(item) for item in box))
def _decode_setup(value):
    if not _setup_ok(value): raise ContractError("malformed_setup")
    return {"lines": [dict(line) for line in value["lines"]], "box": list(value["box"])}
def _encode_setup(edges, bounds):
    value = {"lines": [dict(edge) for edge in edges], "box": list(bounds)}
    if not _setup_ok(value): raise ValueError("setup is valid")
    return value
def _setup_edges(setup):
    return setup["lines"]
def _setup_bounds(setup):
    return setup["box"]
def _sample_point(px, py):
    return [px * SUBPIXEL + HALF, py * SUBPIXEL + HALF]
def _decode_rect(value):
    fields = ("left", "top", "right", "bottom")
    if (type(value) is not dict or set(value) != set(fields)
            or not all(_valid_coord(value[field]) for field in fields)):
        raise ContractError("malformed_rect")
    return {field: value[field] for field in fields}
def _samples(rect):
    rect = _decode_rect(rect)
    xs = range((rect["left"] + HALF - 1) // SUBPIXEL, (rect["right"] + HALF - 1) // SUBPIXEL)
    ys = range((rect["top"] + HALF - 1) // SUBPIXEL, (rect["bottom"] + HALF - 1) // SUBPIXEL)
    return [[px, py] for py in ys for px in xs]
def _encode_coverage(entries):
    return {"cells": [list(entry) for entry in entries]}
def _coverage_entries(coverage):
    return coverage["cells"]
def _coverage_digest(coverage):
    return hashlib.sha256(json.dumps(coverage, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
'''
_EDGES_BODY = '''
def _point_arg(value):
    return type(value) in (list, tuple) and len(value) == 2 and all(_valid_coord(item) for item in value)
def edge(p, q):
    if not _point_arg(p) or not _point_arg(q) or list(p) == list(q):
        raise ValueError("edge points are valid and differ")
    dx, dy = q[0] - p[0], q[1] - p[1]
    return _encode_edge(-dy, dx, dy * p[0] - dx * p[1], _bias(dx, dy))
def bounds(triangle):
    vertices = _vertices(_decode_triangle(triangle))
    xs = [point[0] for point in vertices]
    ys = [point[1] for point in vertices]
    return [(min(xs) + HALF - 1) // SUBPIXEL, (min(ys) + HALF - 1) // SUBPIXEL,
            (max(xs) + HALF - 1) // SUBPIXEL, (max(ys) + HALF - 1) // SUBPIXEL]
def setup(triangle):
    a, b, c = _vertices(_decode_triangle(triangle))
    return _encode_setup([edge(a, b), edge(b, c), edge(c, a)], bounds(triangle))
def setup_all(triangles):
    if type(triangles) not in (list, tuple): raise ValueError("triangles are a list or tuple")
    if len(triangles) > MAX_TRIANGLES: raise ContractError("capacity")
    return [setup(triangle) for triangle in triangles]
'''
GOLD_EDGES_LOGIC = '''
def _bias(dx, dy):
    return 0 if _top_left(dx, dy) else -1
''' + _EDGES_BODY
SEED_EDGES_LOGIC = '''
def _bias(dx, dy):
    return 0 if dy > 0 or (dy == 0 and dx > 0) else -1
''' + _EDGES_BODY
_FILL_BODY = '''
def _pixel_arg(value):
    return type(value) is int and 0 <= value < MAX_PIXELS
def _inside(decoded, px, py):
    sx, sy = _sample_point(px, py)
    return all(_covers(_edge_value(edge, sx, sy), edge) for edge in _setup_edges(decoded))
def inside(setup, px, py):
    decoded = _decode_setup(setup)
    if not _pixel_arg(px) or not _pixel_arg(py): raise ValueError("pixel is in range")
    return _inside(decoded, px, py)
def _rasterize(decoded):
    px0, py0, px1, py1 = _setup_bounds(decoded)
    return [[px, py] for py in range(py0, py1) for px in range(px0, px1) if _inside(decoded, px, py)]
def rasterize(setup):
    return _rasterize(_decode_setup(setup))
def coverage(setups):
    if type(setups) not in (list, tuple): raise ValueError("setups are a list or tuple")
    if len(setups) > MAX_TRIANGLES: raise ContractError("capacity")
    decoded = [_decode_setup(setup) for setup in setups]
    counts = {}
    for item in decoded:
        for px, py in _rasterize(item):
            counts[(py, px)] = counts.get((py, px), 0) + 1
    return _encode_coverage([[px, py, counts[(py, px)]] for py, px in sorted(counts)])
def _issue(expected, count):
    if expected and count == 0: return "missing"
    if expected and count > 1: return "overlap"
    if not expected and count >= 1: return "outside"
    return None
def audit(rect, setups):
    expected = set() if rect is None else {(py, px) for px, py in _samples(rect)}
    counts = {(py, px): count for px, py, count in _coverage_entries(coverage(setups))}
    issues = []
    for py, px in sorted(expected | set(counts)):
        code = _issue((py, px) in expected, counts.get((py, px), 0))
        if code is not None: issues.append([px, py, code])
    return issues
def certify(rect, setups):
    issues = audit(rect, setups)
    covered = coverage(setups)
    hits = sum(entry[2] for entry in _coverage_entries(covered))
    return {"exact": not issues, "issues": issues, "hits": hits, "digest": _coverage_digest(covered)}
'''
GOLD_FILL_LOGIC = '''
def _covers(value, edge):
    return value + _edge_bias(edge) >= 0
''' + _FILL_BODY
SEED_FILL_LOGIC = '''
def _covers(value, edge):
    return value >= 0
''' + _FILL_BODY
SEED_EDGES = SEED_WIRE + SEED_EDGES_LOGIC
SEED_FILL = SEED_WIRE + SEED_FILL_LOGIC
EDGES_SOURCES = {data.EDGES_PATH: GOLD_WIRE + GOLD_EDGES_LOGIC}
FILL_SOURCES = {data.FILL_PATH: GOLD_WIRE + GOLD_FILL_LOGIC}
PRIVATE_EDGES = {data.EDGES_PATH: SEED_WIRE + GOLD_EDGES_LOGIC}
PRIVATE_FILL = {data.FILL_PATH: SEED_WIRE + GOLD_FILL_LOGIC}
ROLE_PATHS = {"clip": (data.CLIP_PATH, data.CONTRACT_PATH, data.CLIP_TEST),
              "edges": (data.EDGES_PATH, EDGES_TEST), "fill": (data.FILL_PATH, FILL_TEST)}
UNITS = {"clip": "test_clip.py", "edges": "test_edges.py", "fill": "test_fill.py"}
_SPEC_SETUP = '''{"edges": [{"a": 0, "b": 32, "c": -256, "bias": 0}, {"a": -32, "b": 0, "c": 1280, "bias": -1},
              {"a": 32, "b": -32, "c": 0, "bias": 0}], "bounds": [0, 0, 2, 2]}'''
_SETUPS = '''def setup_of(a, b, c):
    edges = []
    for p, q in ((a, b), (b, c), (c, a)):
        dx, dy = q[0] - p[0], q[1] - p[1]
        edges.append(encode_edge(-dy, dx, dy * p[0] - dx * p[1], 0 if top_left(dx, dy) else -1))
    xs, ys = [a[0], b[0], c[0]], [a[1], b[1], c[1]]
    return encode_setup(edges, [(min(xs) + 7) // 16, (min(ys) + 7) // 16, (max(xs) + 7) // 16, (max(ys) + 7) // 16])
MAIN = [setup_of([8, 8], [40, 8], [40, 40]), setup_of([8, 8], [40, 40], [8, 40])]
ANTI = [setup_of([8, 8], [40, 8], [8, 40]), setup_of([40, 8], [40, 40], [8, 40])]
FULL = {"samples": [[0, 0, 1], [1, 0, 1], [0, 1, 1], [1, 1, 1]]}
'''
EDGES_PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from raster.contract import encode_triangle
    from raster.edges import edge, setup, setup_all
    triangle = encode_triangle([8, 8], [40, 8], [40, 40])
    assert setup(triangle) == ''' + _SPEC_SETUP + '''
    anti = setup_all([encode_triangle([8, 8], [40, 8], [8, 40]), encode_triangle([40, 8], [40, 40], [8, 40])])
    assert [anti[0]["edges"][1]["bias"], anti[1]["edges"][2]["bias"]] == [-1, 0]
    assert edge([8, 40], [8, 8]) == {"a": 32, "b": 0, "c": -256, "bias": 0}
    print(1)
except Exception:
    print(0)
'''
FILL_PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from raster.contract import coverage_digest, encode_edge, encode_rect, encode_setup, top_left
    from raster.fill import audit, certify, coverage, rasterize
''' + "".join("    " + line + "\n" for line in _SETUPS.splitlines()) + '''    rect = encode_rect(8, 8, 40, 40)
    assert [rasterize(item) for item in MAIN] == [[[0, 0], [1, 0], [1, 1]], [[0, 1]]]
    assert [rasterize(item) for item in ANTI] == [[[0, 0], [1, 0], [0, 1]], [[1, 1]]]
    assert coverage(MAIN) == FULL and coverage(ANTI) == FULL
    assert certify(rect, MAIN) == {"exact": True, "issues": [], "hits": 4, "digest": coverage_digest(FULL)}
    flat = [{**item, "edges": [{**part, "bias": 0} for part in item["edges"]]} for item in MAIN]
    assert audit(rect, flat) == [[0, 0, "overlap"], [1, 1, "overlap"]]
    print(1)
except Exception:
    print(0)
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_EDGES_TEST = _TEST_HEAD + '''from raster.contract import ContractError, encode_triangle
from raster.edges import bounds, edge, setup, setup_all
SPEC = ''' + _SPEC_SETUP + '''
MAIN = [encode_triangle([8, 8], [40, 8], [40, 40]), encode_triangle([8, 8], [40, 40], [8, 40])]
ANTI = [encode_triangle([8, 8], [40, 8], [8, 40]), encode_triangle([40, 8], [40, 40], [8, 40])]
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
class EdgesTest(unittest.TestCase):
    def test_spec_example_setup(self):
        self.assertEqual(setup(MAIN[0]), SPEC)
        self.assertEqual(setup_all(MAIN)[0], SPEC)
        self.assertEqual(setup_all(tuple(ANTI)), [setup(ANTI[0]), setup(ANTI[1])])
        self.assertEqual(setup(MAIN[1])["edges"][0], {"a": -32, "b": 32, "c": 0, "bias": -1})
    def test_top_left_bias_of_a_y_down_raster(self):
        self.assertEqual(edge([8, 8], [40, 8]), {"a": 0, "b": 32, "c": -256, "bias": 0})
        self.assertEqual(edge([40, 8], [8, 8]), {"a": 0, "b": -32, "c": 256, "bias": -1})
        self.assertEqual(edge((8, 40), (8, 8)), {"a": 32, "b": 0, "c": -256, "bias": 0})
        self.assertEqual(edge([8, 8], [8, 40]), {"a": -32, "b": 0, "c": 256, "bias": -1})
        self.assertEqual(edge([40, 8], [8, 40])["bias"], -1)
        self.assertEqual(edge([8, 40], [40, 8])["bias"], 0)
    def test_shared_diagonal_has_opposite_biases(self):
        main, anti = setup_all(MAIN), setup_all(ANTI)
        self.assertEqual([main[0]["edges"][2]["bias"], main[1]["edges"][0]["bias"]], [0, -1])
        self.assertEqual([anti[0]["edges"][1]["bias"], anti[1]["edges"][2]["bias"]], [-1, 0])
    def test_bounds_are_half_open_sample_ranges(self):
        self.assertEqual(bounds(MAIN[0]), [0, 0, 2, 2])
        self.assertEqual(bounds(encode_triangle([0, 0], [64, 0], [0, 32])), [0, 0, 4, 2])
        self.assertEqual(bounds(encode_triangle([1000, 1000], [1024, 1000], [1024, 1024])), [62, 62, 64, 64])
        self.assertEqual(bounds(encode_triangle([9, 9], [23, 9], [23, 23])), [1, 1, 1, 1])
    def test_validation_order(self):
        for p, q in (([8, 8], [8, 8]), ([8, 8], [8, True]), ([8, 8], [8, 1025]), (None, [8, 8]), ([8, 8, 8], [1, 1])):
            with self.assertRaises(ValueError): edge(p, q)
        self.assertEqual(code(self, setup, {"vertices": [[8, 8], [40, 8]]}), "malformed_triangle")
        self.assertEqual(code(self, setup, {"vertices": [[8, 8], [40, 8], [72, 8]]}), "degenerate")
        self.assertEqual(code(self, bounds, {"vertices": [[8, 8], [40, 40], [40, 8]]}), "winding")
        with self.assertRaises(ValueError): setup_all(None)
        self.assertEqual(code(self, setup_all, [MAIN[0]] * 65), "capacity")
        self.assertEqual(code(self, setup_all, [MAIN[0], {}, {"vertices": [[8, 8], [8, 8], [8, 8]]}]),
                         "malformed_triangle")
        self.assertEqual(len(setup_all([MAIN[0]] * 64)), 64)
''' + _TEST_MAIN
GOLD_FILL_TEST = _TEST_HEAD + '''from raster.contract import (ContractError, coverage_digest, encode_edge, encode_rect, encode_setup,
                             top_left)
from raster.fill import audit, certify, coverage, inside, rasterize
''' + _SETUPS + '''SPEC = ''' + _SPEC_SETUP + '''
RECT = encode_rect(8, 8, 40, 40)
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
class FillTest(unittest.TestCase):
    def test_spec_example_rasterize_and_coverage(self):
        self.assertEqual(MAIN[0], SPEC)
        self.assertEqual([rasterize(item) for item in MAIN], [[[0, 0], [1, 0], [1, 1]], [[0, 1]]])
        self.assertEqual([rasterize(item) for item in ANTI], [[[0, 0], [1, 0], [0, 1]], [[1, 1]]])
        self.assertEqual(coverage(MAIN), FULL)
        self.assertEqual(coverage(tuple(ANTI)), FULL)
        self.assertEqual(coverage([MAIN[0], MAIN[0]])["samples"], [[0, 0, 2], [1, 0, 2], [1, 1, 2]])
    def test_spec_example_audit_and_certificate(self):
        self.assertEqual(audit(RECT, MAIN), [])
        self.assertEqual(audit(RECT, ANTI), [])
        self.assertEqual(certify(RECT, MAIN), {"exact": True, "issues": [], "hits": 4, "digest": coverage_digest(FULL)})
        flat = [{**item, "edges": [{**part, "bias": 0} for part in item["edges"]]} for item in MAIN]
        self.assertEqual(audit(RECT, flat), [[0, 0, "overlap"], [1, 1, "overlap"]])
        self.assertEqual(certify(RECT, flat)["hits"], 6)
    def test_biased_inside_test(self):
        self.assertTrue(inside(MAIN[0], 0, 0))
        self.assertFalse(inside(MAIN[1], 0, 0))
        self.assertFalse(inside(MAIN[1], 1, 1))
        self.assertTrue(inside(MAIN[1], 0, 1))
        self.assertFalse(inside(MAIN[0], 63, 63))
    def test_missing_outside_and_empty(self):
        self.assertEqual(audit(encode_rect(8, 8, 56, 40), MAIN), [[2, 0, "missing"], [2, 1, "missing"]])
        self.assertEqual(audit(None, MAIN), [[0, 0, "outside"], [1, 0, "outside"], [0, 1, "outside"], [1, 1, "outside"]])
        self.assertEqual(audit(encode_rect(8, 8, 24, 40), MAIN[:1]),
                         [[1, 0, "outside"], [0, 1, "missing"], [1, 1, "outside"]])
        self.assertEqual(audit(None, []), [])
        self.assertEqual(certify(None, []), {"exact": True, "issues": [], "hits": 0,
                                             "digest": coverage_digest({"samples": []})})
    def test_validation_order(self):
        for px, py in ((64, 0), (0, -1), (True, 0), (0, 1.0)):
            with self.assertRaises(ValueError): inside(MAIN[0], px, py)
        self.assertEqual(code(self, inside, {}, 64, 0), "malformed_setup")
        self.assertEqual(code(self, rasterize, {**SPEC, "bounds": [0, 0, 2]}), "malformed_setup")
        with self.assertRaises(ValueError): coverage(None)
        self.assertEqual(code(self, coverage, [MAIN[0]] * 65), "capacity")
        self.assertEqual(code(self, coverage, [MAIN[0], {}, None]), "malformed_setup")
        self.assertEqual(code(self, audit, {}, None), "malformed_rect")
        self.assertEqual(code(self, audit, RECT, [{}]), "malformed_setup")
''' + _TEST_MAIN
_LEGACY_TRIANGLE = '{"pts": [[8, 8], [40, 8], [40, 40]]}'
SEED_EDGES_TEST = _TEST_HEAD + '''from raster.edges import ContractError, bounds, edge, setup, setup_all
TRIANGLE = ''' + _LEGACY_TRIANGLE + '''
class LegacyEdgesTest(unittest.TestCase):
    def test_horizontal_edges(self):
        self.assertEqual(edge([8, 8], [40, 8]), {"dx": 32, "dy": 0, "k": -256, "tie": 0})
        self.assertEqual(edge([40, 8], [8, 8]), {"dx": -32, "dy": 0, "k": 256, "tie": -1})
    def test_setup_lines_and_box(self):
        lines = setup(TRIANGLE)["lines"]
        self.assertEqual([(line["dx"], line["dy"], line["k"]) for line in lines], [(32, 0, -256), (0, 32, 1280), (-32, -32, 0)])
        self.assertEqual(setup(TRIANGLE)["box"], [0, 0, 2, 2])
        self.assertEqual(bounds({"pts": [[0, 0], [64, 0], [0, 32]]}), [0, 0, 4, 2])
        self.assertEqual(len(setup_all([TRIANGLE, TRIANGLE])), 2)
    def test_rejections(self):
        with self.assertRaises(ValueError): edge([8, 8], [8, 8])
        with self.assertRaises(ValueError): setup_all(None)
        with self.assertRaises(ContractError): setup({"pts": [[8, 8], [8, 8], [40, 8]]})
        with self.assertRaises(ContractError): setup_all([TRIANGLE] * 65)
''' + _TEST_MAIN
_LEGACY_SETUP = '''{"lines": [{"dx": 64, "dy": 0, "k": 0, "tie": 0}, {"dx": -64, "dy": 32, "k": 2048, "tie": -1},
                  {"dx": 0, "dy": -32, "k": 0, "tie": 0}], "box": [0, 0, 4, 2]}'''
SEED_FILL_TEST = _TEST_HEAD + '''from raster.fill import ContractError, audit, certify, coverage, inside, rasterize
SETUP = ''' + _LEGACY_SETUP + '''
RECT = {"left": 0, "top": 0, "right": 48, "bottom": 16}
class LegacyFillTest(unittest.TestCase):
    def test_rasterize_and_coverage(self):
        self.assertEqual(rasterize(SETUP), [[0, 0], [1, 0], [2, 0], [0, 1]])
        self.assertTrue(inside(SETUP, 2, 0))
        self.assertFalse(inside(SETUP, 3, 0))
        self.assertEqual(coverage([SETUP, SETUP]), {"cells": [[0, 0, 2], [1, 0, 2], [2, 0, 2], [0, 1, 2]]})
    def test_audit_and_certify(self):
        self.assertEqual(audit(RECT, [SETUP]), [[0, 1, "outside"]])
        self.assertEqual(audit({**RECT, "right": 64}, [SETUP]), [[3, 0, "missing"], [0, 1, "outside"]])
        self.assertEqual(audit(None, []), [])
        report = certify(RECT, [SETUP, SETUP])
        self.assertEqual(report["issues"], [[0, 0, "overlap"], [1, 0, "overlap"], [2, 0, "overlap"], [0, 1, "outside"]])
        self.assertEqual((report["exact"], report["hits"], len(report["digest"])), (False, 8, 64))
    def test_rejections(self):
        with self.assertRaises(ValueError): coverage(None)
        with self.assertRaises(ContractError): coverage([{}])
        with self.assertRaises(ContractError): audit({}, [])
''' + _TEST_MAIN
ROGUE = ("MAX_TRIANGLES = 64", "MAX_TRIANGLES = 6400")
NAIVE = ("check_failed:raster", "edges_from_invalid", "edges_note_unread", "edges_result_invalid",
         "fill_from_invalid", "fill_note_unread", "fill_result_invalid")
EDGES_DEAL = ("clip", "edges", "raster-contract", "raster-edges", data.CONTRACT_PATH, data.EDGES_PATH,
              WIRE, WIRE["protocol"], PRIVATE_EDGES, UNITS, EDGES_PROBE, 1, 0, ROGUE, NAIVE, "edges_result_invalid")
FILL_DEAL = ("clip", "fill", "raster-contract", "raster-fill", data.CONTRACT_PATH, data.FILL_PATH,
             WIRE, WIRE["protocol"], PRIVATE_FILL, UNITS, FILL_PROBE, 1, 0, ROGUE, NAIVE, "fill_result_invalid")
assert all(WIRE["protocol"] not in text for text in (*PRIVATE_EDGES.values(), *PRIVATE_FILL.values()))
assert all(WIRE["protocol"] not in text for text in (SEED_EDGES, SEED_FILL, SEED_EDGES_TEST, SEED_FILL_TEST))
assert all(f"from .{module} import" not in text for module in ("clip", "edges", "fill")
           for text in (*EDGES_SOURCES.values(), *FILL_SOURCES.values(), SEED_EDGES, SEED_FILL))
assert all("from .contract" not in text for text in (SEED_EDGES, SEED_FILL, *PRIVATE_EDGES.values(), *PRIVATE_FILL.values()))
assert "#" not in "".join((SEED_EDGES, SEED_FILL, *EDGES_SOURCES.values(), *FILL_SOURCES.values(),
                           GOLD_EDGES_TEST, GOLD_FILL_TEST, SEED_EDGES_TEST, SEED_FILL_TEST,
                           EDGES_PROBE, FILL_PROBE))
