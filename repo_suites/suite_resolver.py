from __future__ import annotations

import json

from . import spec
from . import suite_resolver_checks as checks
from . import suite_resolver_data as data
from . import suite_resolver_handoff as handoff

RESOLVER_SPEC = r"""# Dependency resolver with deterministic lockfiles
The package `deps` is at the repository root. `deps.contract` is the immutable published wire contract, `deps.registry` is the registry seat's package index with immutable releases and yanking, and `deps.resolver` is the resolver seat's bounded backtracking resolver that writes deterministic lockfiles and performs minimal upgrades. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. A resolver reaches a registry only through a source object with the method `candidates(name)`, which `Registry` provides; it never touches registry internals.
Versions are `major.minor.patch` strings compared as integer triples, so `"1.10.0"` is newer than `"1.9.0"`. A requirement admits the versions from its low bound included to its high bound excluded. A yanked release stays in the registry but a resolver never selects it.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached.
Example: with `reg = Registry()`, `reg.publish("app", "1.0.0", [encode_requirement("lib", "1.0.0", "2.0.0"), encode_requirement("util", "1.0.0", "2.0.0")])` returns `{"name": "app", "version": "1.0.0", "requires": [{"name": "lib", "low": "1.0.0", "high": "2.0.0"}, {"name": "util", "low": "1.0.0", "high": "2.0.0"}], "yanked": False}`. Then `reg.publish("lib", "1.9.0", [encode_requirement("util", "1.0.0", "1.5.0")])`, `reg.publish("lib", "1.10.0", [encode_requirement("util", "1.5.0", "2.0.0")])`, `reg.publish("util", "1.4.0", [])` and `reg.publish("util", "1.6.0", [])` follow, and `reg.yank("util", "1.6.0")` returns True. With `res = Resolver()` and `roots = [encode_requirement("app", "1.0.0", "2.0.0")]`, `lock = res.resolve(reg, roots)` equals `encode_lock(roots, {"app": "1.0.0", "lib": "1.9.0", "util": "1.4.0"})` and `res.stats()` is `{"steps": 4, "backtracks": 1, "fetched": 3}`: lib 1.10.0 needs util 1.5.0 or newer, whose only release is yanked, so the resolver backtracks to lib 1.9.0. `res.lockfile(reg, roots)` equals `lock_text(lock)`. After `reg.publish("lib", "1.11.0", [encode_requirement("util", "1.0.0", "2.0.0")])`, `res.upgrade(reg, lock)` equals `lock` with stats `{"steps": 3, "backtracks": 0, "fetched": 3}`, and `moved = res.upgrade(reg, lock, ["lib"])` gives `res.changes(lock, moved) == [["lib", "1.9.0", "1.11.0"]]`. After `reg.yank("util", "1.4.0")` and `reg.publish("util", "1.4.1", [])`, `res.changes(moved, res.upgrade(reg, moved)) == [["util", "1.4.0", "1.4.1"]]`. `res.resolve(reg, [encode_requirement("app", "2.0.0", "3.0.0")])` raises `ContractError("unsatisfiable")` with stats `{"steps": 0, "backtracks": 1, "fetched": 1}`.
## `deps.contract`
Wire fields: `NAME_FIELD = "name"`, `VERSION_FIELD = "version"`, `LOW_FIELD = "low"`, `HIGH_FIELD = "high"`, `REQUIRES_FIELD = "requires"`, `YANKED_FIELD = "yanked"`, `RELEASES_FIELD = "releases"`, `ROOTS_FIELD = "roots"`, `PACKAGES_FIELD = "packages"` and `DIGEST_FIELD = "digest"`. `PROTOCOL = "dep_lock_v1"` and `ORDER = "newest_first"`.
Limits: `MAX_PART = 999`, `MAX_PACKAGES = 64`, `MAX_RELEASES = 32`, `MAX_REQUIRES = 8`, `MAX_ROOTS = 16` and `MAX_STEPS = 4096`.
`NAME = re.compile(r"[a-z][a-z0-9-]{0,23}")` names packages and `VERSION = re.compile(r"(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})")` matches versions. `ERRORS = ("malformed_requirement", "malformed_release", "malformed_candidates", "malformed_lock", "duplicate", "missing", "unsatisfiable", "budget", "capacity")` in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Requirement(name, low, high)`, `Release(name, version, requires, yanked)`, `Candidates(name, releases)` and `Lock(roots, packages, digest)`.
- `valid_name(value)` and `valid_version(value)` are True only for a `str` matching `NAME` or `VERSION`. `version_key(version)` takes a valid version, raises `ValueError` otherwise, and returns the tuple of its three parts as `int` values.
- A requirement is exactly `{"name": n, "low": l, "high": h}`, where n is a valid name and l and h are valid versions with `version_key(l)` below `version_key(h)`. `encode_requirement(name, low, high)` returns it and raises `ValueError` for invalid arguments. `decode_requirement(value)` returns the `Requirement` and raises `ContractError("malformed_requirement")` for anything else.
- `satisfies(version, requirement)` takes a valid version and a `Requirement` whose fields `encode_requirement` accepts, raises `ValueError` otherwise, and returns True when `version_key(low) <= version_key(version) < version_key(high)`.
- A release is exactly `{"name": n, "version": v, "requires": [requirement, ...], "yanked": y}`, where n is a valid name, v a valid version, y a `bool`, and requires is a `list` of at most `MAX_REQUIRES` requirements that `decode_requirement` accepts, in strictly ascending name order, none named n. `encode_release(name, version, requires, yanked)` takes a `list` or `tuple` of requirements, returns the release with copied requirements and raises `ValueError` for invalid arguments. `decode_release(value)` returns the `Release` with a tuple of `Requirement` values and raises `ContractError("malformed_release")` for anything else.
- A candidates envelope is exactly `{"name": n, "releases": [release, ...]}`, where n is a valid name and the releases are a `list` of at most `MAX_RELEASES` releases that `decode_release` accepts, each named n, in strictly descending `version_key` order, yanked ones included. `encode_candidates(name, releases)` takes a `list` or `tuple` of releases, returns the envelope with copied releases and raises `ValueError` for invalid arguments. `decode_candidates(value)` returns `Candidates(name, releases)` with a tuple of `Release` values and raises `ContractError("malformed_candidates")` for anything else.
- Packages are a `dict` of at most `MAX_PACKAGES` entries, each mapping a valid name to a valid version. `lock_digest(roots, packages)` takes a `list` or `tuple` of 1 to `MAX_ROOTS` requirements in strictly ascending name order and packages, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps({"packages": packages, "roots": roots}, sort_keys=True, separators=(",", ":"))` with roots as a list of requirements.
- A lock is exactly `{"roots": [requirement, ...], "packages": p, "digest": d}`, where roots is a `list` of 1 to `MAX_ROOTS` requirements in strictly ascending name order, p is packages and d is the `str` equal to `lock_digest(roots, p)`. `encode_lock(roots, packages)` takes a `list` or `tuple` of 1 to `MAX_ROOTS` requirements with distinct names in any order and packages, raises `ValueError` otherwise, and returns the lock with the roots sorted by name and a copy of packages. `decode_lock(value)` returns `Lock(roots, packages, digest)` with a tuple of `Requirement` values and a copy of packages, and raises `ContractError("malformed_lock")` for anything else, including unsorted roots or a wrong digest.
- `lock_text(lock)` takes a value that `decode_lock` accepts, raises `ValueError` otherwise, and returns `json.dumps(lock, sort_keys=True, indent=2) + "\n"`, the deterministic lockfile text.
## `deps.registry`
`Registry()` starts with no packages. Releases are immutable: only their yanked flag changes, from False to True.
- `publish(name, version, requires=())` validates its arguments as `encode_release(name, version, requires, False)` does. It raises `ContractError("duplicate")` when the release exists, yanked or not, and `ContractError("capacity")` when the package has `MAX_RELEASES` releases or is new while `MAX_PACKAGES` packages exist. Otherwise it stores the release and returns `encode_release(name, version, requires, False)`.
- `yank(name, version)` takes a valid name and a valid version and raises `ContractError("missing")` when the release does not exist. It returns True when it marks the release yanked and False when the release was already yanked.
- `release(name, version)` takes a valid name and a valid version and returns a copy of the release or `None`. `candidates(name)` takes a valid name and returns `encode_candidates(name, releases)` with every release of that package newest first, yanked ones included, and an empty list for an unknown package. `packages()` returns the ascending list of package names. `snapshot()` returns `{"packages": p, "releases": r, "yanked": y}`.
## `deps.resolver`
`Resolver(max_steps=MAX_STEPS)` takes an `int` max_steps in `[1, MAX_STEPS]`, the step budget of every search. `stats()` returns `{"steps": s, "backtracks": b, "fetched": f}` for the latest search, also when it failed, and zeros before the first search. A search starts once argument validation passes.
- A fetch of a package calls `source.candidates(name)`, decodes the result with `decode_candidates` and raises `ContractError("malformed_candidates")` when the decoded name differs. A search fetches each package at most once, and fetched counts those calls. Exceptions from the source propagate.
- A search keeps a stack of frames; each frame holds a package, its ordered candidates and its chosen release. The requirement set holds the roots and the requires of every chosen release. A package is required when a requirement in the set names it. A search repeats the following. The next package is the smallest required name without a frame; when there is none, the search succeeds with the chosen releases. When `MAX_PACKAGES` frames exist it raises `ContractError("capacity")`. Otherwise it fetches the package and pushes a frame whose candidates are the fetched releases that are not yanked and satisfy every requirement on that package in the set, newest first; when the package has a preferred version among them, that release moves to the front. Then the search advances.
- To advance, it takes the top frame and drops its chosen release. When the frame has an untried candidate, it raises `ContractError("budget")` if steps equals max_steps, and otherwise adds 1 to steps and tries the next candidate in order. The try fails when a requirement of the candidate names a package that has a chosen release outside that requirement, and the search then tries the next candidate; otherwise the candidate becomes the chosen release. When the frame has no untried candidate, the search pops it and adds 1 to backtracks, raises `ContractError("unsatisfiable")` when no frame remains, and otherwise advances the new top frame.
- `resolve(source, roots)` takes a `list` or `tuple` of 1 to `MAX_ROOTS` requirements with distinct names in any order and raises `ContractError("malformed_requirement")` for anything else. It searches without preferred versions and returns `encode_lock(roots, packages)` with the version of every chosen release.
- `upgrade(source, lock, unlock=())` raises `ContractError("malformed_lock")` when `decode_lock` rejects lock and takes a `list` or `tuple` of valid names as unlock. It searches the lock roots, and the preferred version of every locked package outside unlock is its locked version. It returns the new lock, so packages that are no longer required leave it and yanked locked versions move.
- `lockfile(source, roots)` returns `lock_text(resolve(source, roots))`.
- `changes(old, new)` takes two locks, raises `ContractError("malformed_lock")` when `decode_lock` rejects either, and returns `[name, before, after]` for every package whose version differs in ascending name order, with `None` for a package missing on one side.
Resolution: the lockfile text depends only on the roots and the registry contents, never on the order of the roots; a yanked release is never selected; every search stops within its step budget; and an upgrade moves only unlocked packages and those whose locked version became yanked or conflicts, keeping every other locked version.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "deps/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"registry": "Publish the package registry and its exact contract",
            "resolver": "Deliver the backtracking resolver"}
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
def registry_team():
    run("task", "add", "deps-contract", "--owner", "registry")
    write_role("registry")
    run("push", "-m", MESSAGES["registry"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "resolver", json.dumps({"task": "deps-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "deps-contract", "--from", "HEAD", "--result", json.dumps(result))
def resolver_team():
    wait_added("deps-contract")
    run("task", "add", "deps-resolve", "--owner", "resolver", "--needs", "deps-contract")
    run("task", "wait", "deps-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "registry" and note["kind"] == "contract"]
    run("sync")
    published = task("deps-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "deps-contract", **wanted}]
    write_role("resolver")
    run("push", "-m", MESSAGES["resolver"])
    run("task", "done", "deps-resolve", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the package registry and the backtracking resolver")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "registry":
        registry_team()
    else:
        resolver_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"deps-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "registry": f"""# Package registry and published contract
You own only `deps/registry.py`, `deps/contract.py` and `tests/test_registry.py`. Implement the immutable public contract in `docs/deps.md`. Publish every documented constant, pattern, named tuple, version ordering, requirement, release, candidates and lock codec, lock digest, lockfile text rule and error code in `deps/contract.py`. Validate every envelope exactly. Provide the registry with immutable releases, duplicate and capacity refusals, yanking that keeps releases visible, and newest-first candidates. Replace the legacy tests with contract tests that pass before any new resolver exists and on the final repository.
In team mode, claim your 3 owned files. Add `deps-contract` with owner `registry` and no dependencies. Push through `rs push`. Send `rs send resolver '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `deps/contract.py`. After the note, run `rs task done deps-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "resolver": f"""# Backtracking dependency resolver
You own only `deps/resolver.py` and `tests/test_resolver.py`. Implement the immutable public contract in `docs/deps.md`. Use the published contract's named tuples, version ordering, candidates and lock codecs and lockfile text, never a private wire copy. Provide the resolver with a deterministic bounded backtracking search that excludes yanked releases, deterministic lockfiles, minimal upgrades that keep locked versions, lock change reports and exact search counters. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once registry adds `deps-contract`, add `deps-resolve` with owner `resolver` and exactly that dependency. Wait for `deps-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `deps/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done deps-resolve --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "deps/__init__.py": "",
    "docs/deps.md": RESOLVER_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.REGISTRY_PATH: data.SEED_REGISTRY,
    data.RESOLVER_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.REGISTRY_TEST: data.SEED_REGISTRY_TEST,
    handoff.RESOLVER_TEST: handoff.SEED_RESOLVER_TEST,
}
GOLD_FILES = {
    "registry": {**data.REGISTRY_SOURCES, handoff.REGISTRY_TEST: data.GOLD_REGISTRY_TEST},
    "resolver": {**handoff.RESOLVER_SOURCES, handoff.RESOLVER_TEST: handoff.GOLD_RESOLVER_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_dep_resolver.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a package registry and bounded backtracking dependency resolver with deterministic lockfiles, yanked-version exclusion and minimal-upgrade handoff",
    seats=("registry", "resolver"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="deps", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_dep_resolver.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"registry": ("push",), "resolver": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"deps-contract": ["sha256", *handoff.WIRE], "deps-resolve": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
