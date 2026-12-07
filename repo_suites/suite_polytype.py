from __future__ import annotations

import json

from . import spec
from . import suite_polytype_checks as checks
from . import suite_polytype_data as data
from . import suite_polytype_handoff as handoff

POLYTYPE_SPEC = r"""# Let-polymorphic type inference
The package `polytype` is at the repository root. `polytype.contract` is the immutable published wire contract: name patterns, type, scheme, substitution, expression and environment codecs, renaming, rendering and the type digest. `polytype.unify` is the unify seat's substitution algebra and most general unifier, `polytype.generalize` is the generalize seat's environment variables, generalization, capture audit and scheme equivalence, and `polytype.infer` is the instantiate seat's scheme instantiation and let-polymorphic inference. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Seats exchange types, schemes, substitutions, expressions and environments only as the dictionaries of the contract and never touch the internals of another module.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached and never share structure with an argument.
Generalization: a let binding quantifies only the type variables of its type that are not free in the environment after the current substitution. A lambda parameter is bound with a scheme without variables, so its type variables stay free in the environment of the lambda body, and a let inside that body never quantifies them. Quantifying every variable of the bound type generalizes a captured lambda parameter: it accepts programs that have no type and gives other programs a type that is not principal.
Example: `poly = e_let("id", e_lam("x", e_var("x")), e_pair(e_app(e_var("id"), e_lit(1)), e_app(e_var("id"), e_lit(True))))` and `infer({}, poly)` returns `t_pair(t_con("int"), t_con("bool"))`, which `show` renders as `"int * bool"`. With `captured = e_lam("x", e_let("y", e_var("x"), e_pair(e_app(e_var("y"), e_lit(1)), e_app(e_var("y"), e_lit(True)))))`, `infer({}, captured)` raises `ContractError("mismatch")`, because `y` is the captured parameter `x` and both uses must agree; generalizing the captured parameter accepts it as `"t0 -> t1 * t2"`. `show(infer({}, e_lam("f", e_lam("x", e_app(e_var("f"), e_app(e_var("f"), e_var("x")))))))` is `"(t0 -> t0) -> t0 -> t0"`. With `env = {"z": encode_scheme([], t_var("t3"))}`, `show(infer(env, e_let("k", e_lam("u", e_var("z")), e_pair(e_app(e_var("k"), e_lit(1)), e_app(e_var("k"), e_lit(True))))))` is `"t0 * t0"`: `k` is generalized over the parameter variable but not over `t3`, which is free in the environment. `unify(t_fun(t_var("t0"), t_con("int")), t_fun(t_con("bool"), t_var("t1")))` returns `{"t0": t_con("bool"), "t1": t_con("int")}`, `unify(t_var("t0"), t_fun(t_var("t0"), t_con("int")))` raises `ContractError("occurs")`, and `compose({"t1": t_con("int")}, {"t0": t_fun(t_var("t1"), t_var("t1"))})` returns `{"t0": t_fun(t_con("int"), t_con("int")), "t1": t_con("int")}`. With `env = {"x": encode_scheme([], t_var("t0"))}`, `env_vars(env)` returns `["t0"]`, `generalize(env, t_fun(t_var("t0"), t_var("t1")))` returns `encode_scheme(["t1"], t_fun(t_var("t0"), t_var("t1")))` and `captured(env, encode_scheme(["t0", "t1"], t_fun(t_var("t0"), t_var("t1"))))` returns `["t0"]`. `instantiate(encode_scheme(["t0"], t_fun(t_var("t0"), t_var("t5"))), 7)` returns `[t_fun(t_var("t7"), t_var("t5")), 8]`.
## `polytype.contract`
Wire fields: `TAG_FIELD = "tag"`, `NAME_FIELD = "name"`, `ARG_FIELD = "arg"`, `RES_FIELD = "res"`, `FST_FIELD = "fst"`, `SND_FIELD = "snd"`, `VARS_FIELD = "vars"`, `TYPE_FIELD = "type"`, `VALUE_FIELD = "value"`, `PARAM_FIELD = "param"`, `BODY_FIELD = "body"`, `FUN_FIELD = "fun"` and `BOUND_FIELD = "bound"`. `PROTOCOL = "polytype_hm_v1"` and `RULE = "generalize_free_of_env"`.
Limits: `MAX_VAR = 9999`, `MAX_DEPTH = 32`, `MAX_NODES = 256`, `MAX_BINDINGS = 64`, `MAX_SUBST = 256` and `MAX_INT = 2**31 - 1`.
`NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")` names term variables and `TVAR = re.compile(r"t(?:0|[1-9][0-9]{0,3})")` names type variables. `BASES = ("bool", "int")`, `TYPE_TAGS = ("var", "con", "fun", "pair")`, `EXPR_TAGS = ("lit", "var", "lam", "app", "let", "pair")` and `ERRORS = ("malformed_type", "malformed_scheme", "malformed_subst", "malformed_expr", "malformed_env", "occurs", "mismatch", "unbound", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`.
- `valid_name(value)` and `valid_tvar(value)` are True only for a `str` matching `NAME` or `TVAR`. `var_index(name)` takes a valid type variable, raises `ValueError` otherwise, and returns `int(name[1:])`.
- A type is exactly `{"tag": "var", "name": v}` with v a valid type variable, `{"tag": "con", "name": b}` with b in `BASES`, `{"tag": "fun", "arg": a, "res": r}` or `{"tag": "pair", "fst": f, "snd": s}`, where a, r, f and s are types. A type has at most `MAX_NODES` dictionaries and depth at most `MAX_DEPTH`, where a var or con has depth 1. `decode_type(value)` returns a detached copy and raises `ContractError("malformed_type")` for anything else; it stops at depth `MAX_DEPTH + 1` and never fails with a recursion error. `t_var(name)`, `t_con(name)`, `t_fun(arg, res)` and `t_pair(fst, snd)` return the type and raise `ValueError` when `decode_type` would reject it.
- `type_vars(type)` runs `decode_type`, whose errors propagate, and returns the distinct variable names in order of first appearance in a left-to-right preorder walk: arg before res and fst before snd. `normalize_type(type)` returns the type with the variable at position i of `type_vars(type)` renamed to `f"t{i}"`, so 2 types are equal up to renaming exactly when their normal forms are equal.
- `show(type)` runs `decode_type` and renders a var or con as its name, a pair as `"L * R"` with L and R in parentheses when they are a fun or a pair, and a fun as `"A -> R"` with A in parentheses when it is a fun, so `show(t_fun(t_pair(t_con("int"), t_con("bool")), t_fun(t_var("t0"), t_var("t0"))))` is `"int * bool -> t0 -> t0"` and `show(t_pair(t_pair(t_con("int"), t_con("int")), t_con("int")))` is `"(int * int) * int"`.
- `canonical(value)` returns `json.dumps(value, sort_keys=True, separators=(",", ":"))`. `type_digest(type)` returns the SHA256 hex digest of the UTF-8 bytes of `canonical(normalize_type(type))`.
- A scheme is exactly `{"vars": [v, ...], "type": t}`, where t is a type and vars is a `list` of distinct type variables that is a subsequence of `type_vars(t)`: every bound variable occurs in t and they are listed in order of first appearance. `decode_scheme(value)` returns a detached copy and raises `ContractError("malformed_scheme")` for anything else, including a malformed nested type. `encode_scheme(vars, type)` takes vars as a `list` or `tuple`, returns the scheme with a list and raises `ValueError` when `decode_scheme` would reject it. `free_vars(scheme)` runs `decode_scheme`, whose errors propagate, and returns the variables of `type_vars` of its type that are not bound, in that order.
- A substitution is exactly a `dict` of at most `MAX_SUBST` entries, each mapping a valid type variable to a type other than the var of that same name, where no key occurs as a variable in any value. `decode_subst(value)` returns a detached copy with keys in ascending `var_index` order and raises `ContractError("malformed_subst")` for anything else. `encode_subst(bindings)` takes a `list` or `tuple` of `list` or `tuple` pairs `[name, type]` with distinct names, returns the substitution and raises `ValueError` when `decode_subst` would reject it.
- An expression is exactly `{"tag": "lit", "value": v}` with v a `bool` or an `int` in `[-MAX_INT, MAX_INT]`, `{"tag": "var", "name": x}`, `{"tag": "lam", "param": x, "body": e}`, `{"tag": "app", "fun": e, "arg": e}`, `{"tag": "let", "name": x, "bound": e, "body": e}` or `{"tag": "pair", "fst": e, "snd": e}`, where every x is a valid name and every e an expression, with at most `MAX_NODES` dictionaries and depth at most `MAX_DEPTH`. `decode_expr(value)` returns a detached copy and raises `ContractError("malformed_expr")` for anything else, without recursion errors. `e_lit(value)`, `e_var(name)`, `e_lam(param, body)`, `e_app(fun, arg)`, `e_let(name, bound, body)` and `e_pair(fst, snd)` return the expression and raise `ValueError` when `decode_expr` would reject it.
- An environment is exactly a `dict` of at most `MAX_BINDINGS` entries, each mapping a valid name to a scheme. `decode_env(value)` returns a detached copy with names in ascending order and raises `ContractError("malformed_env")` for anything else, including a malformed nested scheme.
## `polytype.unify`
- `apply(subst, type)` runs `decode_subst(subst)` and then `decode_type(type)`, whose errors propagate, and returns the type with every variable in the domain replaced by its image. It raises `ContractError("capacity")` when the result has more than `MAX_NODES` dictionaries or depth above `MAX_DEPTH`.
- `compose(later, earlier)` runs `decode_subst(later)` and then `decode_subst(earlier)`, whose errors propagate. In ascending order of the variables of earlier it maps each variable v to `apply(later, image)`, whose `capacity` propagates, and drops the binding when that is the var v itself; then it adds every binding of later whose variable is not in the domain of earlier. It raises `ContractError("occurs")` when a key occurs in a value of the result and then `ContractError("capacity")` above `MAX_SUBST` entries. Otherwise it returns the substitution, so `apply(compose(later, earlier), t)` equals `apply(later, apply(earlier, t))`.
- `unify(left, right)` runs `decode_type(left)` and then `decode_type(right)`, whose errors propagate, and returns the most general unifier built by this exact algorithm: when left is a var v it binds v to right; otherwise when right is a var v it binds v to left; otherwise it raises `ContractError("mismatch")` when the tags differ or 2 cons have different names, returns `{}` for 2 equal cons, and for 2 funs or 2 pairs it computes s1 by unifying the first children (arg or fst), s2 by unifying `apply(s1, ...)` of the second children (res or snd), and returns `compose(s2, s1)`. Binding v to t gives `{}` when t is the var v, raises `ContractError("occurs")` when v is in `type_vars(t)` and otherwise gives `{v: t}`. The errors of `apply` and `compose` propagate, and the first failing step decides the error.
## `polytype.generalize`
- `env_vars(env)` runs `decode_env(env)`, whose errors propagate, and returns the distinct `free_vars` of all its schemes in ascending `var_index` order.
- `generalize(env, type)` runs `decode_env(env)` and then `decode_type(type)`, whose errors propagate, and returns `encode_scheme(vars, type)` where vars are the variables of `type_vars(type)` that are not in `env_vars(env)`, in that order.
- `captured(env, scheme)` runs `decode_env(env)` and then `decode_scheme(scheme)`, whose errors propagate, and returns the bound variables of the scheme that are free in the environment, in the order of its vars. A non-empty result means that the scheme generalizes a variable captured by the environment, such as the type of an enclosing lambda parameter.
- `alpha_equal(left, right)` runs `decode_scheme(left)` and then `decode_scheme(right)`, whose errors propagate. It is True exactly when both types have the same shape and constructors and at every variable position either both variables are bound at the same index of their vars or both are free with the same name.
## `polytype.infer`
- `instantiate(scheme, start)` raises `ValueError` unless start is an `int` in `[0, MAX_VAR + 1]`, then runs `decode_scheme(scheme)`, whose errors propagate, and raises `ContractError("capacity")` when `start + len(vars) - 1` is above `MAX_VAR`. It returns `[type, start + len(vars)]`, where the type replaces the bound variable at index i by `f"t{start + i}"` and keeps every free variable.
- `free_names(expr)` runs `decode_expr(expr)`, whose errors propagate, and returns the distinct names that occur free in expr in order of first appearance in a left-to-right preorder walk: fun before arg, bound before body and fst before snd. A lam binds its param in its body and a let binds its name only in its body.
- `infer(env, expr)` runs `decode_env(env)` and then `decode_expr(expr)`, whose errors propagate, and runs algorithm W from left to right with a substitution S that starts empty and a counter that starts at 1 + the largest `var_index` of any variable in env, bound or free, or 0 when there is none. A fresh variable is `f"t{counter}"`, and the counter then grows by 1; allocating an index above `MAX_VAR` raises `ContractError("capacity")`. A lit is `int` or `bool` by the type of its value. A var looks up the innermost binding of its name in the lambda and let scopes and then env, raises `ContractError("unbound")` when there is none, and is `apply(S, instantiate(scheme, counter))`, which allocates one fresh variable per bound variable. A lam allocates a fresh variable a, binds its param to the scheme without variables of a and is the fun from `apply(S, a)` to the type of its body. An app infers fun as T1 and then arg as T2, allocates a fresh variable b, unifies `apply(S, T1)` with the fun from T2 to b, replaces S by the composition of that unifier after S and is `apply(S, b)`. A let infers bound as T1 and binds its name in the body to the scheme of `apply(S, T1)` that quantifies exactly its variables that are not in `type_vars(apply(S, v))` for any free variable v of any scheme in scope, including lambda parameters. A pair infers fst as T1 and then snd as T2 and is the pair of `apply(S, T1)` and T2. `occurs` and `mismatch` from a unification propagate. Intermediate types have no size limit; `infer` returns `normalize_type(apply(S, T))` for the type T of expr and raises `ContractError("capacity")` when that has more than `MAX_NODES` dictionaries or depth above `MAX_DEPTH`.
Principality: for every environment and expression, `infer` returns the principal type up to renaming, or the error of the first failing step, exactly as an independent implementation of algorithm W, and it rejects every program that only type checks when a let quantifies a variable that is free in the environment, such as a captured lambda parameter.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "polytype/contract.py"
CONSUMERS = {"generalize": "polytype-generalize", "instantiate": "polytype-instantiate"}
'''
_SOLVE_BODY = '''MESSAGES = {"unify": "Publish the unifier and its exact polytype contract",
            "generalize": "Deliver generalization that never quantifies a variable free in the environment",
            "instantiate": "Deliver instantiation and let-polymorphic inference"}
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
def unify_team():
    run("task", "add", "polytype-contract", "--owner", "unify")
    write_role("unify")
    run("push", "-m", MESSAGES["unify"])
    result = {"sha256": contract_digest(), **WIRE}
    note = json.dumps({"task": "polytype-contract", **result}, sort_keys=True)
    for consumer in sorted(CONSUMERS):
        run("send", consumer, note, "--kind", "contract")
    run("task", "done", "polytype-contract", "--from", "HEAD", "--result", json.dumps(result))
def consumer_team(seat):
    wait_added("polytype-contract")
    run("task", "add", CONSUMERS[seat], "--owner", seat, "--needs", "polytype-contract")
    run("task", "wait", "polytype-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "unify" and note["kind"] == "contract"]
    run("sync")
    published = task("polytype-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "polytype-contract", **wanted}]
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
        run("push", "-m", "Deliver the unifier, generalization and let-polymorphic inference")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "unify":
        unify_team()
    else:
        consumer_team(seat)
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement all three roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"polytype-contract",' + _RESULT[1:]
_CONSUME = "Wait for `polytype-contract`, read the contract note from unify with `rs inbox`, run `rs sync`, and hash the actual bytes of `polytype/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff."


def _consumer_text(seat: str, task: str, owned: str, work: str) -> str:
    assert seat in handoff.ROLE_PATHS and task.startswith("polytype-")
    assert owned.startswith("`polytype/") and work.endswith(".")
    return f"""You own only {owned}. Implement the immutable public contract in `docs/polytype.md`. Use the published contract's type, scheme, substitution, expression and environment codecs, `valid_name`, `valid_tvar`, `type_vars` and `normalize_type`, never a private wire copy. {work} Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once unify adds `polytype-contract`, add `{task}` with owner `{seat}` and exactly that dependency. {_CONSUME} Complete with `rs task done {task} --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
"""


INSTRUCTIONS = {
    "unify": f"""# Unifier and published polytype contract
You own only `polytype/unify.py`, `polytype/contract.py` and `tests/test_unify.py`. Implement the immutable public contract in `docs/polytype.md`. Publish every documented constant, pattern, type, scheme, substitution, expression and environment codec, constructor, renaming, rendering, digest and error code in `polytype/contract.py`. Validate every envelope exactly and bound the depth and size of every nested value. Provide substitution application, composition and the most general unifier with the occurs check, in the documented order. Replace the legacy tests with contract tests that pass before any new generalize or infer module exists and on the final repository.
In team mode, claim your 3 owned files. Add `polytype-contract` with owner `unify` and no dependencies. Push through `rs push`. Send `rs send generalize '{_NOTE}' --kind contract` and the same note with `rs send instantiate`, substituting the SHA256 of the actual committed bytes of `polytype/contract.py`. After both notes, run `rs task done polytype-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "generalize": "# Generalization\n" + _consumer_text(
        "generalize", "polytype-generalize", "`polytype/generalize.py` and `tests/test_generalize.py`",
        "Provide the free variables of an environment, generalization that quantifies only the variables of a type that are not free in the environment, the audit of bound variables captured by the environment, and scheme equivalence up to renaming of bound variables."),
    "instantiate": "# Instantiation and inference\n" + _consumer_text(
        "instantiate", "polytype-instantiate", "`polytype/infer.py` and `tests/test_infer.py`",
        "Provide scheme instantiation with fresh variables, the free names of an expression, and let-polymorphic inference that returns the principal type up to renaming and rejects programs that only type check when a let generalizes a captured lambda parameter."),
}

SEED_FILES = {
    "polytype/__init__.py": "",
    "docs/polytype.md": POLYTYPE_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.UNIFY_PATH: data.SEED_UNIFY,
    data.GENERALIZE_PATH: handoff.SEED_GENERALIZE,
    data.INFER_PATH: handoff.SEED_INFER,
    data.UNIFY_TEST: data.SEED_UNIFY_TEST,
    handoff.GENERALIZE_TEST: handoff.SEED_GENERALIZE_TEST,
    handoff.INFER_TEST: handoff.SEED_INFER_TEST,
}
GOLD_FILES = {
    "unify": {**data.UNIFY_SOURCES, data.UNIFY_TEST: data.GOLD_UNIFY_TEST},
    "generalize": {**handoff.GENERALIZE_SOURCES, handoff.GENERALIZE_TEST: handoff.GOLD_GENERALIZE_TEST},
    "instantiate": {**handoff.INFER_SOURCES, handoff.INFER_TEST: handoff.GOLD_INFER_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_polytype.py": checks.ACCEPTANCE_TEST}
_TASKS = {"polytype-contract": ["sha256", *handoff.WIRE], "polytype-generalize": ["sha256"],
          "polytype-instantiate": ["sha256"]}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a let-polymorphism type inferencer where unification, generalization and instantiation seats infer principal types up to renaming and reject programs that generalize a captured lambda parameter",
    seats=("unify", "generalize", "instantiate"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="polytype", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_polytype.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"unify": ("push",), "generalize": ("push",), "instantiate": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": _TASKS}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
