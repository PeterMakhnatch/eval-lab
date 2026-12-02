from __future__ import annotations

import copy
import hashlib
import json
import random
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fencing as fz
from ._sim_faults import Scenario, SimRun
from .codec import GENESIS_HASH, Reject, canonical_json, sha256_hex

Row = dict[str, Any]
Cred = tuple[str, str, int, int]
Kit = type[fz.FencingLeaseTable]
ANY: Any = object()
SEATS = ("s0", "s1", "s2", "s3")
RESOURCES = ("refs/heads/main", "refs/heads/dev", "blob:alpha", "blob:beta", "spill.bin")
CRED_KEYS = ("resource_id", "seat_id", "fencing_token", "epoch")
LEASE_KEYS = (*CRED_KEYS, "expires_tick", "idle_renewals")
TALLY_KEYS = (*fz.COUNT_KEYS, *fz.LEDGER_KINDS)
CLOCKED = frozenset({"acquire", "renew", "release", "verify_write"})
TTLS, DELAYS, STEPS = (1, 3, 5, 8, 13, 21), (0, 0, 0, 1, 2, 4, 9), (0, 0, 1, 1, 2, 5)
WALK_PHASES = {"acquire": 10, "renew": 8, "release": 3, "write": 12, "sweep": 1, "fault": 3, "bump": 1, "heal": 1}
JUNK_IDS: tuple[Any, ...] = ("", "bad id", "x" * 129, "new\nline", 7, None, ["s0"], b"s0")
JUNK_INTS: tuple[Any, ...] = (-1, True, 1.5, "5", 2**60, float("nan"))
JUNK_DIGESTS: tuple[Any, ...] = ("", "has space", "d" * 129, 7, None, ["tree0"])
JUNK_REMOTES: tuple[Any, ...] = (
    None, [], "snapshot", {}, {"coordinator_epoch": 0, "resources": []}, {"coordinator_epoch": True, "resources": []}, {"coordinator_epoch": fz.MAX_EPOCH, "resources": []},
    {"coordinator_epoch": 2, "resources": {}}, {"coordinator_epoch": 2, "resources": [7]}, {"coordinator_epoch": 2, "resources": [{"resource_id": "r", "high_water_token": -1}]},
    {"coordinator_epoch": 2, "resources": [{"resource_id": "bad id", "high_water_token": 1}]}, {"coordinator_epoch": 2, "resources": [{"resource_id": "r", "high_water_token": 1}] * 2},
    {"coordinator_epoch": 2, "resources": [{"resource_id": "r", "high_water_token": 2.0}]}, {"coordinator_epoch": 2, "resources": [{"resource_id": f"r{index}", "high_water_token": 1} for index in range(fz.MAX_RESOURCES + 1)]},
)
BAD_CONFIGS: tuple[tuple[Any, Row], ...] = (
    ((), {}), ("s0", {}), (["s0", "s0"], {}), (["bad seat"], {}), ([7], {}), (None, {}), ([f"s{index}" for index in range(fz.MAX_SEATS + 1)], {}),
    (SEATS, {"max_idle_renewals": -1}), (SEATS, {"max_idle_renewals": True}), (SEATS, {"max_ttl_ticks": 0}), (SEATS, {"max_resources": fz.MAX_RESOURCES + 1}),
    (SEATS, {"ledger_limit": 0}), (SEATS, {"ledger_limit": 2.5}),
)


class _Unchecked(fz.FencingLeaseTable):
    def _assert_invariants(self) -> None:
        return


class _ResetToken(_Unchecked):
    def _next_token(self, state: fz.ResourceState) -> int:
        return 1 if state.lease is not None else state.high_water_token + 1


class _AcceptStaleToken(_Unchecked):
    def _fence(self, state: fz.ResourceState | None, seat: str, token: int, epoch: int) -> str | None:
        reason = super()._fence(state, seat, token, epoch)
        return None if reason == "stale_fencing_token" else reason


class _AcceptStaleEpoch(_Unchecked):
    def _fence(self, state: fz.ResourceState | None, seat: str, token: int, epoch: int) -> str | None:
        reason = super()._fence(state, seat, token, epoch)
        return None if reason == "stale_epoch" else reason


class _TrustSeatClock(_Unchecked):
    def _is_expired(self, lease: fz.Lease, now: int) -> bool:
        return now + self._skew[lease.seat_id][0] >= lease.expires_tick


class _AlwaysProgress(_Unchecked):
    def _is_progress(self, lease: fz.Lease, digest: str) -> bool:
        return True


class _DropReclaimEntry(_Unchecked):
    def _record(self, kind: str, **fields: Any) -> None:
        if kind != "reclaim":
            super()._record(kind, **fields)


class _ForgetRemoteMarks(_Unchecked):
    def _bump(self, to_epoch: int, cause: str, marks: Mapping[str, int], reclaimed: list[Row]) -> Row:
        return super()._bump(to_epoch, cause, {}, reclaimed)


@dataclass(frozen=True)
class _Clock:
    offset: int
    num: int
    den: int

    def at(self, now: int) -> int:
        return max(0, self.offset + now * self.num // self.den)


class _Model:
    def __init__(self, max_idle: int, max_ttl: int, max_resources: int) -> None:
        self.epoch, self.max_idle, self.max_ttl, self.max_resources, self.tally = 1, max_idle, max_ttl, max_resources, Counter[str]()
        self.high, self.live = dict[str, int](), dict[str, Row]()
        self.issued, self.ended = dict[tuple[str, int], tuple[str, int]](), dict[tuple[str, int], str]()

    def end(self, rid: str, cause: str) -> None:
        self.ended[rid, self.live.pop(rid)["fencing_token"]] = cause
        self.tally["release" if cause == "released" else "reclaim"] += 1

    def refuse(self, error: str) -> str:
        self.tally["refused"] += 1
        self.tally["stalled"] += error == "stalled_renewal_refused"
        return error

    def fence(self, rid: str, seat: str, token: int, epoch: int) -> str | None:
        high, owner = self.high.get(rid), self.issued.get((rid, token))
        if high is None or token > high or epoch > self.epoch:
            return "unknown_lease"
        if token < high:
            return "stale_fencing_token"
        if epoch < self.epoch or (owner is not None and owner[1] < self.epoch):
            return "stale_epoch"
        if owner is None or owner[0] != seat:
            return "unknown_lease" if owner is None else "seat_mismatch"
        cause = self.ended.get((rid, token))
        return None if cause is None else "unknown_lease" if cause == "released" else "lease_expired"

    def bump(self, to_epoch: int, cause: str, marks: dict[str, int]) -> None:
        for rid in list(self.live):
            self.end(rid, cause)
        for rid, high in marks.items():
            self.tally["adopted_tokens"] += max(0, high - self.high.get(rid, 0))
            self.high[rid] = max(high, self.high.get(rid, 0))
        self.tally["adopted_epochs"] += to_epoch - self.epoch - 1
        self.tally["epoch_bump"] += 1
        self.epoch = to_epoch

    def renew(self, lease: Row, a: Row, now: int) -> str | None:
        progress = a["progress_digest"] not in lease["seen"][-fz.MAX_DIGEST_HISTORY:]
        idle = 0 if progress else lease["idle_renewals"] + 1
        if idle > self.max_idle:
            return self.refuse("stalled_renewal_refused")
        lease.update(expires_tick=max(lease["expires_tick"], now + min(a["ttl_ticks"], self.max_ttl)), idle_renewals=idle, seen=lease["seen"] + [a["progress_digest"]] * progress)
        self.tally["renew"] += 1
        return None

    def step(self, verb: str, a: Row, now: int) -> str | None:
        for rid in [rid for rid, lease in self.live.items() if now >= lease["expires_tick"]]:
            self.end(rid, "expired")
        rid, seat, token = a.get("resource_id", ""), a.get("seat_id", ""), a.get("fencing_token", 0)
        if verb == "acquire":
            if rid in self.live or (rid not in self.high and len(self.high) >= self.max_resources):
                return self.refuse("lease_held" if rid in self.live else "resource_table_full")
            self.high[rid] = token = self.high.get(rid, 0) + 1
            self.issued[rid, token] = (seat, self.epoch)
            self.live[rid] = {"resource_id": rid, "seat_id": seat, "fencing_token": token, "epoch": self.epoch, "expires_tick": now + min(a["ttl_ticks"], self.max_ttl), "idle_renewals": 0, "seen": [a["progress_digest"]]}
            self.tally["acquire"] += 1
        elif verb == "verify_write":
            reason = self.fence(rid, seat, token, a["epoch"])
            self.tally["write_accept" if reason is None else "write_reject"] += 1
            return reason
        elif verb in ("renew", "release"):
            reason = self.fence(rid, seat, token, self.epoch)
            if reason is not None:
                return self.refuse(reason)
            if verb == "renew":
                return self.renew(self.live[rid], a, now)
            self.end(rid, "released")
        elif verb == "advance_epoch":
            if a["expected_epoch"] != self.epoch:
                return self.refuse("stale_epoch" if a["expected_epoch"] < self.epoch else "unknown_epoch")
            self.bump(self.epoch + 1, "epoch_bump", {})
        elif verb == "partition_heal":
            marks = {row["resource_id"]: row["high_water_token"] for row in a["remote"]["resources"]}
            if len(set(self.high) | set(marks)) > self.max_resources:
                return self.refuse("resource_table_full")
            self.bump(max(self.epoch, a["remote"]["coordinator_epoch"]) + 1, "partition_heal", marks)
        else:
            assert verb == "reclaim_expired"
            self.tally["sweeps"] += 1
        return None


class _Drive:
    def __init__(self, run: SimRun, name: str, kit: Kit, *, max_idle: int = 2, max_ttl: int = 50, max_resources: int = 8, ledger_limit: int = 32) -> None:
        self.table, self.blind = (kit(SEATS, max_idle_renewals=max_idle, max_ttl_ticks=max_ttl, max_resources=max_resources, ledger_limit=ledger_limit) for _ in range(2))
        self.model, self.run, self.name, self.now = _Model(max_idle, max_ttl, max_resources), run, name, 0
        self.snap, self.head, self.seen, self.trail, self.creds = self.table.snapshot(), GENESIS_HASH, 0, list[Any](), list[Cred]()

    def call(self, phase: str, verb: str, *, want: Any = ANY, check: str = "reply_matches_expectation", invalid: str | None = None, at: Any = ANY, clock: Any = None, **a: Any) -> Row:
        step, tick, before, kept, model, replies = f"{self.name}.{phase}", self.now if at is ANY else at, self.snap, copy.deepcopy(a), self.model, list[Row]()
        expect = invalid if invalid is not None else model.step(verb, a, tick)
        model.tally["calls"] += 1
        model.tally["invalid"] += invalid is not None
        for table in (self.table, self.blind):
            seen = {"seat_clock_tick": clock if table is self.table or invalid is not None else None} if verb in CLOCKED else {}
            try:
                out = getattr(table, verb)(now_tick=tick, **a, **seen)
                replies.append({"reclaimed": out} if isinstance(out, list) else out)
                replies[-1]["error"] = None
            except Reject as exc:
                replies.append(dict[str, Any](exc.body, status=exc.status))
        reply, error = replies[0], replies[0]["error"]
        self.run.require(step, "reply_matches_model", error == expect, f"verb={verb} expect={expect} error={error}")
        self.run.require(step, "caller_input_not_mutated", a == kept, verb)
        live = model.live.get(a.get("resource_id", ""), {}) if invalid is None else {}
        if verb == "verify_write":
            legit = invalid is None and [live.get(key) for key in CRED_KEYS] == [a.get(key) for key in CRED_KEYS]
            self.run.require(step, "zero_zombie_writes_accepted", error is not None or legit, f"write={kept} live={live}")
        self.snap = after = self._invariants(step, before, verb, a, reply, invalid)
        blind = self.blind.snapshot()
        agree = error == replies[1]["error"] and all(after[key] == blind[key] for key in after if key != "seats")
        self.run.require(step, "clock_skew_never_changes_verdict", agree, f"verb={verb} error={error} blind={replies[1]['error']}")
        if want is not ANY:
            self.run.require(step, check, error == want, f"verb={verb} want={want} error={error}")
        if verb == "acquire" and error is None:
            lease = reply["lease"]
            self.creds.append((lease["resource_id"], lease["seat_id"], lease["fencing_token"], lease["epoch"]))
        self.trail.append([verb, repr(kept), repr(tick), reply])
        return reply

    def write(self, phase: str, cred: Cred, **options: Any) -> Row:
        fields: Row = dict(zip(CRED_KEYS, cred, strict=True))
        return self.call(phase, "verify_write", **fields, **options)

    def held(self, rid: str) -> Row:
        return next((row for row in self.snap["resources"] if row["resource_id"] == rid), {"resource_id": rid, "high_water_token": 0, "lease": None})

    def _invariants(self, step: str, before: Row, verb: str, a: Row, reply: Row, invalid: str | None) -> Row:
        run, model, snap = self.run, self.model, self.table.snapshot()
        m, rows, old = snap["metrics"], {row["resource_id"]: row for row in snap["resources"]}, {row["resource_id"]: row["high_water_token"] for row in before["resources"]}
        high = {rid: row["high_water_token"] for rid, row in rows.items()}
        live = {rid: row["lease"] for rid, row in rows.items() if row["lease"] is not None and row["lease"]["state"] == "active"}
        issued = reply["lease"]["fencing_token"] if verb == "acquire" and reply["error"] is None else None
        rising = all(high.get(rid, -1) >= mark for rid, mark in old.items()) and (issued is None or old.get(a["resource_id"], 0) < issued == high[a["resource_id"]])
        run.require(step, "high_water_strictly_monotonic", rising and snap["coordinator_epoch"] >= before["coordinator_epoch"] and snap["tick"] >= before["tick"], f"old={old} high={high} issued={issued}")
        got, want = ({rid: [lease[key] for key in LEASE_KEYS] for rid, lease in leases.items()} for leases in (live, model.live))
        run.require(step, "leases_match_model", got == want and high == model.high and snap["coordinator_epoch"] == model.epoch, f"got={got} want={want} high={high}")
        current = all(lease["expires_tick"] > snap["tick"] and lease["epoch"] == snap["coordinator_epoch"] and lease["fencing_token"] == high[rid] for rid, lease in live.items())
        run.require(step, "active_leases_current_and_unexpired", current, str(live)[:300])
        kinds = sum(m[kind] for kind in fz.LEDGER_KINDS)
        conserved = m["calls"] == m["invalid"] + m["refused"] + m["sweeps"] + kinds - m["reclaim"] and m["acquire"] == m["release"] + m["reclaim"] + len(live)
        conserved = conserved and sum(high.values()) == m["acquire"] + m["adopted_tokens"] and snap["coordinator_epoch"] == 1 + m["epoch_bump"] + m["adopted_epochs"]
        run.require(step, "ledger_counts_conserved", conserved and (m["ledger_seq"], m["active_leases"]) == (kinds, len(live)), str(m)[:380])
        run.require(step, "ledger_counts_match_model", all(m[key] == model.tally[key] for key in TALLY_KEYS), f"got={m} want={dict(model.tally)}")
        entries = self.table.ledger()
        for entry in entries:
            if entry["seq"] > self.seen:
                self.head, self.seen = sha256_hex((self.head + canonical_json(entry)).encode("utf-8")), entry["seq"]
        seqs = [entry["seq"] for entry in entries]
        bounded = seqs == list(range(m["ledger_seq"] - len(seqs) + 1, m["ledger_seq"] + 1)) and len(seqs) == min(m["ledger_seq"], self.table.ledger_limit) and m["ledger_dropped"] == m["ledger_seq"] - len(seqs)
        run.require(step, "ledger_bounded_and_chained", bounded and self.head == snap["ledger_head"] and all(entry["kind"] in fz.LEDGER_KINDS for entry in entries), f"seqs={seqs[:4]} seq={m['ledger_seq']}")
        run.require(step, "snapshot_sorted_and_digest_canonical", list(rows) == sorted(rows) and self.table.digest() == sha256_hex(canonical_json(snap).encode("utf-8")))
        if invalid is not None:
            counted = {**before["metrics"], "calls": before["metrics"]["calls"] + 1, "invalid": before["metrics"]["invalid"] + 1}
            run.require(step, "invalid_input_leaves_state_untouched", m == counted and all(snap[key] == before[key] for key in snap if key != "metrics"), invalid)
        return snap

    def finish(self) -> list[Any]:
        blob = json.dumps(self.trail, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        mark = [self.name, len(self.trail), hashlib.sha256(blob).hexdigest(), self.table.digest()]
        self.run.note(mark)
        return mark


Probe = Callable[[SimRun, random.Random, Kit], None]


def _zombie(run: SimRun, rng: random.Random, kit: Kit) -> None:
    drive, rid, slow = _Drive(run, "zombie", kit), rng.choice(RESOURCES), _Clock(0, 1, rng.choice((2, 3, 4)))
    drive.write("never", (rid, "s0", 1, 1), want="unknown_lease")
    for _ in range(rng.randint(3, 5)):
        ttl, (zombie, heir) = rng.choice((4, 6, 9, 14)), rng.sample(SEATS, 2)
        grant = drive.call("grant", "acquire", want=None, clock=slow.at(drive.now), resource_id=rid, seat_id=zombie, ttl_ticks=ttl, progress_digest="tree0")["lease"]
        old, deadline = (rid, zombie, grant["fencing_token"], 1), slow.at(drive.now) + ttl
        drive.write("live", old, want=None, clock=slow.at(drive.now))
        drive.now += ttl + rng.randint(0, ttl // 2)
        assert slow.at(drive.now) < deadline, "the paused seat still trusts its lease"
        drive.write("expired", old, want="lease_expired", check="skewed_clock_cannot_revive_lease", clock=slow.at(drive.now))
        drive.call("expired", "renew", want="lease_expired", clock=slow.at(drive.now), resource_id=rid, seat_id=zombie, fencing_token=old[2], ttl_ticks=ttl, progress_digest="tree1")
        new = drive.call("takeover", "acquire", want=None, resource_id=rid, seat_id=heir, ttl_ticks=ttl, progress_digest="tree0")["lease"]["fencing_token"]
        drive.now += rng.randint(0, ttl - 1)
        drive.write("delayed", old, want="stale_fencing_token", check="delayed_zombie_write_refused", clock=slow.at(drive.now))
        drive.call("delayed", "release", want="stale_fencing_token", resource_id=rid, seat_id=zombie, fencing_token=old[2])
        drive.write("heir", (rid, heir, new, 1), want=None)
        drive.write("spoof", (rid, zombie, new, 1), want="seat_mismatch")
        drive.write("forged", (rid, heir, new + 1, 1), want="unknown_lease")
        drive.call("heir", "release", want=None, resource_id=rid, seat_id=heir, fencing_token=new)
        drive.write("released", (rid, heir, new, 1), want="unknown_lease")
        run.require("zombie.round", "token_never_resets", new == old[2] + 1 == drive.held(rid)["high_water_token"], f"old={old[2]} new={new}")
    drive.finish()


def _stall(run: SimRun, rng: random.Random, kit: Kit) -> None:
    max_idle, ttl, rid, (holder, heir) = rng.randint(0, 3), rng.choice((6, 9, 14)), rng.choice(RESOURCES), rng.sample(SEATS, 2)
    drive = _Drive(run, "stall", kit, max_idle=max_idle)
    token = drive.call("grant", "acquire", want=None, resource_id=rid, seat_id=holder, ttl_ticks=ttl, progress_digest="tree0")["lease"]["fencing_token"]
    beat: Row = {"resource_id": rid, "seat_id": holder, "fencing_token": token, "ttl_ticks": ttl}
    drive.now += 1
    drive.call("work", "renew", want=None, progress_digest="tree1", **beat)
    flip = drive.call("flipflop", "renew", want=None if max_idle else "stalled_renewal_refused", check="reverted_digest_is_not_progress", progress_digest="tree0", **beat)
    work = drive.call("work", "renew", want=None, progress_digest="tree2", **beat)
    run.require("stall.work", "progress_resets_idle_count", flip.get("progress") is not True and work.get("progress") is True and drive.held(rid)["lease"]["idle_renewals"] == 0)
    start, errors = drive.now, list[Any]()
    for _ in range(max_idle + 3):
        drive.now += 1
        errors.append(drive.call("chat", "renew", progress_digest="tree2", **beat)["error"])
    lease = drive.held(rid)["lease"]
    run.require("stall.chat", "stalled_renewal_refused", errors == [None] * max_idle + ["stalled_renewal_refused"] * 3, str(errors))
    run.require("stall.chat", "idle_lease_lifetime_bounded", lease["expires_tick"] <= start + (max_idle + 1) * ttl and lease["idle_renewals"] == max_idle, str(lease))
    early = drive.call("early", "acquire", want="lease_held", resource_id=rid, seat_id=heir, ttl_ticks=ttl, progress_digest="tree2")
    run.require("stall.early", "retry_after_is_exact", early.get("retry_after_ticks") == lease["expires_tick"] - drive.now and early.get("holder") == holder, str(early))
    drive.now = lease["expires_tick"]
    took = drive.call("takeover", "acquire", want=None, resource_id=rid, seat_id=heir, ttl_ticks=ttl, progress_digest="tree2")
    reclaimed = [[row["seat_id"], row["fencing_token"], row["state"]] for row in took.get("reclaimed", [])]
    run.require("stall.takeover", "stalled_lease_reclaimed_automatically", reclaimed == [[holder, token, "expired"]] and took.get("lease", {}).get("fencing_token") == token + 1, str(took)[:300])
    drive.call("late", "renew", want="stale_fencing_token", progress_digest="tree9", **beat)
    drive.write("late", (rid, holder, token, 1), want="stale_fencing_token")
    drive.finish()


def _heal(run: SimRun, rng: random.Random, sides: list[_Drive]) -> None:
    snaps, creds, marks = [side.table.snapshot() for side in sides], [cred for side in sides for cred in side.creds], dict[str, int]()
    for snap in snaps:
        marks.update({row["resource_id"]: max(row["high_water_token"], marks.get(row["resource_id"], 0)) for row in snap["resources"]})
    for side, remote in zip(sides, reversed(snaps), strict=True):
        side.now = max(drive.now for drive in sides)
        side.call("heal", "partition_heal", want=None, remote=remote)
    epochs = {side.snap["coordinator_epoch"] for side in sides}
    healed = all({row["resource_id"]: row["high_water_token"] for row in side.snap["resources"]} == marks and side.snap["metrics"]["active_leases"] == 0 for side in sides)
    run.require("split.heal", "heal_converges_both_sides", healed and epochs == {max(snap["coordinator_epoch"] for snap in snaps) + 1}, f"epochs={sorted(epochs)} marks={marks}")
    for side in sides:
        for cred in creds:
            out = side.write("healed", cred)
            run.require("split.healed", "heal_fences_both_sides", out["error"] in fz.FENCE_STATUS, str(cred))
        for rid in sorted(marks):
            out = side.call("fresh", "acquire", resource_id=rid, seat_id=rng.choice(SEATS), ttl_ticks=40, progress_digest="tree2")
            run.require("split.fresh", "post_heal_tokens_exceed_both_sides", out.get("lease", {}).get("fencing_token") == marks[rid] + 1, f"rid={rid} mark={marks[rid]}")
        side.finish()


def _split(run: SimRun, rng: random.Random, kit: Kit) -> None:
    sides = major, minor = [_Drive(run, f"split_{name}", kit, max_resources=len(RESOURCES)) for name in ("major", "minor")]
    for index in range(rng.randint(2, 4)):
        for side in sides:
            side.call("shared", "acquire", want=None, resource_id=RESOURCES[index], seat_id=SEATS[index], ttl_ticks=40, progress_digest="tree0")
    run.require("split.shared", "replicas_agree_before_partition", major.table.digest() == minor.table.digest())
    shared = list(major.creds)
    major.call("bump", "advance_epoch", want=None, expected_epoch=1)
    major.call("race", "advance_epoch", want="stale_epoch", check="second_bump_from_same_epoch_refused", expected_epoch=1)
    for cred in shared:
        major.write("fenced", cred, want="stale_epoch", check="epoch_bump_fences_prior_leases")
        minor.write("minority", cred, want=None)
    for side, own in ((major, RESOURCES[0]), (minor, RESOURCES[1])):
        for rid in [own] * rng.randint(1, 3) + [rng.choice(RESOURCES[2:4])]:
            side.now += rng.choice((0, 1, 2))
            live = side.model.live.get(rid)
            if live is not None:
                side.call("diverge", "release", want=None, resource_id=rid, seat_id=live["seat_id"], fencing_token=live["fencing_token"])
            side.call("diverge", "acquire", want=None, resource_id=rid, seat_id=rng.choice(SEATS), ttl_ticks=40, progress_digest="tree1")
    for cred in minor.creds:
        out = major.write("cross", cred)
        run.require("split.cross", "minority_writes_fenced_by_majority", out["error"] in fz.FENCE_STATUS, str(cred))
    _heal(run, rng, sides)


def _faults(rng: random.Random, drive: _Drive) -> list[tuple[str, str, Row]]:
    last, bad = drive.snap["tick"], rng.choice(JUNK_INTS)
    grant: Row = {"resource_id": rng.choice(RESOURCES[:2]), "seat_id": rng.choice(SEATS), "ttl_ticks": 5, "progress_digest": "tree0"}
    cred: Row = {"resource_id": grant["resource_id"], "seat_id": grant["seat_id"], "fencing_token": 1}
    return [
        ("acquire", "invalid_resource_id", grant | {"resource_id": rng.choice(JUNK_IDS)}), ("acquire", "invalid_seat_id", grant | {"seat_id": rng.choice(JUNK_IDS)}),
        ("acquire", "unknown_seat", grant | {"seat_id": "zz"}), ("acquire", "invalid_ttl", grant | {"ttl_ticks": rng.choice((0, fz.MAX_TTL_TICKS + 1, bad))}),
        ("acquire", "invalid_progress_digest", grant | {"progress_digest": rng.choice(JUNK_DIGESTS)}), ("acquire", "invalid_tick", grant | {"at": rng.choice((None, bad))}),
        ("acquire", "invalid_seat_clock_tick", grant | {"clock": bad}), ("renew", "invalid_fencing_token", grant | {"fencing_token": rng.choice((0, bad))}),
        ("renew", "invalid_progress_digest", cred | {"ttl_ticks": 5, "progress_digest": rng.choice(JUNK_DIGESTS)}), ("release", "invalid_fencing_token", cred | {"fencing_token": bad}),
        ("release", "tick_regressed" if last else "invalid_tick", cred | {"at": last - 1}), ("verify_write", "invalid_epoch", cred | {"epoch": rng.choice((0, bad))}),
        ("verify_write", "invalid_resource_id", cred | {"epoch": 1, "resource_id": rng.choice(JUNK_IDS)}), ("verify_write", "unknown_seat", cred | {"epoch": 1, "seat_id": "zz"}),
        ("verify_write", "invalid_seat_clock_tick", cred | {"epoch": 1, "clock": bad}), ("advance_epoch", "invalid_epoch", {"expected_epoch": rng.choice((0, bad))}),
        ("partition_heal", "invalid_remote_snapshot", {"remote": rng.choice(JUNK_REMOTES)}), ("reclaim_expired", "invalid_tick", {"at": bad}),
    ]


def _hostile(run: SimRun, rng: random.Random, kit: Kit) -> None:
    for seats, knobs in BAD_CONFIGS:
        try:
            kit(seats, **knobs)
            raised = False
        except ValueError:
            raised = True
        run.require("hostile.config", "bad_config_raises_value_error", raised, f"seats={str(seats)[:60]} knobs={knobs}")
    drive, grant = _Drive(run, "hostile", kit, max_resources=2, ledger_limit=8), dict[str, Any](seat_id="s0", ttl_ticks=30, progress_digest="tree0")
    token = drive.call("setup", "acquire", want=None, resource_id=RESOURCES[0], **grant)["lease"]["fencing_token"]
    drive.now += 3
    drive.call("tick", "reclaim_expired", want=None)
    faults = _faults(rng, drive)
    for verb, want, kwargs in rng.sample(faults, len(faults)):
        drive.call("fault", verb, invalid=want, **kwargs)
    drive.call("fill", "acquire", want=None, resource_id=RESOURCES[1], **grant)
    drive.call("full", "acquire", want="resource_table_full", resource_id=RESOURCES[2], **grant)
    drive.call("full", "partition_heal", want="resource_table_full", remote={"coordinator_epoch": 1, "resources": [{"resource_id": "extra", "high_water_token": 3}]})
    drive.call("held", "acquire", want="lease_held", check="holder_cannot_fence_itself", resource_id=RESOURCES[0], **grant)
    drive.call("future", "advance_epoch", want="unknown_epoch", expected_epoch=2)
    for _ in range(rng.randint(6, 10)):
        drive.call("churn", "release", want=None, resource_id=RESOURCES[0], seat_id="s0", fencing_token=token)
        token = drive.call("churn", "acquire", want=None, resource_id=RESOURCES[0], **grant)["lease"]["fencing_token"]
    m = drive.snap["metrics"]
    run.require("hostile.churn", "ledger_stays_bounded", len(drive.table.ledger()) == 8 and m["ledger_dropped"] == m["ledger_seq"] - 8 > 0, str(m)[:300])
    drive.finish()


class _Walker:
    def __init__(self, run: SimRun, rng: random.Random, kit: Kit) -> None:
        self.rng, self.pool = rng, RESOURCES[: rng.randint(3, 5)]
        self.drive = _Drive(run, "walk", kit, max_idle=rng.randint(0, 2), max_ttl=rng.choice((8, 50)), max_resources=len(self.pool) - rng.randint(0, 1), ledger_limit=rng.choice((8, 32)))
        self.clocks = {seat: _Clock(rng.randint(0, 40), rng.choice((1, 1, 2, 3, 5)), rng.choice((1, 2, 4))) for seat in SEATS}
        self.beliefs, self.flights = list[tuple[Cred, int]](), list[tuple[int, Cred]]()

    def pick(self, rid: str) -> Cred:
        live, creds = list(self.drive.model.live.values()), self.drive.creds
        if live and self.rng.random() < 0.7:
            lease = self.rng.choice(live)
            return (lease["resource_id"], lease["seat_id"], lease["fencing_token"], lease["epoch"])
        return self.rng.choice(creds) if creds else (rid, self.rng.choice(SEATS), 1, 1)

    def lease(self, phase: str, seat: str, rid: str) -> None:
        drive, rng, ttl = self.drive, self.rng, self.rng.choice(TTLS)
        if phase == "acquire":
            clock = self.clocks[seat].at(drive.now)
            out = drive.call(phase, "acquire", clock=clock, resource_id=rid, seat_id=seat, ttl_ticks=ttl, progress_digest=f"tree{rng.randint(0, 2)}")
            self.beliefs += [(drive.creds[-1], clock + ttl)] if out["error"] is None else []
            return
        rid, seat, token, _ = self.pick(rid)
        held: Row = {"resource_id": rid, "seat_id": seat, "fencing_token": token}
        if phase == "renew":
            held |= {"ttl_ticks": ttl, "progress_digest": rng.choice(("tree0", "tree1", f"work{rng.randint(0, 999)}"))}
        drive.call(phase, phase, clock=self.clocks[seat].at(drive.now), **held)

    def write(self, rid: str) -> None:
        drive, rng = self.drive, self.rng
        trusting = [cred for cred, deadline in self.beliefs[-16:] if self.clocks[cred[1]].at(drive.now) < deadline]
        rid, seat, token, epoch = rng.choice(trusting) if trusting and rng.random() < 0.6 else self.pick(rid)
        if rng.random() < 0.15:
            forged: tuple[Cred, ...] = ((rng.choice(self.pool), seat, token, epoch), (rid, rng.choice(SEATS), token, epoch), (rid, seat, max(1, token + rng.choice((-1, 1))), epoch), (rid, seat, token, max(1, epoch + rng.choice((-1, 1)))))
            rid, seat, token, epoch = rng.choice(forged)
        self.flights.append((drive.now + rng.choice(DELAYS), (rid, seat, token, epoch)))

    def admin(self, phase: str) -> None:
        drive, rng, epoch = self.drive, self.rng, self.drive.model.epoch
        if phase == "bump":
            drive.call(phase, "advance_epoch", expected_epoch=max(1, epoch + rng.choice((0, 0, 0, 0, -1, 1))))
        elif phase == "heal":
            rows = [{"resource_id": rid, "high_water_token": rng.randint(0, drive.model.high.get(rid, 0) + 3)} for rid in rng.sample(self.pool, rng.randint(0, len(self.pool)))]
            drive.call(phase, "partition_heal", remote={"coordinator_epoch": max(1, epoch + rng.randint(-1, 2)), "resources": rows})
        elif phase == "sweep":
            drive.call(phase, "reclaim_expired")
        else:
            verb, want, kwargs = rng.choice(_faults(rng, drive))
            drive.call(phase, verb, invalid=want, **kwargs)

    def deliver(self) -> None:
        drive = self.drive
        due, self.flights = [cred for at, cred in self.flights if at <= drive.now], [flight for flight in self.flights if flight[0] > drive.now]
        for cred in due:
            drive.write("deliver", cred, clock=self.clocks[cred[1]].at(drive.now))


def _walk(run: SimRun, seed: int, kit: Kit) -> list[Any]:
    rng = random.Random(seed)
    walker = _Walker(run, rng, kit)
    drive = walker.drive
    for _ in range(rng.randint(160, 220)):
        drive.now += rng.choice(STEPS)
        walker.deliver()
        phase, seat, rid = rng.choices(list(WALK_PHASES), weights=list(WALK_PHASES.values()))[0], rng.choice(SEATS), rng.choice(walker.pool)
        if phase in ("acquire", "renew", "release"):
            walker.lease(phase, seat, rid)
        elif phase == "write":
            walker.write(rid)
        else:
            walker.admin(phase)
    drive.now += max(DELAYS)
    walker.deliver()
    return drive.finish()


def _replay(run: SimRun, rng: random.Random, kit: Kit) -> None:
    first, again = (_walk(run, seed, kit) for seed in [rng.getrandbits(64)] * 2)
    run.require("walk.replay", "same_seed_same_digest", first == again, f"first={first} again={again}")


MUTANTS: tuple[tuple[str, Kit, Probe, str], ...] = (
    ("reset_token_after_reclaim", _ResetToken, _zombie, "high_water_strictly_monotonic"), ("accept_stale_fencing_token", _AcceptStaleToken, _zombie, "zero_zombie_writes_accepted"),
    ("trust_seat_clock_for_expiry", _TrustSeatClock, _zombie, "clock_skew_never_changes_verdict"), ("renew_forever_without_progress", _AlwaysProgress, _stall, "stalled_renewal_refused"),
    ("drop_reclaim_ledger_entry", _DropReclaimEntry, _stall, "ledger_counts_conserved"), ("epoch_bump_does_not_fence", _AcceptStaleEpoch, _split, "zero_zombie_writes_accepted"),
    ("heal_forgets_remote_marks", _ForgetRemoteMarks, _split, "post_heal_tokens_exceed_both_sides"),
)


def _mutants(run: SimRun, rng: random.Random, root: Path) -> None:
    assert root.is_dir() and len({name for name, *_ in MUTANTS}) == len(MUTANTS) >= 5
    for name, kit, probe, target in MUTANTS:
        scratch, seed = SimRun(run.seed), rng.getrandbits(64)
        try:
            probe(scratch, random.Random(seed), kit)
        except Exception as exc:
            scratch.require(name, "no_unhandled_exception", False, repr(exc))
        hits = sorted({violation.invariant for violation in scratch.violations})
        run.require(f"fencing_mutants.{name}", "mutant_caught_by_target_invariant", target in hits, f"target={target} hits={hits}")
        run.note(["fencing_mutant", name, target in hits])


REAL: Kit = fz.FencingLeaseTable
FENCING_SCENARIOS: tuple[tuple[str, Scenario], ...] = (
    ("fencing_zombie", lambda run, rng, root: _zombie(run, rng, REAL)), ("fencing_stall", lambda run, rng, root: _stall(run, rng, REAL)),
    ("fencing_split_brain", lambda run, rng, root: _split(run, rng, REAL)), ("fencing_hostile", lambda run, rng, root: _hostile(run, rng, REAL)),
    ("fencing_walk", lambda run, rng, root: _replay(run, rng, REAL)), ("fencing_mutants", _mutants),
)
