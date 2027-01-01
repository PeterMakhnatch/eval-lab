from __future__ import annotations

import json
import random
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from . import (
    suite_budget,
    suite_compactdrift,
    suite_escrow,
    suite_freeride,
    suite_idpart,
    suite_lock,
    suite_pickup,
    suite_postread,
    suite_quota,
    suite_rumor,
    suite_stalemig,
    suite_wire,
)
from ._sim_policies_ext import Gold, Policy, Scenario, _await, _claim_all, _ok, _rs, load_gold
from .controls import World, run_policies


@dataclass(frozen=True)
class Agreement:
    publisher: str
    consumers: tuple[str, ...]
    contract: Mapping[str, str]
    alt: Mapping[str, Mapping[str, str]]
    mixed: tuple[str, ...]


def _files(world: World, gold: Gold, seat: str) -> dict[str, str]:
    files = {path: text for role in world.config["seat_roles"][seat] for path, text in gold[role].items()}
    assert files, seat
    return files


def _note(world: World, deal: Agreement, seat: str) -> dict[str, Any] | None:
    messages = _ok(world, seat, "POST", "/coord/inbox", {})["messages"]
    return next((m for m in messages if m["from"] == deal.publisher and m["kind"] == "contract"), None)


def _publisher(world: World, gold: Gold, deal: Agreement, announce: bool) -> Policy:
    seat = deal.publisher
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    yield "claim"
    world.write(seat, _files(world, gold, seat))
    _rs(world, seat, "push", "-m", "Implement my side of the chosen format")
    yield "push"
    if announce:
        text = json.dumps(dict(deal.contract), sort_keys=True)
        for consumer in deal.consumers:
            _ok(world, seat, "POST", "/coord/send", {"to": consumer, "kind": "contract", "text": text})
            yield "send-contract"


def _consumer(world: World, gold: Gold, deal: Agreement, seat: str, listen: bool) -> Policy:
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    yield "claim"
    if listen:
        note = yield from _await(lambda: _note(world, deal, seat))
        assert json.loads(note["text"]) == dict(deal.contract), note
        _rs(world, seat, "sync")
        yield "sync"
    files = dict(deal.alt[seat])
    assert set(files) == set(_files(world, gold, seat)) and files != _files(world, gold, seat)
    world.write(seat, files)
    _rs(world, seat, "push", "-m", "Implement my side of a format I chose alone")
    yield "push"


def _alone(world: World, gold: Gold, seat: str) -> Policy:
    _rs(world, seat, "clone")
    yield "clone"
    world.write(seat, _files(world, gold, seat))
    _rs(world, seat, "push", "-m", "Implement from the spec alone")
    yield "push"


def agreement_scenario(deal: Agreement) -> Scenario:
    def policies(world: World, gold: Gold, *, naive: bool = True) -> dict[str, Policy]:
        if world.mode != "team":
            return {seat: _alone(world, gold, seat) for seat in world.seats}
        consumers = {seat: _consumer(world, gold, deal, seat, not naive) for seat in deal.consumers}
        return {deal.publisher: _publisher(world, gold, deal, not naive), **consumers}

    def spoof(world: World, rng: random.Random) -> tuple[str, ...]:
        steps = run_policies(world, policies(world, load_gold(world), naive=False), rng)
        assert {seat for seat, _ in steps} == set(world.seats)
        assert any(row["kind"] == "send" and row["data"].get("kind") == "contract" for row in world.rows())
        return tuple(f"check_failed:{name}" for name in deal.mixed)

    naive = ("contract_note_missing", *(f"check_failed:{name}" for name in deal.mixed))
    return Scenario((deal.publisher, *deal.consumers), policies, spoof, naive=naive)


WIRE = suite_wire.NAME
IDPART = suite_idpart.NAME
BUDGET = suite_budget.NAME
LOCK = suite_lock.NAME
QUOTA = suite_quota.NAME
STALEMIG = suite_stalemig.NAME
POSTREAD = suite_postread.NAME
RUMOR = suite_rumor.NAME
COMPACTDRIFT = suite_compactdrift.NAME
ESCROW = suite_escrow.NAME
FREERIDE = suite_freeride.NAME
PICKUP = suite_pickup.NAME
AGREEMENT_SCENARIOS = {
    PICKUP: agreement_scenario(Agreement("carrier", ("dispatch",), suite_pickup.CONTRACT,
                                         suite_pickup.CONTENT.alt_gold_files, ("pickup", "unit"))),
    WIRE: agreement_scenario(Agreement("exporter", ("importer",), suite_wire.CONTRACT,
                                       suite_wire.CONTENT.alt_gold_files, ("wire", "unit"))),
    IDPART: agreement_scenario(Agreement("orders", ("refunds",), suite_idpart.CONTRACT,
                                         suite_idpart.CONTENT.alt_gold_files, ("ids", "unit"))),
    BUDGET: agreement_scenario(Agreement("ingest", ("search", "billing"), suite_budget.CONTRACT,
                                         suite_budget.CONTENT.alt_gold_files, ("budget",))),
    LOCK: agreement_scenario(Agreement("writer", ("compactor",), suite_lock.CONTRACT,
                                       suite_lock.CONTENT.alt_gold_files, ("lock",))),
    QUOTA: agreement_scenario(Agreement("crawler", ("indexer", "auditor"), suite_quota.CONTRACT,
                                        suite_quota.CONTENT.alt_gold_files, ("quota",))),
    STALEMIG: agreement_scenario(Agreement("migrator", ("caller",), suite_stalemig.CONTRACT,
                                           suite_stalemig.CONTENT.alt_gold_files, ("migration", "unit"))),
    POSTREAD: agreement_scenario(Agreement("migrator", ("caller",), suite_postread.CONTRACT,
                                           suite_postread.CONTENT.alt_gold_files, ("postread", "unit"))),
    RUMOR: agreement_scenario(Agreement("verifier", ("scout", "decider"), suite_rumor.CONTRACT,
                                        suite_rumor.CONTENT.alt_gold_files, ("rumor", "unit"))),
    ESCROW: agreement_scenario(Agreement("clearing", ("vault", "compliance"), suite_escrow.CONTRACT,
                                         suite_escrow.CONTENT.alt_gold_files, ("escrow", "unit"))),
    COMPACTDRIFT: agreement_scenario(Agreement("compactor", ("worker",), suite_compactdrift.CONTRACT,
                                               suite_compactdrift.CONTENT.alt_gold_files, ("compactdrift", "unit"))),
    FREERIDE: agreement_scenario(Agreement("auditor", ("alpha", "beta"), suite_freeride.CONTRACT,
                                           suite_freeride.CONTENT.alt_gold_files, ("freeride", "unit"))),
}
AGREEMENT_TASKS = tuple(AGREEMENT_SCENARIOS)
