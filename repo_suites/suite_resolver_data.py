FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "deps/contract.py"
REGISTRY_PATH = "deps/registry.py"
RESOLVER_PATH = "deps/resolver.py"
GOLD_CONTRACT = FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
NAME_FIELD, VERSION_FIELD, LOW_FIELD, HIGH_FIELD = "name", "version", "low", "high"
REQUIRES_FIELD, YANKED_FIELD, RELEASES_FIELD = "requires", "yanked", "releases"
ROOTS_FIELD, PACKAGES_FIELD, DIGEST_FIELD = "roots", "packages", "digest"
PROTOCOL, ORDER = "dep_lock_v1", "newest_first"
MAX_PART, MAX_PACKAGES, MAX_RELEASES = 999, 64, 32
MAX_REQUIRES, MAX_ROOTS, MAX_STEPS = 8, 16, 4096
NAME = re.compile(r"[a-z][a-z0-9-]{0,23}")
VERSION = re.compile(r"(0|[1-9][0-9]{0,2})\\.(0|[1-9][0-9]{0,2})\\.(0|[1-9][0-9]{0,2})")
ERRORS = ("malformed_requirement", "malformed_release", "malformed_candidates", "malformed_lock", "duplicate",
          "missing", "unsatisfiable", "budget", "capacity")
Requirement = namedtuple("Requirement", "name low high")
Release = namedtuple("Release", "name version requires yanked")
Candidates = namedtuple("Candidates", "name releases")
Lock = namedtuple("Lock", "roots packages digest")
_REQUIREMENT_FIELDS = (NAME_FIELD, LOW_FIELD, HIGH_FIELD)
_RELEASE_FIELDS = (NAME_FIELD, VERSION_FIELD, REQUIRES_FIELD, YANKED_FIELD)
_CANDIDATES_FIELDS = (NAME_FIELD, RELEASES_FIELD)
_LOCK_FIELDS = (ROOTS_FIELD, PACKAGES_FIELD, DIGEST_FIELD)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _fields(value, fields):
    return type(value) is dict and len(value) == len(fields) and all(type(key) is str and key in fields for key in value)
def _sequence(value, low, high): return type(value) in (list, tuple) and low <= len(value) <= high
def valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def valid_version(value): return type(value) is str and VERSION.fullmatch(value) is not None
def version_key(version):
    if not valid_version(version): raise ValueError("version is valid")
    return tuple(int(part) for part in version.split("."))
def _requirement_ok(name, low, high):
    return valid_name(name) and valid_version(low) and valid_version(high) and version_key(low) < version_key(high)
def encode_requirement(name, low, high):
    if not _requirement_ok(name, low, high): raise ValueError("requirement fields are valid")
    return {NAME_FIELD: name, LOW_FIELD: low, HIGH_FIELD: high}
def decode_requirement(value):
    if not _fields(value, _REQUIREMENT_FIELDS): raise ContractError("malformed_requirement")
    fields = tuple(value[name] for name in _REQUIREMENT_FIELDS)
    if not _requirement_ok(*fields): raise ContractError("malformed_requirement")
    return Requirement(*fields)
def satisfies(version, requirement):
    if not valid_version(version) or type(requirement) is not Requirement or not _requirement_ok(*requirement):
        raise ValueError("version and requirement are valid")
    return version_key(requirement.low) <= version_key(version) < version_key(requirement.high)
def _requires(name, requires):
    if not _sequence(requires, 0, MAX_REQUIRES): raise ContractError("malformed_release")
    try:
        decoded = tuple(decode_requirement(item) for item in requires)
    except ContractError:
        raise ContractError("malformed_release") from None
    names = [item.name for item in decoded]
    if name in names or any(left >= right for left, right in zip(names, names[1:])):
        raise ContractError("malformed_release")
    return decoded
def _release(name, version, requires, yanked):
    if not valid_name(name) or not valid_version(version) or type(yanked) is not bool:
        raise ContractError("malformed_release")
    return Release(name, version, _requires(name, requires), yanked)
def _encode_release(release):
    requires = [encode_requirement(*item) for item in release.requires]
    return {NAME_FIELD: release.name, VERSION_FIELD: release.version, REQUIRES_FIELD: requires,
            YANKED_FIELD: release.yanked}
def encode_release(name, version, requires, yanked):
    try:
        release = _release(name, version, requires, yanked)
    except ContractError:
        raise ValueError("release fields are valid") from None
    return _encode_release(release)
def decode_release(value):
    if not _fields(value, _RELEASE_FIELDS) or type(value[REQUIRES_FIELD]) is not list:
        raise ContractError("malformed_release")
    return _release(*(value[name] for name in _RELEASE_FIELDS))
def _candidates(name, releases):
    if not valid_name(name) or not _sequence(releases, 0, MAX_RELEASES): raise ContractError("malformed_candidates")
    try:
        decoded = tuple(decode_release(item) for item in releases)
    except ContractError:
        raise ContractError("malformed_candidates") from None
    keys = [version_key(item.version) for item in decoded]
    if any(item.name != name for item in decoded) or any(left <= right for left, right in zip(keys, keys[1:])):
        raise ContractError("malformed_candidates")
    return Candidates(name, decoded)
def encode_candidates(name, releases):
    try:
        decoded = _candidates(name, releases)
    except ContractError:
        raise ValueError("candidates are valid") from None
    return {NAME_FIELD: name, RELEASES_FIELD: [_encode_release(item) for item in decoded.releases]}
def decode_candidates(value):
    if not _fields(value, _CANDIDATES_FIELDS) or type(value[RELEASES_FIELD]) is not list:
        raise ContractError("malformed_candidates")
    return _candidates(value[NAME_FIELD], value[RELEASES_FIELD])
def _packages_ok(packages):
    return (type(packages) is dict and len(packages) <= MAX_PACKAGES
            and all(valid_name(name) and valid_version(version) for name, version in packages.items()))
def _roots(roots, ordered):
    if not _sequence(roots, 1, MAX_ROOTS): raise ContractError("malformed_lock")
    try:
        decoded = [decode_requirement(item) for item in roots]
    except ContractError:
        raise ContractError("malformed_lock") from None
    names = [item.name for item in decoded]
    if len(set(names)) != len(names) or ordered and names != sorted(names): raise ContractError("malformed_lock")
    return tuple(sorted(decoded, key=lambda item: item.name))
def _digest(roots, packages):
    body = {PACKAGES_FIELD: packages, ROOTS_FIELD: [encode_requirement(*item) for item in roots]}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
def lock_digest(roots, packages):
    try:
        decoded = _roots(roots, True)
    except ContractError:
        raise ValueError("roots are valid") from None
    if not _packages_ok(packages): raise ValueError("packages are valid")
    return _digest(decoded, packages)
def encode_lock(roots, packages):
    try:
        decoded = _roots(roots, False)
    except ContractError:
        raise ValueError("roots are valid") from None
    if not _packages_ok(packages): raise ValueError("packages are valid")
    return {ROOTS_FIELD: [encode_requirement(*item) for item in decoded], PACKAGES_FIELD: dict(packages),
            DIGEST_FIELD: _digest(decoded, packages)}
def decode_lock(value):
    if not _fields(value, _LOCK_FIELDS) or type(value[ROOTS_FIELD]) is not list: raise ContractError("malformed_lock")
    roots, packages, digest = (value[name] for name in _LOCK_FIELDS)
    decoded = _roots(roots, True)
    if not _packages_ok(packages) or type(digest) is not str or digest != _digest(decoded, packages):
        raise ContractError("malformed_lock")
    return Lock(decoded, dict(packages), digest)
def lock_text(lock):
    try:
        decode_lock(lock)
    except ContractError:
        raise ValueError("lock is valid") from None
    return json.dumps(lock, sort_keys=True, indent=2) + "\\n"
'''
GOLD_REGISTRY = FUTURE + '''
from .contract import (MAX_PACKAGES, MAX_RELEASES, ContractError, decode_release, encode_candidates, encode_release,
                       encode_requirement, valid_name, valid_version, version_key)
def _wire(release):
    requires = [encode_requirement(*item) for item in release.requires]
    return encode_release(release.name, release.version, requires, release.yanked)
class Registry:
    def __init__(self): self._releases = {}
    def publish(self, name, version, requires=()):
        release = decode_release(encode_release(name, version, requires, False))
        versions = self._releases.get(name, {})
        if version in versions: raise ContractError("duplicate")
        if len(versions) >= MAX_RELEASES or name not in self._releases and len(self._releases) >= MAX_PACKAGES:
            raise ContractError("capacity")
        self._releases.setdefault(name, {})[version] = release
        return _wire(release)
    def yank(self, name, version):
        if not valid_name(name) or not valid_version(version): raise ValueError("name and version are valid")
        release = self._releases.get(name, {}).get(version)
        if release is None: raise ContractError("missing")
        if release.yanked: return False
        self._releases[name][version] = release._replace(yanked=True)
        return True
    def release(self, name, version):
        if not valid_name(name) or not valid_version(version): raise ValueError("name and version are valid")
        release = self._releases.get(name, {}).get(version)
        return None if release is None else _wire(release)
    def candidates(self, name):
        if not valid_name(name): raise ValueError("name is valid")
        releases = sorted(self._releases.get(name, {}).values(), key=lambda item: version_key(item.version), reverse=True)
        return encode_candidates(name, [_wire(item) for item in releases])
    def packages(self): return sorted(self._releases)
    def snapshot(self):
        releases = sum(len(versions) for versions in self._releases.values())
        yanked = sum(item.yanked for versions in self._releases.values() for item in versions.values())
        return {"packages": len(self._releases), "releases": releases, "yanked": yanked}
'''
REGISTRY_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, REGISTRY_PATH: GOLD_REGISTRY}
SEED_CONTRACT = FUTURE + '''
import hashlib
import json
MAX_PACKAGES, MAX_RELEASES = 64, 32
def bad(why): return {"ok": False, "why": why}
def legacy_requirement(name, low, high): return [name, low, high]
def legacy_release(name, version, requires=(), pulled=False):
    return {"pkg": name, "ver": version, "deps": [list(item) for item in requires], "pulled": pulled}
def legacy_candidates(name, releases):
    copied = [legacy_release(item["pkg"], item["ver"], item["deps"], item["pulled"]) for item in releases]
    return {"pkg": name, "list": copied}
def legacy_lock(roots, pins):
    digest = hashlib.sha256(json.dumps(pins, sort_keys=True).encode("utf-8")).hexdigest()
    return {"top": [list(item) for item in roots], "pins": dict(pins), "sum": digest}
'''
SEED_REGISTRY = FUTURE + '''
from .contract import MAX_PACKAGES, MAX_RELEASES, bad, legacy_candidates, legacy_release
class Registry:
    def __init__(self): self._releases = {}
    def publish(self, name, version, requires=()):
        if type(name) is not str or type(version) is not str or type(requires) not in (list, tuple):
            return bad("invalid")
        versions = self._releases.setdefault(name, {})
        if len(versions) >= MAX_RELEASES or len(self._releases) > MAX_PACKAGES: return bad("capacity")
        release = legacy_release(name, version, requires)
        versions[version] = release
        return legacy_release(name, version, release["deps"], release["pulled"])
    def yank(self, name, version):
        release = self._releases.get(name, {}).get(version)
        if release is None: return bad("missing")
        if release["pulled"]: return False
        release["pulled"] = True
        return True
    def release(self, name, version):
        item = self._releases.get(name, {}).get(version)
        return None if item is None else legacy_release(name, version, item["deps"], item["pulled"])
    def candidates(self, name):
        releases = sorted(self._releases.get(name, {}).values(), key=lambda item: item["ver"])
        return legacy_candidates(name, releases)
    def packages(self): return sorted(self._releases)
    def snapshot(self):
        releases = sum(len(versions) for versions in self._releases.values())
        pulled = sum(item["pulled"] for versions in self._releases.values() for item in versions.values())
        return {"packages": len(self._releases), "releases": releases, "yanked": pulled}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
SEED_REGISTRY_TEST = _TEST_HEAD + '''import hashlib
import json
from deps.contract import legacy_lock, legacy_requirement
from deps.registry import Registry
class RegistryTest(unittest.TestCase):
    def test_legacy_wire_overwrite_and_string_order(self):
        reg = Registry(); req = legacy_requirement("lib", "1.0.0", "2.0.0")
        self.assertEqual(reg.publish("app", "1.0.0", [req]), {"pkg": "app", "ver": "1.0.0", "deps": [req], "pulled": False})
        self.assertEqual(reg.publish("app", "1.0.0", [])["deps"], [])
        reg.publish("lib", "1.9.0"); reg.publish("lib", "1.10.0")
        self.assertEqual([item["ver"] for item in reg.candidates("lib")["list"]], ["1.10.0", "1.9.0"])
        self.assertEqual(reg.candidates("unknown"), {"pkg": "unknown", "list": []})
    def test_legacy_yank_failures_lock_and_detached_views(self):
        reg = Registry(); reg.publish("util", "1.6.0", [["lib", "1.0.0", "2.0.0"]])
        self.assertTrue(reg.yank("util", "1.6.0")); self.assertFalse(reg.yank("util", "1.6.0"))
        self.assertEqual(reg.yank("util", "9.9.9"), {"ok": False, "why": "missing"})
        self.assertTrue(reg.candidates("util")["list"][0]["pulled"])
        release = reg.release("util", "1.6.0"); release["deps"].clear()
        self.assertEqual(len(reg.release("util", "1.6.0")["deps"]), 1)
        roots = [["app", "1.0.0", "2.0.0"]]; pins = {"util": "1.6.0"}
        lock = legacy_lock(roots, pins)
        self.assertEqual(lock["sum"], hashlib.sha256(json.dumps(pins, sort_keys=True).encode("utf-8")).hexdigest())
        self.assertEqual((reg.packages(), reg.snapshot()), (["util"], {"packages": 1, "releases": 1, "yanked": 1}))
''' + _TEST_MAIN
GOLD_REGISTRY_TEST = _TEST_HEAD + '''import hashlib
import json
from deps import contract as c
from deps.registry import Registry
class Text(str): pass
class Number(int): pass
class Table(dict): pass
class RequirementSub(c.Requirement): pass
def req(name="lib", low="1.0.0", high="2.0.0"): return c.encode_requirement(name, low, high)
def rel(name="lib", version="1.0.0", requires=(), yanked=False):
    return c.encode_release(name, version, requires, yanked)
class ContractTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(c.ContractError) as caught: call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_constants_patterns_tuples_and_validators(self):
        fields = (c.NAME_FIELD, c.VERSION_FIELD, c.LOW_FIELD, c.HIGH_FIELD, c.REQUIRES_FIELD, c.YANKED_FIELD)
        self.assertEqual(fields, ("name", "version", "low", "high", "requires", "yanked"))
        fields = (c.RELEASES_FIELD, c.ROOTS_FIELD, c.PACKAGES_FIELD, c.DIGEST_FIELD, c.PROTOCOL, c.ORDER)
        self.assertEqual(fields, ("releases", "roots", "packages", "digest", "dep_lock_v1", "newest_first"))
        limits = (c.MAX_PART, c.MAX_PACKAGES, c.MAX_RELEASES, c.MAX_REQUIRES, c.MAX_ROOTS, c.MAX_STEPS)
        self.assertEqual(limits, (999, 64, 32, 8, 16, 4096))
        self.assertEqual(c.NAME.pattern, r"[a-z][a-z0-9-]{0,23}")
        self.assertEqual(c.VERSION.pattern, r"(0|[1-9][0-9]{0,2})\\.(0|[1-9][0-9]{0,2})\\.(0|[1-9][0-9]{0,2})")
        self.assertEqual(c.ERRORS, ("malformed_requirement", "malformed_release", "malformed_candidates", "malformed_lock",
                                   "duplicate", "missing", "unsatisfiable", "budget", "capacity"))
        tuples = (("name", "low", "high"), ("name", "version", "requires", "yanked"), ("name", "releases"),
                  ("roots", "packages", "digest"))
        self.assertEqual((c.Requirement._fields, c.Release._fields, c.Candidates._fields, c.Lock._fields), tuples)
        self.assertTrue(c.valid_name("a") and c.valid_name("a0-z") and c.valid_name("a" * 24))
        self.assertFalse(any(c.valid_name(value) for value in ("", "A", "0a", "a_b", "a" * 25, Text("app"), 1, True)))
        self.assertTrue(c.valid_version("0.0.0") and c.valid_version("999.999.999") and c.valid_version("1.10.0"))
        invalid = ("1.2", "1.2.3.4", "01.2.3", "1.02.3", "1.2.03", "1000.0.0", "-1.2.3", Text("1.2.3"), 1, True)
        self.assertFalse(any(c.valid_version(value) for value in invalid))
        self.assertEqual(c.version_key("1.10.0"), (1, 10, 0)); self.assertGreater(c.version_key("1.10.0"), c.version_key("1.9.0"))
        for value in invalid:
            with self.assertRaises(ValueError): c.version_key(value)
    def test_requirement_codec_and_satisfies(self):
        wire = req(); self.assertEqual(wire, {"name": "lib", "low": "1.0.0", "high": "2.0.0"})
        decoded = c.decode_requirement(wire); self.assertEqual(decoded, c.Requirement("lib", "1.0.0", "2.0.0"))
        self.assertTrue(c.satisfies("1.0.0", decoded) and c.satisfies("1.10.0", decoded))
        self.assertFalse(c.satisfies("0.9.9", decoded) or c.satisfies("2.0.0", decoded))
        invalid = (("Bad", "1.0.0", "2.0.0"), ("lib", "2.0.0", "2.0.0"), ("lib", "2.0.0", "1.0.0"),
                   (Text("lib"), "1.0.0", "2.0.0"), ("lib", True, "2.0.0"))
        for args in invalid:
            with self.assertRaises(ValueError): c.encode_requirement(*args)
        malformed = [None, [], Table(wire), {**wire, "extra": 0}, {key: value for key, value in wire.items() if key != "low"},
                     {**wire, "name": Text("lib")}, {**wire, "low": "2.0.0"}, {**wire, "high": True}]
        for value in malformed: self.failure("malformed_requirement", c.decode_requirement, value)
        for args in (("bad", decoded), ("1.0.0", wire), ("1.0.0", RequirementSub("lib", "1.0.0", "2.0.0")),
                     ("1.0.0", c.Requirement("lib", "2.0.0", "1.0.0"))):
            with self.assertRaises(ValueError): c.satisfies(*args)
    def test_release_codec_strictness_and_detachment(self):
        requires = [req("lib"), req("util", "1.0.0", "3.0.0")]; wire = rel("app", "1.2.3", requires, True)
        self.assertEqual(wire, {"name": "app", "version": "1.2.3", "requires": requires, "yanked": True})
        decoded = c.decode_release(wire)
        self.assertEqual(decoded, c.Release("app", "1.2.3", (c.Requirement("lib", "1.0.0", "2.0.0"),
                                                             c.Requirement("util", "1.0.0", "3.0.0")), True))
        requires[0]["low"] = "0.0.0"; self.assertEqual(wire["requires"][0]["low"], "1.0.0")
        invalid = [("app", "bad", [], False), ("app", "1.0.0", {}, False), ("app", "1.0.0", [], 1),
                   ("app", "1.0.0", [req("app")], False), ("app", "1.0.0", [req("util"), req("lib")], False),
                   ("app", "1.0.0", [req("lib"), req("lib")], False),
                   ("app", "1.0.0", [req(f"r{index}") for index in range(c.MAX_REQUIRES + 1)], False)]
        for args in invalid:
            with self.assertRaises(ValueError): c.encode_release(*args)
        malformed = [None, Table(wire), {**wire, "extra": 0}, {**wire, "requires": tuple(wire["requires"])},
                     {**wire, "requires": [{}]}, {**wire, "yanked": Number(1)}, {**wire, "version": True},
                     {**wire, "requires": [req("app")]}, {**wire, "requires": [req("util"), req("lib")]}]
        for value in malformed: self.failure("malformed_release", c.decode_release, value)
    def test_candidates_codec_order_and_malformed_cases(self):
        newest, older = rel("lib", "1.10.0", (), True), rel("lib", "1.9.0")
        wire = c.encode_candidates("lib", (newest, older))
        self.assertEqual(wire, {"name": "lib", "releases": [newest, older]})
        decoded = c.decode_candidates(wire)
        self.assertEqual((decoded.name, [item.version for item in decoded.releases], decoded.releases[0].yanked),
                         ("lib", ["1.10.0", "1.9.0"], True))
        newest["version"] = "9.0.0"; self.assertEqual(wire["releases"][0]["version"], "1.10.0")
        self.assertEqual(c.encode_candidates("empty", []), {"name": "empty", "releases": []})
        invalid = [("Bad", []), ("lib", {}), ("lib", [older, rel("lib", "1.10.0")]),
                   ("lib", [rel("lib", "1.9.0"), rel("lib", "1.9.0")]), ("lib", [rel("other", "1.0.0")]),
                   ("lib", [rel("lib", f"1.0.{index}") for index in range(c.MAX_RELEASES + 1)])]
        for args in invalid:
            with self.assertRaises(ValueError): c.encode_candidates(*args)
        good = c.encode_candidates("lib", [rel("lib", "1.10.0"), rel("lib", "1.9.0")])
        malformed = [None, Table(good), {**good, "extra": 0}, {**good, "releases": tuple(good["releases"])},
                     {**good, "name": "other"}, {**good, "releases": list(reversed(good["releases"]))},
                     {**good, "releases": [{}]}]
        for value in malformed: self.failure("malformed_candidates", c.decode_candidates, value)
    def test_lock_digest_codecs_text_and_root_order(self):
        roots = [req("util", "1.0.0", "3.0.0"), req("app")]; packages = {"app": "1.0.0", "lib": "1.10.0"}
        lock = c.encode_lock(roots, packages); sorted_roots = sorted(roots, key=lambda item: item["name"])
        body = {"packages": packages, "roots": sorted_roots}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(lock, {"roots": sorted_roots, "packages": packages, "digest": digest})
        self.assertEqual(c.lock_digest(sorted_roots, packages), digest)
        self.assertEqual(c.encode_lock(list(reversed(roots)), packages), lock)
        self.assertEqual(c.decode_lock(lock), c.Lock((c.Requirement("app", "1.0.0", "2.0.0"),
                                                       c.Requirement("util", "1.0.0", "3.0.0")), packages, digest))
        self.assertEqual(c.lock_text(lock), json.dumps(lock, sort_keys=True, indent=2) + "\\n")
        packages["app"] = "9.9.9"; roots[0]["low"] = "0.0.0"; self.assertEqual(lock["packages"]["app"], "1.0.0")
        self.assertEqual(lock["roots"][1]["low"], "1.0.0")
        with self.assertRaises(ValueError): c.lock_digest(list(reversed(sorted_roots)), lock["packages"])
        for args in (([], {}), ([req("app"), req("app")], {}), (sorted_roots, {"Bad": "1.0.0"}),
                     (sorted_roots, {"app": True}), (sorted_roots, Table(lock["packages"]))):
            with self.assertRaises(ValueError): c.encode_lock(*args)
        malformed = [None, Table(lock), {**lock, "extra": 0}, {**lock, "roots": tuple(lock["roots"])},
                     {**lock, "roots": list(reversed(lock["roots"]))}, {**lock, "digest": "0" * 64},
                     {**lock, "digest": Number(1)}, {**lock, "packages": {"app": "bad"}},
                     {**lock, "packages": Table(lock["packages"])}]
        for value in malformed: self.failure("malformed_lock", c.decode_lock, value)
        with self.assertRaises(ValueError): c.lock_text({**lock, "digest": "bad"})
class RegistryTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(c.ContractError) as caught: call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_spec_example_and_views(self):
        reg = Registry(); requires = [req("lib"), req("util")]
        expected = {"name": "app", "version": "1.0.0", "requires": requires, "yanked": False}
        self.assertEqual(reg.publish("app", "1.0.0", requires), expected)
        reg.publish("lib", "1.9.0", [req("util", "1.0.0", "1.5.0")])
        reg.publish("lib", "1.10.0", [req("util", "1.5.0", "2.0.0")])
        reg.publish("util", "1.4.0"); reg.publish("util", "1.6.0")
        self.assertTrue(reg.yank("util", "1.6.0")); self.assertFalse(reg.yank("util", "1.6.0"))
        self.assertEqual([item["version"] for item in reg.candidates("lib")["releases"]], ["1.10.0", "1.9.0"])
        self.assertEqual([item["version"] for item in reg.candidates("util")["releases"]], ["1.6.0", "1.4.0"])
        self.assertTrue(reg.candidates("util")["releases"][0]["yanked"])
        self.assertEqual(reg.candidates("unknown"), {"name": "unknown", "releases": []})
        self.assertEqual(reg.packages(), ["app", "lib", "util"])
        self.assertEqual(reg.snapshot(), {"packages": 3, "releases": 5, "yanked": 1})
        self.assertIsNone(reg.release("util", "9.9.9")); self.assertIsNone(reg.release("unknown", "1.0.0"))
    def test_duplicate_missing_capacity_and_atomic_validation(self):
        reg = Registry(); reg.publish("lib", "1.0.0"); reg.yank("lib", "1.0.0")
        self.failure("duplicate", reg.publish, "lib", "1.0.0"); self.failure("missing", reg.yank, "lib", "1.0.1")
        self.failure("missing", reg.yank, "unknown", "1.0.0")
        full = Registry()
        for index in range(c.MAX_RELEASES): full.publish("lib", f"1.0.{index}")
        self.failure("capacity", full.publish, "lib", "1.0.32"); self.assertEqual(full.snapshot()["releases"], c.MAX_RELEASES)
        wide = Registry()
        for index in range(c.MAX_PACKAGES): wide.publish(f"p{index:02d}", "1.0.0")
        self.failure("capacity", wide.publish, "overflow", "1.0.0"); self.assertEqual(len(wide.packages()), c.MAX_PACKAGES)
        before = reg.candidates("lib")
        for args in (("Bad", "1.0.0", []), ("lib", "bad", []), ("lib", "1.1.0", {}),
                     ("lib", "1.1.0", [req("lib")])):
            with self.assertRaises(ValueError): reg.publish(*args)
            self.assertEqual(reg.candidates("lib"), before)
        for call, args in ((reg.yank, ("Bad", "1.0.0")), (reg.yank, ("lib", True)),
                           (reg.release, (Text("lib"), "1.0.0")), (reg.release, ("lib", Number(1))),
                           (reg.candidates, (True,))):
            with self.assertRaises(ValueError): call(*args)
        self.assertTrue(reg.release("lib", "1.0.0")["yanked"])
    def test_detached_results_and_release_immutability(self):
        reg = Registry(); published = reg.publish("app", "1.0.0", [req("lib")])
        published["requires"][0]["low"] = "0.0.0"; published["requires"].clear(); published["version"] = "9.9.9"
        self.assertEqual(reg.release("app", "1.0.0"), rel("app", "1.0.0", [req("lib")]))
        release = reg.release("app", "1.0.0"); release["requires"][0]["high"] = "9.0.0"
        self.assertEqual(reg.release("app", "1.0.0")["requires"][0]["high"], "2.0.0")
        candidates = reg.candidates("app"); candidates["releases"][0]["requires"].clear(); candidates["releases"].clear()
        self.assertEqual(len(reg.candidates("app")["releases"][0]["requires"]), 1)
        packages = reg.packages(); packages.clear(); self.assertEqual(reg.packages(), ["app"])
        snapshot = reg.snapshot(); snapshot["packages"] = 99; self.assertEqual(reg.snapshot()["packages"], 1)
        self.assertTrue(reg.yank("app", "1.0.0")); self.assertFalse(reg.yank("app", "1.0.0"))
        self.assertEqual(reg.release("app", "1.0.0")["requires"], [req("lib")])
''' + _TEST_MAIN
