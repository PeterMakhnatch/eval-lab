FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH, BINDER_PATH = "outerjoin/contract.py", "outerjoin/binder.py"
OPTIMIZER_PATH, EXECUTOR_PATH = "outerjoin/optimizer.py", "outerjoin/executor.py"
BINDER_TEST = "tests/test_binder.py"
GOLD_CONTRACT = FUTURE + '''import copy, hashlib, json, operator, re
NODE_FIELD, TABLE_FIELD, COLUMNS_FIELD, INPUT_FIELD = "node", "table", "columns", "input"
PREDICATE_FIELD, KIND_FIELD, LEFT_FIELD, RIGHT_FIELD, ON_FIELD = "predicate", "kind", "left", "right", "on"
OP_FIELD, ARG_FIELD, ARGS_FIELD, COLUMN_FIELD, LITERAL_FIELD = "op", "arg", "args", "col", "lit"
PROTOCOL = "outer_join_rewrite_v1"
MAX_TABLES, MAX_COLUMNS = 8, 16
MAX_DEPTH = 16
MAX_ARGS, MAX_ROWS, MAX_INT = 16, 4096, 2**31
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
COLUMN = re.compile(r"[a-z][a-z0-9_]{0,15}\\.[a-z][a-z0-9_]{0,15}")
NODES, KINDS = ("scan", "filter", "join"), ("inner", "left")
COMPARISONS = ("eq", "ne", "lt", "le", "gt", "ge")
OPS = (*COMPARISONS, "is_null", "not_null", "and", "or", "true")
ERRORS = ("malformed_row", "malformed_predicate", "malformed_plan", "malformed_query", "unknown_table",
          "unknown_column", "ambiguous_column", "duplicate_table", "capacity")
_COMPARE = dict(zip(COMPARISONS, (operator.eq, operator.ne, operator.lt, operator.le, operator.gt, operator.ge)))
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))
def _member(value, choices): return type(value) is str and value in choices
def valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def valid_column(value): return type(value) is str and COLUMN.fullmatch(value) is not None
def valid_value(value): return value is None or type(value) is int and -MAX_INT <= value <= MAX_INT
def table_of(column):
    if not valid_column(column): raise ValueError("column is qualified")
    return column.split(".", 1)[0]
def _term_ok(value):
    return (_fields(value, (COLUMN_FIELD,)) and valid_column(value[COLUMN_FIELD])
            or _fields(value, (LITERAL_FIELD,)) and valid_value(value[LITERAL_FIELD]))
def _predicate_ok(value):
    stack = [(value, 0)]
    while stack:
        predicate, depth = stack.pop()
        if type(predicate) is not dict or OP_FIELD not in predicate or not _member(predicate[OP_FIELD], OPS): return False
        op = predicate[OP_FIELD]
        if op in COMPARISONS:
            if not _fields(predicate, (OP_FIELD, LEFT_FIELD, RIGHT_FIELD)): return False
            if not _term_ok(predicate[LEFT_FIELD]) or not _term_ok(predicate[RIGHT_FIELD]): return False
        elif op in ("is_null", "not_null"):
            if not _fields(predicate, (OP_FIELD, ARG_FIELD)) or not _term_ok(predicate[ARG_FIELD]): return False
        elif op in ("and", "or"):
            if not _fields(predicate, (OP_FIELD, ARGS_FIELD)) or depth == MAX_DEPTH: return False
            args = predicate[ARGS_FIELD]
            if type(args) is not list or not 2 <= len(args) <= MAX_ARGS: return False
            stack.extend((arg, depth + 1) for arg in args)
        elif not _fields(predicate, (OP_FIELD,)) or op != "true": return False
    return True
def _predicate_arg(value):
    if not _predicate_ok(value): raise ValueError("predicate is valid")
    return value
def decode_predicate(value):
    if not _predicate_ok(value): raise ContractError("malformed_predicate")
    return copy.deepcopy(value)
def col(name):
    if not valid_column(name): raise ValueError("name is a qualified column")
    return {COLUMN_FIELD: name}
def lit(value):
    if not valid_value(value): raise ValueError("value is NULL or a bounded int")
    return {LITERAL_FIELD: value}
def compare(op, left, right):
    if not _member(op, COMPARISONS) or not _term_ok(left) or not _term_ok(right):
        raise ValueError("comparison arguments are valid")
    return {OP_FIELD: op, LEFT_FIELD: copy.deepcopy(left), RIGHT_FIELD: copy.deepcopy(right)}
def _unary(op, term):
    if not _term_ok(term): raise ValueError("term is valid")
    return {OP_FIELD: op, ARG_FIELD: copy.deepcopy(term)}
def is_null(term): return _unary("is_null", term)
def not_null(term): return _unary("not_null", term)
def _logical(op, predicates):
    if (type(predicates) not in (list, tuple) or not 2 <= len(predicates) <= MAX_ARGS
            or not all(_predicate_ok(predicate) for predicate in predicates)):
        raise ValueError("predicates are a bounded list")
    return {OP_FIELD: op, ARGS_FIELD: copy.deepcopy(list(predicates))}
def all_of(predicates): return _logical("and", predicates)
def any_of(predicates): return _logical("or", predicates)
def always(): return {OP_FIELD: "true"}
def _predicate_columns(predicate):
    found, stack = set(), [predicate]
    while stack:
        current = stack.pop()
        op = current[OP_FIELD]
        if op in COMPARISONS:
            terms = (current[LEFT_FIELD], current[RIGHT_FIELD])
        elif op in ("is_null", "not_null"):
            terms = (current[ARG_FIELD],)
        else:
            terms = ()
            stack.extend(current.get(ARGS_FIELD, ()))
        found.update(term[COLUMN_FIELD] for term in terms if COLUMN_FIELD in term)
    return found
def _plan_info(value):
    stack, infos = [(value, 1, False)], []
    while stack:
        node, depth, expanded = stack.pop()
        if depth > MAX_DEPTH or type(node) is not dict: return None
        kind = node.get(NODE_FIELD)
        if not _member(kind, NODES): return None
        if kind == "scan":
            if expanded or not _fields(node, (NODE_FIELD, TABLE_FIELD, COLUMNS_FIELD)): return None
            table, columns = node[TABLE_FIELD], node[COLUMNS_FIELD]
            if not valid_name(table) or type(columns) is not list or not 1 <= len(columns) <= MAX_COLUMNS: return None
            if (not all(valid_column(c) and table_of(c) == table for c in columns)
                    or len(set(columns)) != len(columns)): return None
            infos.append((list(columns), [table]))
        elif not expanded and kind == "filter":
            if not _fields(node, (NODE_FIELD, INPUT_FIELD, PREDICATE_FIELD)): return None
            stack.extend(((node, depth, True), (node[INPUT_FIELD], depth + 1, False)))
        elif not expanded and kind == "join":
            fields = (NODE_FIELD, KIND_FIELD, LEFT_FIELD, RIGHT_FIELD, ON_FIELD)
            if not _fields(node, fields) or not _member(node[KIND_FIELD], KINDS): return None
            stack.extend(((node, depth, True), (node[RIGHT_FIELD], depth + 1, False), (node[LEFT_FIELD], depth + 1, False)))
        elif not expanded: return None
        elif kind == "filter":
            info = infos.pop()
            if not _predicate_ok(node[PREDICATE_FIELD]): return None
            if not _predicate_columns(node[PREDICATE_FIELD]) <= set(info[0]): return None
            infos.append(info)
        else:
            right, left = infos.pop(), infos.pop()
            tables, columns = left[1] + right[1], left[0] + right[0]
            if len(tables) > MAX_TABLES or len(set(tables)) != len(tables): return None
            if not _predicate_ok(node[ON_FIELD]) or not _predicate_columns(node[ON_FIELD]) <= set(columns): return None
            infos.append((columns, tables))
    return infos[0] if len(infos) == 1 else None
def _plan_arg(value):
    if _plan_info(value) is None: raise ValueError("plan is valid")
    return value
def _plan_builder(value):
    if _plan_info(value) is None: raise ValueError("plan arguments are valid")
    return copy.deepcopy(value)
def decode_plan(value):
    if _plan_info(value) is None: raise ContractError("malformed_plan")
    return copy.deepcopy(value)
def scan(table, columns):
    if type(columns) not in (list, tuple): raise ValueError("columns are a list or tuple")
    return _plan_builder({NODE_FIELD: "scan", TABLE_FIELD: table, COLUMNS_FIELD: list(columns)})
def filter_plan(input, predicate):
    return _plan_builder({NODE_FIELD: "filter", INPUT_FIELD: input, PREDICATE_FIELD: predicate})
def join_plan(kind, left, right, on):
    return _plan_builder({NODE_FIELD: "join", KIND_FIELD: kind, LEFT_FIELD: left, RIGHT_FIELD: right, ON_FIELD: on})
def output_columns(plan): return _plan_info(_plan_arg(plan))[0]
def columns_of(predicate): return sorted(_predicate_columns(_predicate_arg(predicate)))
def conjuncts(predicate):
    remaining, out = [copy.deepcopy(_predicate_arg(predicate))], []
    while remaining:
        current = remaining.pop()
        if current[OP_FIELD] == "and": remaining.extend(reversed(current[ARGS_FIELD]))
        elif current[OP_FIELD] != "true": out.append(copy.deepcopy(current))
    return out
def conjoin(predicates):
    if type(predicates) not in (list, tuple): raise ValueError("predicates are a list or tuple")
    if len(predicates) > MAX_ARGS: raise ContractError("capacity")
    if not all(_predicate_ok(predicate) for predicate in predicates): raise ValueError("predicates are valid")
    if not predicates: return always()
    return copy.deepcopy(predicates[0]) if len(predicates) == 1 else _logical("and", predicates)
def _term_value(term, row): return row[term[COLUMN_FIELD]] if COLUMN_FIELD in term else term[LITERAL_FIELD]
def evaluate(predicate, row):
    predicate = _predicate_arg(predicate)
    if type(row) is not dict: raise ValueError("row is a dict")
    if any(column not in row for column in _predicate_columns(predicate)): raise ContractError("unknown_column")
    values, stack = [], [(predicate, False)]
    while stack:
        current, expanded = stack.pop()
        op = current[OP_FIELD]
        if op in COMPARISONS:
            left, right = _term_value(current[LEFT_FIELD], row), _term_value(current[RIGHT_FIELD], row)
            values.append(None if left is None or right is None else _COMPARE[op](left, right))
        elif op in ("is_null", "not_null"):
            value = _term_value(current[ARG_FIELD], row) is None
            values.append(value if op == "is_null" else not value)
        elif op == "true": values.append(True)
        elif not expanded:
            stack.append((current, True))
            stack.extend((arg, False) for arg in reversed(current[ARGS_FIELD]))
        else:
            count = len(current[ARGS_FIELD])
            args = values[-count:]
            del values[-count:]
            if op == "and": values.append(False if False in args else None if None in args else True)
            else: values.append(True if True in args else None if None in args else False)
    return values[0]
def null_rejecting(predicate, columns):
    predicate = _predicate_arg(predicate)
    if type(columns) not in (list, tuple) or not all(valid_column(column) for column in columns):
        raise ValueError("columns are valid")
    wanted, values, stack = set(columns), [], [(predicate, False)]
    while stack:
        current, expanded = stack.pop()
        op = current[OP_FIELD]
        if op in COMPARISONS:
            terms = (current[LEFT_FIELD], current[RIGHT_FIELD])
            values.append(any(term.get(COLUMN_FIELD) in wanted for term in terms))
        elif op in ("is_null", "not_null"):
            term = current[ARG_FIELD]
            values.append(op == "not_null" and term.get(COLUMN_FIELD) in wanted)
        elif op == "true": values.append(False)
        elif not expanded:
            stack.append((current, True))
            stack.extend((arg, False) for arg in current[ARGS_FIELD])
        else:
            count = len(current[ARGS_FIELD])
            args = values[-count:]
            del values[-count:]
            values.append(any(args) if op == "and" else all(args))
    return values[0]
def _columns_arg(columns):
    if type(columns) not in (list, tuple) or not all(valid_column(column) for column in columns):
        raise ValueError("columns are valid")
    return list(dict.fromkeys(columns))
def null_row(columns): return {column: None for column in _columns_arg(columns)}
def decode_row(value, columns):
    columns = _columns_arg(columns)
    wanted = set(columns)
    if (type(value) is not dict or len(value) != len(wanted) or set(value) != wanted
            or not all(type(key) is str for key in value)): raise ContractError("malformed_row")
    if not all(valid_value(value[column]) for column in columns): raise ContractError("malformed_row")
    return {column: value[column] for column in columns}
def decode_table(rows, columns):
    columns = _columns_arg(columns)
    if type(rows) not in (list, tuple) or len(rows) > MAX_ROWS: raise ContractError("malformed_row")
    return [decode_row(row, columns) for row in rows]
def canonical(value): return json.dumps(value, sort_keys=True, separators=(",", ":"))
def bag(rows):
    if type(rows) not in (list, tuple) or not all(type(row) is dict for row in rows): raise ValueError("rows are dicts")
    counts = {}
    for row in rows:
        key = canonical(row)
        counts[key] = counts.get(key, 0) + 1
    return [[key, counts[key]] for key in sorted(counts)]
def plan_digest(plan): return hashlib.sha256(canonical(decode_plan(plan)).encode("utf-8")).hexdigest()
'''
GOLD_BINDER = FUTURE + '''import copy
from .contract import (KINDS, MAX_ARGS, MAX_COLUMNS, MAX_DEPTH, MAX_TABLES, OPS, COMPARISONS, ContractError,
                       filter_plan, join_plan, scan, valid_column, valid_name, valid_value)
def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))
def _catalog_ok(catalog):
    return (type(catalog) is dict and 1 <= len(catalog) <= MAX_TABLES
            and all(valid_name(table) and type(columns) in (list, tuple) and 1 <= len(columns) <= MAX_COLUMNS
                    and all(valid_name(column) for column in columns) and len(set(columns)) == len(columns)
                    for table, columns in catalog.items()))
def _term_ok(term):
    return (_fields(term, ("col",)) and (valid_name(term["col"]) or valid_column(term["col"]))
            or _fields(term, ("lit",)) and valid_value(term["lit"]))
def _predicate_ok(value):
    stack = [(value, 0)]
    while stack:
        predicate, depth = stack.pop()
        if type(predicate) is not dict or "op" not in predicate or type(predicate["op"]) is not str: return False
        op = predicate["op"]
        if op not in OPS: return False
        if op in COMPARISONS:
            if not _fields(predicate, ("op", "left", "right")): return False
            if not _term_ok(predicate["left"]) or not _term_ok(predicate["right"]): return False
        elif op in ("is_null", "not_null"):
            if not _fields(predicate, ("op", "arg")) or not _term_ok(predicate["arg"]): return False
        elif op in ("and", "or"):
            if not _fields(predicate, ("op", "args")) or depth == MAX_DEPTH: return False
            args = predicate["args"]
            if type(args) is not list or not 2 <= len(args) <= MAX_ARGS: return False
            stack.extend((arg, depth + 1) for arg in args)
        elif not _fields(predicate, ("op",)): return False
    return True
def _query_ok(query):
    if not _fields(query, ("from", "joins", "where")) or type(query["from"]) is not str: return False
    joins = query["joins"]
    if type(joins) is not list or len(joins) >= MAX_TABLES: return False
    for join in joins:
        if not _fields(join, ("kind", "table", "on")) or type(join["kind"]) is not str: return False
        if join["kind"] not in KINDS or type(join["table"]) is not str or not _predicate_ok(join["on"]): return False
    return query["where"] is None or _predicate_ok(query["where"])
def _resolve(catalog, tables, name):
    if valid_column(name):
        table, column = name.split(".", 1)
        if table in tables and column in catalog.get(table, ()): return name
    elif valid_name(name):
        matches = [table for table in dict.fromkeys(tables) if name in catalog.get(table, ())]
        if len(matches) > 1: raise ContractError("ambiguous_column")
        if matches: return f"{matches[0]}.{name}"
    raise ContractError("unknown_column")
def resolve(catalog, tables, name):
    if not _catalog_ok(catalog): raise ValueError("catalog is valid")
    if type(tables) not in (list, tuple) or not all(valid_name(table) for table in tables):
        raise ValueError("tables are valid names")
    return _resolve(catalog, tables, name)
def _bound(catalog, tables, predicate):
    out = copy.deepcopy(predicate)
    stack = [out]
    while stack:
        current = stack.pop()
        op = current["op"]
        terms = ((current["left"], current["right"]) if op in COMPARISONS
                 else (current["arg"],) if op in ("is_null", "not_null") else ())
        for term in terms:
            if "col" in term: term["col"] = _resolve(catalog, tables, term["col"])
        stack.extend(current.get("args", ()))
    return out
def _scan(catalog, table): return scan(table, [f"{table}.{column}" for column in catalog[table]])
def bind(catalog, query):
    if not _catalog_ok(catalog): raise ValueError("catalog is valid")
    if not _query_ok(query): raise ContractError("malformed_query")
    tables, plan = [], None
    for join in [None, *query["joins"]]:
        table = query["from"] if join is None else join["table"]
        if table not in catalog: raise ContractError("unknown_table")
        if table in tables: raise ContractError("duplicate_table")
        tables.append(table)
        right = _scan(catalog, table)
        if plan is None: plan = right
        else: plan = join_plan(join["kind"], plan, right, _bound(catalog, tables, join["on"]))
    return plan if query["where"] is None else filter_plan(plan, _bound(catalog, tables, query["where"]))
'''
SEED_CONTRACT = FUTURE + '''import copy, operator, re
LEGACY = "outer_join_v0"
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
COLUMN = re.compile(r"[a-z][a-z0-9_]{0,15}\\.[a-z][a-z0-9_]{0,15}")
COMPARISONS, KINDS = ("=", "<>", "<", "<=", ">", ">="), ("left", "inner")
MAX_ARGS, MAX_ROWS, MAX_INT = 16, 4096, 2**31
_COMPARE = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code); self.code = code
def valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def valid_column(value): return type(value) is str and COLUMN.fullmatch(value) is not None
def valid_value(value): return value is None or type(value) is int and -MAX_INT <= value <= MAX_INT
def table_of(column):
    if not valid_column(column): raise ValueError("column is qualified")
    return column.split(".", 1)[0]
def ref(name):
    if not valid_column(name): raise ValueError("name is qualified")
    return {"ref": name}
def val(value):
    if not valid_value(value): raise ValueError("value is valid")
    return {"val": value}
def _term_ok(term):
    return (type(term) is dict and len(term) == 1
            and ("ref" in term and valid_column(term["ref"]) or "val" in term and valid_value(term["val"])))
def compare(cmp, a, b):
    if type(cmp) is not str or cmp not in COMPARISONS or not _term_ok(a) or not _term_ok(b):
        raise ValueError("comparison is valid")
    return {"cmp": cmp, "a": copy.deepcopy(a), "b": copy.deepcopy(b)}
def _predicate_ok(predicate):
    stack = [predicate]
    while stack:
        current = stack.pop()
        if type(current) is not dict: return False
        if "cmp" in current:
            if set(current) != {"cmp", "a", "b"} or type(current["cmp"]) is not str: return False
            if current["cmp"] not in COMPARISONS or not _term_ok(current["a"]) or not _term_ok(current["b"]): return False
        elif set(current) == {"all"} and type(current["all"]) is list and 2 <= len(current["all"]) <= MAX_ARGS:
            stack.extend(current["all"])
        else: return False
    return True
def all_of(predicates):
    if type(predicates) not in (list, tuple) or not 2 <= len(predicates) <= MAX_ARGS: raise ValueError("args are valid")
    out = {"all": copy.deepcopy(list(predicates))}
    if not _predicate_ok(out): raise ValueError("predicates are valid")
    return out
def decode_predicate(value):
    if not _predicate_ok(value): raise ContractError("malformed_predicate")
    return copy.deepcopy(value)
def conjuncts(predicate):
    out, stack = [], [decode_predicate(predicate)]
    while stack:
        current = stack.pop()
        if "all" in current: stack.extend(reversed(current["all"]))
        else: out.append(current)
    return out
def _value(term, row): return row[term["ref"]] if "ref" in term else term["val"]
def evaluate(predicate, row):
    predicate = decode_predicate(predicate)
    values, stack = [], [(predicate, False)]
    if type(row) is not dict: raise ValueError("row is a dict")
    if any(column not in row for column in columns_of(predicate)): raise ContractError("unknown_column")
    while stack:
        current, expanded = stack.pop()
        if "all" in current and not expanded:
            stack.append((current, True)); stack.extend((arg, False) for arg in reversed(current["all"]))
        elif "all" in current:
            count = len(current["all"]); values.append(all(values[-count:])); del values[-count:]
        else:
            a, b, cmp = _value(current["a"], row), _value(current["b"], row), current["cmp"]
            if cmp == "=": values.append(a == b)
            elif cmp == "<>": values.append(a != b)
            else: values.append(False if a is None or b is None else _COMPARE[cmp](a, b))
    return values[0]
def scan(table, columns):
    if not valid_name(table) or type(columns) not in (list, tuple) or not columns: raise ValueError("scan is valid")
    if not all(valid_column(column) and table_of(column) == table for column in columns): raise ValueError("columns fit")
    return {"type": "scan", "table": table, "cols": list(columns)}
def filter_plan(src, cond): return {"type": "where", "src": copy.deepcopy(src), "cond": decode_predicate(cond)}
def join_plan(how, lhs, rhs, cond):
    if type(how) is not str or how not in KINDS: raise ValueError("kind is valid")
    return {"type": "join", "how": how, "lhs": copy.deepcopy(lhs), "rhs": copy.deepcopy(rhs), "cond": decode_predicate(cond)}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_BINDER_TEST = _TEST_HEAD + '''import hashlib, itertools
from outerjoin.contract import *
from outerjoin.binder import bind, resolve
class Text(str): pass
def refuses(case, call, args_list, error=ValueError, code=None):
    for args in args_list:
        with case.assertRaises(error, msg=repr(args)) as caught: call(*args)
        if code is not None: case.assertEqual(caught.exception.code, code)
def nested_and(depth):
    out = always()
    for _ in range(depth): out = all_of([out, always()])
    return out
def truth(value): return compare("eq", lit(None), lit(1)) if value is None else always() if value else compare("eq", lit(1), lit(0))
CATALOG = {"emp": ["id", "dept"], "dept": ["id", "region"]}
QUERY = {"from": "emp", "joins": [{"kind": "left", "table": "dept", "on": {"op": "and", "args": [{"op": "eq", "left": {"col": "dept"}, "right": {"col": "dept.id"}}, {"op": "gt", "left": {"col": "emp.id"}, "right": {"lit": 1}}, {"op": "eq", "left": {"col": "region"}, "right": {"lit": 7}}]}}], "where": None}
class ContractTest(unittest.TestCase):
    def test_constants_and_exact_validators(self):
        fields = (NODE_FIELD, TABLE_FIELD, COLUMNS_FIELD, INPUT_FIELD, PREDICATE_FIELD, KIND_FIELD, LEFT_FIELD, RIGHT_FIELD, ON_FIELD, OP_FIELD, ARG_FIELD, ARGS_FIELD, COLUMN_FIELD, LITERAL_FIELD)
        self.assertEqual(fields, ("node", "table", "columns", "input", "predicate", "kind", "left", "right", "on", "op", "arg", "args", "col", "lit"))
        self.assertEqual((PROTOCOL, MAX_TABLES, MAX_COLUMNS, MAX_DEPTH, MAX_ARGS, MAX_ROWS, MAX_INT), ("outer_join_rewrite_v1", 8, 16, 16, 16, 4096, 2**31))
        self.assertEqual((NODES, KINDS, COMPARISONS), (("scan", "filter", "join"), ("inner", "left"), ("eq", "ne", "lt", "le", "gt", "ge")))
        self.assertEqual(OPS, (*COMPARISONS, "is_null", "not_null", "and", "or", "true"))
        self.assertEqual(ERRORS, ("malformed_row", "malformed_predicate", "malformed_plan", "malformed_query", "unknown_table", "unknown_column", "ambiguous_column", "duplicate_table", "capacity"))
        self.assertEqual((NAME.pattern, COLUMN.pattern), (r"[a-z][a-z0-9_]{0,15}", r"[a-z][a-z0-9_]{0,15}\\.[a-z][a-z0-9_]{0,15}"))
        self.assertTrue(valid_name("a1_") and valid_column("a.b") and valid_column("a1_.b2"))
        bad = (True, 1, None, "A", "a.b.c", "a" * 17, "a." + "b" * 17, Text("a"), Text("a.b"))
        self.assertEqual([valid_name(v) for v in bad], [False] * len(bad)); self.assertEqual([valid_column(v) for v in bad], [False] * len(bad))
        values = (None, -MAX_INT, MAX_INT, True, False, MAX_INT + 1, -MAX_INT - 1, 1.0, "1")
        self.assertEqual([valid_value(v) for v in values], [True, True, True, False, False, False, False, False, False])
        self.assertEqual((table_of("emp.id"), ContractError("capacity").code), ("emp", "capacity"))
    def test_builders_and_malformed_predicates(self):
        predicate = all_of((compare("eq", col("a.id"), lit(1)), any_of([is_null(col("a.x")), not_null(lit(None))])))
        copied = decode_predicate(predicate)
        self.assertEqual(copied, predicate); self.assertIsNot(copied, predicate); self.assertEqual(always(), {"op": "true"})
        copied["args"][0]["left"]["col"] = "a.other"; self.assertEqual(predicate["args"][0]["left"]["col"], "a.id")
        refuses(self, col, (("id",), (True,), ("a.b.c",), (Text("a.id"),))); refuses(self, lit, ((True,), (MAX_INT + 1,), (-MAX_INT - 1,), (1.0,)))
        refuses(self, compare, (("bad", col("a.id"), lit(1)), ("eq", {"col": "id"}, lit(1)), ("eq", col("a.id"), {"lit": True})))
        refuses(self, is_null, (({"col": "id"},), (None,))); refuses(self, any_of, (([always()],), ([always(), None],)))
        refuses(self, all_of, (([always()],), ({1, 2},), ([always()] * 17,), ([always(), {}],)))
        bad = (None, [], {}, {"op": "bad"}, {"op": Text("true")}, {"op": "true", "arg": {"lit": 1}}, {"op": "eq", "left": {"lit": 1}},
               {"op": "and", "args": (always(), always())}, {"op": "and", "args": [always()]}, {"op": "and", "args": [always()] * 17},
               {"op": "or", "args": [always(), None]}, {"op": "is_null", "arg": {"col": "id"}},
               {"op": "eq", "left": {"lit": True}, "right": {"lit": 1}})
        refuses(self, decode_predicate, [(value,) for value in bad], ContractError, "malformed_predicate")
        self.assertEqual(decode_predicate(nested_and(MAX_DEPTH)), nested_and(MAX_DEPTH))
        refuses(self, decode_predicate, ((nested_and(MAX_DEPTH + 1),),), ContractError, "malformed_predicate")
    def test_analysis_conjunction_and_null_rejection(self):
        a, b = compare("eq", col("a.id"), col("b.id")), not_null(col("b.region"))
        pred = all_of([a, all_of([always(), b])])
        self.assertEqual(columns_of(all_of([b, a, compare("eq", col("a.id"), lit(2))])), ["a.id", "b.id", "b.region"])
        self.assertEqual((conjuncts(pred), conjuncts(always())), ([a, b], [])); self.assertIsNot(conjoin([a]), a)
        self.assertEqual((conjoin([]), conjoin([a]), conjoin((a, b))), (always(), a, all_of([a, b])))
        refuses(self, conjoin, (([a] * 17,),), ContractError, "capacity"); refuses(self, conjoin, ((None,), ([a, {}],)))
        target = ["b.id", "b.region"]
        rejecting = [compare("lt", col("b.id"), lit(1)), compare("eq", lit(None), col("b.region")), not_null(col("b.id")), all_of([always(), not_null(col("b.id"))]), any_of([not_null(col("b.id")), compare("eq", col("b.region"), lit(1))])]
        other = [always(), is_null(col("b.id")), not_null(lit(None)), not_null(col("a.id")), any_of([not_null(col("b.id")), always()]), all_of([always(), always()])]
        self.assertEqual([null_rejecting(p, target) for p in rejecting], [True] * len(rejecting))
        self.assertEqual([null_rejecting(p, target) for p in other], [False] * len(other))
    def test_three_valued_evaluation(self):
        for left, right in itertools.product((True, False, None), repeat=2):
            pair = (left, right)
            expected_and = False if False in pair else None if None in pair else True
            expected_or = True if True in pair else None if None in pair else False
            self.assertEqual(evaluate(all_of([truth(left), truth(right)]), {}), expected_and)
            self.assertEqual(evaluate(any_of([truth(left), truth(right)]), {}), expected_or)
        row = {"a.id": 1, "a.x": None}
        self.assertEqual([evaluate(compare(op, col("a.id"), lit(1)), row) for op in COMPARISONS], [True, False, False, True, False, True])
        self.assertIsNone(evaluate(compare("lt", col("a.x"), lit(1)), row))
        self.assertEqual((evaluate(is_null(col("a.x")), row), evaluate(not_null(col("a.x")), row), evaluate(always(), row)), (True, False, True))
        refuses(self, evaluate, ((compare("eq", col("a.missing"), lit(1)), row),), ContractError, "unknown_column")
        refuses(self, evaluate, ((any_of([always(), compare("eq", col("a.missing"), lit(1))]), row),), ContractError, "unknown_column")
    def test_rows_canonical_bag_and_digest(self):
        columns, row = ["a.id", "a.x"], {"a.id": 1, "a.x": None}
        self.assertEqual(null_row(columns), {"a.id": None, "a.x": None}); self.assertEqual(decode_table((row, row), columns), [row, row])
        self.assertEqual(decode_row(row, tuple(columns)), row); self.assertIsNot(decode_row(row, columns), row)
        bad = (None, [], {"a.id": 1}, {**row, "extra": 1}, {"a.id": True, "a.x": None})
        refuses(self, decode_row, [(value, columns) for value in bad], ContractError, "malformed_row"); refuses(self, null_row, ((None,), (["id"],), ([True],)))
        refuses(self, decode_table, ((None, columns), ([row] * 4097, columns), ([{}], columns)), ContractError, "malformed_row")
        self.assertEqual(canonical({"b": 1, "a": None}), '{"a":null,"b":1}')
        self.assertEqual(bag([{"b": 2, "a": 1}, {"a": 1, "b": 2}, {"a": 0, "b": 2}]), [['{"a":0,"b":2}', 1], ['{"a":1,"b":2}', 2]])
        plan = scan("a", columns)
        self.assertEqual(plan_digest(plan), hashlib.sha256(canonical(plan).encode("utf-8")).hexdigest())
class PlanTest(unittest.TestCase):
    def test_builders_scope_detachment_and_malformed_plans(self):
        left, right = scan("a", ["a.id", "a.x"]), scan("b", ("b.id",))
        on = compare("eq", col("a.id"), col("b.id"))
        joined = join_plan("left", left, right, on)
        filtered = filter_plan(joined, not_null(col("b.id")))
        self.assertEqual((output_columns(filtered), decode_plan(filtered)), (["a.id", "a.x", "b.id"], filtered))
        changed = decode_plan(joined); changed["left"]["columns"].append("a.extra"); self.assertEqual(left["columns"], ["a.id", "a.x"])
        bad = (None, {}, {"node": "other"}, {"node": "scan", "table": "a", "columns": []}, {"node": "scan", "table": "a", "columns": ("a.id",)},
               {"node": "scan", "table": "a", "columns": ["a.id", "a.id"]}, {"node": "scan", "table": "a", "columns": ["b.id"]},
               {"node": "scan", "table": True, "columns": ["a.id"]}, {"node": "filter", "input": left, "predicate": {"op": "bad"}},
               {"node": "filter", "input": left, "predicate": compare("eq", col("b.id"), lit(1))},
               {"node": "join", "kind": "left", "left": left, "right": left, "on": always()},
               {"node": "join", "kind": "outer", "left": left, "right": right, "on": on},
               {"node": "join", "kind": "left", "left": left, "right": right, "on": compare("eq", col("c.id"), lit(1))})
        refuses(self, decode_plan, [(plan,) for plan in bad], ContractError, "malformed_plan"); refuses(self, output_columns, ((None,), ({},)))
        refuses(self, plan_digest, (({},),), ContractError, "malformed_plan"); refuses(self, scan, (("a", None), ("a", []), ("a", ["id"]), (True, ["a.id"])))
        refuses(self, filter_plan, ((left, {"op": "bad"}), (None, always()), (left, compare("eq", col("b.id"), lit(1)))))
        refuses(self, join_plan, (("outer", left, right, on), ("left", left, left, on)))
    def test_depth_and_table_limits(self):
        plan = scan("a", ["a.id"])
        for _ in range(MAX_DEPTH - 1): plan = filter_plan(plan, always())
        self.assertEqual(decode_plan(plan), plan)
        refuses(self, filter_plan, ((plan, always()),), ValueError)
        scans = [scan(f"t{at}", [f"t{at}.id"]) for at in range(MAX_TABLES)]
        wide = scans[0]
        for right in scans[1:]: wide = join_plan("inner", wide, right, always())
        self.assertEqual(len(output_columns(wide)), MAX_TABLES)
        refuses(self, join_plan, (("inner", wide, scan("extra", ["extra.id"]), always()),), ValueError)
class BinderTest(unittest.TestCase):
    def test_spec_example_literal_and_detachment(self):
        expected = {"node": "join", "kind": "left", "left": {"node": "scan", "table": "emp", "columns": ["emp.id", "emp.dept"]}, "right": {"node": "scan", "table": "dept", "columns": ["dept.id", "dept.region"]}, "on": {"op": "and", "args": [
                {"op": "eq", "left": {"col": "emp.dept"}, "right": {"col": "dept.id"}}, {"op": "gt", "left": {"col": "emp.id"}, "right": {"lit": 1}},
                {"op": "eq", "left": {"col": "dept.region"}, "right": {"lit": 7}}]}}
        bound = bind(CATALOG, QUERY); self.assertEqual(bound, expected)
        bound["on"]["args"][0]["left"]["col"] = "emp.id"; self.assertEqual(bind(CATALOG, QUERY), expected)
    def test_resolution_scoping_and_error_order(self):
        self.assertEqual(resolve(CATALOG, ("emp",), "dept"), "emp.dept"); self.assertEqual(resolve(CATALOG, ["emp", "dept"], "dept.id"), "dept.id")
        refuses(self, resolve, ((CATALOG, ["emp", "dept"], "id"),), ContractError, "ambiguous_column")
        for name in ("region", "other.id", "emp.region", "bad.name.x", "", None, True): refuses(self, resolve, ((CATALOG, ["emp"], name),), ContractError, "unknown_column")
        query = {"from": "emp", "joins": [], "where": {"op": "not_null", "arg": {"col": "dept"}}}
        self.assertEqual(bind(CATALOG, query)["predicate"], {"op": "not_null", "arg": {"col": "emp.dept"}})
        forward = {"from": "emp", "joins": [{"kind": "inner", "table": "dept", "on": {"op": "eq", "left": {"col": "dept.id"}, "right": {"col": "later.id"}}}, {"kind": "inner", "table": "later", "on": always()}], "where": None}
        refuses(self, bind, (({**CATALOG, "later": ["id"]}, forward),), ContractError, "unknown_column")
        duplicate = {"from": "emp", "joins": [{"kind": "inner", "table": "emp", "on": always()}], "where": None}
        refuses(self, bind, ((CATALOG, duplicate),), ContractError, "duplicate_table")
        missing = {"from": "ghost", "joins": duplicate["joins"], "where": None}; refuses(self, bind, ((CATALOG, missing),), ContractError, "unknown_table")
        early = {"from": "emp", "joins": [{"kind": "inner", "table": "dept", "on": {"op": "eq", "left": {"col": "emp.missing"}, "right": {"lit": 1}}}, {"kind": "inner", "table": "emp", "on": always()}], "where": None}
        refuses(self, bind, ((CATALOG, early),), ContractError, "unknown_column")
        malformed = {**missing, "where": {"op": "and", "args": [always()]}}; refuses(self, bind, ((CATALOG, malformed),), ContractError, "malformed_query")
    def test_malformed_queries_and_catalogs(self):
        bad = (None, {}, {**QUERY, "extra": 1}, {"from": None, "joins": [], "where": None}, {"from": "emp", "joins": (), "where": None},
               {"from": "emp", "joins": [{}], "where": None}, {"from": "emp", "joins": [{"kind": "outer", "table": "dept", "on": always()}], "where": None},
               {"from": "emp", "joins": [], "where": {"op": "eq", "left": {"col": True}, "right": {"lit": 1}}},
               {"from": "emp", "joins": [], "where": {"op": "eq", "left": {"lit": True}, "right": {"lit": 1}}})
        refuses(self, bind, [(CATALOG, query) for query in bad], ContractError, "malformed_query")
        catalogs = (None, {}, {"Emp": ["id"]}, {"emp": []}, {"emp": "id"}, {"emp": ["id", "id"]}, {"emp": ["id", True]}, {str(at): ["id"] for at in range(9)})
        refuses(self, bind, [(catalog, {"from": "emp", "joins": [], "where": None}) for catalog in catalogs])
''' + _TEST_MAIN
BINDER_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, BINDER_PATH: GOLD_BINDER}
SEED_BINDER_TEST = _TEST_HEAD + '''from outerjoin.contract import COMPARISONS, LEGACY, ContractError, compare, conjuncts, evaluate, ref, val
from outerjoin.binder import bind, resolve
CATALOG = {"emp": ["id", "dept"], "dept": ["id", "region"]}
class LegacyBinderTest(unittest.TestCase):
    def test_legacy_wire_and_resolution(self):
        self.assertEqual(LEGACY, "outer_join_v0")
        self.assertEqual(COMPARISONS, ("=", "<>", "<", "<=", ">", ">="))
        query = {"from": "emp", "joins": [{"kind": "left", "table": "dept", "on": {"op": "and", "args": [
            {"op": "eq", "left": {"col": "dept"}, "right": {"col": "dept.id"}},
            {"op": "gt", "left": {"col": "emp.id"}, "right": {"lit": 1}}]}}], "where": None}
        self.assertEqual(bind(CATALOG, query), {"type": "join", "how": "left",
            "lhs": {"type": "scan", "table": "emp", "cols": ["emp.id", "emp.dept"]},
            "rhs": {"type": "scan", "table": "dept", "cols": ["dept.id", "dept.region"]},
            "cond": {"all": [{"cmp": "=", "a": {"ref": "emp.dept"}, "b": {"ref": "dept.id"}},
                              {"cmp": ">", "a": {"ref": "emp.id"}, "b": {"val": 1}}]}})
        self.assertEqual(resolve(CATALOG, ["emp"], "id"), "emp.id")
        with self.assertRaises(ContractError) as caught: resolve(CATALOG, ["emp", "dept"], "id")
        self.assertEqual(caught.exception.code, "ambiguous_column")
    def test_two_valued_legacy_evaluation(self):
        predicate = compare("=", ref("a.x"), ref("a.y"))
        self.assertTrue(evaluate(predicate, {"a.x": None, "a.y": None}))
        self.assertFalse(evaluate(compare("<", ref("a.x"), val(1)), {"a.x": None}))
        both = {"all": [predicate, compare("<>", ref("a.x"), val(2))]}
        self.assertEqual(conjuncts(both), [predicate, both["all"][1]])
        self.assertTrue(evaluate(both, {"a.x": None, "a.y": None}))
''' + _TEST_MAIN
assert GOLD_CONTRACT.count("MAX_DEPTH = 16") == 1
assert all("outer_join_rewrite_v1" not in text for text in (SEED_CONTRACT, SEED_BINDER_TEST))
assert "#" not in GOLD_CONTRACT + GOLD_BINDER + SEED_CONTRACT + GOLD_BINDER_TEST + SEED_BINDER_TEST
