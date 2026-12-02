from __future__ import annotations

import errno
import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from evallab.queue import DirectoryQueue
from evallab.sim.engine import Fault, ProcessCrash, Simulation, VirtualRuntime, spec_for

_TTL = 8
_WORKERS = (11, 12, 13)
_HOSTILE_GENERATION = "a" * 32
_HOSTILE_ARTIFACTS = (
    ("truncated", b'{"spec_id":"lease-job","pid":'),
    ("malformed", b"{not-json"),
    ("array-root", b"[]"),
    ("number-root", b"42"),
    ("null-root", b"null"),
    ("invalid-utf8", b"\xff\xfe"),
)


class _LeaseRuntime(VirtualRuntime):
    lease_io_fault: Literal["none", "eacces"] = "none"

    def write_lease(self, descriptor: int, payload: bytes) -> None:
        if self.lease_io_fault == "eacces":
            self.lease_io_fault = "none"
            super().heartbeat(descriptor)
            raise OSError(errno.EACCES, "simulated lease write denial")
        super().write_lease(descriptor, payload)

    def heartbeat(self, descriptor: int) -> None:
        if self.lease_io_fault == "eacces":
            self.lease_io_fault = "none"
            raise OSError(errno.EACCES, "simulated lease heartbeat denial")
        super().heartbeat(descriptor)


@dataclass(frozen=True, slots=True)
class Lease:
    generation: str | None
    worker: int
    mtime: int


class LeaseSimulation:
    def __init__(self, sim: Simulation, root: Path) -> None:
        self.sim = sim
        runtime = _LeaseRuntime(sim.rng)
        runtime.seconds = sim.runtime.seconds
        runtime.lease_fault = sim.runtime.lease_fault
        runtime.event_fault = sim.runtime.event_fault
        sim.runtime = runtime
        self.runtime = runtime
        self.queue = DirectoryQueue(root, runtime=runtime)
        self.spec = spec_for("lease-job").model_copy(update={"spec_id": "lease-job"})
        self.input_spec = self.spec.model_copy(deep=True)
        self.other_spec = self.spec.model_copy(update={"spec_id": "other-job"})
        self.path = self.queue.lease_path(self.spec)
        self.lease: Lease | None = None
        self.cancels: dict[str, str] = {}
        self.handles: dict[int, str] = {}
        self.messages: list[str] = []
        self.grouped_trace = False

    def trace(self, action: str, **fields: object) -> None:
        if not self.grouped_trace:
            self.sim.begin(action, **fields)
            return
        self.sim.note(
            step=self.sim.step,
            subsystem=self.sim.subsystem,
            time=self.runtime.seconds,
            action=action,
            **fields,
        )

    def run(self) -> None:
        rng = self.sim.rng
        first, second, third = rng.sample(_WORKERS, 3)
        self.claim(first)
        old = self.handles[first]
        self.cancel()
        self.crash(first)
        self.advance(_TTL)
        self.claim(second)
        self.advance(1)
        self.claim(second)
        self.cancel()
        self.heartbeat(old)
        self.release(old)
        self.release(self.handles[second])
        self.claim(third, rng.choice(("torn", "disk-full")))
        self.cancel()
        self.advance(_TTL + 1)
        self.claim(first)
        for _ in range(24):
            self.interleave()
        if self.lease is not None:
            expiry = self.lease.mtime + _TTL + 1
            self.advance(max(0, expiry - self.sim.runtime.seconds))
            self.claim(rng.choice(_WORKERS))
        if self.lease is not None and self.lease.generation is not None:
            self.release(self.lease.generation)
        for token in sorted(self.cancels):
            self.release(token)
        self.trace("lease-drained")
        self.check()
        self.sim.require(self.lease is None and not self.cancels, "lease_drained")
        random_state = rng.getstate()
        seconds = self.runtime.seconds
        self.grouped_trace = True
        try:
            self.sim.begin("hostile-track")
            self.hostile()
            self.sim.begin("zombie-track")
            self.zombies()
        finally:
            self.grouped_trace = False
            rng.setstate(random_state)
            self.runtime.seconds = seconds
            self.runtime.lease_fault = "none"
            self.runtime.lease_io_fault = "none"
            self.runtime.event_fault = "none"

    def interleave(self) -> None:
        rng = self.sim.rng
        worker = rng.choice(_WORKERS)
        action = rng.randrange(6)
        token = self.handles.get(worker) or rng.choice(self.messages)
        if action == 0:
            self.advance(rng.randint(-3, _TTL * 2))
        elif action == 1:
            self.claim(worker, rng.choice(("none", "none", "none", "torn", "disk-full")))
        elif action == 2:
            self.heartbeat(token)
        elif action == 3:
            self.release(token)
        elif action == 4:
            self.cancel()
        else:
            self.crash(worker)

    def stale(self) -> bool:
        return self.lease is None or self.sim.runtime.seconds - self.lease.mtime > _TTL

    def claim(self, worker: int, fault: Fault | Literal["eacces"] = "none") -> None:
        sim = self.sim
        token = sim.runtime.new_generation()
        self.trace("claim", worker=worker, generation=token, fault=fault)
        expected = ("claimed" if fault == "none" else fault) if self.stale() else "blocked"
        self.runtime.lease_fault = "none" if fault == "eacces" else fault
        self.runtime.lease_io_fault = "eacces" if fault == "eacces" else "none"
        try:
            path = self.queue.acquire_lease(
                self.spec, owner_pid=worker, stale_seconds=_TTL, lease_generation=token
            )
            outcome = "blocked" if path is None else "claimed"
        except ProcessCrash:
            outcome = "torn"
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                outcome = "disk-full"
            elif exc.errno == errno.EACCES:
                outcome = "eacces"
            else:
                raise
        finally:
            self.runtime.lease_fault = "none"
            self.runtime.lease_io_fault = "none"
        sim.require(outcome == expected, "exclusive_lease_claim")
        if expected != "blocked":
            self.lease = Lease(token if fault == "none" else None, worker, sim.runtime.seconds)
        if expected == "claimed":
            self.handles[worker] = token
            self.messages.append(token)
        self.check()

    def cancel(self) -> None:
        self.trace("cancel")
        current = self.lease.generation if self.lease is not None else None
        self.sim.require(
            self.queue.request_cancel(self.spec) == bool(current), "cancel_fails_closed"
        )
        if current is not None:
            self.cancels.setdefault(current, self.runtime.now().isoformat())
        self.check()

    def heartbeat(self, token: str) -> None:
        self.trace("heartbeat", generation=token)
        lease = self.lease
        owns = lease is not None and lease.generation == token
        actual = self.queue.heartbeat_lease(self.spec, lease_generation=token)
        self.sim.require(actual == owns, "heartbeat_fences_stale_generation")
        if owns and lease is not None:
            self.lease = replace(lease, mtime=self.sim.runtime.seconds)
        self.check()

    def heartbeat_eacces(self, token: str) -> None:
        self.trace("heartbeat-eacces", generation=token)
        self.runtime.lease_io_fault = "eacces"
        try:
            actual = self.queue.heartbeat_lease(self.spec, lease_generation=token)
        finally:
            self.runtime.lease_io_fault = "none"
        self.sim.require(not actual, "eacces_heartbeat_fails_closed")
        self.check()

    def release(self, token: str) -> None:
        self.trace("release", generation=token)
        owns = self.lease is not None and self.lease.generation == token
        actual = self.queue.release_lease(self.spec, lease_generation=token)
        self.sim.require(actual == owns, "release_fences_stale_generation")
        if owns:
            self.lease = None
        self.cancels.pop(token, None)
        self.check()

    def advance(self, seconds: int) -> None:
        self.trace("clock", seconds=seconds)
        self.sim.runtime.seconds += seconds
        self.check()

    def crash(self, worker: int) -> None:
        self.trace("crash-and-restart", worker=worker)
        self.handles.pop(worker, None)
        self.queue = DirectoryQueue(self.queue.root, runtime=self.sim.runtime)
        self.check()

    def cancel_markers(self) -> list[Path]:
        return sorted(self.path.parent.glob(f"{self.path.name}.cancel.*"))

    def hostile(self) -> None:
        for name, payload in _HOSTILE_ARTIFACTS:
            self.hostile_artifact(name, payload, False)
            self.hostile_cancel_artifact(name, payload)
        base: dict[str, object] = {
            "spec_id": self.spec.spec_id,
            "pid": 11,
            "acquired_at": "2023-11-14T22:13:20+00:00",
            "lease_generation": _HOSTILE_GENERATION,
        }
        self.hostile_artifact("trailing-garbage", json.dumps(base).encode() + b"\x00junk", False)
        for name, generation in (
            ("missing", None), ("malformed", "not-a-generation"),
            ("empty", ""), ("oversized", _HOSTILE_GENERATION * 128),
        ):
            record = dict(base)
            if generation is None:
                del record["lease_generation"]
            else:
                record["lease_generation"] = generation
            self.hostile_artifact(
                f"lease-generation-{name}", json.dumps(record).encode(), False
            )
        numeric_cases = (
            ("bool", True), ("negative", -1), ("zero", 0), ("non-int", "11"),
            ("nan", float("nan")), ("infinity", float("inf")), ("negative-infinity", -float("inf")),
        )
        for field in ("pid", "acquired_at"):
            for label, value in numeric_cases:
                record = dict(base)
                record[field] = value
                self.hostile_artifact(
                    f"{field}-{label}", json.dumps(record).encode(), True
                )
        for name, generation in (("missing", None), ("mismatched", "0" * 32)):
            record: dict[str, object] = {"spec_id": self.spec.spec_id}
            if generation is not None:
                record["lease_generation"] = generation
            self.hostile_cancel_artifact(
                f"cancel-generation-{name}", json.dumps(record).encode()
            )
        for name, spec_id in (("missing", None), ("mismatched", self.other_spec.spec_id)):
            record = {}
            if spec_id is not None:
                record["spec_id"] = spec_id
            self.hostile_cancel_artifact(
                f"cancel-spec-{name}", json.dumps(record).encode(), bind_generation=True
            )
            lease_record = dict(base)
            del lease_record["spec_id"]
            lease_record.update(record)
            self.hostile_artifact(f"lease-spec-{name}", json.dumps(lease_record).encode(), True)
        self.hostile_lease_path("symlink")
        self.hostile_lease_path("broken-symlink")
        self.hostile_lease_path("directory")
        self.hostile_cancel_path(True)
        self.hostile_cancel_path(False)
        self.trace("hostile-drained")
        self.check()
        self.sim.require(not self.queue.list_leases(), "hostile_clean_drain")

    def hostile_artifact(self, name: str, payload: bytes, readable: bool) -> None:
        sim = self.sim
        self.trace("hostile-lease-artifact", artifact=name)
        self.path.write_bytes(payload)
        os.utime(self.path, (self.runtime.seconds, self.runtime.seconds))
        expected = _HOSTILE_GENERATION if readable else None
        sim.require(self.queue.lease_generation(self.other_spec) is None, "hostile_no_foreign_lease")
        sim.require(
            not self.queue.release_lease(self.other_spec, lease_generation=_HOSTILE_GENERATION),
            "hostile_release_bound_to_path",
        )
        sim.require(self.queue.lease_generation(self.spec) == expected, "hostile_generation")
        sim.require(self.queue.request_cancel(self.spec) == readable, "hostile_cancel_closed")
        actual = self.queue.heartbeat_lease(self.spec, lease_generation=_HOSTILE_GENERATION)
        sim.require(actual == readable, "hostile_heartbeat_closed")
        sim.require(not self.queue.is_lease_stale(self.path, stale_seconds=_TTL), "hostile_fresh")
        blocked = self.queue.acquire_lease(
            self.spec, owner_pid=12, stale_seconds=_TTL, lease_generation="b" * 32
        )
        sim.require(blocked is None, "hostile_no_dual_ownership")
        sim.require(not self.queue.release_lease(self.spec, lease_generation="0" * 32), "hostile_stale_release")
        released = self.queue.release_lease(self.spec, lease_generation=_HOSTILE_GENERATION)
        sim.require(released == readable, "hostile_release_recovery")
        if not readable:
            self.runtime.seconds += _TTL + 1
        token = self.runtime.new_generation()
        recovered = self.queue.acquire_lease(
            self.spec, owner_pid=13, stale_seconds=_TTL, lease_generation=token
        )
        sim.require(recovered == self.path, "hostile_deterministic_recovery")
        sim.require(self.queue.list_leases() == [self.path], "hostile_single_recovered_lease")
        sim.require(self.queue.lease_generation(self.path) == token, "hostile_recovery_generation")
        sim.require(json.loads(self.path.read_bytes())["spec_id"] == self.spec.spec_id, "recovered_spec_id")
        sim.require(self.queue.release_lease(self.spec, lease_generation=token), "hostile_recovery_release")
        sim.require(not self.cancel_markers(), "hostile_artifact_markers_drained")
        sim.note(artifact=name, readable=readable, recovered=True)

    def hostile_cancel_artifact(
        self, name: str, payload: bytes, *, bind_generation: bool = False
    ) -> None:
        sim = self.sim
        self.trace("hostile-cancel-artifact", artifact=name)
        token = self.runtime.new_generation()
        acquired = self.queue.acquire_lease(
            self.spec, owner_pid=11, stale_seconds=_TTL, lease_generation=token
        )
        sim.require(acquired == self.path, "hostile_cancel_setup_claimed")
        if bind_generation:
            record = json.loads(payload)
            record["lease_generation"] = token
            payload = json.dumps(record).encode()
        marker = self.queue.cancel_path(self.spec, lease_generation=token)
        marker.write_bytes(payload)
        sim.require(not self.queue.request_cancel(self.spec), "malformed_cancel_fails_closed")
        sim.require(self.queue.heartbeat_lease(self.spec, lease_generation=token), "cancel_artifact_owner_alive")
        blocked = self.queue.acquire_lease(
            self.spec, owner_pid=12, stale_seconds=_TTL, lease_generation="c" * 32
        )
        sim.require(blocked is None, "cancel_artifact_no_dual_ownership")
        sim.require(not self.queue.release_lease(self.spec, lease_generation="0" * 32), "cancel_artifact_stale_release")
        sim.require(self.queue.release_lease(self.spec, lease_generation=token), "cancel_artifact_release")
        sim.require(not self.queue.list_leases() and not self.cancel_markers(), "cancel_artifact_drained")
        sim.note(artifact=name, rejected=True, drained=True)

    @staticmethod
    def target_snapshot(path: Path) -> tuple[int, int, int, bytes] | None:
        try:
            state = path.lstat()
        except FileNotFoundError:
            return None
        return state.st_ino, state.st_ctime_ns, state.st_mtime_ns, path.read_bytes()

    def hostile_lease_path(self, kind: Literal["symlink", "broken-symlink", "directory"]) -> None:
        sim = self.sim
        self.trace("hostile-lease-path", kind=kind)
        sentinel = self.queue.root.parent / f"lease-{kind}-sentinel"
        if kind == "symlink":
            sentinel.write_bytes(b"external-sentinel")
            os.utime(sentinel, (self.runtime.seconds, self.runtime.seconds))
        elif kind == "broken-symlink":
            sentinel = self.path.with_name("missing-lease-target")
        before = self.target_snapshot(sentinel)
        sim.require((before is not None) == (kind == "symlink"), "lease_target_fixture")
        if kind != "directory":
            self.path.symlink_to(sentinel)
        else:
            self.path.mkdir()
        token = "d" * 32
        sim.require(self.queue.lease_generation(self.path) is None, "hostile_path_generation_closed")
        sim.require(not self.queue.request_cancel(self.spec), "hostile_path_cancel_closed")
        sim.require(not self.queue.heartbeat_lease(self.spec, lease_generation=token), "hostile_path_heartbeat_closed")
        sim.require(not self.queue.release_lease(self.spec, lease_generation=token), "hostile_path_release_closed")
        sim.require(self.target_snapshot(sentinel) == before, "lease_target_untouched")
        if kind != "broken-symlink":
            blocked = self.queue.acquire_lease(self.spec, stale_seconds=_TTL, lease_generation="e" * 32)
            sim.require(blocked is None, "hostile_path_no_takeover_while_fresh")
            self.runtime.seconds += _TTL + 1
        else:
            sim.require(self.path.is_symlink(), "broken_lease_link_intact_before_recovery")
        replacement = self.runtime.new_generation()
        recovered = self.queue.acquire_lease(self.spec, stale_seconds=_TTL, lease_generation=replacement)
        if kind == "directory":
            sim.require(recovered is None, "lease_directory_fails_closed")
            self.path.rmdir()
            recovered = self.queue.acquire_lease(
                self.spec, stale_seconds=_TTL, lease_generation=replacement
            )
        sim.require(recovered == self.path, "hostile_path_cleanup_recovers")
        sim.require(self.path.is_file() and not self.path.is_symlink(), "recovery_creates_regular_lease")
        sim.require(self.target_snapshot(sentinel) == before, "lease_target_unchanged_by_recovery")
        sim.require(self.queue.list_leases() == [self.path], "hostile_path_single_owner")
        sim.require(self.queue.release_lease(self.spec, lease_generation=replacement), "hostile_path_release")
        sim.require(self.target_snapshot(sentinel) == before, "lease_target_unchanged_by_release")
        sim.require(not self.cancel_markers(), "hostile_lease_path_drained")
        sim.note(kind=kind, recovered=True)

    def hostile_cancel_path(self, escaping: bool) -> None:
        sim = self.sim
        kind = "symlink" if escaping else "directory"
        self.trace("hostile-cancel-path", kind=kind)
        token = self.runtime.new_generation()
        sim.require(
            self.queue.acquire_lease(self.spec, stale_seconds=_TTL, lease_generation=token)
            == self.path,
            "hostile_cancel_path_setup",
        )
        marker = self.queue.cancel_path(self.spec, lease_generation=token)
        sentinel = self.queue.root.parent / f"cancel-{kind}-sentinel"
        if escaping:
            sentinel.write_bytes(b"external-sentinel")
            marker.symlink_to(sentinel)
        else:
            marker.mkdir()
        sim.require(not self.queue.request_cancel(self.spec), "hostile_cancel_path_closed")
        sim.require(self.queue.heartbeat_lease(self.spec, lease_generation=token), "hostile_cancel_path_owner_alive")
        blocked = self.queue.acquire_lease(self.spec, stale_seconds=_TTL, lease_generation="f" * 32)
        sim.require(blocked is None, "hostile_cancel_path_single_owner")
        sim.require(not self.queue.release_lease(self.spec, lease_generation="0" * 32), "hostile_cancel_path_stale_release")
        if escaping:
            sim.require(sentinel.read_bytes() == b"external-sentinel", "cancel_symlink_sentinel_safe")
        sim.require(self.queue.release_lease(self.spec, lease_generation=token), "hostile_cancel_path_release")
        if escaping:
            marker.unlink()
            sim.require(sentinel.read_bytes() == b"external-sentinel", "cancel_symlink_sentinel_preserved")
            sentinel.unlink()
        else:
            marker.rmdir()
        replacement = self.runtime.new_generation()
        sim.require(
            self.queue.acquire_lease(self.spec, stale_seconds=_TTL, lease_generation=replacement)
            == self.path,
            "hostile_cancel_path_reclaim",
        )
        sim.require(self.queue.request_cancel(self.spec), "hostile_cancel_cleanup_recovers")
        sim.require(self.queue.release_lease(self.spec, lease_generation=replacement), "hostile_cancel_final_release")
        sim.require(not self.queue.list_leases() and not self.cancel_markers(), "hostile_cancel_path_drained")
        sim.note(kind=kind, recovered=True)

    def zombies(self) -> None:
        first, second, third = _WORKERS
        self.claim(first)
        original = self.handles[first]
        self.cancel()
        self.advance(-3)
        self.cancel()
        self.claim(second)
        self.heartbeat(original)
        self.advance(_TTL)
        self.claim(second)
        self.advance(1)
        self.claim(second)
        successor = self.handles[second]
        self.sim.require(original != successor, "zombie_takeover_changes_generation")
        self.cancel()
        self.advance(1)
        self.cancel()
        self.heartbeat(original)
        self.release(original)
        self.advance(_TTL)
        self.claim(third)
        current = self.handles[third]
        self.sim.require(len({original, successor, current}) == 3, "three_distinct_generations")
        self.cancel()
        self.advance(1)
        self.cancel()
        for stale in (original, successor):
            self.heartbeat(stale)
            self.release(stale)
            self.release(stale)
        self.release(current)
        self.release(current)
        self.cancel()
        self.claim(third, "eacces")
        self.advance(_TTL + 1)
        self.claim(second, "disk-full")
        self.advance(_TTL + 1)
        self.claim(third)
        current = self.handles[third]
        self.claim(first, "eacces")
        self.heartbeat_eacces(current)
        self.heartbeat(current)
        for worker in (first, second):
            previous = self.lease.generation if self.lease is not None else None
            assert previous is not None
            self.cancel()
            self.release(previous)
            self.claim(worker)
            current = self.lease.generation if self.lease is not None else None
            self.sim.require(current is not None and current != previous, "rapid_reclaim_fences_generation")
            self.heartbeat(previous)
            self.release(previous)
        current = self.lease.generation if self.lease is not None else None
        assert current is not None
        self.release(current)
        for token in sorted(self.cancels):
            self.release(token)
        self.trace("zombie-drained")
        self.check()
        self.sim.require(
            self.lease is None and not self.cancels and not self.queue.list_leases(),
            "zombie_clean_drain",
        )

    def check(self) -> None:
        sim = self.sim
        sim.require(self.spec == self.input_spec, "lease_input_spec_unchanged")
        lease = self.lease
        paths = self.queue.list_leases()
        sim.require(paths == ([] if lease is None else [self.path]), "lease_file_cardinality")
        generation = self.queue.lease_generation(self.path)
        sim.require(generation == (lease.generation if lease else None), "lease_generation_durable")
        sim.require(
            self.queue.is_lease_stale(self.path, stale_seconds=_TTL) == self.stale(), "lease_expiry"
        )
        if lease is not None and generation is not None:
            payload = json.loads(self.path.read_bytes())
            sim.require(payload["pid"] == lease.worker, "lease_owner_durable")
            sim.require(self.path.stat().st_mtime == lease.mtime, "lease_mtime_durable")
        marker_generations = []
        for marker in self.cancel_markers():
            payload = json.loads(marker.read_bytes())
            token = payload["lease_generation"]
            sim.require(
                marker.name == f"{self.path.name}.cancel.{token}"
                and payload["spec_id"] == self.spec.spec_id,
                "cancel_marker_bound_to_generation",
            )
            sim.require(
                payload == {
                    "lease_generation": token,
                    "spec_id": self.spec.spec_id,
                    "requested_at": self.cancels.get(token),
                },
                "cancel_marker_contents_durable",
            )
            marker_generations.append(token)
        sim.require(marker_generations == sorted(self.cancels), "cancel_markers_durable")
        sim.note(generation=generation, stale=self.stale(), cancels=marker_generations)
