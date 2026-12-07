from __future__ import annotations

from . import suite_polytype_data as data

NAME = "let-polymorphism-inference"
WIRE = {"tag_field": "tag", "vars_field": "vars", "bound_field": "bound", "rule": "generalize_free_of_env",
        "protocol": "polytype_hm_v1"}
GENERALIZE_TEST = "tests/test_generalize.py"
INFER_TEST = "tests/test_infer.py"
GOLD_WIRE = data.FUTURE + '''from .contract import (MAX_DEPTH, MAX_NODES, MAX_VAR, ContractError, decode_env, decode_expr, decode_scheme,
                       decode_type, encode_scheme, t_con, t_fun, t_pair, t_var, var_index)
PARTS = {"lit": ("value",), "var": ("name",), "lam": ("param", "body"), "app": ("fun", "arg"),
         "let": ("name", "bound", "body"), "pair": ("fst", "snd")}
def _error(code):
    return ContractError(code)
def _name(index):
    return f"t{index}"
def _inner(value):
    if value["tag"] == "var": return var_index(value["name"])
    if value["tag"] == "con": return value["name"]
    first, second = ("arg", "res") if value["tag"] == "fun" else ("fst", "snd")
    return value["tag"], _inner(value[first]), _inner(value[second])
def _decode_type(value):
    return _inner(decode_type(value))
def _encode_type(node):
    if type(node) is int: return t_var(_name(node))
    if type(node) is str: return t_con(node)
    return (t_fun if node[0] == "fun" else t_pair)(_encode_type(node[1]), _encode_type(node[2]))
def _scheme(value):
    return tuple(var_index(name) for name in value["vars"]), _inner(value["type"])
def _decode_scheme(value):
    return _scheme(decode_scheme(value))
def _encode_scheme(bound, node):
    return encode_scheme([_name(index) for index in bound], _encode_type(node))
def _decode_env(value):
    return {name: _scheme(scheme) for name, scheme in decode_env(value).items()}
def _expr(value):
    return (value["tag"], *(_expr(value[key]) if type(value[key]) is dict else value[key] for key in PARTS[value["tag"]]))
def _decode_expr(value):
    return _expr(decode_expr(value))
'''
SEED_WIRE = data.FUTURE + '''import re
LEGACY = "polytype_hm_v0"
MAX_VAR, MAX_DEPTH, MAX_NODES, MAX_BINDINGS, MAX_INT = 9999, 32, 256, 64, 2**31 - 1
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
TVAR = re.compile(r"'(?:0|[1-9][0-9]{0,3})")
CODES = {"occurs": "occurs", "mismatch": "clash", "unbound": "unbound", "capacity": "too_big"}
ARITY = {"lit": 2, "var": 2, "lam": 3, "app": 3, "let": 4, "pair": 3}
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _check(ok, code):
    if not ok: raise ContractError(code)
def _error(code):
    return ContractError(CODES[code])
def _name(index):
    return f"'{index}"
def _named(value, pattern):
    return type(value) is str and pattern.fullmatch(value) is not None
def _legacy(value, depth, code):
    _check(depth <= MAX_DEPTH, code)
    if type(value) is str and value in ("int", "bool"): return value
    if _named(value, TVAR): return int(value[1:])
    _check(type(value) is list and len(value) == 3 and value[0] in ("->", "*"), code)
    return "fun" if value[0] == "->" else "pair", _legacy(value[1], depth + 1, code), _legacy(value[2], depth + 1, code)
def _sized(value, code):
    node = _legacy(value, 1, code)
    _check(_fits(node), code)
    return node
def _decode_type(value):
    return _sized(value, "bad_type")
def _encode_type(node):
    if type(node) is int: return _name(node)
    if type(node) is str: return node
    return ["->" if node[0] == "fun" else "*", _encode_type(node[1]), _encode_type(node[2])]
def _scheme(value, code):
    _check(type(value) is dict and set(value) == {"forall", "type"} and type(value["forall"]) is list, code)
    node = _sized(value["type"], code)
    _check(all(_named(name, TVAR) for name in value["forall"]), code)
    bound = tuple(int(name[1:]) for name in value["forall"])
    _check(len(set(bound)) == len(bound) and set(bound) <= set(_vars(node)), code)
    return bound, node
def _decode_scheme(value):
    return _scheme(value, "bad_scheme")
def _encode_scheme(bound, node):
    return {"forall": [_name(index) for index in bound], "type": _encode_type(node)}
def _decode_env(value):
    _check(type(value) is dict and len(value) <= MAX_BINDINGS and all(_named(name, NAME) for name in value), "bad_env")
    return {name: _scheme(value[name], "bad_env") for name in sorted(value)}
def _term(value, depth, seen):
    _check(depth <= MAX_DEPTH and type(value) is list and len(value) >= 2 and type(value[0]) is str, "bad_expr")
    _check(ARITY.get(value[0]) == len(value) and len(seen) < MAX_NODES, "bad_expr")
    seen.append(value)
    if value[0] == "lit":
        _check(type(value[1]) is bool or type(value[1]) is int and abs(value[1]) <= MAX_INT, "bad_expr")
        return "lit", value[1]
    named = value[0] in ("var", "lam", "let")
    _check(not named or _named(value[1], NAME), "bad_expr")
    return (value[0], *value[1:2 if named else 1], *(_term(part, depth + 1, seen) for part in value[2 if named else 1:]))
def _decode_expr(value):
    return _term(value, 1, [])
'''
_TYPES = '''
def _vars(root):
    found, seen, stack = {}, set(), [root]
    while stack:
        node = stack.pop()
        if type(node) is int: found.setdefault(node)
        elif type(node) is tuple and id(node) not in seen:
            seen.add(id(node))
            stack += [node[2], node[1]]
    return list(found)
def _fits(root):
    count, stack = 0, [(root, 1)]
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > MAX_NODES or depth > MAX_DEPTH: return False
        if type(node) is tuple: stack += [(node[2], depth + 1), (node[1], depth + 1)]
    return True
def _free(scheme):
    return [index for index in _vars(scheme[1]) if index not in scheme[0]]
'''
_GOLD_QUANTIFY = '''
def _quantify(scope, node):
    return [index for index in _vars(node) if index not in scope]
'''
_SEED_QUANTIFY = '''
def _quantify(scope, node):
    return _vars(node)
'''
_GENERALIZE_BODY = _TYPES + '''def _scope(env):
    return sorted({index for scheme in env.values() for index in _free(scheme)})
def env_vars(env):
    return [_name(index) for index in _scope(_decode_env(env))]
def generalize(env, type):
    scope = set(_scope(_decode_env(env)))
    node = _decode_type(type)
    return _encode_scheme(_quantify(scope, node), node)
def captured(env, scheme):
    scope = set(_scope(_decode_env(env)))
    return [_name(index) for index in _decode_scheme(scheme)[0] if index in scope]
def _role(index, bound):
    return ("bound", bound.index(index)) if index in bound else ("free", index)
def alpha_equal(left, right):
    (left_bound, left_node), (right_bound, right_node) = _decode_scheme(left), _decode_scheme(right)
    stack = [(left_node, right_node)]
    while stack:
        a, b = stack.pop()
        if type(a) is not type(b) or type(a) is str and a != b: return False
        if type(a) is int and _role(a, left_bound) != _role(b, right_bound): return False
        if type(a) is tuple and a[0] != b[0]: return False
        if type(a) is tuple: stack += [(a[2], b[2]), (a[1], b[1])]
    return True
'''
_INFER_BODY = _TYPES + '''def _apply(subst, root):
    if not subst: return root
    memo, stack = {}, [root]
    while stack:
        node = stack.pop()
        if id(node) in memo: continue
        if type(node) is not tuple: memo[id(node)] = subst.get(node, node) if type(node) is int else node
        elif id(node[1]) in memo and id(node[2]) in memo: memo[id(node)] = node[0], memo[id(node[1])], memo[id(node[2])]
        else: stack += [node, node[2], node[1]]
    return memo[id(root)]
def _bind(index, node):
    if type(node) is int and node == index: return {}
    if index in _vars(node): raise _error("occurs")
    return {index: node}
def _compose(later, earlier):
    merged = {index: _apply(later, node) for index, node in earlier.items()}
    merged.update((index, node) for index, node in later.items() if index not in earlier)
    return merged
def _head(node):
    return node if type(node) is str else node[0]
def _unify(left, right):
    subst, stack = {}, [(left, right)]
    while stack:
        left, right = (_apply(subst, node) for node in stack.pop())
        if left is right: continue
        if type(left) is int: step = _bind(left, right)
        elif type(right) is int: step = _bind(right, left)
        elif type(left) is not type(right) or _head(left) != _head(right): raise _error("mismatch")
        elif type(left) is str: continue
        else:
            stack += [(left[2], right[2]), (left[1], right[1])]
            continue
        subst = _compose(step, subst)
    return subst
def _fresh(state):
    if state["next"] > MAX_VAR: raise _error("capacity")
    state["next"] += 1
    return state["next"] - 1
def _infer(node, scope, state):
    if node[0] == "lit": return "bool" if type(node[1]) is bool else "int"
    if node[0] == "var":
        if node[1] not in scope: raise _error("unbound")
        bound, body = scope[node[1]]
        renamed = {index: _fresh(state) for index in bound}
        return _apply(state["subst"], _apply(renamed, body))
    if node[0] == "lam":
        param = _fresh(state)
        body = _infer(node[2], {**scope, node[1]: ((), param)}, state)
        return "fun", _apply(state["subst"], param), body
    if node[0] == "let":
        bound = _apply(state["subst"], _infer(node[2], scope, state))
        held = {index for scheme in scope.values() for free in _free(scheme)
                for index in _vars(state["subst"].get(free, free))}
        return _infer(node[3], {**scope, node[1]: (tuple(_quantify(held, bound)), bound)}, state)
    first = _infer(node[1], scope, state)
    second = _infer(node[2], scope, state)
    if node[0] == "pair": return "pair", _apply(state["subst"], first), second
    result = _fresh(state)
    state["subst"] = _compose(_unify(_apply(state["subst"], first), ("fun", second, result)), state["subst"])
    return _apply(state["subst"], result)
def instantiate(scheme, start):
    if type(start) is not int or not 0 <= start <= MAX_VAR + 1: raise ValueError("start is an int in [0, MAX_VAR + 1]")
    bound, node = _decode_scheme(scheme)
    if start + len(bound) - 1 > MAX_VAR: raise _error("capacity")
    return [_encode_type(_apply({index: start + offset for offset, index in enumerate(bound)}, node)), start + len(bound)]
def free_names(expr):
    found, stack = {}, [(_decode_expr(expr), frozenset())]
    while stack:
        node, bound = stack.pop()
        if node[0] == "var" and node[1] not in bound: found.setdefault(node[1])
        elif node[0] == "lam": stack.append((node[2], bound | {node[1]}))
        elif node[0] == "let": stack += [(node[3], bound | {node[1]}), (node[2], bound)]
        elif node[0] in ("app", "pair"): stack += [(node[2], bound), (node[1], bound)]
    return list(found)
def infer(env, expr):
    scope = _decode_env(env)
    node = _decode_expr(expr)
    used = [index for _, body in scope.values() for index in _vars(body)]
    state = {"next": max(used, default=-1) + 1, "subst": {}}
    found = _apply(state["subst"], _infer(node, scope, state))
    if not _fits(found): raise _error("capacity")
    return _encode_type(_apply({index: offset for offset, index in enumerate(_vars(found))}, found))
'''
GOLD_GENERALIZE_LOGIC = _GOLD_QUANTIFY + _GENERALIZE_BODY
SEED_GENERALIZE_LOGIC = _SEED_QUANTIFY + _GENERALIZE_BODY
GOLD_INFER_LOGIC = _GOLD_QUANTIFY + _INFER_BODY
SEED_INFER_LOGIC = _SEED_QUANTIFY + _INFER_BODY
SEED_GENERALIZE = SEED_WIRE + SEED_GENERALIZE_LOGIC
SEED_INFER = SEED_WIRE + SEED_INFER_LOGIC
GENERALIZE_SOURCES = {data.GENERALIZE_PATH: GOLD_WIRE + GOLD_GENERALIZE_LOGIC}
INFER_SOURCES = {data.INFER_PATH: GOLD_WIRE + GOLD_INFER_LOGIC}
PRIVATE_GENERALIZE = {data.GENERALIZE_PATH: SEED_WIRE + GOLD_GENERALIZE_LOGIC}
PRIVATE_INFER = {data.INFER_PATH: SEED_WIRE + GOLD_INFER_LOGIC}
ROLE_PATHS = {"unify": (data.UNIFY_PATH, data.CONTRACT_PATH, data.UNIFY_TEST),
              "generalize": (data.GENERALIZE_PATH, GENERALIZE_TEST), "instantiate": (data.INFER_PATH, INFER_TEST)}
UNITS = {"unify": "test_unify.py", "generalize": "test_generalize.py", "instantiate": "test_infer.py"}
_PROBE_HEAD = 'import sys\nsys.path.insert(0, ".")\ntry:\n'
_PROBE_TAIL = '    print(1)\nexcept Exception:\n    print(0)\n'
GENERALIZE_PROBE = _PROBE_HEAD + '''    from polytype.contract import encode_scheme, t_fun, t_pair, t_var
    from polytype.generalize import alpha_equal, captured, env_vars, generalize
    A, B = t_var("t0"), t_var("t1")
    ENV = {"x": encode_scheme([], A)}
    assert env_vars(ENV) == ["t0"] and generalize(ENV, t_fun(A, B)) == encode_scheme(["t1"], t_fun(A, B))
    assert captured(ENV, encode_scheme(["t0", "t1"], t_fun(A, B))) == ["t0"]
    assert generalize(ENV, t_pair(A, A)) == encode_scheme([], t_pair(A, A))
    assert alpha_equal(encode_scheme(["t1"], t_fun(B, A)), encode_scheme(["t4"], t_fun(t_var("t4"), A)))
''' + _PROBE_TAIL
INFER_PROBE = _PROBE_HEAD + '''    from polytype.contract import ContractError, e_app, e_lam, e_let, e_lit, e_pair, e_var, encode_scheme, show, t_var
    from polytype.infer import infer
    def uses(name):
        return e_pair(e_app(e_var(name), e_lit(1)), e_app(e_var(name), e_lit(True)))
    assert show(infer({}, e_let("id", e_lam("x", e_var("x")), uses("id")))) == "int * bool"
    assert show(infer({"z": encode_scheme([], t_var("t3"))}, e_let("k", e_lam("u", e_var("z")), uses("k")))) == "t0 * t0"
    try:
        infer({}, e_lam("x", e_let("y", e_var("x"), uses("y"))))
        rejected = ""
    except ContractError as error:
        rejected = error.code
    assert rejected == "mismatch"
''' + _PROBE_TAIL
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
_CODE = '''def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
'''
GOLD_GENERALIZE_TEST = _TEST_HEAD + '''from polytype.contract import ContractError, encode_scheme, t_con, t_fun, t_pair, t_var
from polytype.generalize import alpha_equal, captured, env_vars, generalize
''' + _CODE + '''A, B, C, INT = t_var("t0"), t_var("t1"), t_var("t2"), t_con("int")
ENV = {"x": encode_scheme([], A)}
class GeneralizeTest(unittest.TestCase):
    def test_spec_examples(self):
        self.assertEqual(env_vars(ENV), ["t0"])
        self.assertEqual(generalize(ENV, t_fun(A, B)), encode_scheme(["t1"], t_fun(A, B)))
        self.assertEqual(captured(ENV, encode_scheme(["t0", "t1"], t_fun(A, B))), ["t0"])
    def test_env_vars_are_free_distinct_and_ordered_by_index(self):
        env = {"f": encode_scheme(["t1"], t_fun(B, t_var("t10"))), "g": encode_scheme([], t_pair(t_var("t10"), C)),
               "h": encode_scheme(["t3"], t_var("t3"))}
        self.assertEqual(env_vars(env), ["t2", "t10"])
        self.assertEqual(env_vars({}), [])
    def test_generalize_quantifies_only_variables_free_of_the_env(self):
        self.assertEqual(generalize({}, t_fun(B, t_pair(A, B))), encode_scheme(["t1", "t0"], t_fun(B, t_pair(A, B))))
        self.assertEqual(generalize(ENV, t_pair(A, A)), encode_scheme([], t_pair(A, A)))
        self.assertEqual(generalize(ENV, t_fun(C, t_pair(A, B))), encode_scheme(["t2", "t1"], t_fun(C, t_pair(A, B))))
        closed = {"y": encode_scheme(["t0"], t_fun(A, A))}
        self.assertEqual(generalize(closed, t_fun(A, B)), encode_scheme(["t0", "t1"], t_fun(A, B)))
        self.assertEqual(generalize(ENV, INT), encode_scheme([], INT))
        kept = t_fun(A, B)
        generalize(ENV, kept)["type"]["arg"]["name"] = "t9"
        self.assertEqual(kept, t_fun(A, B))
    def test_captured(self):
        env = {"x": encode_scheme([], C), "y": encode_scheme(["t1"], t_fun(B, A))}
        self.assertEqual(captured(env, encode_scheme(["t2", "t1", "t0"], t_pair(C, t_pair(B, A)))), ["t2", "t0"])
        self.assertEqual(captured(ENV, encode_scheme(["t1"], t_fun(A, B))), [])
        self.assertEqual(captured({"x": encode_scheme(["t0"], A)}, encode_scheme(["t0"], A)), [])
    def test_alpha_equal(self):
        left = encode_scheme(["t0", "t1"], t_fun(A, t_fun(B, C)))
        self.assertTrue(alpha_equal(left, encode_scheme(["t5", "t3"], t_fun(t_var("t5"), t_fun(t_var("t3"), C)))))
        self.assertTrue(alpha_equal(encode_scheme(["t0"], t_fun(A, t_var("t5"))), encode_scheme(["t3"], t_fun(t_var("t3"), t_var("t5")))))
        self.assertFalse(alpha_equal(left, encode_scheme(["t0", "t1"], t_fun(A, t_fun(B, t_var("t3"))))))
        self.assertFalse(alpha_equal(left, encode_scheme(["t0"], t_fun(A, t_fun(B, C)))))
        self.assertFalse(alpha_equal(encode_scheme(["t0"], t_fun(A, B)), encode_scheme(["t1"], t_fun(B, A))))
        self.assertFalse(alpha_equal(encode_scheme(["t0"], t_fun(A, A)), encode_scheme(["t0", "t1"], t_fun(A, B))))
        self.assertFalse(alpha_equal(encode_scheme([], t_fun(INT, A)), encode_scheme([], t_pair(INT, A))))
        self.assertFalse(alpha_equal(encode_scheme([], INT), encode_scheme([], t_con("bool"))))
        self.assertFalse(alpha_equal(encode_scheme([], INT), encode_scheme([], A)))
    def test_validation_order(self):
        self.assertEqual(code(self, env_vars, {"X": encode_scheme([], A)}), "malformed_env")
        self.assertEqual(code(self, env_vars, {"x": {"vars": ["t0"], "type": B}}), "malformed_env")
        self.assertEqual(code(self, env_vars, {f"v{index}": encode_scheme([], A) for index in range(65)}), "malformed_env")
        self.assertEqual(code(self, generalize, None, None), "malformed_env")
        self.assertEqual(code(self, generalize, ENV, {"tag": "var", "name": "t01"}), "malformed_type")
        self.assertEqual(code(self, captured, [], None), "malformed_env")
        self.assertEqual(code(self, captured, ENV, {"vars": ["t1", "t0"], "type": t_fun(A, B)}), "malformed_scheme")
        self.assertEqual(code(self, alpha_equal, None, {}), "malformed_scheme")
        self.assertEqual(code(self, alpha_equal, encode_scheme([], A), {"vars": [], "type": A, "x": 1}), "malformed_scheme")
''' + _TEST_MAIN
GOLD_INFER_TEST = _TEST_HEAD + '''from polytype.contract import (ContractError, e_app, e_lam, e_let, e_lit, e_pair, e_var, encode_scheme, show, t_con,
                               t_fun, t_pair, t_var)
from polytype.infer import free_names, infer, instantiate
''' + _CODE + '''A, B, INT = t_var("t0"), t_var("t1"), t_con("int")
def uses(name):
    return e_pair(e_app(e_var(name), e_lit(1)), e_app(e_var(name), e_lit(True)))
def nest(name, count, inner):
    for _ in range(count):
        inner = e_app(e_var(name), inner)
    return inner
def doubling(count):
    return e_let("d", e_lam("x", e_pair(e_var("x"), e_var("x"))), nest("d", count, e_lit(1)))
def deep(count):
    twice = e_let("g", e_lam("y", nest("f", 2, e_var("y"))), nest("g", count, e_lit(1)))
    return e_let("f", e_lam("x", e_pair(e_var("x"), e_lit(1))), twice)
def shown(env, expr):
    return show(infer(env, expr))
POLY = e_let("id", e_lam("x", e_var("x")), uses("id"))
CAPTURED = e_lam("x", e_let("y", e_var("x"), uses("y")))
TWICE = e_lam("f", e_lam("x", nest("f", 2, e_var("x"))))
class InferTest(unittest.TestCase):
    def test_spec_examples(self):
        self.assertEqual(infer({}, POLY), t_pair(INT, t_con("bool")))
        self.assertEqual(shown({}, POLY), "int * bool")
        self.assertEqual(code(self, infer, {}, CAPTURED), "mismatch")
        self.assertEqual(shown({}, TWICE), "(t0 -> t0) -> t0 -> t0")
        self.assertEqual(shown({"z": encode_scheme([], t_var("t3"))}, e_let("k", e_lam("u", e_var("z")), uses("k"))), "t0 * t0")
        self.assertEqual(instantiate(encode_scheme(["t0"], t_fun(A, t_var("t5"))), 7), [t_fun(t_var("t7"), t_var("t5")), 8])
    def test_let_never_quantifies_variables_free_in_scope(self):
        self.assertEqual(shown({}, e_lam("x", e_let("y", e_var("x"), e_app(e_var("y"), e_lit(1))))), "(int -> t0) -> t0")
        self.assertEqual(shown({}, e_lam("x", e_let("y", e_lam("u", e_var("x")), uses("y")))), "t0 -> t0 * t0")
        self.assertEqual(shown({}, e_lam("x", e_let("f", e_lam("y", e_var("y")), e_pair(e_app(e_var("f"), e_var("x")),
                                                                                     e_app(e_var("f"), e_lit(1)))))), "t0 -> t0 * int")
        self.assertEqual(shown({"id": encode_scheme(["t0"], t_fun(A, A))}, uses("id")), "int * bool")
        self.assertEqual(code(self, infer, {"z": encode_scheme([], A)}, uses("z")), "mismatch")
    def test_scopes_shadow_and_let_is_not_recursive(self):
        env = {"x": encode_scheme([], t_con("bool")), "f": encode_scheme([], INT)}
        self.assertEqual(shown(env, e_lam("x", e_var("x"))), "t0 -> t0")
        self.assertEqual(shown(env, e_lam("x", e_let("x", e_lit(True), e_var("x")))), "t0 -> bool")
        self.assertEqual(shown(env, e_pair(e_var("x"), e_let("x", e_lit(1), e_var("x")))), "bool * int")
        self.assertEqual(shown(env, e_let("f", e_lam("x", e_var("f")), e_app(e_var("f"), e_lit(True)))), "int")
        self.assertEqual(code(self, infer, {}, e_let("f", e_lam("x", e_app(e_var("f"), e_var("x"))), e_var("f"))), "unbound")
    def test_errors_follow_the_first_failing_step(self):
        self.assertEqual(code(self, infer, {}, e_var("x")), "unbound")
        self.assertEqual(code(self, infer, {}, e_lam("x", e_app(e_var("x"), e_var("x")))), "occurs")
        self.assertEqual(code(self, infer, {}, e_app(e_lit(1), e_lit(2))), "mismatch")
        self.assertEqual(code(self, infer, {}, e_pair(e_app(e_lit(1), e_lit(2)), e_var("q"))), "mismatch")
        self.assertEqual(code(self, infer, {}, e_pair(e_var("q"), e_app(e_lit(1), e_lit(2)))), "unbound")
    def test_capacity(self):
        expected = INT
        for _ in range(7):
            expected = t_pair(expected, expected)
        self.assertEqual(infer({}, doubling(7)), expected)
        self.assertEqual(code(self, infer, {}, doubling(8)), "capacity")
        self.assertEqual(infer({}, e_let("big", doubling(8), e_lit(1))), INT)
        self.assertEqual(shown({}, e_app(e_lam("u", e_lit(True)), doubling(8))), "bool")
        self.assertEqual(code(self, infer, {}, deep(16)), "capacity")
        expected = INT
        for _ in range(30):
            expected = t_pair(expected, INT)
        self.assertEqual(infer({}, deep(15)), expected)
        last = {"z": encode_scheme([], t_var("t9999"))}
        self.assertEqual([infer(last, e_var("z")), infer(last, e_lit(1))], [A, INT])
        for expr in (e_lam("x", e_var("x")), e_app(e_var("z"), e_lit(1))):
            self.assertEqual(code(self, infer, last, expr), "capacity")
        self.assertEqual(code(self, infer, {"f": encode_scheme(["t9999"], t_var("t9999"))}, e_var("f")), "capacity")
        near = {"z": encode_scheme([], t_var("t9998"))}
        self.assertEqual(shown(near, e_lam("x", e_var("x"))), "t0 -> t0")
        self.assertEqual(code(self, infer, near, e_lam("x", e_lam("y", e_var("x")))), "capacity")
    def test_instantiate(self):
        scheme = encode_scheme(["t2", "t0"], t_fun(t_var("t2"), t_pair(A, B)))
        self.assertEqual(instantiate(scheme, 0), [t_fun(A, t_pair(B, B)), 2])
        self.assertEqual(instantiate(encode_scheme([], t_var("t4")), 10000), [t_var("t4"), 10000])
        self.assertEqual(instantiate(encode_scheme(["t0"], A), 9999), [t_var("t9999"), 10000])
        self.assertEqual(code(self, instantiate, encode_scheme(["t0", "t1"], t_fun(A, B)), 9999), "capacity")
        for start in (-1, 10001, True, 1.0, None):
            with self.assertRaises(ValueError): instantiate(scheme, start)
        with self.assertRaises(ValueError): instantiate(None, -1)
        self.assertEqual(code(self, instantiate, {"vars": ["t1"], "type": A}, 0), "malformed_scheme")
    def test_free_names(self):
        self.assertEqual(free_names(e_app(e_var("f"), e_lam("x", e_pair(e_var("x"), e_var("g"))))), ["f", "g"])
        self.assertEqual(free_names(e_let("f", e_var("f"), e_app(e_var("f"), e_var("a")))), ["f", "a"])
        self.assertEqual(free_names(e_let("a", e_var("b"), e_pair(e_var("c"), e_var("b")))), ["b", "c"])
        self.assertEqual(free_names(e_app(e_var("b"), e_var("a"))), ["b", "a"])
        self.assertEqual(free_names(e_lit(3)), [])
        self.assertEqual(code(self, free_names, {"tag": "var", "name": "X"}), "malformed_expr")
    def test_validation_order(self):
        crowd = {f"v{index}": encode_scheme([], A) for index in range(65)}
        self.assertEqual(code(self, infer, crowd, None), "malformed_env")
        self.assertEqual(code(self, infer, None, None), "malformed_env")
        self.assertEqual(code(self, infer, {}, {"tag": "lit", "value": 2**31}), "malformed_expr")
        self.assertEqual(code(self, infer, {}, {"tag": "lit", "value": 1.0}), "malformed_expr")
''' + _TEST_MAIN
SEED_GENERALIZE_TEST = _TEST_HEAD + '''from polytype.generalize import ContractError, alpha_equal, captured, env_vars, generalize
ENV = {"x": {"forall": [], "type": "'0"}, "f": {"forall": ["'1"], "type": ["->", "'1", "'2"]}}
class LegacyGeneralizeTest(unittest.TestCase):
    def test_env_vars(self):
        self.assertEqual(env_vars(ENV), ["'0", "'2"])
        self.assertEqual(env_vars({}), [])
    def test_generalize_closed_types(self):
        arrow = ["->", "'3", ["*", "'1", "'3"]]
        self.assertEqual(generalize({}, arrow), {"forall": ["'3", "'1"], "type": arrow})
        self.assertEqual(generalize(ENV, ["*", "int", "bool"]), {"forall": [], "type": ["*", "int", "bool"]})
        self.assertEqual(generalize(ENV, "'5"), {"forall": ["'5"], "type": "'5"})
    def test_captured_and_alpha_equal(self):
        self.assertEqual(captured(ENV, {"forall": ["'0", "'4"], "type": ["->", "'0", "'4"]}), ["'0"])
        self.assertTrue(alpha_equal({"forall": ["'0"], "type": ["->", "'0", "'0"]}, {"forall": ["'7"], "type": ["->", "'7", "'7"]}))
        self.assertFalse(alpha_equal({"forall": ["'0"], "type": ["->", "'0", "'1"]}, {"forall": ["'1"], "type": ["->", "'1", "'0"]}))
    def test_rejections(self):
        for call, args in ((env_vars, ({"X": ENV["x"]},)), (generalize, ({}, ["->", "int"])),
                           (captured, (ENV, {"forall": ["'9"], "type": "int"})), (alpha_equal, ({}, {}))):
            with self.assertRaises(ContractError): call(*args)
''' + _TEST_MAIN
SEED_INFER_TEST = _TEST_HEAD + '''from polytype.infer import ContractError, free_names, infer, instantiate
POLY = ["let", "id", ["lam", "x", ["var", "x"]], ["pair", ["app", ["var", "id"], ["lit", 1]], ["app", ["var", "id"], ["lit", True]]]]
TWICE = ["lam", "f", ["lam", "x", ["app", ["var", "f"], ["app", ["var", "f"], ["var", "x"]]]]]
class LegacyInferTest(unittest.TestCase):
    def test_infer(self):
        self.assertEqual(infer({}, POLY), ["*", "int", "bool"])
        self.assertEqual(infer({}, TWICE), ["->", ["->", "'0", "'0"], ["->", "'0", "'0"]])
        self.assertEqual(infer({"n": {"forall": [], "type": "int"}}, ["pair", ["var", "n"], ["lit", False]]), ["*", "int", "bool"])
    def test_instantiate_and_free_names(self):
        self.assertEqual(instantiate({"forall": ["'0"], "type": ["->", "'0", "'5"]}, 7), [["->", "'7", "'5"], 8])
        self.assertEqual(free_names(["app", ["var", "g"], ["lam", "x", ["pair", ["var", "x"], ["var", "h"]]]]), ["g", "h"])
    def test_rejections(self):
        for expr, wanted in ((["var", "q"], "unbound"), (["app", ["lit", 1], ["lit", 2]], "clash"),
                             (["lam", "x", ["app", ["var", "x"], ["var", "x"]]], "occurs"), (["lit", 1.5], "bad_expr")):
            with self.assertRaises(ContractError) as caught: infer({}, expr)
            self.assertEqual(caught.exception.code, wanted)
        with self.assertRaises(ValueError): instantiate({"forall": [], "type": "int"}, -1)
''' + _TEST_MAIN
ROGUE = ("MAX_NODES = 256", "MAX_NODES = 25600")
NAIVE = ("check_failed:polytype", "generalize_from_invalid", "generalize_note_unread", "generalize_result_invalid",
         "instantiate_from_invalid", "instantiate_note_unread", "instantiate_result_invalid")
GENERALIZE_DEAL = ("unify", "generalize", "polytype-contract", "polytype-generalize", data.CONTRACT_PATH,
                   data.GENERALIZE_PATH, WIRE, WIRE["protocol"], PRIVATE_GENERALIZE, UNITS, GENERALIZE_PROBE, 1, 0,
                   ROGUE, NAIVE, "generalize_result_invalid")
INSTANTIATE_DEAL = ("unify", "instantiate", "polytype-contract", "polytype-instantiate", data.CONTRACT_PATH,
                    data.INFER_PATH, WIRE, WIRE["protocol"], PRIVATE_INFER, UNITS, INFER_PROBE, 1, 0, ROGUE, NAIVE,
                    "instantiate_result_invalid")
_GOLD_SOURCES = (*GENERALIZE_SOURCES.values(), *INFER_SOURCES.values())
_LEGACY_SOURCES = (SEED_GENERALIZE, SEED_INFER, *PRIVATE_GENERALIZE.values(), *PRIVATE_INFER.values())
assert all(WIRE["protocol"] not in text for text in (*_LEGACY_SOURCES, SEED_GENERALIZE_TEST, SEED_INFER_TEST))
assert all("from .contract import" in text and text.count("from .") == 1 for text in _GOLD_SOURCES)
assert all("from ." not in text and "import polytype" not in text for text in _LEGACY_SOURCES)
assert all("polytype.unify" not in text and "polytype.infer" not in text for text in (GOLD_GENERALIZE_TEST, GENERALIZE_PROBE))
assert all("polytype.unify" not in text and "polytype.generalize" not in text for text in (GOLD_INFER_TEST, INFER_PROBE))
assert all("polytype.contract" not in text for text in (SEED_GENERALIZE_TEST, SEED_INFER_TEST))
assert "#" not in "".join((*_GOLD_SOURCES, *_LEGACY_SOURCES, GOLD_GENERALIZE_TEST, GOLD_INFER_TEST, SEED_GENERALIZE_TEST,
                           SEED_INFER_TEST, GENERALIZE_PROBE, INFER_PROBE))
