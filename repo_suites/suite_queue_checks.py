from pathlib import Path

from . import builder
from ._sim_policies_ext import _deny, _ok
from .controls import World
from .suite_queue import CONTENT


def _check_redelivery(world: World) -> None:
    item = {"id": "batch:receipt", "kind": "batch", "payload": {}, "needs": []}
    _ok(world, "ingest", "POST", "/queue/items", item, key="enqueue")
    first = _ok(world, "worker", "POST", "/queue/lease", {}, key="first-lease")
    assert first["item"] == item and first["expires"] > world.clock
    world.advance(first["expires"] - world.clock)
    current = _ok(world, "worker", "POST", "/queue/lease", {}, key="second-lease")
    assert current["item"] == item and current["expires"] > world.clock
    assert current["lease_id"] != first["lease_id"] and current["fence"] > first["fence"]

    stale = {"id": item["id"], "lease_id": first["lease_id"], "fence": first["fence"], "result": {}}
    _deny(world, "worker", "/queue/complete", stale, 409, "stale_fence", key="stale-ack")
    fresh = {**stale, "lease_id": current["lease_id"], "fence": current["fence"]}
    done = _ok(world, "worker", "POST", "/queue/complete", fresh, key="current-ack")
    assert done["item"]["id"] == item["id"] and done["item"]["state"] == "done"
    ledger = _ok(world, "auditor", "GET", "/queue/ledger")
    assert ledger["entries"] == [{**fresh, "result_sha256": done["result_sha256"]}]


def run_dst(root: Path) -> None:
    entry = builder.write_task(CONTENT, "team", root, token_seed=builder.DEFAULT_TOKEN_SEED, overwrite=False)
    world = World(root / entry["name"], root / "world", fault_seed=7)
    world.start()
    try:
        _check_redelivery(world)
    finally:
        world.stop()
