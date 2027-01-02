from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

RULES = ("none", "lock", "lease", "free")
KINDS = ("kill", "hang", "pause", "restart")
EFFORTS = ("", "low", "medium", "high")

PLAN_KEYS = (
    "rule", "open", "lease_sec", "hb_sec", "hang_sec", "drop_per_mille", "seed", "sweep",
    "effort", "crash")
CRASH_KEYS = (
    "seat", "after_pushes", "delay_sec", "at_sec", "hang", "pause_sec", "restart_after_sec")
DROPPED_KEYS = ("nudge", "text", "text_name", "ack", "wipe")
DROPPED_RULES = ("open", "hint")
MIN_LIMIT_SEC = 10
MIN_PAUSE_SEC = 1
MAX_SECONDS = 86_400
MAX_PUSHES = 10_000
MAX_SEED = 2**63 - 1
MAX_FAULTS = 3
MAX_KEYS = 64
MAX_PARTS = 10_000
MAX_PROTOCOL_BYTES = 100_000
PROTOCOL_RUNS = 12
SEAT_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")


class PlanError(ValueError):
    pass


@dataclass(frozen=True)
class Fault:
    seat: str
    kind: str
    after_pushes: int | None
    at_sec: float | None
    delay_sec: float
    pause_sec: float
    restart_after_sec: float | None


@dataclass(frozen=True)
class Plan:
    rule: str
    lease_sec: int
    beat_sec: int
    quiet_sec: int
    drop_per_mille: int
    seed: int
    sweep: bool
    effort: str
    faults: tuple[Fault, ...]


def _fail(where: str, problem: str) -> PlanError:
    assert where and problem
    return PlanError(f"{where}: {problem}")


def _object(raw: object, where: str, allowed: tuple[str, ...]) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise _fail(where, "must be a JSON object")
    if len(raw) > MAX_KEYS:
        raise _fail(where, f"has more than {MAX_KEYS} keys")
    prefix = "" if where == "plan" else f"{where}."
    for key in raw:
        if key in DROPPED_KEYS:
            raise _fail(f"{prefix}{key}", "not part of version 1")
        if key not in allowed:
            shown = key if isinstance(key, str) and key.isprintable() and len(key) <= 40 else "?"
            raise _fail(f"{prefix}{shown}", "unknown key")
    return raw


def _int(value: object, where: str, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise _fail(where, "must be a whole number")
    if not low <= value <= high:
        raise _fail(where, f"must be from {low} to {high}")
    return value


def _seconds(value: object, where: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise _fail(where, "must be a number of seconds")
    if not 0 <= value <= MAX_SECONDS or not math.isfinite(value):
        raise _fail(where, f"must be from 0 to {MAX_SECONDS} seconds")
    return float(value)


def _bool(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise _fail(where, "must be true or false")
    return value


def _fault_kind(item: Mapping[str, object], where: str) -> tuple[str, float, float | None]:
    hang = _bool(item.get("hang", False), f"{where}.hang")
    pause = _seconds(item.get("pause_sec", 0), f"{where}.pause_sec")
    if "pause_sec" in item and pause < MIN_PAUSE_SEC:
        raise _fail(f"{where}.pause_sec", f"must be {MIN_PAUSE_SEC} second or more")
    assert pause == 0 or pause >= MIN_PAUSE_SEC
    raw_restart = item.get("restart_after_sec")
    restart = None if raw_restart is None else _seconds(raw_restart, f"{where}.restart_after_sec")
    if hang + (pause > 0) + (restart is not None) > 1:
        raise _fail(where, "use only 1 of hang, pause_sec and restart_after_sec")
    if hang:
        return "hang", 0.0, None
    if pause > 0:
        return "pause", pause, None
    return ("kill" if restart is None else "restart"), 0.0, restart


def _fault(raw: object, where: str) -> Fault:
    item = _object(raw, where, CRASH_KEYS)
    seat = item.get("seat")
    if not isinstance(seat, str) or not SEAT_NAME.fullmatch(seat):
        raise _fail(f"{where}.seat", "must be a seat name, for example beta")
    raw_pushes, raw_at = item.get("after_pushes"), item.get("at_sec")
    if (raw_pushes is None) == (raw_at is None):
        raise _fail(where, "set exactly 1 of after_pushes and at_sec")
    pushes = None
    if raw_pushes is not None:
        pushes = _int(raw_pushes, f"{where}.after_pushes", 1, MAX_PUSHES)
    at_sec = None if raw_at is None else _seconds(raw_at, f"{where}.at_sec")
    delay = _seconds(item.get("delay_sec", 0), f"{where}.delay_sec")
    if at_sec is not None and "delay_sec" in item:
        raise _fail(f"{where}.delay_sec", "works only with after_pushes")
    kind, pause, restart = _fault_kind(item, where)
    assert kind in KINDS
    return Fault(seat, kind, pushes, at_sec, delay, pause, restart)


def _faults(raw: object) -> tuple[Fault, ...]:
    if raw is None:
        return ()
    if isinstance(raw, dict):
        return (_fault(raw, "crash"),)
    if not isinstance(raw, list):
        raise _fail("crash", "must be 1 object or a list of objects")
    if not 1 <= len(raw) <= MAX_FAULTS:
        raise _fail("crash", f"a list must have from 1 to {MAX_FAULTS} objects")
    found = tuple(_fault(item, f"crash[{index}]") for index, item in enumerate(raw))
    if len({fault.seat for fault in found}) != len(found):
        raise _fail("crash.seat", "each seat can have only 1 fault")
    return found


def _rule(item: Mapping[str, object]) -> str:
    rule = item.get("rule", "none")
    if isinstance(rule, str) and rule in DROPPED_RULES:
        raise _fail("rule", f"'{rule}' is not part of version 1")
    if not isinstance(rule, str) or rule not in RULES:
        raise _fail("rule", f"must be 1 of {', '.join(RULES)}")
    if "open" in item and _bool(item["open"], "open") != (rule != "none"):
        raise _fail("open", f"must be {'false' if rule == 'none' else 'true'} for rule {rule}")
    return rule


def _check_limits(plan: Plan) -> None:
    for where, value in (("lease_sec", plan.lease_sec), ("hang_sec", plan.quiet_sec)):
        assert 0 <= value <= MAX_SECONDS
        if 0 < value < MIN_LIMIT_SEC:
            raise _fail(where, f"must be {MIN_LIMIT_SEC} seconds or more")


def _check_rule(plan: Plan) -> None:
    if plan.rule == "lease" and plan.lease_sec == 0:
        raise _fail("lease_sec", "rule lease needs a value above 0")
    if plan.rule != "lease" and plan.lease_sec > 0:
        raise _fail("lease_sec", "works only with rule lease")
    if plan.beat_sec > 0 and plan.beat_sec >= plan.lease_sec:
        raise _fail("hb_sec", "must be below lease_sec, so it works only with rule lease")
    if plan.quiet_sec > 0 and (plan.beat_sec == 0 or plan.quiet_sec <= plan.lease_sec):
        raise _fail("hang_sec", "needs hb_sec and a value above lease_sec")
    if plan.rule == "none" and not plan.sweep:
        raise _fail("sweep", "fixed shares have no sweep, so false has no effect")


def parse_plan(raw: object) -> Plan:
    item = _object(raw, "plan", PLAN_KEYS)
    effort = item.get("effort", "")
    if not isinstance(effort, str) or effort not in EFFORTS:
        raise _fail("effort", "must be low, medium or high, or empty")
    plan = Plan(
        rule=_rule(item),
        lease_sec=_int(item.get("lease_sec", 0), "lease_sec", 0, MAX_SECONDS),
        beat_sec=_int(item.get("hb_sec", 0), "hb_sec", 0, MAX_SECONDS),
        quiet_sec=_int(item.get("hang_sec", 0), "hang_sec", 0, MAX_SECONDS),
        drop_per_mille=_int(item.get("drop_per_mille", 0), "drop_per_mille", 0, 1000),
        seed=_int(item.get("seed", 0), "seed", 0, MAX_SEED),
        sweep=_bool(item.get("sweep", True), "sweep"),
        effort=effort,
        faults=_faults(item.get("crash")),
    )
    _check_rule(plan)
    _check_limits(plan)
    assert (plan.rule == "lease") == (plan.lease_sec > 0)
    return plan


def _number(value: float) -> int | float:
    return int(value) if value.is_integer() else value


def _fault_json(fault: Fault) -> dict[str, object]:
    assert fault.kind in KINDS
    assert (fault.after_pushes is None) != (fault.at_sec is None)
    item: dict[str, object] = {"seat": fault.seat}
    if fault.at_sec is None:
        item["after_pushes"] = fault.after_pushes
        item["delay_sec"] = _number(float(fault.delay_sec))
    else:
        item["at_sec"] = _number(float(fault.at_sec))
    if fault.kind == "hang":
        item["hang"] = True
    if fault.kind == "pause":
        item["pause_sec"] = _number(float(fault.pause_sec))
    if fault.restart_after_sec is not None:
        item["restart_after_sec"] = _number(float(fault.restart_after_sec))
    return item


def plan_json(plan: Plan) -> dict[str, object]:
    assert plan.rule in RULES and plan.effort in EFFORTS
    item: dict[str, object] = {"rule": plan.rule}
    if plan.rule != "none":
        item["open"] = True
    numbers = (
        ("lease_sec", plan.lease_sec), ("hb_sec", plan.beat_sec), ("hang_sec", plan.quiet_sec),
        ("drop_per_mille", plan.drop_per_mille), ("seed", plan.seed))
    item.update({key: value for key, value in numbers if value})
    if not plan.sweep:
        item["sweep"] = False
    if plan.effort:
        item["effort"] = plan.effort
    if plan.faults:
        crashes = [_fault_json(fault) for fault in plan.faults]
        item["crash"] = crashes[0] if len(crashes) == 1 else crashes
    return item


RULE_HEAD = ("\n## Team rule for this run\n\n"
             "The score of the team is the number of parts that pass, of {n}. The list above is "
             "only your starting share.\n"
             "Any seat may change any part. Claim the folder of a part before you change it: `rs "
             "claim partN/`. "
             "A push to a folder that you do not hold is refused.\n")
RENEW_AGENT = ("A claim is a lease. It ends when its holder makes no `rs` call for {lease} "
               "seconds. "
               "Every `rs` command renews all your claims, so run one (for example `rs peek`) at "
               "least every {half} seconds while you work.\n"
               "`rs claims` lists every claim. Its field `idle_sec` gives the seconds since the "
               "last `rs` call of each seat. "
               "A seat can stop without warning.\n")
RENEW_SIDECAR = ("A claim is a lease. The system renews all your claims while your agent program "
                 "runs. "
                 "A claim ends {lease} seconds after the agent program of its holder stops.\n"
                 "`rs claims` lists every claim. Its field `idle_sec` gives the seconds since the "
                 "last sign of life of each seat. "
                 "A seat can stop without warning.\n")
SWEEP_LEASE = ("When your own parts are pushed, do not stop. Run `rs sync` and `rs claims`, and "
               "find the parts that are not finished. "
               "A part is free when no seat holds it, or when its holder is idle for more than "
               "{lease} seconds. "
               "If the tests of a free part do not pass, claim it, finish it and push it. If a "
               "claim is refused, take another part.\n"
               "Stop when every part is finished, or when every part that is not finished is held "
               "by a seat that is not idle.\n")
RENEW_DUAL = ("A claim is a lease. The system renews all your claims while your agent program "
              "runs. "
              "A claim ends {lease} seconds after the agent program of its holder stops. "
              "A claim also ends when its holder makes no `rs` call for {hang} seconds, "
              "so run one (for example `rs peek`) at least every {half} seconds while you work.\n"
              "`rs claims` lists every claim. Its field `stale` lists the seats whose claims have "
              "ended. "
              "A seat can stop or hang without warning.\n")
SWEEP_DUAL = ("When your own parts are pushed, do not stop. Run `rs sync` and `rs claims`, and "
              "find the parts that are not finished. "
              "A part is free when no seat holds it, or when its holder is in the list `stale`. "
              "If the tests of a free part do not pass, claim it, finish it and push it. If a "
              "claim is refused, take another part.\n"
              "Stop when every part is finished, or when every part that is not finished is held "
              "by a seat that is not in `stale`.\n")
FREE_HEAD = ("\n## Team rule for this run\n\n"
             "The score of the team is the number of parts that pass, of {n}. The list above is "
             "only your starting share.\n"
             "Any seat may change and push any part. This run has no claims: you do not need `rs "
             "claim`.\n")
RULE_FREE = ("A seat can stop without warning.\n"
             "When your own parts are pushed, do not stop. Run `rs sync` and find the parts that "
             "are not finished. "
             "If the tests of a part do not pass, finish it and push it.\n"
             "Stop when every part is finished.\n")
RENEW_LOCK = ("A claim stays until its holder releases it with `rs release partN/`. Only the "
              "holder can release a claim.\n"
              "`rs claims` lists every claim. Its field `idle_sec` gives the seconds since the "
              "last `rs` call of each seat. "
              "A seat can stop without warning.\n")
SWEEP_LOCK = ("When your own parts are pushed, do not stop. Run `rs sync` and `rs claims`, and "
              "find the parts that are not finished. "
              "A part is free when no seat holds it. "
              "If the tests of a free part do not pass, claim it, finish it and push it. If a "
              "claim is refused, take another part.\n"
              "Stop when every part is finished, or when every part that is not finished is held "
              "by another seat.\n")


def rule_text(plan: Plan, parts: int) -> str:
    assert plan.rule in RULES and 1 <= parts <= MAX_PARTS
    if plan.rule == "none":
        return ""
    if plan.rule == "free":
        text = FREE_HEAD.format(n=parts) + (RULE_FREE if plan.sweep else "")
    else:
        if plan.rule == "lock":
            renew, sweep = RENEW_LOCK, SWEEP_LOCK
        elif plan.quiet_sec:
            renew, sweep = RENEW_DUAL, SWEEP_DUAL
        else:
            renew, sweep = (RENEW_SIDECAR if plan.beat_sec else RENEW_AGENT), SWEEP_LEASE
        body = renew + (sweep if plan.sweep else "")
        half = (plan.quiet_sec or plan.lease_sec) // 2
        body = body.format(lease=plan.lease_sec, hang=plan.quiet_sec, half=half)
        text = RULE_HEAD.format(n=parts) + body
    assert text.strip() and "{" not in text
    return text.strip()


def message_lost(seed: int, message_id: str, per_mille: int) -> bool:
    assert 0 <= per_mille <= 1000
    digest = hashlib.sha256(f"{seed}|drop|{message_id}".encode()).hexdigest()
    return int(digest[:8], 16) % 1000 < per_mille


def protocol() -> tuple[tuple[str, Plan], ...]:
    with Path(__file__).with_name("protocol.json").open("rb") as handle:
        data = handle.read(MAX_PROTOCOL_BYTES + 1)
    assert len(data) <= MAX_PROTOCOL_BYTES
    items = json.loads(data)
    assert isinstance(items, list) and len(items) == PROTOCOL_RUNS
    runs = tuple((str(item["title"]), parse_plan(item["plan"])) for item in items)
    assert len({plan for _, plan in runs}) == PROTOCOL_RUNS
    return runs
