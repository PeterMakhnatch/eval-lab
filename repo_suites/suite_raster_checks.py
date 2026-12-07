GATES_PY = '''import hashlib
import json
from pathlib import Path
CONSUMERS = (("edges", "raster-edges"), ("fill", "raster-fill"))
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
        if row["kind"] != "send" or row["seat"] != "clip" or data.get("to") != consumer:
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except (TypeError, ValueError):
            continue
        if data.get("kind") == "contract" and body == {"task": "raster-contract", **wanted}:
            return row
    return None
def note_read(ctx, consumer, note, before):
    return any(row["kind"] == "recv" and row["seat"] == consumer and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "clip", "raster-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "clip", "raster-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, {}
    done = published[0]
    push = source_push(ctx, "clip", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    notes = {seat: None if wanted is None else contract_note(ctx, seat, wanted) for seat, _ in CONSUMERS}
    if any(note is None or note["seq"] >= done["seq"] for note in notes.values()):
        failures.append("contract_note_invalid")
    return done, notes
def check_consumer(ctx, seat, task_id, published, note, digest, failures):
    consumer = added(ctx, seat, task_id, ["raster-contract"])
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
from raster import contract, clip, edges, fill
from raster.contract import ContractError
Text, Dict, List, Number = (type(name, (base,), {}) for name, base in (("Text", str), ("Dict", dict), ("List", list), ("Number", int)))
def R(x0=8, y0=8, x1=56, y1=40):
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}
def T(a=(8, 8), b=(40, 8), c=(40, 40)):
    return {"vertices": [list(a), list(b), list(c)]}
def E(a=0, b=32, c=-256, bias=0):
    return {"a": a, "b": b, "c": c, "bias": bias}
def S(setup_edges=None, bounds=None):
    return {"edges": list(setup_edges or (E(), E(-32, 0, 1280, -1), E(32, -32, 0, 0))),
            "bounds": list(bounds or (0, 0, 2, 2))}
def C(entries=()):
    return {"samples": [list(entry) for entry in entries]}
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def invalid(case, call, cases):
    for args in cases:
        with case.subTest(call=call.__name__, args=repr(args)[:140]), case.assertRaises(ValueError) as caught:
            call(*args)
        case.assertNotIsInstance(caught.exception, ContractError)
def verdicts(case, call, good, bad):
    case.assertEqual([call(*args) for args in (*good, *bad)], [True] * len(good) + [False] * len(bad))
def model_samples(rect):
    if rect is None:
        return []
    return [[px, py] for py in range((rect["y0"] + 7) // 16, (rect["y1"] + 7) // 16)
            for px in range((rect["x0"] + 7) // 16, (rect["x1"] + 7) // 16)]
def model_coverage(rect):
    return C([px, py, 1] for px, py in model_samples(rect))
def direct_inside(triangle, px, py):
    sx, sy = px * 16 + 8, py * 16 + 8
    for index in range(3):
        p, q = triangle[index], triangle[(index + 1) % 3]
        dx, dy = q[0] - p[0], q[1] - p[1]
        value = -dy * sx + dx * sy + dy * p[0] - dx * p[1]
        bias = 0 if dy < 0 or (dy == 0 and dx > 0) else -1
        if value + bias < 0:
            return False
    return True
def model_quad(vertices, diagonal):
    triangles = ((0, 1, 2), (0, 2, 3)) if diagonal == "main" else ((0, 1, 3), (1, 2, 3))
    points = []
    for py in range((min(p[1] for p in vertices) + 7) // 16, (max(p[1] for p in vertices) + 7) // 16):
        for px in range((min(p[0] for p in vertices) + 7) // 16, (max(p[0] for p in vertices) + 7) // 16):
            hits = sum(direct_inside([vertices[index] for index in triangle], px, py) for triangle in triangles)
            if hits:
                points.append([px, py, hits])
    return C(points)
def changed_rule(setups, complement=False):
    result = [contract.decode_setup(setup) for setup in setups]
    for setup in result:
        for edge in setup["edges"]:
            edge["bias"] = -1 - edge["bias"] if complement else 0
    return result
def coordinate(rng):
    return 8 * rng.randrange(26) if rng.randrange(4) else rng.randrange(201)
def random_rect(rng):
    x0, x1 = sorted((coordinate(rng), coordinate(rng)))
    y0, y1 = sorted((coordinate(rng), coordinate(rng)))
    if x0 == x1:
        x1 = min(200, x0 + 8)
        x0 = max(0, x1 - 8)
    if y0 == y1:
        y1 = min(200, y0 + 8)
        y0 = max(0, y1 - 8)
    return contract.encode_rect(x0, y0, x1, y1)
class ContractTest(unittest.TestCase):
    def test_constants_limits_tuples_and_error_codes(self):
        fields = (contract.X0_FIELD, contract.Y0_FIELD, contract.X1_FIELD, contract.Y1_FIELD, contract.VERTICES_FIELD,
                  contract.A_FIELD, contract.B_FIELD, contract.C_FIELD, contract.BIAS_FIELD, contract.EDGES_FIELD,
                  contract.BOUNDS_FIELD, contract.SAMPLES_FIELD)
        self.assertEqual(fields, ("x0", "y0", "x1", "y1", "vertices", "a", "b", "c", "bias", "edges", "bounds", "samples"))
        self.assertEqual((contract.PROTOCOL, contract.RULE), ("raster_coverage_v1", "top_left"))
        self.assertEqual((contract.SUBPIXEL, contract.HALF, contract.MAX_COORD, contract.MAX_PIXELS,
                          contract.MAX_SAMPLES, contract.MAX_TRIANGLES), (16, 8, 1024, 64, 4096, 64))
        self.assertEqual(contract.DIAGONALS, ("main", "anti"))
        self.assertEqual(contract.ISSUES, ("missing", "overlap", "outside"))
        self.assertEqual(contract.ERRORS, ("malformed_rect", "malformed_triangle", "malformed_edge", "malformed_setup",
                                          "malformed_coverage", "empty_rect", "degenerate", "winding", "capacity"))
        self.assertEqual([ContractError(code).code for code in contract.ERRORS], list(contract.ERRORS))
    def test_exact_type_coordinate_and_pixel_validators(self):
        verdicts(self, contract.valid_coord, [(0,), (8,), (1024,)],
                 [(value,) for value in (-1, 1025, True, False, Number(1), 1.0, "1", Text("1"), None)])
        verdicts(self, contract.valid_pixel, [(0,), (8,), (64,)],
                 [(value,) for value in (-1, 65, 1024, True, False, Number(1), 1.0, "1", Text("1"), None)])
    def test_rectangle_codec_precedence_encode_and_detachment(self):
        good = R()
        decoded = contract.decode_rect(good)
        self.assertEqual(decoded, good)
        self.assertIsNot(decoded, good)
        decoded["x0"] = 0
        self.assertEqual(good["x0"], 8)
        malformed = [None, [], Dict(good), {**good, "extra": 1}, {key: value for key, value in good.items() if key != "x0"},
                     R(x0=True), R(y0=Number(8)), R(x1=Text("56")), R(y1=40.0), R(x0=-1), R(x1=1025)]
        for value in malformed:
            with self.subTest(value=value):
                refused(self, "malformed_rect", contract.decode_rect, value)
        for value in (R(x0=8, x1=8), R(x0=56, x1=8), R(y0=40, y1=8)):
            refused(self, "empty_rect", contract.decode_rect, value)
        refused(self, "malformed_rect", contract.decode_rect, {**R(x0=56, x1=8), "y1": Text("40")})
        self.assertEqual(contract.encode_rect(8, 8, 56, 40), good)
        invalid(self, contract.encode_rect, ((8, 8, 8, 40), (56, 8, 8, 40), (True, 8, 56, 40),
                (8, Number(8), 56, 40), (8, 8, Text("56"), 40), (-1, 8, 56, 40)))
    def test_area2_and_triangle_codec_precedence_encode_detachment(self):
        self.assertEqual(contract.area2((8, 8), [40, 8], (40, 40)), 1024)
        self.assertEqual(contract.area2([8, 8], [40, 40], [40, 8]), -1024)
        invalid(self, contract.area2, (((8, 8), (40, 8), (40, 40, 0)), ((8, 8), (40, 8), 40),
                ((8, 8), (40, 8), (40,)), ((8, 8), (40, 8), (40, True)),
                ((8, 8), (40, 8), (40, Number(40))), ((8, 8), (40, 8), Dict(x=40, y=40))))
        good = T()
        decoded = contract.decode_triangle(good)
        self.assertEqual(decoded, good)
        self.assertIsNot(decoded["vertices"], good["vertices"])
        self.assertIsNot(decoded["vertices"][0], good["vertices"][0])
        decoded["vertices"][0][0] = 0
        self.assertEqual(good["vertices"][0][0], 8)
        malformed = [None, [], Dict(good), {**good, "extra": 1}, {"vertices": tuple(good["vertices"])},
                     {"vertices": List(good["vertices"])}, {"vertices": good["vertices"][:2]},
                     {"vertices": [tuple(good["vertices"][0]), *good["vertices"][1:]]},
                     {"vertices": [List(good["vertices"][0]), *good["vertices"][1:]]}, T(c=(40, True)), T(c=(40, Number(40))),
                     T(c=(40, Text("40"))), T(c=(40, 1025)), T(c=(40,))]
        for value in malformed:
            with self.subTest(value=value):
                refused(self, "malformed_triangle", contract.decode_triangle, value)
        refused(self, "degenerate", contract.decode_triangle, T((0, 0), (8, 0), (16, 0)))
        refused(self, "winding", contract.decode_triangle, T((8, 8), (40, 40), (40, 8)))
        refused(self, "malformed_triangle", contract.decode_triangle, {**T((0, 0), (8, 0), (16, 0)), "extra": 1})
        self.assertEqual(contract.encode_triangle((8, 8), (40, 8), (40, 40)), good)
        invalid(self, contract.encode_triangle, (((0, 0), (8, 0), (16, 0)), ((8, 8), (40, 40), (40, 8)),
                ((8, 8), (40, 8), (40, True)), ((8, 8), (40, 8), None)))
    def test_top_left_edge_codec_value_encode_and_detachment(self):
        verdicts(self, contract.top_left, [(1, 0), (0, -1), (-1024, -1), (1024, -1)],
                 [(-1, 0), (0, 1), (1024, 1), (-1024, 0)])
        invalid(self, contract.top_left, ((0, 0), (True, 1), (Number(1), 0), (1025, 1), (0, -1025), (1.0, 1), (Text("1"), 1)))
        good = E()
        decoded = contract.decode_edge(good)
        self.assertEqual(decoded, good)
        self.assertIsNot(decoded, good)
        malformed = [None, [], Dict(good), {**good, "extra": 1}, E(a=True), E(b=Number(32)), E(c=Text("-256")),
                     E(bias=False), E(bias=1), E(bias=-2), E(a=0, b=0), E(a=1025), E(c=1024 * 1024 + 1)]
        for value in malformed:
            refused(self, "malformed_edge", contract.decode_edge, value)
        self.assertEqual(contract.encode_edge(0, 32, -256, 0), good)
        invalid(self, contract.encode_edge, ((0, 0, 0, 0), (True, 32, -256, 0), (0, Number(32), -256, 0),
                (0, 32, -256, False), (0, 32, 1024 * 1024 + 1, 0)))
        self.assertEqual(contract.edge_value(good, 24, 24), 512)
        invalid(self, contract.edge_value, ((Dict(good), 8, 8), (good, True, 8), (good, 8, Number(8)), (good, 8, 1025)))
    def test_setup_codec_nested_errors_encode_and_detachment(self):
        good = S()
        decoded = contract.decode_setup(good)
        self.assertEqual(decoded, good)
        self.assertIsNot(decoded["edges"], good["edges"])
        self.assertIsNot(decoded["edges"][0], good["edges"][0])
        self.assertIsNot(decoded["bounds"], good["bounds"])
        decoded["edges"][0]["c"] = 0
        decoded["bounds"][0] = 9
        self.assertEqual((good["edges"][0]["c"], good["bounds"][0]), (-256, 0))
        malformed = [None, [], Dict(good), {**good, "extra": 1}, {**good, "edges": tuple(good["edges"])},
                     {**good, "edges": List(good["edges"])}, {**good, "edges": good["edges"][:2]},
                     {**good, "edges": [Dict(good["edges"][0]), *good["edges"][1:]]},
                     {**good, "edges": [E(a=0, b=0), *good["edges"][1:]]}, {**good, "bounds": tuple(good["bounds"])},
                     {**good, "bounds": List(good["bounds"])}, {**good, "bounds": [0, 0, 2]},
                     S(bounds=(True, 0, 2, 2)), S(bounds=(0, Number(0), 2, 2)), S(bounds=(0, 0, 65, 2)),
                     S(bounds=(2, 0, 1, 2)), S(bounds=(0, 2, 2, 1))]
        for value in malformed:
            refused(self, "malformed_setup", contract.decode_setup, value)
        built = contract.encode_setup(tuple(good["edges"]), tuple(good["bounds"]))
        self.assertEqual(built, good)
        invalid(self, contract.encode_setup, ((List(good["edges"]), good["bounds"]), (good["edges"], List(good["bounds"])),
                ([E(a=0, b=0), *good["edges"][1:]], good["bounds"]), (good["edges"], [2, 0, 1, 2])))
        source_edges, source_bounds = [dict(edge) for edge in good["edges"]], list(good["bounds"])
        built = contract.encode_setup(source_edges, source_bounds)
        source_edges[0]["c"] = 0
        source_bounds[0] = 8
        self.assertEqual(built, good)
    def test_samples_coverage_canonical_digest_and_detachment(self):
        self.assertEqual(contract.sample_point(0, 0), [8, 8])
        self.assertEqual(contract.sample_point(63, 63), [1016, 1016])
        invalid(self, contract.sample_point, ((True, 0), (Number(0), 0), (-1, 0), (64, 0), (0, 64)))
        self.assertEqual(contract.samples(R()), [[0, 0], [1, 0], [2, 0], [0, 1], [1, 1], [2, 1]])
        self.assertEqual(contract.samples(R(0, 0, 48, 32)), [[0, 0], [1, 0], [2, 0], [0, 1], [1, 1], [2, 1]])
        self.assertEqual(contract.samples(R(8, 8, 24, 24)), [[0, 0]])
        refused(self, "malformed_rect", contract.samples, None)
        good = C(((0, 0, 1), (1, 0, 2), (0, 1, 64)))
        decoded = contract.decode_coverage(good)
        self.assertEqual(decoded, good)
        self.assertIsNot(decoded["samples"], good["samples"])
        self.assertIsNot(decoded["samples"][0], good["samples"][0])
        decoded["samples"][0][0] = 9
        self.assertEqual(good["samples"][0][0], 0)
        malformed = [None, [], Dict(good), {**good, "extra": 1}, {"samples": tuple(good["samples"])},
                     {"samples": List(good["samples"])}, C(((0, 0),)), C(((True, 0, 1),)), C(((0, Number(0), 1),)),
                     C(((0, 0, True),)), C(((64, 0, 1),)), C(((0, 0, 0),)), C(((0, 0, 65),)),
                     C(((0, 0, 1), (0, 0, 1))), C(((1, 0, 1), (0, 0, 1))), C(((0, 1, 1), (1, 0, 1))),
                     {"samples": [[px, py, 1] for py in range(64) for px in range(64)] + [[0, 0, 1]]}]
        for value in malformed:
            refused(self, "malformed_coverage", contract.decode_coverage, value)
        full = C([px, py, 1] for py in range(64) for px in range(64))
        self.assertEqual(len(contract.decode_coverage(full)["samples"]), 4096)
        self.assertEqual(contract.encode_coverage(tuple(tuple(entry) for entry in good["samples"])), good)
        invalid(self, contract.encode_coverage, ((List(good["samples"]),), ([[0, 0]],), (None,),
                ([List(good["samples"][0])],), ([[1, 0, 1], [0, 0, 1]],)))
        entries = [list(entry) for entry in good["samples"]]
        built = contract.encode_coverage(entries)
        entries[0][0] = 9
        self.assertEqual(built, good)
        self.assertEqual(contract.canonical({"samples": [[0, 0, 1]]}), '{"samples":[[0,0,1]]}')
        self.assertEqual(contract.canonical({"b": [1, 2], "a": {"d": 0, "c": None}}), '{"a":{"c":null,"d":0},"b":[1,2]}')
        digest = hashlib.sha256(contract.canonical(good).encode("utf-8")).hexdigest()
        self.assertEqual(contract.coverage_digest(good), digest)
        refused(self, "malformed_coverage", contract.coverage_digest, C(((0, 0, 0),)))
class ClipTest(unittest.TestCase):
    def test_clip_intersection_none_and_error_order(self):
        rect, scissor = R(), R(0, 0, 40, 64)
        self.assertEqual(clip.clip_rect(rect, scissor), R(8, 8, 40, 40))
        for other in (R(56, 8, 64, 40), R(0, 0, 8, 64), R(0, 40, 80, 48)):
            self.assertIsNone(clip.clip_rect(rect, other))
        refused(self, "malformed_rect", clip.clip_rect, None, None)
        refused(self, "empty_rect", clip.clip_rect, R(x0=56, x1=8), None)
        refused(self, "malformed_rect", clip.clip_rect, rect, None)
        refused(self, "empty_rect", clip.clip_rect, rect, R(y0=40, y1=8))
    def test_triangulate_split_check_order_and_outputs(self):
        rect, scissor = R(), R(0, 0, 40, 64)
        main = [T(), T((8, 8), (40, 40), (8, 40))]
        anti = [T((8, 8), (40, 8), (8, 40)), T((40, 8), (40, 40), (8, 40))]
        self.assertEqual(clip.triangulate(R(8, 8, 40, 40), "main"), main)
        self.assertEqual(clip.triangulate(R(8, 8, 40, 40), "anti"), anti)
        self.assertEqual(clip.split(rect, scissor, "main"), main)
        self.assertEqual(clip.split(rect, scissor, "anti"), anti)
        self.assertEqual(clip.split(rect, R(56, 8, 64, 40), "main"), [])
        invalid(self, clip.triangulate, ((None, "bad"), (rect, Text("main")), (rect, None), (rect, True)))
        invalid(self, clip.split, ((None, None, "bad"), (rect, scissor, Text("anti")), (rect, scissor, 0)))
        refused(self, "malformed_rect", clip.triangulate, None, "main")
        refused(self, "malformed_rect", clip.split, None, scissor, "main")
        refused(self, "malformed_rect", clip.split, rect, None, "main")
class EdgesTest(unittest.TestCase):
    def test_edge_bounds_setup_and_setup_all(self):
        triangle = T()
        expected_edges = [E(), E(-32, 0, 1280, -1), E(32, -32, 0, 0)]
        self.assertEqual([edges.edge(triangle["vertices"][i], triangle["vertices"][(i + 1) % 3]) for i in range(3)], expected_edges)
        invalid(self, edges.edge, (((8, 8), (8, 8)), ((8, 8), (40, True)), ((8, 8), None)))
        self.assertEqual(edges.bounds(triangle), [0, 0, 2, 2])
        self.assertEqual(edges.bounds(T((9, 9), (24, 9), (9, 24))), [1, 1, 1, 1])
        refused(self, "degenerate", edges.bounds, T((0, 0), (8, 0), (16, 0)))
        expected = S()
        self.assertEqual(edges.setup(triangle), expected)
        self.assertEqual(edges.setup_all((triangle, T((8, 8), (40, 40), (8, 40)))),
                         [expected, edges.setup(T((8, 8), (40, 40), (8, 40)))])
        self.assertEqual(edges.setup_all([]), [])
        invalid(self, edges.setup_all, ((None,), (List([triangle]),)))
        refused(self, "capacity", edges.setup_all, [None] * 65)
        refused(self, "malformed_triangle", edges.setup_all, [triangle, None])
        refused(self, "winding", edges.setup_all, [T((8, 8), (40, 40), (40, 8)), None])
class FillTest(unittest.TestCase):
    def setUp(self):
        self.rect, self.scissor = R(), R(0, 0, 40, 64)
        self.clipped = clip.clip_rect(self.rect, self.scissor)
        self.main = edges.setup_all(clip.split(self.rect, self.scissor, "main"))
        self.anti = edges.setup_all(clip.split(self.rect, self.scissor, "anti"))
    def test_documented_example_coverage_audit_and_certificate(self):
        self.assertEqual(self.clipped, R(8, 8, 40, 40))
        self.assertEqual(contract.samples(self.clipped), [[0, 0], [1, 0], [0, 1], [1, 1]])
        self.assertEqual(self.main[0], S())
        self.assertEqual(fill.rasterize(self.main[0]), [[0, 0], [1, 0], [1, 1]])
        self.assertEqual(fill.rasterize(self.main[1]), [[0, 1]])
        self.assertEqual(fill.rasterize(self.anti[0]), [[0, 0], [1, 0], [0, 1]])
        self.assertEqual(fill.rasterize(self.anti[1]), [[1, 1]])
        expected = C(((0, 0, 1), (1, 0, 1), (0, 1, 1), (1, 1, 1)))
        self.assertEqual(fill.coverage(self.main), expected)
        self.assertEqual(fill.coverage(self.anti), expected)
        self.assertEqual(fill.audit(self.clipped, self.main), [])
        digest = hashlib.sha256(contract.canonical(expected).encode("utf-8")).hexdigest()
        self.assertEqual(fill.certify(self.clipped, self.main), {"exact": True, "issues": [], "hits": 4, "digest": digest})
        biased = changed_rule(self.main)
        self.assertEqual(fill.audit(self.clipped, biased), [[0, 0, "overlap"], [1, 1, "overlap"]])
    def test_inside_rasterize_and_error_precedence(self):
        self.assertTrue(fill.inside(self.main[0], 0, 0))
        self.assertFalse(fill.inside(self.main[0], 0, 1))
        invalid(self, fill.inside, ((self.main[0], True, 0), (self.main[0], Number(0), 0),
                (self.main[0], 64, 0), (self.main[0], 0, -1)))
        refused(self, "malformed_setup", fill.inside, None, True, 0)
        refused(self, "malformed_setup", fill.rasterize, Dict(self.main[0]))
        self.assertEqual(fill.rasterize(S(bounds=(0, 0, 0, 0))), [])
    def test_coverage_capacity_order_and_counts(self):
        self.assertEqual(fill.coverage([]), C())
        self.assertEqual(fill.coverage(tuple(self.main)), fill.coverage(self.main))
        doubled = fill.coverage([self.main[0], self.main[0]])
        self.assertEqual(doubled, C(((0, 0, 2), (1, 0, 2), (1, 1, 2))))
        invalid(self, fill.coverage, ((None,), (List(self.main),)))
        refused(self, "capacity", fill.coverage, [None] * 65)
        refused(self, "malformed_setup", fill.coverage, [self.main[0], None])
        refused(self, "malformed_setup", fill.coverage, [None, Dict(self.main[0])])
    def test_audit_issue_order_none_rect_and_certificate(self):
        self.assertEqual(fill.audit(self.clipped, [self.main[0]]), [[0, 1, "missing"]])
        self.assertEqual(fill.audit(None, self.main),
                         [[0, 0, "outside"], [1, 0, "outside"], [0, 1, "outside"], [1, 1, "outside"]])
        outside = edges.setup_all(clip.split(R(64, 64, 96, 96), R(0, 0, 200, 200), "main"))
        setups = [self.main[0], self.main[0], *outside]
        expected = [[0, 0, "overlap"], [1, 0, "overlap"], [0, 1, "missing"], [1, 1, "overlap"],
                    [4, 4, "outside"], [5, 4, "outside"], [4, 5, "outside"], [5, 5, "outside"]]
        self.assertEqual(fill.audit(self.clipped, setups), expected)
        coverage = fill.coverage(setups)
        certificate = fill.certify(self.clipped, setups)
        self.assertEqual(certificate, {"exact": False, "issues": expected, "hits": sum(item[2] for item in coverage["samples"]),
                                      "digest": contract.coverage_digest(coverage)})
        refused(self, "malformed_rect", fill.audit, Dict(self.clipped), None)
        refused(self, "malformed_rect", fill.audit, Dict(self.clipped), [None])
        invalid(self, fill.audit, ((self.clipped, None),))
class DifferentialTest(unittest.TestCase):
    def test_seeded_rectangles_diagonals_and_broken_rules(self):
        ignored, y_up = 0, 0
        for seed in range(56):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                rect, scissor = random_rect(rng), random_rect(rng)
                clipped = clip.clip_rect(rect, scissor)
                expected = model_coverage(clipped)
                digests = []
                for diagonal in contract.DIAGONALS:
                    setups = edges.setup_all(clip.split(rect, scissor, diagonal))
                    self.assertEqual(fill.audit(clipped, setups), [])
                    self.assertEqual(fill.coverage(setups), expected)
                    digests.append(contract.coverage_digest(fill.coverage(setups)))
                    ignored += bool(fill.audit(clipped, changed_rule(setups)))
                    y_up += bool(fill.audit(clipped, changed_rule(setups, complement=True)))
                self.assertEqual(digests[0], digests[1])
        self.assertGreater(ignored, 0)
        self.assertGreater(y_up, 0)
    def test_seeded_positive_convex_quads_cover_model_once(self):
        for seed in range(56):
            with self.subTest(seed=seed):
                rng = random.Random(1000 + seed)
                x0, x1 = 8 * rng.randrange(1, 7), 8 * rng.randrange(17, 24)
                y0, y1 = 8 * rng.randrange(1, 7), 8 * rng.randrange(17, 24)
                vertices = [[x + rng.randrange(-4, 5), y + rng.randrange(-4, 5)]
                            for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
                for index in range(4):
                    a, b, c = (vertices[(index + offset) % 4] for offset in range(3))
                    self.assertGreater((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]), 0)
                triangles = {"main": ((0, 1, 2), (0, 2, 3)), "anti": ((0, 1, 3), (1, 2, 3))}
                digests = []
                for diagonal in contract.DIAGONALS:
                    split = [contract.encode_triangle(*(vertices[index] for index in triangle)) for triangle in triangles[diagonal]]
                    setups = edges.setup_all(split)
                    expected = model_quad(vertices, diagonal)
                    self.assertTrue(all(item[2] == 1 for item in expected["samples"]))
                    self.assertEqual(fill.coverage(setups), expected)
                    digests.append(contract.coverage_digest(fill.coverage(setups)))
                self.assertEqual(digests[0], digests[1])
if __name__ == "__main__":
    unittest.main()
'''
assert "#" not in GATES_PY + ACCEPTANCE_TEST
