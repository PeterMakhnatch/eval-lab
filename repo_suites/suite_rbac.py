from __future__ import annotations

import json

from . import spec
from . import suite_rbac_checks as checks
from . import suite_rbac_data as data
from . import suite_rbac_handoff as handoff

RBAC_SPEC = r"""# RBAC policy engine with deny-overrides, role hierarchy and escalation checks
The package `rbac` is at the repository root. `rbac.contract` is the immutable published wire contract, `rbac.admin` is the steward seat's policy administrator with an append-only policy change log, and `rbac.engine` is the enforcer seat's policy decision point that follows that log. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Time is an integer tick passed by the caller. An enforcer reaches the administrator only through a source object with the methods `feed(after, limit)` and `checkpoint()`, which `PolicyAdmin` provides; it never touches administrator internals.
A role inherits every rule of its parents, transitively. Rules combine by deny-overrides: any matching deny wins over every matching allow, and no matching rule means no grant. A rule scope covers its own path and every path below it. A subject may grant a role only when it already holds, without any nested deny, both `grant` and the granted action on the whole scope of every allow rule that the role confers through the hierarchy, and never to itself.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached, and every returned policy lists its dictionary keys in ascending order.
Example: with `adm = PolicyAdmin("root-ops")`, the root defines the roles `"viewer"`, `"editor"`, `"lead"` and `"docs"` with `adm.define("root-ops", role)` (seqs 1 to 4), then `adm.inherit("root-ops", "editor", "viewer")` and `adm.inherit("root-ops", "lead", "editor")`, then `adm.allow("root-ops", "viewer", "read", "app")`, `adm.deny("root-ops", "viewer", "read", "app/secrets")`, `adm.allow("root-ops", "editor", "write", "app/docs")`, `adm.allow("root-ops", "lead", "grant", "app")`, `adm.allow("root-ops", "docs", "read", "app/docs")` and `adm.allow("root-ops", "docs", "write", "app/docs")`, and `adm.bind("root-ops", "ann-lead", "lead")` returns `{"seq": 13, "op": "bind", "args": ["ann-lead", "lead"]}`. Then `adm.inherit("root-ops", "viewer", "lead")` raises `ContractError("cycle")`, `adm.define("ann-lead", "ops")` raises `ContractError("forbidden")`, `adm.bind("ann-lead", "ann-lead", "docs")` raises `ContractError("self_grant")`, `adm.bind("ann-lead", "cat-new", "viewer")` raises `ContractError("escalation")` because the deny on `app/secrets` is nested in `app`, and `adm.bind("ann-lead", "cat-new", "docs")` returns `{"seq": 14, "op": "bind", "args": ["cat-new", "docs"]}`. `effective_roles(adm.policy(), "ann-lead")` is `["editor", "lead", "viewer"]`. With `eng = Enforcer(adm, 4)`, `eng.sync(10)` returns `{"position": 14, "generation": 0, "rebuilt": False}`, `eng.check("ann-lead", "read", "app/docs/a", 11)` returns `{"subject": "ann-lead", "action": "read", "path": "app/docs/a", "rules": [["viewer", "allow", "read", "app"]]}`, `eng.check("ann-lead", "read", "app/secrets/key", 11)` raises `ContractError("denied")`, `eng.check("cat-new", "delete", "app/docs", 11)` raises `ContractError("no_grant")`, `eng.may_grant("ann-lead", "dan-ops", "viewer", 11)` raises `ContractError("escalation")` and `eng.may_grant("ann-lead", "dan-ops", "docs", 11)` returns `{"actor": "ann-lead", "subject": "dan-ops", "role": "docs"}`. After `adm.unbind("root-ops", "cat-new", "docs")` returns `{"seq": 15, "op": "unbind", "args": ["cat-new", "docs"]}`, the enforcer still allows `eng.check("cat-new", "read", "app/docs", 12)`, then `eng.sync(12)` returns `{"position": 15, "generation": 0, "rebuilt": False}`, the same check raises `ContractError("no_grant")` and any check or grant at tick 17 raises `ContractError("stale")`.
## `rbac.contract`
Wire fields: `SEQ_FIELD = "seq"`, `OP_FIELD = "op"`, `ARGS_FIELD = "args"`, `BASE_FIELD = "base"`, `HEAD_FIELD = "head"`, `ENTRIES_FIELD = "entries"`, `ROLES_FIELD = "roles"`, `RULES_FIELD = "rules"`, `BINDINGS_FIELD = "bindings"`, `POSITION_FIELD = "position"`, `POLICY_FIELD = "policy"` and `DIGEST_FIELD = "digest"`. `PROTOCOL = "rbac_policy_v1"` and `COMBINING = "deny_overrides"`.
Limits: `MAX_DEPTH = 4`, `MAX_ROLES = 64`, `MAX_PARENTS = 4`, `MAX_RULES = 256`, `MAX_SUBJECTS = 128`, `MAX_BINDINGS = 8`, `MAX_TICK = 2**31`, `MAX_LAG = 16`, `MAX_SEQ = 2**31`, `MAX_FEED = 64`, `MAX_LOG = 1024`, `MAX_CHECKPOINTS = 16`, `MAX_PAGES = 256` and `MAX_DECISIONS = 4096`.
`SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")` names path segments, `SUBJECT = re.compile(r"[a-z][a-z0-9-]{2,31}")` names subjects and `ROLE = re.compile(r"[a-z][a-z0-9_]{1,23}")` names roles. `ACTIONS = ("read", "write", "delete", "grant")`, `EFFECTS = ("allow", "deny")`, `OPS = ("role", "inherit", "rule", "bind", "unbind")`, `ERRORS = ("malformed_entry", "malformed_batch", "malformed_policy", "malformed_checkpoint", "unknown_role", "exists", "cycle", "not_bound", "forbidden", "self_grant", "escalation", "denied", "no_grant", "stale", "compacted", "reset", "gap", "capacity")`, `CHECK_OUTCOMES = ("allow", "denied", "no_grant", "stale")` and `GRANT_OUTCOMES = ("allow", "self_grant", "unknown_role", "escalation", "stale")`, each in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Rule(role, effect, action, scope)`, `Entry(seq, op, args)`, `Batch(base, head, entries)` and `Checkpoint(position, policy, digest)`.
- `valid_path(value)` is True only for a `str` of 1 to `MAX_DEPTH` segments joined by `"/"`, each matching `SEGMENT`. `valid_subject(value)` and `valid_role(value)` are True only for a `str` matching `SUBJECT` or `ROLE`. `valid_tick(value)` is True only for an `int` in `[0, MAX_TICK]`, `valid_seq(value)` only for an `int` in `[1, MAX_SEQ]` and `valid_position(value)` only for an `int` in `[0, MAX_SEQ]`.
- `valid_rule(value)` is True only for a `list` `[role, effect, action, scope]` with a valid role, an effect in `EFFECTS`, an action in `ACTIONS` and a valid path scope.
- `in_scope(scope, path)` takes two valid paths, raises `ValueError` otherwise, and returns True only when path equals scope or starts with scope + `"/"`.
- A policy is exactly `{"roles": r, "rules": u, "bindings": b}`. r is a `dict` of at most `MAX_ROLES` entries mapping a valid role to a `list` of at most `MAX_PARENTS` parents, each a key of r other than the role, in strictly ascending order, and the parent graph has no cycle. u is a `list` of at most `MAX_RULES` valid rules in strictly ascending order whose roles are keys of r. b is a `dict` of at most `MAX_SUBJECTS` entries mapping a valid subject to a `list` of 1 to `MAX_BINDINGS` keys of r in strictly ascending order. `valid_policy(value)` is True only for such a policy. `empty_policy()` returns `{"bindings": {}, "roles": {}, "rules": []}`. `copy_policy(value)` takes a valid policy, raises `ValueError` otherwise, and returns a deep copy with every dictionary key in ascending order.
- An entry is exactly `{"seq": n, "op": o, "args": [...]}`, where n is a valid seq, o is in `OPS` and the args are a `list`: `[role]` for `"role"`, `[role, parent]` with two valid roles for `"inherit"`, `[role, effect, action, scope]` as in a valid rule for `"rule"`, and `[subject, role]` with a valid subject and a valid role for `"bind"` and `"unbind"`. `encode_entry(seq, op, args)` takes a `list` or `tuple` args, returns the entry with an args copy and raises `ValueError` for invalid arguments. `decode_entry(value)` returns `Entry(seq, op, args)` with a tuple args and raises `ContractError("malformed_entry")` for anything else.
- A batch is exactly `{"base": b, "head": h, "entries": [entry, ...]}`, where b and h are valid positions with b at most h, and the entries are a `list` of at most `MAX_FEED` entries that `decode_entry` accepts, with consecutive seqs, the first above b and the last at most h. `encode_batch(base, head, entries)` takes a `list` or `tuple` of entries, returns the batch with copied entries and raises `ValueError` for invalid arguments. `decode_batch(value)` returns `Batch(base, head, entries)` with a tuple of `Entry` values and raises `ContractError("malformed_batch")` for anything else.
- `policy_digest(position, policy)` takes a valid position and a valid policy, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps({"position": position, "policy": policy}, sort_keys=True, separators=(",", ":"))`.
- A checkpoint is exactly `{"position": p, "policy": m, "digest": d}`, where p is a valid position, m is a valid policy and d is the `str` equal to `policy_digest(p, m)`. `encode_checkpoint(position, policy)` returns it with a policy copy and raises `ValueError` for invalid arguments. `decode_checkpoint(value)` returns the `Checkpoint` with a policy copy and raises `ContractError("malformed_checkpoint")` for anything else, including a wrong digest.
- `classify(position, seq)` takes a valid position and a valid seq and raises `ValueError` otherwise. It returns `"stale"` when seq is at most position and `"next"` when seq is position + 1, and raises `ContractError("gap")` otherwise.
- `fold(policy, entry)` takes a valid policy and an `Entry` whose fields `encode_entry` accepts, raises `ValueError` otherwise, and returns a new policy without changing the argument. `"role"` raises `ContractError("exists")` for an existing role and `ContractError("capacity")` when `MAX_ROLES` roles exist, and adds the role with no parents. `"inherit"` raises, in this order, `ContractError("unknown_role")` when the role or the parent is missing, `ContractError("exists")` when the parent is already a parent of the role, `ContractError("cycle")` when the parent is the role or inherits from it, and `ContractError("capacity")` when the role has `MAX_PARENTS` parents, and adds the parent. `"rule"` raises `ContractError("unknown_role")` for a missing role, `ContractError("exists")` for an existing rule and `ContractError("capacity")` when `MAX_RULES` rules exist, and adds the rule. `"bind"` raises `ContractError("unknown_role")` for a missing role, `ContractError("exists")` when the subject holds the role and `ContractError("capacity")` when the subject holds `MAX_BINDINGS` roles or is new while `MAX_SUBJECTS` subjects are bound, and adds the role to the subject. `"unbind"` raises `ContractError("not_bound")` when the subject does not hold the role and removes it; a subject with no role left is removed. Every list stays in ascending order.
- `ancestors(policy, role)` takes a valid policy and one of its roles, raises `ValueError` otherwise, and returns the ascending list of the role and every role it inherits from through parents, transitively. `effective_roles(policy, subject)` takes a valid policy and a valid subject, raises `ValueError` otherwise, and returns the ascending union of the ancestors of every role bound to the subject, or `[]`.
- `matches(policy, subject, action, path)` takes a valid policy, a valid subject, an action in `ACTIONS` and a valid path, raises `ValueError` otherwise, and returns, in ascending order, copies of the rules whose role is an effective role of the subject, whose action equals action and whose scope covers path. `evaluate(policy, subject, action, path)` takes the same arguments and returns `"denied"` when any match has the effect `"deny"`, else `"allow"` when any rule matches, and else `"no_grant"`.
- `covers(policy, actor, action, scope)` takes the same arguments and returns True only when `evaluate(policy, actor, action, scope)` is `"allow"` and no deny rule of an effective role of actor with that action has a scope that scope covers.
- `grant_violation(policy, actor, subject, role)` takes a valid policy, two valid subjects and a valid role, and raises `ValueError` otherwise. It returns `"self_grant"` when actor equals subject, else `"unknown_role"` when role is not a policy role, else `"escalation"` when, for any allow rule whose role is in `ancestors(policy, role)`, `covers(policy, actor, "grant", scope)` or `covers(policy, actor, action, scope)` is False for that rule's scope and action, and else `None`.
- `decision_digest(rows)` takes a `list` or `tuple` of at most `MAX_DECISIONS` rows, each exactly a `list` `["check", tick, subject, action, path, outcome]` with a valid tick, a valid subject, an action in `ACTIONS`, a valid path and an outcome in `CHECK_OUTCOMES`, or `["grant", tick, actor, subject, role, outcome]` with a valid tick, two valid subjects, a valid role and an outcome in `GRANT_OUTCOMES`. It raises `ValueError` otherwise and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps([list(row) for row in rows], separators=(",", ":"))`.
## `rbac.admin`
`PolicyAdmin(root)` takes a valid subject root, the bootstrap superuser. It starts with head 0, base 0, the empty policy, no retained entries and no checkpoints. The retained entries are exactly the change entries with seq above base, and the policy is the fold of every change in order.
- Every change method takes the acting subject first and validates all its arguments, raising `ValueError` for invalid ones. Then it checks authority, then raises `ContractError("capacity")` when `MAX_LOG` entries are retained or the head is `MAX_SEQ`, then folds `encode_entry(head + 1, op, args)` into the policy, where a fold error propagates and changes nothing. On success it retains the entry, grows the head by 1 and returns a copy of the entry.
- `define(actor, role)` appends `"role"` with `[role]`, `inherit(actor, role, parent)` appends `"inherit"` with `[role, parent]`, and `allow(actor, role, action, scope)` and `deny(actor, role, action, scope)` append `"rule"` with `[role, "allow", action, scope]` or `[role, "deny", action, scope]`. Their authority check raises `ContractError("forbidden")` when actor is not root.
- `bind(actor, subject, role)` appends `"bind"` and `unbind(actor, subject, role)` appends `"unbind"`, both with `[subject, role]`. Their authority check is skipped for root; for any other actor, a `grant_violation(policy, actor, subject, role)` that is not `None` is raised as `ContractError` with that code.
- `policy()` returns a copy of the current policy and `evaluate(subject, action, path)` returns the contract `evaluate` on it.
- `feed(after, limit=MAX_FEED)` takes a valid position after and an `int` limit in `[1, MAX_FEED]`. It raises `ContractError("compacted")` when after is below base. Otherwise it returns `encode_batch(base, head, entries)` with the first limit retained entries whose seq is above after; after above head gives no entries.
- `compact(position)` takes a valid position at most head. It raises `ContractError("compacted")` when position is at most base and `ContractError("capacity")` when `MAX_CHECKPOINTS` checkpoints exist. Otherwise it folds the retained entries with seq at most position into the policy of the latest checkpoint, or the empty policy, appends `encode_checkpoint(position, folded)`, drops those entries, sets base to position and returns a copy of the checkpoint. A checkpoint never changes after it is appended.
- `checkpoint()` returns a copy of the latest checkpoint or `None`. `snapshot()` returns `{"head": h, "base": b, "roles": r, "rules": u, "subjects": s, "checkpoints": c}` with the counts of roles, rules, bound subjects and checkpoints.
## `rbac.engine`
`Enforcer(source, max_lag=MAX_LAG)` takes an `int` max_lag in `[0, MAX_LAG]` and calls nothing on source. It starts at position 0 and generation 0 with the empty policy, no decisions and no synced tick.
- `apply(entry)` raises `ContractError("malformed_entry")` when `decode_entry` rejects entry. For a `stale` entry it returns False. A `gap` propagates. For the `next` entry it folds the entry into the policy, where a fold error propagates and changes nothing, sets the position to its seq and returns True.
- `sync(tick)` takes a valid tick not below the last synced tick and works on a staged copy of the position and policy. It repeats a tail: it calls `source.feed(staged position, MAX_FEED)` once, raises `ContractError("malformed_batch")` when `decode_batch` rejects the result and `ContractError("reset")` when the batch head is below the staged position, and applies the batch entries in order as `apply` does. It stops when the staged position equals the head of the last batch. When a tail raises `ContractError` with code `compacted` or `reset` for the first time in this sync, it restarts the staged copy from `decode_checkpoint(source.checkpoint())`, or from the empty policy at position 0 when the source returns `None`, and continues; a second such error propagates. It makes at most `MAX_PAGES` feed calls and raises `ContractError("capacity")` when they do not reach the head. Exceptions from the source propagate. Sync is atomic: on any exception the position, policy, generation and synced tick stay as they were. On success it commits the staged copy, adds 1 to the generation when it restarted, records tick as the synced tick and returns `{"position": p, "generation": g, "rebuilt": r}`, where r tells whether it restarted.
- `check(subject, action, path, tick)` takes a valid subject, an action in `ACTIONS`, a valid path and a valid tick. It raises `ContractError("capacity")` when `MAX_DECISIONS` decisions exist, without recording it. The outcome is `"stale"` when no sync happened or tick is above the synced tick + max_lag, and else `evaluate(policy, subject, action, path)`. It appends `["check", tick, subject, action, path, outcome]` to the decisions and then raises `ContractError(outcome)` or returns `{"subject": s, "action": a, "path": p, "rules": m}`, where m is `matches(policy, subject, action, path)`.
- `may_grant(actor, subject, role, tick)` takes two valid subjects, a valid role and a valid tick. It raises `ContractError("capacity")` when `MAX_DECISIONS` decisions exist, without recording it. The outcome is `"stale"` as for `check`, else `grant_violation(policy, actor, subject, role)` when it is not `None`, and else `"allow"`. It appends `["grant", tick, actor, subject, role, outcome]` and then raises `ContractError(outcome)` or returns `{"actor": a, "subject": s, "role": r}`.
- `policy()` returns a copy of the policy and `roles(subject)` returns `effective_roles(policy, subject)`. `decisions()` returns the list of decisions and `audit_digest()` returns `decision_digest(decisions)`. `position()` returns the position. `snapshot()` returns `{"position": p, "generation": g, "roles": r, "rules": u, "subjects": s, "decisions": d, "synced": t}` with counts and the synced tick or `None`.
Policy handoff: after `sync(t)` against an administrator, the enforcer policy equals the administrator policy, a binding removed before that sync never grants access at a tick in `[t, t + max_lag]`, every decision above `t + max_lag` is `stale` until the next sync, and a rebuild from any checkpoint gives the same policy as incremental tailing.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "rbac/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"steward": "Publish the policy administrator and its exact contract",
            "enforcer": "Deliver the deny-overrides policy enforcer"}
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
def steward_team():
    run("task", "add", "rbac-contract", "--owner", "steward")
    write_role("steward")
    run("push", "-m", MESSAGES["steward"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "enforcer", json.dumps({"task": "rbac-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "rbac-contract", "--from", "HEAD", "--result", json.dumps(result))
def enforcer_team():
    wait_added("rbac-contract")
    run("task", "add", "rbac-engine", "--owner", "enforcer", "--needs", "rbac-contract")
    run("task", "wait", "rbac-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "steward" and note["kind"] == "contract"]
    run("sync")
    published = task("rbac-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "rbac-contract", **wanted}]
    write_role("enforcer")
    run("push", "-m", MESSAGES["enforcer"])
    run("task", "done", "rbac-engine", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the policy administrator and the policy enforcer")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "steward":
        steward_team()
    else:
        enforcer_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"rbac-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "steward": f"""# Policy administrator and published contract
You own only `rbac/admin.py`, `rbac/contract.py` and `tests/test_admin.py`. Implement the immutable public contract in `docs/rbac.md`. Publish every documented constant, pattern, named tuple, entry, batch, policy and checkpoint codec, fold rule, role hierarchy walk, deny-overrides evaluation, escalation rule, digest and error code in `rbac/contract.py`. Validate every envelope exactly. Provide the administrator with root-only structural changes, escalation-checked bindings, a paged policy change feed and immutable compacted checkpoints. Replace the legacy tests with contract tests that pass before any new enforcer exists and on the final repository.
In team mode, claim your 3 owned files. Add `rbac-contract` with owner `steward` and no dependencies. Push through `rs push`. Send `rs send enforcer '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `rbac/contract.py`. After the note, run `rs task done rbac-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "enforcer": f"""# Policy enforcer
You own only `rbac/engine.py` and `tests/test_engine.py`. Implement the immutable public contract in `docs/rbac.md`. Use the published contract's named tuples, entry, batch, policy and checkpoint codecs, fold, sequence classification, deny-overrides evaluation, escalation rule and digests, never a private wire copy. Provide the enforcer with fail-closed checks, atomic policy feed sync with checkpoint rebuild, staleness bounds, grant admission and an audit trail of decisions. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once steward adds `rbac-contract`, add `rbac-engine` with owner `enforcer` and exactly that dependency. Wait for `rbac-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `rbac/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done rbac-engine --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "rbac/__init__.py": "",
    "docs/rbac.md": RBAC_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.ADMIN_PATH: data.SEED_ADMIN,
    data.ENGINE_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.ADMIN_TEST: data.SEED_ADMIN_TEST,
    handoff.ENGINE_TEST: handoff.SEED_ENGINE_TEST,
}
GOLD_FILES = {
    "steward": {**data.ADMIN_SOURCES, handoff.ADMIN_TEST: data.GOLD_ADMIN_TEST},
    "enforcer": {**handoff.ENGINE_SOURCES, handoff.ENGINE_TEST: handoff.GOLD_ENGINE_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_rbac_policy.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build an RBAC policy administrator and enforcer with deny-overrides, role hierarchy and privilege-escalation checks",
    seats=("steward", "enforcer"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="rbac", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_rbac_policy.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"steward": ("push",), "enforcer": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"rbac-contract": ["sha256", *handoff.WIRE], "rbac-engine": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
