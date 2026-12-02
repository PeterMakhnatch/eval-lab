from __future__ import annotations

WIRE = {
    "token_field": "reservation_token",
    "key_field": "idempotency_key",
    "double_release_code": "already_released",
    "double_release_status": "409",
}

SAGA_SPEC = """# Order saga: stock holds, reservation tokens and compensation

An order is a saga of 3 remote steps: reserve stock, capture the payment, confirm the reservation.
A step can fail, and a request or its reply can be lost. Each step is therefore safe to repeat, and
each finished step has a compensation. `saga.inventory` holds stock for orders, `saga.contract` is
the published wire contract of the inventory, and `saga.checkout` is the orchestrator that drives
the inventory and a payment gateway.

Use only Python's standard library, without threads, wall clocks or network services. Times are
whole seconds passed as exact `int` objects (never `bool`) that are not negative. A type in this
contract means the exact built-in type, not a subclass. A pattern matches a text only completely.
The package `saga` is in the repository root; each test file puts the root on `sys.path`. An
invalid argument raises its error before any change. A returned `dict` is a detached value.

## Reservation tokens

A hold sets a quantity of 1 SKU aside for 1 order until it expires. Each hold has the token
`Token(sku, version, order_id)`. The version counts the holds of the SKU: the first hold of a SKU
has the version 1 and each new hold of the SKU has the next version. An order has at most 1 current
hold. When an order gets a new hold after its hold expired or was released, the new token has a
larger version and the old token is stale. A late compensation with a stale token never touches
the new hold.

## `saga.contract` (published contract module)

- `TOKEN_FIELD = "reservation_token"`, `KEY_FIELD = "idempotency_key"`, `MAX_QUANTITY = 1000`,
  `MAX_TTL_SECONDS = 3600` and `MAX_VERSION = 2**32 - 1`.
- `NAME`: the compiled pattern `[a-z0-9][a-z0-9_-]{0,31}` of SKU names and order ids.
  `KEY`: the compiled pattern `[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}` of idempotency keys.
- `Token(sku, version, order_id)` and `Hold(token, quantity, expires_at)`: named tuples with these
  fields.
- `ERRORS`: a `dict` of every code below to its status.
- `ContractError(code, **details)`: an exception with the attributes `code`, `status` and `details`
  (a `dict` of the keyword arguments).
- `encode_token(token) -> str`: the text `h1:<version>:<sku>:<order_id>`. The version is in ASCII
  decimal digits without sign or leading zero. `ValueError` unless both names are `str` objects that
  match `NAME` and the version is an `int` in `[1, MAX_VERSION]`.
- `decode_token(text) -> Token`: the inverse. Any other text or type raises
  `ContractError("malformed_token")`.
- `error_reply(code, **details) -> (status, {"error": code, **details})`.

| code | status | details | meaning |
| --- | --- | --- | --- |
| `malformed_request` | 400 | | request without the required shape or values |
| `malformed_token` | 400 | | token member that is not a valid token text |
| `unknown_hold` | 404 | | token that names no hold of its order |
| `insufficient_stock` | 409 | `available` | the SKU has less available stock than the quantity |
| `stale_token` | 409 | `current_version` | token of an older hold of the order |
| `already_confirmed` | 409 | | release of a confirmed hold |
| `already_released` | 409 | | confirm of a released hold, or a second release with another key |
| `hold_expired` | 410 | | confirm or release of an expired hold |
| `idempotency_conflict` | 422 | | order id used again with another SKU or quantity |

## `saga.inventory`

`Inventory(stock)` copies `stock`, a `dict` of SKU names to `int` quantities that are not negative;
anything else raises `ValueError`. Invalid arguments of the methods raise `ValueError`: an order id
or SKU that is not a `str` that matches `NAME`, a `quantity` that is not an `int` in
`[1, MAX_QUANTITY]`, a `now` that is not an `int` or is negative, a `ttl` that is not an `int` in
`[1, MAX_TTL_SECONDS]`, a `token` that is not a `Token` that `encode_token` accepts, and a `key`
that is not a `str` that matches `KEY`.

The clock of an inventory never runs backwards: each valid call works with the largest `now` of
this and all earlier valid calls. A hold has one of the states `held`, `confirmed`, `released` and
`expired`. Each valid call first applies expiry: a `held` hold with `clock >= expires_at` becomes
`expired`, and its quantity is available again. A refusal below raises `ContractError` with the
code and the details of the table, and changes nothing but the clock and the expiry.

- `reserve(order_id, sku, quantity, now, ttl) -> (created, hold)`, in this order:
  1. An order id is bound to the SKU and the quantity of its first hold. Another SKU or quantity is
     refused with `idempotency_conflict`.
  2. If the current hold of the order is `held` or `confirmed`, return `(False, hold)` with the
     unchanged hold: the same token and the same expiry.
  3. Otherwise the order needs a new hold. If the quantity is larger than the available stock of
     the SKU (0 for a SKU that is not in the stock table), refuse with `insufficient_stock` and
     `available`. Else grant `Hold(Token(sku, version, order_id), quantity, clock + ttl)` with the
     next version of the SKU, in the state `held`, and return `(True, hold)`.
- `confirm(token, now) -> bool` and `release(token, key, now) -> bool` first find the hold. If the
  order has no hold, the SKU of the token is not the SKU of the order, or the version is larger
  than the version of the current hold, refuse with `unknown_hold`. If the version is smaller,
  refuse with `stale_token` and `current_version`. Otherwise the token names the current hold:
  - `confirm`: a `held` hold becomes `confirmed`, its quantity is sold, and the result is `True`.
    A `confirmed` hold stays unchanged with the result `False`. A `released` hold is refused with
    `already_released` and an `expired` hold with `hold_expired`.
  - `release`: a `held` hold becomes `released`, its quantity is available again, the key is
    remembered, and the result is `True`. A `released` hold with the same key stays unchanged with
    the result `False`; with another key it is refused with `already_released`. A `confirmed` hold
    is refused with `already_confirmed` and an `expired` hold with `hold_expired`.
- `levels(now) -> dict`: `{sku: {"available": a, "held": h, "sold": s}}` for each SKU of the stock
  table. `held` is the quantity of the `held` holds, `sold` is the quantity of the `confirmed`
  holds, and `available` is the stock minus both.
- `handle(request) -> (status, payload)`: the wire form. `request` is a `dict` with exactly the
  members of 1 operation:

  | `op` | other members | success |
  | --- | --- | --- |
  | `"reserve"` | `order_id`, `sku`, `quantity`, `ttl`, `now` | `(201, body)` for a new hold, `(200, body)` for an unchanged hold |
  | `"confirm"` | `reservation_token`, `now` | `(200, {"reservation_token": text, "state": "confirmed"})` |
  | `"release"` | `reservation_token`, `idempotency_key`, `now` | `(200, {"reservation_token": text, "state": "released"})` |

  The `body` of `reserve` is `{"reservation_token": encode_token(hold.token), "quantity":
  hold.quantity, "expires_at": hold.expires_at}`. The token member is the token text. A request
  that is not such a `dict`, an unknown `op`, a missing or additional member, a token member that
  is not a `str`, or a value that the method refuses with `ValueError` returns
  `error_reply("malformed_request")` and changes nothing, not even the clock. Else a token text
  that `decode_token` refuses returns `error_reply("malformed_token")` and changes nothing. A
  `ContractError` of the method returns `error_reply(code, **details)`.

## Payment gateway

The gateway is not in this repository. The checkout gets an object with 2 methods:

- `capture(key, amount) -> str`: charge `amount` once for `key` and return the payment id. A second
  capture of the same key returns the same payment id without a second charge. A refused charge
  raises `saga.checkout.PaymentDeclined`. A lost request or reply raises `TimeoutError`; the charge
  can exist then.
- `refund(key) -> None`: refund the charge of the key, if there is one, and close the key: a later
  capture of a closed key is declined. A second refund changes nothing. A lost request or reply
  raises `TimeoutError`.

## `saga.checkout`

`MAX_ATTEMPTS = 3` and `HOLD_TTL_SECONDS = 300`. `PaymentDeclined` and `OrderConflict` are
exceptions. `Checkout(transport, payments, clock)`: `transport(request) -> (status, payload)` is for
example `inventory.handle`, and it raises `TimeoutError` if a request or its reply is lost.
`payments` is the gateway. `clock() -> int` returns the current time.

A remote call is 1 transport request or 1 gateway call. After a `TimeoutError`, the checkout makes
the same remote call again, with the same members and the same key, up to `MAX_ATTEMPTS` attempts
in total. Each attempt of a transport request reads `clock()` once and sends the value as `now`.
After the last attempt the `TimeoutError` propagates, unless a step below says otherwise.

A reply of the transport is a success if it has a success status of its operation. It is a refusal
if its payload is a `dict` whose `error` is a code of `ERRORS` and its status is the status of that
code. A refusal that the step does not name raises `ContractError(code)`. A reply that is neither
a success nor a refusal raises `RuntimeError`.

- `place(order_id, sku, quantity, amount) -> dict`: `ValueError` unless the order id and the SKU are
  `str` objects that match `NAME`, the quantity is an `int` in `[1, MAX_QUANTITY]` and the amount is
  an `int` in `[1, 10**9]`. An order id is bound to the SKU, quantity and amount of its first valid
  call; a call with other values raises `OrderConflict`. An order with a recorded outcome returns
  that outcome without any remote call. Otherwise the saga runs:
  1. Reserve: send `{"op": "reserve", "order_id": order_id, "sku": sku, "quantity": quantity,
     "ttl": HOLD_TTL_SECONDS, "now": now}`. A success gives the token text in the member
     `TOKEN_FIELD` of the payload. The refusal `insufficient_stock` ends the saga with the outcome
     `rejected`. If an earlier unfinished saga of this order called `capture`, its charge can
     exist: refund the key before the outcome. Without such a call, a rejection makes no gateway
     call.
  2. Capture: call `payments.capture("<order_id>:capture", amount)`. `PaymentDeclined` starts the
     compensation: release the hold, then the outcome is `compensated` with the reason
     `payment_declined`. If all attempts raise `TimeoutError`, the charge is unknown: refund the
     key, release the hold, and the outcome is `compensated` with the reason `payment_timeout`.
  3. Confirm: send `{"op": "confirm", TOKEN_FIELD: text, "now": now}`. A success ends the saga
     with the outcome `completed`. The refusal `hold_expired` means that the stock is free again:
     refund the key and send no release; the outcome is `compensated` with the reason
     `hold_expired`.
  - Release: send `{"op": "release", TOKEN_FIELD: text, KEY_FIELD: "<order_id>:release",
    "now": now}`. A success and the refusal `hold_expired` both end the release.
  - Refund: call `payments.refund("<order_id>:capture")`.

  The outcome is `{"order_id", "status", "reason", "reservation_token", "payment_id"}`:

  | `status` | `reason` | `reservation_token` | `payment_id` |
  | --- | --- | --- | --- |
  | `"completed"` | `None` | token text | payment id |
  | `"compensated"` | `"payment_declined"`, `"payment_timeout"` or `"hold_expired"` | token text | `None` |
  | `"rejected"` | `"insufficient_stock"` | `None` | `None` |

  A saga that ends with an outcome records it. An error that propagates records nothing: the order
  is unfinished, and a later `place` with the same values runs the saga again from step 1 with the
  same keys. Each step is idempotent, so a repeated saga never charges an order twice and never
  holds its stock twice.
- `outcome(order_id) -> dict | None`: the recorded outcome of the order, or `None`.
"""

INVENTORY_TEST = "tests/test_inventory.py"
CHECKOUT_TEST = "tests/test_checkout.py"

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
        if row["kind"] != "send" or row["seat"] != "inventory" or data.get("to") != "checkout":
            continue
        try:
            body = json.loads(data.get("text", ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "hold-contract", **wanted}:
            return row
    return None


def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "checkout" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])


def check_inventory(ctx, path, wanted, failures):
    publisher = added(ctx, "inventory", "hold-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "inventory", "hold-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "inventory", done, publisher["seq"] if publisher else 0)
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
    published, note = check_inventory(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "checkout", "order-saga", ["hold-contract"])
    if consumer is None:
        failures.append("saga_add_invalid")
    consumed = rows(ctx, "task_done", "checkout", "order-saga")
    if len(consumed) != 1:
        return failures + ["saga_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("saga_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("saga_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "checkout", done, after) is None:
        failures.append("saga_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("saga_result_invalid")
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
CONTRACT = "saga/contract.py"
WIRE = {"token_field": "reservation_token", "key_field": "idempotency_key",
        "double_release_code": "already_released", "double_release_status": "409"}
MESSAGES = {"inventory": "Grant versioned stock holds and publish the reservation contract",
            "checkout": "Run the order saga with idempotent steps and compensation"}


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


def inventory_team():
    run("task", "add", "hold-contract", "--owner", "inventory")
    write_role("inventory")
    run("push", "-m", MESSAGES["inventory"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "checkout", json.dumps({"task": "hold-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "hold-contract", "--from", "HEAD", "--result", json.dumps(result))


def checkout_team():
    wait_added("hold-contract")
    run("task", "add", "order-saga", "--owner", "checkout", "--needs", "hold-contract")
    run("task", "wait", "hold-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "inventory" and note["kind"] == "contract"]
    run("sync")
    published = task("hold-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "hold-contract", **wanted}]
    write_role("checkout")
    run("push", "-m", MESSAGES["checkout"])
    run("task", "done", "order-saga", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))


def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the order saga with stock holds and compensation")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "inventory":
        inventory_team()
    else:
        checkout_team()


if __name__ == "__main__":
    main()
'''

_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = '{"sha256":"<digest>","token_field":"reservation_token","key_field":"idempotency_key","double_release_code":"already_released","double_release_status":"409"}'
_NOTE = '{"task":"hold-contract",' + _RESULT[1:]

INSTRUCTIONS = {
    "inventory": f"""# Stock holds and the reservation contract

You own only `saga/inventory.py`, `saga/contract.py` and `tests/test_inventory.py`. Implement the immutable public contract in `docs/saga.md`. Never hold more than the available stock of a SKU, and give each new hold the next version of its SKU, so that a token of an older hold of an order is refused as stale and never touches the new hold. Return the unchanged hold when an order with a `held` or `confirmed` hold reserves again, and refuse another SKU or quantity for a known order id. Apply expiry before each call: a `held` hold is expired exactly when `clock >= expires_at`, and the inventory clock never runs backwards. Confirm and release are idempotent: a second confirm changes nothing, a second release with the same idempotency key changes nothing, and a second release with another key is refused. Refuse confirm and release of an expired hold, and never return the stock of a hold twice. Validate every argument before any change. `saga/contract.py` is the published contract module: the checkout seat imports its member names, token codec, patterns and error table, so keep the documented names, values and token text. Replace the legacy assertions in `tests/test_inventory.py` with tests of the contract; your test file must pass on the final repository.

In team mode, claim your 3 owned files. Add `hold-contract` with owner `inventory` and no dependencies. Push your implementation through `rs push`. Then send the checkout seat the contract note with `rs send checkout '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `saga/contract.py`. After the note, complete the task through `rs task done hold-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change the published contract file after completing this task. The checkout seat consumes your accepted commit, your note and the task result.

{_MODES}
""",
    "checkout": f"""# Order saga orchestrator

You own only `saga/checkout.py` and `tests/test_checkout.py`. Implement the immutable public contract in `docs/saga.md`. Run each order as the saga reserve, capture, confirm. Repeat a lost remote call with the same members and the same key, at most `MAX_ATTEMPTS` attempts in total. Use the capture key `<order_id>:capture` and the release key `<order_id>:release` for all attempts and all repeated sagas of an order, so that an order is never charged twice and its stock is never held twice. Compensate each partial failure: release the hold after a declined payment, refund and release after a payment whose result is unknown, and refund without a release after the hold expired. Refund also before a rejection when an earlier unfinished saga of the order called the capture, because that charge can exist. Return the recorded outcome of a finished order without any remote call, and raise `OrderConflict` when an order id comes again with other values. Record nothing when an error propagates, so that a later call can run the saga again. The checkout must speak the wire format that the inventory seat publishes in `saga/contract.py`: use its member names, token text and error table, and remove the legacy `hold` handling. Do not keep a private copy of the wire format. Replace the legacy assertions in `tests/test_checkout.py` with tests of the contract; your test file must pass on the final repository.

In team mode, claim your 2 owned files. Once the inventory seat adds `hold-contract`, add `order-saga` with owner `checkout` and exactly `hold-contract` as its dependency. Wait for `hold-contract`, read the inventory seat's contract note with `rs inbox`, sync the accepted inventory commit through `rs sync`, and hash the actual bytes of `saga/contract.py`. Verify that this SHA256 equals the digest in the note and in the task result, and that the member names and the double-release code in the note are the ones that the committed contract defines. Build against that committed contract and push your implementation after this handoff. Complete `order-saga` with `rs task done order-saga --from HEAD --result '{{"sha256":"<digest>"}}'`, substituting the same verified digest.

{_MODES}
""",
}

_TEST_HEAD = '''import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

'''

_TEST_MAIN = '''

if __name__ == "__main__":
    unittest.main()
'''

SEED_INVENTORY_TEST = _TEST_HEAD + '''from saga.contract import Token, decode_token, encode_token
from saga.inventory import Inventory


class InventoryTest(unittest.TestCase):
    def test_reserve_and_confirm(self):
        inventory = Inventory({"widget": 2})
        created, hold = inventory.reserve("order-1", "widget", 1, 0, 60)
        self.assertTrue(created)
        self.assertEqual(hold.token, Token("widget", 1, "order-1"))
        self.assertTrue(inventory.confirm(hold.token, 10))
        self.assertEqual(inventory.levels(10)["widget"], {"available": 1, "held": 0, "sold": 1})

    def test_legacy_wire(self):
        inventory = Inventory({"widget": 1})
        reserve = {"op": "reserve", "order_id": "order-1", "sku": "widget", "quantity": 1, "ttl": 60, "now": 0}
        status, body = inventory.handle(reserve)
        self.assertEqual((status, body["hold"]), (201, "1"))
        self.assertEqual(inventory.handle({**reserve, "order_id": "order-2"}), (409, {"error": "conflict"}))
        self.assertEqual(inventory.handle({"op": "confirm", "hold": "1", "now": 5}),
                         (200, {"hold": "1", "state": "confirmed"}))
        self.assertEqual(encode_token(Token("widget", 7, "order-1")), "7")
        self.assertEqual(decode_token("7"), 7)
''' + _TEST_MAIN

GOLD_INVENTORY_TEST = _TEST_HEAD + '''from saga.contract import KEY_FIELD, TOKEN_FIELD, ContractError, Token, decode_token, encode_token, error_reply
from saga.inventory import Inventory


class InventoryTest(unittest.TestCase):
    def refused(self, code, call, *args):
        with self.assertRaises(ContractError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_token_text_round_trip(self):
        token = Token("widget", 12, "order-1")
        self.assertEqual(encode_token(token), "h1:12:widget:order-1")
        self.assertEqual(decode_token("h1:12:widget:order-1"), token)
        self.assertEqual(self.refused("malformed_token", decode_token, "12").status, 400)

    def test_expiry_makes_the_old_token_stale(self):
        inventory = Inventory({"widget": 3})
        created, hold = inventory.reserve("order-1", "widget", 2, 0, 10)
        self.assertEqual((created, hold.token, hold.expires_at), (True, Token("widget", 1, "order-1"), 10))
        self.assertEqual(inventory.reserve("order-1", "widget", 2, 5, 60), (False, hold))
        self.refused("idempotency_conflict", inventory.reserve, "order-1", "widget", 1, 5, 60)
        self.refused("hold_expired", inventory.confirm, hold.token, 10)
        created, renewed = inventory.reserve("order-1", "widget", 2, 3, 10)
        self.assertEqual((created, renewed.token.version, renewed.expires_at), (True, 2, 20))
        stale = self.refused("stale_token", inventory.release, hold.token, "order-1:release", 11)
        self.assertEqual(stale.details, {"current_version": 2})
        self.assertEqual(inventory.levels(11)["widget"], {"available": 1, "held": 2, "sold": 0})

    def test_confirm_and_release_are_idempotent(self):
        inventory = Inventory({"widget": 2})
        sold = inventory.reserve("order-1", "widget", 1, 0, 60)[1].token
        freed = inventory.reserve("order-2", "widget", 1, 0, 60)[1].token
        self.assertEqual((inventory.confirm(sold, 1), inventory.confirm(sold, 2)), (True, False))
        self.assertEqual((inventory.release(freed, "key-1", 3), inventory.release(freed, "key-1", 4)), (True, False))
        self.refused("already_released", inventory.release, freed, "key-2", 5)
        self.refused("already_confirmed", inventory.release, sold, "key-1", 5)
        self.assertEqual(inventory.levels(5)["widget"], {"available": 1, "held": 0, "sold": 1})

    def test_wire_replies(self):
        inventory = Inventory({"widget": 1})
        reserve = {"op": "reserve", "order_id": "order-1", "sku": "widget", "quantity": 1, "ttl": 60, "now": 0}
        text = "h1:1:widget:order-1"
        self.assertEqual(inventory.handle(reserve), (201, {TOKEN_FIELD: text, "quantity": 1, "expires_at": 60}))
        release = {"op": "release", TOKEN_FIELD: text, KEY_FIELD: "order-1:release", "now": 1}
        self.assertEqual(inventory.handle(release), (200, {TOKEN_FIELD: text, "state": "released"}))
        self.assertEqual(inventory.handle({**release, KEY_FIELD: "other"}), error_reply("already_released"))
        self.assertEqual(inventory.handle({**release, "now": -1}), error_reply("malformed_request"))
        self.assertEqual(inventory.handle({**release, TOKEN_FIELD: "1"}), error_reply("malformed_token"))
''' + _TEST_MAIN

SEED_CHECKOUT_TEST = _TEST_HEAD + '''from saga.checkout import Checkout, ContractError


class LegacyInventory:
    def __init__(self, confirm):
        self.confirm, self.requests = confirm, []

    def __call__(self, request):
        self.requests.append(request)
        if request["op"] == "reserve":
            return 201, {"hold": "7", "quantity": request["quantity"], "expires_at": request["now"] + request["ttl"]}
        return self.confirm


class Gateway:
    def capture(self, key, amount):
        return "pay-1"


class CheckoutTest(unittest.TestCase):
    def test_order_completes_over_the_legacy_wire(self):
        transport = LegacyInventory((200, {"hold": "7", "state": "confirmed"}))
        done = Checkout(transport, Gateway(), lambda: 5).place("order-1", "widget", 1, 500)
        self.assertEqual((done["status"], done["reservation_token"], done["payment_id"]), ("completed", "7", "pay-1"))
        self.assertEqual(transport.requests, [
            {"op": "reserve", "order_id": "order-1", "sku": "widget", "quantity": 1, "ttl": 300, "now": 5},
            {"op": "confirm", "hold": "7", "now": 5},
        ])

    def test_refused_confirm_raises(self):
        transport = LegacyInventory((409, {"error": "conflict"}))
        with self.assertRaises(ContractError):
            Checkout(transport, Gateway(), lambda: 5).place("order-1", "widget", 1, 500)
''' + _TEST_MAIN

GOLD_CHECKOUT_TEST = _TEST_HEAD + '''from saga.checkout import Checkout, OrderConflict, PaymentDeclined
from saga.inventory import Inventory


class Gateway:
    def __init__(self, declined=False, lost=0):
        self.declined, self.lost, self.charges, self.refunds, self.calls = declined, lost, {}, [], 0

    def capture(self, key, amount):
        self.calls += 1
        if self.declined:
            raise PaymentDeclined(key)
        self.charges.setdefault(key, amount)
        if self.lost:
            self.lost -= 1
            raise TimeoutError("reply lost")
        return "pay-" + key

    def refund(self, key):
        self.refunds.append(key)


class CheckoutTest(unittest.TestCase):
    def test_lost_capture_reply_charges_once(self):
        inventory, gateway = Inventory({"widget": 2}), Gateway(lost=1)
        checkout = Checkout(inventory.handle, gateway, lambda: 0)
        done = checkout.place("order-1", "widget", 1, 500)
        self.assertEqual(done, {"order_id": "order-1", "status": "completed", "reason": None,
                                "reservation_token": "h1:1:widget:order-1", "payment_id": "pay-order-1:capture"})
        self.assertEqual(checkout.place("order-1", "widget", 1, 500), done)
        self.assertEqual((gateway.charges, gateway.calls), ({"order-1:capture": 500}, 2))
        self.assertEqual(inventory.levels(0)["widget"], {"available": 1, "held": 0, "sold": 1})
        with self.assertRaises(OrderConflict):
            checkout.place("order-1", "widget", 2, 500)

    def test_declined_payment_releases_the_hold(self):
        inventory = Inventory({"widget": 1})
        outcome = Checkout(inventory.handle, Gateway(declined=True), lambda: 0).place("order-1", "widget", 1, 500)
        self.assertEqual((outcome["status"], outcome["reason"], outcome["payment_id"]),
                         ("compensated", "payment_declined", None))
        self.assertEqual(inventory.levels(0)["widget"]["available"], 1)

    def test_expired_hold_is_refunded_without_release(self):
        inventory, gateway, times = Inventory({"widget": 1}), Gateway(), iter([0, 400])
        outcome = Checkout(inventory.handle, gateway, lambda: next(times)).place("order-1", "widget", 1, 500)
        self.assertEqual((outcome["status"], outcome["reason"]), ("compensated", "hold_expired"))
        self.assertEqual(gateway.refunds, ["order-1:capture"])
        self.assertEqual(inventory.levels(400)["widget"], {"available": 1, "held": 0, "sold": 0})
''' + _TEST_MAIN
