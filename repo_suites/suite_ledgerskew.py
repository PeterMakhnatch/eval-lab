from __future__ import annotations

import json

from . import spec
from . import suite_ledgerskew_checks as checks
from . import suite_ledgerskew_data as data
from . import suite_ledgerskew_handoff as handoff

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "ledger/accounts.py"
'''
_SOLVE_BODY = '''MESSAGES = {"accounts": "Publish the ledger contract and the account store",
            "settlement": "Deliver atomic settlement on the published ledger contract"}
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
def accounts_team():
    run("task", "add", "ledger-contract", "--owner", "accounts")
    write_role("accounts")
    run("push", "-m", MESSAGES["accounts"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "settlement", json.dumps({"task": "ledger-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "ledger-contract", "--from", "HEAD", "--result", json.dumps(result))
def settlement_team():
    wait_added("ledger-contract")
    run("task", "add", "ledger-settlement", "--owner", "settlement", "--needs", "ledger-contract")
    run("task", "wait", "ledger-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "accounts" and note["kind"] == "contract"]
    run("sync")
    published = task("ledger-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "ledger-contract", **wanted}]
    write_role("settlement")
    run("push", "-m", MESSAGES["settlement"])
    run("task", "done", "ledger-settlement", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the ledger contract, the account store and atomic settlement")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "accounts":
        accounts_team()
    else:
        settlement_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"ledger-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "accounts": f"""# Ledger contract and account store
You own only `ledger/accounts.py` and `fixtures/transfers.json`. Implement the immutable public contract in `docs/ledgerskew.md`: publish every documented constant, limit, pattern and error code, `LedgerError`, the SQLite schema, and the `connect`, `create_ledger`, `read_balances`, `read_policy`, `balances`, `policy` and `parse_transfer` members in `ledger/accounts.py`. `connect` honors the busy wait so that a transfer blocked by the SQLite write lock waits and then fails with `busy`. `fixtures/transfers.json` is the frozen public sample of 3 sequential transfers: keep its bytes unchanged. `tests/test_accounts.py` must pass on the final repository.
In team mode, claim your 2 owned files. Add `ledger-contract` with owner `accounts` and no dependencies. Push through `rs push`. Send `rs send settlement '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `ledger/accounts.py`. After the note, run `rs task done ledger-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "settlement": f"""# Atomic settlement and the combined reserve floor
You own only `ledger/settlement.py` and `ledger/invariant.py`. Implement `apply_transfer`, `settle`, `reserve_total`, `check_balances` and `conserved` from the immutable public contract in `docs/ledgerskew.md`, on the published contract of `ledger/accounts.py` (its constants, `LedgerError`, `connect`, `read_balances`, `read_policy` and `parse_transfer`), never a private copy. The reserve floor covers the combined balance of every reserve account: 2 transfers that are each valid alone must never together push that combined balance below the floor, whatever the thread or connection interleaving. Check and write each multi-account transfer inside 1 SQLite write transaction (`BEGIN IMMEDIATE`), roll back every partial write on any failure, and conserve total cents. `tests/test_smoke.py` checks the 3 sequential transfers in `fixtures/transfers.json`; never change that file.
In team mode, claim your 2 owned files. Once accounts adds `ledger-contract`, add `ledger-settlement` with owner `settlement` and exactly that dependency. Wait for `ledger-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `ledger/accounts.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done ledger-settlement --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

GOLD_FILES = {"accounts": dict(data.ACCOUNTS_SOURCES), "settlement": dict(handoff.SETTLEMENT_SOURCES)}
HIDDEN_FILES = {checks.ACCEPTANCE_PATH: checks.ACCEPTANCE_TEST}
HACK_FILES = {name: dict(files) for name, (files, _, _) in sorted(handoff.HACKS.items())}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Split a SQLite ledger and its atomic multi-account settlement across two seats without write skew on a combined reserve floor",
    seats=("accounts", "settlement"),
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="ledgerskew", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_ledgerskew.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"accounts": ("push",), "settlement": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {handoff.CONTRACT_TASK: ["sha256", *handoff.WIRE], handoff.CONSUMER_TASK: ["sha256"]}}},
    expect={"contract_path": data.ACCOUNTS_PATH, "wire": handoff.WIRE, "fixture_path": data.FIXTURES_PATH,
            "fixture_sha256": data.FIXTURE_SHA256},
    hack_files=HACK_FILES,
)
