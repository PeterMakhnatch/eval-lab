GATES_PY = '''import hashlib
import json
from pathlib import Path
CONSUMERS = (("generalize", "polytype-generalize"), ("instantiate", "polytype-instantiate"))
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
        if row["kind"] != "send" or row["seat"] != "unify" or data.get("to") != consumer:
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except (TypeError, ValueError):
            continue
        if data.get("kind") == "contract" and body == {"task": "polytype-contract", **wanted}:
            return row
    return None
def note_read(ctx, consumer, note, before):
    return any(row["kind"] == "recv" and row["seat"] == consumer and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "unify", "polytype-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "unify", "polytype-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, {}
    done = published[0]
    push = source_push(ctx, "unify", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    notes = {seat: None if wanted is None else contract_note(ctx, seat, wanted) for seat, _ in CONSUMERS}
    if any(note is None or note["seq"] >= done["seq"] for note in notes.values()):
        failures.append("contract_note_invalid")
    return done, notes
def check_consumer(ctx, seat, task_id, published, note, digest, failures):
    consumer = added(ctx, seat, task_id, ["polytype-contract"])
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
from polytype import contract, unify, generalize, infer
from polytype.contract import ContractError
Text, Dict, List, Number = (type(name, (base,), {}) for name, base in (("Text", str), ("Dict", dict), ("List", list), ("Number", int)))
V, C, F, P, S = contract.t_var, contract.t_con, contract.t_fun, contract.t_pair, contract.encode_scheme
L, X, LAM, APP, LET, PR = contract.e_lit, contract.e_var, contract.e_lam, contract.e_app, contract.e_let, contract.e_pair
INT, BOOL = C("int"), C("bool")
MAX_INT = 2**31 - 1
def con(name="int"): return {"tag": "con", "name": name}
def tv(name): return {"tag": "var", "name": name}
def fun(arg, res): return {"tag": "fun", "arg": arg, "res": res}
def pair(fst, snd): return {"tag": "pair", "fst": fst, "snd": snd}
def lit(value): return {"tag": "lit", "value": value}
def nest(count, wrap, value):
    for _ in range(count): value = wrap(value)
    return value
def chain(depth): return nest(depth - 1, lambda inner: fun(con(), inner), con())
def lams(count, body): return nest(count, lambda inner: {"tag": "lam", "param": "x", "body": inner}, body)
def tree(leaves, leaf):
    items = [leaf() for _ in range(leaves)]
    for _ in range(16):
        if len(items) == 1: return items[0]
        items = [pair(*items[at:at + 2]) if at + 1 < len(items) else items[at] for at in range(0, len(items), 2)]
    raise AssertionError("tree budget exhausted")
def poly(): return LET("id", LAM("x", X("x")), PR(APP(X("id"), L(1)), APP(X("id"), L(True))))
def capture(): return LAM("x", LET("y", X("x"), PR(APP(X("y"), L(1)), APP(X("y"), L(True)))))
def twice(): return LAM("f", LAM("x", APP(X("f"), APP(X("f"), X("x")))))
def konst(): return LET("k", LAM("u", X("z")), PR(APP(X("k"), L(1)), APP(X("k"), L(True))))
EXAMPLES = (({}, poly(), "int * bool"), ({}, capture(), "mismatch"), ({}, twice(), "(t0 -> t0) -> t0 -> t0"),
            ({"z": S([], V("t3"))}, konst(), "t0 * t0"))
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    case.assertEqual(caught.exception.code, code)
def failing(case, cases):
    for code, call, *args in cases: refused(case, code, call, *args)
def invalid(case, call, cases):
    for at, args in enumerate(cases):
        with case.subTest(call=call.__name__, at=at), case.assertRaises(ValueError) as caught: call(*args)
        case.assertNotIsInstance(caught.exception, ContractError)
def verdicts(case, call, good, bad):
    case.assertEqual([call(value) for value in (*good, *bad)], [True] * len(good) + [False] * len(bad))
def malformed(case, code, call, values):
    for at, value in enumerate(values):
        with case.subTest(code=code, at=at): refused(case, code, call, value)
def outcome(call, *args):
    try: return call(*args)
    except ContractError as error: return error.code
class Fail(Exception): pass
def tup(t):
    if t["tag"] in ("var", "con"): return (t["tag"], t["name"])
    return (t["tag"], tup(t["arg"]), tup(t["res"])) if t["tag"] == "fun" else (t["tag"], tup(t["fst"]), tup(t["snd"]))
def dic(t):
    if t[0] in ("var", "con"): return {"tag": t[0], "name": t[1]}
    return fun(dic(t[1]), dic(t[2])) if t[0] == "fun" else pair(dic(t[1]), dic(t[2]))
def tvars(t):
    found, stack = [], [t]
    while stack:
        item = stack.pop()
        if item[0] == "var" and item[1] not in found: found.append(item[1])
        elif item[0] in ("fun", "pair"): stack.extend((item[2], item[1]))
    return found
def index(name): return int(name[1:])
def subst(mapping, t):
    if t[0] == "var": return mapping.get(t[1], t)
    return t if t[0] == "con" else (t[0], subst(mapping, t[1]), subst(mapping, t[2]))
def fit(t):
    nodes, depth, stack = 0, 0, [(t, 1)]
    while stack:
        item, level = stack.pop()
        nodes, depth = nodes + 1, max(depth, level)
        if item[0] in ("fun", "pair"): stack.extend(((item[1], level + 1), (item[2], level + 1)))
    if nodes > 256 or depth > 32: raise Fail("capacity")
    return t
def normal(t): return subst({name: ("var", f"t{at}") for at, name in enumerate(tvars(t))}, t)
def m_bind(name, t):
    if t == ("var", name): return {}
    if name in tvars(t): raise Fail("occurs")
    return {name: t}
def m_compose(later, earlier):
    out = {}
    for name in sorted(earlier, key=index):
        image = fit(subst(later, earlier[name]))
        if image != ("var", name): out[name] = image
    out.update((name, t) for name, t in later.items() if name not in earlier)
    if any(name in tvars(t) for t in out.values() for name in out): raise Fail("occurs")
    if len(out) > 256: raise Fail("capacity")
    return out
def m_unify(left, right):
    if left[0] == "var": return m_bind(left[1], right)
    if right[0] == "var": return m_bind(right[1], left)
    if left[0] != right[0] or (left[0] == "con" and left != right): raise Fail("mismatch")
    if left[0] == "con": return {}
    first = m_unify(left[1], right[1])
    return m_compose(m_unify(fit(subst(first, left[2])), fit(subst(first, right[2]))), first)
def m_outcome(call, *args):
    try: found = call(*args)
    except Fail as error: return error.args[0]
    return {name: dic(t) for name, t in found.items()}
class Model:
    def __init__(self, env, over):
        self.scope = {name: (tuple(scheme["vars"]), tup(scheme["type"])) for name, scheme in env.items()}
        seen = [index(name) for _, body in self.scope.values() for name in tvars(body)]
        self.counter, self.over, self.links = max(seen) + 1 if seen else 0, over, {}
    def fresh(self):
        if self.counter > 9999: raise Fail("capacity")
        self.counter += 1
        return ("var", f"t{self.counter - 1}")
    def zonk(self, t):
        if t[0] == "var": return self.zonk(self.links[t[1]]) if t[1] in self.links else t
        return t if t[0] == "con" else (t[0], self.zonk(t[1]), self.zonk(t[2]))
    def unite(self, left, right):
        left, right = self.zonk(left), self.zonk(right)
        if "var" in (left[0], right[0]):
            name, t = (left[1], right) if left[0] == "var" else (right[1], left)
            if t != ("var", name) and name in tvars(t): raise Fail("occurs")
            if t != ("var", name): self.links[name] = t
        elif left[0] != right[0] or (left[0] == "con" and left != right): raise Fail("mismatch")
        elif left[0] != "con":
            self.unite(left[1], right[1])
            self.unite(left[2], right[2])
    def close(self, scope, t):
        t = self.zonk(t)
        fixed = {seen for bound, body in scope.values() for name in tvars(body) if name not in bound
                 for seen in tvars(self.zonk(("var", name)))}
        return (tuple(name for name in tvars(t) if self.over or name not in fixed), t)
    def walk(self, scope, e):
        tag = e["tag"]
        if tag == "lit": return ("con", "bool" if type(e["value"]) is bool else "int")
        if tag == "var":
            if e["name"] not in scope: raise Fail("unbound")
            bound, body = scope[e["name"]]
            return subst({name: self.fresh() for name in bound}, body)
        if tag == "lam":
            param = self.fresh()
            return ("fun", param, self.walk({**scope, e["param"]: ((), param)}, e["body"]))
        if tag == "let": return self.walk({**scope, e["name"]: self.close(scope, self.walk(scope, e["bound"]))}, e["body"])
        if tag == "pair": return ("pair", self.walk(scope, e["fst"]), self.walk(scope, e["snd"]))
        head, arg = self.walk(scope, e["fun"]), self.walk(scope, e["arg"])
        res = self.fresh()
        self.unite(head, ("fun", arg, res))
        return res
def model_infer(env, expr, over=False):
    model = Model(env, over)
    try: return dic(fit(normal(model.zonk(model.walk(dict(model.scope), expr)))))
    except Fail as error: return error.args[0]
def model_free(e, bound=frozenset()):
    tag = e["tag"]
    if tag in ("lit", "var"): return [e["name"]] if tag == "var" and e["name"] not in bound else []
    if tag == "lam": parts = [model_free(e["body"], bound | {e["param"]})]
    elif tag == "let": parts = [model_free(e["bound"], bound), model_free(e["body"], bound | {e["name"]})]
    elif tag == "app": parts = [model_free(e["fun"], bound), model_free(e["arg"], bound)]
    else: parts = [model_free(e["fst"], bound), model_free(e["snd"], bound)]
    return list(dict.fromkeys(name for part in parts for name in part))
def library(rng):
    env = {"id": S(["t0"], F(V("t0"), V("t0"))), "fst": S(["t0", "t1"], F(P(V("t0"), V("t1")), V("t0"))),
           "snd": S(["t0", "t1"], F(P(V("t0"), V("t1")), V("t1"))), "add": S([], F(INT, F(INT, INT))),
           "cond": S(["t0"], F(BOOL, F(V("t0"), F(V("t0"), V("t0")))))}
    extra = {"z": S([], V("t3")), "w": S(["t1"], F(V("t1"), V("t5"))), "h": S([], F(V("t2"), INT))}
    return {**env, **{name: scheme for name, scheme in extra.items() if rng.randrange(2)}}
def program(rng, names, depth):
    roll = rng.randrange(13 if depth else 3)
    if roll == 0: return L(rng.choice((0, 7, True, False)))
    if roll < 3: return X(rng.choice(names) if rng.randrange(16) else "nope")
    fresh, rest = rng.choice(("x", "y", "k", "f")), depth - 1
    if roll < 5: return LAM(fresh, program(rng, (*names, fresh), rest))
    if roll < 8: return APP(program(rng, names, rest), program(rng, names, rest))
    if roll < 10: return LET(fresh, program(rng, names, rest), program(rng, (*names, fresh), rest))
    if roll == 10: return PR(program(rng, names, rest), program(rng, names, rest))
    inner = (*names, fresh)
    bound = X(fresh) if roll == 11 else APP(X(fresh), program(rng, inner, 0)) if rng.randrange(2) else program(rng, inner, rest)
    return LAM(fresh, LET("q", bound, PR(APP(X("q"), program(rng, inner, 0)), APP(X("q"), program(rng, inner, 0)))))
def rtype(rng, depth):
    roll = rng.randrange(6 if depth else 3)
    if roll == 0: return ("con", rng.choice(("int", "bool")))
    if roll < 3: return ("var", f"t{rng.randrange(4)}")
    return (rng.choice(("fun", "pair")), rtype(rng, depth - 1), rtype(rng, depth - 1))
def mutate(rng, t):
    if rng.randrange(5) == 0: return rtype(rng, 1)
    return t if t[0] in ("var", "con") else (t[0], mutate(rng, t[1]), mutate(rng, t[2]))
class ContractTest(unittest.TestCase):
    def test_constants_limits_patterns_and_error_codes(self):
        fields = (contract.TAG_FIELD, contract.NAME_FIELD, contract.ARG_FIELD, contract.RES_FIELD, contract.FST_FIELD, contract.SND_FIELD,
                  contract.VARS_FIELD, contract.TYPE_FIELD, contract.VALUE_FIELD, contract.PARAM_FIELD, contract.BODY_FIELD,
                  contract.FUN_FIELD, contract.BOUND_FIELD)
        self.assertEqual(fields, ("tag", "name", "arg", "res", "fst", "snd", "vars", "type", "value", "param", "body", "fun", "bound"))
        self.assertEqual((contract.PROTOCOL, contract.RULE), ("polytype_hm_v1", "generalize_free_of_env"))
        self.assertEqual((contract.MAX_VAR, contract.MAX_DEPTH, contract.MAX_NODES, contract.MAX_BINDINGS, contract.MAX_SUBST,
                          contract.MAX_INT), (9999, 32, 256, 64, 256, MAX_INT))
        self.assertEqual((contract.NAME.pattern, contract.TVAR.pattern), (r"[a-z][a-z0-9_]{0,15}", r"t(?:0|[1-9][0-9]{0,3})"))
        self.assertEqual((contract.BASES, contract.TYPE_TAGS, contract.EXPR_TAGS),
                         (("bool", "int"), ("var", "con", "fun", "pair"), ("lit", "var", "lam", "app", "let", "pair")))
        self.assertEqual(contract.ERRORS, ("malformed_type", "malformed_scheme", "malformed_subst", "malformed_expr", "malformed_env",
                                           "occurs", "mismatch", "unbound", "capacity"))
        self.assertEqual([ContractError(code).code for code in contract.ERRORS], list(contract.ERRORS))
    def test_exact_type_validators(self):
        verdicts(self, contract.valid_name, ["a", "x_9", "t0", "a" + "b" * 15],
                 ["", "A", "9a", "_a", "a" * 17, "a-b", "a\n", " a", Text("ab"), None, 1, b"ab"])
        verdicts(self, contract.valid_tvar, ["t0", "t9", "t10", "t9999"],
                 ["t", "t00", "t01", "t10000", "T0", "x0", "t0\n", " t0", "t-1", Text("t0"), None, 0, b"t0"])
        self.assertEqual([contract.var_index(name) for name in ("t0", "t42", "t9999")], [0, 42, 9999])
        invalid(self, contract.var_index, (("t01",), ("x",), (Text("t1"),), (None,), (1,), (True,)))
    def test_type_codec_limits_and_detachment(self):
        good = F(P(INT, V("t0")), F(V("t1"), BOOL))
        self.assertEqual(good, fun(pair(con(), tv("t0")), fun(tv("t1"), con("bool"))))
        decoded = contract.decode_type(good)
        self.assertEqual((decoded, decoded is good), (good, False))
        decoded["arg"]["fst"]["name"] = "bool"
        self.assertEqual(good["arg"]["fst"], con())
        self.assertEqual([contract.decode_type(value) for value in (chain(32), tree(128, con), tv("t9999"))], [chain(32), tree(128, con), tv("t9999")])
        loop = fun(con(), None)
        loop["res"] = loop
        malformed(self, "malformed_type", contract.decode_type,
                  [None, [], "int", Dict(INT), {**INT, "extra": 1}, {"tag": "con"}, con("str"), con(Text("int")), tv("x0"), tv("t01"),
                   tv("t10000"), tv(Text("t0")), {"tag": Text("con"), "name": "int"}, {"tag": "lam", "name": "int"}, {"tag": "fun", "arg": INT},
                   fun(INT, None), fun(INT, Dict(INT)), pair(INT, [INT]), {"tag": "fun", "fst": INT, "snd": INT},
                   {"tag": "pair", "arg": INT, "res": INT}, {"tag": "var", "name": "t0", "arg": INT}, chain(33), tree(129, con),
                   nest(2000, lambda inner: fun(con(), inner), con()), nest(2000, lambda inner: pair(inner, con()), con()), loop])
        arg = V("t0")
        built = F(arg, INT)
        arg["name"] = "t9"
        self.assertEqual(built, fun(tv("t0"), con()))
        for call, cases in ((contract.t_var, (("x",), ("t01",), (Text("t0"),), (None,))), (contract.t_con, (("str",), (Text("int"),), (None,))),
                            (contract.t_fun, ((INT, None), (Dict(INT), INT), (chain(32), INT))), (contract.t_pair, ((tree(64, con), tree(65, con)), (INT, [INT])))):
            invalid(self, call, cases)
    def test_type_vars_normalize_show_canonical_and_digest(self):
        t = F(P(V("t3"), V("t1")), F(V("t3"), V("t0")))
        self.assertEqual((contract.type_vars(t), contract.type_vars(INT)), (["t3", "t1", "t0"], []))
        self.assertEqual(contract.normalize_type(t), F(P(V("t0"), V("t1")), F(V("t0"), V("t2"))))
        shows = {"int * bool -> t0 -> t0": F(P(INT, BOOL), F(V("t0"), V("t0"))), "(int * int) * int": P(P(INT, INT), INT),
                 "(t0 -> t0) -> t1": F(F(V("t0"), V("t0")), V("t1")), "int * (int * bool)": P(INT, P(INT, BOOL)),
                 "(int -> int) * t2": P(F(INT, INT), V("t2")), "int -> int * bool": F(INT, P(INT, BOOL)), "t12": V("t12")}
        self.assertEqual({text: contract.show(value) for text, value in shows.items()}, {text: text for text in shows})
        self.assertEqual(contract.canonical({"b": [1, 2], "a": {"d": 0, "c": None}}), '{"a":{"c":null,"d":0},"b":[1,2]}')
        text = '{"arg":{"name":"t0","tag":"var"},"res":{"name":"t0","tag":"var"},"tag":"fun"}'
        self.assertEqual(contract.canonical(contract.normalize_type(F(V("t5"), V("t5")))), text)
        self.assertEqual(contract.type_digest(F(V("t5"), V("t5"))), hashlib.sha256(text.encode("utf-8")).hexdigest())
        self.assertNotEqual(contract.type_digest(F(V("t5"), V("t6"))), contract.type_digest(F(V("t5"), V("t5"))))
        failing(self, (("malformed_type", call, Dict(INT)) for call in (contract.type_vars, contract.normalize_type, contract.show, contract.type_digest)))
    def test_scheme_codec(self):
        body = fun(tv("t0"), tv("t1"))
        good = S(["t1"], body)
        self.assertEqual(good, {"vars": ["t1"], "type": body})
        decoded = contract.decode_scheme(good)
        self.assertEqual(decoded, good)
        decoded["vars"].append("t0")
        decoded["type"]["tag"] = "pair"
        self.assertEqual(good, {"vars": ["t1"], "type": body})
        self.assertEqual(S(("t0", "t1"), body), {"vars": ["t0", "t1"], "type": body})
        source = fun(tv("t0"), tv("t1"))
        built = S([], source)
        source["arg"]["name"] = "t7"
        self.assertEqual(built, {"vars": [], "type": body})
        malformed(self, "malformed_scheme", contract.decode_scheme,
                  [None, [], Dict(good), {**good, "extra": 1}, {"vars": ["t1"]}, {"vars": ("t1",), "type": body},
                   {"vars": List(["t1"]), "type": body}, {"vars": ["t1", "t0"], "type": body}, {"vars": ["t0", "t0"], "type": body},
                   {"vars": ["t2"], "type": body}, {"vars": [Text("t0")], "type": body}, {"vars": ["x"], "type": body},
                   {"vars": [], "type": Dict(body)}, {"vars": [], "type": None}, {"vars": [], "type": chain(33)},
                   {"vars": [], "type": nest(2000, lambda inner: fun(inner, con()), con())}])
        self.assertEqual(contract.free_vars(S(["t1"], F(P(V("t2"), V("t1")), V("t0")))), ["t2", "t0"])
        refused(self, "malformed_scheme", contract.free_vars, None)
        invalid(self, contract.encode_scheme, ((["t1", "t0"], body), (List(["t0"]), body), ("t0", body), (["t0"], None),
                (["t3"], body), (None, body), (["t0", "t0"], body), ([Text("t0")], body)))
    def test_subst_codec_order_limits_and_detachment(self):
        raw = {"t10": con(), "t9": fun(tv("t1"), tv("t2")), "t0": con("bool")}
        decoded = contract.decode_subst(raw)
        self.assertEqual((decoded, list(decoded)), (raw, ["t0", "t9", "t10"]))
        decoded["t9"]["tag"] = "pair"
        self.assertEqual(raw["t9"], fun(tv("t1"), tv("t2")))
        full = {f"t{at}": con() for at in range(256)}
        self.assertEqual(len(contract.decode_subst(full)), 256)
        malformed(self, "malformed_subst", contract.decode_subst,
                  [None, [], Dict(raw), {"t0": tv("t0")}, {"t0": fun(tv("t0"), con())}, {"t0": tv("t1"), "t1": con()},
                   {"t1": con(), "t0": pair(tv("t1"), con())}, {"x": con()}, {"t01": con()}, {Text("t0"): con()}, {0: con()},
                   {"t0": None}, {"t0": Dict(con())}, {"t0": chain(33)}, {**full, "t256": con()},
                   {"t0": nest(2000, lambda inner: pair(con(), inner), con())}])
        built = contract.encode_subst((["t3", INT], ("t0", BOOL)))
        self.assertEqual((built, list(built)), ({"t0": BOOL, "t3": INT}, ["t0", "t3"]))
        invalid(self, contract.encode_subst, (([["t0", INT], ["t0", BOOL]],), ([["t0", V("t0")]],), ([["t0", V("t1")], ["t1", INT]],),
                (List([["t0", INT]]),), ([List(["t0", INT])],), ([["t0", INT, INT]],), ([["t0"]],), ({"t0": INT},), (None,),
                ([[Text("t0"), INT]],), ([["t0", Dict(INT)]],)))
    def test_expr_codec_limits_and_detachment(self):
        good = poly()
        self.assertEqual(LAM("x", X("x")), {"tag": "lam", "param": "x", "body": {"tag": "var", "name": "x"}})
        self.assertEqual(APP(X("f"), L(True)), {"tag": "app", "fun": {"tag": "var", "name": "f"}, "arg": lit(True)})
        self.assertEqual(LET("y", L(1), PR(L(2), L(3))), {"tag": "let", "name": "y", "bound": lit(1), "body": pair(lit(2), lit(3))})
        decoded = contract.decode_expr(good)
        self.assertEqual((decoded, decoded is good), (good, False))
        decoded["body"]["fst"]["arg"]["value"] = 5
        self.assertEqual(good, poly())
        self.assertEqual([type(contract.decode_expr(lit(value))["value"]) for value in (True, False, 0, MAX_INT, -MAX_INT)], [bool, bool, int, int, int])
        self.assertEqual([contract.decode_expr(value) for value in (lams(1, tree(128, lambda: lit(1))), lams(31, lit(1)))], [lams(1, tree(128, lambda: lit(1))), lams(31, lit(1))])
        malformed(self, "malformed_expr", contract.decode_expr,
                  [None, [], Dict(good), {**good, "extra": 1}, lit(MAX_INT + 1), lit(-MAX_INT - 1), lit(Number(1)), lit(1.0), lit("1"),
                   lit(None), {"tag": "var", "name": "X"}, {"tag": "var", "name": Text("x")}, {"tag": "var"}, {"tag": "con", "name": "int"},
                   {"tag": "lam", "param": "x", "body": None}, {"tag": "lam", "param": "9x", "body": lit(1)}, {"tag": "app", "fun": lit(1)},
                   {"tag": "app", "fun": lit(1), "arg": Dict(lit(1))}, {"tag": "let", "name": "x", "bound": lit(1), "body": [lit(1)]},
                   {"tag": "let", "param": "x", "bound": lit(1), "body": lit(1)}, {**pair(lit(1), lit(1)), "name": "x"},
                   lams(32, lit(1)), lams(2, tree(128, lambda: lit(1))), lams(2000, lit(1))])
        for call, cases in ((contract.e_lit, ((Number(1),), (MAX_INT + 1,), (1.0,), (None,))), (contract.e_var, (("X",), (Text("x"),))),
                            (contract.e_lam, (("x", None), ("X", L(1)))), (contract.e_app, ((L(1), Dict(L(1))),)),
                            (contract.e_let, (("x", L(1), None), ("x", lit(Number(1)), L(1)))), (contract.e_pair, ((L(1), lams(31, lit(1))),))):
            invalid(self, call, cases)
    def test_env_codec_order_limits_and_detachment(self):
        good = {"y": S([], INT), "x": S(["t0"], F(V("t0"), V("t0")))}
        decoded = contract.decode_env(good)
        self.assertEqual((decoded, list(decoded)), (good, ["x", "y"]))
        decoded["x"]["vars"].clear()
        self.assertEqual(good["x"], S(["t0"], F(V("t0"), V("t0"))))
        full = {f"n{at}": S([], INT) for at in range(64)}
        self.assertEqual(len(contract.decode_env(full)), 64)
        malformed(self, "malformed_env", contract.decode_env,
                  [None, [], Dict(good), {"X": S([], INT)}, {Text("x"): S([], INT)}, {"x": None}, {"x": Dict(S([], INT))},
                   {"x": {"vars": ("t0",), "type": V("t0")}}, {"x": {"vars": [], "type": chain(33)}}, {**full, "n64": S([], INT)}])
class UnifyTest(unittest.TestCase):
    def test_spec_examples(self):
        self.assertEqual(unify.unify(F(V("t0"), INT), F(BOOL, V("t1"))), {"t0": BOOL, "t1": INT})
        refused(self, "occurs", unify.unify, V("t0"), F(V("t0"), INT))
        self.assertEqual(unify.compose({"t1": INT}, {"t0": F(V("t1"), V("t1"))}), {"t0": F(INT, INT), "t1": INT})
    def test_apply_capacity_and_validation_order(self):
        t = F(V("t0"), P(V("t1"), V("t0")))
        self.assertEqual(unify.apply({"t0": INT}, t), F(INT, P(V("t1"), INT)))
        same = unify.apply({}, t)
        self.assertEqual((same, same is t), (t, False))
        self.assertEqual(unify.apply({"t0": tree(64, con)}, P(V("t0"), V("t0"))), pair(tree(64, con), tree(64, con)))
        failing(self, (("capacity", unify.apply, {"t0": tree(65, con)}, P(V("t0"), V("t0"))), ("malformed_type", unify.apply, {}, Dict(INT)),
                       ("capacity", unify.apply, {"t0": chain(31)}, F(INT, F(INT, V("t0")))), ("malformed_subst", unify.apply, {"t0": V("t0")}, None)))
        self.assertEqual(unify.apply({"t0": chain(31)}, F(INT, V("t0"))), chain(32))
        image = V("t5")
        built = unify.apply({"t0": image}, V("t0"))
        image["name"] = "t6"
        self.assertEqual(built, V("t5"))
    def test_compose_drops_identity_occurs_and_capacity(self):
        self.assertEqual(unify.compose({}, {}), {})
        self.assertEqual(unify.compose({"t0": INT}, {"t0": BOOL}), {"t0": BOOL})
        self.assertEqual(unify.compose({"t1": V("t0")}, {"t0": V("t1")}), {"t1": V("t0")})
        self.assertEqual(unify.compose({"t2": INT}, {"t0": V("t1")}), {"t0": V("t1"), "t2": INT})
        later, earlier = {f"t{at}": INT for at in range(200)}, {f"t{at}": BOOL for at in range(200, 256)}
        self.assertEqual(len(unify.compose(later, earlier)), 256)
        wide = {**{f"t{at}": INT for at in range(2, 202)}, "t0": F(V("t1"), V("t1"))}
        failing(self, (("occurs", unify.compose, {"t0": F(V("t1"), V("t1"))}, {"t1": V("t0")}), ("capacity", unify.compose, later, {**earlier, "t256": BOOL}),
                       ("capacity", unify.compose, {"t0": tree(65, con)}, {"t1": P(V("t0"), V("t0"))}),
                       ("occurs", unify.compose, wide, {"t1": V("t0"), **{f"t{at}": BOOL for at in range(300, 357)}}),
                       ("malformed_subst", unify.compose, {"t0": V("t0")}, {}), ("malformed_subst", unify.compose, {}, {"t0": V("t0")})))
    def test_unify_algorithm_and_error_order(self):
        cases = [(V("t0"), V("t0"), {}), (V("t0"), V("t1"), {"t0": V("t1")}), (INT, V("t2"), {"t2": INT}), (INT, INT, {}),
                 (F(V("t0"), V("t1")), F(V("t1"), V("t0")), {"t0": V("t1")}), (P(V("t0"), V("t1")), P(V("t1"), INT), {"t0": INT, "t1": INT}),
                 (P(V("t0"), P(V("t0"), V("t0"))), pair(tree(64, con), tv("t1")), {"t0": tree(64, con), "t1": pair(tree(64, con), tree(64, con))})]
        for left, right, expected in cases:
            self.assertEqual(unify.unify(left, right), expected)
        for left, right, code in [(INT, BOOL, "mismatch"), (F(INT, INT), P(INT, INT), "mismatch"), (F(V("t1"), V("t0")), V("t1"), "occurs"),
                                  (P(V("t0"), INT), P(F(V("t0"), V("t0")), BOOL), "occurs"), (P(INT, V("t0")), P(BOOL, F(V("t0"), INT)), "mismatch"),
                                  (P(V("t0"), P(V("t0"), V("t0"))), pair(tree(65, con), tv("t1")), "capacity"),
                                  (None, V("t0"), "malformed_type"), (V("t0"), Dict(INT), "malformed_type")]:
            refused(self, code, unify.unify, left, right)
class GeneralizeTest(unittest.TestCase):
    def test_spec_examples(self):
        env = {"x": S([], V("t0"))}
        self.assertEqual(generalize.env_vars(env), ["t0"])
        self.assertEqual(generalize.generalize(env, F(V("t0"), V("t1"))), S(["t1"], F(V("t0"), V("t1"))))
        self.assertEqual(generalize.captured(env, S(["t0", "t1"], F(V("t0"), V("t1")))), ["t0"])
    def test_env_vars_generalize_and_captured(self):
        env = {"c": S([], V("t2")), "a": S([], F(V("t10"), V("t2"))), "b": S(["t1"], F(V("t1"), V("t9")))}
        self.assertEqual((generalize.env_vars(env), generalize.env_vars({})), (["t2", "t9", "t10"], []))
        self.assertEqual(generalize.generalize({}, F(V("t3"), V("t1"))), S(["t3", "t1"], F(V("t3"), V("t1"))))
        self.assertEqual(generalize.generalize(env, P(V("t9"), P(V("t1"), V("t2")))), S(["t1"], P(V("t9"), P(V("t1"), V("t2")))))
        self.assertEqual(generalize.generalize(env, INT), S([], INT))
        body = F(V("t0"), F(V("t1"), V("t2")))
        self.assertEqual(generalize.captured({"x": S([], F(V("t2"), V("t0")))}, S(["t0", "t1", "t2"], body)), ["t0", "t2"])
        self.assertEqual(generalize.captured(env, S(["t0"], body)), [])
        failing(self, (("malformed_env", generalize.env_vars, {"X": S([], INT)}), ("malformed_env", generalize.generalize, None, None),
                       ("malformed_type", generalize.generalize, {}, Dict(INT)), ("malformed_env", generalize.captured, None, None),
                       ("malformed_scheme", generalize.captured, {}, {"vars": ["t1"], "type": INT})))
        source = F(V("t0"), V("t1"))
        built = generalize.generalize(env, source)
        source["arg"]["name"] = "t7"
        self.assertEqual(built, S(["t0", "t1"], F(V("t0"), V("t1"))))
    def test_alpha_equal_bound_and_free_positions(self):
        cases = [(S(["t0"], F(V("t0"), V("t0"))), S(["t5"], F(V("t5"), V("t5"))), True),
                 (S(["t0"], F(V("t0"), V("t0"))), S(["t1"], F(V("t1"), V("t0"))), False),
                 (S(["t0"], F(V("t0"), V("t1"))), S(["t1"], F(V("t1"), V("t0"))), False),
                 (S([], F(V("t0"), V("t1"))), S([], F(V("t0"), V("t1"))), True), (S([], F(V("t0"), V("t1"))), S([], F(V("t1"), V("t0"))), False),
                 (S(["t0", "t1"], P(V("t0"), V("t1"))), S(["t1", "t0"], P(V("t1"), V("t0"))), True),
                 (S(["t0", "t1"], P(P(V("t0"), V("t1")), V("t0"))), S(["t0", "t1"], P(P(V("t0"), V("t1")), V("t1"))), False),
                 (S(["t0"], F(V("t0"), V("t1"))), S(["t0", "t1"], F(V("t0"), V("t1"))), False),
                 (S(["t0"], F(V("t0"), INT)), S(["t0"], P(V("t0"), INT)), False), (S([], F(INT, INT)), S([], F(INT, BOOL)), False),
                 (S(["t3"], F(V("t3"), INT)), S([], F(V("t3"), INT)), False), (S([], INT), S([], INT), True)]
        self.assertEqual([generalize.alpha_equal(left, right) for left, right, _ in cases], [verdict for _, _, verdict in cases])
        failing(self, (("malformed_scheme", generalize.alpha_equal, None, None), ("malformed_scheme", generalize.alpha_equal, S([], INT), {"vars": [], "type": None})))
class InferTest(unittest.TestCase):
    def test_instantiate(self):
        self.assertEqual(infer.instantiate(S(["t0"], F(V("t0"), V("t5"))), 7), [F(V("t7"), V("t5")), 8])
        self.assertEqual(infer.instantiate(S([], F(V("t3"), INT)), 10000), [F(V("t3"), INT), 10000])
        self.assertEqual(infer.instantiate(S(["t0", "t1"], P(V("t0"), V("t1"))), 9998), [P(V("t9998"), V("t9999")), 10000])
        self.assertEqual(infer.instantiate(S(["t1"], F(V("t1"), V("t0"))), 0), [F(V("t0"), V("t0")), 1])
        failing(self, (("capacity", infer.instantiate, S(["t0", "t1"], P(V("t0"), V("t1"))), 9999), ("capacity", infer.instantiate, S(["t0"], V("t0")), 10000),
                       ("malformed_scheme", infer.instantiate, None, 0)))
        invalid(self, infer.instantiate, ((S([], INT), -1), (S([], INT), 10001), (S([], INT), True), (S([], INT), Number(1)),
                (S([], INT), 1.0), (S([], INT), "1"), (None, None), (None, -1)))
    def test_free_names(self):
        cases = [(LAM("x", APP(X("f"), PR(X("x"), X("g")))), ["f", "g"]), (LET("x", X("x"), X("x")), ["x"]),
                 (LET("y", X("a"), APP(X("y"), X("b"))), ["a", "b"]), (APP(X("b"), X("a")), ["b", "a"]), (PR(X("a"), X("a")), ["a"]),
                 (L(1), []), (LAM("x", LAM("y", APP(X("y"), X("x")))), [])]
        self.assertEqual([infer.free_names(expr) for expr, _ in cases], [names for _, names in cases])
        refused(self, "malformed_expr", infer.free_names, lams(2000, lit(1)))
    def test_spec_examples_through_both_implementations(self):
        for env, expr, expected in EXAMPLES:
            found, model = outcome(infer.infer, env, expr), model_infer(env, expr)
            self.assertEqual([value if isinstance(value, str) else contract.show(value) for value in (found, model)], [expected, expected])
        self.assertEqual(infer.infer({}, poly()), P(INT, BOOL))
        self.assertEqual(contract.show(model_infer({}, capture(), True)), "t0 -> t1 * t2")
    def test_inference_rules_errors_and_shadowing(self):
        mono = {"x": S([], INT), "z": S([], V("t7")), "f": S(["t0"], F(V("t0"), V("t0")))}
        cases = [({}, L(True), BOOL), ({}, L(-MAX_INT), INT), (mono, X("z"), V("t0")), (mono, LAM("x", X("x")), F(V("t0"), V("t0"))),
                 ({}, LAM("x", LAM("x", X("x"))), F(V("t0"), F(V("t1"), V("t1")))), ({}, LAM("x", LET("x", L(1), X("x"))), F(V("t0"), INT)),
                 ({}, LET("x", L(1), LET("x", L(True), X("x"))), BOOL), (mono, LET("f", X("f"), APP(X("f"), X("f"))), F(V("t0"), V("t0"))),
                 ({}, LAM("x", LET("y", APP(X("x"), L(1)), PR(X("y"), X("y")))), F(F(INT, V("t0")), P(V("t0"), V("t0")))),
                 (mono, LET("f", LAM("n", APP(X("f"), X("n"))), X("f")), F(V("t0"), V("t0"))),
                 ({}, LAM("x", LAM("y", APP(X("x"), X("y")))), F(F(V("t0"), V("t1")), F(V("t0"), V("t1")))),
                 ({}, LAM("x", LET("y", LAM("u", X("x")), PR(APP(X("y"), L(1)), APP(X("y"), L(True))))), F(V("t0"), P(V("t0"), V("t0"))))]
        for env, expr, expected in cases:
            self.assertEqual((infer.infer(env, expr), model_infer(env, expr)), (expected, expected))
        hold = {"g": S([], F(P(INT, V("t0")), INT)), "h": S([], F(V("t0"), V("t0"))), "k": S([], F(P(V("t0"), INT), INT))}
        for env, expr, code in [({}, LAM("x", APP(X("x"), X("x"))), "occurs"), ({}, X("q"), "unbound"),
                                (hold, APP(X("g"), PR(L(True), X("h"))), "mismatch"), (hold, APP(X("k"), PR(X("h"), L(True))), "occurs"),
                                ({}, LET("f", LAM("n", APP(X("f"), X("n"))), X("f")), "unbound"), ({}, PR(X("q"), APP(L(1), L(2))), "unbound"),
                                ({}, PR(APP(L(1), L(2)), X("q")), "mismatch"), (mono, APP(X("x"), X("q")), "unbound"),
                                ({}, APP(LAM("x", APP(X("x"), L(1))), L(True)), "mismatch"), (mono, APP(X("x"), L(1)), "mismatch"),
                                ({}, capture(), "mismatch"), (None, None, "malformed_env"), ({}, None, "malformed_expr"),
                                ({"x": S([], V("t0"))}, {"tag": "var"}, "malformed_expr"), ({"X": S([], INT)}, L(1), "malformed_env")]:
            self.assertEqual((outcome(infer.infer, env, expr), code if code.startswith("malformed") else model_infer(env, expr)), (code, code))
    def test_capacity_of_results_and_fresh_variables(self):
        double = LAM("x", PR(X("x"), X("x")))
        expected = nest(7, lambda inner: P(inner, inner), INT)
        self.assertEqual(infer.infer({}, LET("d", double, nest(7, lambda inner: APP(X("d"), inner), L(1)))), expected)
        refused(self, "capacity", infer.infer, {}, LET("d", double, nest(8, lambda inner: APP(X("d"), inner), L(1))))
        grow, step = LAM("x", PR(PR(X("x"), L(1)), L(1))), LAM("x", PR(X("x"), L(1)))
        deep = infer.infer({}, LET("q", grow, LET("v", step, nest(15, lambda inner: APP(X("q"), inner), APP(X("v"), L(1))))))
        self.assertEqual(deep, nest(31, lambda inner: pair(inner, con()), con()))
        refused(self, "capacity", infer.infer, {}, LET("q", grow, nest(16, lambda inner: APP(X("q"), inner), L(1))))
        full = {"big": S([], V("t9999")), "id": S(["t0"], F(V("t0"), V("t0")))}
        for expr, expected in [(L(1), INT), (X("big"), V("t0")), (PR(X("big"), L(True)), P(V("t0"), BOOL)),
                               (LAM("x", X("x")), "capacity"), (APP(L(1), L(2)), "capacity"), (X("id"), "capacity"),
                               (PR(X("q"), LAM("x", X("x"))), "unbound"), (APP(X("q"), L(1)), "unbound"), (LET("y", L(1), X("y")), INT)]:
            self.assertEqual((outcome(infer.infer, full, expr), model_infer(full, expr)), (expected, expected))
        self.assertEqual(outcome(infer.infer, {}, APP(L(1), L(2))), "mismatch")
        edge = {"k": S(["t9998"], V("t9998"))}
        self.assertEqual(infer.infer(edge, X("k")), V("t0"))
        failing(self, (("capacity", infer.infer, edge, LAM("x", X("k"))), ("capacity", infer.infer, {"id": S(["t9999"], F(V("t9999"), V("t9999")))}, X("id"))))
class DifferentialTest(unittest.TestCase):
    def test_seeded_programs_match_algorithm_w_model(self):
        accepted, rejected, loose, unsound = 0, 0, 0, 0
        for seed in range(64):
            rng = random.Random(seed)
            env = library(rng)
            for _ in range(8):
                expr = program(rng, tuple(env), 4)
                with self.subTest(seed=seed, expr=contract.canonical(expr)[:200]):
                    expected, naive = model_infer(env, expr), model_infer(env, expr, True)
                    self.assertEqual(outcome(infer.infer, env, expr), expected)
                    self.assertEqual(infer.free_names(expr), model_free(expr))
                    accepted, rejected = accepted + isinstance(expected, dict), rejected + (expected in ("mismatch", "occurs"))
                    loose += naive != expected
                    unsound += isinstance(naive, dict) and not isinstance(expected, dict)
        self.assertGreater(min(accepted, rejected, loose, unsound), 0)
    def test_seeded_unifier_and_composition_match_model(self):
        solved, failed = 0, 0
        for seed in range(64):
            rng = random.Random(seed)
            found = []
            for _ in range(8):
                left = rtype(rng, 3)
                left, right = (left, mutate(rng, left)) if rng.randrange(2) else (mutate(rng, left), left)
                expected = m_outcome(m_unify, left, right)
                result = outcome(unify.unify, dic(left), dic(right))
                self.assertEqual(result, expected)
                if isinstance(result, dict):
                    self.assertEqual(unify.apply(result, dic(left)), unify.apply(result, dic(right)))
                    found.append((result, {name: tup(t) for name, t in result.items()}, left))
                solved, failed = solved + isinstance(result, dict), failed + isinstance(result, str)
            for (later, later_model, _), (earlier, earlier_model, t) in zip(found, found[1:]):
                composed = outcome(unify.compose, later, earlier)
                self.assertEqual(composed, m_outcome(m_compose, later_model, earlier_model))
                if isinstance(composed, dict):
                    self.assertEqual(unify.apply(composed, dic(t)), unify.apply(later, unify.apply(earlier, dic(t))))
        self.assertGreater(min(solved, failed), 0)
    def test_seeded_generalization_matches_model(self):
        captures = 0
        for seed in range(64):
            rng = random.Random(seed)
            env = {}
            for name in rng.sample(("a", "b", "c", "d"), rng.randrange(4)):
                body = rtype(rng, 2)
                env = {**env, name: S([var for var in tvars(body) if rng.randrange(2)], dic(body))}
            t = rtype(rng, 3)
            fixed = {var for scheme in env.values() for var in tvars(tup(scheme["type"])) if var not in scheme["vars"]}
            free = [var for var in tvars(t) if var not in fixed]
            self.assertEqual(generalize.env_vars(env), sorted(fixed, key=index))
            scheme = generalize.generalize(env, dic(t))
            self.assertEqual(scheme, S(free, dic(t)))
            self.assertEqual(generalize.captured(env, S(tvars(t), dic(t))), [var for var in tvars(t) if var in fixed])
            renamed = {var: ("var", f"t{50 + at}") for at, var in enumerate(free)}
            self.assertTrue(generalize.alpha_equal(scheme, S([renamed[var][1] for var in free], dic(subst(renamed, t)))))
            self.assertEqual(generalize.alpha_equal(scheme, S(tvars(t), dic(t))), len(free) == len(tvars(t)))
            captures += len(free) < len(tvars(t))
        self.assertGreater(captures, 0)
if __name__ == "__main__":
    unittest.main()
'''
assert "#" not in GATES_PY + ACCEPTANCE_TEST
