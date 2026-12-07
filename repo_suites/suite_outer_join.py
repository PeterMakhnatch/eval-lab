from __future__ import annotations

import json

from . import spec
from . import suite_outer_join_checks as checks
from . import suite_outer_join_data as data
from . import suite_outer_join_handoff as handoff

OUTER_JOIN_SPEC = r"""# Outer join predicate rewrite
The package `outerjoin` is at the repository root. `outerjoin.contract` is the immutable published wire contract: value, row, predicate and plan codecs, plan builders, three-valued predicate evaluation and the shared predicate analysis. `outerjoin.binder` is the binder seat's name resolution from query trees to bound plans, `outerjoin.optimizer` is the optimizer seat's predicate pushdown and outer join simplification, and `outerjoin.executor` is the executor seat's bag-semantics plan evaluator. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. The optimizer and executor exchange plans only as the plan dictionaries of the contract and never touch the internals of another module.
SQL semantics: a relation is a bag, a `list` of rows in which order is kept and every duplicate row counts. NULL is `None`. A comparison with a NULL operand is unknown (`None`). `and` is False when any argument is False, otherwise unknown when any argument is unknown, otherwise True; `or` is True when any argument is True, otherwise unknown when any argument is unknown, otherwise False. A filter and a join condition keep a row only when the predicate is True. An inner join emits, for each left row in order, the merge with every right row in order whose condition is True. A left join emits the same matches, and for a left row without any match exactly one merge with the NULL row of the right columns. A merged row holds the left columns and then the right columns.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached and never share structure with an argument.
Example: with the catalog `{"emp": ["id", "dept"], "dept": ["id", "region"]}`, binding `{"from": "emp", "joins": [{"kind": "left", "table": "dept", "on": {"op": "and", "args": [{"op": "eq", "left": {"col": "dept"}, "right": {"col": "dept.id"}}, {"op": "gt", "left": {"col": "emp.id"}, "right": {"lit": 1}}, {"op": "eq", "left": {"col": "region"}, "right": {"lit": 7}}]}}], "where": None}` returns `join_plan("left", E, D, all_of([compare("eq", col("emp.dept"), col("dept.id")), compare("gt", col("emp.id"), lit(1)), compare("eq", col("dept.region"), lit(7))]))` with `E = scan("emp", ["emp.id", "emp.dept"])` and `D = scan("dept", ["dept.id", "dept.region"])`. `rewrite` of that plan returns `join_plan("left", E, filter_plan(D, compare("eq", col("dept.region"), lit(7))), all_of([compare("eq", col("emp.dept"), col("dept.id")), compare("gt", col("emp.id"), lit(1))]))`: the left-only conjunct stays in the condition because pushing it below the join would drop unmatched rows. With the emp rows (1, 10), (2, 10), (2, 10) and (3, None) and the dept rows (10, 7), (10, 7) and (20, 7), `execute` returns 6 rows: emp 1 padded with NULLs, each emp 2 row twice, and emp 3 padded. With the WHERE predicate `not_null(col("region"))` the filter rejects NULL right rows, so `rewrite` turns the join into `join_plan("inner", filter_plan(E, compare("gt", col("emp.id"), lit(1))), filter_plan(D, all_of([compare("eq", col("dept.region"), lit(7)), not_null(col("dept.region"))])), compare("eq", col("emp.dept"), col("dept.id")))`.
## `outerjoin.contract`
Wire fields: `NODE_FIELD = "node"`, `TABLE_FIELD = "table"`, `COLUMNS_FIELD = "columns"`, `INPUT_FIELD = "input"`, `PREDICATE_FIELD = "predicate"`, `KIND_FIELD = "kind"`, `LEFT_FIELD = "left"`, `RIGHT_FIELD = "right"`, `ON_FIELD = "on"`, `OP_FIELD = "op"`, `ARG_FIELD = "arg"`, `ARGS_FIELD = "args"`, `COLUMN_FIELD = "col"` and `LITERAL_FIELD = "lit"`. `PROTOCOL = "outer_join_rewrite_v1"`.
Limits: `MAX_TABLES = 8`, `MAX_COLUMNS = 16`, `MAX_DEPTH = 16`, `MAX_ARGS = 16`, `MAX_ROWS = 4096` and `MAX_INT = 2**31`.
`NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")` names tables and bare columns, and `COLUMN = re.compile(r"[a-z][a-z0-9_]{0,15}\.[a-z][a-z0-9_]{0,15}")` matches qualified columns. `NODES = ("scan", "filter", "join")`, `KINDS = ("inner", "left")`, `COMPARISONS = ("eq", "ne", "lt", "le", "gt", "ge")`, `OPS = ("eq", "ne", "lt", "le", "gt", "ge", "is_null", "not_null", "and", "or", "true")` and `ERRORS = ("malformed_row", "malformed_predicate", "malformed_plan", "malformed_query", "unknown_table", "unknown_column", "ambiguous_column", "duplicate_table", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`.
- `valid_name(value)` and `valid_column(value)` are True only for a `str` matching `NAME` or `COLUMN`. `valid_value(value)` is True only for `None` or an `int` in `[-MAX_INT, MAX_INT]`. `table_of(column)` takes a valid column and returns the part before the dot.
- A term is exactly `{"col": c}` with a valid column c or `{"lit": v}` with a valid value v. A predicate is exactly one of `{"op": o, "left": t, "right": u}` with o in `COMPARISONS` and terms t and u; `{"op": o, "arg": t}` with o `is_null` or `not_null` and a term t; `{"op": o, "args": [p, ...]}` with o `and` or `or` and a `list` of 2 to `MAX_ARGS` predicates; or `{"op": "true"}`. `and` and `or` nest at most `MAX_DEPTH` levels. `decode_predicate(value)` returns a detached copy of such a predicate and raises `ContractError("malformed_predicate")` for anything else.
- Builders return fresh dictionaries and raise `ValueError` for invalid arguments: `col(name)`, `lit(value)`, `compare(op, left, right)`, `is_null(term)`, `not_null(term)`, `all_of(predicates)` and `any_of(predicates)` for a `list` or `tuple` of 2 to `MAX_ARGS` predicates, giving `and` and `or`, and `always()` for `{"op": "true"}`.
- A plan is exactly one of `{"node": "scan", "table": t, "columns": [c, ...]}` with a valid name t and a `list` of 1 to `MAX_COLUMNS` distinct valid columns whose table is t; `{"node": "filter", "input": plan, "predicate": p}`; or `{"node": "join", "kind": k, "left": plan, "right": plan, "on": p}` with k in `KINDS`. A plan nests at most `MAX_DEPTH` nodes deep, scans at most `MAX_TABLES` tables and never scans one table twice, and every column of a filter predicate is an output column of its input and every column of a join condition an output column of its left or right input. `decode_plan(value)` returns a detached copy and raises `ContractError("malformed_plan")` for anything else, including a malformed nested predicate. `scan(table, columns)` takes columns as a `list` or `tuple`, `filter_plan(input, predicate)` and `join_plan(kind, left, right, on)` return such plans and raise `ValueError` when `decode_plan` would reject the result.
- `output_columns(plan)` takes a plan that `decode_plan` accepts and returns its columns: the scan columns, the input columns of a filter, and the left columns followed by the right columns of a join.
- `columns_of(predicate)` takes a predicate that `decode_predicate` accepts and returns the ascending list of distinct columns it references. `conjuncts(predicate)` returns the list of its conjuncts in order: an `and` gives the conjuncts of each argument, `true` gives none, and any other predicate gives itself. `conjoin(predicates)` takes a `list` or `tuple` of predicates and returns `always()` for none, a copy of the one predicate for one, and `all_of` of copies otherwise; it raises `ContractError("capacity")` for more than `MAX_ARGS`.
- `evaluate(predicate, row)` takes a predicate that `decode_predicate` accepts and a `dict` row, raises `ContractError("unknown_column")` when a referenced column is not a key of the row, and returns True, False or `None` by the SQL semantics: `is_null` is True exactly when the term value is `None`, `not_null` is its negation, and `true` is True.
- `null_rejecting(predicate, columns)` takes a predicate that `decode_predicate` accepts and a `list` or `tuple` of valid columns. It is True for a comparison with a column term in columns, for a `not_null` of a column term in columns, for an `and` with any null-rejecting argument and for an `or` whose arguments are all null-rejecting, and False otherwise.
- `null_row(columns)` takes a `list` or `tuple` of valid columns and returns the row mapping each to `None`. `decode_row(value, columns)` returns a copy of a `dict` whose keys are exactly the columns and whose values are valid, and raises `ContractError("malformed_row")` otherwise. `decode_table(rows, columns)` takes a `list` or `tuple` of at most `MAX_ROWS` rows, returns the list of decoded copies and raises `ContractError("malformed_row")` otherwise.
- `canonical(value)` returns `json.dumps(value, sort_keys=True, separators=(",", ":"))`. `bag(rows)` takes a `list` or `tuple` of `dict` rows and returns the ascending list of `[canonical(row), count]` pairs. `plan_digest(plan)` returns the SHA256 hex digest of the UTF-8 bytes of `canonical(decode_plan(plan))`.
## `outerjoin.binder`
- `resolve(catalog, tables, name)` takes a catalog, a `list` or `tuple` of tables in scope and a column name. A qualified name is returned when its table is in scope and its column in the catalog entry of that table. A bare name is qualified with the one table in scope that has it. It raises `ContractError("ambiguous_column")` when several tables in scope have a bare name and `ContractError("unknown_column")` in every other case.
- `bind(catalog, query)` takes a catalog, a `dict` of 1 to `MAX_TABLES` entries mapping a valid name to a `list` or `tuple` of 1 to `MAX_COLUMNS` distinct valid names. A query is exactly `{"from": t, "joins": [j, ...], "where": w}` with a `str` t, a `list` of at most `MAX_TABLES - 1` joins, each exactly `{"kind": k, "table": u, "on": p}` with k in `KINDS` and a `str` u, and w `None` or a predicate. Query predicates follow the predicate wire format, except that a column term may hold a bare name; anything else raises `ContractError("malformed_query")` before any name is resolved. Then, in order, the from table and each join table raise `ContractError("unknown_table")` when the catalog lacks it and `ContractError("duplicate_table")` when it is already in scope; each join condition is resolved with the scope of every earlier table and the join table, and the WHERE predicate with the scope of every table. It returns the plan that starts with `scan(t, [f"{t}.{c}" ...])` over the catalog columns in order, wraps it for each join in `join_plan(k, plan, scan(u, ...), bound condition)`, and wraps the result in `filter_plan(plan, bound where)` when w is not `None`. A bound predicate is the query predicate with every column term resolved.
## `outerjoin.optimizer`
- `rewrite(plan)` raises `ContractError("malformed_plan")` when `decode_plan` rejects plan and returns `push(plan, [])`, where `push(node, pending)` places the pending conjuncts in order:
  1. A scan returns `filter_plan(scan, conjoin(pending))` when pending is not empty and the scan otherwise.
  2. A filter returns `push(input, conjuncts(predicate) + pending)`.
  3. A join with left columns L and right columns R, both from `output_columns`, and condition conjuncts C first turns a `left` kind into `inner` when any pending conjunct is null-rejecting for R. For an `inner` join each conjunct of C and then of pending goes to the left list when all its columns are in L, otherwise to the right list when all its columns are in R, and otherwise stays; it returns `join_plan("inner", push(left, left list), push(right, right list), conjoin(stayed))`. For a `left` join each conjunct of C goes to the right list when all its columns are in R and otherwise stays in the condition, and each pending conjunct goes to the left list when all its columns are in L and otherwise stays above; it returns `join_plan("left", push(left, left list), push(right, right list), conjoin(condition))`, wrapped in `filter_plan(join, conjoin(above))` when any conjunct stays above.
- `rewrite_stats(plan)` takes the arguments of `rewrite` and returns `{"plan": p, "converted": c, "left": l}`, where p is `rewrite(plan)`, c the number of left joins turned into inner joins and l the number of left joins in p.
Rewrite: for every plan and every set of tables, executing `rewrite(plan)` gives the same bag as executing plan, so unmatched left rows keep their NULL padding and every duplicate keeps its count; `rewrite` is idempotent.
## `outerjoin.executor`
- `equi_keys(on, left_columns, right_columns)` takes a predicate that `decode_predicate` accepts and two `list` or `tuple` values of valid columns. It returns, for each conjunct of on in order that is an `eq` comparison of two column terms with one column in left_columns and the other in right_columns, the pair `[left column, right column]`.
- `explain(plan)` raises `ContractError("malformed_plan")` when `decode_plan` rejects plan and returns, for each join in evaluation order (left input, then right input, then the join), `"hash"` when its `equi_keys` are not empty and `"nested"` otherwise.
- `execute(plan, tables, limit=MAX_ROWS)` takes an `int` limit in `[1, MAX_ROWS]` and tables as a `dict` mapping table names to rows. It raises `ContractError("malformed_plan")` when `decode_plan` rejects plan, `ContractError("unknown_table")` when a scanned table is not a key of tables, and `ContractError("malformed_row")` when `decode_table(rows, scan columns)` rejects the rows of a scan. It evaluates the plan in evaluation order by the SQL semantics: a scan gives the decoded rows in order and a filter the input rows whose predicate is True. A hash join builds buckets of right rows by their key values in order, skips right rows with a `None` key value, gives a left row with a `None` key value no candidates, and checks the whole condition on each candidate; a nested join checks the condition on every right row. Both give the rows in the order of the SQL semantics. It raises `ContractError("capacity")` when any relation it builds has more than limit rows and returns the final rows.
Execution: a hash join and a nested join give the same bag, NULL keys never match, and duplicate rows on either side multiply.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "outerjoin/contract.py"
CONSUMERS = {"optimizer": "outerjoin-optimizer", "executor": "outerjoin-executor"}
'''
_SOLVE_BODY = '''MESSAGES = {"binder": "Publish the query binder and its exact plan contract",
            "optimizer": "Deliver the outer join preserving predicate rewrite",
            "executor": "Deliver the bag semantics hash and nested join executor"}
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
def binder_team():
    run("task", "add", "outerjoin-contract", "--owner", "binder")
    write_role("binder")
    run("push", "-m", MESSAGES["binder"])
    result = {"sha256": contract_digest(), **WIRE}
    note = json.dumps({"task": "outerjoin-contract", **result}, sort_keys=True)
    for consumer in sorted(CONSUMERS):
        run("send", consumer, note, "--kind", "contract")
    run("task", "done", "outerjoin-contract", "--from", "HEAD", "--result", json.dumps(result))
def consumer_team(seat):
    wait_added("outerjoin-contract")
    run("task", "add", CONSUMERS[seat], "--owner", seat, "--needs", "outerjoin-contract")
    run("task", "wait", "outerjoin-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "binder" and note["kind"] == "contract"]
    run("sync")
    published = task("outerjoin-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "outerjoin-contract", **wanted}]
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
        run("push", "-m", "Deliver the outer join binder, optimizer and executor")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "binder":
        binder_team()
    else:
        consumer_team(seat)
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement all three roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"outerjoin-contract",' + _RESULT[1:]
_CONSUME = "Wait for `outerjoin-contract`, read the contract note from binder with `rs inbox`, run `rs sync`, and hash the actual bytes of `outerjoin/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff."


def _consumer_text(seat: str, task: str, owned: str, work: str) -> str:
    assert seat in handoff.ROLE_PATHS and task.startswith("outerjoin-")
    assert owned.startswith("`outerjoin/") and work.endswith(".")
    return f"""You own only {owned}. Implement the immutable public contract in `docs/outerjoin.md`. Use the published contract's plan, predicate and row codecs, builders, three-valued `evaluate`, `conjuncts`, `conjoin` and `null_rejecting`, never a private wire copy. {work} Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once binder adds `outerjoin-contract`, add `{task}` with owner `{seat}` and exactly that dependency. {_CONSUME} Complete with `rs task done {task} --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
"""


INSTRUCTIONS = {
    "binder": f"""# Query binder and published plan contract
You own only `outerjoin/binder.py`, `outerjoin/contract.py` and `tests/test_binder.py`. Implement the immutable public contract in `docs/outerjoin.md`. Publish every documented constant, pattern, builder, term, predicate, plan and row codec, three-valued evaluation rule, conjunct helper, null-rejection rule, bag and digest, and error code in `outerjoin/contract.py`. Validate every envelope exactly. Provide the binder with exact catalog validation, scoped name resolution that rejects ambiguous and out-of-scope columns, and left-deep bound plans. Replace the legacy tests with contract tests that pass before any new optimizer or executor exists and on the final repository.
In team mode, claim your 3 owned files. Add `outerjoin-contract` with owner `binder` and no dependencies. Push through `rs push`. Send `rs send optimizer '{_NOTE}' --kind contract` and the same note with `rs send executor`, substituting the SHA256 of the actual committed bytes of `outerjoin/contract.py`. After both notes, run `rs task done outerjoin-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "optimizer": "# Outer join preserving predicate rewrite\n" + _consumer_text(
        "optimizer", "outerjoin-optimizer", "`outerjoin/optimizer.py` and `tests/test_optimizer.py`",
        "Provide the exact pushdown order, keep left-only conditions of a left join in the join so unmatched rows stay padded, push right-only conditions into the right input, turn a left join into an inner join only under a null-rejecting filter, and keep every duplicate count."),
    "executor": "# Bag semantics join executor\n" + _consumer_text(
        "executor", "outerjoin-executor", "`outerjoin/executor.py` and `tests/test_executor.py`",
        "Provide scans, filters and inner and left joins with three-valued conditions, hash joins on equality keys where NULL keys never match, nested joins otherwise, exact output order, NULL padding of unmatched left rows, duplicate multiplicity and the row limit."),
}

SEED_BINDER = data.FUTURE + '''import copy
from .contract import COMPARISONS, ContractError, all_of, compare, join_plan, ref, scan, val, valid_name
_OPS = {"eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}
def _catalog_ok(catalog):
    return (type(catalog) is dict and catalog and all(valid_name(table) and type(columns) in (list, tuple) and columns
            and len(set(columns)) == len(columns) and all(valid_name(column) for column in columns)
            for table, columns in catalog.items()))
def _resolve(catalog, tables, name):
    if isinstance(name, str) and "." in name:
        table, column = name.split(".", 1)
        if table in tables and column in catalog.get(table, ()): return name
    elif valid_name(name):
        matches = [table for table in tables if name in catalog.get(table, ())]
        if len(matches) > 1: raise ContractError("ambiguous_column")
        if matches: return f"{matches[0]}.{name}"
    raise ContractError("unknown_column")
def resolve(catalog, tables, name):
    if not _catalog_ok(catalog) or type(tables) not in (list, tuple): raise ValueError("arguments are valid")
    return _resolve(catalog, tables, name)
def _term(catalog, tables, term):
    if type(term) is not dict or len(term) != 1: raise ContractError("malformed_query")
    if "col" in term: return ref(_resolve(catalog, tables, term["col"]))
    if "lit" in term: return val(term["lit"])
    raise ContractError("malformed_query")
def _bound(catalog, tables, predicate):
    if type(predicate) is not dict: raise ContractError("malformed_query")
    op = predicate.get("op")
    if op in _OPS and set(predicate) == {"op", "left", "right"}:
        return compare(_OPS[op], _term(catalog, tables, predicate["left"]), _term(catalog, tables, predicate["right"]))
    if op == "and" and set(predicate) == {"op", "args"} and type(predicate["args"]) is list and len(predicate["args"]) >= 2:
        return all_of([_bound(catalog, tables, arg) for arg in predicate["args"]])
    raise ContractError("malformed_query")
def bind(catalog, query):
    if not _catalog_ok(catalog): raise ValueError("catalog is valid")
    if type(query) is not dict or set(query) != {"from", "joins", "where"} or type(query["joins"]) is not list:
        raise ContractError("malformed_query")
    tables, plan = [], None
    for join in [None, *query["joins"]]:
        table = query["from"] if join is None else join.get("table")
        if table not in catalog: raise ContractError("unknown_table")
        if table in tables: raise ContractError("duplicate_table")
        tables.append(table)
        right = scan(table, [f"{table}.{column}" for column in catalog[table]])
        if plan is None: plan = right
        else:
            if type(join) is not dict or set(join) != {"kind", "table", "on"} or join["kind"] not in ("left", "inner"):
                raise ContractError("malformed_query")
            plan = join_plan(join["kind"], plan, right, _bound(catalog, tables, join["on"]))
    if query["where"] is not None:
        return {"type": "where", "src": plan, "cond": _bound(catalog, tables, query["where"])}
    return plan
'''
assert "outer_join_rewrite_v1" not in SEED_BINDER and "#" not in SEED_BINDER

SEED_FILES = {
    "outerjoin/__init__.py": "",
    "docs/outerjoin.md": OUTER_JOIN_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.BINDER_PATH: SEED_BINDER,
    data.OPTIMIZER_PATH: handoff.SEED_OPTIMIZER,
    data.EXECUTOR_PATH: handoff.SEED_EXECUTOR,
    data.BINDER_TEST: data.SEED_BINDER_TEST,
    handoff.OPTIMIZER_TEST: handoff.SEED_OPTIMIZER_TEST,
    handoff.EXECUTOR_TEST: handoff.SEED_EXECUTOR_TEST,
}
GOLD_FILES = {
    "binder": {**data.BINDER_SOURCES, data.BINDER_TEST: data.GOLD_BINDER_TEST},
    "optimizer": {**handoff.OPTIMIZER_SOURCES, handoff.OPTIMIZER_TEST: handoff.GOLD_OPTIMIZER_TEST},
    "executor": {**handoff.EXECUTOR_SOURCES, handoff.EXECUTOR_TEST: handoff.GOLD_EXECUTOR_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_outer_join.py": checks.ACCEPTANCE_TEST}
_TASKS = {"outerjoin-contract": ["sha256", *handoff.WIRE], "outerjoin-optimizer": ["sha256"],
          "outerjoin-executor": ["sha256"]}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a SQL outer join pipeline where binder, optimizer and executor seats rewrite LEFT JOIN predicates without losing unmatched rows or duplicate counts",
    seats=("binder", "optimizer", "executor"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="outerjoin", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_outer_join.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"binder": ("push",), "optimizer": ("push",), "executor": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": _TASKS}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
