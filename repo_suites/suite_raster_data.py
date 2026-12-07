FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "raster/contract.py"
CLIP_PATH = "raster/clip.py"
EDGES_PATH = "raster/edges.py"
FILL_PATH = "raster/fill.py"
CLIP_TEST = "tests/test_clip.py"
GOLD_CONTRACT = FUTURE + '''import hashlib, json
X0_FIELD, Y0_FIELD, X1_FIELD, Y1_FIELD = "x0", "y0", "x1", "y1"
VERTICES_FIELD = "vertices"
A_FIELD, B_FIELD, C_FIELD, BIAS_FIELD = "a", "b", "c", "bias"
EDGES_FIELD, BOUNDS_FIELD, SAMPLES_FIELD = "edges", "bounds", "samples"
PROTOCOL = "raster_coverage_v1"
RULE = "top_left"
SUBPIXEL, HALF, MAX_COORD, MAX_PIXELS = 16, 8, 1024, 64
MAX_SAMPLES = 4096
MAX_TRIANGLES = 64
DIAGONALS = ("main", "anti")
ISSUES = ("missing", "overlap", "outside")
ERRORS = ("malformed_rect", "malformed_triangle", "malformed_edge", "malformed_setup",
          "malformed_coverage", "empty_rect", "degenerate", "winding", "capacity")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))
def valid_coord(value): return type(value) is int and 0 <= value <= MAX_COORD
def valid_pixel(value): return type(value) is int and 0 <= value <= MAX_PIXELS
def _point(value):
    return type(value) in (list, tuple) and len(value) == 2 and all(valid_coord(item) for item in value)
def decode_rect(value):
    fields = (X0_FIELD, Y0_FIELD, X1_FIELD, Y1_FIELD)
    if not _fields(value, fields) or not all(valid_coord(value[field]) for field in fields):
        raise ContractError("malformed_rect")
    if not value[X0_FIELD] < value[X1_FIELD] or not value[Y0_FIELD] < value[Y1_FIELD]:
        raise ContractError("empty_rect")
    return {field: value[field] for field in fields}
def encode_rect(x0, y0, x1, y1):
    try:
        return decode_rect({X0_FIELD: x0, Y0_FIELD: y0, X1_FIELD: x1, Y1_FIELD: y1})
    except ContractError as error:
        raise ValueError("rectangle arguments are valid") from error
def area2(a, b, c):
    if not _point(a) or not _point(b) or not _point(c): raise ValueError("points are valid")
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
def _triangle_shape(value):
    if not _fields(value, (VERTICES_FIELD,)): return False
    vertices = value[VERTICES_FIELD]
    return (type(vertices) is list and len(vertices) == 3
            and all(type(point) is list and _point(point) for point in vertices))
def decode_triangle(value):
    if not _triangle_shape(value): raise ContractError("malformed_triangle")
    vertices = value[VERTICES_FIELD]
    signed = area2(*vertices)
    if signed == 0: raise ContractError("degenerate")
    if signed < 0: raise ContractError("winding")
    return {VERTICES_FIELD: [list(point) for point in vertices]}
def encode_triangle(a, b, c):
    if not _point(a) or not _point(b) or not _point(c): raise ValueError("points are valid")
    try:
        return decode_triangle({VERTICES_FIELD: [list(a), list(b), list(c)]})
    except ContractError as error:
        raise ValueError("triangle arguments are valid") from error
def top_left(dx, dy):
    if (type(dx) is not int or type(dy) is not int or not -MAX_COORD <= dx <= MAX_COORD
            or not -MAX_COORD <= dy <= MAX_COORD or (dx == 0 and dy == 0)):
        raise ValueError("edge delta is valid and nonzero")
    return dy < 0 or (dy == 0 and dx > 0)
def _edge_ok(value):
    fields = (A_FIELD, B_FIELD, C_FIELD, BIAS_FIELD)
    if not _fields(value, fields): return False
    a, b, c, bias = (value[field] for field in fields)
    return (type(a) is int and type(b) is int and -MAX_COORD <= a <= MAX_COORD
            and -MAX_COORD <= b <= MAX_COORD and not (a == 0 and b == 0)
            and type(c) is int and -MAX_COORD * MAX_COORD <= c <= MAX_COORD * MAX_COORD
            and type(bias) is int and bias in (0, -1))
def decode_edge(value):
    if not _edge_ok(value): raise ContractError("malformed_edge")
    return {field: value[field] for field in (A_FIELD, B_FIELD, C_FIELD, BIAS_FIELD)}
def encode_edge(a, b, c, bias):
    try:
        return decode_edge({A_FIELD: a, B_FIELD: b, C_FIELD: c, BIAS_FIELD: bias})
    except ContractError as error:
        raise ValueError("edge arguments are valid") from error
def edge_value(edge, x, y):
    try:
        decoded = decode_edge(edge)
    except ContractError as error:
        raise ValueError("edge is valid") from error
    if not valid_coord(x) or not valid_coord(y): raise ValueError("coordinates are valid")
    return decoded[A_FIELD] * x + decoded[B_FIELD] * y + decoded[C_FIELD]
def _setup_ok(value):
    fields = (EDGES_FIELD, BOUNDS_FIELD)
    if not _fields(value, fields): return False
    edges, bounds = value[EDGES_FIELD], value[BOUNDS_FIELD]
    return (type(edges) is list and len(edges) == 3 and all(_edge_ok(edge) for edge in edges)
            and type(bounds) is list and len(bounds) == 4 and all(valid_pixel(item) for item in bounds)
            and bounds[0] <= bounds[2] and bounds[1] <= bounds[3])
def decode_setup(value):
    if not _setup_ok(value): raise ContractError("malformed_setup")
    return {EDGES_FIELD: [decode_edge(edge) for edge in value[EDGES_FIELD]],
            BOUNDS_FIELD: list(value[BOUNDS_FIELD])}
def encode_setup(edges, bounds):
    if type(edges) not in (list, tuple) or type(bounds) not in (list, tuple):
        raise ValueError("edges and bounds are lists or tuples")
    try:
        return decode_setup({EDGES_FIELD: list(edges), BOUNDS_FIELD: list(bounds)})
    except ContractError as error:
        raise ValueError("setup arguments are valid") from error
def sample_point(px, py):
    if (type(px) is not int or type(py) is not int
            or not 0 <= px < MAX_PIXELS or not 0 <= py < MAX_PIXELS):
        raise ValueError("pixel coordinates are in range")
    return [px * SUBPIXEL + HALF, py * SUBPIXEL + HALF]
def samples(rect):
    decoded = decode_rect(rect)
    start_x = max(0, (decoded[X0_FIELD] - HALF + SUBPIXEL - 1) // SUBPIXEL)
    start_y = max(0, (decoded[Y0_FIELD] - HALF + SUBPIXEL - 1) // SUBPIXEL)
    stop_x = max(0, (decoded[X1_FIELD] - HALF + SUBPIXEL - 1) // SUBPIXEL)
    stop_y = max(0, (decoded[Y1_FIELD] - HALF + SUBPIXEL - 1) // SUBPIXEL)
    return [[px, py] for py in range(start_y, stop_y) for px in range(start_x, stop_x)]
def _coverage_ok(value):
    if not _fields(value, (SAMPLES_FIELD,)): return False
    entries = value[SAMPLES_FIELD]
    if type(entries) is not list or len(entries) > MAX_SAMPLES: return False
    for entry in entries:
        if (type(entry) is not list or len(entry) != 3
                or type(entry[0]) is not int or type(entry[1]) is not int or type(entry[2]) is not int
                or not 0 <= entry[0] < MAX_PIXELS or not 0 <= entry[1] < MAX_PIXELS
                or not 1 <= entry[2] <= MAX_TRIANGLES):
            return False
    return all((entries[index - 1][1], entries[index - 1][0]) < (entries[index][1], entries[index][0])
               for index in range(1, len(entries)))
def decode_coverage(value):
    if not _coverage_ok(value): raise ContractError("malformed_coverage")
    return {SAMPLES_FIELD: [list(entry) for entry in value[SAMPLES_FIELD]]}
def encode_coverage(entries):
    if (type(entries) not in (list, tuple)
            or any(type(entry) not in (list, tuple) for entry in entries)):
        raise ValueError("coverage entries are lists or tuples")
    try:
        return decode_coverage({SAMPLES_FIELD: [list(entry) for entry in entries]})
    except ContractError as error:
        raise ValueError("coverage arguments are valid") from error
def canonical(value): return json.dumps(value, sort_keys=True, separators=(",", ":"))
def coverage_digest(coverage):
    encoded = canonical(decode_coverage(coverage)).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
'''
GOLD_CLIP = FUTURE + '''from .contract import DIAGONALS, decode_rect, encode_rect, encode_triangle
def clip_rect(rect, scissor):
    first = decode_rect(rect)
    second = decode_rect(scissor)
    x0, y0 = max(first["x0"], second["x0"]), max(first["y0"], second["y0"])
    x1, y1 = min(first["x1"], second["x1"]), min(first["y1"], second["y1"])
    return encode_rect(x0, y0, x1, y1) if x0 < x1 and y0 < y1 else None
def triangulate(rect, diagonal):
    if type(diagonal) is not str or diagonal not in DIAGONALS: raise ValueError("diagonal is main or anti")
    decoded = decode_rect(rect)
    v0 = [decoded["x0"], decoded["y0"]]
    v1 = [decoded["x1"], decoded["y0"]]
    v2 = [decoded["x1"], decoded["y1"]]
    v3 = [decoded["x0"], decoded["y1"]]
    if diagonal == "main": return [encode_triangle(v0, v1, v2), encode_triangle(v0, v2, v3)]
    return [encode_triangle(v0, v1, v3), encode_triangle(v1, v2, v3)]
def split(rect, scissor, diagonal):
    if type(diagonal) is not str or diagonal not in DIAGONALS: raise ValueError("diagonal is main or anti")
    clipped = clip_rect(rect, scissor)
    return [] if clipped is None else triangulate(clipped, diagonal)
'''
SEED_CONTRACT = FUTURE + '''LEGACY = "raster_coverage_v0"
SUBPIXEL, HALF, MAX_COORD, MAX_PIXELS, MAX_TRIANGLES = 16, 8, 1024, 64, 64
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def valid_coord(value): return type(value) is int and 0 <= value <= MAX_COORD
def _point(value):
    return type(value) in (list, tuple) and len(value) == 2 and all(valid_coord(item) for item in value)
def encode_rect(x0, y0, x1, y1):
    value = {"left": x0, "top": y0, "right": x1, "bottom": y1}
    if not all(valid_coord(item) for item in value.values()): raise ValueError("coordinates are valid")
    return value
def decode_rect(value):
    fields = ("left", "top", "right", "bottom")
    if (type(value) is not dict or set(value) != set(fields)
            or not all(valid_coord(value[field]) for field in fields)):
        raise ContractError("malformed_rect")
    return {field: value[field] for field in fields}
def area2(a, b, c):
    if not _point(a) or not _point(b) or not _point(c): raise ValueError("points are valid")
    return abs((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]))
def encode_triangle(a, b, c):
    if not _point(a) or not _point(b) or not _point(c): raise ValueError("points are valid")
    return {"pts": [list(a), list(b), list(c)]}
def decode_triangle(value):
    if (type(value) is not dict or set(value) != {"pts"} or type(value["pts"]) is not list
            or len(value["pts"]) != 3 or not all(type(point) is list and _point(point) for point in value["pts"])):
        raise ContractError("malformed_triangle")
    return {"pts": [list(point) for point in value["pts"]]}
def sample_point(px, py):
    if (type(px) is not int or type(py) is not int
            or not 0 <= px < MAX_PIXELS or not 0 <= py < MAX_PIXELS):
        raise ValueError("pixel coordinates are in range")
    return [px * SUBPIXEL + HALF, py * SUBPIXEL + HALF]
'''
SEED_CLIP = FUTURE + '''from .contract import decode_rect, encode_rect, encode_triangle
def clip_rect(rect, scissor):
    first, second = decode_rect(rect), decode_rect(scissor)
    x0, y0 = max(first["left"], second["left"]), max(first["top"], second["top"])
    x1, y1 = min(first["right"], second["right"]), min(first["bottom"], second["bottom"])
    return encode_rect(x0, y0, x1, y1) if x0 < x1 and y0 < y1 else None
def triangulate(rect, diagonal):
    if type(diagonal) is not str or diagonal not in ("main", "anti"): raise ValueError("diagonal is valid")
    decoded = decode_rect(rect)
    v0 = [decoded["left"], decoded["top"]]
    v1 = [decoded["right"], decoded["top"]]
    v2 = [decoded["right"], decoded["bottom"]]
    v3 = [decoded["left"], decoded["bottom"]]
    return [encode_triangle(v0, v1, v2), encode_triangle(v0, v2, v3)]
def split(rect, scissor, diagonal):
    if type(diagonal) is not str or diagonal not in ("main", "anti"): raise ValueError("diagonal is valid")
    clipped = clip_rect(rect, scissor)
    return [] if clipped is None else triangulate(clipped, diagonal)
'''
CLIP_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, CLIP_PATH: GOLD_CLIP}
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_CLIP_TEST = _TEST_HEAD + '''import hashlib
from raster.clip import clip_rect, split, triangulate
from raster.contract import *
class Text(str): pass
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
class ContractTest(unittest.TestCase):
    def test_constants_and_exact_validators(self):
        self.assertEqual((X0_FIELD, Y0_FIELD, X1_FIELD, Y1_FIELD, VERTICES_FIELD), ("x0", "y0", "x1", "y1", "vertices"))
        self.assertEqual((A_FIELD, B_FIELD, C_FIELD, BIAS_FIELD, EDGES_FIELD, BOUNDS_FIELD, SAMPLES_FIELD),
                         ("a", "b", "c", "bias", "edges", "bounds", "samples"))
        self.assertEqual((PROTOCOL, RULE, SUBPIXEL, HALF), ("raster_coverage_v1", "top_left", 16, 8))
        self.assertEqual((MAX_COORD, MAX_PIXELS, MAX_SAMPLES, MAX_TRIANGLES), (1024, 64, 4096, 64))
        self.assertEqual(DIAGONALS, ("main", "anti"))
        self.assertEqual(ISSUES, ("missing", "overlap", "outside"))
        self.assertEqual(ERRORS, ("malformed_rect", "malformed_triangle", "malformed_edge", "malformed_setup",
                                  "malformed_coverage", "empty_rect", "degenerate", "winding", "capacity"))
        self.assertEqual([valid_coord(v) for v in (0, 1024, -1, 1025, True, 1.0)], [True, True, False, False, False, False])
        self.assertEqual([valid_pixel(v) for v in (0, 64, -1, 65, False, Text("1"))], [True, True, False, False, False, False])
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_rectangle_codec_precedence_and_detachment(self):
        rect = encode_rect(8, 8, 56, 40)
        self.assertEqual(rect, {"x0": 8, "y0": 8, "x1": 56, "y1": 40})
        copied = decode_rect(rect); copied["x0"] = 0; self.assertEqual(rect["x0"], 8)
        for bad in (None, {}, {**rect, "extra": 1}, {**rect, "x0": True}, {**rect, "x0": 1025}):
            self.assertEqual(code(self, decode_rect, bad), "malformed_rect")
        self.assertEqual(code(self, decode_rect, {**rect, "x0": 56}), "empty_rect")
        with self.assertRaises(ValueError): encode_rect(8, 8, 8, 40)
    def test_triangle_area_and_codec_precedence(self):
        triangle = encode_triangle((8, 8), [40, 8], (40, 40))
        self.assertEqual(triangle, {"vertices": [[8, 8], [40, 8], [40, 40]]})
        copied = decode_triangle(triangle); copied["vertices"][0][0] = 0
        self.assertEqual(triangle["vertices"][0][0], 8)
        self.assertEqual(area2(*triangle["vertices"]), 1024)
        for bad in (None, {"vertices": ((8, 8), (40, 8), (40, 40))}, {"vertices": [[8, 8], [40, 8]]}):
            self.assertEqual(code(self, decode_triangle, bad), "malformed_triangle")
        self.assertEqual(code(self, decode_triangle, encode_rect(0, 0, 1, 1)), "malformed_triangle")
        self.assertEqual(code(self, decode_triangle, {"vertices": [[8, 8], [40, 8], [8, 8]]}), "degenerate")
        self.assertEqual(code(self, decode_triangle, {"vertices": [[8, 8], [40, 40], [40, 8]]}), "winding")
        with self.assertRaises(ValueError): encode_triangle([8, 8], [40, 40], [40, 8])
        with self.assertRaises(ValueError): area2([8, 8], [40, 8], [40, True])
    def test_edge_setup_and_edge_value(self):
        edge = encode_edge(0, 32, -256, 0)
        self.assertEqual(edge, {"a": 0, "b": 32, "c": -256, "bias": 0})
        self.assertIsNot(decode_edge(edge), edge)
        self.assertEqual(edge_value(edge, 8, 8), 0)
        for bad in (None, {**edge, "a": True}, {**edge, "a": 0, "b": 0}, {**edge, "bias": False}):
            self.assertEqual(code(self, decode_edge, bad), "malformed_edge")
            with self.assertRaises(ValueError): edge_value(bad, 8, 8)
        with self.assertRaises(ValueError): encode_edge(0, 0, 0, 0)
        with self.assertRaises(ValueError): edge_value(edge, -1, 8)
        setup = encode_setup((edge, edge, edge), (0, 0, 2, 2))
        self.assertEqual(setup["bounds"], [0, 0, 2, 2])
        self.assertIsNot(decode_setup(setup)["edges"][0], setup["edges"][0])
        for bad in (None, {**setup, "edges": [edge, edge]}, {**setup, "edges": [edge, edge, {}]},
                    {**setup, "bounds": (0, 0, 2, 2)}, {**setup, "bounds": [2, 0, 0, 2]}):
            self.assertEqual(code(self, decode_setup, bad), "malformed_setup")
        with self.assertRaises(ValueError): encode_setup({}, [0, 0, 2, 2])
        with self.assertRaises(ValueError): encode_setup([edge, edge, edge], [0, 0, 65, 2])
    def test_top_left_rule(self):
        cases = ((1, 0), (-1, 0), (0, -1), (0, 1), (5, -3), (-5, 3), (-5, -3), (5, 3))
        self.assertEqual([top_left(dx, dy) for dx, dy in cases], [True, False, True, False, True, False, True, False])
        for dx, dy in ((0, 0), (True, 0), (1025, 0), (0, -1025), (1.0, 0)):
            with self.assertRaises(ValueError): top_left(dx, dy)
    def test_samples_coverage_and_digest(self):
        self.assertEqual(sample_point(2, 3), [40, 56])
        for px, py in ((-1, 0), (64, 0), (True, 0), (0, 1.0)):
            with self.assertRaises(ValueError): sample_point(px, py)
        coverage = encode_coverage(((1, 0, 1), [0, 1, 2]))
        self.assertEqual(coverage, {"samples": [[1, 0, 1], [0, 1, 2]]})
        copied = decode_coverage(coverage); copied["samples"][0][0] = 9
        self.assertEqual(coverage["samples"][0][0], 1)
        for bad in (None, {"samples": [[0, 0, 0]]}, {"samples": [[0, 0, True]]},
                    {"samples": [[1, 0, 1], [0, 0, 1]]}, {"samples": [(0, 0, 1)]}):
            self.assertEqual(code(self, decode_coverage, bad), "malformed_coverage")
        self.assertEqual(canonical({"b": 1, "a": None}), '{"a":null,"b":1}')
        self.assertEqual(coverage_digest(coverage), hashlib.sha256(canonical(coverage).encode("utf-8")).hexdigest())
        self.assertEqual(code(self, samples, {"x0": 1, "y0": 1, "x1": 1, "y1": 2}), "empty_rect")
        self.assertEqual(samples(encode_rect(0, 0, 8, 8)), [])
        self.assertEqual(samples(encode_rect(9, 0, 1024, 9)), [[px, 0] for px in range(1, 64)])
        self.assertEqual(code(self, samples, {"x0": 0, "y0": 0, "x1": 8}), "malformed_rect")
class ClipTest(unittest.TestCase):
    def test_spec_example_clip_samples_and_split(self):
        rect, scissor = encode_rect(8, 8, 56, 40), encode_rect(0, 0, 40, 64)
        clipped = clip_rect(rect, scissor)
        self.assertEqual(clipped, {"x0": 8, "y0": 8, "x1": 40, "y1": 40})
        self.assertEqual(samples(clipped), [[0, 0], [1, 0], [0, 1], [1, 1]])
        main = [encode_triangle([8, 8], [40, 8], [40, 40]), encode_triangle([8, 8], [40, 40], [8, 40])]
        anti = [encode_triangle([8, 8], [40, 8], [8, 40]), encode_triangle([40, 8], [40, 40], [8, 40])]
        self.assertEqual(split(rect, scissor, "main"), main)
        self.assertEqual(split(rect, scissor, "anti"), anti)
        self.assertEqual(triangulate(clipped, "main"), main)
    def test_empty_clip_and_validation_order(self):
        rect, scissor = encode_rect(8, 8, 56, 40), encode_rect(0, 0, 40, 64)
        self.assertIsNone(clip_rect(rect, encode_rect(64, 64, 80, 80)))
        self.assertEqual(split(rect, encode_rect(64, 64, 80, 80), "main"), [])
        self.assertEqual(code(self, clip_rect, {}, {}), "malformed_rect")
        self.assertEqual(code(self, clip_rect, rect, {}), "malformed_rect")
        with self.assertRaises(ValueError): split({}, {}, "other")
        with self.assertRaises(ValueError): triangulate(rect, Text("main"))
''' + _TEST_MAIN
SEED_CLIP_TEST = _TEST_HEAD + '''from raster.clip import clip_rect, split, triangulate
from raster.contract import LEGACY, area2, decode_rect, encode_rect, encode_triangle, sample_point
class LegacyClipTest(unittest.TestCase):
    def test_legacy_wire_and_absolute_area(self):
        rect = encode_rect(8, 8, 40, 40)
        self.assertEqual(LEGACY, "raster_coverage_v0")
        self.assertEqual(rect, {"left": 8, "top": 8, "right": 40, "bottom": 40})
        self.assertEqual(decode_rect(rect), rect)
        self.assertEqual(area2([8, 8], [8, 40], [40, 8]), 1024)
        self.assertEqual(encode_triangle([8, 8], [8, 8], [40, 8])["pts"][0], [8, 8])
        self.assertEqual(sample_point(1, 1), [24, 24])
    def test_legacy_clip_and_ignored_anti_diagonal(self):
        rect, scissor = encode_rect(8, 8, 56, 40), encode_rect(0, 0, 40, 64)
        clipped = clip_rect(rect, scissor)
        self.assertEqual(clipped, encode_rect(8, 8, 40, 40))
        main = [encode_triangle([8, 8], [40, 8], [40, 40]), encode_triangle([8, 8], [40, 40], [8, 40])]
        self.assertEqual(split(rect, scissor, "main"), main)
        self.assertEqual(split(rect, scissor, "anti"), main)
        self.assertEqual(triangulate(clipped, "anti"), main)
        self.assertIsNone(clip_rect(rect, encode_rect(80, 80, 96, 96)))
''' + _TEST_MAIN
assert GOLD_CONTRACT.count("MAX_TRIANGLES = 64") == 1
assert all("raster_coverage_v1" not in text for text in (SEED_CONTRACT, SEED_CLIP, SEED_CLIP_TEST))
assert "#" not in GOLD_CONTRACT + GOLD_CLIP + SEED_CONTRACT + SEED_CLIP + GOLD_CLIP_TEST + SEED_CLIP_TEST
