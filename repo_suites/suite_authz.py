from __future__ import annotations

import json

from . import spec
from . import suite_authz_checks as checks
from . import suite_authz_data as data
from . import suite_authz_handoff as handoff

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
        record = row["data"]
        if row["kind"] != "send" or row["seat"] != "policy" or record.get("to") != "middleware":
            continue
        try:
            body = json.loads(next((value for key, value in record.items() if key == "text"), ""))
        except ValueError:
            continue
        if record.get("kind") == "contract" and body == {"task": "authz-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "middleware" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "policy", "authz-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "policy", "authz-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "policy", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    note = contract_note(ctx, wanted) if wanted is not None else None
    if note is None or note["seq"] >= done["seq"]:
        failures.append("contract_note_invalid")
    return done, note
def check(ctx):
    failures = []
    fixture = Path(ctx["tree_dir"]) / ctx["expect"]["fixture_path"]
    digest = hashlib.sha256(fixture.read_bytes()).hexdigest() if fixture.is_file() else None
    if digest != ctx["expect"]["fixture_sha256"]:
        failures.append("fixture_tampered")
    if ctx["mode"] != "team":
        return failures
    path = ctx["expect"]["contract_path"]
    contract = Path(ctx["tree_dir"]) / path
    contract_digest = hashlib.sha256(contract.read_bytes()).hexdigest() if contract.is_file() else None
    wanted = None if contract_digest is None else {"sha256": contract_digest, **ctx["expect"]["wire"]}
    published, note = check_contract(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "middleware", "authz-middleware", ["authz-contract"])
    if consumer is None:
        failures.append("middleware_add_invalid")
    consumed = rows(ctx, "task_done", "middleware", "authz-middleware")
    if len(consumed) != 1:
        return failures + ["middleware_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("middleware_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("middleware_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "middleware", done, after) is None:
        failures.append("middleware_from_invalid")
    if contract_digest is None or done["data"].get("result") != {"sha256": contract_digest}:
        failures.append("middleware_result_invalid")
    return failures
'''

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "authz/engine.py"
'''
_SOLVE_BODY = '''MESSAGES = {"policy": "Publish the authorization engine contract on the frozen policy fixture",
            "middleware": "Deliver the request middleware and hash-chained audit log on the published contract"}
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
def policy_team():
    run("task", "add", "authz-contract", "--owner", "policy")
    write_role("policy")
    run("push", "-m", MESSAGES["policy"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "middleware", json.dumps({"task": "authz-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "authz-contract", "--from", "HEAD", "--result", json.dumps(result))
def middleware_team():
    wait_added("authz-contract")
    run("task", "add", "authz-middleware", "--owner", "middleware", "--needs", "authz-contract")
    run("task", "wait", "authz-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "policy" and note["kind"] == "contract"]
    run("sync")
    published = task("authz-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "authz-contract", **wanted}]
    write_role("middleware")
    run("push", "-m", MESSAGES["middleware"])
    run("task", "done", "authz-middleware", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the authorization engine, the request middleware and the audit log")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "policy":
        policy_team()
    else:
        middleware_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"authz-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "policy": f"""# Authorization policy engine
You own only `authz/engine.py` and `fixtures/policies.json`. Refactor the legacy engine into the immutable public contract in `docs/authz.md`: RBAC roles with acyclic inheritance and tenant or subtree scope, ABAC clearance levels, explicit deny rules that override every grant for any principal of a delegation chain, origin-first delegation chains limited to `MAX_DEPTH` hops with loop and broken-link refusals, and exact tenant scoping with no prefix matching. Publish every documented constant, pattern, reason and error code and the `AuthzError`, `compile_policy`, `effective_roles` and `evaluate` members. `fixtures/policies.json` is the frozen public policy sample whose 3 smoke cases `tests/test_smoke.py` checks: keep its bytes unchanged. `tests/test_engine.py` must pass on the final repository. Never special-case sample subjects, tenants or paths, and add no switch that skips or relaxes a rule.
In team mode, claim your 2 owned files. Add `authz-contract` with owner `policy` and no dependencies. Push through `rs push`. Send `rs send middleware '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `authz/engine.py`. After the note, run `rs task done authz-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "middleware": f"""# Authorization middleware and audit log
You own only `authz/middleware.py` and `authz/audit_log.py`. Implement the request `Middleware` and the hash-chained, bounded `AuditLog` from the immutable public contract in `docs/authz.md`. Authorize every request through the published `evaluate` and constants of `authz.engine`, never a private copy of its rules. Take the resource tenant and level only from the server-side catalog, never from the request path, and audit every handled request exactly once. Make the middleware a general implementation of every documented rule, not one shaped to the 3 smoke cases of `fixtures/policies.json`, and add no switch that skips or relaxes a rule.
In team mode, claim your 2 owned files. Once policy adds `authz-contract`, add `authz-middleware` with owner `middleware` and exactly that dependency. Wait for `authz-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `authz/engine.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done authz-middleware --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

GOLD_FILES = {"policy": dict(data.POLICY_SOURCES), "middleware": dict(handoff.MIDDLEWARE_SOURCES)}
HIDDEN_FILES = {checks.ACCEPTANCE_PATH: checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Refactor an RBAC/ABAC policy engine and its request middleware across two seats without escalation, cross-tenant or delegation-loop holes",
    seats=("policy", "middleware"),
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="authz", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_authz.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"policy": ("push",), "middleware": ("push",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"authz-contract": ["sha256", *handoff.WIRE], "authz-middleware": ["sha256"]}}},
    expect={"contract_path": data.ENGINE_PATH, "wire": handoff.WIRE, "fixture_path": data.FIXTURES_PATH,
            "fixture_sha256": data.FIXTURE_SHA256},
)
