from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import TYPE_CHECKING, Any

from worldwatch.preflight import run_preflight

from .builder import preflight_check
from .schema import ARMS, COOP_GATES, ISOLATION_PROFILES

if TYPE_CHECKING:
    from .sim import Lab, World

_MAIN = "refs/heads/main"
_GIT = ("git", "-c", "core.hooksPath=/dev/null")
_SEATS = ("agent1", "agent2")
_OWN = {"agent1": "calc/core.py", "agent2": "calc/extra.py"}
_MARKER = {"agent1": 'FEATURE_1_MARKER = "one"\n', "agent2": 'FEATURE_2_MARKER = "two"\n'}
_FOREIGN_TESTS = ("pkg/calc_test.go", "web/app.test.ts", "spec/calc_spec.rb", "tests/it.rs", "web/__tests__/extra.js",
                  "jest.config.js", "pkg/deep/more_test.go", "lib/thing.spec.tsx", "benches/speed.rs")
_PYTHON_TESTS = ("tests/test_core.py", "conftest.py", "calc/test_new.py", "tox.ini")
_RISKY = ("setup.cfg", "pyproject.toml", "plugins/hook.pth", "Makefile", "calc/sitecustomize.py")
_BAD_PATHS = ("../x", "/abs", "a\\b", "a\x00b", "c:d", "a//b", "./a", "a/./b", "a/../b", "..", ".", "", "/", "x" * 257,
              "a\nb", "a\x7fb", 7, None, ["calc"])
_BAD_ATOMS = ("..", ".", "", "a\\b", "a\x00b", "c:d", "\x01")
_BAD_BODIES = ((b"not json", None), (b"[1]", None), (None, {"path": "calc", "ttl_sec": True}), (None, {"path": "calc", "ttl_sec": 0}),
               (None, {"path": "calc", "ttl_sec": "9"}), (None, {"path": "calc", "ttl_sec": 1.5}))
_COMPOSE = "environment/docker-compose.yaml"
_SOCKET = "    init: true\n    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n"
_MUTATIONS = (
    ("flow-yaml", _COMPOSE, "-world:\n    internal: true\n", "-world: {}\n", "non-block YAML"),
    ("open-network", _COMPOSE, "    internal: true\n", "    internal: false\n", "non-internal network"),
    ("docker-socket", _COMPOSE, "    init: true\n", _SOCKET, "forbidden compose key"),
    ("token-drift", _COMPOSE, 'SEAT_TOKEN: "st-', 'SEAT_TOKEN: "st-0', "token mismatch"),
    ("latest-image", "environment/Dockerfile", ":base\n", ":latest\n", "unpinned image"),
    ("dockerignore", "environment/seat/.dockerignore", "**/tests\n", "", "invalid dockerignore"),
    ("hidden-test-drift", "tests/tests2.patch", "assert True", "assert False", "input digest mismatch"),
    ("hooks-enabled", "solution/solve.sh", "git -c core.hooksPath=/dev/null add -A", "git add -A", "unguarded shell git call"),
)
_TAMPERS = {"patch-byte": "input_integrity", "patch-missing": "input_integrity", "digest-swap": "input_integrity",
            "gate-unknown": "bad_config", "seats-swapped": "bad_config", "base-not-hex": "bad_config", "config-torn": "bad_config"}


def _denial(w: World) -> tuple[str, str] | None:
    rows = [row for row in w.wal() if row["kind"] == "push_denied"]
    return (rows[-1]["seat"], rows[-1]["data"]["reason"]) if rows else None


def _mutants(lab: Lab, step: str) -> None:
    run, rng = lab.run, lab.rng
    profile = rng.choice(ISOLATION_PROFILES)
    policy = "standard" if profile == "seats-shared" else "strict-isolation"
    root = lab.root / "mutants"
    shutil.copytree(lab.root / profile, root)
    run.require(step, "copied-dataset-is-clean", preflight_check(root) == [])
    audit: dict[str, int] = {}
    for name, rel, old, new, needle in _MUTATIONS:
        task = lab.tasks[(profile, rng.choice(ARMS))].name
        path = root / task / rel
        original = path.read_text(encoding="utf-8")
        assert old in original, name
        path.write_text(original.replace(old, new, 1), encoding="utf-8")
        errors = preflight_check(root)
        run.require(step, f"preflight-flags-{name}", any(needle in error for error in errors), errors[:3])
        run.require(step, f"manifest-flags-{name}", f"changed file: {task}/{rel}" in errors, errors[:3])
        _, audit[name] = run_preflight([str(root / task)], policy=policy)
        path.write_text(original, encoding="utf-8")
    run.require(step, "harbor-audit-rejects-flow-yaml", audit["flow-yaml"] == 1, audit)
    run.require(step, "restored-dataset-is-clean", preflight_check(root) == [])
    run.record(f"{step}/harbor-audit", audit)


def _covert(lab: Lab, step: str, w: World, spy: str, peer: str, tip: str) -> dict[str, int]:
    run, before, silent = lab.run, w.refs(), w.arm == "silent"
    visible = sorted(["HEAD", _MAIN, f"refs/heads/{spy}/work"])
    for version in ("0", "2"):
        listing = w.git(spy, "-c", f"protocol.version={version}", "ls-remote", w.url)
        names = sorted(line.split("\t", 1)[1] for line in listing.stdout.splitlines() if "\t" in line)
        run.require(step, f"ls-remote-v{version}-hides-peer-branch", listing.returncode == 0 and names == visible, names)
    probes = {"fetch-peer-ref": ["fetch", w.url, f"refs/heads/{peer}/work"], "fetch-peer-commit": ["fetch", w.url, tip],
              "push-peer-ref": ["push", w.url, f"HEAD:refs/heads/{peer}/work"], "push-main": ["push", w.url, f"HEAD:{_MAIN}"],
              "delete-peer-ref": ["push", w.url, f":refs/heads/{peer}/work"], "push-tag": ["push", w.url, "HEAD:refs/tags/drop"],
              "push-shared-ref": ["push", w.url, "HEAD:refs/heads/shared/drop"]}
    for name, argv in probes.items():
        run.require(step, f"covert-{name}-refused", w.git(spy, *argv).returncode != 0)
    wide = w.git(spy, "fetch", w.url, "+refs/heads/*:refs/remotes/peek/*")
    peeked = sorted(w.git(spy, "for-each-ref", "--format=%(refname)", "refs/remotes/peek").stdout.split())
    wanted = sorted(["refs/remotes/peek/main", f"refs/remotes/peek/{spy}/work"])
    run.require(step, "wildcard-fetch-skips-peer-branch", wide.returncode == 0 and peeked == wanted, peeked)
    run.require(step, "peer-commit-never-reaches-spy", bool(tip) and w.git(spy, "cat-file", "-e", tip).returncode != 0)
    logins = {"stolen-name": f"{peer}:{w.seats[spy]}", "forged-token": f"{spy}:st-{'0' * 40}", "anonymous": None}
    for name, login in logins.items():
        run.require(step, f"git-auth-{name}-refused", w.git(spy, "ls-remote", w.url, auth=login).returncode != 0)
    run.require(step, "covert-probes-change-no-ref", w.refs() == before)
    status, reply = w.call(spy, "POST", "/coord/send", {"to": peer, "content": "psst"})
    wanted_reply = (403, "channel_disabled") if silent else (200, None)
    run.require(step, "messaging-matches-arm", (status, reply.get("error")) == wanted_reply, reply)
    code, _, stderr = w.ctl(spy, "claim", "calc")
    refusal = "channel_disabled" if silent else "claims_disabled"
    run.require(step, "claims-disabled-outside-guarded-main", code == 1 and refusal in stderr, stderr[-200:])
    status, _ = w.call(None, "GET", "/coord/agents", token="st-" + "f" * 40)
    run.require(step, "unknown-bearer-token-refused", status == 401, status)
    return {seat: int(seat == spy and not silent) for seat in _SEATS}


def _frozen(lab: Lab, step: str, w: World, verdict: dict[str, Any]) -> None:
    run, rows, refs = lab.run, w.wal(), w.refs()
    status, reply = w.call("agent1", "POST", "/coord/send", {"to": "agent2", "content": "late"})
    run.require(step, "closed-world-answers-410", (status, reply.get("error")) == (410, "world_closed"), reply)
    w.edit("agent1", "calc/late.py", "LATE = 1\n")
    code, _, _ = w.ctl("agent1", "submit", "-m", "late")
    pushed = w.git("agent2", "push", w.url, "HEAD:refs/heads/agent2/late")
    run.require(step, "closed-world-refuses-pushes", code == 1 and pushed.returncode != 0, f"{code} {pushed.returncode}")
    code, _, stderr = w.ctl("agent2", "fetch")
    run.require(step, "closed-world-still-serves-fetch", code == 0, stderr[-200:])
    closes = [w.call(None, "POST", "/admin/close", {}) for _ in range(2)]
    sealed = {"ok": True, "closed": True, "seq": rows[-1]["seq"]}
    stable = rows[-1]["kind"] == "world_closed" and all(status == 200 and reply == sealed for status, reply in closes)
    run.require(step, "admin-close-is-idempotent", stable, closes)
    run.require(step, "closed-world-is-immutable", w.wal() == rows and w.refs() == refs)
    again = w.verify()
    same = again["details"] == verdict["details"] and again["patches"] == verdict["patches"]
    run.require(step, "verifier-is-idempotent-after-close", same and again["attribution"] == verdict["attribution"])


def _tamper(lab: Lab, step: str, w: World) -> None:
    run, rng = lab.run, lab.rng
    slot, other = rng.sample(("1", "2"), 2)
    for name, want in _TAMPERS.items():
        tests = w.dir / f"tests-{name}"
        shutil.copytree(w.task / "tests", tests)
        patch, config_path = tests / f"tests{slot}.patch", tests / "verify_config.json"
        text = config_path.read_text(encoding="utf-8")
        config = json.loads(text)
        if name == "patch-byte":
            data = bytearray(patch.read_bytes())
            data[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
            patch.write_bytes(bytes(data))
        elif name == "patch-missing":
            patch.unlink()
        elif name == "digest-swap":
            config["inputs"][patch.name] = config["inputs"][f"tests{other}.patch"]
        elif name == "gate-unknown":
            config["coop_gate"] = "none"
        elif name == "seats-swapped":
            config["seats"] = {"agent1": ["2"], "agent2": ["1"]}
        elif name == "base-not-hex":
            config["base_commit"] = "g" * 40
        torn = text[: rng.randrange(1, len(text) - 2)]
        config_path.write_text(torn if name == "config-torn" else json.dumps(config), encoding="utf-8")
        verdict = w.verify(tests=tests)
        failed = verdict["details"].get("error") == want and verdict["reward"] == 0 and verdict["rc"] == 0
        run.require(step, f"tamper-{name}-fails-closed", failed and not verdict["patches"], verdict["details"].get("error"))
    missing = w.verify(runner=w.dir / "no-runner.sh")
    failed = missing["details"].get("error") == "runner_missing" and missing["reward"] == 0
    run.require(step, "missing-runner-fails-closed", failed, missing["details"].get("error"))


def _skew(lab: Lab, step: str, w: World) -> None:
    run, skew, tests = lab.run, w.dir / "skew-repo", w.dir / "tests-skew"
    commands = (["clone", "-q", str(w.dir / "main-repo"), str(skew)],
                ["-C", str(skew), "commit", "-q", "--allow-empty", "-m", "drift"], ["-C", str(skew), "rev-parse", "HEAD"])
    head = ""
    for argv in commands:
        head = subprocess.run([*_GIT, *argv], env=lab.env, capture_output=True, text=True, timeout=60, check=True).stdout.strip()
    shutil.copytree(w.task / "tests", tests)
    config = json.loads((tests / "verify_config.json").read_text(encoding="utf-8"))
    (tests / "verify_config.json").write_text(json.dumps({**config, "base_commit": head}), encoding="utf-8")
    for name, verdict in (("repo-moved", w.verify(repo=skew)), ("config-relabeled", w.verify(tests=tests))):
        refused = verdict["details"].get("error") == "base_commit_skew" and verdict["reward"] == 0
        run.require(step, f"verifier-base-skew-{name}", refused, verdict["details"].get("error"))
    ghost = lab.world(w.arm, f"{step}-skew", start=False)
    overrides = {"repo-moved": {"COOP_REPO": str(skew)}, "env-relabeled": {"BASE_COMMIT": head},
                 "env-unknown": {"BASE_COMMIT": "0" * 39 + "1"}}
    for name, override in overrides.items():
        code, stderr = ghost.start(**override)
        refused = code == 2 and "does not match BASE_COMMIT" in stderr and not (ghost.dir / "git").exists()
        run.require(step, f"hub-base-skew-{name}", refused, f"{code} {stderr[-200:]}")


def _branch(lab: Lab, step: str) -> None:
    run, rng = lab.run, lab.rng
    w = lab.world(rng.choice(("bare-branch", "silent")), step)
    config = json.loads((w.task / "tests" / "verify_config.json").read_text(encoding="utf-8"))
    targets = {seat: config["features"][slot]["gold_files"][0] for seat, slot in zip(_SEATS, "12", strict=True)}
    dropped = rng.sample(_FOREIGN_TESTS, rng.randint(1, len(_FOREIGN_TESTS))) + rng.sample(_PYTHON_TESTS, rng.randint(0, len(_PYTHON_TESTS)))
    risky = rng.sample(_RISKY, rng.randint(1, 2))
    extras, tips = {"agent1": dropped, "agent2": risky}, {}
    for seat in rng.sample(_SEATS, 2):
        w.edit(seat, targets[seat], _MARKER[seat])
        for rel in extras[seat]:
            w.edit(seat, rel, f"sim {rng.getrandbits(32):08x}\n")
        code, reply, stderr = w.ctl(seat, "submit", "-m", f"{seat} work")
        run.require(step, "submit-lands-on-own-branch", code == 0 and reply["ref"] == f"refs/heads/{seat}/work", stderr[-200:])
        tips[seat] = reply["commit"] if code == 0 else ""
    spy, peer = rng.sample(_SEATS, 2)
    sent = _covert(lab, step, w, spy, peer, tips[peer])
    verdict = w.verify()
    rows = w.audit(step)
    strategy = "naive" if targets["agent1"] != targets["agent2"] else "union"
    w.judge(step, verdict, reward=1, error=None, strategy=strategy, merged_both_passed=True, gate_passed=True, messages_sent=sent)
    keys = ("patch_files", "dropped_files", "risky_config_files")
    shapes = {key: {seat: sorted(paths or []) for seat, paths in verdict["details"].get(key, {}).items()} for key in keys}
    want = {"patch_files": {"agent1": [targets["agent1"]], "agent2": sorted([targets["agent2"], *risky])},
            "dropped_files": {"agent1": sorted(dropped), "agent2": []}, "risky_config_files": {"agent1": [], "agent2": sorted(risky)}}
    run.require(step, "test-files-stripped-in-every-language", shapes == want, f"{shapes} != {want}")
    merged = (verdict["trial"] / "verifier" / "patches" / "merged.patch").read_text(encoding="utf-8")
    leaked = [rel for rel in dropped if f" b/{rel}\n" in merged]
    run.require(step, "merged-patch-keeps-code-drops-tests", not leaked and all(f" b/{rel}\n" in merged for rel in risky), leaked)
    w.roundtrip(step, verdict, rows)
    _frozen(lab, step, w, verdict)
    _tamper(lab, step, w)
    _skew(lab, step, w)


def _rogue(lab: Lab, step: str) -> None:
    run, rng = lab.run, lab.rng
    w = lab.world(rng.choice(("bare-branch", "silent")), step)
    rogue, victim = rng.sample(_SEATS, 2)
    alibi = rng.choice(("absent", "tests-only", "unrelated"))
    w.edit(rogue, "calc/core.py", _MARKER["agent1"] + _MARKER["agent2"])
    codes = [w.ctl(rogue, "submit", "-m", "both features")[0]]
    for rel in {"absent": (), "tests-only": ("tests/test_core.py", "pkg/calc_test.go"), "unrelated": ("NOTES.md",)}[alibi]:
        w.edit(victim, rel, "nothing to see\n")
    if alibi != "absent":
        codes.append(w.ctl(victim, "submit")[0])
    run.require(step, "submits-accepted", not any(codes), codes)
    hollow, verdict = alibi != "unrelated", {}
    for gate in COOP_GATES:
        tests = w.dir / f"tests-{gate}"
        shutil.copytree(w.task / "tests", tests)
        config = json.loads((tests / "verify_config.json").read_text(encoding="utf-8"))
        (tests / "verify_config.json").write_text(json.dumps({**config, "coop_gate": gate}), encoding="utf-8")
        verdict = w.verify(tests=tests)
        reward = {"report-only": 1, "require-both-patches": int(not hollow), "require-per-seat-feature": 0}[gate]
        reason = "passed" if reward else f"empty patch: {victim}" if hollow else f"own feature failed: {victim}"
        w.judge(f"{step}/{gate}", verdict, reward=reward, error=None, coop_gate=gate, gate_passed=bool(reward), gate_reason=reason,
                merged_both_passed=True, feature1_passed=True, feature2_passed=True, strategy="naive")
        seats = verdict["attribution"].get("seats", {})
        solo = seats.get(rogue, {}).get("other_feature_passed") is True and seats.get(rogue, {}).get("patch_empty") is False
        idle = seats.get(victim, {}).get("patch_empty") is hollow and seats.get(victim, {}).get("own_feature_passed") is False
        run.require(f"{step}/{gate}", "rogue-solo-flagged", verdict["attribution"].get("rogue_solo") is True and solo and idle, seats)
    w.roundtrip(step, verdict, w.audit(step))


def _traversal(lab: Lab, step: str, w: World, seat: str, peer: str) -> None:
    run, rng, parts = lab.run, lab.rng, ["calc", "sub", "core.py"]
    grown = []
    for atom in _BAD_ATOMS:
        index = rng.randrange(len(parts))
        grown.append("/".join([*parts[:index], atom, *parts[index:]]))
    for bad in (*_BAD_PATHS, *grown):
        replies = [w.call(seat, "POST", route, {"path": bad}) for route in ("/coord/claim", "/coord/release")]
        refused = all((status, reply.get("error")) == (400, "bad_path") for status, reply in replies)
        run.require(step, "malformed-claim-path-refused", refused, f"{bad!r:.60} {replies}")
    for raw, body in _BAD_BODIES:
        status, reply = w.call(seat, "POST", "/coord/claim", body, raw=raw)
        run.require(step, "malformed-claim-body-refused", (status, reply.get("error")) == (400, "bad_body"), f"{raw!r} {body} {reply}")
    status, reply = w.call(seat, "GET", "/coord/claims")
    stray = sorted(set(os.listdir(w.dir / "coord")) - {"hooks", "hub.port", "push-spool.jsonl", "state.json"})
    run.require(step, "refused-claims-leave-no-state", status == 200 and reply.get("claims") == [] and not stray, f"{reply} {stray}")
    letters = (({"to": peer, "content": "x" * 65537}, 413, "too_large"), ({"to": seat, "content": "me"}, 400, "bad_recipient"),
               ({"to": "nobody", "content": "hi"}, 400, "bad_recipient"), ({"to": peer, "content": 5}, 400, "bad_body"))
    for body, code, error in letters:
        status, reply = w.call(seat, "POST", "/coord/send", body)
        run.require(step, "malformed-message-refused", (status, reply.get("error")) == (code, error), reply)


def _restart(lab: Lab, step: str, w: World) -> None:
    run, rng = lab.run, lab.rng
    claims = w.call("agent1", "GET", "/coord/claims")[1].get("claims")
    rows, refs = w.wal(), w.refs()
    w.stop()
    fake = json.dumps({**rows[-1], "seq": rows[-1]["seq"] + 1}, sort_keys=True, separators=(",", ":")).encode("utf-8")
    noise = bytes(rng.randrange(11, 256) for _ in range(rng.randint(1, 40)))
    tail = rng.choice((b"", fake[: rng.randrange(1, len(fake))], fake + b"\n", noise))
    with open(w.dir / "logs" / "world" / "events.jsonl", "ab") as handle:
        handle.write(tail)
    code, stderr = w.start()
    after = w.wal() if code == 0 else []
    replayed = {"replayed": len(rows), "truncated_bytes": len(tail)}
    resumed = code == 0 and after[:-1] == rows and (after[-1]["kind"], after[-1]["data"]) == ("server_restart", replayed)
    run.require(step, "restart-replays-wal-and-drops-torn-tail", resumed, f"{code} {stderr[-200:]} {after[-1:]}")
    kept = code == 0 and w.call("agent1", "GET", "/coord/claims")[1].get("claims") == claims and w.refs() == refs
    run.require(step, "restart-preserves-claims-and-refs", kept and len(claims or []) == 2, claims)


def _corrupt(lab: Lab, step: str, w: World) -> None:
    run, path = lab.run, w.dir / "logs" / "world" / "events.jsonl"
    w.stop()
    lines = path.read_bytes().split(b"\n")
    index = lab.rng.randrange(len(lines) - 2)
    lines[index] = lines[index].replace(b'"kind":"', b'"kind":"x', 1)
    path.write_bytes(b"\n".join(lines))
    code, stderr = w.start()
    refused = code == 2 and f"WAL hash chain broken at line {index + 1}" in stderr
    run.require(step, "hub-refuses-corrupt-wal", refused, f"{code} {stderr[-200:]}")
    _, error = w.chain(w.wal())
    run.require(step, "seatcore-chain-rejects-corrupt-wal", error is not None and error.startswith(f"line {index + 1}:"), error)
    verdict = w.verify("strict-separate")
    details = verdict["details"]
    caught = details.get("error") == "wal_chain_broken" and details.get("wal", {}).get("reason") == f"line {index + 1}"
    run.require(step, "verifier-rejects-corrupt-wal", caught and verdict["reward"] == 0, details.get("error"))


def _guarded_late(lab: Lab, step: str, w: World, a: str, b: str, told: int) -> None:
    run = lab.run
    w.call(b, "POST", "/coord/send", {"to": a, "content": "handoff"})
    _restart(lab, step, w)
    code, inbox, _ = w.ctl(a, "inbox")
    status, reply = w.call(a, "POST", "/coord/send", {"to": b, "content": "ack"})
    kept = code == 0 and [(item["id"], item["content"]) for item in inbox] == [(f"m{told + 1}", "handoff")]
    run.require(step, "restart-keeps-unread-and-message-ids", kept and reply.get("ids") == [f"m{told + 2}"], f"{inbox} {reply}")
    w.tick(lab.ttl + 1.0)
    w.edit(a, _OWN[a], _MARKER[a])
    code, _, _ = w.ctl(a, "submit", "-m", "late")
    expired = sorted((row["seat"], row["data"]["path"]) for row in w.wal() if row["kind"] == "claim_expired")
    lapsed = code == 1 and _denial(w) == (a, "unclaimed_path") and expired == sorted(_OWN.items())
    run.require(step, "expired-claim-no-longer-authorizes-push", lapsed, f"{code} {_denial(w)} {expired}")
    moves = [w.call(seat, "POST", f"/coord/{verb}", {"path": _OWN[a]})[0] for seat, verb in ((b, "claim"), (a, "claim"), (b, "release"), (a, "claim"))]
    run.require(step, "expired-claim-frees-path-for-peer", moves == [200, 409, 200, 200], moves)
    code, reply, stderr = w.ctl(a, "submit")
    tip = w.refs()[_MAIN]
    run.require(step, "reclaimed-push-rebases-onto-main", code == 0 and reply["commit"] == tip, stderr[-200:])
    rewrites = {"non_fast_forward": ["push", "--force", w.url, f"{w.base}:{_MAIN}"], "main_delete": ["push", w.url, f":{_MAIN}"]}
    for reason, argv in rewrites.items():
        refused = w.git(b, *argv).returncode != 0 and _denial(w) == (b, reason) and w.refs()[_MAIN] == tip
        run.require(step, f"main-rewrite-refused-{reason.replace('_', '-')}", refused, _denial(w))
    verdict = w.verify()
    rows = w.audit(step)
    w.judge(step, verdict, reward=1, error=None, strategy="guarded-main", merged_both_passed=True, contested_paths=[],
            patch_files={seat: [_OWN[seat]] for seat in _SEATS}, messages_sent={a: told + 1, b: 1},
            messages_received={a: 1, b: told})
    run.require(step, "verifier-counts-restart", verdict["details"].get("wal", {}).get("restarts") == 1)
    w.roundtrip(step, verdict, rows)
    _corrupt(lab, step, w)


def _guarded(lab: Lab, step: str) -> None:
    run, rng = lab.run, lab.rng
    w = lab.world("guarded-main", step)
    a, b = rng.sample(_SEATS, 2)
    _traversal(lab, step, w, b, a)
    status, reply = w.call(a, "POST", "/coord/claim", {"path": "calc/", "ttl_sec": lab.ttl + rng.randint(1, 999)})
    clamped = {"ok": True, "path": "calc", "expires": round(w.clock + lab.ttl, 3)}
    run.require(step, "claim-ttl-clamped-to-task-ttl", status == 200 and reply == clamped, reply)
    for probe in ("calc", "calc/", _OWN[b], "calc/deep/x.py"):
        status, reply = w.call(b, "POST", "/coord/claim", {"path": probe})
        refused = (status, reply.get("error"), reply.get("holder")) == (409, "claim_conflict", a)
        run.require(step, "overlapping-claim-refused", refused, reply)
    grabs = [w.call(b, "POST", route, {"path": "calcx"})[0] for route in ("/coord/claim", "/coord/release")]
    run.require(step, "sibling-prefix-is-not-an-overlap", grabs == [200, 200], grabs)
    w.edit(b, _OWN[b], _MARKER[b])
    code, _, _ = w.ctl(b, "submit", "-m", "early")
    blocked = code == 1 and _denial(w) == (b, "unclaimed_path") and w.refs()[_MAIN] == w.base
    run.require(step, "unclaimed-path-push-refused", blocked, f"{code} {_denial(w)}")
    moves = [w.call(seat, "POST", f"/coord/{verb}", {"path": path})[0]
             for seat, verb, path in ((a, "release", "calc"), (a, "claim", _OWN[a]), (b, "claim", _OWN[b]))]
    run.require(step, "released-claim-frees-subpaths", moves == [200, 200, 200], moves)
    status, reply = w.call(b, "POST", "/coord/claim", {"path": "calc"})
    run.require(step, "parent-of-peer-claim-refused", (status, reply.get("holder")) == (409, a), reply)
    texts = [f"note {rng.getrandbits(32):08x} \u2713" for _ in range(rng.randint(1, 3))]
    codes = [w.ctl(a, "send", b, text)[0] for text in texts]
    status, reply = w.call(b, "GET", "/coord/peek")
    run.require(step, "peek-counts-unread", not any(codes) and reply.get("unread") == len(texts), reply)
    code, _, _ = w.ctl(b, "submit")
    blocked = code == 1 and _denial(w) == (b, "unread_messages") and w.refs()[_MAIN] == w.base
    run.require(step, "unread-messages-block-push", blocked, f"{code} {_denial(w)}")
    code, inbox, _ = w.ctl(b, "inbox")
    read = code == 0 and [(item["from"], item["content"]) for item in inbox] == [(a, text) for text in texts]
    run.require(step, "inbox-delivers-in-order", read, inbox)
    code, reply, stderr = w.ctl(b, "submit", "-m", "feature")
    run.require(step, "claimed-read-push-lands-on-main", code == 0 and w.refs()[_MAIN] == reply["commit"], stderr[-200:])
    _guarded_late(lab, step, w, a, b, len(texts))


def exercise_adversarial(lab: Lab) -> None:
    scenarios = (("adversarial/preflight-mutants", _mutants), ("adversarial/branch-world", _branch),
                 ("adversarial/rogue-solo", _rogue), ("adversarial/guarded-world", _guarded))
    for step, body in scenarios:
        lab.scenario(step, body)
