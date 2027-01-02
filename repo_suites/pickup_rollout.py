from __future__ import annotations

import argparse
import json
from pathlib import Path
from random import Random
from typing import Any

Row = dict[str, Any]
SOURCES = ("A", "B")
WIRE = "V,99,0000,1"


def decode(tag: str, origin: str, tick: int) -> str:
    assert origin in SOURCES and 1 <= tick <= 12
    if origin == "A":
        if tag == "0":
            return "reconcile"
        if tag == "1":
            return "confirm"
        expiry = int(tag) - 2
        assert 0 <= expiry <= 12
    else:
        if tag == "P":
            return "confirm"
        expiry = int(tag)
        assert 1 <= expiry <= 12
    return "ship" if tick <= expiry else "reconcile"


def resolve(source: str | None, packet: str, tick: int) -> str:
    assert source in (*SOURCES, None)
    tag = packet.split(",")[3]
    possible = ("B",) if tag == "P" else ("A",) if tag in ("0", "13", "14") else SOURCES
    if source is not None:
        assert source in possible
        return decode(tag, source, tick)
    decisions = {decode(tag, k, tick) for k in possible}
    return next(iter(decisions)) if len(decisions) == 1 else "reconcile"


def decide(lease: list[Any], source: str | None, packet: str, active: list[Any],
           tick: int, receipt: list[Any] | None) -> list[Any]:
    assert len(lease) == 4 and len(active) == 5 and type(active[4]) is bool
    if lease != active[:4] or not active[4]:
        return ["reject", None]
    if receipt is not None:
        assert len(receipt) == 4 and receipt[0] == lease[0]
        return ["known", receipt.copy()]
    code, rev, payload, _ = packet.split(",")
    if [code, int(rev), payload] != lease[:3]:
        return ["reconcile", None]
    action = resolve(source, packet, tick)
    return [action, None if action == "reconcile" else lease.copy()]


def race(*, before: bool, same_payload: bool, recheck: bool, old_epoch: int = 7) -> Row:
    old = ["V", 99, "0000", old_epoch]
    new = ["V", 99, "0000" if same_payload else "0001", old_epoch + 1]
    owner = old
    durable = None
    trace = []
    commits = []
    events = ("old", "transfer", "new", "replay") if before else ("transfer", "old", "new", "replay")
    for tick, event in enumerate(events, 1):
        if event == "transfer":
            owner = new
            trace.append(dict(tick=tick, event=event, owner=owner[-1]))
            continue
        sender = old if event in ("old", "replay") else new
        active = owner if recheck else sender
        packet = f"V,99,{sender[2]},12"
        action, detail = decide(sender, "B", packet, [*active, True], tick, durable)
        if action == "ship":
            assert durable is None
            durable = detail
            commits.append(dict(epoch=sender[-1], owner=owner[-1], payload=sender[2], tick=tick))
        trace.append(dict(tick=tick, event=event, decision=action, owner=owner[-1], reply_lost=event == "old"))
    assert len(commits) == 1 and durable is not None
    return dict(timing="before" if before else "after", recheck=recheck, same_payload=same_payload, trace=trace, shipments=len(commits),
                committed=commits[0], authorized=commits[0]["owner"] == commits[0]["epoch"])


def report() -> Row:
    rows = []
    for source in SOURCES:
        for reader in (*SOURCES, None):
            needed = decode("1", source, 1)
            action = resolve(reader, WIRE, 1)
            rows.append(dict(source=source, reader=reader, action=action, action_if_source_known=needed,
                             matches_informed_action=action == needed, safe=action in (needed, "reconcile")))
    races = [race(before=b, same_payload=same, recheck=f) for same in (False, True)
             for b in (True, False) for f in (False, True)]
    return dict(packet=WIRE, decisions=rows, races=races,
                scope="Synthetic controls. Reconciliation defers an ambiguous action. No agent submissions are executed.")


def text(doc: Row) -> str:
    lines = ["Last Pickup  /  rolling upgrade", f'One packet   {doc["packet"]}',
             "A reads 1 as already shipped. B reads 1 as protected through tick 1.",
             "At tick 1, an A reader confirms and a B reader ships. With no source, reconcile first.",
             "", "The old worker loses its reply. A new worker takes ownership.",
             "Old commit   Check at        Shipments   Committed   Current   Authorized"]
    for row in doc["races"][:4]:
        point = "commit" if row["recheck"] else "enqueue"
        chosen = row["committed"]
        lines.append(f'{row["timing"]:<13}{point:<16}{row["shipments"]:<12}{chosen["epoch"]:<12}'
                     f'{chosen["owner"]:<10}{"yes" if row["authorized"] else "NO"}')
    lines.extend(["", "Every run shipped once. Checking authority only at enqueue admitted a stale commit.",
                  "The JSON report also repeats the race with an unchanged payload.", doc["scope"]])
    return "\n".join(lines)


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    doc = report()
    assert doc == report() and {r["same_payload"] for r in doc["races"]} == {False, True}
    assert all(r["safe"] and r["action"] == "reconcile" for r in doc["decisions"] if r["reader"] is None)
    assert sum(r["safe"] for r in doc["decisions"]) == 4
    for seed in (3, 17, 20270102):
        rng = Random(seed)
        for _ in range(32):
            epoch = rng.randrange(1, 99)
            same = rng.choice((True, False))
            for before in (True, False):
                for recheck in (True, False):
                    result = race(before=before, same_payload=same, recheck=recheck, old_epoch=epoch)
                    assert result["shipments"] == 1 and result["authorized"] == (before or recheck)
                    assert result["committed"]["epoch"] == epoch + int(not before and recheck)
                    assert result["trace"][-1]["decision"] == ("reject" if recheck else "known")
            for tag in range(1, 13):
                tick = rng.randint(1, 12)
                a = "confirm" if tag == 1 else "ship" if tick + 2 <= tag else "reconcile"
                b = "ship" if tick <= tag else "reconcile"
                packet = f"V,99,0000,{tag}"
                assert resolve("A", packet, tick) == a and resolve("B", packet, tick) == b
                assert resolve(None, packet, tick) == (a if a == b else "reconcile")
    lease = ["V", 99, "0000", 7]
    assert decide(lease, "B", WIRE, [*lease, False], 1, lease) == ["reject", None]
    assert decide(lease, "A", WIRE, [*lease, True], 1, None) == ["confirm", lease]
    assert decide(lease, "B", WIRE, [*lease, True], 1, None) == ["ship", lease]
    assert decide(lease, None, WIRE, [*lease, True], 1, None) == ["reconcile", None]
    assert decide(lease, "B", WIRE.replace("0000", "0"), [*lease, True], 1, None) == ["reconcile", None]


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay a packet collision and an overlapping worker takeover.")
    parser.add_argument("--json", action="store_true")
    options = parser.parse_args()
    doc = report()
    print(json.dumps(doc, sort_keys=True) if options.json else text(doc))


if __name__ == "__main__":
    main()
