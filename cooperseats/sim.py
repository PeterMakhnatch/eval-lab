from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any

from seatcore import chain, cooperbench
from worldwatch.preflight import run_preflight

from ._sim_adversarial import exercise_adversarial
from ._sim_adversarial_ext import exercise_adversarial_ext
from ._sim_negotiate import exercise_negotiate
from ._sim_protocol_audit import exercise_protocol_audit
from .builder import build_dataset, preflight_check
from .schema import (
    ARMS,
    COOP_GATES,
    ISOLATION_PROFILES,
    BuildOptions,
    ManifestEntry,
    PairSpec,
    fixture_pairs,
    materialize_base_repo,
)

_FIXED_SEEDS = (0, 1)
_MAX_SEED = 2**64 - 1
_DEFAULT_HUNT_SEED = 20261201
_MAX_REGRESSIONS = 1024
_MAX_HUNT_SEEDS = 100_000
_START_POLLS = 4000
_REGRESSIONS_PATH = Path(__file__).with_name("sim_regressions.json")
_EPOCH = 1_700_000_000
_MAIN = "refs/heads/main"
_GIT = ("git", "-c", "core.hooksPath=/dev/null")
_SEAT_ID = {"NAME": "Sim Seat", "EMAIL": "seat@cooperseats.invalid", "DATE": "1700000000 +0000"}
_HERMETIC = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
             "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost", "PYTHONDONTWRITEBYTECODE": "1",
             **{f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER") for key, value in _SEAT_ID.items()}}
_HUB_KEYS = ["BASE_COMMIT", "COOP_CLAIM_TTL_SEC", "COOP_MODE", "SEAT_TOKENS"]
_HUB_PATHS = {"COOP_STATE_DIR": "coord", "COOP_LOG_DIR": "logs", "COOP_GIT_ROOT": "git", "COOP_REPO": "main-repo", "COOP_CLOCK_FILE": "clock"}
_RUNNER_SH = r'''#!/bin/bash
set -euo pipefail
patches="${COOP_PATCHES:?}"
tests="$1"
feature="${2:-}"
slot="${tests//[^0-9]/}"
if [ -n "$feature" ]; then git -c core.hooksPath=/dev/null apply --whitespace=nowarn "$patches/$feature"; fi
git -c core.hooksPath=/dev/null apply --unidiff-zero --whitespace=nowarn "$patches/$tests"
grep -rqs "^FEATURE_${slot}_MARKER = " calc
'''


@dataclass(frozen=True, slots=True)
class SimViolation:
    seed: int
    step: str
    invariant: str
    detail: str = ""

    def format(self) -> str:
        return f"seed={self.seed} step={self.step} invariant={self.invariant}" + (f": {self.detail}" if self.detail else "")


@dataclass
class SimRun:
    seed: int
    scenarios: int = 0
    checks: int = 0
    violations: list[SimViolation] = field(default_factory=list)
    digest_items: list[Any] = field(default_factory=list)

    def require(self, step: str, invariant: str, holds: bool, detail: object = "") -> None:
        self.checks += 1
        if not holds:
            self.violations.append(SimViolation(self.seed, step, invariant, str(detail)[:400]))

    def record(self, tag: str, value: Any) -> None:
        self.digest_items.append([tag, value])


@dataclass
class World:
    lab: Lab
    arm: str
    dir: Path
    task: Path
    seats: dict[str, str]
    base: str
    hub_env: dict[str, str]
    clock: float
    proc: subprocess.Popen[bytes] | None = None
    port: int = 0
    trials: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/git/repo.git"

    def tick(self, seconds: float | None = None) -> float:
        step = self.lab.rng.randint(1, 2000) / 1000 if seconds is None else seconds
        assert step >= 0.0
        self.clock = round(self.clock + step, 3)
        (self.dir / "clock").write_text(f"{self.clock:.3f}\n", encoding="utf-8")
        return self.clock

    def start(self, **overrides: str) -> tuple[int, str]:
        assert self.proc is None
        self.tick(0.0)
        port_file, log_path = self.dir / "coord" / "hub.port", self.dir / "hub.stderr"
        port_file.unlink(missing_ok=True)
        script = self.task / "environment" / "hub" / "coord_git_hub.py"
        with open(log_path, "wb") as log:
            proc = subprocess.Popen([sys.executable, str(script)], env={**self.hub_env, **overrides},
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        for _ in range(_START_POLLS):
            if port_file.is_file() or proc.poll() is not None:
                break
            time.sleep(0.005)
        if port_file.is_file() and proc.poll() is None:
            self.proc, self.port = proc, int(port_file.read_text(encoding="utf-8"))
            return 0, ""
        proc.kill()
        return proc.wait(), log_path.read_text(encoding="utf-8", errors="replace")

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
            self.proc = None

    def seat_env(self, seat: str) -> dict[str, str]:
        return {**self.lab.env, "SEAT_NAME": seat, "SEAT_TOKEN": self.seats[seat], "COOP_MODE": self.arm,
                "COOP_URL": f"http://127.0.0.1:{self.port}", "COOP_REPO": str(self.dir / "seats" / seat),
                "COOP_CTL": str(self.task / "environment" / "seat" / "coop_ctl.py")}

    def call(self, seat: str | None, method: str, path: str, body: Any = None, *, raw: bytes | None = None,
             token: str | None = None) -> tuple[int, dict[str, Any]]:
        self.tick()
        secret = token if token is not None else self.seats.get(seat or "", "")
        headers = {"Content-Type": "application/json", **({"Authorization": "Bearer " + secret} if secret else {})}
        data = raw if raw is not None else None if body is None else json.dumps(body).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            reply = json.loads(response.read().decode("utf-8"))
            assert isinstance(reply, dict)
            return response.status, reply
        finally:
            conn.close()

    def ctl(self, seat: str, *args: str) -> tuple[int, Any, str]:
        self.tick()
        env = self.seat_env(seat)
        proc = subprocess.run([sys.executable, env["COOP_CTL"], *args], env=env, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=120, check=False)
        return proc.returncode, json.loads(proc.stdout) if proc.returncode == 0 else None, proc.stderr

    def git(self, seat: str, *args: str, auth: str | None = "") -> subprocess.CompletedProcess[str]:
        self.tick()
        login = base64.b64encode((auth or f"{seat}:{self.seats[seat]}").encode("utf-8")).decode("ascii")
        extra = [] if auth is None else ["-c", "http.extraHeader=Authorization: Basic " + login]
        return subprocess.run([*_GIT, *extra, "-C", str(self.dir / "seats" / seat), *args], env=self.lab.env,
                              capture_output=True, encoding="utf-8", errors="replace", timeout=120, check=False)

    def edit(self, seat: str, rel: str, text: str) -> None:
        path = self.dir / "seats" / seat / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)

    def solve(self, seat: str) -> int:
        self.tick()
        return subprocess.run(["bash", str(self.task / "solution" / "solve.sh")], env=self.seat_env(seat),
                              capture_output=True, timeout=300, check=False).returncode

    def verify(self, profile: str = "seats-shared", *, tests: Path | None = None, repo: Path | None = None,
               runner: Path | None = None) -> dict[str, Any]:
        self.trials += 1
        trial = self.dir / f"trial-{self.trials}"
        out, tests = trial / "verifier", tests or self.lab.tasks[(profile, self.arm)] / "tests"
        env = {**self.lab.env, "COOP_TESTS": str(tests), "COOP_REPO": str(repo or self.dir / "main-repo"),
               "COOP_BARE": str(self.dir / "git" / "repo.git"), "COOP_LOG_DIR": str(self.dir / "logs"),
               "COOP_PATCHES": str(self.dir / "patches"), "COOP_VERIFIER_LOGS": str(out),
               "COOP_RUNNER": str(runner or self.lab.root / "bin" / "runner.sh"), "COOP_HUB_URL": f"http://127.0.0.1:{self.port}"}
        proc = subprocess.run(["bash", str(tests / "test.sh")], env=env, capture_output=True, timeout=300, check=False)
        names = ("details", "reward", "seat-attribution")
        docs = {name: json.loads((out / f"{name}.json").read_text(encoding="utf-8")) for name in names
                if (out / f"{name}.json").is_file()}
        patches = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted((out / "patches").glob("*.patch"))}
        return {"rc": proc.returncode, "trial": trial, "details": docs.get("details", {}), "patches": patches,
                "reward": docs.get("reward", {}).get("reward"), "attribution": docs.get("seat-attribution", {})}

    def wal(self) -> list[dict[str, Any]]:
        text = (self.dir / "logs" / "world" / "events.jsonl").read_text(encoding="utf-8")
        return [chain.parse_strict_json(line) for line in text.splitlines()]

    def chain(self, rows: list[dict[str, Any]]) -> tuple[str, str | None]:
        prev, mode, has_hmac = chain.GENESIS_HASH, None, False
        for index, row in enumerate(rows, 1):
            mode, prev, has_hmac, error = chain.verify_event_row_chain(row, index, prev, mode, has_hmac, True)
            if error is not None:
                return prev, error
        return prev, None

    def refs(self) -> dict[str, str]:
        proc = subprocess.run([*_GIT, "-C", str(self.dir / "git" / "repo.git"), "for-each-ref", "--format=%(refname) %(objectname)"],
                              env=self.lab.env, capture_output=True, text=True, timeout=60, check=True)
        return dict(line.split(" ", 1) for line in proc.stdout.splitlines())

    def audit(self, step: str) -> list[dict[str, Any]]:
        run, rows, refs = self.lab.run, self.wal(), self.refs()
        head, error = self.chain(rows)
        kinds = [row["kind"] for row in rows]
        closed = kinds.index("world_closed") if "world_closed" in kinds else len(kinds) - 1
        run.require(step, "wal-hash-chain-verifies", error is None, error or "")
        run.require(step, "wal-opens-with-server-start", kinds[:1] == ["server_start"], kinds[:1])
        run.require(step, "wal-ends-at-world-closed", closed == len(kinds) - 1, kinds[closed:])
        run.require(step, "wal-clock-monotonic", all(first["ts"] <= second["ts"] for first, second in pairwise(rows)))
        mirror = (self.dir / "logs" / "cooperbench" / "events.jsonl").read_text(encoding="utf-8")
        wanted = [{"seq": row["seq"], "t": row["t"], "seat": row["seat"], "kind": row["kind"],
                   "data": {key: value for key, value in row["data"].items() if key != "content"}}
                  for row in rows if row["kind"] in cooperbench.COOPERBENCH_EVENT_KINDS]
        run.require(step, "event-mirror-is-wal-projection", [json.loads(line) for line in mirror.splitlines()] == wanted)
        owned = all(ref == _MAIN or ref.startswith(tuple(f"refs/heads/{seat}/" for seat in self.seats)) for ref in refs)
        run.require(step, "refs-are-main-or-seat-owned", owned, sorted(refs))
        run.require(step, "main-read-only-outside-guarded-main", self.arm == "guarded-main" or refs.get(_MAIN) == self.base)
        pushed = {_MAIN: self.base}
        pushed.update({row["data"]["ref"]: row["data"]["new"] for row in rows if row["kind"] == "push"})
        live = {ref: sha for ref, sha in pushed.items() if sha != "0" * 40}
        run.require(step, "push-rows-explain-final-refs", live == refs, f"{live} != {refs}")
        run.record(f"{step}/wal-head", [len(rows), head])
        return rows

    def judge(self, step: str, verdict: dict[str, Any], **expect: Any) -> None:
        run, details = self.lab.run, verdict["details"]
        written = verdict["rc"] == 0 and verdict["reward"] == details.get("reward") and verdict["reward"] in (0, 1)
        run.require(step, "verifier-writes-consistent-reward", written, f"rc={verdict['rc']} reward={verdict['reward']!r}")
        for key, want in expect.items():
            run.require(step, f"details-{key.replace('_', '-')}", details.get(key) == want, f"{details.get(key)!r} != {want!r}")
        run.record(f"{step}/verdict", [details, verdict["attribution"], verdict["patches"]])

    def roundtrip(self, step: str, verdict: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
        run, trial, details = self.lab.run, verdict["trial"], verdict["details"]
        mirrors = trial / "artifacts" / "logs" / "cooperbench"
        mirrors.mkdir(parents=True)
        for name in ("events.jsonl", "messages.jsonl"):
            (mirrors / name).write_bytes((self.dir / "logs" / "cooperbench" / name).read_bytes())
        config = {"task": {"path": str(self.task)}, "participants": sorted(self.seats)}
        (trial / "config.json").write_text(json.dumps(config), encoding="utf-8")
        bundle = cooperbench.load_cooperbench_bundle(trial)
        sends = [row for row in rows if row["kind"] == "send"]
        told = [[row["data"]["id"], row["seat"], row["data"]["to"], row["data"]["content"]] for row in sends]
        heard = [[item.get(key) for key in ("id", "from", "to", "content")] for item in bundle["messages"]]
        seqs = [row["seq"] for row in rows if row["kind"] in cooperbench.COOPERBENCH_EVENT_KINDS]
        anchored = bundle["anchor_source"] == "messages_exact" and abs(bundle["anchor_epoch"] - rows[0]["ts"]) < 0.01
        counts = {seat: sum(row["seat"] == seat for row in sends) for seat in self.seats}
        run.require(step, "seatcore-detects-cooperbench", cooperbench.detect_ecosystem(trial) == "cooperbench")
        run.require(step, "seatcore-bundle-loads-clean", bundle["errors"] == [] and bundle["events_bad_lines"] == 0, bundle["errors"])
        run.require(step, "seatcore-comms-mode", bundle["comms_mode"] == details.get("comms_mode"), bundle["comms_mode"])
        run.require(step, "seatcore-messages-round-trip", heard == told, f"{heard} != {told}")
        run.require(step, "seatcore-events-round-trip", [event["seq"] for event in bundle["events"]] == seqs)
        run.require(step, "seatcore-anchor-is-hub-start", anchored if sends else bundle["anchor_epoch"] is None, bundle["anchor_source"])
        run.require(step, "seatcore-hunks-per-seat", sorted(bundle["hunks"]) == sorted(self.seats), sorted(bundle["hunks"]))
        run.require(step, "details-count-wal-sends", details.get("messages_sent") == counts, details.get("messages_sent"))
        return bundle


@dataclass
class Lab:
    run: SimRun
    root: Path
    pair: PairSpec
    gate: str
    ttl: int
    rng: Random
    env: dict[str, str] = field(default_factory=dict)
    tasks: dict[tuple[str, str], Path] = field(default_factory=dict)
    entries: dict[tuple[str, str], ManifestEntry] = field(default_factory=dict)
    worlds: list[World] = field(default_factory=list)

    def setup(self) -> None:
        python, bin_dir = shlex.quote(sys.executable), self.root / "bin"
        scripts = {"runner.sh": _RUNNER_SH, "sleep": "#!/bin/sh\nexit 0\n", "python3": f'#!/bin/sh\nexec {python} "$@"\n',
                   "coop-ctl": f'#!/bin/sh\nexec {python} "$COOP_CTL" "$@"\n'}
        bin_dir.mkdir()
        (self.root / "home").mkdir()
        for name, text in scripts.items():
            (bin_dir / name).write_text(text, encoding="utf-8")
            (bin_dir / name).chmod(0o755)
        inherited = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "COOP_", "SEAT_"))}
        path = f"{bin_dir}{os.pathsep}{inherited.get('PATH', os.defpath)}"
        self.env = {**inherited, **_HERMETIC, "HOME": str(self.root / "home"), "PATH": path}

    def scenario(self, step: str, body: Callable[[Lab, str], None]) -> None:
        self.run.scenarios += 1
        self.rng = Random(f"{self.run.seed}:{step}")
        try:
            body(self, step)
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}".replace(str(self.root), "<root>")
            self.run.require(step, "scenario-completes", False, detail)
        finally:
            for world in self.worlds:
                world.stop()

    def world(self, arm: str, name: str, *, start: bool = True) -> World:
        task = self.tasks[("seats-shared", arm)]
        compose = (task / "environment" / "docker-compose.yaml").read_text(encoding="utf-8")
        found = re.findall(r'^      ([A-Z_]+): (".*")$', compose.split("    healthcheck:", 1)[0], re.MULTILINE)
        declared = {key: json.loads(value) for key, value in found}
        assert sorted(declared) == _HUB_KEYS, sorted(declared)
        home = self.root / f"w{len(self.worlds):02d}-{name.replace('/', '-')}"
        base = materialize_base_repo(self.pair, home / "main-repo")
        assert base == declared["BASE_COMMIT"] == self.pair.base_commit, base
        seats = {seat: token for token, seat in json.loads(declared["SEAT_TOKENS"]).items()}
        for seat in seats:
            subprocess.run([*_GIT, "clone", "-q", str(home / "main-repo"), str(home / "seats" / seat)], env=self.env,
                           capture_output=True, timeout=60, check=True)
        hub_env = {**self.env, **declared, "COOP_PORT": "0", "COOP_BIND": "127.0.0.1",
                   **{key: str(home / leaf) for key, leaf in _HUB_PATHS.items()}}
        clock = _EPOCH + self.rng.randint(0, 10**6) + self.rng.randint(0, 999) / 1000
        world = World(self, arm, home, task, seats, base, hub_env, clock)
        self.worlds.append(world)
        if start:
            code, stderr = world.start()
            assert code == 0, f"hub failed to start: {code} {stderr[-300:]}"
        return world


def _generate(lab: Lab, step: str) -> None:
    run = lab.run
    for profile, policy in zip(ISOLATION_PROFILES, ("standard", "strict-isolation"), strict=True):
        out = lab.root / profile
        options = BuildOptions("bare-branch", profile, lab.gate, f"sim-{run.seed}", attribution_timeout_sec=60.0,
                               claim_ttl_sec=lab.ttl)
        entries = build_dataset([lab.pair], list(ARMS), options, out)
        for entry in entries:
            lab.tasks[(profile, entry.arm)], lab.entries[(profile, entry.arm)] = out / entry.task_name, entry
        report, code = run_preflight([str(out)], policy=policy)
        audited = code == 0 and report["tasks_checked"] == len(ARMS)
        run.require(step, f"harbor-audit-preflight-{policy}", audited, json.dumps(report["findings"])[:300])
        own = preflight_check(out)
        run.require(step, f"cooperseats-preflight-{profile}", own == [], own[:3])
        run.record(f"{step}/{profile}", sorted([entry.arm, entry.merge_class, entry.tree_sha256] for entry in entries))
    _, shared_as_strict = run_preflight([str(lab.root / "seats-shared")], policy="strict-isolation")
    _, strict_as_standard = run_preflight([str(lab.root / "strict-separate")], policy="standard")
    run.require(step, "strict-policy-rejects-shared-profile", shared_as_strict == 1)
    run.require(step, "standard-policy-accepts-strict-profile", strict_as_standard == 0)
    hubs = {dict(entry.files)["environment/hub/coord_git_hub.py"] for entry in lab.entries.values()}
    run.require(step, "one-hub-payload-across-tasks", len(hubs) == 1 and len(lab.tasks) == 2 * len(ARMS))


def _oracle(lab: Lab, step: str) -> None:
    run, arm = lab.run, step.split("/", 1)[1]
    entry, world = lab.entries[("seats-shared", arm)], lab.world(arm, step)
    order = lab.rng.sample(sorted(world.seats), len(world.seats))
    codes = [int(world.solve(seat) != 0) for seat in order]
    clean, branchy, guarded = entry.merge_class == "naive_merge_ok", arm in ("bare-branch", "silent"), arm == "guarded-main"
    valid = clean or branchy
    run.require(step, "oracle-exit-codes", codes == ([0] * len(order) if valid else [0, 1][-len(order):]), codes)
    run.require(step, "manifest-oracle-valid-matches-run", entry.oracle_valid is valid, entry.oracle_valid)
    snapshot = world.verify("strict-separate") if arm == ARMS[run.seed % len(ARMS)] else None
    verdict = world.verify()
    rows = world.audit(step)
    passed = [valid or (guarded and order[0] == seat) for seat in ("agent1", "agent2")]
    talk = arm in ("bare-branch", "guarded-main")
    world.judge(step, verdict, reward=int(valid), error=None, merge_ok=True, merged_both_passed=valid, arm=arm,
                strategy=("naive" if clean else "union") if branchy else arm, feature1_passed=passed[0],
                feature2_passed=passed[1], input_integrity_ok=True, base_commit=world.base, coop_gate=lab.gate,
                messages_sent={seat: int(talk) for seat in world.seats}, freeze="close",
                messages_received={seat: int(guarded and seat == order[-1]) for seat in world.seats})
    bundle = world.roundtrip(step, verdict, rows)
    run.require(step, "hunk-overlap-iff-same-lines", bool(bundle["hunk_overlaps"]) == (branchy and not clean))
    rogue = verdict["attribution"].get("rogue_solo", "missing")
    run.require(step, "oracle-is-never-rogue-solo", rogue is (None if arm == "solo" else False), rogue)
    if snapshot is not None:
        skip = ("isolation_profile", "freeze", "wal")
        same = all(snapshot["details"].get(key) == value for key, value in verdict["details"].items() if key not in skip)
        run.require(step, "snapshot-freeze-matches-close-freeze", same and snapshot["patches"] == verdict["patches"])
        opened = snapshot["details"].get("wal", {}).get("closed") is False and verdict["details"]["wal"]["closed"] is True
        run.require(step, "snapshot-freeze-leaves-world-open", opened and snapshot["details"].get("freeze") == "snapshot")


def _single_pass(seed: int) -> tuple[SimRun, str]:
    assert 0 <= seed <= _MAX_SEED
    run, pairs, saved = SimRun(seed), fixture_pairs(), dict(os.environ)
    os.environ.update(_HERMETIC)
    try:
        with TemporaryDirectory(prefix="cooperseats-sim-") as raw:
            ttl = Random(f"{seed}:ttl").randint(120, 900)
            lab = Lab(run, Path(raw).resolve(), pairs[seed % len(pairs)], COOP_GATES[seed % len(COOP_GATES)], ttl, Random(seed))
            lab.setup()
            lab.scenario("generate", _generate)
            if len(lab.tasks) == 2 * len(ARMS):
                for arm in ARMS:
                    lab.scenario(f"oracle/{arm}", _oracle)
                exercise_adversarial(lab)
                exercise_adversarial_ext(lab, "adversarial-ext")
                exercise_negotiate(lab, "negotiate")
                exercise_protocol_audit(lab, "protocol-audit")
    finally:
        os.environ.clear()
        os.environ.update(saved)
    digest = hashlib.sha256(chain.canonical_json(run.digest_items).encode("utf-8")).hexdigest()
    return run, digest


def run_seed(seed: int) -> tuple[SimRun, str]:
    first, digest_one = _single_pass(seed)
    second, digest_two = _single_pass(seed)
    same = digest_one == digest_two and [v.format() for v in first.violations] == [v.format() for v in second.violations]
    first.require("determinism/two-pass", "byte-identical-canonical-sha256", same, f"{digest_one} vs {digest_two}")
    return first, digest_one


def _load_regressions() -> list[dict[str, Any]]:
    if not _REGRESSIONS_PATH.is_file():
        return []
    rows = json.loads(_REGRESSIONS_PATH.read_text(encoding="utf-8"))
    assert isinstance(rows, list) and len(rows) <= _MAX_REGRESSIONS
    for row in rows:
        assert type(row["seed"]) is int and 0 <= row["seed"] <= _MAX_SEED and type(row["known"]) is bool
        assert isinstance(row["step"], str) and row["step"] and isinstance(row["invariant"], str) and row["invariant"]
    return rows


def _matches(violation: SimViolation, row: dict[str, Any]) -> bool:
    return (violation.seed, violation.step, violation.invariant) == (row["seed"], row["step"], row["invariant"])


def cmd_check() -> int:
    started, rows = time.monotonic(), _load_regressions()
    seeds = list(dict.fromkeys([*(row["seed"] for row in rows), *_FIXED_SEEDS]))
    scenarios = checks = unexpected = known = 0
    digests: list[str] = []
    for seed in seeds:
        result, digest = run_seed(seed)
        digests.append(digest)
        scenarios, checks = scenarios + result.scenarios, checks + result.checks
        for violation in result.violations:
            if any(row["known"] and _matches(violation, row) for row in rows):
                known += 1
                print(f"Known regression: {violation.format()}")
            else:
                unexpected += 1
                print(f"Failure: {violation.format()}", file=sys.stderr)
    suite_sha = hashlib.sha256(":".join(digests).encode("ascii")).hexdigest()
    print(f"Seeds run: {len(seeds)} (2 passes each). Scenarios: {scenarios}. Invariants checked: {checks}. "
          f"Unexpected violations: {unexpected}. Known violations: {known}. Suite SHA-256: {suite_sha}. "
          f"Time: {time.monotonic() - started:.2f} s.")
    return 1 if unexpected > 0 else 0


def cmd_hunt(seconds: int, start_seed: int) -> int:
    assert 1 <= seconds <= 86_400 and 0 <= start_seed <= _MAX_SEED
    started, chooser, seed, rows = time.monotonic(), Random(start_seed), start_seed, _load_regressions()
    scenarios = checks = explored = 0
    for index in range(1, _MAX_HUNT_SEEDS + 1):
        explored = index
        result, _ = run_seed(seed)
        scenarios, checks = scenarios + result.scenarios, checks + result.checks
        fresh = [v for v in result.violations if not any(_matches(v, row) for row in rows)]
        if fresh:
            assert len(rows) + len(fresh) <= _MAX_REGRESSIONS
            for violation in fresh:
                rows.append({"seed": violation.seed, "step": violation.step, "invariant": violation.invariant, "known": False})
                print(f"Failure: {violation.format()}", file=sys.stderr)
            temporary = _REGRESSIONS_PATH.with_name(_REGRESSIONS_PATH.name + ".tmp")
            temporary.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
            os.replace(temporary, _REGRESSIONS_PATH)
            print(f"Seeds explored: {explored}. Recorded violations: {len(fresh)}. Start seed: {start_seed}.")
            return 1
        if time.monotonic() - started >= seconds:
            break
        seed = chooser.getrandbits(64)
    print(f"Seeds explored: {explored} (2 passes each). Scenarios: {scenarios}. Invariants checked: {checks}. "
          f"No new violations. Start seed: {start_seed}. Time: {time.monotonic() - started:.2f} s.")
    return 0


def cmd_replay(seed: int) -> int:
    assert 0 <= seed <= _MAX_SEED
    result, digest = run_seed(seed)
    for violation in result.violations:
        print(f"Failure: {violation.format()}", file=sys.stderr)
    print(f"Seed: {seed} (2 passes). Scenarios: {result.scenarios}. Invariants checked: {result.checks}. SHA-256: {digest}.")
    return 1 if result.violations else 0


def main(argv: list[str] | None = None) -> int:
    sys.dont_write_bytecode = True
    parser = argparse.ArgumentParser(prog="python -m cooperseats.sim")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="replay fixed and recorded seeds")
    hunt = commands.add_parser("hunt", help="search for and record new violations")
    hunt.add_argument("--seconds", type=int, required=True)
    hunt.add_argument("--start-seed", type=int, default=_DEFAULT_HUNT_SEED)
    replay = commands.add_parser("replay", help="replay a single seed")
    replay.add_argument("seed", type=int)
    args = parser.parse_args(argv)
    if not 0 <= getattr(args, "seed", getattr(args, "start_seed", 0)) <= _MAX_SEED or not 1 <= getattr(args, "seconds", 1) <= 86_400:
        parser.error("seed must be an unsigned 64-bit integer and seconds must be between 1 and 86400")
    if args.command == "check":
        return cmd_check()
    if args.command == "hunt":
        return cmd_hunt(args.seconds, args.start_seed)
    return cmd_replay(args.seed)


if __name__ == "__main__":
    raise SystemExit(main())
