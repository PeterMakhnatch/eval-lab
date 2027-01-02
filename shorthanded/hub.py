from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .plan import RULES, Plan

MAX_PATH_CHARS = 256
MAX_SEAT_CLAIMS = 10_000
MAX_SEATS = 64
MAX_PREFIXES = 10_000
MAX_PUSH_PATHS = 10_000
TICKS_PER_SEC = 10
MAX_TICK = 10**12
MAX_LIMIT_SEC = MAX_TICK // TICKS_PER_SEC


@dataclass(frozen=True)
class Reply:
    status: int
    reason: str
    holder: str
    took_over: tuple[str, ...]


def normalize_claim(raw: object) -> str | None:
    if type(raw) is not str or not raw or len(raw) > MAX_PATH_CHARS:
        return None
    if raw.startswith("/") or "\\" in raw or ":" in raw or not raw.isprintable():
        return None
    is_dir = raw.endswith("/")
    parts = (raw[:-1] if is_dir else raw).split("/")
    if any(part in ("", ".", "..") or part.lower() == ".git" for part in parts):
        return None
    found = "/".join(parts) + ("/" if is_dir else "")
    assert found == raw, "a valid path stays as it is"
    return found


def is_normal(path: object) -> bool:
    return normalize_claim(path) is not None


def path_owned(path: str, prefixes: Sequence[str]) -> bool:
    assert path and not path.endswith("/")
    return any(
        path.startswith(prefix) if prefix.endswith("/") else path == prefix for prefix in prefixes
    )


def paths_overlap(left: str, right: str) -> bool:
    first, second = left.rstrip("/"), right.rstrip("/")
    assert first and second
    return (
        first == second or first.startswith(second + "/") or second.startswith(first + "/")
    )


def paths_disjoint(prefixes: Sequence[str]) -> bool:
    assert len(prefixes) <= MAX_PREFIXES
    names = {prefix.rstrip("/") for prefix in prefixes}
    assert "" not in names
    if len(names) != len(prefixes):
        return False
    for name in names:
        parts = name.split("/")
        if any("/".join(parts[:count]) in names for count in range(1, len(parts))):
            return False
    return True


def assert_limits(plan: Plan) -> None:
    lease, beat, quiet = plan.lease_sec, plan.beat_sec, plan.quiet_sec
    for limit in (lease, beat, quiet):
        assert type(limit) is int and limit >= 0, "a limit is an integer of 0 seconds or more"
        assert limit <= MAX_LIMIT_SEC, "a limit is above the last time of the hub"
    if plan.rule != "lease":
        assert lease == beat == quiet == 0, "only rule lease has limits"
        return
    assert lease > 0, "rule lease needs a lease above 0 seconds"
    assert beat == 0 or beat < lease, "the heartbeat time must be below the lease"
    assert quiet == 0 or beat > 0, "the quiet limit needs a heartbeat"
    assert quiet == 0 or quiet > lease, "the quiet limit must be above the lease"


class Hub:
    overlaps = staticmethod(paths_overlap)
    disjoint = staticmethod(paths_disjoint)
    assert_limits = staticmethod(assert_limits)

    def __init__(self, plan: Plan, shares: Mapping[str, tuple[str, ...]]) -> None:
        assert plan.rule in RULES
        assert 0 < len(shares) <= MAX_SEATS, "a team has 1 to 64 seats"
        self.assert_limits(plan)
        assert all(isinstance(seat, str) and seat for seat in shares)
        assert all(isinstance(prefixes, tuple) for prefixes in shares.values())
        given = [prefix for prefixes in shares.values() for prefix in prefixes]
        assert given, "no seat has a share"
        assert all(is_normal(prefix) for prefix in given), "a share path is bad"
        every = tuple(sorted(given))
        assert self.disjoint(every), "2 shares overlap"
        self.plan = plan
        self.owned = {
            seat: tuple(sorted(prefixes)) if plan.rule == "none" else every
            for seat, prefixes in shares.items()
        }
        self.claims: dict[tuple[str, str], None] = {}
        self.seen: dict[str, int] = {}
        self.beat: dict[str, int] = {}
        self.tick = 0

    @property
    def now(self) -> float:
        return self.tick / TICKS_PER_SEC

    def touch(self, seat: str, now: float, beat: bool = False) -> None:
        assert seat in self.owned
        assert isinstance(beat, bool), "beat must be True or False"
        assert isinstance(now, (int, float)) and not isinstance(now, bool)
        assert 0 <= now <= MAX_TICK / TICKS_PER_SEC, "the time is out of range"
        tick = round(now * TICKS_PER_SEC)
        assert abs(now * TICKS_PER_SEC - tick) < 1e-6, "the time must be in steps of 0.1 seconds"
        assert tick >= self.tick, "the clock cannot go back"
        self.tick = tick
        self.beat[seat] = tick
        if not beat:
            self.seen[seat] = tick

    def idle(self, seat: str) -> float:
        assert seat in self.owned
        return (self.tick - self.beat.get(seat, 0)) / TICKS_PER_SEC

    def quiet(self, seat: str) -> float:
        assert seat in self.owned
        return (self.tick - self.seen.get(seat, 0)) / TICKS_PER_SEC

    def stale(self, seat: str) -> bool:
        assert seat in self.owned
        lease = self.plan.lease_sec * TICKS_PER_SEC
        quiet = self.plan.quiet_sec * TICKS_PER_SEC
        if lease > 0 and self.tick - self.beat.get(seat, 0) > lease:
            return True
        return quiet > 0 and self.tick - self.seen.get(seat, 0) > quiet

    def assert_touched(self, seat: str) -> None:
        assert seat in self.owned
        assert self.seen.get(seat) == self.tick, (
            "touch the seat at the current time before its own call"
        )

    def owns(self, seat: str, path: str) -> bool:
        assert seat in self.owned
        assert is_normal(path), "the path is not in normal form"
        prefixes = self.owned[seat]
        if path.endswith("/"):
            return any(prefix.endswith("/") and path.startswith(prefix) for prefix in prefixes)
        return path_owned(path, prefixes)

    def claim(self, seat: str, path: str) -> Reply:
        self.assert_touched(seat)
        found = normalize_claim(path)
        if found is None:
            return Reply(400, "bad_path", "", ())
        slashed = None if found.endswith("/") else normalize_claim(found + "/")
        if slashed and not self.owns(seat, found) and self.owns(seat, slashed):
            found = slashed
        if not self.owns(seat, found):
            return Reply(403, "not_owner", "", ())
        held = sum(holder == seat for holder, _ in self.claims)
        expired: list[tuple[str, str]] = []
        for holder, other in self.claims:
            if holder != seat and self.overlaps(found, other):
                if not self.stale(holder):
                    return Reply(409, "claim_conflict", holder, ())
                expired.append((holder, other))
        if (seat, found) not in self.claims and held >= MAX_SEAT_CLAIMS:
            return Reply(429, "quota", "", ())
        for key in expired:
            del self.claims[key]
        self.claims[(seat, found)] = None
        assert len(self.claims) <= len(self.owned) * MAX_SEAT_CLAIMS
        assert all(
            holder == seat or not self.overlaps(found, other) for holder, other in self.claims
        )
        return Reply(200, "", seat, tuple(holder for holder, _ in expired))

    def release(self, seat: str, path: str) -> Reply:
        self.assert_touched(seat)
        found = normalize_claim(path)
        if found is None:
            return Reply(400, "bad_path", "", ())
        slashed = found + "/"
        bare = (seat, found) not in self.claims and not found.endswith("/")
        if bare and (seat, slashed) in self.claims:
            found = slashed
        if (seat, found) not in self.claims:
            return Reply(404, "not_found", "", ())
        del self.claims[(seat, found)]
        assert (seat, path) not in self.claims and found in (path, slashed)
        return Reply(200, "", seat, ())

    def push(self, seat: str, paths: Sequence[str]) -> Reply:
        self.assert_touched(seat)
        assert not isinstance(paths, str), "a push needs a list of 1 or more paths"
        assert 0 < len(paths) <= MAX_PUSH_PATHS, "a push needs 1 or more paths, 10,000 at most"
        for path in paths:
            if not is_normal(path) or path.endswith("/"):
                return Reply(400, "bad_path", "", ())
        for path in paths:
            if not path_owned(path, self.owned[seat]):
                return Reply(403, "not_owner", "", ())
        if self.plan.rule != "free":
            mine = [claimed for holder, claimed in self.claims if holder == seat]
            for path in paths:
                if not path_owned(path, mine):
                    return Reply(403, "unclaimed", "", ())
        return Reply(200, "", seat, ())

    def holders(self) -> dict[str, str]:
        table: dict[str, str] = {}
        for holder, path in self.claims:
            assert path not in table
            table[path] = holder
        return table
