from __future__ import annotations

import math
import random
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

from . import hub as hub_module
from ._sim_hub_bugs import BUGS as BUGS
from ._sim_hub_bugs import NoPushCheck as NoPushCheck
from .hub import Hub, Reply
from .plan import Plan

SHARES = {
    "alpha": ("part1/", "part10/"),
    "beta": ("part2/", "notes.md"),
    "gamma": ("part3/",),
    "delta": ("part4/",),
}
SEATS = tuple(SHARES)
FOLDERS = ("part1/", "part10/", "part2/", "part3/", "part4/")
TWINS = ("part1/sub", "part2/a.py")
FILES = (
    "part1/a.py", "part1/b.py", "part1/sub", "part1/sub/a.py", "part1/sub/deep/x.py",
    "part10/a.py", "part2/a.py", "part2/a.py/b.py",
    "part3/b.py", "part4/a.py", "notes.md", "part10", "other.py",
    "part1/A.py", "part1/Sub/a.py", "Part1/a.py", "x" * 256, "part1/" + "x" * 250,
)
CLAIM_PATHS = (
    *FOLDERS, *FILES, *(f"{path}/" for path in TWINS), "part1", "part2", "notes.md/",
    "part1/sub/deep/", "part1/Sub/", "Part1/",
)
NESTED = (
    ("part1/sub", "part1/sub/a.py"), ("part1/sub", "part1/sub/deep/"),
    ("part1/sub", "part1/sub/"), ("part1/sub/", "part1/sub/deep/x.py"),
    ("part2/a.py", "part2/a.py/b.py"), ("part2/", "part2/a.py/"),
    ("part1/a.py", "part1/A.py"), ("part1/sub/", "part1/Sub/"), ("part1/sub", "part1/Sub/a.py"),
)
SHARE_CASES = (
    ("part1/sub", "part1/sub/"), ("part1/sub", "part1/sub/a.py"), ("part1/sub", "part1/sub/deep/"),
    ("part1/", "part1/sub/a.py"), ("part1", "part10/a.py"), ("part1/sub", "part1/sub2/a.py"),
    ("part1/", "Part1/"), ("part1/a.py", "part1/A.py"), ("part1/sub", "part1/Sub/a.py"),
)
LIMIT_CASES: tuple[tuple[str, Any, Any, Any], ...] = (
    ("lease", 0, 0, 0), ("lease", 0, 10, 0), ("lock", 30, 0, 0), ("none", 0, 10, 0),
    ("free", 0, 0, 120), ("lease", 30, 0, 120), ("lease", 30, 10, 30), ("lease", 30, 10, 20),
    ("lease", 30, 30, 0), ("lease", 30, 29, 31), ("lease", -1, 0, 0), ("lease", 30, -1, 0),
    ("lease", 30, 10, -1), ("lease", 30.0, 0, 0), ("lease", True, 0, 0), ("lease", 1, 0, 0),
    ("locks", 0, 0, 0), ("lease", 10**11, 0, 0), ("lease", 10**11 + 1, 0, 0),
    ("lease", 30, 10, 10**11), ("lease", 30, 10, 10**11 + 1), ("lease", 10**15, 10, 0),
)
LIMIT_VALUES = (0, 1, 10, 30, 120)
LAST_SEC = 10**11
NOT_NORMAL = (
    "", "/part1/a.py", "part1/../part2/a.py", "part1//a.py", "part1/./a.py", "part1/.git/config",
    "part1//", "part1/" + "x" * 251,
)


class PlainText(str):
    __slots__ = ()


class EqualsAll(str):
    __slots__ = ()
    __hash__ = str.__hash__

    def __eq__(self, other: object) -> bool:
        return True


class EqualsNothing(str):
    __slots__ = ()
    __hash__ = str.__hash__

    def __eq__(self, other: object) -> bool:
        return False


WRONG_PATHS: tuple[Any, ...] = (
    None, 123, b"part1/a.py", ("part1/a.py",), PlainText("part1/a.py"),
    EqualsAll("part1/../part2/a.py"), EqualsAll(""), EqualsNothing("part1/a.py"),
)
WRONG_TIMES: tuple[Any, ...] = (True, "1", None)
WRONG_BEATS: tuple[Any, ...] = ("no", 1, 0, None)
GAPS = (0, 1, 5, 30, 90, 200, 299, 300, 301, 900, 1200, 1201)
PROBES = (-1, 0, 0, 1, 1, 2)
MODES = (
    ("lock", 0, 0, 0),
    ("lease", 120, 0, 0),
    ("lease", 30, 10, 0),
    ("lease", 30, 10, 120),
    ("free", 0, 0, 0),
    ("none", 0, 0, 0),
)
SMALL_LIMIT = 4
MANY = 10_000
INVARIANTS = tuple(f"H{number}" for number in range(1, 13))


class Violation(AssertionError):
    def __init__(self, step: str, invariant: str, detail: str) -> None:
        super().__init__(f"{step} {invariant}: {detail}")
        self.step = step
        self.invariant = invariant


def spoil(rng: random.Random, good: str) -> str:
    return rng.choice((
        "", f"/{good}", f"../{good}", f"./{good}", f"part1/../{good}", f"part1/./{good}",
        f"part1//{good}", f"part1/.git/{good}", f".GIT/{good}", f"part1\\{good}", f"c:{good}",
        f"part1/\x01{good}", f"part1/\u202e{good}", "part1/" + "x" * 251, "part1//", "part1/..",
    ))


def same_or_inside(outer: str, inner: str) -> bool:
    return outer == inner or (outer[-1:] == "/" and inner[:len(outer)] == outer)


@lru_cache(maxsize=1_000)
def names_in(path: str) -> tuple[str, ...]:
    return tuple(name for name in path.split("/") if name)


def collide(left: str, right: str) -> bool:
    pairs = zip(names_in(left), names_in(right), strict=False)
    return all(first == second for first, second in pairs)


def limits_fit(rule: str, lease: float, beat: float, quiet: float) -> bool:
    if not (type(lease) is type(beat) is type(quiet) is int):
        return False
    if max(lease, beat, quiet) > LAST_SEC:
        return False
    if rule in ("lock", "free", "none"):
        return lease == 0 and beat == 0 and quiet == 0
    if rule != "lease" or lease < 1 or not 0 <= beat < lease:
        return False
    return quiet == 0 or (beat != 0 and quiet >= lease + 1)


@contextmanager
def claim_limit(limit: int) -> Iterator[None]:
    assert 0 < limit <= MANY
    before = hub_module.MAX_SEAT_CLAIMS
    vars(hub_module)["MAX_SEAT_CLAIMS"] = limit
    try:
        yield
    finally:
        vars(hub_module)["MAX_SEAT_CLAIMS"] = before


class _Walk:
    def __init__(self, seed: int, hub_class: type[Hub]) -> None:
        self.rule, self.lease, self.beat_sec, self.quiet = MODES[seed % len(MODES)]
        self.limit = SMALL_LIMIT if seed // len(MODES) % 3 == 1 else MANY
        self.hub_class = hub_class
        self.plan = Plan(self.rule, self.lease, self.beat_sec, self.quiet, 0, seed, True, "", ())
        self.hub = hub_class(self.plan, SHARES)
        self.rng = random.Random(f"hub:{seed}")
        self.claims: dict[tuple[str, str], None] = {}
        self.calls: dict[str, int] = {}
        self.signs: dict[str, int] = {}
        self.tick = 0
        self.log: list[tuple[str, str, str, int, str]] = []
        self.counts = dict.fromkeys(("claims", "expired", "refused", "pushes", "quota"), 0)

    def require(self, good: bool, step: str, invariant: str, detail: str = "") -> None:
        if not good:
            raise Violation(f"hub_walk.{step}", invariant, detail)

    def touch(self, seat: str, beat: bool = False) -> None:
        self.hub.touch(seat, self.tick / 10, beat)
        self.signs[seat] = self.tick
        if not beat:
            self.calls[seat] = self.tick

    def silence(self, seat: str) -> tuple[int, int]:
        last_sign = self.signs.get(seat, 0)
        last_call = self.calls.get(seat, 0)
        return self.tick - last_sign, self.tick - last_call

    def ended(self, seat: str) -> bool:
        no_sign, no_call = self.silence(seat)
        by_sign = self.lease != 0 and no_sign >= self.lease * 10 + 1
        by_call = self.quiet != 0 and no_call >= self.quiet * 10 + 1
        return by_sign or by_call

    def may_use(self, seat: str, path: str) -> bool:
        seats = (seat,) if self.rule == "none" else SEATS
        return any(same_or_inside(mine, path) for name in seats for mine in SHARES[name])

    def check_overlap(self, step: str) -> None:
        held = list(self.hub.claims)
        for index, (holder, path) in enumerate(held):
            for other, second in held[index + 1:]:
                apart = holder == other or not collide(path, second)
                self.require(apart, step, "H1", f"{holder} {path} and {other} {second}")

    def expected_claim(
        self, seat: str, raw: str, good: bool
    ) -> tuple[int, str, list[tuple[str, str]]]:
        if not good:
            return 400, "", []
        path = raw
        if raw[-1] != "/" and not self.may_use(seat, raw) and self.may_use(seat, raw + "/"):
            path = raw + "/"
        if not self.may_use(seat, path):
            return 403, path, []
        others = [key for key in self.claims if key[0] != seat and collide(path, key[1])]
        if any(not self.ended(holder) for holder, _ in others):
            return 409, path, others
        mine = [key for key in self.claims if key[0] == seat]
        if (seat, path) not in mine and len(mine) >= self.limit:
            return 429, path, others
        return 200, path, others

    def claim(self, seat: str, raw: str, good: bool = True) -> None:
        self.touch(seat)
        status, path, others = self.expected_claim(seat, raw, good)
        before = list(self.hub.claims)
        reply = self.hub.claim(seat, raw)
        self.check_overlap("claim")
        invariant = "H6" if self.rule == "lock" else "H5" if self.beat_sec else "H4"
        if 429 in (status, reply.status):
            invariant = "H10"
        if 400 in (status, reply.status):
            invariant = "H2"
        detail = f"{seat} {raw!r} got {reply.status} want {status}"
        self.require(reply.status == status, "claim", invariant, detail)
        self.log.append(("claim", seat, raw, reply.status, reply.holder))
        self.counts["refused"] += status != 200
        self.counts["quota"] += status == 429
        if status == 409:
            live = {holder for holder, _ in others if not self.ended(holder)}
            self.require(reply.holder in live, "claim", invariant, f"holder {reply.holder!r}")
        if status != 200:
            self.require(list(self.hub.claims) == before, "claim", "H3", detail)
            return
        taken = sorted(key[0] for key in others)
        self.require(self.rule != "lock" or not reply.took_over, "claim", "H6", detail)
        self.require(sorted(reply.took_over) == taken, "claim", "H2", detail)
        for key in others:
            del self.claims[key]
        self.claims[(seat, path)] = None
        self.counts["claims"] += 1
        self.counts["expired"] += len(others)

    def release(self, seat: str, raw: str, good: bool = True) -> None:
        self.touch(seat)
        want = 404 if good else 400
        for path in (raw, raw + "/") if good else ():
            if (seat, path) in self.claims:
                want = 200
                del self.claims[(seat, path)]
                break
        reply = self.hub.release(seat, raw)
        self.require(reply.status == want, "release", "H2", f"{seat} {raw!r} got {reply.status}")
        self.log.append(("release", seat, raw, reply.status, reply.holder))

    def expected_push(self, seat: str, paths: Sequence[str], good: bool) -> tuple[int, str]:
        if not good:
            return 400, "bad_path"
        if not all(self.may_use(seat, path) for path in paths):
            return 403, "not_owner"
        mine = [claimed for holder, claimed in self.claims if holder == seat]
        covered = all(any(same_or_inside(claimed, path) for claimed in mine) for path in paths)
        if self.rule != "free" and not covered:
            return 403, "unclaimed"
        return 200, ""

    def push(self, seat: str, paths: tuple[str, ...], good: bool) -> None:
        self.touch(seat)
        want = self.expected_push(seat, paths, good)
        reply: Reply = self.hub.push(seat, paths)
        invariant = "H8" if self.rule in ("free", "none") and want[1] != "unclaimed" else "H7"
        got = (reply.status, reply.reason)
        self.require(got == want, "push", invariant, f"{seat} {paths} got {got} want {want}")
        self.log.append(("push", seat, ",".join(paths), reply.status, reply.reason))
        self.counts["pushes"] += reply.status == 200

    def probe(self) -> None:
        if not self.claims:
            return
        holder, path = self.rng.choice(sorted(self.claims))
        limits = [(self.signs, self.lease), (self.calls, self.quiet)]
        usable = [(signs, limit) for signs, limit in limits if limit > 0]
        if usable:
            signs, limit = self.rng.choice(usable)
            self.tick = max(self.tick, signs[holder] + limit * 10 + self.rng.choice(PROBES))
        else:
            self.tick += 1_000_000
        seat = self.rng.choice([name for name in SEATS if name != holder])
        target = path if self.rng.random() < 0.5 else path.split("/")[0]
        self.claim(seat, target)

    def clear(self, root: str) -> None:
        for holder, path in sorted(self.claims):
            if collide(path, root):
                self.release(holder, path)

    def nested(self) -> None:
        pair = self.rng.choice(NESTED)
        first, second = self.rng.sample(SEATS[:3], 2)
        self.clear(pair[0].split("/")[0])
        upper, lower = pair if self.rng.random() < 0.5 else pair[::-1]
        self.claim(first, upper)
        self.tick += self.rng.choice(GAPS)
        self.claim(second, lower)
        for seat in (first, second):
            for path in pair:
                self.push(seat, (path.rstrip("/"),), True)

    def fill(self) -> None:
        folder, other = self.rng.sample(FOLDERS, 2)
        first, second = self.rng.sample(SEATS[:3], 2)
        self.clear(folder)
        paths = [f"{folder}many{index}.py" for index in range(SMALL_LIMIT + 1)]
        for path in paths:
            self.claim(first, path)
        self.claim(first, paths[0])
        self.claim(second, other)
        self.claim(first, other)
        if self.rng.random() < 0.7:
            self.clear(folder)

    def must_assert(
        self, name: str, call: Callable[[], object], text: str = "", invariant: str = "H11"
    ) -> None:
        try:
            call()
        except AssertionError as error:
            self.require(text in str(error), "bad_call", invariant, f"{name} got {error}")
            return
        except Exception as error:  # noqa: BLE001
            raise Violation("hub_walk.bad_call", invariant, f"{name} got {error!r}") from error
        raise Violation("hub_walk.bad_call", invariant, f"{name} was accepted")

    def must_refuse(self, name: str, call: Callable[[], Reply]) -> None:
        try:
            reply = call()
        except Exception as error:  # noqa: BLE001
            raise Violation("hub_walk.bad_call", "H11", f"{name} got {error!r}") from error
        good = reply == Reply(400, "bad_path", "", ())
        self.require(good, "bad_call", "H11", f"{name} got {reply}")

    def wrong_types(self, seat: str) -> None:
        for path in WRONG_PATHS:
            calls: tuple[Callable[[], Reply], ...] = (
                lambda path=path: self.hub.claim(seat, path),
                lambda path=path: self.hub.release(seat, path),
                lambda path=path: self.hub.push(seat, (path,)),
                lambda path=path: self.hub.push(seat, ("part1/a.py", path)),
            )
            for index, call in enumerate(calls):
                self.must_refuse(f"call {index} with the path {path!r}", call)

    def bad_times(self, seat: str) -> None:
        hub = self.hub_class(self.plan, SHARES)
        times = (-1e-8, -0.1, -1, LAST_SEC + 0.1, LAST_SEC * 2, 10**400, math.inf, math.nan)
        for now in times:
            self.must_assert(f"the time {now!r}", lambda now=now: hub.touch(seat, now), "range")
        for now in (0.05, 0.15 + self.rng.randrange(1_000), 30.04):
            self.must_assert(f"the time {now!r}", lambda now=now: hub.touch(seat, now), "steps")
        for now in WRONG_TIMES:
            self.must_assert(f"the time {now!r}", lambda now=now: hub.touch(seat, now))
        for beat in WRONG_BEATS:
            self.must_assert(f"beat {beat!r}", lambda beat=beat: hub.touch(seat, 0, beat), "beat")
        hub.touch(seat, LAST_SEC)
        self.require(hub.now == LAST_SEC, "bad_call", "H11", "the last time was not kept")

    def own_calls(self, seat: str) -> tuple[tuple[str, Callable[[], object]], ...]:
        return (
            ("claim", lambda: self.hub.claim(seat, "part1/")),
            ("release", lambda: self.hub.release(seat, "part1/")),
            ("push", lambda: self.hub.push(seat, ("part1/a.py",))),
        )

    def bad_paths(self, seat: str) -> None:
        self.touch(seat)
        text: Any = "part1/a.py"
        for paths in ((), text):
            self.must_assert(
                f"a push of {paths!r}", lambda paths=paths: self.hub.push(seat, paths), "1 or more")
        self.wrong_types(seat)
        for path in (*NOT_NORMAL, *WRONG_PATHS):
            self.must_assert(
                f"owns {path!r}", lambda path=path: self.hub.owns(seat, path), "normal form")

    def bad_call(self, seat: str) -> None:
        self.bad_times(seat)
        self.tick += 1
        self.touch(self.rng.choice([name for name in SEATS if name != seat]))
        for name, call in self.own_calls(seat):
            self.must_assert(f"a {name} with no touch", call, "touch the seat")
        self.touch(seat, beat=True)
        for name, call in self.own_calls(seat):
            self.must_assert(f"a {name} after a heartbeat", call, "touch the seat")
        early = self.rng.randrange(self.tick) / 10
        self.must_assert("an earlier time", lambda: self.hub.touch(seat, early), "go back")
        self.bad_paths(seat)
        ghost = (
            lambda: self.hub.touch("ghost", self.tick / 10),
            lambda: self.hub.owns("ghost", "part1/"),
            lambda: self.hub.idle("ghost"),
            lambda: self.hub.quiet("ghost"),
            lambda: self.hub.stale("ghost"),
            *(call for _, call in self.own_calls("ghost")),
        )
        for index, call in enumerate(ghost):
            self.must_assert(f"call {index} of an unknown seat", call)

    def setup(self, good: bool, name: str, plan: Plan, shares: dict[str, tuple[str, ...]]) -> None:
        if not good:
            self.must_assert(name, lambda: self.hub_class(plan, shares), invariant="H12")
            return
        try:
            self.hub_class(plan, shares)
        except AssertionError as error:
            raise Violation("hub_walk.setup", "H12", f"{name} was refused: {error}") from error

    def setups(self) -> None:
        picked = [
            (self.rng.choice(("lease", "lease", "lock", "free", "none")),
             self.rng.choice(LIMIT_VALUES), self.rng.choice(LIMIT_VALUES),
             self.rng.choice(LIMIT_VALUES))
            for _ in range(10)
        ]
        for rule, lease, beat, quiet in (*LIMIT_CASES, *picked):
            plan = Plan(rule, lease, beat, quiet, 0, 0, True, "", ())
            good = limits_fit(rule, lease, beat, quiet)
            self.setup(good, f"{rule} {lease} {beat} {quiet}", plan, SHARES)
        groups = [tuple(self.rng.sample(CLAIM_PATHS, self.rng.randint(2, 4))) for _ in range(10)]
        for paths in (*SHARE_CASES, *groups):
            apart = not any(
                collide(path, other)
                for index, path in enumerate(paths) for other in paths[index + 1:]
            )
            order = self.rng.sample(paths, len(paths))
            shares: dict[str, tuple[str, ...]] = {
                seat: (path,) for seat, path in zip(SEATS, order, strict=False)
            }
            self.setup(apart, f"shares {order}", self.plan, shares)
        self.setup(False, "a team of 0 seats", self.plan, {})
        self.setup(False, "a team with no share", self.plan, {"alpha": (), "beta": ()})
        text: Any = "ab"
        self.setup(False, "a string as a share", self.plan, {"alpha": text})
        for path in (*NOT_NORMAL, *WRONG_PATHS):
            self.setup(False, f"the share {path!r}", self.plan, {"alpha": (path,)})
            mixed: dict[str, tuple[str, ...]] = {"alpha": (path, "part1/"), "beta": ("part2/",)}
            self.setup(False, f"the share {path!r} beside part1/", self.plan, mixed)
        self.setup(True, "a seat with no share", self.plan, {"alpha": ("part1/",), "beta": ()})

    def step(self) -> None:
        roll = self.rng.random()
        seat = self.rng.choice(SEATS)
        if roll < 0.15:
            self.probe()
            return
        if self.rng.random() < 0.8:
            self.tick += self.rng.choice(GAPS)
        good = self.rng.random() >= 0.08
        if roll < 0.32 or (seat == "delta" and self.beat_sec and len(self.log) < 60):
            self.touch(seat, beat=self.beat_sec > 0)
        elif roll < 0.34:
            self.bad_call(seat)
        elif roll < 0.37:
            self.nested()
        elif roll < 0.40:
            self.fill()
        elif roll < 0.65:
            raw = self.rng.choice(CLAIM_PATHS)
            self.claim(seat, raw if good else spoil(self.rng, raw), good)
        elif roll < 0.75:
            mine = sorted(path for holder, path in self.claims if holder == seat)
            loose = self.rng.random() < 0.4 or not mine
            raw = self.rng.choice(CLAIM_PATHS if loose else mine)
            self.release(seat, raw if good else spoil(self.rng, raw), good)
        else:
            self.any_push(seat, good)

    def any_push(self, seat: str, good: bool) -> None:
        mine = [path for path in FILES if any(
            holder == seat and collide(path, held) for holder, held in self.claims)]
        source = mine if mine and self.rng.random() < 0.6 else FILES
        paths = [self.rng.choice(source) for _ in range(self.rng.choice((1, 1, 2, 3)))]
        if not good:
            index = self.rng.randrange(len(paths))
            folder = self.rng.random() < 0.2
            paths[index] = "part1/" if folder else spoil(self.rng, paths[index])
        self.push(seat, tuple(paths), good)

    def check_state(self) -> None:
        self.check_overlap("state")
        self.require(set(self.hub.claims) == set(self.claims), "state", "H2", "claims differ")
        table = {path: holder for holder, path in self.claims}
        self.require(self.hub.holders() == table, "state", "H2", "holders differ")
        for seat in SEATS:
            no_sign, no_call = self.silence(seat)
            got = (self.hub.idle(seat), self.hub.quiet(seat), self.hub.stale(seat))
            want = (no_sign / 10, no_call / 10, self.ended(seat))
            self.require(got == want, "state", "H9", f"{seat} got {got} want {want}")


def walk(seed: int, steps: int, hub_class: type[Hub] = Hub) -> tuple[list[object], dict[str, int]]:
    assert seed >= 0 and 0 < steps <= 100_000
    found = _Walk(seed, hub_class)
    found.setups()
    with claim_limit(found.limit):
        for _ in range(steps):
            found.step()
            found.check_state()
    return [found.rule, found.log, sorted(found.claims)], found.counts


def caught(hub_class: type[Hub], seeds: Sequence[int], steps: int) -> set[str]:
    assert len(seeds) <= 10_000
    found: set[str] = set()
    for seed in seeds:
        try:
            walk(seed, steps, hub_class)
        except Violation as problem:
            found.add(problem.invariant)
        except AssertionError:
            found.add("hub_assert")
    return found
