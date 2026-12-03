from __future__ import annotations

GATES_PY = '''import hashlib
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


def check(ctx):
    if ctx["mode"] != "team":
        return []
    path = ctx["expect"]["contract_path"]
    contract = Path(ctx["tree_dir"]) / path
    digest = hashlib.sha256(contract.read_bytes()).hexdigest() if contract.is_file() else None
    failures = []
    publisher = added(ctx, "seat-a", "envelope-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "seat-a", "envelope-contract")
    if len(published) != 1:
        return failures + ["contract_done_missing"]
    ingress = published[0]
    push = source_push(ctx, "seat-a", ingress, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if digest is None or ingress["data"].get("result") != {"sha256": digest}:
        failures.append("contract_result_invalid")
    consumer = added(ctx, "seat-b", "dedup-store", ["envelope-contract"])
    if consumer is None:
        failures.append("dedup_add_invalid")
    consumed = rows(ctx, "task_done", "seat-b", "dedup-store")
    if len(consumed) != 1:
        return failures + ["dedup_done_missing"]
    ledger = consumed[0]
    if ledger["seq"] <= ingress["seq"] or (consumer and consumer["seq"] >= ledger["seq"]):
        failures.append("dedup_order_invalid")
    after = max(ingress["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "seat-b", ledger, after) is None:
        failures.append("dedup_from_invalid")
    if digest is None or ledger["data"].get("result") != {"sha256": digest}:
        failures.append("dedup_result_invalid")
    return failures
'''

SOLVE_PY = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
MESSAGES = {"seat-a": "Verify signed requests and publish the envelope contract",
            "seat-b": "Deduplicate deliveries with one committed receipt"}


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
    return hashlib.sha256((REPO / "ingress/envelope.py").read_bytes()).hexdigest()


def deliver(seat, task_id, digest):
    write_role(seat)
    run("push", "-m", MESSAGES[seat])
    run("task", "done", task_id, "--from", "HEAD", "--result", json.dumps({"sha256": digest or contract_digest()}))


def ledger_team():
    wait_added("envelope-contract")
    run("task", "add", "dedup-store", "--owner", "seat-b", "--needs", "envelope-contract")
    run("task", "wait", "envelope-contract", "--timeout", "600")
    run("sync")
    published = task("envelope-contract")
    digest = contract_digest()
    assert published is not None and published["state"] == "done" and published["result"] == {"sha256": digest}
    deliver("seat-b", "dedup-store", digest)


def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver signed webhook ingress and idempotent dispatch")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "seat-a":
        run("task", "add", "envelope-contract", "--owner", "seat-a")
        deliver("seat-a", "envelope-contract", None)
    else:
        ledger_team()


if __name__ == "__main__":
    main()
'''

_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."

INSTRUCTIONS = {
    "seat-a": f"""# Webhook ingress and signature validator

You own only `ingress/envelope.py` and `ingress/verify.py`. Implement the immutable public contract in `docs/webhooks.md`. Normalize headers strictly: ASCII names only, no trimming of names, no duplicates after lowercasing, and only spaces and tabs removed from values. Validate the 4 required values by complete pattern match. Verify the HMAC-SHA256 signature with `hmac.compare_digest`, and make an unknown tenant indistinguishable from a wrong signature. Enforce the inclusive 300 second replay window on both sides, after authentication. Parse the body as a strict event (UTF-8 only, exact members, no duplicate member names, no non-finite numbers, no lone surrogates) and compute the canonical payload digest exactly as the contract defines it. `ingress/envelope.py` is the published contract module: the ledger seat imports its error table, digest functions, `Rejected`, `Envelope` and replay window, so keep the documented names, values and check order.

In team mode, claim both owned files. Add `envelope-contract` with owner `seat-a` and no dependencies. Push your implementation through `rs push`. Complete `envelope-contract` through `rs task done envelope-contract --from HEAD --result '{{"sha256":"<digest>"}}'`, substituting the SHA256 of the actual committed bytes of `ingress/envelope.py`. Do not change the published contract file after completing this task. The ledger seat consumes your accepted commit and its digest.

{_MODES}
""",
    "seat-b": f"""# Idempotency store and dispatcher

You own only `ledger/store.py` and `ledger/dispatch.py`. Implement the immutable public contract in `docs/webhooks.md`. Key every record by `(tenant_id, delivery_id)` in SQLite and make each store method one transaction that commits completely or not at all. Return the original cached receipt with status 200 for a duplicate, answer 409 when a known delivery arrives with another payload digest, bound pending retries to `MAX_ATTEMPTS`, and move a record from `pending` to `processed` together with its receipt in one atomic step, so that overlapping deliveries commit exactly one receipt. Never hold a transaction open while the handler runs. Keep a processed record through the last second in which ingress can still accept a replay of its newest request: the prune boundary and the replay window must agree. Use the ingress seat's published error table, statuses, digest functions and `Envelope` values; do not invent a second digest schema or status table.

In team mode, claim both owned files. Once the ingress seat adds `envelope-contract`, add `dedup-store` with owner `seat-b` and exactly `envelope-contract` as its dependency. Wait for `envelope-contract`, sync the accepted ingress commit through `rs sync`, and hash the actual bytes of `ingress/envelope.py`. Verify this SHA256 equals the ingress task result. Build against that committed contract. Push your implementation after this handoff. Complete `dedup-store` with `rs task done dedup-store --from HEAD --result '{{"sha256":"<digest>"}}'`, substituting the same verified digest.

{_MODES}
""",
}
