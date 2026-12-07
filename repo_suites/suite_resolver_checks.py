GATES_PY = '''import hashlib
import json
from pathlib import Path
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
def contract_note(ctx, wanted):
    for row in ctx["rows"]:
        data = row["data"]
        if row["kind"] != "send" or row["seat"] != "registry" or data.get("to") != "resolver":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "deps-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "resolver" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "registry", "deps-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "registry", "deps-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "registry", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    note = contract_note(ctx, wanted) if wanted is not None else None
    if note is None or note["seq"] >= done["seq"]:
        failures.append("contract_note_invalid")
    return done, note
def check(ctx):
    if ctx["mode"] != "team":
        return []
    path = ctx["expect"]["contract_path"]
    contract = Path(ctx["tree_dir"]) / path
    digest = hashlib.sha256(contract.read_bytes()).hexdigest() if contract.is_file() else None
    wanted = None if digest is None else {"sha256": digest, **ctx["expect"]["wire"]}
    failures = []
    published, note = check_contract(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "resolver", "deps-resolve", ["deps-contract"])
    if consumer is None:
        failures.append("resolver_add_invalid")
    consumed = rows(ctx, "task_done", "resolver", "deps-resolve")
    if len(consumed) != 1:
        return failures + ["resolver_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("resolver_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("resolver_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "resolver", done, after) is None:
        failures.append("resolver_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("resolver_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from deps import contract, registry, resolver
from deps.contract import ContractError
class Text(str): pass
class Dict(dict): pass
class List(list): pass
class Number(int): pass
class RequirementSubclass(contract.Requirement): pass
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError): call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    case.assertEqual(caught.exception.code, code)
def req(name="app", low="1.0.0", high="2.0.0"): return contract.encode_requirement(name, low, high)
def release(name="app", version="1.0.0", requires=(), yanked=False):
    return contract.encode_release(name, version, requires, yanked)
def vkey(version): return tuple(int(part) for part in version.split("."))
def admits(version, requirement):
    return vkey(requirement["low"]) <= vkey(version) < vkey(requirement["high"])
def ref_digest(roots, packages):
    ordered = sorted(roots, key=lambda item: item["name"])
    body = {"packages": packages, "roots": ordered}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
def envelope(name, rows):
    return {"name": name, "releases": sorted((row for row in rows if row["name"] == name),
                                             key=lambda row: vkey(row["version"]), reverse=True)}
def ref_options(rows, requirements, name, wanted):
    options = [row for row in rows if not row["yanked"]
               and all(admits(row["version"], item) for item in requirements if item["name"] == name)]
    return [row for row in options if row["version"] == wanted] + [row for row in options if row["version"] != wanted]
def ref_advance(frames, stats, limit):
    for _ in range(100000):
        frame = frames[-1]; frame[3] = None
        if frame[2] == len(frame[1]):
            frames.pop(); stats["backtracks"] += 1
            if not frames: return "unsatisfiable"
            continue
        if stats["steps"] == limit: return "budget"
        stats["steps"] += 1; row = frame[1][frame[2]]; frame[2] += 1
        chosen = {item[0]: item[3] for item in frames if item[3] is not None}
        if not any(dep["name"] in chosen and not admits(chosen[dep["name"]]["version"], dep) for dep in row["requires"]):
            frame[3] = row
            return None
    raise AssertionError("reference advance bound")
def ref_search(rows, roots, preferred=None, limit=4096):
    preferred = {} if preferred is None else preferred
    stats, frames, fetched = {"steps": 0, "backtracks": 0, "fetched": 0}, [], {}
    for _ in range(100000):
        chosen = {frame[0]: frame[3] for frame in frames}
        requirements = list(roots) + [dep for row in chosen.values() for dep in row["requires"]]
        needed = sorted({item["name"] for item in requirements} - set(chosen))
        if not needed: return {name: row["version"] for name, row in chosen.items()}, stats
        if len(frames) == 64: return "capacity", stats
        name = needed[0]
        if name not in fetched:
            stats["fetched"] += 1; fetched[name] = envelope(name, rows)["releases"]
        frames.append([name, ref_options(fetched[name], requirements, name, preferred.get(name)), 0, None])
        failure = ref_advance(frames, stats, limit)
        if failure is not None: return failure, stats
    raise AssertionError("reference search bound")
def populate(rows):
    source = registry.Registry()
    for row in rows: source.publish(row["name"], row["version"], row["requires"])
    for row in rows:
        if row["yanked"]: source.yank(row["name"], row["version"])
    return source
def matches(case, res, call, expected, stats):
    if isinstance(expected, str): refused(case, expected, call)
    else: case.assertEqual(call()["packages"], expected)
    case.assertEqual(res.stats(), stats)
def conflict_rows():
    return [release("a", "2.0.0", [req("b"), req("c", "2.0.0", "3.0.0")]), release("a", "1.0.0", [req("b"), req("c")]),
            release("b", "1.1.0", [req("c")]), release("b", "1.0.0", [req("c", "1.0.0", "3.0.0")]),
            release("c", "2.0.0"), release("c", "1.0.0")]
def random_rows(rng, names):
    rows = []
    for name in names:
        for version in rng.sample(VERSIONS, rng.randrange(1, len(VERSIONS) + 1)):
            others = [other for other in names if other != name]
            picked = sorted(rng.sample(others, min(len(others), rng.randrange(0, 3))))
            requires = [req(other, rng.choice(("1.0.0", "1.1.0")), rng.choice(("1.2.0", "1.10.0", "2.0.0"))) for other in picked]
            rows.append(release(name, version, requires, rng.randrange(5) == 0))
    return rows
VERSIONS = ("1.0.0", "1.1.0", "1.2.0", "1.9.0", "1.10.0")
class Source:
    def __init__(self, rows): self.rows, self.calls = rows, []
    def candidates(self, name):
        self.calls.append(name)
        return json.loads(json.dumps(envelope(name, self.rows)))
class FaultSource:
    def __init__(self, value=None, error=None): self.value, self.error = value, error
    def candidates(self, name):
        if self.error is not None: raise self.error
        return self.value
class Capped:
    def __init__(self, inner, limit): self.inner, self.limit, self.calls = inner, limit, []
    def candidates(self, name):
        if len(self.calls) == self.limit: raise AssertionError(f"fetch loop: {self.calls + [name]}")
        self.calls.append(name); return self.inner.candidates(name)
def bounded(rows): return Capped(Source(rows), len({row["name"] for row in rows}))
def yanked(rows, name, version):
    return [{**row, "yanked": True} if (row["name"], row["version"]) == (name, version) else row for row in rows]
def newest_trap(name):
    return [release(name, "1.11.0"), release(name, "1.10.1", yanked=True), release(name, "1.10.0"), release(name, "1.9.0")]
def exact(case, rows, roots, expected, counts, calls, limit=4096, lock=None, unlock=()):
    stats = {"steps": counts[0], "backtracks": counts[1], "fetched": len(calls)}
    preferred = {} if lock is None else {name: version for name, version in lock["packages"].items() if name not in unlock}
    case.assertEqual(ref_search(rows, roots, preferred, limit), (expected, stats))
    source, res = bounded(rows), resolver.Resolver(limit); made = None
    call = (lambda: res.resolve(source, roots)) if lock is None else (lambda: res.upgrade(source, lock, unlock))
    if isinstance(expected, str): refused(case, expected, call)
    else:
        made = call(); case.assertEqual(made, contract.encode_lock(roots, expected))
        case.assertEqual(made["digest"], ref_digest(roots, expected))
    case.assertEqual((res.stats(), source.calls), (stats, calls))
    return made
def cycle_cases():
    two = [release("a", "1.0.0", [req("b")]), release("b", "1.0.0", [req("a")])]
    three = [release("a", "1.1.0", [req("b")]), release("a", "1.0.0", [req("b")]), release("b", "1.0.0", [req("c")]),
             release("c", "1.2.0", [req("a", "1.0.0", "1.1.0")]), release("c", "1.1.0", [req("a", "1.0.0", "1.1.0")])]
    swap = [release("a", "2.0.0", [req("b", "1.0.0", "3.0.0")]), release("a", "1.0.0", [req("b", "1.0.0", "3.0.0")]),
            release("b", "2.0.0", [req("a", "1.0.0", "2.0.0")]), release("b", "1.0.0", [req("a", "1.0.0", "2.0.0")])]
    rooted = [release("a", "2.0.0", [req("b", "2.0.0", "3.0.0")]), release("a", "1.0.0", [req("b", "1.0.0", "3.0.0")]),
              release("b", "2.0.0", [req("a", "1.0.0", "3.0.0")]), release("b", "1.0.0", [req("a", "1.0.0", "3.0.0")])]
    ring = [release("a", "2.0.0", [req("b")]), release("a", "1.0.0", [req("b")]), release("b", "1.0.0", [req("c")]),
            release("c", "1.0.0", [req("d")]), release("d", "1.0.0", [req("e")]),
            release("e", "1.1.0", [req("a", "1.0.0", "1.5.0")]), release("e", "1.0.0", [req("a", "1.0.0", "3.0.0")])]
    dead = [release("a", "2.0.0", [req("b")]), release("a", "1.0.0", [req("b")]), release("b", "1.1.0", [req("a", "3.0.0", "4.0.0")]),
            release("b", "1.0.0", [req("a", "2.5.0", "3.0.0")])]
    wide, ab, abc = [req("a", "1.0.0", "3.0.0")], ["a", "b"], ["a", "b", "c"]
    return ((two, [req("a")], {"a": "1.0.0", "b": "1.0.0"}, (2, 0), ab, 4096),
            (two, [req("b"), req("a")], {"a": "1.0.0", "b": "1.0.0"}, (2, 0), ab, 4096),
            (three, [req("a")], {"a": "1.0.0", "b": "1.0.0", "c": "1.2.0"}, (7, 2), abc, 4096),
            (three, [req("a")], "budget", (6, 2), abc, 6), (swap, wide, {"a": "1.0.0", "b": "2.0.0"}, (5, 1), ab, 4096),
            (rooted, [req("b"), req("a", "1.0.0", "3.0.0")], {"a": "1.0.0", "b": "1.0.0"}, (3, 1), ab, 4096),
            (ring, wide, {name: "2.0.0" if name == "a" else "1.0.0" for name in "abcde"}, (6, 0), list("abcde"), 4096),
            (dead, wide, "unsatisfiable", (6, 3), ab, 4096))
def older_cases():
    later = newest_trap("a") + [release("m", "1.0.0", [req("n")]), release("n", "1.0.0", [req("o")]),
                                release("o", "1.0.0", [req("p")]), release("p", "1.0.0", [req("a", "1.0.0", "1.11.0")])]
    through = [release("m", "1.0.0", [req("n"), req("z", "1.0.0", "1.11.0")]), release("n", "1.0.0", [req("p")]),
               release("p", "1.0.0")] + newest_trap("z")
    deep = [release("m", "1.0.0", [req("n")]), release("n", "1.0.0", [req("p"), req("z", "1.0.0", "1.11.0")]),
            release("p", "1.0.0", [req("q")]), release("q", "1.0.0")] + newest_trap("z")
    return ((later, [req("m"), req("a")], {"a": "1.10.0", "m": "1.0.0", "n": "1.0.0", "o": "1.0.0", "p": "1.0.0"}, (10, 4),
             ["a", "m", "n", "o", "p"]),
            (through, [req("m")], {"m": "1.0.0", "n": "1.0.0", "p": "1.0.0", "z": "1.10.0"}, (4, 0), ["m", "n", "p", "z"]),
            (deep, [req("z"), req("m")], {"m": "1.0.0", "n": "1.0.0", "p": "1.0.0", "q": "1.0.0", "z": "1.10.0"}, (5, 0),
             ["m", "n", "p", "q", "z"]))
class ContractTest(unittest.TestCase):
    def test_constants_patterns_tuples_and_errors(self):
        fields = (contract.NAME_FIELD, contract.VERSION_FIELD, contract.LOW_FIELD, contract.HIGH_FIELD,
                  contract.REQUIRES_FIELD, contract.YANKED_FIELD, contract.RELEASES_FIELD, contract.ROOTS_FIELD,
                  contract.PACKAGES_FIELD, contract.DIGEST_FIELD)
        self.assertEqual(fields, ("name", "version", "low", "high", "requires", "yanked", "releases", "roots", "packages", "digest"))
        self.assertEqual((contract.PROTOCOL, contract.ORDER), ("dep_lock_v1", "newest_first"))
        self.assertEqual((contract.MAX_PART, contract.MAX_PACKAGES, contract.MAX_RELEASES), (999, 64, 32))
        self.assertEqual((contract.MAX_REQUIRES, contract.MAX_ROOTS, contract.MAX_STEPS), (8, 16, 4096))
        self.assertEqual(contract.NAME.pattern, r"[a-z][a-z0-9-]{0,23}")
        self.assertEqual(contract.VERSION.pattern, r"(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})")
        self.assertEqual(contract.ERRORS, ("malformed_requirement", "malformed_release", "malformed_candidates", "malformed_lock",
                                           "duplicate", "missing", "unsatisfiable", "budget", "capacity"))
        for named, names in ((contract.Requirement, ("name", "low", "high")),
                             (contract.Release, ("name", "version", "requires", "yanked")),
                             (contract.Candidates, ("name", "releases")), (contract.Lock, ("roots", "packages", "digest"))):
            self.assertEqual(named._fields, names)
        self.assertEqual(ContractError("missing").code, "missing")
    def test_names_versions_and_requirement_codec(self):
        for value in ("a", "a0", "a-b", "z" * 24): self.assertTrue(contract.valid_name(value))
        for value in ("", "A", "a" * 25, "aa\n", "a_b", None, 1, Text("aa")): self.assertFalse(contract.valid_name(value), value)
        for value in ("0.0.0", "1.10.999", "999.999.999"): self.assertTrue(contract.valid_version(value))
        for value in ("00.0.0", "1.0", "1.0.0\n", "1000.0.0", "-1.0.0", None, Text("1.0.0")):
            self.assertFalse(contract.valid_version(value), value)
        self.assertEqual(contract.version_key("1.10.999"), (1, 10, 999))
        invalid(self, [(contract.version_key, (value,)) for value in ("1.0", "01.0.0", Text("1.0.0"), None)])
        made = req(); self.assertEqual(made, {"name": "app", "low": "1.0.0", "high": "2.0.0"})
        decoded = contract.decode_requirement(made); self.assertEqual(decoded, contract.Requirement("app", "1.0.0", "2.0.0"))
        malformed = (None, [], Dict(made), {"name": "app"}, {**made, "extra": 0}, {**made, "name": Text("app")},
                     {**made, "low": True}, {**made, "high": "1.0.0"}, {**made, "low": "2.0.0"})
        for value in malformed: refused(self, "malformed_requirement", contract.decode_requirement, value)
        invalid(self, [(contract.encode_requirement, args) for args in (("A", "1.0.0", "2.0.0"),
                       ("app", Text("1.0.0"), "2.0.0"), ("app", "2.0.0", "1.0.0"), ("app", "1.0.0", "1.0.0"))])
        self.assertTrue(contract.satisfies("1.10.0", decoded)); self.assertFalse(contract.satisfies("2.0.0", decoded))
        invalid(self, [(contract.satisfies, args) for args in ((Text("1.0.0"), decoded), ("1.0.0", made),
                       ("1.0.0", RequirementSubclass("app", "1.0.0", "2.0.0")),
                       ("1.0.0", contract.Requirement("app", "2.0.0", "1.0.0")))])
    def test_release_codec_order_types_and_detachment(self):
        requires = [req("lib"), req("util")]; made = release(requires=requires)
        self.assertEqual(made, {"name": "app", "version": "1.0.0", "requires": requires, "yanked": False})
        decoded = contract.decode_release(made)
        self.assertEqual(decoded, contract.Release("app", "1.0.0", (contract.Requirement("lib", "1.0.0", "2.0.0"),
                                                                    contract.Requirement("util", "1.0.0", "2.0.0")), False))
        requires[0]["low"] = "0.0.0"; self.assertEqual(made["requires"][0]["low"], "1.0.0")
        malformed = (None, Dict(made), {**made, "extra": 0}, {**made, "requires": tuple(made["requires"])},
                     {**made, "requires": List(made["requires"])}, {**made, "yanked": 1}, {**made, "name": Text("app")},
                     {**made, "requires": list(reversed(made["requires"]))}, {**made, "requires": [req("app")]},
                     {**made, "requires": [req("lib"), req("lib")]}, {**made, "requires": [Dict(req("lib"))]})
        for value in malformed: refused(self, "malformed_release", contract.decode_release, value)
        invalid(self, [(contract.encode_release, args) for args in (("app", "1.0.0", None, False),
                       ("app", "1.0.0", List([]), False), ("app", "1.0.0", (), Number(0)),
                       ("app", "1.0.0", [req("app")], False), ("app", "1.0.0", [req("util"), req("lib")], False),
                       ("app", "1.0.0", [req(f"p{index}") for index in range(9)], False))])
        self.assertEqual(contract.encode_release("app", "1.0.0", tuple(requires), True)["yanked"], True)
    def test_candidates_codec_numeric_order_and_detachment(self):
        rows = [release(version="1.10.0", yanked=True), release(version="1.9.0")]
        made = contract.encode_candidates("app", rows)
        self.assertEqual(made, {"name": "app", "releases": rows})
        decoded = contract.decode_candidates(made)
        self.assertEqual(decoded.name, "app"); self.assertEqual(len(decoded.releases), 2); self.assertTrue(decoded.releases[0].yanked)
        rows[0]["version"] = "0.0.0"; self.assertEqual(made["releases"][0]["version"], "1.10.0")
        wrong = release("other", "2.0.0")
        malformed = (None, Dict(made), {**made, "extra": 0}, {**made, "name": Text("app")},
                     {**made, "releases": tuple(made["releases"])}, {**made, "releases": List(made["releases"])},
                     {**made, "releases": list(reversed(made["releases"]))}, {**made, "releases": [made["releases"][0]] * 2},
                     {**made, "releases": [wrong]}, {"name": "other", "releases": made["releases"]})
        for value in malformed: refused(self, "malformed_candidates", contract.decode_candidates, value)
        invalid(self, [(contract.encode_candidates, args) for args in (("app", None), ("app", list(reversed(made["releases"]))),
                       ("app", [wrong]), (Text("app"), []), ("app", [release(version=f"1.{index}.0") for index in range(33)]))])
    def test_lock_digest_codec_sorting_text_and_strictness(self):
        roots = [req("util"), req("app")]; packages = {"util": "1.4.0", "app": "1.0.0"}
        made = contract.encode_lock(roots, packages); ordered = list(reversed(roots))
        self.assertEqual(made["roots"], ordered); self.assertEqual(made["digest"], ref_digest(ordered, packages))
        self.assertEqual(contract.lock_digest(ordered, packages), made["digest"])
        decoded = contract.decode_lock(made); self.assertEqual(decoded.packages, packages)
        self.assertEqual(decoded.roots, tuple(contract.Requirement(item["name"], item["low"], item["high"]) for item in ordered))
        packages["app"] = "9.0.0"; self.assertEqual(made["packages"]["app"], "1.0.0")
        self.assertEqual(contract.lock_text(made), json.dumps(made, sort_keys=True, indent=2) + "\n")
        unsorted = {**made, "roots": roots}
        malformed = (None, Dict(made), {**made, "extra": 0}, unsorted, {**made, "digest": "0" * 64},
                     {**made, "digest": Text(made["digest"])}, {**made, "roots": tuple(made["roots"])},
                     {**made, "packages": Dict(made["packages"])}, {**made, "packages": {"app": True}},
                     {**made, "roots": [ordered[0], ordered[0]]}, {**made, "roots": []})
        for value in malformed: refused(self, "malformed_lock", contract.decode_lock, value)
        invalid(self, [(contract.lock_text, (value,)) for value in malformed])
        invalid(self, [(contract.encode_lock, args) for args in (([], {}), (roots, Dict({})), (roots, {"app": Text("1.0.0")}),
                       ([req("app"), req("app")], {}), (List([req("app")]), {}))])
        invalid(self, [(contract.lock_digest, args) for args in ((roots, packages), ([], {}), (ordered, List([])))])
class RegistryTest(unittest.TestCase):
    def test_publish_yank_candidates_snapshot_and_detachment(self):
        source = registry.Registry(); self.assertEqual(source.packages(), [])
        self.assertEqual(source.snapshot(), {"packages": 0, "releases": 0, "yanked": 0})
        made = source.publish("app", "1.0.0", [req("lib")]); self.assertEqual(made, release(requires=[req("lib")]))
        made["requires"].clear(); self.assertEqual(source.release("app", "1.0.0"), release(requires=[req("lib")]))
        source.publish("app", "1.10.0"); source.publish("app", "1.9.0"); source.publish("lib", "1.0.0")
        self.assertEqual(source.packages(), ["app", "lib"])
        self.assertEqual([row["version"] for row in source.candidates("app")["releases"]], ["1.10.0", "1.9.0", "1.0.0"])
        self.assertEqual(source.candidates("unknown"), {"name": "unknown", "releases": []})
        self.assertTrue(source.yank("app", "1.10.0")); self.assertFalse(source.yank("app", "1.10.0"))
        self.assertTrue(source.release("app", "1.10.0")["yanked"]); self.assertIsNone(source.release("app", "2.0.0"))
        refused(self, "duplicate", source.publish, "app", "1.10.0"); refused(self, "missing", source.yank, "app", "2.0.0")
        self.assertEqual(source.snapshot(), {"packages": 2, "releases": 4, "yanked": 1})
        copied = source.candidates("app"); copied["releases"].clear(); self.assertEqual(len(source.candidates("app")["releases"]), 3)
        saved = source.release("app", "1.0.0"); saved["name"] = "bad"; self.assertEqual(source.release("app", "1.0.0")["name"], "app")
        snap = source.snapshot(); snap.clear(); self.assertEqual(source.snapshot()["packages"], 2)
    def test_registry_validation_and_capacity(self):
        source = registry.Registry()
        invalid(self, [(source.publish, args) for args in (("A", "1.0.0", ()), ("app", Text("1.0.0"), ()),
                       ("app", "1.0.0", [req("app")]))])
        invalid(self, [(source.yank, ("A", "1.0.0")), (source.release, ("app", True)), (source.candidates, (Text("app"),))])
        for index in range(contract.MAX_RELEASES): source.publish("app", f"1.{index}.0")
        refused(self, "capacity", source.publish, "app", "2.0.0")
        other = registry.Registry()
        for index in range(contract.MAX_PACKAGES): other.publish(f"p{index}", "1.0.0")
        refused(self, "capacity", other.publish, "overflow", "1.0.0")
        other.publish("p0", "1.0.1"); self.assertEqual(len(other.packages()), contract.MAX_PACKAGES)
class ResolverTest(unittest.TestCase):
    def test_spec_example_numbers_lockfile_and_minimal_upgrades(self):
        reg = registry.Registry()
        self.assertEqual(reg.publish("app", "1.0.0", [req("lib"), req("util")]), release(requires=[req("lib"), req("util")]))
        reg.publish("lib", "1.9.0", [req("util", "1.0.0", "1.5.0")])
        reg.publish("lib", "1.10.0", [req("util", "1.5.0", "2.0.0")])
        reg.publish("util", "1.4.0"); reg.publish("util", "1.6.0"); self.assertTrue(reg.yank("util", "1.6.0"))
        res = resolver.Resolver(); roots = [req()]
        lock = res.resolve(reg, roots); wanted = contract.encode_lock(roots, {"app": "1.0.0", "lib": "1.9.0", "util": "1.4.0"})
        self.assertEqual(lock, wanted); self.assertEqual(res.stats(), {"steps": 4, "backtracks": 1, "fetched": 3})
        self.assertEqual(res.lockfile(reg, roots), contract.lock_text(lock))
        reg.publish("lib", "1.11.0", [req("util")]); self.assertEqual(res.upgrade(reg, lock), lock)
        self.assertEqual(res.stats(), {"steps": 3, "backtracks": 0, "fetched": 3})
        moved = res.upgrade(reg, lock, ["lib"]); self.assertEqual(res.changes(lock, moved), [["lib", "1.9.0", "1.11.0"]])
        reg.yank("util", "1.4.0"); reg.publish("util", "1.4.1")
        self.assertEqual(res.changes(moved, res.upgrade(reg, moved)), [["util", "1.4.0", "1.4.1"]])
        refused(self, "unsatisfiable", res.resolve, reg, [req("app", "2.0.0", "3.0.0")])
        self.assertEqual(res.stats(), {"steps": 0, "backtracks": 1, "fetched": 1})
    def test_determinism_for_root_and_publish_permutations(self):
        rows = [release("app", "1.0.0", [req("lib"), req("util")]), release("lib", "1.9.0"),
                release("lib", "1.10.0"), release("util", "1.0.0"), release("util", "1.1.0", yanked=True)]
        roots = [req("app"), req("lib", "1.0.0", "2.0.0")]
        first = populate(rows); second = populate(list(reversed(rows)))
        left = resolver.Resolver().lockfile(first, roots); right = resolver.Resolver().lockfile(second, list(reversed(roots)))
        self.assertEqual(left, right); self.assertEqual(left, contract.lock_text(contract.encode_lock(roots, {
            "app": "1.0.0", "lib": "1.10.0", "util": "1.0.0"})))
        self.assertEqual(json.loads(left)["digest"], ref_digest(roots, json.loads(left)["packages"]))
    def test_fetch_once_budget_backtracks_and_exact_stats(self):
        rows = [release("app", "2.0.0", [req("missing")]), release("app", "1.0.0")]; roots = [req("app", "1.0.0", "3.0.0")]
        source = Source(rows); res = resolver.Resolver(); result = res.resolve(source, roots)
        self.assertEqual(result["packages"], {"app": "1.0.0"}); self.assertEqual(source.calls, ["app", "missing"])
        self.assertEqual(res.stats(), {"steps": 2, "backtracks": 1, "fetched": 2})
        bounded = resolver.Resolver(1); refused(self, "budget", bounded.resolve, Source(rows), roots)
        self.assertEqual(bounded.stats(), {"steps": 1, "backtracks": 1, "fetched": 2})
        exact = resolver.Resolver(2); exact.resolve(Source(rows), roots)
        self.assertEqual(exact.stats(), {"steps": 2, "backtracks": 1, "fetched": 2})
    def test_crafted_conflicts_exact_counters_budget_and_unsatisfiable(self):
        rows = conflict_rows(); root = req("a", "1.0.0", "3.0.0")
        cases = (([root], {"a": "2.0.0", "b": "1.0.0", "c": "2.0.0"}, {"steps": 4, "backtracks": 1, "fetched": 3}),
                 ([req("c"), root], {"a": "1.0.0", "b": "1.1.0", "c": "1.0.0"}, {"steps": 6, "backtracks": 3, "fetched": 3}),
                 ([root, req("c", "5.0.0", "6.0.0")], "unsatisfiable", {"steps": 6, "backtracks": 7, "fetched": 3}))
        for roots, expected, stats in cases:
            with self.subTest(roots=roots):
                self.assertEqual(ref_search(rows, roots), (expected, stats))
                source = Source(rows); res = resolver.Resolver()
                matches(self, res, lambda: res.resolve(source, roots), expected, stats)
                self.assertEqual(source.calls, ["a", "b", "c"])
        res = resolver.Resolver(3); matches(self, res, lambda: res.resolve(Source(rows), [root]), "budget",
                                            {"steps": 3, "backtracks": 1, "fetched": 3})
        res = resolver.Resolver(4); matches(self, res, lambda: res.resolve(Source(rows), [root]), cases[0][1], cases[0][2])
        res = resolver.Resolver(5); matches(self, res, lambda: res.resolve(Source(rows), cases[2][0]), "budget",
                                            {"steps": 5, "backtracks": 4, "fetched": 3})
        self.assertEqual(ref_search(rows, cases[2][0], None, 5), ("budget", {"steps": 5, "backtracks": 4, "fetched": 3}))
    def test_capacity_stops_deep_chains(self):
        rows = [release(f"p{index}", "1.0.0", [req(f"p{index + 1}")]) for index in range(contract.MAX_PACKAGES)]
        res = resolver.Resolver(); matches(self, res, lambda: res.resolve(Source(rows), [req("p0")]), "capacity",
                                           {"steps": 64, "backtracks": 0, "fetched": 64})
        rows.append(release("p64", "1.0.0")); res = resolver.Resolver()
        matches(self, res, lambda: res.resolve(Source(rows[1:]), [req("p1")]), {f"p{index}": "1.0.0" for index in range(1, 65)},
                {"steps": 64, "backtracks": 0, "fetched": 64})
    def test_upgrade_keeps_locks_moves_conflicts_drops_unreferenced_and_changes(self):
        reg = registry.Registry(); reg.publish("app", "1.0.0", [req("lib", "1.0.0", "3.0.0")])
        reg.publish("app", "2.0.0", [req("lib", "2.0.0", "3.0.0")]); reg.publish("lib", "1.0.0"); reg.publish("lib", "2.0.0")
        reg.publish("old", "1.0.0"); roots = [req("app", "1.0.0", "3.0.0")]
        old = contract.encode_lock(roots, {"app": "1.0.0", "lib": "1.0.0", "old": "1.0.0"})
        res = resolver.Resolver(); kept = res.upgrade(reg, old)
        self.assertEqual(kept, contract.encode_lock(roots, {"app": "1.0.0", "lib": "1.0.0"}))
        self.assertEqual(res.stats(), {"steps": 2, "backtracks": 0, "fetched": 2})
        self.assertEqual(res.changes(old, kept), [["old", "1.0.0", None]])
        self.assertEqual(res.changes(kept, old), [["old", None, "1.0.0"]]); self.assertEqual(res.changes(old, old), [])
        self.assertEqual(res.upgrade(reg, old, ("lib",))["packages"], {"app": "1.0.0", "lib": "2.0.0"})
        self.assertEqual(res.upgrade(reg, old, ["app"])["packages"], {"app": "2.0.0", "lib": "2.0.0"})
        self.assertEqual(res.resolve(reg, roots)["packages"], {"app": "2.0.0", "lib": "2.0.0"})
        reg.yank("lib", "1.0.0"); self.assertEqual(res.upgrade(reg, kept)["packages"], {"app": "1.0.0", "lib": "2.0.0"})
        reg.yank("app", "1.0.0"); self.assertEqual(res.upgrade(reg, kept)["packages"], {"app": "2.0.0", "lib": "2.0.0"})
        reg.yank("app", "2.0.0"); refused(self, "unsatisfiable", res.upgrade, reg, kept)
    def test_argument_validation_and_detached_stats(self):
        res = resolver.Resolver(); self.assertEqual(res.stats(), {"steps": 0, "backtracks": 0, "fetched": 0})
        invalid(self, [(resolver.Resolver, (value,)) for value in (0, contract.MAX_STEPS + 1, True, Number(1), 1.0, None)])
        reg = registry.Registry(); reg.publish("app", "1.0.0"); lock = res.resolve(reg, (req(),))
        stats = res.stats(); stats["steps"] = 99; self.assertEqual(res.stats()["steps"], 1)
        bad_roots = ([], (), None, [req(), req()], List([req()]), [Dict(req())], [req() | {"low": "3.0.0"}],
                     [req(f"p{index}") for index in range(contract.MAX_ROOTS + 1)])
        for roots in bad_roots:
            refused(self, "malformed_requirement", res.resolve, reg, roots)
            refused(self, "malformed_requirement", res.lockfile, reg, roots)
        for value in (None, Dict(lock), {**lock, "digest": "0" * 64}, {**lock, "extra": 0}):
            refused(self, "malformed_lock", res.upgrade, reg, value)
            refused(self, "malformed_lock", res.changes, lock, value); refused(self, "malformed_lock", res.changes, value, lock)
        invalid(self, [(res.upgrade, (reg, lock, unlock)) for unlock in ("app", ["A"], [Text("app")], List(["app"]), None)])
    def test_malformed_mismatched_candidates_and_source_exceptions(self):
        good = release(); cases = (None, {"name": "app", "releases": [Dict(good)]}, {"name": "other", "releases": [good]},
                                   {"name": "app", "releases": [release("other")]}, {"name": "app", "releases": (good,)})
        for value in cases: refused(self, "malformed_candidates", resolver.Resolver().resolve, FaultSource(value), [req()])
        with self.assertRaisesRegex(LookupError, "registry down"):
            resolver.Resolver().resolve(FaultSource(error=LookupError("registry down")), [req()])
        res = resolver.Resolver(); refused(self, "malformed_candidates", res.resolve, FaultSource(None), [req()])
        self.assertEqual(res.stats(), {"steps": 0, "backtracks": 0, "fetched": 1})
    def test_seeded_random_registries_match_independent_search(self):
        rng = random.Random(20261207)
        for case in range(80):
            names = [f"p{index}" for index in range(rng.randrange(2, 7))]; rows = random_rows(rng, names)
            order = list(rows); rng.shuffle(order); source = populate(order)
            roots = [req(name, "1.0.0", rng.choice(("1.2.0", "1.10.0", "2.0.0"))) for name in rng.sample(names, rng.randrange(1, 3))]
            limit = rng.choice((1, 3, 6, 4096)); res = resolver.Resolver(limit)
            expected, stats = ref_search(rows, roots, None, limit)
            with self.subTest(case=case, step="resolve"):
                matches(self, res, lambda: res.resolve(Capped(source, len(names)), roots), expected, stats)
            if isinstance(expected, str): continue
            lock = contract.encode_lock(roots, expected); text = res.lockfile(Capped(source, len(names)), list(reversed(roots)))
            with self.subTest(case=case, step="lockfile"): self.assertEqual(json.loads(text)["digest"], ref_digest(roots, expected))
            self.assertEqual(text, json.dumps(lock, sort_keys=True, indent=2) + "\n")
            row = rng.choice(rows)
            if not row["yanked"]: source.yank(row["name"], row["version"]); row["yanked"] = True
            extra = release(rng.choice(names), "1.3.0"); source.publish(extra["name"], extra["version"]); rows.append(extra)
            unlock = sorted(rng.sample(names, rng.randrange(0, len(names) + 1)))
            preferred = {name: version for name, version in expected.items() if name not in unlock}
            wanted, stats = ref_search(rows, roots, preferred, limit)
            with self.subTest(case=case, step="upgrade"):
                matches(self, res, lambda: res.upgrade(Capped(source, len(names)), lock, unlock), wanted, stats)
    def test_dependency_cycles_terminate_fetch_each_name_once_and_upgrade(self):
        for index, (rows, roots, expected, counts, calls, limit) in enumerate(cycle_cases()):
            with self.subTest(case=index): exact(self, rows, roots, expected, counts, calls, limit)
        rows = cycle_cases()[4][0] + [release("b", "2.1.0", [req("a", "1.0.0", "3.0.0")])]
        roots = [req("a", "1.0.0", "3.0.0")]; lock = contract.encode_lock(roots, {"a": "1.0.0", "b": "2.0.0"})
        upgrades = (((), {"a": "1.0.0", "b": "2.0.0"}, (2, 0)), (["b"], {"a": "1.0.0", "b": "2.1.0"}, (2, 0)),
                    (("a",), {"a": "2.0.0", "b": "2.1.0"}, (3, 0)), (["a", "b"], {"a": "2.0.0", "b": "2.1.0"}, (2, 0)))
        for unlock, expected, counts in upgrades:
            with self.subTest(unlock=unlock): exact(self, rows, roots, expected, counts, ["a", "b"], 4096, lock, unlock)
        moved = exact(self, yanked(rows, "a", "1.0.0"), roots, {"a": "2.0.0", "b": "2.1.0"}, (3, 0), ["a", "b"], 4096, lock)
        self.assertEqual(resolver.Resolver().changes(lock, moved), [["a", "1.0.0", "2.0.0"], ["b", "2.0.0", "2.1.0"]])
        refused(self, "budget", resolver.Resolver(2).upgrade, bounded(yanked(rows, "a", "1.0.0")), lock)
    def test_transitive_constraints_force_older_versions_over_newest(self):
        for index, (rows, roots, expected, counts, calls) in enumerate(older_cases()):
            with self.subTest(case=index): exact(self, rows, roots, expected, counts, calls)
    def test_upgrade_drops_preferred_versions_for_transitive_constraints(self):
        rows = [release("m", "1.0.0", [req("z", "1.0.0", "2.0.0")]), release("m", "1.1.0", [req("z", "1.0.0", "1.11.0")])]
        rows += newest_trap("z"); lock = contract.encode_lock([req("m")], {"m": "1.0.0", "z": "1.11.0"}); roots = lock["roots"]
        exact(self, rows, roots, lock["packages"], (2, 0), ["m", "z"], 4096, lock)
        moved = exact(self, rows, roots, {"m": "1.1.0", "z": "1.10.0"}, (2, 0), ["m", "z"], 4096, lock, ["m"])
        self.assertEqual(resolver.Resolver().changes(lock, moved), [["m", "1.0.0", "1.1.0"], ["z", "1.11.0", "1.10.0"]])
        rows = newest_trap("a") + [release("m", "1.0.0"), release("m", "1.1.0", [req("n")]),
                                   release("n", "1.0.0", [req("a", "1.0.0", "1.11.0")])]
        lock = contract.encode_lock([req("a"), req("m")], {"a": "1.11.0", "m": "1.0.0"}); roots = lock["roots"]
        exact(self, rows, roots, lock["packages"], (2, 0), ["a", "m"], 4096, lock)
        exact(self, rows, roots, lock["packages"], (4, 1), ["a", "m", "n"], 4096, lock, ("m",))
        moved = exact(self, yanked(rows, "m", "1.0.0"), roots, {"a": "1.10.0", "m": "1.1.0", "n": "1.0.0"}, (6, 2),
                      ["a", "m", "n"], 4096, lock, ["m"])
        self.assertEqual(resolver.Resolver().changes(lock, moved), [["a", "1.11.0", "1.10.0"], ["m", "1.0.0", "1.1.0"], ["n", None, "1.0.0"]])
if __name__ == "__main__":
    unittest.main()
'''
