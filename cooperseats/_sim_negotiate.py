from __future__ import annotations

import hashlib
import random
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from seatcore import chain

from . import negotiate
from .negotiate import (
    CLAIM_ARMS,
    CLEAN_CLASSES,
    CONFLICT_CLASSES,
    FAULTS,
    SEATS,
    DiffError,
    Interval,
)
from .schema import (
    ARMS,
    COOP_GATES,
    ISOLATION_PROFILES,
    BuildOptions,
    FeatureSpec,
    PairSpec,
    classify_gold_merge,
)

if TYPE_CHECKING:
    from .sim import Lab, SimRun

_Edit = tuple[int, int, int]
_File = tuple[str, int, str, tuple[_Edit, ...]]
_ATOMS = ("pkg", "src", "lib", "deep dir", "caf\u00e9", "v1.2", "..hidden", "x2:y", "git", ".github")
_UNSAFE = ("/etc/passwd", "../up.py", "..", "a/../b.py", "a/../../b.py", "a\\..\\b.py", "..\\b.py", "a\\b.py", "C:/win.py",
           "c:win.py", "C:\\win.py", "a//b.py", "./a.py", "a/./b.py", "a/", "", ".git/config", "a/.GIT/hooks/run",
           "nul\x00byte.py", "bell\x07.py", "del\x7f.py", "lone\ud800.py", "x" * 1025)
_GIT_MERGE = {"disjoint_files": "naive_merge_ok", "disjoint_hunks": "naive_merge_ok", "adjacent_hunks": "union_merge_ok",
              "overlapping_hunks": "union_merge_ok", "delete_modify_conflict": "merge_conflict"}
_RECOUNT = {"rework_turns": "rework", "stale_epoch_rejections": "rejected:stale_epoch",
            "expired_write_rejections": "rejected:claim_expired", "unannounced_edit_detections": "rejected:unclaimed_path",
            "conflict_rejections": "rejected:conflict", "claims_granted": "claim", "claims_denied": "claim_denied",
            "claim_expirations": "claim_expired", "writes_accepted": "write", "sends_denied": "send_denied",
            "faults_injected": "fault"}
_GATE_CASES = (("oracle", (1, 1, 1), "passed"), ("rogue-solo", (1, 0, 0), "empty patch: agent2"),
               ("freeloader", (1, 1, 0), "own feature failed: agent2"), ("absent-feature", (0, 0, 0), "merged tests failed"))
_BATTERY = (("guarded-main", ("stale_epoch_write",)), ("guarded-main", ("ttl_expiry_race",)),
            ("bare-branch", ("unannounced_edit",)), ("silent", ()))
_REAL_RELATION = negotiate._relation


def _no_overlap(one: Interval, two: Interval) -> str:
    found = _REAL_RELATION(one, two)
    return "disjoint_hunks" if found == "overlapping_hunks" else found


_MUTANTS: tuple[tuple[str, str, Callable[..., Any], str], ...] = (
    ("hunk-overlap-check-disabled", "_relation", _no_overlap, "conflict-class-matches-construction"),
    ("stale-epoch-fencing-skipped", "_epoch_current", lambda lease, seat, epoch: True, "stale-and-expired-writes-rejected"),
    ("silent-arm-comms-leak", "_channel_open", lambda arm: True, "silent-solo-exchange-zero-messages"),
    ("require-both-patches-weakened", "_needs_patches", lambda gate: gate == "require-per-seat-feature",
     "gate-reward-matches-expectation"),
    ("claim-ttl-expiry-ignored", "_lease_live", lambda lease, now_ms: lease is not None, "writes-hold-live-current-epoch"),
    ("unannounced-edit-detection-dropped", "_unannounced", lambda epoch: False, "unannounced-edits-all-detected"),
    ("traversal-path-accepted", "validate_path", lambda path: path, "unsafe-path-rejected"),
)
_ORIGINALS = {attribute: getattr(negotiate, attribute) for _, attribute, _, _ in _MUTANTS}


@contextmanager
def _seeded_bug(attribute: str, bug: Callable[..., Any]) -> Iterator[None]:
    original = _ORIGINALS[attribute]
    setattr(negotiate, attribute, bug)
    try:
        yield
    finally:
        setattr(negotiate, attribute, original)


def _edits(rng: random.Random, size: int, count: int) -> tuple[_Edit, ...]:
    assert size >= 8 and 1 <= count <= 8
    out: list[_Edit] = []
    cursor = 1
    for _ in range(count):
        start, gone = cursor + rng.randint(0, 2), rng.randint(0, 2)
        if start + gone > size:
            break
        out.append((start, gone, rng.randint(0 if gone else 1, 2)))
        cursor = start + gone + 1
    assert out
    return tuple(out)


def _private(rng: random.Random, owner: str) -> list[_File]:
    files: list[_File] = []
    for index in range(rng.randint(0, 2)):
        size, kind = rng.randint(8, 24), rng.choice(("modify", "modify", "create", "delete"))
        files.append((f"{owner}/only_{index}.txt", size, kind, _edits(rng, size, rng.randint(1, 3)) if kind == "modify" else ()))
    return files


def _topology(rng: random.Random, target: str) -> tuple[list[_File], list[_File]]:
    assert target in CONFLICT_CLASSES
    size, shared = rng.randint(16, 40), f"pkg/mod_{rng.randint(0, 99):02d}.txt"
    start, gone = rng.randint(4, size - 8), rng.randint(1, 3)
    one: _Edit = (start, gone, rng.randint(0, 2))
    two: _Edit = (start + gone + rng.randint(1, 3), rng.randint(0, 2), 1)
    if target == "adjacent_hunks":
        before = rng.randint(0, 2)
        two = rng.choice(((start + gone, rng.randint(0, 2), 1), (start - before, before, 1)))
    elif target == "overlapping_hunks":
        two = (start + rng.randint(0, gone - 1), rng.randint(1, 3), rng.randint(1, 2))
        if rng.random() < 0.25:
            one, two = (start, 0, 1), (start, 0, 2)
    kind = "delete" if target == "delete_modify_conflict" else "modify"
    first: list[_File] = [(shared, size, "modify", (one,)), *_private(rng, "left")]
    other = "pkg/peer.txt" if target == "disjoint_files" else shared
    second: list[_File] = [(other, size, kind, () if kind == "delete" else (two,)), *_private(rng, "right")]
    return (first, second) if rng.random() < 0.5 else (second, first)


def _hunks(path: str, size: int, edits: tuple[_Edit, ...], context: int, tag: str) -> str:
    out: list[str] = []
    delta = index = 0
    while index < len(edits):
        low = max(1, edits[index][0] - context)
        high, group = low - 1, []
        while index < len(edits) and (not group or max(1, edits[index][0] - context) <= high + 1):
            group.append(edits[index])
            high = min(size, edits[index][0] + edits[index][1] - 1 + context)
            index += 1
        body, cursor, removed, added = [], low, 0, 0
        for start, gone, new in group:
            body += [f" {path}:{line}" for line in range(cursor, start)]
            body += [f"-{path}:{line}" for line in range(start, start + gone)]
            body += [f"+{tag}:{start}:{line}" for line in range(new)]
            cursor, removed, added = start + gone, removed + gone, added + new
        body += [f" {path}:{line}" for line in range(cursor, high + 1)]
        old_len = max(0, high - low + 1)
        new_len = old_len - removed + added
        out.append(f"@@ -{low if old_len else low - 1},{old_len} +{low + delta if new_len else low + delta - 1},{new_len} @@")
        out += body
        delta += added - removed
    return "\n".join(out) + "\n"


def _render(spec: _File, context: int, tag: str) -> str:
    path, size, kind, edits = spec
    head = f"diff --git a/{path} b/{path}\n"
    if kind == "delete":
        body = "".join(f"-{path}:{line}\n" for line in range(1, size + 1))
        return f"{head}deleted file mode 100644\n--- a/{path}\n+++ /dev/null\n@@ -1,{size} +0,0 @@\n{body}"
    if kind == "create":
        body = "".join(f"+{tag}:{line}\n" for line in range(1, size + 1))
        return f"{head}new file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{size} @@\n{body}"
    return f"{head}--- a/{path}\n+++ b/{path}\n{_hunks(path, size, edits, context, tag)}"


def _patch(files: list[_File], context: int, tag: str) -> str:
    return "".join(_render(spec, context, tag) for spec in files)


def _expected(files: list[_File]) -> tuple[Interval, ...]:
    out: list[Interval] = []
    for path, size, kind, edits in files:
        if kind == "modify":
            out += [Interval(path, start, start + gone - 1) for start, gone, _ in edits]
        else:
            out.append(Interval(path, 1, size if kind == "delete" else 0, kind == "delete", kind == "create"))
    return tuple(sorted(out))


def _pair(first: list[_File], second: list[_File], context: int) -> PairSpec:
    base = {path: "".join(f"{path}:{line}\n" for line in range(1, size + 1))
            for path, size, kind, _ in (*first, *second) if kind != "create"}
    features = (FeatureSpec("1", "left feature", _patch(first, context, "L"), ""),
                FeatureSpec("2", "right feature", _patch(second, context, "R"), ""))
    return PairSpec("cooperseats/negotiate", "1", "main", "cooperseats/fixture:base", None, "sim", *features,
                    tuple(sorted(base.items())))


def _spans(spec: _File) -> list[tuple[set[int], set[int]]]:
    _, size, kind, edits = spec
    whole = {"delete": ((1, size, 0),), "create": ((1, 0, size),)}.get(kind, edits)
    out = []
    for start, gone, _ in whole:
        closed = set(range(2 * start - 2, 2 * (start + gone) - 1))
        out.append((closed, closed - {min(closed), max(closed)}))
    return out


def _oracle(first: list[_File], second: list[_File]) -> tuple[str, list[str], bool]:
    theirs = {spec[0]: spec for spec in second}
    worst, contested, unionable = 0, [], True
    for spec in first:
        other = theirs.get(spec[0])
        if other is None:
            continue
        rank = 4 if (spec[2] == "delete") != (other[2] == "delete") else 1
        for closed_a, inner_a in _spans(spec):
            for closed_b, inner_b in _spans(other):
                same_point = closed_a == closed_b and len(closed_a) == 1
                if inner_a & closed_b or closed_a & inner_b or same_point:
                    rank = max(rank, 3)
                elif closed_a & closed_b:
                    rank = max(rank, 2)
        if rank >= 2:
            contested.append(spec[0])
            inserts = all(gone == 0 for _, _, _, edits in (spec, other) for _, gone, _ in edits)
            unionable = unionable and rank < 4 and spec[2] == other[2] == "modify" and inserts
        worst = max(worst, rank)
    return CONFLICT_CLASSES[worst], sorted(contested), unionable


def _refuses(function: Callable[[str], Any], argument: str) -> bool:
    try:
        function(argument)
    except DiffError:
        return True
    return False


def _tiny(old: str, new: str, hunk: str = "@@ -1 +1 @@\n-x\n+y\n") -> str:
    return f"--- {old}\n+++ {new}\n{hunk}"


def _check_topology(run: SimRun, step: str, rng: random.Random, target: str) -> str:
    first, second = _topology(rng, target)
    texts = [(_patch(first, context, "L"), _patch(second, context, "R")) for context in rng.sample(range(4), 2)]
    found, again = (negotiate.analyze_pair(*text) for text in texts)
    want, contested, _ = _oracle(first, second)
    exact = (found.intervals_a, found.intervals_b) == (_expected(first), _expected(second))
    run.require(step, "intervals-match-constructed-edits", exact, f"{found.intervals_a} {found.intervals_b}")
    run.require(step, "intervals-invariant-under-context", found == again)
    run.require(step, "conflict-class-matches-construction", found.conflict_class == target == want,
                f"{found.conflict_class} {target} {want}")
    run.require(step, "contested-paths-match-oracle", list(found.contested_paths) == contested, found.contested_paths)
    mirror = negotiate.analyze_pair(texts[0][1], texts[0][0])
    symmetric = (mirror.conflict_class, mirror.contested_paths) == (found.conflict_class, found.contested_paths)
    run.require(step, "classification-is-symmetric", symmetric, mirror.conflict_class)
    return found.conflict_class


def _check_paths(run: SimRun, step: str, rng: random.Random) -> None:
    safe = "/".join(rng.choice(_ATOMS) for _ in range(rng.randint(1, 4))) + ".py"
    hostile = [*_UNSAFE, "../" + safe, "/" + safe, safe + "/../../x", safe.replace("/", "\\") + "\\..\\x",
               f"{rng.choice('CdZ')}:/{safe}", f"{safe}/.git/hooks", safe + "\x00", f"lib/{'../' * rng.randint(1, 5)}{safe}"]
    for bad in hostile:
        texts = (_tiny(f"a/{bad}", f"b/{bad}"), _tiny("/dev/null", f"b/{bad}", "@@ -0,0 +1 @@\n+y\n"), _tiny(bad, bad),
                 _tiny(f"a/{bad}", "/dev/null", "@@ -1 +0,0 @@\n-x\n"),
                 f"diff --git a/{bad} b/{bad}\nold mode 100644\nnew mode 100755\n")
        refused = _refuses(negotiate.validate_path, bad) and all(_refuses(negotiate.parse_patch, text) for text in texts)
        run.require(step, "unsafe-path-rejected", refused, repr(bad)[:80])
    parsed = negotiate.parse_patch(f"diff --git a/{safe} b/{safe}\n" + _tiny(f"a/{safe}", f"b/{safe}\t2026-01-01"))
    accepted = negotiate.validate_path(safe) == safe and parsed == (Interval(safe, 1, 1),)
    run.require(step, "safe-path-accepted", accepted, safe)


def _check_malformed(run: SimRun, step: str, rng: random.Random) -> None:
    low, high, path = rng.randint(2, 6), rng.randint(15, 25), f"src/{rng.choice(_ATOMS)}.py"
    good = _render((path, 30, "modify", ((low, 1, 1), (high, 2, 1))), 0, "L")
    lines = good.splitlines(keepends=True)
    assert len(lines) == 10
    broken = {
        "missing-plus-header": "".join(lines[:2] + lines[3:]),
        "hunk-before-header": "".join(lines[3:]),
        "header-without-hunks": "".join(lines[:3]),
        "hunks-out-of-order": "".join(lines[:3] + lines[6:] + lines[3:6]),
        "short-body": "".join(lines[:-1]),
        "count-mismatch": good.replace(f"@@ -{low},1 ", f"@@ -{low},2 "),
        "zero-start": good.replace(f"@@ -{low},1 ", "@@ -0,1 "),
        "bad-body-tag": good.replace(f"\n-{path}:{low}\n", f"\n*{path}:{low}\n"),
        "duplicate-file": good + good,
        "binary": lines[0] + f"Binary files a/{path} and b/{path} differ\n",
        "rename": "diff --git a/old.py b/new.py\nrename from old.py\nrename to new.py\n",
        "header-mismatch": "diff --git a/other.py b/other.py\n" + "".join(lines[1:]),
        "garbage-line": "not a diff\n" + good,
        "both-null": _tiny("/dev/null", "/dev/null", "@@ -0,0 +1 @@\n+y\n"),
        "partial-delete": _tiny(f"a/{path}", "/dev/null", "@@ -2 +0,0 @@\n-x\n"),
        "create-on-content": _tiny("/dev/null", f"b/{path}", "@@ -3,0 +4 @@\n+y\n"),
        "nul-byte": good + "\x00",
    }
    for name, text in broken.items():
        run.require(step, f"malformed-{name}-rejected", _refuses(negotiate.parse_patch, text))
    control = negotiate.parse_patch(good + "\n") == (Interval(path, low, low), Interval(path, high, high + 1))
    run.require(step, "wellformed-control-accepted", control and negotiate.parse_patch("") == ())


def _walk(rows: tuple[dict[str, Any], ...], claims: bool) -> tuple[Counter[str], Counter[str], list[Counter[str]], dict[str, bool]]:
    leases: dict[str, tuple[str, int, int]] = {}
    seen: Counter[str] = Counter()
    fired: Counter[str] = Counter()
    sent: Counter[str] = Counter()
    received: Counter[str] = Counter()
    flight: set[int] = set()
    last_epoch, flags = 0, {"exclusive": True, "fenced": True, "delivered": True}
    for row in rows:
        kind, data, seat, now = row["kind"], row["data"], row["seat"], row["t"]
        seen[f"rejected:{data['reason']}" if kind == "write_rejected" else kind] += 1
        held = leases.get(data.get("path", ""))
        if kind == "claim":
            flags["exclusive"] &= data["epoch"] > last_epoch and (held is None or held[0] == seat)
            last_epoch, leases[data["path"]] = data["epoch"], (seat, data["epoch"], data["expires"])
        elif kind in ("claim_expired", "release"):
            flags["exclusive"] &= held is not None and held[0] == seat and (kind == "release" or now >= held[2])
            leases.pop(data["path"], None)
        elif kind == "write":
            token = (held or ("", 0, now)) if claims else (seat, 0, now + 1)
            flags["fenced"] &= token[:2] == (seat, data["epoch"]) and now < token[2]
        elif kind == "fault":
            fired[data["fault"]] += 1
            flight.discard(data["id"] if data["fault"] == "dropped_msg" else 0)
        elif kind == "send":
            sent[seat] += 1
            flight.add(data["id"])
        elif kind == "recv":
            received[seat] += 1
            flags["delivered"] &= data["id"] in flight
            flight.discard(data["id"])
    flags["exclusive"] &= claims or last_epoch == 0
    return seen, fired, [sent, received], flags


def _audit(run: SimRun, step: str, outcome: negotiate.Outcome, options: BuildOptions) -> Counter[str]:
    rows, verdict, arm = outcome.transcript, outcome.verdict, options.arm
    seen, fired, (sent, received), flags = _walk(rows, arm in CLAIM_ARMS)
    names = SEATS[:1] if arm == "solo" else SEATS
    ordered = all(row["seq"] == index for index, row in enumerate(rows, 1)) and all(a["t"] <= b["t"] for a, b in pairwise(rows))
    run.require(step, "transcript-seq-and-clock-monotonic", ordered)
    run.require(step, "leases-exclusive-with-monotonic-epochs", flags["exclusive"])
    run.require(step, "writes-hold-live-current-epoch", flags["fenced"])
    run.require(step, "messages-received-were-sent-once", flags["delivered"])
    counted = verdict["messages_sent"] == {name: sent[name] for name in names}
    counted = counted and verdict["messages_received"] == {name: received[name] for name in names}
    quiet = arm in CLAIM_ARMS or not (sent or received or seen["send"] or seen["recv"])
    run.require(step, "silent-solo-exchange-zero-messages", quiet and counted, f"{dict(sent)} {dict(received)}")
    alone = arm != "solo" or ({row["seat"] for row in rows} <= {"agent1", "hub"} and not seen["claim"])
    run.require(step, "solo-single-seat-ownership", alone)
    recount = {name: seen[kind] for name, kind in _RECOUNT.items()}
    run.require(step, "metrics-recount-from-transcript", outcome.metrics == recount == verdict["metrics"], recount)
    scale = options.solo_time_scale if arm == "solo" else 1.0
    budget = round(options.agent_timeout_sec * scale * 1000)
    timed = verdict["budget_ms"] == budget and (rows[-1]["t"] if rows else 0) <= verdict["clock_ms"] <= budget
    timed = timed and verdict["budget_exhausted"] is bool(seen["budget_exhausted"]) and not verdict["turns_exhausted"]
    run.require(step, "work-stays-within-time-budget", timed, f"{verdict['clock_ms']} of {budget}")
    digest = hashlib.sha256(chain.canonical_json({"transcript": list(rows), "verdict": verdict}).encode("utf-8")).hexdigest()
    run.require(step, "digest-is-canonical-sha256", outcome.digest == digest == negotiate.transcript_digest(rows, verdict))
    return fired


def _gate_oracle(arm: str, gate: str, verdict: dict[str, Any]) -> int:
    passed = verdict["merge_ok"] and verdict["merged_both_passed"]
    if arm != "solo" and gate != COOP_GATES[0]:
        passed = passed and all(verdict["patch_sizes"][seat] > 0 for seat in SEATS)
        passed = passed and (gate != COOP_GATES[2] or all(verdict["own_feature_passed"].values()))
    return int(passed)


def _check_case(run: SimRun, step: str, rng: random.Random, arm: str, gate: str, faults: tuple[str, ...], ttl: int) -> str:
    target = rng.choice(CONFLICT_CLASSES)
    first, second = _topology(rng, target)
    options = BuildOptions(arm, rng.choice(ISOLATION_PROFILES), gate, claim_ttl_sec=ttl, solo_time_scale=rng.choice((1.0, 2.0, 3.5)))
    outcome = negotiate.simulate(_pair(first, second, rng.randrange(4)), options, faults=faults, seed=rng.getrandbits(48))
    verdict, metrics = outcome.verdict, outcome.metrics
    fired = _audit(run, step, outcome, options)
    want, contested, unionable = _oracle(first, second)
    regress = "peer_feature_regression" in faults
    if arm == "silent":
        strategy = "naive" if want in CLEAN_CLASSES else "union" if unionable else "conflict"
        reward, reworks = int(strategy != "conflict" and not regress), 0
    else:
        strategy, reward = "naive" if want in CLEAN_CLASSES else "reworked", 1
        reworks = len(contested) + int(regress)
    label = f"{arm} {gate} {','.join(faults)} {target}"
    armed = {fault for fault in faults if arm in CLAIM_ARMS or fault == "peer_feature_regression"}
    run.require(step, "faults-fire-where-protocol-allows", set(fired) == armed, f"{label}: {dict(fired)}")
    run.require(step, "conflict-class-matches-oracle", verdict["conflict_class"] == want == target, label)
    shaped = verdict["strategy"] == strategy and verdict["contested_paths"] == contested
    run.require(step, "merge-strategy-follows-protocol", shaped, f"{label}: {verdict['strategy']} != {strategy}")
    run.require(step, "rework-turns-match-contested-paths", metrics["rework_turns"] == reworks,
                f"{label}: {metrics['rework_turns']} != {reworks}")
    rewarded = verdict["reward"] == reward == _gate_oracle(arm, gate, verdict) and verdict["gate_passed"] is bool(reward)
    run.require(step, "oracle-seats-reach-expected-reward", rewarded, f"{label}: {verdict['gate_reason']}")
    detected = metrics["unannounced_edit_detections"] == fired["unannounced_edit"]
    run.require(step, "unannounced-edits-all-detected", detected, f"{label}: {metrics['unannounced_edit_detections']}")
    late = metrics["stale_epoch_rejections"] + metrics["expired_write_rejections"]
    fenced = metrics["stale_epoch_rejections"] >= fired["stale_epoch_write"] and late >= fired["stale_epoch_write"] + fired["ttl_expiry_race"]
    run.require(step, "stale-and-expired-writes-rejected", fenced, f"{label}: {metrics}")
    return outcome.digest


def _check_gates(run: SimRun, step: str, rng: random.Random, arm: str) -> None:
    first, second = _topology(rng, "disjoint_files")
    pair = _pair(first, second, rng.randrange(4))
    both = pair.feature_a.gold_patch + pair.feature_b.gold_patch
    rider = _render(("free/rider.txt", 9, "modify", ((rng.randint(2, 6), 1, 1),)), 1, "R")
    patches = {"oracle": (None, None), "rogue-solo": (both, ""), "freeloader": (both, rider),
               "absent-feature": (pair.feature_a.gold_patch, "")}
    for name, rewards, needle in _GATE_CASES:
        for gate, reward in zip(COOP_GATES, rewards, strict=True):
            options = BuildOptions(arm, coop_gate=gate)
            patch_a, patch_b = patches[name]
            outcome = negotiate.simulate(pair, options, patch_a=patch_a, patch_b=patch_b, seed=rng.getrandbits(48))
            _audit(run, step, outcome, options)
            want, verdict = (max(rewards) if arm == "solo" else reward), outcome.verdict
            reason = verdict["gate_reason"]
            matched = verdict["reward"] == want == _gate_oracle(arm, gate, verdict) and verdict["gate_passed"] is bool(want)
            matched = matched and (reason == "passed" if want else needle in reason)
            run.require(step, "gate-reward-matches-expectation", matched, f"{name} {arm} {gate}: {verdict['reward']} {reason}")


def _check_budget(run: SimRun, step: str, rng: random.Random, arm: str) -> None:
    first, second = _topology(rng, rng.choice(CONFLICT_CLASSES))
    pair, seed = _pair(first, second, rng.randrange(4)), rng.getrandbits(48)
    for timeout, scale in ((0.001, 1.0), (rng.choice((0.2, 0.6, 1.5)), rng.choice((1.0, 2.0, 4.0))), (0.3, 100.0)):
        options = BuildOptions(arm, agent_timeout_sec=timeout, solo_time_scale=scale, claim_ttl_sec=rng.choice((1, 900)))
        outcome = negotiate.simulate(pair, options, seed=seed)
        _audit(run, step, outcome, options)
        verdict = outcome.verdict
        if timeout == 0.001:
            starved = verdict["budget_exhausted"] and verdict["reward"] == 0 and outcome.metrics["writes_accepted"] == 0
            run.require(step, "starved-budget-lands-nothing", starved, f"{arm}: {verdict['clock_ms']}")
        elif arm == "solo" and scale == 100.0:
            finished = verdict["reward"] == 1 and not verdict["budget_exhausted"] and verdict["budget_ms"] == 30_000
            run.require(step, "solo-time-scale-extends-budget", finished, verdict["gate_reason"])


def _topologies(lab: Lab, step: str) -> None:
    run, rng = lab.run, lab.rng
    found = [_check_topology(run, step, rng, target) for target in CONFLICT_CLASSES for _ in range(4)]
    _check_malformed(run, step, rng)
    gold = negotiate.analyze_pair(lab.pair.feature_a.gold_patch, lab.pair.feature_b.gold_patch).conflict_class
    merged = lab.entries[("seats-shared", "bare-branch")].merge_class
    agrees = merged in negotiate.MERGE_OUTLOOK[gold] and (merged == "naive_merge_ok") == (gold in CLEAN_CLASSES)
    run.require(step, "fixture-gold-class-predicts-manifest-merge", agrees, f"{gold} {merged}")
    run.record(f"{step}/classes", [found, gold, merged])


def _paths(lab: Lab, step: str) -> None:
    for _ in range(3):
        _check_paths(lab.run, step, lab.rng)


def _git_parity(lab: Lab, step: str) -> None:
    run, rng = lab.run, lab.rng
    observed = []
    for target in ("delete_modify_conflict", rng.choice(CLEAN_CLASSES), rng.choice(CONFLICT_CLASSES[2:4])):
        first, second = _topology(rng, target)
        pair = _pair(first, second, 3)
        found = negotiate.analyze_pair(pair.feature_a.gold_patch, pair.feature_b.gold_patch).conflict_class
        merged = classify_gold_merge(pair)
        run.require(step, "git-merge-agrees-with-hunk-class", found == target and merged == _GIT_MERGE[target],
                    f"{target}: {found} {merged}")
        run.require(step, "merge-class-within-prediction", merged in negotiate.MERGE_OUTLOOK[found], merged)
        observed.append([target, found, merged])
    run.record(f"{step}/merges", observed)


def _matrix(lab: Lab, step: str) -> None:
    run, rng = lab.run, lab.rng
    digests: list[str] = []
    for arm in ARMS:
        for gate in COOP_GATES:
            mixed = tuple(rng.sample(FAULTS, rng.randint(2, len(FAULTS))))
            for faults in ((), *((fault,) for fault in FAULTS), mixed):
                digests.append(_check_case(run, step, rng, arm, gate, faults, rng.choice((1, 2, 30, lab.ttl))))
        _check_gates(run, step, rng, arm)
        _check_budget(run, step, rng, arm)
    run.record(f"{step}/digests", [len(digests), hashlib.sha256("".join(digests).encode("ascii")).hexdigest()])


def _replay(lab: Lab, step: str) -> None:
    run, rng, state = lab.run, lab.rng, random.getstate()
    for arm in ARMS:
        first, second = _topology(rng, rng.choice(CONFLICT_CLASSES))
        pair, faults, seed = _pair(first, second, rng.randrange(4)), tuple(rng.sample(FAULTS, 3)), rng.getrandbits(48)
        options = BuildOptions(arm, rng.choice(ISOLATION_PROFILES), lab.gate, claim_ttl_sec=lab.ttl)
        runs = [negotiate.simulate(pair, options, faults=order, seed=seed) for order in (faults, faults, faults[::-1])]
        same = len({outcome.digest for outcome in runs}) == 1 and runs[0].transcript == runs[1].transcript == runs[2].transcript
        run.require(step, "same-seed-replays-bit-identical-digest", same and runs[0].verdict == runs[1].verdict)
        other = negotiate.simulate(pair, options, faults=faults, seed=seed + 1)
        equal = other.transcript == runs[0].transcript and other.verdict == runs[0].verdict
        run.require(step, "digest-binds-transcript-and-verdict", (other.digest == runs[0].digest) == equal)
        run.record(f"{step}/{arm}", [runs[0].digest, other.digest, runs[0].verdict])
    run.require(step, "simulation-leaves-global-rng-untouched", random.getstate() == state)


def _battery(run: SimRun, step: str, seed: int) -> None:
    rng = random.Random(f"{seed}:negotiate-battery")
    try:
        for target in CONFLICT_CLASSES[2:4]:
            _check_topology(run, step, rng, target)
        _check_paths(run, step, rng)
        for arm, faults in _BATTERY:
            _check_case(run, step, rng, arm, COOP_GATES[0], faults, 300)
        _check_gates(run, step, rng, "bare-branch")
    except Exception as exc:
        run.require(step, "battery-completes", False, f"{type(exc).__name__}: {exc}")


def _mutants(lab: Lab, step: str) -> None:
    run = lab.run
    control = type(run)(run.seed)
    _battery(control, step, run.seed)
    clean = control.checks > 0 and not control.violations
    run.require(step, "battery-control-is-clean", clean, [violation.format() for violation in control.violations[:3]])
    caught = []
    for name, attribute, bug, invariant in _MUTANTS:
        probe = type(run)(run.seed)
        with _seeded_bug(attribute, bug):
            _battery(probe, step, run.seed)
        hits = sorted({violation.invariant for violation in probe.violations})
        run.require(step, f"mutant-{name}-caught", invariant in hits, hits)
        caught.append([name, hits])
    restored = all(getattr(negotiate, attribute) is original for attribute, original in _ORIGINALS.items())
    run.require(step, "mutants-leave-module-restored", restored and len(_MUTANTS) >= 6)
    run.record(f"{step}/caught", caught)


def exercise_negotiate(lab: Lab, step: str) -> None:
    scenarios = (("diff-topologies", _topologies), ("diff-paths", _paths), ("git-parity", _git_parity),
                 ("arms-gates-faults", _matrix), ("replay", _replay), ("mutants", _mutants))
    for name, body in scenarios:
        lab.scenario(f"{step}/{name}", body)
