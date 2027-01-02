from __future__ import annotations

from collections.abc import Mapping, Sequence

from . import hub as hub_module
from .hub import Hub, Reply, normalize_claim, path_owned, paths_disjoint
from .plan import Plan


class _AtLimit(Hub):
    def stale(self, seat: str) -> bool:
        if self.plan.lease_sec > 0 and self.idle(seat) >= self.plan.lease_sec:
            return True
        return self.plan.quiet_sec > 0 and self.quiet(seat) >= self.plan.quiet_sec


class _FloatTime(Hub):
    def stale(self, seat: str) -> bool:
        idle = self.now - self.beat.get(seat, 0) / 10
        quiet = self.now - self.seen.get(seat, 0) / 10
        late = self.plan.quiet_sec > 0 and quiet > self.plan.quiet_sec
        return late or 0 < self.plan.lease_sec < idle


class _EagerExpiry(Hub):
    def touch(self, seat: str, now: float, beat: bool = False) -> None:
        super().touch(seat, now, beat)
        for key in [key for key in self.claims if key[0] != seat and self.stale(key[0])]:
            del self.claims[key]


class _NoSlash(Hub):
    @staticmethod
    def overlaps(left: str, right: str) -> bool:
        first, second = left.rstrip("/"), right.rstrip("/")
        return first.startswith(second) or second.startswith(first)


class _BeatIsCall(Hub):
    def touch(self, seat: str, now: float, beat: bool = False) -> None:
        super().touch(seat, now, False)


class NoPushCheck(Hub):
    def push(self, seat: str, paths: Sequence[str]) -> Reply:
        return Reply(200, "", seat, ())


class _EndsBeforeConflict(Hub):
    def claim(self, seat: str, path: str) -> Reply:
        found = normalize_claim(path)
        if found is not None and self.owns(seat, found):
            others = [
                key for key in self.claims if key[0] != seat and self.overlaps(found, key[1])
            ]
            if any(not self.stale(holder) for holder, _ in others):
                for key in [key for key in others if self.stale(key[0])]:
                    del self.claims[key]
        return super().claim(seat, path)


class _NeverCalledIsFresh(Hub):
    def idle(self, seat: str) -> float:
        return super().idle(seat) if seat in self.beat else 0.0

    def quiet(self, seat: str) -> float:
        return super().quiet(seat) if seat in self.seen else 0.0


class _PushTakesAnyPath(Hub):
    def push(self, seat: str, paths: Sequence[str]) -> Reply:
        reply = super().push(seat, paths)
        mine = [claimed for holder, claimed in self.claims if holder == seat]
        covered = all(any(path.startswith(claimed) for claimed in mine) for path in paths)
        return Reply(200, "", seat, ()) if reply.reason == "bad_path" and covered else reply


class _PushTakesString(Hub):
    def push(self, seat: str, paths: Sequence[str]) -> Reply:
        return super().push(seat, tuple(paths))


class _OwnsTakesAnyPath(Hub):
    def owns(self, seat: str, path: str) -> bool:
        if normalize_claim(path) == path:
            return super().owns(seat, path)
        return any(path.startswith(prefix) for prefix in self.owned[seat])


class _NonePathPasses(Hub):
    def push(self, seat: str, paths: Sequence[str]) -> Reply:
        self.assert_touched(seat)
        for path in () if isinstance(paths, str) else paths:
            if normalize_claim(path) != path or path.endswith("/"):
                return Reply(400, "bad_path", "", ())
        return super().push(seat, paths)


class _OwnsTakesNone(Hub):
    def owns(self, seat: str, path: str) -> bool:
        folder = normalize_claim(path) == path and path.endswith("/")
        return super().owns(seat, path) and (folder or not path.endswith("/"))


class _NoneShareSorted(Hub):
    def __init__(self, plan: Plan, shares: Mapping[str, tuple[str, ...]]) -> None:
        every = sorted(prefix for prefixes in shares.values() for prefix in prefixes)
        assert all(normalize_claim(prefix) == prefix for prefix in every)
        assert paths_disjoint(every)
        super().__init__(plan, shares)


class _SubclassPathPasses(Hub):
    def push(self, seat: str, paths: Sequence[str]) -> Reply:
        plain = isinstance(paths, str) or not all(isinstance(path, str) for path in paths)
        return super().push(seat, paths if plain else [str(path) for path in paths])


class _FileBesideFolder(Hub):
    @staticmethod
    def overlaps(left: str, right: str) -> bool:
        return left == right or any(
            outer.endswith("/") and inner.startswith(outer)
            for outer, inner in ((left, right), (right, left))
        )


class _FileAbovePath(Hub):
    @staticmethod
    def overlaps(left: str, right: str) -> bool:
        twins = left.rstrip("/") == right.rstrip("/")
        return twins or _FileBesideFolder.overlaps(left, right)


class _CaseIgnored(Hub):
    @staticmethod
    def overlaps(left: str, right: str) -> bool:
        return Hub.overlaps(left.lower(), right.lower())


class _PushByOverlap(Hub):
    def push(self, seat: str, paths: Sequence[str]) -> Reply:
        reply = super().push(seat, paths)
        mine = [claimed for holder, claimed in self.claims if holder == seat]
        if reply.reason != "unclaimed":
            return reply
        near = all(any(self.overlaps(claimed, path) for claimed in mine) for path in paths)
        return Reply(200, "", seat, ()) if near else reply


class _LimitBeforeChecks(Hub):
    def claim(self, seat: str, path: str) -> Reply:
        held = [claimed for holder, claimed in self.claims if holder == seat]
        full = len(held) >= hub_module.MAX_SEAT_CLAIMS and path not in held
        return Reply(429, "quota", "", ()) if full else super().claim(seat, path)


class _LimitForAllSeats(Hub):
    def claim(self, seat: str, path: str) -> Reply:
        before = dict(self.claims)
        reply = super().claim(seat, path)
        if len(self.claims) > max(len(before), hub_module.MAX_SEAT_CLAIMS):
            self.claims = before
            return Reply(429, "quota", "", ())
        return reply


class _RenewalNeedsRoom(Hub):
    def claim(self, seat: str, path: str) -> Reply:
        held = [claimed for holder, claimed in self.claims if holder == seat]
        full = len(held) >= hub_module.MAX_SEAT_CLAIMS and path in held
        return Reply(429, "quota", "", ()) if full else super().claim(seat, path)


class _NegativeTime(Hub):
    def touch(self, seat: str, now: float, beat: bool = False) -> None:
        super().touch(seat, max(now, 0) if type(now) in (int, float) else now, beat)


class _SharesMayOverlap(Hub):
    @staticmethod
    def disjoint(prefixes: Sequence[str]) -> bool:
        return len(prefixes) > 0


class _ShareBelowFile(Hub):
    @staticmethod
    def disjoint(prefixes: Sequence[str]) -> bool:
        names = [prefix.rstrip("/") for prefix in prefixes]
        folders = [prefix for prefix in prefixes if prefix.endswith("/")]
        inside = any(path_owned(name, folders) for name in names)
        return len(set(names)) == len(names) and not inside


class _NoTouchNeeded(Hub):
    def assert_touched(self, seat: str) -> None:
        assert seat in self.seen


class _LimitsUnchecked(Hub):
    @staticmethod
    def assert_limits(plan: Plan) -> None:
        assert plan.lease_sec >= 0


class _ClockGoesBack(Hub):
    def touch(self, seat: str, now: float, beat: bool = False) -> None:
        super().touch(seat, max(now, self.now), beat)


class _LockEnds(Hub):
    def stale(self, seat: str) -> bool:
        return super().stale(seat) or (self.plan.rule == "lock" and self.idle(seat) > 3_600)


class _FreeNeedsClaim(Hub):
    def push(self, seat: str, paths: Sequence[str]) -> Reply:
        reply = super().push(seat, paths)
        empty = self.plan.rule == "free" and seat not in {holder for holder, _ in self.claims}
        return Reply(403, "unclaimed", "", ()) if empty and reply.status == 200 else reply


BUGS: tuple[tuple[str, type[Hub]], ...] = (
    ("at_limit", _AtLimit),
    ("float_time", _FloatTime),
    ("eager_expiry", _EagerExpiry),
    ("overlap_without_slash", _NoSlash),
    ("beat_counts_as_call", _BeatIsCall),
    ("push_check_skipped", NoPushCheck),
    ("ends_claims_before_conflict", _EndsBeforeConflict),
    ("never_called_is_fresh", _NeverCalledIsFresh),
    ("push_takes_any_path", _PushTakesAnyPath),
    ("push_takes_a_string", _PushTakesString),
    ("owns_takes_any_path", _OwnsTakesAnyPath),
    ("none_path_passes", _NonePathPasses),
    ("owns_takes_none", _OwnsTakesNone),
    ("none_share_passes", _NoneShareSorted),
    ("subclass_path_passes", _SubclassPathPasses),
    ("file_beside_folder", _FileBesideFolder),
    ("file_above_path", _FileAbovePath),
    ("case_ignored", _CaseIgnored),
    ("push_covered_by_overlap", _PushByOverlap),
    ("limit_before_checks", _LimitBeforeChecks),
    ("limit_for_all_seats", _LimitForAllSeats),
    ("renewal_needs_room", _RenewalNeedsRoom),
    ("negative_time", _NegativeTime),
    ("shares_may_overlap", _SharesMayOverlap),
    ("share_below_a_file", _ShareBelowFile),
    ("no_touch_needed", _NoTouchNeeded),
    ("limits_unchecked", _LimitsUnchecked),
    ("clock_goes_back", _ClockGoesBack),
    ("lock_ends", _LockEnds),
    ("free_needs_claim", _FreeNeedsClaim),
)
