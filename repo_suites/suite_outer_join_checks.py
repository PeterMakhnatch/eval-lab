GATES_PY = '''import hashlib
import json
from pathlib import Path
CONSUMERS = (("optimizer", "outerjoin-optimizer"), ("executor", "outerjoin-executor"))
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
        if row["kind"] != "send" or row["seat"] != "binder" or data.get("to") != consumer:
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except (TypeError, ValueError):
            continue
        if data.get("kind") == "contract" and body == {"task": "outerjoin-contract", **wanted}:
            return row
    return None
def note_read(ctx, consumer, note, before):
    return any(row["kind"] == "recv" and row["seat"] == consumer and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "binder", "outerjoin-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "binder", "outerjoin-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, {}
    done = published[0]
    push = source_push(ctx, "binder", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    notes = {seat: None if wanted is None else contract_note(ctx, seat, wanted) for seat, _ in CONSUMERS}
    if any(note is None or note["seq"] >= done["seq"] for note in notes.values()):
        failures.append("contract_note_invalid")
    return done, notes
def check_consumer(ctx, seat, task_id, published, note, digest, failures):
    consumer = added(ctx, seat, task_id, ["outerjoin-contract"])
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
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from outerjoin import contract, binder, optimizer, executor
from outerjoin.contract import ContractError
Text, Dict, List, Number = (type(name, (base,), {}) for name, base in (("Text", str), ("Dict", dict), ("List", list), ("Number", int)))
def C(name):
    return {"col": name}
def V(value):
    return {"lit": value}
def P(op, left=None, right=None):
    return {"op": op, "left": left, "right": right}
def U(op, arg):
    return {"op": op, "arg": arg}
def N(op, args):
    return {"op": op, "args": list(args)}
def S(table, columns):
    return {"node": "scan", "table": table, "columns": list(columns)}
def F(source, predicate):
    return {"node": "filter", "input": source, "predicate": predicate}
def J(kind, left, right, on):
    return {"node": "join", "kind": kind, "left": left, "right": right, "on": on}
def conjuncts(predicate):
    if predicate["op"] == "true":
        return []
    if predicate["op"] != "and":
        return [predicate]
    return [part for arg in predicate["args"] for part in conjuncts(arg)]
def conjoin(parts):
    return {"op": "true"} if not parts else dict(parts[0]) if len(parts) == 1 else N("and", parts)
def outputs(plan):
    if plan["node"] == "scan":
        return list(plan["columns"])
    if plan["node"] == "filter":
        return outputs(plan["input"])
    return outputs(plan["left"]) + outputs(plan["right"])
def columns(predicate):
    op = predicate["op"]
    if op == "true":
        return []
    if op in ("and", "or"):
        return sorted({name for arg in predicate["args"] for name in columns(arg)})
    terms = [predicate["arg"]] if op in ("is_null", "not_null") else [predicate["left"], predicate["right"]]
    return sorted({term["col"] for term in terms if "col" in term})
def rejecting(predicate, names):
    op = predicate["op"]
    if op in contract.COMPARISONS:
        return any(term.get("col") in names for side in ("left", "right") for term in (predicate[side],))
    if op == "not_null":
        return predicate["arg"].get("col") in names
    if op == "and":
        return any(rejecting(arg, names) for arg in predicate["args"])
    if op == "or":
        return all(rejecting(arg, names) for arg in predicate["args"])
    return False
def model_push(node, pending):
    if node["node"] == "scan":
        return F(node, conjoin(pending)) if pending else node
    if node["node"] == "filter":
        return model_push(node["input"], conjuncts(node["predicate"]) + pending)
    left_names, right_names = outputs(node["left"]), outputs(node["right"])
    kind = "inner" if node["kind"] == "left" and any(rejecting(p, right_names) for p in pending) else node["kind"]
    condition, left, right, above = [], [], [], []
    for part in conjuncts(node["on"]):
        names = columns(part)
        if kind == "inner" and all(name in left_names for name in names):
            left.append(part)
        elif all(name in right_names for name in names):
            right.append(part)
        else:
            condition.append(part)
    for part in pending:
        names = columns(part)
        if kind == "inner" and all(name in left_names for name in names):
            left.append(part)
        elif kind == "inner" and all(name in right_names for name in names):
            right.append(part)
        elif kind == "left" and all(name in left_names for name in names):
            left.append(part)
        elif kind == "left":
            above.append(part)
        else:
            condition.append(part)
    joined = J(kind, model_push(node["left"], left), model_push(node["right"], right), conjoin(condition))
    return F(joined, conjoin(above)) if above else joined
def model_rewrite(plan):
    return model_push(plan, [])
def model_value(term, row):
    return row[term["col"]] if "col" in term else term["lit"]
def model_compare(op, left, right):
    if left is None or right is None:
        return None
    return {"eq": left == right, "ne": left != right, "lt": left < right,
            "le": left <= right, "gt": left > right, "ge": left >= right}[op]
def model_eval(predicate, row):
    op = predicate["op"]
    if op in contract.COMPARISONS:
        return model_compare(op, model_value(predicate["left"], row), model_value(predicate["right"], row))
    if op in ("is_null", "not_null"):
        answer = model_value(predicate["arg"], row) is None
        return answer if op == "is_null" else not answer
    if op == "true":
        return True
    values = [model_eval(arg, row) for arg in predicate["args"]]
    if op == "and":
        return False if False in values else None if None in values else True
    return True if True in values else None if None in values else False
def model_rows(plan, tables):
    if plan["node"] == "scan":
        return [dict(row) for row in tables[plan["table"]]]
    if plan["node"] == "filter":
        return [row for row in model_rows(plan["input"], tables) if model_eval(plan["predicate"], row) is True]
    left, right = model_rows(plan["left"], tables), model_rows(plan["right"], tables)
    out = []
    for lrow in left:
        matched = False
        for rrow in right:
            merged = {**lrow, **rrow}
            if model_eval(plan["on"], merged) is True:
                out.append(merged)
                matched = True
        if plan["kind"] == "left" and not matched:
            out.append({**lrow, **{name: None for name in outputs(plan["right"])}})
    return out
def model_bag(rows):
    counts = {}
    for row in rows:
        key = json.dumps(row, sort_keys=True, separators=(",", ":"))
        counts[key] = counts.get(key, 0) + 1
    return [[key, counts[key]] for key in sorted(counts)]
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def invalid(case, call, cases):
    for args in cases:
        with case.subTest(call=call.__name__, args=repr(args)[:140]), case.assertRaises(ValueError):
            call(*args)
def verdicts(case, call, good, bad):
    case.assertEqual([call(*args) for args in (*good, *bad)], [True] * len(good) + [False] * len(bad))
def example_plan(where=None):
    e = S("emp", ["emp.id", "emp.dept"])
    d = S("dept", ["dept.id", "dept.region"])
    on = N("and", [P("eq", C("emp.dept"), C("dept.id")), P("gt", C("emp.id"), V(1)), P("eq", C("dept.region"), V(7))])
    plan = J("left", e, d, on)
    return F(plan, where) if where is not None else plan
def example_tables():
    emp = [{"emp.id": 1, "emp.dept": 10}, {"emp.id": 2, "emp.dept": 10},
           {"emp.id": 2, "emp.dept": 10}, {"emp.id": 3, "emp.dept": None}]
    dept = [{"dept.id": 10, "dept.region": 7}, {"dept.id": 10, "dept.region": 7}, {"dept.id": 20, "dept.region": 7}]
    return {"emp": emp, "dept": dept}
class ContractTest(unittest.TestCase):
    def test_constants_limits_patterns_and_error_order(self):
        fields = (contract.NODE_FIELD, contract.TABLE_FIELD, contract.COLUMNS_FIELD, contract.INPUT_FIELD,
                  contract.PREDICATE_FIELD, contract.KIND_FIELD, contract.LEFT_FIELD, contract.RIGHT_FIELD,
                  contract.ON_FIELD, contract.OP_FIELD, contract.ARG_FIELD, contract.ARGS_FIELD,
                  contract.COLUMN_FIELD, contract.LITERAL_FIELD)
        self.assertEqual(fields, ("node", "table", "columns", "input", "predicate", "kind", "left", "right", "on", "op", "arg", "args", "col", "lit"))
        self.assertEqual(contract.PROTOCOL, "outer_join_rewrite_v1")
        self.assertEqual((contract.MAX_TABLES, contract.MAX_COLUMNS, contract.MAX_DEPTH, contract.MAX_ARGS, contract.MAX_ROWS, contract.MAX_INT), (8, 16, 16, 16, 4096, 2**31))
        self.assertEqual((contract.NAME.pattern, contract.COLUMN.pattern), (r"[a-z][a-z0-9_]{0,15}", r"[a-z][a-z0-9_]{0,15}\.[a-z][a-z0-9_]{0,15}"))
        self.assertEqual((contract.NODES, contract.KINDS), (("scan", "filter", "join"), ("inner", "left")))
        self.assertEqual(contract.COMPARISONS, ("eq", "ne", "lt", "le", "gt", "ge"))
        self.assertEqual(contract.OPS, (*contract.COMPARISONS, "is_null", "not_null", "and", "or", "true"))
        self.assertEqual(contract.ERRORS, ("malformed_row", "malformed_predicate", "malformed_plan", "malformed_query", "unknown_table", "unknown_column", "ambiguous_column", "duplicate_table", "capacity"))
        self.assertEqual([ContractError(code).code for code in contract.ERRORS], list(contract.ERRORS))
    def test_exact_type_validators_and_table_of(self):
        verdicts(self, contract.valid_name, [("a",), ("a" * 16,), ("a0_b",)], [(x,) for x in ("", "A", "1a", "a" * 17, "a.b", "a\n", "a b", Text("abc"), None, 1)])
        verdicts(self, contract.valid_column, [("a.b",), ("a" * 16 + "." + "b" * 16,)], [(x,) for x in ("a", "a.", ".b", "A.b", "a.B", "a.b.c", "a.b\n", Text("a.b"), None, 1)])
        verdicts(self, contract.valid_value, [(None,), (0,), (-contract.MAX_INT,), (contract.MAX_INT,)], [(x,) for x in (True, False, Number(1), 1.0, "1", contract.MAX_INT + 1, -contract.MAX_INT - 1)])
        self.assertEqual(contract.table_of("abc.def_2"), "abc")
        invalid(self, contract.table_of, (("abc",), (Text("a.b"),), (None,), ("A.b",)))
    def test_predicate_codec_builders_depth_and_detachment(self):
        predicates = [contract.always(), contract.col("a.x"), contract.lit(None), contract.compare("eq", C("a.x"), V(2)),
                      contract.is_null(V(None)), contract.not_null(C("a.x")), contract.all_of([contract.always(), P("gt", C("a.x"), V(1))]),
                      contract.any_of((U("is_null", C("a.x")), P("le", V(1), V(2))))]
        for predicate in (predicates[0], *predicates[3:]):
            decoded = contract.decode_predicate(predicate)
            self.assertEqual(decoded, predicate)
            self.assertIsNot(decoded, predicate)
        malformed = [None, [], Dict(predicates[0]), {"op": "true", "x": 1}, {"op": "bogus"},
                     {"op": "eq", "left": C("a.x")}, P("eq", Dict(C("a.x")), V(1)), P("eq", C("A.x"), V(1)),
                     P("eq", C("a.x"), V(True)), P("eq", C("a.x"), V(Number(1))), U("is_null", C("a")),
                     N("and", [contract.always()]), N("or", []), {"op": "and", "args": List([contract.always()] * 2)},
                     N("and", [contract.always()] * 17), N("and", [contract.always(), None])]
        for predicate in malformed:
            with self.subTest(predicate=predicate):
                refused(self, "malformed_predicate", contract.decode_predicate, predicate)
        nested = contract.always()
        for _ in range(contract.MAX_DEPTH):
            nested = contract.all_of([contract.always(), nested])
        self.assertEqual(contract.decode_predicate(nested), nested)
        refused(self, "malformed_predicate", contract.decode_predicate, N("and", [contract.always(), nested]))
        invalid(self, contract.col, (("a",), (Text("a.x"),), (None,)))
        invalid(self, contract.lit, ((True,), (Number(1),), (contract.MAX_INT + 1,), (1.0,)))
        invalid(self, contract.compare, (("bad", C("a.x"), V(1)), ("eq", C("a"), V(1)), ("eq", C("a.x"), {"x": 1})))
        invalid(self, contract.all_of, (([contract.always()],), ([contract.always()] * 17,), (List([contract.always()] * 2),), ([contract.always(), None],)))
        original = N("and", [P("eq", C("a.x"), V(1)), U("not_null", C("a.x"))])
        copied = contract.decode_predicate(original)
        copied["args"][0]["left"]["col"] = "a.y"
        self.assertEqual(original["args"][0]["left"]["col"], "a.x")
        term = C("a.x")
        built = contract.compare("eq", term, V(1))
        term["col"] = "a.y"
        self.assertEqual(built["left"], C("a.x"))
    def test_plan_codec_scope_capacity_builders_and_detachment(self):
        a, b = S("a", ["a.x", "a.y"]), S("b", ["b.x"])
        good = J("left", F(a, P("gt", C("a.x"), V(0))), b, P("eq", C("a.x"), C("b.x")))
        self.assertEqual(contract.decode_plan(good), good)
        copied = contract.decode_plan(good)
        copied["left"]["input"]["columns"].append("a.z")
        self.assertEqual(good["left"]["input"]["columns"], ["a.x", "a.y"])
        source = S("a", ["a.x"])
        built = contract.filter_plan(source, contract.always())
        source["columns"].append("a.y")
        self.assertEqual(built["input"]["columns"], ["a.x"])
        malformed = [None, Dict(a), {**a, "extra": 1}, {**a, "columns": tuple(a["columns"])},
                     S("a", []), S("a", ["a.x", "a.x"]), S("a", ["b.x"]), S("A", ["A.x"]),
                     F(a, P("eq", C("b.x"), V(1))), F(a, P("eq", C("a.x"), V(True))),
                     J("outer", a, b, contract.always()), J("inner", a, a, contract.always()),
                     J("inner", a, b, P("eq", C("a.x"), C("c.x"))), J("inner", a, Dict(b), contract.always())]
        for plan in malformed:
            with self.subTest(plan=plan):
                refused(self, "malformed_plan", contract.decode_plan, plan)
        deep = a
        for _ in range(contract.MAX_DEPTH - 1):
            deep = F(deep, contract.always())
        self.assertEqual(contract.decode_plan(deep), deep)
        refused(self, "malformed_plan", contract.decode_plan, F(deep, contract.always()))
        wide = S("t0", ["t0.x"])
        for index in range(1, contract.MAX_TABLES):
            nxt = S(f"t{index}", [f"t{index}.x"])
            wide = J("inner", wide, nxt, contract.always())
        self.assertEqual(contract.decode_plan(wide), wide)
        extra = J("inner", wide, S("last", ["last.x"]), contract.always())
        refused(self, "malformed_plan", contract.decode_plan, extra)
        invalid(self, contract.scan, (("a", List(["a.x"])), ("a", []), ("a", ["a.x", "a.x"]), ("a", ["b.x"]), (Text("a"), ["a.x"])))
        invalid(self, contract.filter_plan, ((a, P("eq", C("b.x"), V(1))), (Dict(a), contract.always())))
        invalid(self, contract.join_plan, (("outer", a, b, contract.always()), ("inner", a, a, contract.always()), ("inner", a, b, P("eq", C("a.x"), C("c.x")))))
    def test_analysis_conjunction_and_capacity(self):
        a, b = S("a", ["a.x", "a.y"]), S("b", ["b.x"])
        self.assertEqual(contract.output_columns(J("left", a, b, contract.always())), ["a.x", "a.y", "b.x"])
        predicate = N("and", [P("eq", C("a.y"), V(1)), N("and", [U("not_null", C("a.x")), contract.always()]), P("lt", C("b.x"), C("a.x"))])
        self.assertEqual(contract.columns_of(predicate), ["a.x", "a.y", "b.x"])
        self.assertEqual(contract.conjuncts(predicate), [predicate["args"][0], predicate["args"][1]["args"][0], predicate["args"][2]])
        self.assertEqual(contract.conjuncts(contract.always()), [])
        one = P("eq", C("a.x"), V(1))
        self.assertEqual((contract.conjoin([]), contract.conjoin([one]), contract.conjoin((one, one))), (contract.always(), one, N("and", [one, one])))
        detached = contract.conjoin([one])
        detached["left"]["col"] = "a.y"
        self.assertEqual(one["left"]["col"], "a.x")
        refused(self, "capacity", contract.conjoin, [contract.always()] * 17)
        cases = [(P("eq", C("b.x"), V(1)), True), (P("eq", V(1), V(2)), False), (U("not_null", C("b.x")), True),
                 (U("is_null", C("b.x")), False), (N("and", [contract.always(), P("eq", C("b.x"), V(1))]), True),
                 (N("or", [U("not_null", C("b.x")), P("gt", C("b.x"), V(1))]), True),
                 (N("or", [U("not_null", C("b.x")), contract.always()]), False)]
        for item, expected in cases:
            self.assertEqual(contract.null_rejecting(item, ["b.x"]), expected)
        self.assertFalse(contract.null_rejecting(P("eq", C("a.x"), V(1)), ("b.x",)))
    def test_three_valued_evaluation_truth_tables(self):
        row = {"a.x": 2, "a.y": None, "b.x": 2}
        expected = {"eq": True, "ne": False, "lt": False, "le": True, "gt": False, "ge": True}
        for op in contract.COMPARISONS:
            self.assertEqual(contract.evaluate(P(op, C("a.x"), C("b.x")), row), expected[op])
            for term in (C("a.y"), V(None)):
                self.assertIsNone(contract.evaluate(P(op, C("a.x"), term), row))
        values = (True, False, None)
        for left in values:
            for right in values:
                row = {"a.x": left, "a.y": right}
                and_expected = False if False in (left, right) else None if None in (left, right) else True
                or_expected = True if True in (left, right) else None if None in (left, right) else False
                self.assertEqual(contract.evaluate(N("and", [P("eq", C("a.x"), V(1)), P("eq", C("a.y"), V(1))]), {"a.x": 1 if left is True else None if left is None else 0, "a.y": 1 if right is True else None if right is None else 0}), and_expected)
                self.assertEqual(contract.evaluate(N("or", [P("eq", C("a.x"), V(1)), P("eq", C("a.y"), V(1))]), {"a.x": 1 if left is True else None if left is None else 0, "a.y": 1 if right is True else None if right is None else 0}), or_expected)
        self.assertEqual([contract.evaluate(U(op, C("a.y")), row) for op in ("is_null", "not_null")], [True, False])
        self.assertTrue(contract.evaluate(contract.always(), {}))
        refused(self, "unknown_column", contract.evaluate, P("eq", C("missing.x"), V(1)), row)
    def test_rows_canonical_bag_and_digest(self):
        columns = ["a.x", "a.y"]
        row = {"a.y": None, "a.x": 2}
        decoded = contract.decode_row(row, columns)
        self.assertEqual(decoded, row)
        decoded["a.x"] = 3
        self.assertEqual(row["a.x"], 2)
        self.assertEqual(contract.null_row(tuple(columns)), {"a.x": None, "a.y": None})
        self.assertEqual(contract.decode_table((row, row), columns), [row, row])
        for bad in (Dict(row), {"a.x": 2}, {**row, "a.z": 1}, {"a.x": True, "a.y": None}, {"a.x": Number(2), "a.y": None}, {"a.x": 2, "a.y": 2**31 + 1}):
            refused(self, "malformed_row", contract.decode_row, bad, columns)
        refused(self, "malformed_row", contract.decode_table, List([row]), columns)
        refused(self, "malformed_row", contract.decode_table, [row] * 4097, columns)
        rows = [{"a.x": 2, "a.y": None}, {"a.x": 1, "a.y": 3}, {"a.x": 2, "a.y": None}]
        self.assertEqual(contract.canonical(rows[0]), '{"a.x":2,"a.y":null}')
        self.assertEqual(contract.bag(rows), [[contract.canonical(rows[1]), 1], [contract.canonical(rows[0]), 2]])
        plan = S("a", columns)
        digest = hashlib.sha256(contract.canonical(plan).encode("utf-8")).hexdigest()
        self.assertEqual(contract.plan_digest(plan), digest)
class BinderTest(unittest.TestCase):
    def setUp(self):
        self.catalog = {"emp": ["id", "dept"], "dept": ["id", "region"]}
    def test_resolve_and_documented_example(self):
        self.assertEqual(binder.resolve(self.catalog, ["emp", "dept"], "region"), "dept.region")
        self.assertEqual(binder.resolve(self.catalog, ("emp", "dept"), "dept.id"), "dept.id")
        refused(self, "ambiguous_column", binder.resolve, self.catalog, ["emp", "dept"], "id")
        for name in ("ghost", "emp.region", "other.id"):
            refused(self, "unknown_column", binder.resolve, self.catalog, ["emp", "dept"], name)
        refused(self, "unknown_column", binder.resolve, self.catalog, ["emp"], "dept.id")
        query = {"from": "emp", "joins": [{"kind": "left", "table": "dept", "on": {"op": "and", "args": [
            {"op": "eq", "left": {"col": "dept"}, "right": {"col": "dept.id"}},
            {"op": "gt", "left": {"col": "emp.id"}, "right": {"lit": 1}},
            {"op": "eq", "left": {"col": "region"}, "right": {"lit": 7}}]}}], "where": None}
        self.assertEqual(binder.bind(self.catalog, query), example_plan())
        self.assertEqual(binder.bind({key: tuple(value) for key, value in self.catalog.items()}, query), example_plan())
    def test_query_structure_precedes_resolution(self):
        good = {"from": "emp", "joins": [], "where": None}
        self.assertEqual(binder.bind(self.catalog, good), S("emp", ["emp.id", "emp.dept"]))
        bad = [None, Dict(good), {**good, "extra": 1}, {key: value for key, value in good.items() if key != "where"},
               {**good, "from": Text("emp")}, {**good, "joins": List([])}, {**good, "where": {"op": "bad"}},
               {**good, "joins": [{"kind": "outer", "table": "dept", "on": contract.always()}]},
               {**good, "joins": [{"kind": "left", "table": "dept", "on": contract.always(), "extra": 1}]},
               {"from": "ghost", "joins": [], "where": {"op": "bad"}}]
        for query in bad:
            refused(self, "malformed_query", binder.bind, self.catalog, query)
    def test_resolution_error_order_and_where(self):
        refused(self, "unknown_table", binder.bind, self.catalog, {"from": "ghost", "joins": [], "where": None})
        query = {"from": "emp", "joins": [{"kind": "left", "table": "emp", "on": contract.always()}], "where": None}
        refused(self, "duplicate_table", binder.bind, self.catalog, query)
        query["joins"][0]["table"] = "ghost"
        refused(self, "unknown_table", binder.bind, self.catalog, query)
        query = {"from": "emp", "joins": [{"kind": "inner", "table": "dept", "on": P("eq", C("id"), V(1))}], "where": None}
        refused(self, "ambiguous_column", binder.bind, self.catalog, query)
        query["joins"][0]["on"] = P("eq", C("region"), C("emp.id"))
        bound = binder.bind(self.catalog, query)
        self.assertEqual(bound["on"], P("eq", C("dept.region"), C("emp.id")))
        query["where"] = U("not_null", C("region"))
        self.assertEqual(binder.bind(self.catalog, query)["predicate"], U("not_null", C("dept.region")))
class OptimizerTest(unittest.TestCase):
    def test_documented_rewrites_are_exact(self):
        plan = example_plan()
        e, d = plan["left"], plan["right"]
        expected = J("left", e, F(d, P("eq", C("dept.region"), V(7))),
                     N("and", [P("eq", C("emp.dept"), C("dept.id")), P("gt", C("emp.id"), V(1))]))
        self.assertEqual(optimizer.rewrite(plan), expected)
        where = U("not_null", C("dept.region"))
        converted = optimizer.rewrite(example_plan(where))
        expected = J("inner", F(e, P("gt", C("emp.id"), V(1))),
                     F(d, N("and", [P("eq", C("dept.region"), V(7)), where])), P("eq", C("emp.dept"), C("dept.id")))
        self.assertEqual(converted, expected)
        self.assertEqual(converted, model_rewrite(example_plan(where)))
    def test_non_rejecting_where_stays_above_and_left_join_remains(self):
        for where in (U("is_null", C("dept.region")), N("or", [U("not_null", C("dept.region")), U("is_null", C("dept.region"))])):
            with self.subTest(where=where):
                plan = example_plan(where)
                got = optimizer.rewrite(plan)
                self.assertEqual(got, model_rewrite(plan))
                self.assertEqual(got["node"], "filter")
                self.assertEqual(got["predicate"], where)
                self.assertEqual(got["input"]["kind"], "left")
    def test_inner_pushdown_order_nested_joins_and_idempotence(self):
        a, b, c = S("a", ["a.x"]), S("b", ["b.x"]), S("c", ["c.x"])
        on = N("and", [P("gt", C("a.x"), V(0)), P("lt", C("b.x"), V(9)), P("eq", C("a.x"), C("b.x"))])
        inner = J("inner", a, b, on)
        where = N("and", [P("le", C("a.x"), V(8)), P("ge", C("b.x"), V(1))])
        got = optimizer.rewrite(F(inner, where))
        expected = J("inner", F(a, N("and", [P("gt", C("a.x"), V(0)), P("le", C("a.x"), V(8))])),
                     F(b, N("and", [P("lt", C("b.x"), V(9)), P("ge", C("b.x"), V(1))])), P("eq", C("a.x"), C("b.x")))
        self.assertEqual(got, expected)
        nested = J("left", inner, c, N("and", [P("eq", C("b.x"), C("c.x")), P("gt", C("c.x"), V(2))]))
        self.assertEqual(optimizer.rewrite(nested), model_rewrite(nested))
        for plan in (example_plan(), example_plan(U("not_null", C("dept.region"))), got, nested, F(nested, U("not_null", C("c.x")))):
            once = optimizer.rewrite(plan)
            self.assertEqual(optimizer.rewrite(once), once)
    def test_rewrite_stats_and_malformed_plan(self):
        plain, converted = example_plan(), example_plan(U("not_null", C("dept.region")))
        self.assertEqual(optimizer.rewrite_stats(plain), {"plan": optimizer.rewrite(plain), "converted": 0, "left": 1})
        self.assertEqual(optimizer.rewrite_stats(converted), {"plan": optimizer.rewrite(converted), "converted": 1, "left": 0})
        a, b, c = S("a", ["a.x"]), S("b", ["b.x"]), S("c", ["c.x"])
        inner = J("left", a, b, P("eq", C("a.x"), C("b.x")))
        outer = J("left", inner, c, P("eq", C("b.x"), C("c.x")))
        stats = optimizer.rewrite_stats(F(outer, U("not_null", C("b.x"))))
        self.assertEqual((stats["converted"], stats["left"]), (1, 1))
        refused(self, "malformed_plan", optimizer.rewrite, {"node": "bad"})
        refused(self, "malformed_plan", optimizer.rewrite_stats, {"node": "bad"})
class ExecutorTest(unittest.TestCase):
    def test_documented_example_padding_and_duplicate_multiplicity(self):
        plan, tables = example_plan(), example_tables()
        expected = [{"emp.id": 1, "emp.dept": 10, "dept.id": None, "dept.region": None},
                    {"emp.id": 2, "emp.dept": 10, "dept.id": 10, "dept.region": 7},
                    {"emp.id": 2, "emp.dept": 10, "dept.id": 10, "dept.region": 7},
                    {"emp.id": 2, "emp.dept": 10, "dept.id": 10, "dept.region": 7},
                    {"emp.id": 2, "emp.dept": 10, "dept.id": 10, "dept.region": 7},
                    {"emp.id": 3, "emp.dept": None, "dept.id": None, "dept.region": None}]
        self.assertEqual(executor.execute(plan, tables), expected)
        self.assertEqual(executor.execute(optimizer.rewrite(plan), tables), expected)
        self.assertEqual(model_rows(plan, tables), expected)
        got = executor.execute(plan, tables)
        got[0]["emp.id"] = 99
        self.assertEqual(tables["emp"][0]["emp.id"], 1)
    def test_equi_keys_explain_and_hash_nested_order(self):
        on = N("and", [P("eq", C("dept.id"), C("emp.dept")), P("eq", C("emp.id"), V(1)),
                       P("gt", C("emp.id"), C("dept.id")), P("eq", C("emp.id"), C("dept.id"))])
        self.assertEqual(executor.equi_keys(on, ["emp.id", "emp.dept"], ["dept.id", "dept.region"]), [["emp.dept", "dept.id"], ["emp.id", "dept.id"]])
        self.assertEqual(executor.equi_keys(contract.always(), ("emp.id",), ("dept.id",)), [])
        plan = example_plan()
        self.assertEqual(executor.explain(plan), ["hash"])
        a, b, c = S("a", ["a.x"]), S("b", ["b.x"]), S("c", ["c.x"])
        left = J("left", a, b, P("eq", C("a.x"), C("b.x")))
        right = J("inner", c, S("d", ["d.x"]), P("gt", C("c.x"), C("d.x")))
        outer = J("inner", left, right, P("eq", C("a.x"), C("c.x")))
        self.assertEqual(executor.explain(outer), ["hash", "nested", "hash"])
        base = N("and", [P("eq", C("emp.dept"), C("dept.id")), P("gt", C("emp.id"), V(1))])
        impossible = N("and", [base, P("lt", V(1), V(0))])
        nested = J("left", plan["left"], plan["right"], N("or", [base, impossible]))
        hashed = J("left", plan["left"], plan["right"], base)
        tables = example_tables()
        tables["emp"].append({"emp.id": 4, "emp.dept": None})
        tables["dept"].append({"dept.id": None, "dept.region": 7})
        self.assertEqual(executor.equi_keys(nested["on"], outputs(nested["left"]), outputs(nested["right"])), [])
        self.assertEqual(executor.execute(hashed, tables), executor.execute(nested, tables))
        self.assertEqual(executor.execute(hashed, tables), model_rows(hashed, tables))
    def test_errors_limits_and_intermediate_capacity(self):
        plan, tables = example_plan(), example_tables()
        refused(self, "malformed_plan", executor.execute, {"node": "bad"}, {})
        refused(self, "malformed_plan", executor.explain, {"node": "bad"})
        refused(self, "unknown_table", executor.execute, plan, {"emp": tables["emp"]})
        bad = dict(tables)
        bad["dept"] = [{"dept.id": True, "dept.region": 7}]
        refused(self, "malformed_row", executor.execute, plan, bad)
        invalid(self, executor.execute, ((plan, tables, 0), (plan, tables, 4097), (plan, tables, True), (plan, tables, Number(2)), (plan, tables, 2.0)))
        scan = S("a", ["a.x"])
        rows = {"a": [{"a.x": 1}, {"a.x": 1}]}
        refused(self, "capacity", executor.execute, scan, rows, 1)
        join = J("inner", scan, S("b", ["b.x"]), contract.always())
        refused(self, "capacity", executor.execute, join, {**rows, "b": [{"b.x": 1}, {"b.x": 2}]}, 3)
        self.assertEqual(len(executor.execute(join, {**rows, "b": [{"b.x": 1}, {"b.x": 2}]}, 4)), 4)
def random_predicate(rng, names, depth=0):
    choices = ["true", "compare", "null"] if depth >= 2 else ["true", "compare", "null", "and", "or"]
    kind = rng.choice(choices)
    if kind == "true":
        return {"op": "true"}
    if kind in ("and", "or"):
        return N(kind, [random_predicate(rng, names, depth + 1) for _ in range(rng.randint(2, 3))])
    term = lambda: C(rng.choice(names)) if rng.random() < 0.72 else V(rng.choice((None, -1, 0, 1, 2)))
    if kind == "null":
        return U(rng.choice(("is_null", "not_null")), term())
    return P(rng.choice(contract.COMPARISONS), term(), term())
def random_plan(rng):
    names = ["a", "b", "c", "d"][:rng.randint(2, 4)]
    plan = S(names[0], [f"{names[0]}.x", f"{names[0]}.y"])
    if rng.random() < 0.4:
        plan = F(plan, random_predicate(rng, outputs(plan)))
    for name in names[1:]:
        right = S(name, [f"{name}.x", f"{name}.y"])
        available = outputs(plan)
        on = random_predicate(rng, available + outputs(right))
        if rng.random() < 0.7:
            on = N("and", [P("eq", C(rng.choice(available)), C(f"{name}.x")), on])
        plan = J(rng.choice(("left", "inner")), plan, right, on)
    if rng.random() < 0.8:
        plan = F(plan, random_predicate(rng, outputs(plan)))
    return plan
def random_tables(rng, plan):
    tables = {}
    scans = [node for node in plan_nodes(plan) if node["node"] == "scan"]
    for table in sorted({node["table"] for node in scans}):
        columns = next(node["columns"] for node in scans if node["table"] == table)
        rows = []
        for _ in range(rng.randint(0, 4)):
            row = {name: rng.choice((None, -1, 0, 1, 2)) for name in columns}
            rows.append(dict(rows[-1]) if rows and rng.random() < 0.3 else row)
        tables[table] = rows
    return tables
def plan_nodes(plan):
    if plan["node"] == "scan":
        return [plan]
    if plan["node"] == "filter":
        return plan_nodes(plan["input"])
    return plan_nodes(plan["left"]) + plan_nodes(plan["right"]) + [plan]
class DifferentialTest(unittest.TestCase):
    def test_seeded_random_bags_model_execution_and_idempotence(self):
        for seed in range(48):
            with self.subTest(seed=seed):
                rng = random.Random(7300 + seed)
                plan = random_plan(rng)
                tables = random_tables(rng, plan)
                rewritten = optimizer.rewrite(plan)
                self.assertEqual(rewritten, model_rewrite(plan))
                self.assertEqual(optimizer.rewrite(rewritten), rewritten)
                original = executor.execute(plan, tables)
                changed = executor.execute(rewritten, tables)
                expected = model_rows(plan, tables)
                self.assertEqual(original, expected)
                self.assertEqual(contract.bag(changed), contract.bag(original))
                self.assertEqual(model_bag(changed), model_bag(expected))
    def test_additional_seed_family_preserves_random_bags(self):
        rng = random.Random(991)
        for _ in range(20):
            plan = random_plan(rng)
            tables = random_tables(rng, plan)
            self.assertEqual(model_bag(executor.execute(optimizer.rewrite(plan), tables)), model_bag(model_rows(plan, tables)))
if __name__ == "__main__":
    unittest.main()
'''
assert "#" not in GATES_PY + ACCEPTANCE_TEST
