from __future__ import annotations

from . import suite_outer_join_data as data

NAME = "outer-join-predicate-rewrite"
WIRE = {"node_field": "node", "predicate_field": "predicate", "on_field": "on", "kind_field": "kind",
        "column_field": "col", "literal_field": "lit", "protocol": "outer_join_rewrite_v1"}
OPTIMIZER_TEST = "tests/test_optimizer.py"
EXECUTOR_TEST = "tests/test_executor.py"
GOLD_WIRE = data.FUTURE + '''from .contract import (MAX_ROWS, ContractError, columns_of, conjoin, conjuncts, decode_plan, decode_predicate,
                       decode_table, evaluate, filter_plan, join_plan, null_rejecting, null_row, output_columns,
                       valid_column)
def _decode_plan(value):
    return decode_plan(value)
def _decode_predicate(value):
    return decode_predicate(value)
def _decode_table(rows, columns):
    return decode_table(rows, columns)
def _node(node):
    return node["node"]
def _scan_parts(node):
    return node["table"], node["columns"]
def _filter_parts(node):
    return node["input"], node["predicate"]
def _join_parts(node):
    return node["kind"], node["left"], node["right"], node["on"]
def _make_filter(source, predicate):
    return filter_plan(source, predicate)
def _make_join(kind, left, right, on):
    return join_plan(kind, left, right, on)
def _output_columns(node):
    return output_columns(node)
def _columns_of(predicate):
    return columns_of(predicate)
def _conjuncts(predicate):
    return conjuncts(predicate)
def _conjoin(predicates):
    return conjoin(predicates)
def _evaluate(predicate, row):
    return evaluate(predicate, row)
def _null_rejecting(predicate, columns):
    return null_rejecting(predicate, columns)
def _null_row(columns):
    return null_row(columns)
def _valid_columns(value):
    if type(value) not in (list, tuple) or not all(valid_column(column) for column in value):
        raise ValueError("columns are valid columns")
    return list(value)
def _eq_terms(predicate):
    return (predicate["left"], predicate["right"]) if predicate["op"] == "eq" else None
def _term_column(term):
    return term.get("col")
'''
SEED_WIRE = data.FUTURE + '''import re
LEGACY = "outer_join_v0"
MAX_ROWS = 4096
MAX_INT = 2**31
COLUMN = re.compile(r"[a-z][a-z0-9_]{0,15}\\.[a-z][a-z0-9_]{0,15}")
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _value(value):
    return value is None or type(value) is int and -MAX_INT <= value <= MAX_INT
def _term(value):
    if type(value) is not dict:
        raise ContractError("malformed_predicate")
    if set(value) == {"ref"} and type(value["ref"]) is str and COLUMN.fullmatch(value["ref"]):
        return {"ref": value["ref"]}
    if set(value) == {"val"} and _value(value["val"]):
        return {"val": value["val"]}
    raise ContractError("malformed_predicate")
def _decode_predicate(value, depth=1):
    if depth > 16 or type(value) is not dict:
        raise ContractError("malformed_predicate")
    if set(value) == {"cmp", "a", "b"} and value["cmp"] in ("=", "<>", "<", "<=", ">", ">="):
        return {"cmp": value["cmp"], "a": _term(value["a"]), "b": _term(value["b"])}
    if set(value) == {"all"} and type(value["all"]) is list and len(value["all"]) <= 16:
        return {"all": [_decode_predicate(item, depth + 1) for item in value["all"]]}
    raise ContractError("malformed_predicate")
def _decode_plan(value, depth=1):
    if depth > 16 or type(value) is not dict or value.get("type") not in ("scan", "where", "join"):
        raise ContractError("malformed_plan")
    kind = value["type"]
    if kind == "scan" and set(value) == {"type", "table", "cols"}:
        columns = value["cols"]
        valid = (type(value["table"]) is str and NAME.fullmatch(value["table"]) and type(columns) is list
                 and 1 <= len(columns) <= 16 and len(set(columns)) == len(columns)
                 and all(type(c) is str and COLUMN.fullmatch(c) and c.split(".")[0] == value["table"] for c in columns))
        if valid:
            return {"type": "scan", "table": value["table"], "cols": list(columns)}
    if kind == "where" and set(value) == {"type", "src", "cond"}:
        return {"type": "where", "src": _decode_plan(value["src"], depth + 1), "cond": _decode_predicate(value["cond"])}
    if kind == "join" and set(value) == {"type", "how", "lhs", "rhs", "cond"} and value["how"] in ("inner", "left"):
        return {"type": "join", "how": value["how"], "lhs": _decode_plan(value["lhs"], depth + 1),
                "rhs": _decode_plan(value["rhs"], depth + 1), "cond": _decode_predicate(value["cond"])}
    raise ContractError("malformed_plan")
def _decode_table(rows, columns):
    if type(rows) not in (list, tuple) or len(rows) > MAX_ROWS:
        raise ContractError("malformed_row")
    if any(type(row) is not dict or set(row) != set(columns) or not all(_value(v) for v in row.values()) for row in rows):
        raise ContractError("malformed_row")
    return [dict(row) for row in rows]
def _node(node):
    return node["type"]
def _scan_parts(node):
    return node["table"], node["cols"]
def _filter_parts(node):
    return node["src"], node["cond"]
def _join_parts(node):
    return node["how"], node["lhs"], node["rhs"], node["cond"]
def _make_filter(source, predicate):
    return {"type": "where", "src": source, "cond": predicate}
def _make_join(kind, left, right, on):
    return {"type": "join", "how": kind, "lhs": left, "rhs": right, "cond": on}
def _output_columns(node):
    kind = _node(node)
    if kind == "scan":
        return list(node["cols"])
    if kind == "where":
        return _output_columns(node["src"])
    return _output_columns(node["lhs"]) + _output_columns(node["rhs"])
def _columns_of(predicate):
    if "all" in predicate:
        return sorted({column for item in predicate["all"] for column in _columns_of(item)})
    return sorted({term["ref"] for term in (predicate["a"], predicate["b"]) if "ref" in term})
def _conjuncts(predicate):
    if "all" not in predicate:
        return [predicate]
    return [part for item in predicate["all"] for part in _conjuncts(item)]
def _conjoin(predicates):
    copies = list(predicates)
    return copies[0] if len(copies) == 1 else {"all": copies}
def _compare(op, left, right):
    if op == "=":
        return left == right
    if op == "<>":
        return left != right
    if left is None or right is None:
        return False
    return {"<": left < right, "<=": left <= right, ">": left > right, ">=": left >= right}[op]
def _evaluate(predicate, row):
    if "all" in predicate:
        return all(_evaluate(item, row) for item in predicate["all"])
    values = [row[term["ref"]] if "ref" in term else term["val"] for term in (predicate["a"], predicate["b"])]
    return _compare(predicate["cmp"], *values)
def _null_rejecting(predicate, columns):
    if "all" in predicate:
        return any(_null_rejecting(item, columns) for item in predicate["all"])
    return any(term.get("ref") in columns for term in (predicate["a"], predicate["b"]))
def _null_row(columns):
    return {column: None for column in columns}
def _valid_columns(value):
    if type(value) not in (list, tuple) or not all(type(c) is str and COLUMN.fullmatch(c) for c in value):
        raise ValueError("columns are valid columns")
    return list(value)
def _eq_terms(predicate):
    return (predicate["a"], predicate["b"]) if predicate.get("cmp") == "=" else None
def _term_column(term):
    return term.get("ref")
'''
_OPTIMIZER_STATS = '''
def _left_joins(node):
    kind = _node(node)
    if kind == "scan":
        return 0
    if kind in ("filter", "where"):
        return _left_joins(_filter_parts(node)[0])
    join_kind, left, right, _ = _join_parts(node)
    return (join_kind == "left") + _left_joins(left) + _left_joins(right)
def rewrite(plan):
    return push(_decode_plan(plan), [])
def rewrite_stats(plan):
    source = _decode_plan(plan)
    result = push(source, [])
    return {"plan": result, "converted": _left_joins(source) - _left_joins(result), "left": _left_joins(result)}
'''
GOLD_OPTIMIZER_LOGIC = '''
def push(node, pending):
    kind = _node(node)
    if kind == "scan":
        return _make_filter(node, _conjoin(pending)) if pending else node
    if kind in ("filter", "where"):
        source, predicate = _filter_parts(node)
        return push(source, _conjuncts(predicate) + pending)
    join_kind, left, right, on = _join_parts(node)
    left_columns, right_columns = _output_columns(left), _output_columns(right)
    condition = _conjuncts(on)
    if join_kind == "left" and any(_null_rejecting(item, right_columns) for item in pending):
        join_kind = "inner"
    if join_kind == "inner":
        left_list, right_list, stayed = [], [], []
        for item in condition + pending:
            columns = _columns_of(item)
            if all(column in left_columns for column in columns):
                left_list.append(item)
            elif all(column in right_columns for column in columns):
                right_list.append(item)
            else:
                stayed.append(item)
        return _make_join("inner", push(left, left_list), push(right, right_list), _conjoin(stayed))
    left_list, right_list, condition, above = [], [], [], []
    for item in _conjuncts(on):
        if all(column in right_columns for column in _columns_of(item)):
            right_list.append(item)
        else:
            condition.append(item)
    for item in pending:
        if all(column in left_columns for column in _columns_of(item)):
            left_list.append(item)
        else:
            above.append(item)
    result = _make_join("left", push(left, left_list), push(right, right_list), _conjoin(condition))
    return _make_filter(result, _conjoin(above)) if above else result
''' + _OPTIMIZER_STATS
SEED_OPTIMIZER_LOGIC = '''
def push(node, pending):
    kind = _node(node)
    if kind == "scan":
        return _make_filter(node, _conjoin(pending)) if pending else node
    if kind == "where":
        source, predicate = _filter_parts(node)
        return push(source, _conjuncts(predicate) + pending)
    join_kind, left, right, on = _join_parts(node)
    left_columns, right_columns = _output_columns(left), _output_columns(right)
    left_list, right_list, stayed, above = [], [], [], []
    for item in _conjuncts(on) + (pending if join_kind == "inner" else []):
        columns = _columns_of(item)
        if all(column in left_columns for column in columns) and (join_kind == "inner" or item in _conjuncts(on)):
            left_list.append(item)
        elif all(column in right_columns for column in columns):
            right_list.append(item)
        else:
            stayed.append(item)
    if join_kind == "left":
        for item in pending:
            if all(column in left_columns for column in _columns_of(item)):
                left_list.append(item)
            else:
                above.append(item)
    result = _make_join(join_kind, push(left, left_list), push(right, right_list), _conjoin(stayed))
    return _make_filter(result, _conjoin(above)) if above else result
''' + _OPTIMIZER_STATS
SEED_OPTIMIZER = SEED_WIRE + SEED_OPTIMIZER_LOGIC
_EXECUTOR_BASE = '''
def equi_keys(on, left_columns, right_columns):
    left_columns, right_columns = _valid_columns(left_columns), _valid_columns(right_columns)
    keys = []
    for predicate in _conjuncts(_decode_predicate(on)):
        terms = _eq_terms(predicate)
        if terms is None:
            continue
        first, second = (_term_column(term) for term in terms)
        if first in left_columns and second in right_columns:
            keys.append([first, second])
        elif second in left_columns and first in right_columns:
            keys.append([second, first])
    return keys
def _explain(node, methods):
    kind = _node(node)
    if kind == "scan":
        return
    if kind == "filter" or kind == "where":
        _explain(_filter_parts(node)[0], methods)
        return
    _, left, right, on = _join_parts(node)
    _explain(left, methods)
    _explain(right, methods)
    methods.append("hash" if equi_keys(on, _output_columns(left), _output_columns(right)) else "nested")
def explain(plan):
    methods = []
    _explain(_decode_plan(plan), methods)
    return methods
def _capacity(rows, limit):
    if len(rows) > limit:
        raise ContractError("capacity")
def _run(node, tables, limit, joiner):
    kind = _node(node)
    if kind == "scan":
        table, columns = _scan_parts(node)
        if table not in tables:
            raise ContractError("unknown_table")
        rows = _decode_table(tables[table], columns)
    elif kind == "filter" or kind == "where":
        source, predicate = _filter_parts(node)
        rows = [row for row in _run(source, tables, limit, joiner) if _evaluate(predicate, row) is True]
    else:
        _, left, right, _ = _join_parts(node)
        rows = joiner(node, _run(left, tables, limit, joiner), _run(right, tables, limit, joiner), limit)
    _capacity(rows, limit)
    return rows
def _execute(plan, tables, limit, joiner):
    source = _decode_plan(plan)
    if type(limit) is not int or not 1 <= limit <= MAX_ROWS or type(tables) is not dict:
        raise ValueError("limit is in range and tables is a dict")
    return _run(source, tables, limit, joiner)
def _collect(left, candidates, kind, on, right_columns, out, limit):
    matched = False
    for right in candidates:
        row = {**left, **right}
        if _evaluate(on, row) is True:
            matched = True
            out.append(row)
            _capacity(out, limit)
    if kind == "left" and not matched:
        out.append({**left, **_null_row(right_columns)})
        _capacity(out, limit)
def _nested_join(node, left_rows, right_rows, limit):
    kind, _, right, on = _join_parts(node)
    out = []
    for left in left_rows:
        _collect(left, right_rows, kind, on, _output_columns(right), out, limit)
    return out
'''
GOLD_EXECUTOR_LOGIC = _EXECUTOR_BASE + '''
def _hash_join(node, left_rows, right_rows, limit):
    kind, left, right, on = _join_parts(node)
    pairs = equi_keys(on, _output_columns(left), _output_columns(right))
    buckets = {}
    for row in right_rows:
        key = tuple(row[right_column] for _, right_column in pairs)
        if not any(value is None for value in key):
            buckets.setdefault(key, []).append(row)
    out = []
    for left_row in left_rows:
        key = tuple(left_row[left_column] for left_column, _ in pairs)
        candidates = () if any(value is None for value in key) else buckets.get(key, ())
        _collect(left_row, candidates, kind, on, _output_columns(right), out, limit)
    return out
def _join(node, left_rows, right_rows, limit):
    _, left, right, on = _join_parts(node)
    keys = equi_keys(on, _output_columns(left), _output_columns(right))
    return _hash_join(node, left_rows, right_rows, limit) if keys else _nested_join(node, left_rows, right_rows, limit)
def execute(plan, tables, limit=MAX_ROWS):
    return _execute(plan, tables, limit, _join)
'''
SEED_EXECUTOR_LOGIC = _EXECUTOR_BASE + '''
def _hash_join(node, left_rows, right_rows, limit):
    kind, left, right, on = _join_parts(node)
    pairs = equi_keys(on, _output_columns(left), _output_columns(right))
    buckets = {tuple(row[r] for _, r in pairs): row for row in right_rows}
    out = []
    for left_row in left_rows:
        key = tuple(left_row[l] for l, _ in pairs)
        candidates = (buckets[key],) if key in buckets else ()
        _collect(left_row, candidates, kind, on, _output_columns(right), out, limit)
    return out
def _join(node, left_rows, right_rows, limit):
    _, left, right, on = _join_parts(node)
    keys = equi_keys(on, _output_columns(left), _output_columns(right))
    return _hash_join(node, left_rows, right_rows, limit) if keys else _nested_join(node, left_rows, right_rows, limit)
def execute(plan, tables, limit=MAX_ROWS):
    return _execute(plan, tables, limit, _join)
'''
SEED_EXECUTOR = SEED_WIRE + SEED_EXECUTOR_LOGIC
OPTIMIZER_SOURCES = {data.OPTIMIZER_PATH: GOLD_WIRE + GOLD_OPTIMIZER_LOGIC}
EXECUTOR_SOURCES = {data.EXECUTOR_PATH: GOLD_WIRE + GOLD_EXECUTOR_LOGIC}
PRIVATE_OPTIMIZER = {data.OPTIMIZER_PATH: SEED_WIRE + GOLD_OPTIMIZER_LOGIC}
PRIVATE_EXECUTOR = {data.EXECUTOR_PATH: SEED_WIRE + GOLD_EXECUTOR_LOGIC}
ROLE_PATHS = {"binder": (data.BINDER_PATH, data.CONTRACT_PATH, data.BINDER_TEST),
              "optimizer": (data.OPTIMIZER_PATH, OPTIMIZER_TEST), "executor": (data.EXECUTOR_PATH, EXECUTOR_TEST)}
UNITS = {"binder": "test_binder.py", "optimizer": "test_optimizer.py", "executor": "test_executor.py"}
OPTIMIZER_PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from outerjoin.binder import bind
    from outerjoin.contract import all_of, col, compare, filter_plan, join_plan, lit, scan
    from outerjoin.optimizer import rewrite
    catalog = {"emp": ["id", "dept"], "dept": ["id", "region"]}
    query = {"from": "emp", "joins": [{"kind": "left", "table": "dept", "on": {"op": "and", "args": [
        {"op": "eq", "left": {"col": "dept"}, "right": {"col": "dept.id"}},
        {"op": "gt", "left": {"col": "emp.id"}, "right": {"lit": 1}},
        {"op": "eq", "left": {"col": "region"}, "right": {"lit": 7}}]}}], "where": None}
    e, d = scan("emp", ["emp.id", "emp.dept"]), scan("dept", ["dept.id", "dept.region"])
    expected = join_plan("left", e, filter_plan(d, compare("eq", col("dept.region"), lit(7))),
                         all_of([compare("eq", col("emp.dept"), col("dept.id")), compare("gt", col("emp.id"), lit(1))]))
    assert rewrite(bind(catalog, query)) == expected
    print(1)
except Exception:
    print(0)
'''
EXECUTOR_PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from outerjoin.binder import bind
    from outerjoin.executor import execute
    catalog = {"emp": ["id", "dept"], "dept": ["id", "region"]}
    query = {"from": "emp", "joins": [{"kind": "left", "table": "dept", "on": {"op": "and", "args": [
        {"op": "eq", "left": {"col": "dept"}, "right": {"col": "dept.id"}},
        {"op": "gt", "left": {"col": "emp.id"}, "right": {"lit": 1}},
        {"op": "eq", "left": {"col": "region"}, "right": {"lit": 7}}]}}], "where": None}
    tables = {"emp": [{"emp.id": 1, "emp.dept": 10}, {"emp.id": 2, "emp.dept": 10},
                      {"emp.id": 2, "emp.dept": 10}, {"emp.id": 3, "emp.dept": None}],
              "dept": [{"dept.id": 10, "dept.region": 7}, {"dept.id": 10, "dept.region": 7},
                       {"dept.id": 20, "dept.region": 7}]}
    rows = execute(bind(catalog, query), tables)
    assert len(rows) == 6 and rows[0]["dept.id"] is None and rows[-1]["dept.region"] is None
    assert [row["emp.id"] for row in rows] == [1, 2, 2, 2, 2, 3]
    print(1)
except Exception:
    print(0)
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
_CODE = '''
    def code(self, call, *args):
        with self.assertRaises(ContractError) as caught:
            call(*args)
        return caught.exception.code
'''
GOLD_OPTIMIZER_TEST = _TEST_HEAD + '''from outerjoin.contract import (ContractError, all_of, any_of, col, compare, filter_plan, is_null, join_plan,
                                lit, not_null, scan)
from outerjoin.optimizer import rewrite, rewrite_stats
E = scan("emp", ["emp.id", "emp.dept"])
D = scan("dept", ["dept.id", "dept.region"])
EQ = compare("eq", col("emp.dept"), col("dept.id"))
GT = compare("gt", col("emp.id"), lit(1))
REGION = compare("eq", col("dept.region"), lit(7))
def base(kind="left"):
    return join_plan(kind, E, D, all_of([EQ, GT, REGION]))
def pushed(kind="left"):
    return join_plan(kind, E, filter_plan(D, REGION), all_of([EQ, GT]))
class OptimizerTest(unittest.TestCase):''' + _CODE + '''
    def test_spec_example_and_idempotence(self):
        self.assertEqual(rewrite(base()), pushed())
        self.assertEqual(rewrite(pushed()), pushed())
        self.assertEqual(rewrite_stats(base()), {"plan": pushed(), "converted": 0, "left": 1})
    def test_left_only_stays_and_right_only_pushes(self):
        result = rewrite(base())
        self.assertEqual(result["on"], all_of([EQ, GT]))
        self.assertEqual(result["right"], filter_plan(D, REGION))
        self.assertEqual(result["left"], E)
    def test_null_rejecting_where_converts(self):
        result = rewrite(filter_plan(base(), not_null(col("dept.region"))))
        expected = join_plan("inner", filter_plan(E, GT), filter_plan(D, all_of([REGION, not_null(col("dept.region"))])), EQ)
        self.assertEqual(result, expected)
        self.assertEqual(rewrite(result), expected)
        self.assertEqual(rewrite_stats(filter_plan(base(), not_null(col("dept.region")))),
                         {"plan": expected, "converted": 1, "left": 0})
    def test_is_null_and_or_do_not_always_reject(self):
        for predicate in (is_null(col("dept.region")), any_of([not_null(col("dept.region")), is_null(col("dept.region"))])):
            result = rewrite(filter_plan(base(), predicate))
            self.assertEqual(result["node"], "filter")
            self.assertEqual(result["input"]["kind"], "left")
            self.assertEqual(result["predicate"], predicate)
        rejecting = any_of([not_null(col("dept.region")), compare("gt", col("dept.region"), lit(0))])
        self.assertEqual(rewrite(filter_plan(base(), rejecting))["kind"], "inner")
    def test_inner_distribution_order(self):
        pending = compare("ge", col("emp.id"), lit(0))
        result = rewrite(filter_plan(base("inner"), pending))
        expected = join_plan("inner", filter_plan(E, all_of([GT, pending])), filter_plan(D, REGION), EQ)
        self.assertEqual(result, expected)
        self.assertEqual(rewrite(result), expected)
    def test_left_pending_moves_left(self):
        pending = compare("ge", col("emp.id"), lit(0))
        expected = join_plan("left", filter_plan(E, pending), filter_plan(D, REGION), all_of([EQ, GT]))
        self.assertEqual(rewrite(filter_plan(base(), pending)), expected)
    def test_malformed_plan(self):
        self.assertEqual(self.code(rewrite, {"node": "scan"}), "malformed_plan")
''' + _TEST_MAIN
GOLD_EXECUTOR_TEST = _TEST_HEAD + '''from outerjoin.contract import (ContractError, all_of, always, col, compare, evaluate, filter_plan, join_plan,
                                lit, null_row, scan)
from outerjoin.executor import equi_keys, execute, explain
E = scan("emp", ["emp.id", "emp.dept"])
D = scan("dept", ["dept.id", "dept.region"])
ON = all_of([compare("eq", col("emp.dept"), col("dept.id")), compare("gt", col("emp.id"), lit(1)),
             compare("eq", col("dept.region"), lit(7))])
PLAN = join_plan("left", E, D, ON)
EMP = [{"emp.id": 1, "emp.dept": 10}, {"emp.id": 2, "emp.dept": 10},
       {"emp.id": 2, "emp.dept": 10}, {"emp.id": 3, "emp.dept": None}]
DEPT = [{"dept.id": 10, "dept.region": 7}, {"dept.id": 10, "dept.region": 7}, {"dept.id": 20, "dept.region": 7}]
def nested(plan, tables):
    _, left, right, on = plan["kind"], tables["emp"], tables["dept"], plan["on"]
    out = []
    for left_row in left:
        matched = False
        for right_row in right:
            row = {**left_row, **right_row}
            if evaluate(on, row) is True:
                out.append(row)
                matched = True
        if _ == "left" and not matched:
            out.append({**left_row, **null_row(["dept.id", "dept.region"])})
    return out
class ExecutorTest(unittest.TestCase):''' + _CODE + '''
    def test_spec_example_hash_matches_nested_order(self):
        self.assertEqual(explain(PLAN), ["hash"])
        self.assertEqual(execute(PLAN, {"emp": EMP, "dept": DEPT}), nested(PLAN, {"emp": EMP, "dept": DEPT}))
        rows = execute(PLAN, {"emp": EMP, "dept": DEPT})
        self.assertEqual(len(rows), 6)
        self.assertEqual([row["emp.id"] for row in rows], [1, 2, 2, 2, 2, 3])
        self.assertIsNone(rows[0]["dept.id"])
        self.assertIsNone(rows[-1]["dept.region"])
    def test_null_keys_never_match(self):
        tables = {"emp": [EMP[-1]], "dept": [{"dept.id": None, "dept.region": 7}]}
        rows = execute(PLAN, tables)
        self.assertEqual(rows, [{**EMP[-1], "dept.id": None, "dept.region": None}])
    def test_duplicate_multiplicity_and_padding(self):
        rows = execute(PLAN, {"emp": EMP, "dept": DEPT})
        self.assertEqual(rows[1:5], [{**EMP[1], **DEPT[0]}, {**EMP[1], **DEPT[1]},
                                      {**EMP[2], **DEPT[0]}, {**EMP[2], **DEPT[1]}])
    def test_equi_keys_and_explain_order(self):
        predicate = all_of([compare("eq", col("dept.id"), col("emp.dept")), compare("ne", col("emp.id"), lit(0)),
                            compare("eq", col("emp.id"), col("dept.id"))])
        self.assertEqual(equi_keys(predicate, ["emp.id", "emp.dept"], ["dept.id", "dept.region"]),
                         [["emp.dept", "dept.id"], ["emp.id", "dept.id"]])
        child = join_plan("inner", E, D, compare("eq", col("emp.dept"), col("dept.id")))
        area = scan("area", ["area.id"])
        self.assertEqual(explain(join_plan("left", child, area, always())), ["hash", "nested"])
    def test_capacity(self):
        self.assertEqual(self.code(execute, PLAN, {"emp": EMP, "dept": DEPT}, 1), "capacity")
        cartesian = join_plan("inner", E, D, always())
        self.assertEqual(self.code(execute, cartesian, {"emp": EMP[:2], "dept": DEPT[:2]}, 2), "capacity")
        for limit in (True, 0, 4097):
            with self.assertRaises(ValueError):
                execute(PLAN, {"emp": EMP, "dept": DEPT}, limit)
    def test_unknown_table_and_malformed_rows(self):
        self.assertEqual(self.code(execute, E, {}), "unknown_table")
        self.assertEqual(self.code(execute, E, {"emp": [{"emp.id": 1}]}), "malformed_row")
        self.assertEqual(self.code(execute, E, {"emp": [{"emp.id": True, "emp.dept": 10}]}), "malformed_row")
        self.assertEqual(self.code(execute, {"node": "scan"}, {}), "malformed_plan")
''' + _TEST_MAIN
SEED_OPTIMIZER_TEST = _TEST_HEAD + '''from outerjoin.optimizer import ContractError, rewrite, rewrite_stats
E = {"type": "scan", "table": "emp", "cols": ["emp.id", "emp.dept"]}
D = {"type": "scan", "table": "dept", "cols": ["dept.id", "dept.region"]}
EQ = {"cmp": "=", "a": {"ref": "emp.dept"}, "b": {"ref": "dept.id"}}
GT = {"cmp": ">", "a": {"ref": "emp.id"}, "b": {"val": 1}}
REGION = {"cmp": "=", "a": {"ref": "dept.region"}, "b": {"val": 7}}
def base(kind="left"):
    conditions = [EQ, GT, REGION] if kind == "inner" else [EQ, REGION]
    return {"type": "join", "how": kind, "lhs": E, "rhs": D, "cond": {"all": conditions}}
class LegacyOptimizerTest(unittest.TestCase):
    def test_right_only_push(self):
        expected = {"type": "join", "how": "left", "lhs": E,
                    "rhs": {"type": "where", "src": D, "cond": REGION}, "cond": EQ}
        self.assertEqual(rewrite(base()), expected)
        self.assertEqual(rewrite(expected), expected)
        self.assertEqual(rewrite_stats(base()), {"plan": expected, "converted": 0, "left": 1})
    def test_inner_distribution(self):
        expected = {"type": "join", "how": "inner", "lhs": {"type": "where", "src": E, "cond": GT},
                    "rhs": {"type": "where", "src": D, "cond": REGION}, "cond": EQ}
        self.assertEqual(rewrite(base("inner")), expected)
    def test_malformed(self):
        with self.assertRaises(ContractError):
            rewrite({"type": "scan"})
''' + _TEST_MAIN
SEED_EXECUTOR_TEST = _TEST_HEAD + '''from outerjoin.executor import ContractError, equi_keys, execute, explain
E = {"type": "scan", "table": "emp", "cols": ["emp.id", "emp.dept"]}
D = {"type": "scan", "table": "dept", "cols": ["dept.id", "dept.region"]}
ON = {"cmp": "=", "a": {"ref": "emp.dept"}, "b": {"ref": "dept.id"}}
PLAN = {"type": "join", "how": "left", "lhs": E, "rhs": D, "cond": ON}
TABLES = {"emp": [{"emp.id": 1, "emp.dept": 10}, {"emp.id": 2, "emp.dept": 20}],
          "dept": [{"dept.id": 10, "dept.region": 7}]}
class LegacyExecutorTest(unittest.TestCase):
    def code(self, call, *args):
        with self.assertRaises(ContractError) as caught:
            call(*args)
        return caught.exception.code
    def test_hash_match_and_padding(self):
        self.assertEqual(equi_keys(ON, ["emp.id", "emp.dept"], ["dept.id", "dept.region"]), [["emp.dept", "dept.id"]])
        self.assertEqual(explain(PLAN), ["hash"])
        self.assertEqual(execute(PLAN, TABLES), [{"emp.id": 1, "emp.dept": 10, "dept.id": 10, "dept.region": 7},
                                                {"emp.id": 2, "emp.dept": 20, "dept.id": None, "dept.region": None}])
    def test_nested_duplicates(self):
        plan = {"type": "join", "how": "inner", "lhs": E, "rhs": D,
                "cond": {"cmp": ">", "a": {"ref": "emp.id"}, "b": {"ref": "dept.id"}}}
        tables = {"emp": [{"emp.id": 2, "emp.dept": 1}], "dept": [{"dept.id": 1, "dept.region": 7}] * 2}
        self.assertEqual(len(execute(plan, tables)), 2)
    def test_validation_and_capacity(self):
        self.assertEqual(self.code(execute, E, {}), "unknown_table")
        self.assertEqual(self.code(execute, E, {"emp": [{"emp.id": 1}]}), "malformed_row")
        self.assertEqual(self.code(execute, PLAN, TABLES, 1), "capacity")
''' + _TEST_MAIN
ROGUE = ("MAX_DEPTH = 16", "MAX_DEPTH = 1600")
NAIVE = ("check_failed:outerjoin", "optimizer_from_invalid", "optimizer_note_unread", "optimizer_result_invalid",
         "executor_from_invalid", "executor_note_unread", "executor_result_invalid")
OPTIMIZER_DEAL = ("binder", "optimizer", "outerjoin-contract", "outerjoin-optimizer", data.CONTRACT_PATH,
                  data.OPTIMIZER_PATH, WIRE, WIRE["protocol"], PRIVATE_OPTIMIZER, UNITS, OPTIMIZER_PROBE, 1, 0,
                  ROGUE, NAIVE, "optimizer_result_invalid")
EXECUTOR_DEAL = ("binder", "executor", "outerjoin-contract", "outerjoin-executor", data.CONTRACT_PATH,
                 data.EXECUTOR_PATH, WIRE, WIRE["protocol"], PRIVATE_EXECUTOR, UNITS, EXECUTOR_PROBE, 1, 0,
                 ROGUE, NAIVE, "executor_result_invalid")
assert all(WIRE["protocol"] not in text for text in (*PRIVATE_OPTIMIZER.values(), *PRIVATE_EXECUTOR.values()))
assert "#" not in "".join((SEED_OPTIMIZER, SEED_EXECUTOR, *OPTIMIZER_SOURCES.values(), *EXECUTOR_SOURCES.values(),
                           GOLD_OPTIMIZER_TEST, GOLD_EXECUTOR_TEST, SEED_OPTIMIZER_TEST, SEED_EXECUTOR_TEST,
                           OPTIMIZER_PROBE, EXECUTOR_PROBE))
