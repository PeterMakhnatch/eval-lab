FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "polytype/contract.py"
UNIFY_PATH = "polytype/unify.py"
GENERALIZE_PATH = "polytype/generalize.py"
INFER_PATH = "polytype/infer.py"
UNIFY_TEST = "tests/test_unify.py"
GOLD_CONTRACT = FUTURE + '''import hashlib, json, re
TAG_FIELD, NAME_FIELD, ARG_FIELD, RES_FIELD, FST_FIELD, SND_FIELD = "tag", "name", "arg", "res", "fst", "snd"
VARS_FIELD, TYPE_FIELD, VALUE_FIELD, PARAM_FIELD = "vars", "type", "value", "param"
BODY_FIELD, FUN_FIELD, BOUND_FIELD = "body", "fun", "bound"
PROTOCOL = "polytype_hm_v1"
RULE = "generalize_free_of_env"
MAX_VAR, MAX_DEPTH = 9999, 32
MAX_NODES = 256
MAX_BINDINGS, MAX_SUBST, MAX_INT = 64, 256, 2**31 - 1
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
TVAR = re.compile(r"t(?:0|[1-9][0-9]{0,3})")
BASES = ("bool", "int")
TYPE_TAGS = ("var", "con", "fun", "pair")
EXPR_TAGS = ("lit", "var", "lam", "app", "let", "pair")
ERRORS = ("malformed_type", "malformed_scheme", "malformed_subst", "malformed_expr", "malformed_env", "occurs",
          "mismatch", "unbound", "capacity")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def valid_tvar(value): return type(value) is str and TVAR.fullmatch(value) is not None
def var_index(name):
    if not valid_tvar(name): raise ValueError("name is a type variable")
    return int(name[1:])
def _exact(value, kinds): return type(value) in kinds
def _base(value): return type(value) is str and value in BASES
def _literal(value): return type(value) is bool or (type(value) is int and -MAX_INT <= value <= MAX_INT)
_TYPE_SHAPES = {"var": ((NAME_FIELD, valid_tvar),), "con": ((NAME_FIELD, _base),),
                "fun": ((ARG_FIELD, None), (RES_FIELD, None)), "pair": ((FST_FIELD, None), (SND_FIELD, None))}
_EXPR_SHAPES = {"lit": ((VALUE_FIELD, _literal),), "var": ((NAME_FIELD, valid_name),),
                "lam": ((PARAM_FIELD, valid_name), (BODY_FIELD, None)), "app": ((FUN_FIELD, None), (ARG_FIELD, None)),
                "let": ((NAME_FIELD, valid_name), (BOUND_FIELD, None), (BODY_FIELD, None)),
                "pair": ((FST_FIELD, None), (SND_FIELD, None))}
_KIDS = {"var": (), "con": (), "fun": (ARG_FIELD, RES_FIELD), "pair": (FST_FIELD, SND_FIELD)}
def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))
def _shape(node, shapes):
    tag = node.get(TAG_FIELD) if type(node) is dict else None
    shape = shapes.get(tag) if type(tag) is str else None
    if shape is None or not _fields(node, (TAG_FIELD, *(field for field, _ in shape))): return None
    return shape if all(check is None or check(node[field]) for field, check in shape) else None
def _decode(value, shapes, code):
    holder = {}
    stack = [(value, 1, holder, TAG_FIELD)]
    for count in range(1, MAX_NODES + 2):
        if not stack: return holder[TAG_FIELD]
        node, depth, parent, key = stack.pop()
        shape = _shape(node, shapes) if depth <= MAX_DEPTH and count <= MAX_NODES else None
        if shape is None: raise ContractError(code)
        copy = {TAG_FIELD: node[TAG_FIELD], **{field: node[field] for field, _ in shape}}
        parent[key] = copy
        stack.extend((node[field], depth + 1, copy, field) for field, check in reversed(shape) if check is None)
    raise ContractError(code)
def _build(decode, value):
    try:
        return decode(value)
    except ContractError as error:
        raise ValueError("arguments are valid") from error
def decode_type(value): return _decode(value, _TYPE_SHAPES, "malformed_type")
def t_var(name): return _build(decode_type, {TAG_FIELD: "var", NAME_FIELD: name})
def t_con(name): return _build(decode_type, {TAG_FIELD: "con", NAME_FIELD: name})
def t_fun(arg, res): return _build(decode_type, {TAG_FIELD: "fun", ARG_FIELD: arg, RES_FIELD: res})
def t_pair(fst, snd): return _build(decode_type, {TAG_FIELD: "pair", FST_FIELD: fst, SND_FIELD: snd})
def _preorder(root):
    order, stack = [], [root]
    for _ in range(MAX_NODES):
        if not stack: break
        order.append(stack.pop())
        stack.extend(order[-1][field] for field in reversed(_KIDS[order[-1][TAG_FIELD]]))
    return order
def _fold(root, leaf, join):
    done = {}
    for node in reversed(_preorder(root)):
        kids = [done[id(node[field])] for field in _KIDS[node[TAG_FIELD]]]
        done[id(node)] = join(node, *kids) if kids else leaf(node)
    return done[id(root)]
def type_vars(type):
    names = []
    for node in _preorder(decode_type(type)):
        if node[TAG_FIELD] == "var" and node[NAME_FIELD] not in names: names.append(node[NAME_FIELD])
    return names
def _join(node, left, right):
    first, second = _KIDS[node[TAG_FIELD]]
    return {TAG_FIELD: node[TAG_FIELD], first: left, second: right}
def normalize_type(type):
    root = decode_type(type)
    names = {name: f"t{index}" for index, name in enumerate(type_vars(root))}
    return _fold(root, lambda node: {TAG_FIELD: node[TAG_FIELD], NAME_FIELD: names.get(node[NAME_FIELD], node[NAME_FIELD])},
                 _join)
def _paren(node, text, tags): return f"({text})" if node[TAG_FIELD] in tags else text
def _render(node, left, right):
    first, second = (node[field] for field in _KIDS[node[TAG_FIELD]])
    if node[TAG_FIELD] == "fun": return f"{_paren(first, left, ('fun',))} -> {right}"
    return f"{_paren(first, left, ('fun', 'pair'))} * {_paren(second, right, ('fun', 'pair'))}"
def show(type): return _fold(decode_type(type), lambda node: node[NAME_FIELD], _render)
def canonical(value): return json.dumps(value, sort_keys=True, separators=(",", ":"))
def type_digest(type): return hashlib.sha256(canonical(normalize_type(type)).encode("utf-8")).hexdigest()
def _scheme_body(value):
    if not _fields(value, (VARS_FIELD, TYPE_FIELD)) or type(value[VARS_FIELD]) is not list: return None
    bound = value[VARS_FIELD]
    if len(bound) > MAX_NODES or not all(valid_tvar(name) for name in bound): return None
    try:
        body = decode_type(value[TYPE_FIELD])
    except ContractError:
        return None
    return body if [name for name in type_vars(body) if name in bound] == bound else None
def decode_scheme(value):
    body = _scheme_body(value)
    if body is None: raise ContractError("malformed_scheme")
    return {VARS_FIELD: list(value[VARS_FIELD]), TYPE_FIELD: body}
def encode_scheme(vars, type):
    if not _exact(vars, (list, tuple)): raise ValueError("vars are a list or tuple")
    return _build(decode_scheme, {VARS_FIELD: list(vars), TYPE_FIELD: type})
def free_vars(scheme):
    decoded = decode_scheme(scheme)
    return [name for name in type_vars(decoded[TYPE_FIELD]) if name not in decoded[VARS_FIELD]]
def _images(value):
    if type(value) is not dict or len(value) > MAX_SUBST or not all(valid_tvar(key) for key in value): return None
    try:
        images = {key: decode_type(value[key]) for key in sorted(value, key=var_index)}
    except ContractError:
        return None
    seen = {name for image in images.values() for name in type_vars(image)}
    return None if any(key in seen for key in images) else images
def decode_subst(value):
    images = _images(value)
    if images is None: raise ContractError("malformed_subst")
    return images
def encode_subst(bindings):
    if not _exact(bindings, (list, tuple)) or not all(_exact(pair, (list, tuple)) and len(pair) == 2 for pair in bindings):
        raise ValueError("bindings are name and type pairs")
    names = [pair[0] for pair in bindings]
    if not all(valid_tvar(name) for name in names) or len(set(names)) != len(names):
        raise ValueError("names are distinct type variables")
    return _build(decode_subst, {name: image for name, image in bindings})
def decode_expr(value): return _decode(value, _EXPR_SHAPES, "malformed_expr")
def e_lit(value): return _build(decode_expr, {TAG_FIELD: "lit", VALUE_FIELD: value})
def e_var(name): return _build(decode_expr, {TAG_FIELD: "var", NAME_FIELD: name})
def e_lam(param, body): return _build(decode_expr, {TAG_FIELD: "lam", PARAM_FIELD: param, BODY_FIELD: body})
def e_app(fun, arg): return _build(decode_expr, {TAG_FIELD: "app", FUN_FIELD: fun, ARG_FIELD: arg})
def e_let(name, bound, body):
    return _build(decode_expr, {TAG_FIELD: "let", NAME_FIELD: name, BOUND_FIELD: bound, BODY_FIELD: body})
def e_pair(fst, snd): return _build(decode_expr, {TAG_FIELD: "pair", FST_FIELD: fst, SND_FIELD: snd})
def decode_env(value):
    if type(value) is not dict or len(value) > MAX_BINDINGS or not all(valid_name(name) for name in value):
        raise ContractError("malformed_env")
    try:
        return {name: decode_scheme(value[name]) for name in sorted(value)}
    except ContractError as error:
        raise ContractError("malformed_env") from error
'''
GOLD_UNIFY = FUTURE + '''from .contract import (ARG_FIELD, FST_FIELD, MAX_DEPTH, MAX_NODES, MAX_SUBST, NAME_FIELD, RES_FIELD, SND_FIELD,
                       TAG_FIELD, ContractError, decode_subst, decode_type, type_vars, var_index)
_KIDS = {"var": (), "con": (), "fun": (ARG_FIELD, RES_FIELD), "pair": (FST_FIELD, SND_FIELD)}
def _preorder(root):
    order, stack = [], [root]
    for _ in range(MAX_NODES):
        if not stack: break
        order.append(stack.pop())
        stack.extend(order[-1][field] for field in reversed(_KIDS[order[-1][TAG_FIELD]]))
    return order
def _measure(root):
    sizes = {}
    for node in reversed(_preorder(root)):
        kids = [sizes[id(node[field])] for field in _KIDS[node[TAG_FIELD]]]
        sizes[id(node)] = (1 + sum(nodes for nodes, _ in kids), 1 + max((depth for _, depth in kids), default=0))
    return sizes[id(root)]
def apply(subst, type):
    bindings, root = decode_subst(subst), decode_type(type)
    sizes, done = {name: _measure(image) for name, image in bindings.items()}, {}
    for node in reversed(_preorder(root)):
        tag, name = node[TAG_FIELD], node.get(NAME_FIELD)
        if tag == "var" and name in bindings:
            done[id(node)] = (decode_type(bindings[name]), *sizes[name])
            continue
        if tag in ("var", "con"):
            done[id(node)] = ({TAG_FIELD: tag, NAME_FIELD: name}, 1, 1)
            continue
        (left, left_nodes, left_depth), (right, right_nodes, right_depth) = (done[id(node[key])] for key in _KIDS[tag])
        nodes, depth = 1 + left_nodes + right_nodes, 1 + max(left_depth, right_depth)
        if nodes > MAX_NODES or depth > MAX_DEPTH: raise ContractError("capacity")
        first, second = _KIDS[tag]
        done[id(node)] = ({TAG_FIELD: tag, first: left, second: right}, nodes, depth)
    return done[id(root)][0]
def compose(later, earlier):
    after, before = decode_subst(later), decode_subst(earlier)
    result = {}
    for name, image in before.items():
        mapped = apply(after, image)
        if mapped != {TAG_FIELD: "var", NAME_FIELD: name}: result[name] = mapped
    result.update((name, image) for name, image in after.items() if name not in before)
    seen = {var for image in result.values() for var in type_vars(image)}
    if any(name in seen for name in result): raise ContractError("occurs")
    if len(result) > MAX_SUBST: raise ContractError("capacity")
    return {name: result[name] for name in sorted(result, key=var_index)}
def _bind(name, other):
    if other[TAG_FIELD] == "var" and other[NAME_FIELD] == name: return {}
    if name in type_vars(other): raise ContractError("occurs")
    return {name: other}
def _leaf(first, second):
    if first[TAG_FIELD] == "var": return _bind(first[NAME_FIELD], second)
    if second[TAG_FIELD] == "var": return _bind(second[NAME_FIELD], first)
    if first[TAG_FIELD] != second[TAG_FIELD] or first.get(NAME_FIELD) != second.get(NAME_FIELD):
        raise ContractError("mismatch")
    return {} if first[TAG_FIELD] == "con" else None
def unify(left, right):
    stack, result = [[decode_type(left), decode_type(right), 0, None]], None
    while stack:
        frame = stack[-1]
        first, second, stage, earlier = frame
        head, tail = _KIDS[first[TAG_FIELD]] or (None, None)
        if stage == 0:
            result = _leaf(first, second)
            if result is None:
                frame[2] = 1
                stack.append([first[head], second[head], 0, None])
            else:
                stack.pop()
        elif stage == 1:
            frame[2], frame[3] = 2, result
            stack.append([apply(result, first[tail]), apply(result, second[tail]), 0, None])
        else:
            stack.pop()
            result = compose(result, earlier)
    return result
'''
SEED_CONTRACT = FUTURE + '''import re
LEGACY = "polytype_hm_v0"
MAX_DEPTH, MAX_INT = 32, 2**31 - 1
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
TVAR = re.compile(r"'(?:0|[1-9][0-9]{0,3})")
BASES = ("bool", "int")
ARROW, STAR = "->", "*"
ERRORS = ("bad_type", "bad_scheme", "bad_expr", "bad_env", "occurs", "clash", "unbound", "too_big")
_ARITY = {"lit": 1, "var": 1, "lam": 2, "app": 2, "let": 3, "pair": 2}
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def valid_tvar(value): return type(value) is str and TVAR.fullmatch(value) is not None
def tvar(index):
    if type(index) is not int or not 0 <= index <= 9999: raise ValueError("index is in range")
    return f"'{index}"
def _clone(value): return [_clone(item) if type(item) is list else item for item in value]
def _type_ok(value, depth):
    if depth > MAX_DEPTH: return False
    if type(value) is str: return value in BASES or valid_tvar(value)
    return (type(value) is list and len(value) == 3 and value[0] in (ARROW, STAR)
            and _type_ok(value[1], depth + 1) and _type_ok(value[2], depth + 1))
def decode_type(value):
    if not _type_ok(value, 1): raise ContractError("bad_type")
    return value if type(value) is str else _clone(value)
def fun(arg, res): return decode_type([ARROW, arg, res])
def pair(fst, snd): return decode_type([STAR, fst, snd])
def _collect(value, seen):
    if valid_tvar(value) and value not in seen: seen.append(value)
    if type(value) is list:
        _collect(value[1], seen)
        _collect(value[2], seen)
    return seen
def type_vars(value): return _collect(decode_type(value), [])
def _wrap(value, ops):
    text = show(value)
    return f"({text})" if type(value) is list and value[0] in ops else text
def show(value):
    value = decode_type(value)
    if type(value) is str: return value
    if value[0] == ARROW: return f"{_wrap(value[1], (ARROW,))} -> {show(value[2])}"
    return f"{_wrap(value[1], (ARROW, STAR))} * {_wrap(value[2], (ARROW, STAR))}"
def decode_subst(value):
    if type(value) is not dict or not all(valid_tvar(name) for name in value): raise ContractError("bad_type")
    return {name: decode_type(value[name]) for name in value}
def decode_scheme(value):
    if (type(value) is not dict or set(value) != {"forall", "type"} or type(value["forall"]) is not list
            or not all(valid_tvar(name) for name in value["forall"])):
        raise ContractError("bad_scheme")
    try:
        body = decode_type(value["type"])
    except ContractError as error:
        raise ContractError("bad_scheme") from error
    if not set(value["forall"]) <= set(type_vars(body)): raise ContractError("bad_scheme")
    return {"forall": list(value["forall"]), "type": body}
def scheme(forall, value):
    if type(forall) not in (list, tuple): raise ValueError("forall is a list or tuple")
    try:
        return decode_scheme({"forall": list(forall), "type": value})
    except ContractError as error:
        raise ValueError("scheme arguments are valid") from error
def _expr_ok(value, depth):
    head = value[0] if type(value) is list and value else None
    if depth > MAX_DEPTH or type(head) is not str or head not in _ARITY or len(value) != _ARITY[head] + 1: return False
    if head == "lit": return type(value[1]) is bool or (type(value[1]) is int and abs(value[1]) <= MAX_INT)
    if head == "var": return valid_name(value[1])
    if head in ("lam", "let") and not valid_name(value[1]): return False
    return all(_expr_ok(item, depth + 1) for item in value[2 if head in ("lam", "let") else 1:])
def decode_expr(value):
    if not _expr_ok(value, 1): raise ContractError("bad_expr")
    return _clone(value)
def decode_env(value):
    if type(value) is not dict or not all(valid_name(name) for name in value): raise ContractError("bad_env")
    try:
        return {name: decode_scheme(value[name]) for name in value}
    except ContractError as error:
        raise ContractError("bad_env") from error
'''
SEED_UNIFY = FUTURE + '''from .contract import ContractError, decode_subst, decode_type, valid_tvar
def apply(subst, value):
    bindings, value = decode_subst(subst), decode_type(value)
    if type(value) is str: return bindings.get(value, value)
    return [value[0], apply(bindings, value[1]), apply(bindings, value[2])]
def compose(later, earlier):
    after, before = decode_subst(later), decode_subst(earlier)
    merged = {name: apply(after, image) for name, image in before.items()}
    merged.update((name, image) for name, image in after.items() if name not in merged)
    return merged
def unify(left, right):
    left, right = decode_type(left), decode_type(right)
    if left == right: return {}
    if valid_tvar(left): return {left: right}
    if valid_tvar(right): return {right: left}
    if type(left) is str or type(right) is str or left[0] != right[0]: raise ContractError("clash")
    first = unify(left[1], right[1])
    return compose(unify(apply(first, left[2]), apply(first, right[2])), first)
'''
UNIFY_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, UNIFY_PATH: GOLD_UNIFY}
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_UNIFY_TEST = _TEST_HEAD + '''import hashlib
from polytype.contract import *
from polytype.unify import apply, compose, unify
class Text(str): pass
INT, BOOL = t_con("int"), t_con("bool")
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
def var(name): return t_var(name)
def chain(depth):
    value = {"tag": "con", "name": "int"}
    for _ in range(depth - 1): value = {"tag": "fun", "arg": value, "res": {"tag": "con", "name": "int"}}
    return value
def tree(levels, name):
    value = {"tag": "var", "name": name}
    for _ in range(levels - 1): value = {"tag": "pair", "fst": value, "snd": value}
    return value
def lams(depth, leaf):
    value = leaf
    for _ in range(depth): value = {"tag": "lam", "param": "x", "body": value}
    return value
def apps(levels):
    value = {"tag": "var", "name": "f"}
    for _ in range(levels - 1): value = {"tag": "app", "fun": value, "arg": value}
    return value
class ContractTest(unittest.TestCase):
    def test_constants_and_patterns(self):
        self.assertEqual((TAG_FIELD, NAME_FIELD, ARG_FIELD, RES_FIELD, FST_FIELD, SND_FIELD, VARS_FIELD),
                         ("tag", "name", "arg", "res", "fst", "snd", "vars"))
        self.assertEqual((TYPE_FIELD, VALUE_FIELD, PARAM_FIELD, BODY_FIELD, FUN_FIELD, BOUND_FIELD),
                         ("type", "value", "param", "body", "fun", "bound"))
        self.assertEqual((PROTOCOL, RULE), ("polytype_hm_v1", "generalize_free_of_env"))
        self.assertEqual((MAX_VAR, MAX_DEPTH, MAX_NODES, MAX_BINDINGS, MAX_SUBST, MAX_INT), (9999, 32, 256, 64, 256, 2**31 - 1))
        self.assertEqual((NAME.pattern, TVAR.pattern), (r"[a-z][a-z0-9_]{0,15}", r"t(?:0|[1-9][0-9]{0,3})"))
        self.assertEqual((BASES, TYPE_TAGS), (("bool", "int"), ("var", "con", "fun", "pair")))
        self.assertEqual(EXPR_TAGS, ("lit", "var", "lam", "app", "let", "pair"))
        self.assertEqual(ERRORS, ("malformed_type", "malformed_scheme", "malformed_subst", "malformed_expr",
                                  "malformed_env", "occurs", "mismatch", "unbound", "capacity"))
        self.assertEqual(ContractError("occurs").code, "occurs")
    def test_exact_validators(self):
        names = ("x", "a" * 16, "a_1", "a" * 17, "X", "1a", "a-b", "x\\n", Text("x"), None, "")
        self.assertEqual([valid_name(v) for v in names], [True, True, True] + [False] * 8)
        tvars = ("t0", "t9999", "t10000", "t01", "T0", "t", "t-1", "t1\\n", Text("t1"), 0, "x")
        self.assertEqual([valid_tvar(v) for v in tvars], [True, True] + [False] * 9)
        self.assertEqual([var_index(v) for v in ("t0", "t12", "t9999")], [0, 12, 9999])
        for bad in ("t01", "x", 3, Text("t1"), None):
            with self.assertRaises(ValueError): var_index(bad)
    def test_type_codec_and_constructors(self):
        arrow = t_fun(var("t0"), t_pair(INT, BOOL))
        self.assertEqual(arrow, {"tag": "fun", "arg": {"tag": "var", "name": "t0"}, "res": {"tag": "pair",
                         "fst": {"tag": "con", "name": "int"}, "snd": {"tag": "con", "name": "bool"}}})
        copied = decode_type(arrow); copied["res"]["fst"]["name"] = "bool"
        self.assertEqual(arrow["res"]["fst"]["name"], "int")
        self.assertIsNot(t_fun(INT, INT)["arg"], INT)
        for bad in (None, [], "int", ["->", INT, INT], {}, {"tag": "var"}, {"tag": "var", "name": "x"},
                    {"tag": "var", "name": "t01"}, {"tag": "con", "name": "str"}, {"tag": "con", "name": Text("int")},
                    {"tag": "con", "name": "int", "extra": 1}, {"tag": Text("con"), "name": "int"},
                    {Text("tag"): "con", "name": "int"}, {"tag": "fun", "arg": INT}, {"tag": "fun", "arg": INT, "res": None},
                    {"tag": "pair", "arg": INT, "res": INT}, {"tag": "lam", "param": "x", "body": INT},
                    {"tag": "fun", "arg": INT, "res": {"tag": "var", "name": "x"}}, {"tag": "con", "name": "t0"}):
            self.assertEqual(code(self, decode_type, bad), "malformed_type")
        for call, args in ((t_var, ("x",)), (t_var, (Text("t0"),)), (t_con, ("str",)), (t_con, ("t0",)),
                           (t_fun, (INT, None)), (t_pair, ({}, INT)), (t_fun, (chain(MAX_DEPTH), INT))):
            with self.assertRaises(ValueError): call(*args)
    def test_depth_and_size_limits(self):
        self.assertEqual(decode_type(chain(MAX_DEPTH)), chain(MAX_DEPTH))
        self.assertEqual(code(self, decode_type, chain(MAX_DEPTH + 1)), "malformed_type")
        deep = {"tag": "con", "name": "int"}
        for _ in range(100000): deep = {"tag": "fun", "arg": deep, "res": deep}
        self.assertEqual(code(self, decode_type, deep), "malformed_type")
        loop = {"tag": "fun", "arg": None, "res": INT}; loop["arg"] = loop
        self.assertEqual(code(self, decode_type, loop), "malformed_type")
        self.assertEqual(type_vars(tree(8, "t3")), ["t3"])
        self.assertEqual(code(self, decode_type, {"tag": "pair", "fst": tree(8, "t3"), "snd": INT}), "malformed_type")
        self.assertEqual(decode_expr(lams(MAX_DEPTH - 1, e_var("x"))), lams(MAX_DEPTH - 1, e_var("x")))
        self.assertEqual(code(self, decode_expr, lams(MAX_DEPTH, e_var("x"))), "malformed_expr")
        self.assertEqual(decode_expr(lams(1, apps(8)))["body"]["fun"]["arg"], apps(6))
        self.assertEqual(code(self, decode_expr, lams(2, apps(8))), "malformed_expr")
        deep = e_var("x")
        for _ in range(100000): deep = {"tag": "pair", "fst": deep, "snd": deep}
        self.assertEqual(code(self, decode_expr, deep), "malformed_expr")
        with self.assertRaises(ValueError): e_lam("x", lams(MAX_DEPTH - 1, e_var("x")))
    def test_type_vars_normalize_show_digest(self):
        mixed = t_fun(var("t7"), t_pair(var("t3"), t_fun(var("t7"), var("t12"))))
        self.assertEqual(type_vars(mixed), ["t7", "t3", "t12"])
        self.assertEqual(normalize_type(mixed), t_fun(var("t0"), t_pair(var("t1"), t_fun(var("t0"), var("t2")))))
        self.assertEqual((type_vars(INT), normalize_type(INT)), ([], INT))
        self.assertIsNot(normalize_type(INT), INT)
        self.assertEqual(show(t_fun(t_pair(INT, BOOL), t_fun(var("t0"), var("t0")))), "int * bool -> t0 -> t0")
        self.assertEqual(show(t_pair(t_pair(INT, INT), INT)), "(int * int) * int")
        self.assertEqual(show(t_fun(t_fun(var("t0"), var("t0")), t_fun(var("t0"), var("t0")))), "(t0 -> t0) -> t0 -> t0")
        self.assertEqual(show(t_pair(INT, t_fun(BOOL, INT))), "int * (bool -> int)")
        self.assertEqual(show(t_pair(INT, t_pair(INT, BOOL))), "int * (int * bool)")
        self.assertEqual(show(t_fun(INT, t_pair(INT, BOOL))), "int -> int * bool")
        self.assertEqual(show(t_fun(t_pair(t_fun(INT, INT), var("t9")), var("t42"))), "(int -> int) * t9 -> t42")
        self.assertEqual(canonical({"b": [1, True], "a": None}), '{"a":null,"b":[1,true]}')
        expected = hashlib.sha256(canonical(normalize_type(mixed)).encode("utf-8")).hexdigest()
        self.assertEqual(type_digest(mixed), expected)
        same = (type_digest(t_fun(var("t5"), var("t5"))), type_digest(t_fun(var("t0"), var("t0"))))
        self.assertEqual(same[0], same[1])
        self.assertNotEqual(same[0], type_digest(t_fun(var("t0"), var("t1"))))
        for call in (type_vars, normalize_type, show, type_digest):
            self.assertEqual(code(self, call, chain(MAX_DEPTH + 1)), "malformed_type")
    def test_scheme_codec(self):
        body = t_fun(var("t0"), t_fun(var("t1"), var("t0")))
        scheme = encode_scheme(("t0", "t1"), body)
        self.assertEqual(scheme, {"vars": ["t0", "t1"], "type": body})
        self.assertEqual(encode_scheme([], INT), {"vars": [], "type": INT})
        copied = decode_scheme(scheme); copied["vars"].append("t9"); copied["type"]["arg"]["name"] = "t5"
        self.assertEqual(scheme, {"vars": ["t0", "t1"], "type": body})
        self.assertEqual(free_vars(encode_scheme(["t1"], t_pair(var("t2"), t_pair(var("t1"), var("t0"))))), ["t2", "t0"])
        self.assertEqual(free_vars(scheme), [])
        for bad in (None, {"vars": ["t0"]}, {**scheme, "extra": 1}, {"vars": ("t0", "t1"), "type": body},
                    {"vars": ["t1", "t0"], "type": body}, {"vars": ["t0", "t0"], "type": body},
                    {"vars": ["t2"], "type": body}, {"vars": [Text("t0")], "type": body}, {"vars": [["t0"]], "type": body},
                    {"vars": ["t0"], "type": chain(MAX_DEPTH + 1)}, {"vars": [], "type": {"tag": "var", "name": "x"}}):
            self.assertEqual(code(self, decode_scheme, bad), "malformed_scheme")
        self.assertEqual(code(self, free_vars, None), "malformed_scheme")
        for args in (("t0", body), (["t1", "t0"], body), ([], None), (["t3"], INT)):
            with self.assertRaises(ValueError): encode_scheme(*args)
    def test_subst_codec(self):
        subst = decode_subst({"t10": INT, "t2": t_fun(var("t3"), BOOL), "t0": var("t1")})
        self.assertEqual(list(subst), ["t0", "t2", "t10"])
        copied = decode_subst(subst); copied["t0"]["name"] = "t4"
        self.assertEqual(subst["t0"]["name"], "t1")
        encoded = encode_subst((("t1", INT), ["t0", BOOL]))
        self.assertEqual((encoded, list(encoded)), ({"t0": BOOL, "t1": INT}, ["t0", "t1"]))
        self.assertEqual(encode_subst([]), {})
        full = {f"t{index}": INT for index in range(MAX_SUBST)}
        self.assertEqual(len(decode_subst(full)), MAX_SUBST)
        for bad in (None, [], {"t0": var("t0")}, {"t0": var("t1"), "t1": INT}, {"t0": t_fun(var("t0"), INT)},
                    {"x": INT}, {Text("t0"): INT}, {"t0": None}, {"t0": chain(MAX_DEPTH + 1)}, {**full, "t256": INT},
                    {"t01": INT}):
            self.assertEqual(code(self, decode_subst, bad), "malformed_subst")
        for bad in ({"t0": INT}, [["t0", INT], ["t0", BOOL]], [["t0"]], [("t0", INT, INT)], ["t0"],
                    [["t0", var("t0")]], [["x", INT]]):
            with self.assertRaises(ValueError): encode_subst(bad)
    def test_expr_codec(self):
        poly = e_let("id", e_lam("x", e_var("x")), e_pair(e_app(e_var("id"), e_lit(1)), e_app(e_var("id"), e_lit(True))))
        self.assertEqual(poly["bound"], {"tag": "lam", "param": "x", "body": {"tag": "var", "name": "x"}})
        self.assertEqual(poly["body"]["snd"], {"tag": "app", "fun": {"tag": "var", "name": "id"},
                                               "arg": {"tag": "lit", "value": True}})
        copied = decode_expr(poly); copied["bound"]["param"] = "y"
        self.assertEqual(poly["bound"]["param"], "x")
        self.assertEqual([e_lit(v)["value"] for v in (MAX_INT, -MAX_INT, False, 0)], [MAX_INT, -MAX_INT, False, 0])
        self.assertIs(e_lit(True)["value"], True)
        for bad in (MAX_INT + 1, -MAX_INT - 1, 1.0, "1", None):
            with self.assertRaises(ValueError): e_lit(bad)
        for call, args in ((e_var, ("X",)), (e_var, (Text("x"),)), (e_lam, ("1x", e_var("x"))), (e_app, (e_var("f"), None)),
                           (e_let, ("x", INT, e_var("x"))), (e_pair, (e_var("a"), {}))):
            with self.assertRaises(ValueError): call(*args)
        for bad in (None, ["var", "x"], {"tag": "lit", "value": 1, "extra": 1}, {"tag": "lit"},
                    {"tag": "lam", "name": "x", "body": e_var("x")}, {"tag": "let", "name": "x", "bound": e_var("x")},
                    {"tag": Text("var"), "name": "x"}, {"tag": "fun", "arg": INT, "res": INT}, {"tag": "lit", "value": 2.0}):
            self.assertEqual(code(self, decode_expr, bad), "malformed_expr")
    def test_env_codec(self):
        scheme = encode_scheme([], var("t3"))
        env = decode_env({"zeta": scheme, "alpha": encode_scheme(["t0"], t_fun(var("t0"), var("t0")))})
        self.assertEqual(list(env), ["alpha", "zeta"])
        copied = decode_env(env); copied["zeta"]["vars"].append("t3")
        self.assertEqual(env["zeta"]["vars"], [])
        full = {f"x{index}": scheme for index in range(MAX_BINDINGS)}
        self.assertEqual(len(decode_env(full)), MAX_BINDINGS)
        for bad in (None, [], {"X": scheme}, {Text("x"): scheme}, {"x": INT}, {"x": {"vars": ["t1"], "type": INT}},
                    {**full, "y": scheme}):
            self.assertEqual(code(self, decode_env, bad), "malformed_env")
class UnifyTest(unittest.TestCase):
    def test_spec_examples(self):
        self.assertEqual(unify(t_fun(var("t0"), INT), t_fun(BOOL, var("t1"))), {"t0": BOOL, "t1": INT})
        self.assertEqual(code(self, unify, var("t0"), t_fun(var("t0"), INT)), "occurs")
        self.assertEqual(compose({"t1": INT}, {"t0": t_fun(var("t1"), var("t1"))}), {"t0": t_fun(INT, INT), "t1": INT})
    def test_apply(self):
        subst = {"t0": t_fun(INT, var("t2")), "t1": BOOL}
        self.assertEqual(apply(subst, t_pair(var("t0"), t_fun(var("t1"), var("t3")))),
                         t_pair(t_fun(INT, var("t2")), t_fun(BOOL, var("t3"))))
        twice = apply(subst, t_pair(var("t0"), var("t0"))); twice["fst"]["arg"]["name"] = "bool"
        self.assertEqual((twice["snd"]["arg"]["name"], subst["t0"]["arg"]["name"]), ("int", "int"))
        self.assertEqual(apply({}, INT), INT)
        self.assertIsNot(apply({}, INT), INT)
        self.assertEqual(show(apply({"t0": chain(MAX_DEPTH - 1)}, t_fun(var("t0"), INT))).count("->"), MAX_DEPTH - 1)
        self.assertEqual(code(self, apply, {"t0": chain(MAX_DEPTH - 1)}, t_fun(t_fun(var("t0"), INT), INT)), "capacity")
        self.assertEqual(type_vars(apply({"t0": tree(7, "t5")}, t_pair(var("t0"), var("t0")))), ["t5"])
        self.assertEqual(code(self, apply, {"t0": tree(7, "t5")}, t_pair(var("t0"), t_pair(var("t0"), INT))), "capacity")
        self.assertEqual(code(self, apply, {"t0": var("t0")}, None), "malformed_subst")
        self.assertEqual(code(self, apply, {}, None), "malformed_type")
    def test_compose(self):
        self.assertEqual(compose({"t1": var("t0")}, {"t0": var("t1")}), {"t1": var("t0")})
        merged = compose({"t3": BOOL, "t1": INT}, {"t2": var("t1")})
        self.assertEqual((merged, list(merged)), ({"t1": INT, "t2": INT, "t3": BOOL}, ["t1", "t2", "t3"]))
        self.assertEqual(compose({}, {}), {})
        self.assertEqual(code(self, compose, {"t1": t_fun(var("t0"), INT)}, {"t0": var("t1")}), "occurs")
        wide = ({f"t{index}": INT for index in range(200)}, {f"t{index}": BOOL for index in range(200, 400)})
        self.assertEqual(code(self, compose, *wide), "capacity")
        later = {"t1": t_fun(var("t0"), INT), **{f"t{index}": INT for index in range(300, 500)}}
        earlier = {"t0": var("t1"), **{f"t{index}": BOOL for index in range(600, 700)}}
        self.assertEqual(code(self, compose, later, earlier), "occurs")
        deep = ({"t1": chain(MAX_DEPTH - 1)}, {"t0": t_fun(t_fun(var("t1"), INT), INT)})
        self.assertEqual(code(self, compose, *deep), "capacity")
        self.assertEqual(code(self, compose, {"t0": var("t0")}, None), "malformed_subst")
        self.assertEqual(code(self, compose, {}, {"t0": None}), "malformed_subst")
        pairs = (({"t1": t_pair(var("t2"), BOOL)}, {"t0": t_fun(var("t1"), var("t3")), "t4": INT}),
                 ({"t0": INT, "t5": var("t6")}, {"t1": var("t0"), "t4": t_fun(var("t5"), var("t0"))}))
        sample = t_pair(t_fun(var("t0"), var("t1")), t_pair(var("t2"), t_fun(var("t4"), var("t5"))))
        for after, before in pairs:
            self.assertEqual(apply(compose(after, before), sample), apply(after, apply(before, sample)))
    def test_unify_algorithm(self):
        self.assertEqual(unify(var("t0"), var("t1")), {"t0": var("t1")})
        self.assertEqual(unify(var("t1"), var("t0")), {"t1": var("t0")})
        self.assertEqual((unify(var("t4"), var("t4")), unify(INT, INT)), ({}, {}))
        self.assertEqual(unify(INT, var("t3")), {"t3": INT})
        self.assertEqual(unify(t_fun(var("t2"), var("t1")), t_fun(var("t1"), var("t2"))), {"t2": var("t1")})
        left, right = t_pair(var("t0"), var("t1")), t_pair(t_fun(var("t1"), INT), BOOL)
        solved = unify(left, right)
        self.assertEqual(solved, {"t0": t_fun(BOOL, INT), "t1": BOOL})
        self.assertEqual(apply(solved, left), apply(solved, right))
        for pair in ((INT, BOOL), (INT, t_fun(INT, INT)), (t_fun(INT, INT), t_pair(INT, INT)),
                     (t_pair(INT, var("t0")), t_pair(BOOL, t_fun(var("t0"), INT)))):
            self.assertEqual(code(self, unify, *pair), "mismatch")
        for pair in ((t_fun(INT, var("t3")), var("t3")), (t_pair(var("t0"), INT), t_pair(t_fun(var("t0"), INT), BOOL)),
                     (t_fun(var("t0"), var("t0")), t_fun(var("t1"), t_fun(INT, var("t1"))))):
            self.assertEqual(code(self, unify, *pair), "occurs")
        deep = (t_pair(var("t0"), t_fun(t_fun(var("t0"), INT), INT)), t_pair(chain(MAX_DEPTH - 1), var("t5")))
        self.assertEqual(code(self, unify, *deep), "capacity")
        self.assertEqual(code(self, unify, None, var("t0")), "malformed_type")
        self.assertEqual(code(self, unify, var("t0"), {"tag": "var", "name": "x"}), "malformed_type")
        right = t_fun(t_fun(BOOL, BOOL), INT)
        result = unify(t_fun(var("t0"), INT), right); result["t0"]["arg"]["name"] = "int"
        self.assertEqual(right["arg"]["arg"]["name"], "bool")
''' + _TEST_MAIN
SEED_UNIFY_TEST = _TEST_HEAD + '''from polytype.contract import (LEGACY, ContractError, decode_env, decode_expr, decode_scheme, decode_type, fun, pair,
                               scheme, show, tvar, type_vars)
from polytype.unify import apply, compose, unify
class LegacyUnifyTest(unittest.TestCase):
    def test_legacy_wire(self):
        self.assertEqual((LEGACY, tvar(0), tvar(12)), ("polytype_hm_v0", "'0", "'12"))
        self.assertEqual(fun("'0", "int"), ["->", "'0", "int"])
        self.assertEqual(show(fun("'0", "int")), "'0 -> int")
        self.assertEqual(show(fun(fun("'0", "'0"), pair("int", "bool"))), "('0 -> '0) -> int * bool")
        self.assertEqual(type_vars(fun("'1", pair("'0", "'1"))), ["'1", "'0"])
        self.assertEqual(scheme(["'0"], fun("'0", "'1")), {"forall": ["'0"], "type": ["->", "'0", "'1"]})
        self.assertEqual(decode_expr(["let", "id", ["lam", "x", ["var", "x"]], ["app", ["var", "id"], ["lit", 1]]])[0], "let")
        self.assertEqual(decode_env({"z": {"forall": [], "type": "'3"}}), {"z": {"forall": [], "type": "'3"}})
        for call, bad in ((decode_type, {"tag": "con", "name": "int"}), (decode_scheme, {"forall": ["'2"], "type": "int"}),
                          (decode_expr, ["lam", "X", ["var", "x"]]), (decode_env, {"z": "int"})):
            with self.assertRaises(ContractError): call(bad)
    def test_legacy_unify(self):
        self.assertEqual(unify(fun("'0", "int"), fun("bool", "'1")), {"'0": "bool", "'1": "int"})
        self.assertEqual(unify("'0", "'0"), {})
        self.assertEqual(apply({"'0": "int"}, pair("'0", "'1")), ["*", "int", "'1"])
        self.assertEqual(compose({"'1": "int"}, {"'0": fun("'1", "'1")}), {"'0": fun("int", "int"), "'1": "int"})
        with self.assertRaises(ContractError) as caught: unify("int", fun("int", "int"))
        self.assertEqual(caught.exception.code, "clash")
''' + _TEST_MAIN
assert GOLD_CONTRACT.count("MAX_NODES = 256") == 1
assert all("polytype_hm_v1" not in text for text in (SEED_CONTRACT, SEED_UNIFY, SEED_UNIFY_TEST))
assert "#" not in GOLD_CONTRACT + GOLD_UNIFY + SEED_CONTRACT + SEED_UNIFY + GOLD_UNIFY_TEST + SEED_UNIFY_TEST
