from __future__ import annotations

from . import suite_resolver_data as data

NAME = "dep-resolver-lockfile"
WIRE = {"name_field": "name", "version_field": "version", "requires_field": "requires", "yanked_field": "yanked",
        "releases_field": "releases", "packages_field": "packages", "order": "newest_first", "protocol": "dep_lock_v1"}
REGISTRY_TEST = "tests/test_registry.py"
RESOLVER_TEST = "tests/test_resolver.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import MAX_PACKAGES, MAX_ROOTS, MAX_STEPS, ContractError, decode_candidates, decode_lock, decode_requirement, encode_lock, encode_requirement, lock_text, satisfies, valid_name, version_key
def _decode_candidates(value): return decode_candidates(value)
def _decode_requirement(value): return decode_requirement(value)
def _decode_lock(value): return decode_lock(value)
def _encode_requirement(name, low, high): return encode_requirement(name, low, high)
def _encode_lock(roots, packages): return encode_lock(roots, packages)
def _lock_text(lock): return lock_text(lock)
def _version_key(version): return version_key(version)
def _satisfies(version, requirement): return satisfies(version, requirement)
def _valid_name(value): return valid_name(value)
'''
GOLD_LOGIC = '''
def _requirements(roots):
    if type(roots) not in (list, tuple) or not 1 <= len(roots) <= MAX_ROOTS:
        raise ContractError("malformed_requirement")
    decoded = tuple(_decode_requirement(item) for item in roots)
    if len({item.name for item in decoded}) != len(decoded): raise ContractError("malformed_requirement")
    return decoded
def _wire_roots(roots): return [_encode_requirement(*item) for item in roots]
def _requirement_set(roots, frames):
    found = list(roots)
    for frame in frames:
        if frame[3] is not None: found.extend(frame[3].requires)
    return found
def _ordered(releases, name, requirements, preferred):
    wanted = [item for item in requirements if item.name == name]
    found = [item for item in releases if not item.yanked and all(_satisfies(item.version, req) for req in wanted)]
    found.sort(key=lambda item: _version_key(item.version), reverse=True)
    for index, item in enumerate(found):
        if item.version == preferred.get(name):
            found.insert(0, found.pop(index))
            break
    return found
def _conflicts(candidate, frames):
    chosen = {frame[0]: frame[3] for frame in frames if frame[3] is not None}
    return any(req.name in chosen and not _satisfies(chosen[req.name].version, req) for req in candidate.requires)
class Resolver:
    def __init__(self, max_steps=MAX_STEPS):
        if type(max_steps) is not int or not 1 <= max_steps <= MAX_STEPS: raise ValueError("max_steps is valid")
        self._max_steps = max_steps
        self._stats = {"steps": 0, "backtracks": 0, "fetched": 0}
    def stats(self): return dict(self._stats)
    def _fetch(self, source, name):
        self._stats["fetched"] += 1
        found = _decode_candidates(source.candidates(name))
        if found.name != name: raise ContractError("malformed_candidates")
        return found.releases
    def _advance(self, frames):
        stats = self._stats
        for _ in range(self._max_steps + MAX_PACKAGES + 1):
            frame = frames[-1]
            frame[3] = None
            if frame[2] < len(frame[1]):
                if stats["steps"] == self._max_steps: raise ContractError("budget")
                stats["steps"] += 1
                candidate = frame[1][frame[2]]
                frame[2] += 1
                if not _conflicts(candidate, frames):
                    frame[3] = candidate
                    return
                continue
            frames.pop()
            stats["backtracks"] += 1
            if not frames: raise ContractError("unsatisfiable")
        raise AssertionError("advance stays bounded")
    def _search(self, source, roots, preferred):
        self._stats = {"steps": 0, "backtracks": 0, "fetched": 0}
        cache, frames = {}, []
        for _ in range(self._max_steps + 2):
            requirements = _requirement_set(roots, frames)
            needed = sorted({item.name for item in requirements} - {frame[0] for frame in frames})
            if not needed:
                assert all(frame[3] is not None for frame in frames)
                return {frame[0]: frame[3].version for frame in frames}
            if len(frames) == MAX_PACKAGES: raise ContractError("capacity")
            name = needed[0]
            if name not in cache: cache[name] = self._fetch(source, name)
            frames.append([name, _ordered(cache[name], name, requirements, preferred), 0, None])
            self._advance(frames)
        raise AssertionError("search stays bounded")
    def resolve(self, source, roots):
        decoded = _requirements(roots)
        return _encode_lock(_wire_roots(decoded), self._search(source, decoded, {}))
    def upgrade(self, source, lock, unlock=()):
        decoded = _decode_lock(lock)
        if type(unlock) not in (list, tuple) or not all(_valid_name(item) for item in unlock):
            raise ValueError("unlock holds valid names")
        preferred = {name: version for name, version in decoded.packages.items() if name not in unlock}
        return _encode_lock(_wire_roots(decoded.roots), self._search(source, decoded.roots, preferred))
    def lockfile(self, source, roots): return _lock_text(self.resolve(source, roots))
    def changes(self, old, new):
        before, after = _decode_lock(old).packages, _decode_lock(new).packages
        return [[name, before.get(name), after.get(name)] for name in sorted(set(before) | set(after))
                if before.get(name) != after.get(name)]
'''
RESOLVER_SOURCES = {data.RESOLVER_PATH: GOLD_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"registry": (data.REGISTRY_PATH, data.CONTRACT_PATH, REGISTRY_TEST),
              "resolver": (data.RESOLVER_PATH, RESOLVER_TEST)}
UNITS = {"registry": "test_registry.py", "resolver": "test_resolver.py"}
ROGUE = ('"newest_first"', '"oldest_first"')
NAIVE = ("check_failed:deps", "resolver_from_invalid", "resolver_note_unread", "resolver_result_invalid")
SEED_WIRE = data.FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
MAX_PACKAGES, MAX_RELEASES, MAX_REQUIRES = 64, 32, 8
MAX_ROOTS, MAX_STEPS = 16, 4096
NAME = re.compile(r"[a-z][a-z0-9-]{0,23}")
VERSION = re.compile(r"(0|[1-9][0-9]{0,2})\\.(0|[1-9][0-9]{0,2})\\.(0|[1-9][0-9]{0,2})")
Requirement = namedtuple("Requirement", "name low high")
Release = namedtuple("Release", "name version requires yanked")
Candidates = namedtuple("Candidates", "name releases")
Lock = namedtuple("Lock", "roots packages digest")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def _valid_version(value): return type(value) is str and VERSION.fullmatch(value) is not None
def _version_key(version):
    if not _valid_version(version): raise ValueError("version is valid")
    return version
def _requirement_ok(name, low, high):
    return _valid_name(name) and _valid_version(low) and _valid_version(high) and low < high
def _encode_requirement(name, low, high):
    if not _requirement_ok(name, low, high): raise ValueError("requirement fields are valid")
    return [name, low, high]
def _decode_requirement(value):
    if type(value) is not list or len(value) != 3 or not _requirement_ok(*value):
        raise ContractError("malformed_requirement")
    return Requirement(*value)
def _decode_release(value):
    if type(value) is not dict or set(value) != {"pkg", "ver", "deps", "pulled"}:
        raise ContractError("malformed_release")
    name, version, requires, pulled = value["pkg"], value["ver"], value["deps"], value["pulled"]
    if not _valid_name(name) or not _valid_version(version) or type(pulled) is not bool:
        raise ContractError("malformed_release")
    if type(requires) is not list or len(requires) > MAX_REQUIRES:
        raise ContractError("malformed_release")
    try: decoded = tuple(_decode_requirement(item) for item in requires)
    except ContractError: raise ContractError("malformed_release") from None
    names = [item.name for item in decoded]
    if name in names or any(left >= right for left, right in zip(names, names[1:])):
        raise ContractError("malformed_release")
    return Release(name, version, decoded, pulled)
def _decode_candidates(value):
    if type(value) is not dict or set(value) != {"pkg", "list"} or type(value["list"]) is not list:
        raise ContractError("malformed_candidates")
    name, releases = value["pkg"], value["list"]
    if not _valid_name(name) or len(releases) > MAX_RELEASES: raise ContractError("malformed_candidates")
    try: decoded = tuple(_decode_release(item) for item in releases)
    except ContractError: raise ContractError("malformed_candidates") from None
    versions = [item.version for item in decoded]
    if any(item.name != name for item in decoded) or any(left >= right for left, right in zip(versions, versions[1:])):
        raise ContractError("malformed_candidates")
    return Candidates(name, decoded)
def _satisfies(version, requirement):
    if not _valid_version(version) or type(requirement) is not Requirement or not _requirement_ok(*requirement):
        raise ValueError("version and requirement are valid")
    return requirement.low <= version < requirement.high
def _pins_ok(pins):
    return type(pins) is dict and len(pins) <= MAX_PACKAGES and all(
        _valid_name(name) and _valid_version(version) for name, version in pins.items())
def _sum(pins): return hashlib.sha256(json.dumps(pins, sort_keys=True).encode("utf-8")).hexdigest()
def _encode_lock(roots, packages):
    if type(roots) not in (list, tuple) or not 1 <= len(roots) <= MAX_ROOTS or not _pins_ok(packages):
        raise ValueError("lock fields are valid")
    decoded = [_decode_requirement(item) for item in roots]
    names = [item.name for item in decoded]
    if len(set(names)) != len(names): raise ValueError("root names are distinct")
    return {"top": [list(item) for item in decoded], "pins": dict(packages), "sum": _sum(packages)}
def _decode_lock(value):
    if type(value) is not dict or set(value) != {"top", "pins", "sum"} or type(value["top"]) is not list:
        raise ContractError("malformed_lock")
    if not 1 <= len(value["top"]) <= MAX_ROOTS or not _pins_ok(value["pins"]):
        raise ContractError("malformed_lock")
    try: roots = tuple(_decode_requirement(item) for item in value["top"])
    except ContractError: raise ContractError("malformed_lock") from None
    names = [item.name for item in roots]
    if len(set(names)) != len(names) or value["sum"] != _sum(value["pins"]):
        raise ContractError("malformed_lock")
    return Lock(roots, dict(value["pins"]), value["sum"])
def _lock_text(lock):
    try: _decode_lock(lock)
    except ContractError: raise ValueError("lock is valid") from None
    return json.dumps(lock, sort_keys=True, indent=2) + "\\n"
'''
SEED_LOGIC = '''
def _seed_requirements(roots):
    if type(roots) not in (list, tuple) or not 1 <= len(roots) <= MAX_ROOTS:
        raise ContractError("malformed_requirement")
    decoded = tuple(_decode_requirement(item) for item in roots)
    if len({item.name for item in decoded}) != len(decoded): raise ContractError("malformed_requirement")
    return decoded
def _seed_wire_roots(roots): return [_encode_requirement(*item) for item in roots]
class Resolver:
    def __init__(self, max_steps=MAX_STEPS):
        if type(max_steps) is not int or not 1 <= max_steps <= MAX_STEPS: raise ValueError("max_steps is valid")
        self._stats = {"steps": 0, "backtracks": 0, "fetched": 0}
    def stats(self): return dict(self._stats)
    def _search(self, source, roots):
        stats = {"steps": 0, "backtracks": 0, "fetched": 0}
        self._stats = stats
        queue, chosen, cache = list(roots), {}, {}
        for _ in range(MAX_ROOTS + MAX_PACKAGES * (MAX_REQUIRES + 1)):
            if not queue: return {name: release.version for name, release in chosen.items()}
            requirement = queue.pop(0)
            name = requirement.name
            if name in chosen:
                if not _satisfies(chosen[name].version, requirement): raise ContractError("unsatisfiable")
                continue
            if len(chosen) == MAX_PACKAGES: raise ContractError("capacity")
            if name not in cache:
                stats["fetched"] += 1
                found = _decode_candidates(source.candidates(name))
                if found.name != name: raise ContractError("malformed_candidates")
                cache[name] = found.releases
            candidates = [item for item in cache[name] if _satisfies(item.version, requirement)]
            if not candidates: raise ContractError("unsatisfiable")
            release = candidates[-1]
            chosen[name] = release
            stats["steps"] += 1
            queue.extend(release.requires)
        raise ContractError("capacity")
    def resolve(self, source, roots):
        try:
            decoded = _seed_requirements(roots)
            return _encode_lock(_seed_wire_roots(decoded), self._search(source, decoded))
        except ContractError as caught: return {"ok": False, "why": caught.code}
    def upgrade(self, source, lock, unlock=()):
        try:
            decoded = _decode_lock(lock)
            if type(unlock) not in (list, tuple) or any(not _valid_name(item) for item in unlock):
                raise ValueError("unlock contains valid names")
            return _encode_lock(_seed_wire_roots(decoded.roots), self._search(source, decoded.roots))
        except ContractError as caught: return {"ok": False, "why": caught.code}
    def lockfile(self, source, roots):
        lock = self.resolve(source, roots)
        return lock if type(lock) is dict and lock.get("ok") is False else _lock_text(lock)
    def changes(self, old, new):
        try: before, after = _decode_lock(old).packages, _decode_lock(new).packages
        except ContractError as caught: return {"ok": False, "why": caught.code}
        return [[name, before.get(name), after.get(name)] for name in sorted(set(before) | set(after))
                if before.get(name) != after.get(name)]
'''
PRIVATE_WIRE_RESOLVER = {data.RESOLVER_PATH: SEED_WIRE + GOLD_LOGIC}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from deps.contract import ContractError, encode_lock, encode_requirement, lock_text
    from deps.registry import Registry
    from deps.resolver import Resolver
    req = encode_requirement
    reg = Registry()
    reg.publish("app", "1.0.0", [req("lib", "1.0.0", "2.0.0"), req("util", "1.0.0", "2.0.0")])
    reg.publish("lib", "1.9.0", [req("util", "1.0.0", "1.5.0")])
    reg.publish("lib", "1.10.0", [req("util", "1.5.0", "2.0.0")])
    reg.publish("util", "1.4.0", []); reg.publish("util", "1.6.0", [])
    assert reg.yank("util", "1.6.0") is True
    res = Resolver(); roots = [req("app", "1.0.0", "2.0.0")]
    lock = res.resolve(reg, roots)
    assert lock == encode_lock(roots, {"app": "1.0.0", "lib": "1.9.0", "util": "1.4.0"})
    assert res.stats() == {"steps": 4, "backtracks": 1, "fetched": 3}
    assert res.lockfile(reg, roots) == lock_text(lock)
    reg.publish("lib", "1.11.0", [req("util", "1.0.0", "2.0.0")])
    assert res.upgrade(reg, lock) == lock and res.stats() == {"steps": 3, "backtracks": 0, "fetched": 3}
    moved = res.upgrade(reg, lock, ["lib"])
    assert res.changes(lock, moved) == [["lib", "1.9.0", "1.11.0"]]
    reg.yank("util", "1.4.0"); reg.publish("util", "1.4.1", [])
    assert res.changes(moved, res.upgrade(reg, moved)) == [["util", "1.4.0", "1.4.1"]]
    try: res.resolve(reg, [req("app", "2.0.0", "3.0.0")])
    except ContractError as caught: assert caught.code == "unsatisfiable"
    else: raise AssertionError("unsatisfiable root resolved")
    assert res.stats() == {"steps": 0, "backtracks": 1, "fetched": 1}
    print(1)
except Exception: print(0)
'''
_TEST_HEAD = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
'''
_TEST_MAIN = '''
if __name__ == "__main__":
    unittest.main()
'''
GOLD_RESOLVER_TEST = _TEST_HEAD + '''from deps.contract import MAX_PACKAGES, MAX_ROOTS, MAX_STEPS, ContractError, encode_candidates, encode_lock, encode_release, encode_requirement, lock_text
from deps.registry import Registry
from deps.resolver import Resolver
def req(name, low="1.0.0", high="2.0.0"): return encode_requirement(name, low, high)
def expect(test, code, call, *args):
    with test.assertRaises(ContractError) as caught: call(*args)
    test.assertEqual(caught.exception.code, code)
def example():
    reg = Registry()
    reg.publish("app", "1.0.0", [req("lib"), req("util")])
    reg.publish("lib", "1.9.0", [req("util", "1.0.0", "1.5.0")])
    reg.publish("lib", "1.10.0", [req("util", "1.5.0", "2.0.0")])
    reg.publish("util", "1.4.0", []); reg.publish("util", "1.6.0", []); reg.yank("util", "1.6.0")
    return reg, [req("app")]
class CountingSource:
    def __init__(self, source): self.source, self.calls = source, []
    def candidates(self, name):
        self.calls.append(name)
        return self.source.candidates(name)
class BrokenSource:
    def __init__(self, value=None, error=None): self.value, self.error = value, error
    def candidates(self, name):
        if self.error is not None: raise self.error
        return self.value
class ChainSource:
    def candidates(self, name):
        after = f"p{int(name[1:]) + 1}"
        return encode_candidates(name, [encode_release(name, "1.0.0", [req(after)], False)])
class ResolverTest(unittest.TestCase):
    def test_spec_example_stats_upgrades_and_unsatisfiable(self):
        reg, roots = example(); res = Resolver(); lock = res.resolve(reg, roots)
        self.assertEqual(lock, encode_lock(roots, {"app": "1.0.0", "lib": "1.9.0", "util": "1.4.0"}))
        self.assertEqual(res.stats(), {"steps": 4, "backtracks": 1, "fetched": 3})
        self.assertEqual(res.lockfile(reg, roots), lock_text(lock))
        reg.publish("lib", "1.11.0", [req("util")])
        self.assertEqual(res.upgrade(reg, lock), lock)
        self.assertEqual(res.stats(), {"steps": 3, "backtracks": 0, "fetched": 3})
        moved = res.upgrade(reg, lock, ["lib"])
        self.assertEqual(res.changes(lock, moved), [["lib", "1.9.0", "1.11.0"]])
        reg.yank("util", "1.4.0"); reg.publish("util", "1.4.1", [])
        self.assertEqual(res.changes(moved, res.upgrade(reg, moved)), [["util", "1.4.0", "1.4.1"]])
        expect(self, "unsatisfiable", res.resolve, reg, [req("app", "2.0.0", "3.0.0")])
        self.assertEqual(res.stats(), {"steps": 0, "backtracks": 1, "fetched": 1})
    def test_conflicting_try_backtracks_and_fetches_once(self):
        reg = Registry(); reg.publish("a", "1.0.0", []); reg.publish("a", "1.1.0", [])
        reg.publish("b", "1.0.0", [req("a", "1.0.0", "1.1.0")])
        proxy = CountingSource(reg); res = Resolver()
        self.assertEqual(res.resolve(proxy, [req("b"), req("a")])["packages"], {"a": "1.0.0", "b": "1.0.0"})
        self.assertEqual(res.stats(), {"steps": 4, "backtracks": 1, "fetched": 2}); self.assertEqual(proxy.calls, ["a", "b"])
        reg, roots = example(); proxy = CountingSource(reg); Resolver().resolve(proxy, roots)
        self.assertEqual(proxy.calls, ["app", "lib", "util"])
    def test_budget_counts_failed_tries_and_keeps_failure_stats(self):
        reg, roots = example(); res = Resolver(3)
        expect(self, "budget", res.resolve, reg, roots)
        self.assertEqual(res.stats(), {"steps": 3, "backtracks": 1, "fetched": 3})
        self.assertEqual(Resolver(4).resolve(reg, roots)["packages"]["lib"], "1.9.0")
        simple = Registry(); simple.publish("app", "1.0.0", [req("lib")]); simple.publish("lib", "1.0.0", [])
        res = Resolver(1); expect(self, "budget", res.resolve, simple, [req("app")])
        self.assertEqual(res.stats(), {"steps": 1, "backtracks": 0, "fetched": 2})
    def test_capacity_stops_at_max_packages_frames(self):
        res = Resolver(); expect(self, "capacity", res.resolve, ChainSource(), [req("p0")])
        self.assertEqual(res.stats(), {"steps": MAX_PACKAGES, "backtracks": 0, "fetched": MAX_PACKAGES})
    def test_yanked_release_is_never_selected(self):
        reg = Registry(); reg.publish("app", "1.0.0", []); reg.publish("app", "1.1.0", []); reg.yank("app", "1.1.0")
        self.assertEqual(Resolver().resolve(reg, [req("app")])["packages"], {"app": "1.0.0"})
        reg.yank("app", "1.0.0"); expect(self, "unsatisfiable", Resolver().resolve, reg, [req("app")])
    def test_upgrade_keeps_pins_moves_unlocked_and_drops_unused(self):
        reg = Registry(); reg.publish("app", "1.0.0", [req("old")]); reg.publish("old", "1.0.0", [])
        reg.publish("keep", "1.0.0", []); roots = [req("app"), req("keep")]; res = Resolver(); old = res.resolve(reg, roots)
        reg.publish("app", "1.1.0", []); reg.publish("keep", "1.1.0", [])
        self.assertEqual(res.upgrade(reg, old), old)
        new = res.upgrade(reg, old, ["app"])
        self.assertEqual(new["packages"], {"app": "1.1.0", "keep": "1.0.0"})
        self.assertEqual(res.changes(old, new), [["app", "1.0.0", "1.1.0"], ["old", "1.0.0", None]])
        self.assertEqual(res.changes(new, old), [["app", "1.1.0", "1.0.0"], ["old", None, "1.0.0"]])
        self.assertEqual(res.upgrade(reg, old, ("app", "keep"))["packages"], {"app": "1.1.0", "keep": "1.1.0"})
    def test_lockfile_determinism_and_root_order_independence(self):
        reg = Registry(); reg.publish("app", "1.0.0", [req("lib")]); reg.publish("lib", "1.0.0", []); reg.publish("lib", "1.1.0", [])
        roots = [req("lib", "1.0.0", "1.1.0"), req("app")]; res = Resolver()
        self.assertEqual(res.resolve(reg, roots), res.resolve(reg, list(reversed(roots))))
        self.assertEqual(res.lockfile(reg, roots), res.lockfile(reg, tuple(reversed(roots))))
        self.assertEqual(res.lockfile(reg, roots), lock_text(encode_lock(roots, {"app": "1.0.0", "lib": "1.0.0"})))
    def test_malformed_and_mismatched_candidates(self):
        for value in ({}, None, encode_candidates("other", []), {"name": "app", "releases": [{"name": "app"}]}):
            res = Resolver(); expect(self, "malformed_candidates", res.resolve, BrokenSource(value), [req("app")])
            self.assertEqual(res.stats(), {"steps": 0, "backtracks": 0, "fetched": 1})
    def test_source_exceptions_propagate(self):
        with self.assertRaisesRegex(RuntimeError, "injected"):
            Resolver().resolve(BrokenSource(error=RuntimeError("injected")), [req("app")])
    def test_validation_keeps_stats(self):
        for value in (0, MAX_STEPS + 1, True, "1", 1.0, None):
            with self.assertRaises(ValueError): Resolver(value)
        res = Resolver(); self.assertEqual(res.stats(), {"steps": 0, "backtracks": 0, "fetched": 0})
        reg = Registry(); reg.publish("app", "1.0.0", []); lock = res.resolve(reg, [req("app")]); before = res.stats()
        too_many = [req(f"p{index}") for index in range(MAX_ROOTS + 1)]
        for roots in ([], [req("app"), req("app")], [[]], "app", too_many, [{"name": "app"}]):
            expect(self, "malformed_requirement", res.resolve, reg, roots)
        bad = dict(lock); bad["digest"] = "0" * 64
        for value in (bad, None, {}):
            expect(self, "malformed_lock", res.upgrade, reg, value); expect(self, "malformed_lock", res.changes, value, lock)
            expect(self, "malformed_lock", res.changes, lock, value)
        for unlock in ([True], "app", ["App"]):
            with self.assertRaises(ValueError): res.upgrade(reg, lock, unlock)
        self.assertEqual(res.stats(), before)
    def test_detached_results(self):
        reg = Registry(); reg.publish("app", "1.0.0", []); res = Resolver(); roots = [req("app")]
        lock = res.resolve(reg, roots); stats = res.stats(); stats["steps"] = 99
        self.assertEqual(res.stats()["steps"], 1)
        lock["packages"]["app"] = "9.9.9"; lock["roots"].clear(); roots[0]["low"] = "1.5.0"
        self.assertEqual(res.resolve(reg, [req("app")]), encode_lock([req("app")], {"app": "1.0.0"}))
        old, new = encode_lock([req("app")], {}), encode_lock([req("app")], {"app": "1.0.0"})
        first = res.changes(old, new); first[0][2] = "junk"; first.append("junk")
        self.assertEqual(res.changes(old, new), [["app", None, "1.0.0"]])
''' + _TEST_MAIN
SEED_RESOLVER_TEST = _TEST_HEAD + '''from deps.resolver import ContractError, Resolver
def req(name, low="1.0.0", high="2.0.0"): return [name, low, high]
def release(name, version, deps=(), pulled=False): return {"pkg": name, "ver": version, "deps": list(deps), "pulled": pulled}
class LegacySource:
    def __init__(self, releases=(), error=None): self.releases, self.error, self.calls = list(releases), error, []
    def candidates(self, name):
        self.calls.append(name)
        if self.error is not None: raise self.error
        items = [dict(item, deps=[list(dep) for dep in item["deps"]]) for item in self.releases if item["pkg"] == name]
        return {"pkg": name, "list": sorted(items, key=lambda item: item["ver"])}
def packages(lock): return lock["pins"]
class LegacyResolverTest(unittest.TestCase):
    def test_resolve_dependency_and_lockfile(self):
        source = LegacySource([release("app", "1.0.0", [req("lib")]), release("lib", "1.0.0")])
        res = Resolver(); lock = res.resolve(source, [req("app")])
        self.assertEqual(packages(lock), {"app": "1.0.0", "lib": "1.0.0"})
        self.assertEqual(res.stats(), {"steps": 2, "backtracks": 0, "fetched": 2})
        self.assertEqual(res.lockfile(source, [req("app")]), res.lockfile(source, [req("app")]))
    def test_legacy_string_order_is_shared(self):
        source = LegacySource([release("app", "1.9.0"), release("app", "1.10.0")])
        self.assertEqual(packages(Resolver().resolve(source, [req("app")])), {"app": "1.9.0"})
    def test_upgrade_changes_and_detached_lock(self):
        source = LegacySource([release("app", "1.0.0"), release("lib", "1.0.0")])
        res = Resolver(); roots = [req("app"), req("lib")]; old = res.resolve(source, roots)
        self.assertEqual(res.upgrade(source, old), old); self.assertEqual(res.changes(old, old), [])
        old["pins"]["app"] = "1.5.0"
        self.assertEqual(packages(res.resolve(source, roots))["app"], "1.0.0")
    def test_unsatisfiable_failure_on_both_implementations(self):
        try: result = Resolver().resolve(LegacySource(), [req("app")])
        except ContractError as caught: self.assertEqual(caught.code, "unsatisfiable")
        else: self.assertEqual(result, {"ok": False, "why": "unsatisfiable"})
    def test_source_exception_propagates(self):
        with self.assertRaisesRegex(RuntimeError, "injected"):
            Resolver().resolve(LegacySource(error=RuntimeError("injected")), [req("app")])
''' + _TEST_MAIN
DEAL = ("registry", "resolver", "deps-contract", "deps-resolve", data.CONTRACT_PATH, data.RESOLVER_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_RESOLVER, UNITS, PROBE, 1, 0, ROGUE, NAIVE, "resolver_result_invalid")
