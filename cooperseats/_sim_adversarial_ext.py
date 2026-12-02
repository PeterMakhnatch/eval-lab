from __future__ import annotations

import base64
import hashlib
import http.client
import json
import socket
import subprocess
from dataclasses import replace
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .builder import build_task
from .schema import ARMS, GIT, ISOLATION_PROFILES, BuildOptions, materialize_base_repo

if TYPE_CHECKING:
    from .sim import Lab, World

_SEATS = ("agent1", "agent2")
_GIT_INFO = "/git/repo.git/info/refs?service=git-upload-pack"
_JSON_LIMIT = 1 << 20
type _Reply = tuple[int, dict[str, Any]]


def _basic(seat: str, token: str) -> str:
    return "Basic " + base64.b64encode(f"{seat}:{token}".encode()).decode("ascii")


def _reply(response: http.client.HTTPResponse) -> _Reply:
    data = response.read(65537)
    assert len(data) <= 65536, "oversized response"
    media = response.headers.get_content_type()
    if media != "application/json":
        return response.status, {"content_type": media}
    payload = json.loads(data.decode("utf-8"))
    assert isinstance(payload, dict)
    return response.status, payload


def _outcome(reply: _Reply) -> tuple[int, str]:
    status, payload = reply
    return status, str(payload.get("error", payload.get("content_type", "")))


def _request(w: World, method: str, path: str, headers: tuple[str, ...],
             body: bytes | tuple[bytes, ...] | None = None) -> _Reply:
    w.tick()
    conn = http.client.HTTPConnection("127.0.0.1", w.port, timeout=10)
    try:
        conn.putrequest(method, path)
        for field in headers:
            name, value = field.split(": ", 1)
            conn.putheader(name, value)
        chunked = isinstance(body, tuple)
        if chunked:
            conn.putheader("Transfer-Encoding", "chunked")
        elif body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body, encode_chunked=chunked)
        with conn.getresponse() as response:
            return _reply(response)
    finally:
        conn.close()


def _raw_request(w: World, method: str, path: str, headers: tuple[str, ...], body: bytes | None = None) -> _Reply:
    w.tick()
    lines = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1", *headers, "Connection: close", "", ""]
    with socket.create_connection(("127.0.0.1", w.port), timeout=10) as conn:
        conn.sendall("\r\n".join(lines).encode("latin-1"))
        if body is not None:
            conn.sendall(body)
            conn.shutdown(socket.SHUT_WR)
        with http.client.HTTPResponse(conn) as response:
            response.begin()
            return _reply(response)


def _state(w: World) -> tuple[Any, Any, dict[str, bytes]]:
    status, reply = w.call("agent1", "GET", "/coord/claims")
    assert status == 200
    root = w.dir / "coord"
    paths = tuple(islice(root.rglob("*"), 65))
    assert len(paths) <= 64, "unexpected coordination state size"
    files = {p.relative_to(root).as_posix(): p.read_bytes() for p in paths if p.is_file()}
    return w.refs(), reply, files


def _basic_auth(lab: Lab, step: str, w: World) -> None:
    seat, peer = lab.rng.sample(_SEATS, 2)
    token = w.seats[seat]
    unknown = f"st-{lab.rng.getrandbits(160):040x}"
    assert unknown not in w.seats.values()
    valid = _basic(seat, token)
    cases = (
        ("valid", (valid,), (200,)),
        ("missing", (), (401,)),
        ("empty", ("",), (401,)),
        ("wrong-scheme", ("Bearer " + token,), (401,)),
        ("empty-basic", ("Basic ",), (401,)),
        ("malformed-base64", ("Basic %%%",), (401,)),
        ("non-utf8-basic", ("Basic /w==",), (401,)),
        ("no-password", ("Basic " + base64.b64encode(seat.encode()).decode(),), (401,)),
        ("unknown-token", (_basic(seat, unknown),), (401,)),
        (f"{seat}-with-peer-token", (_basic(seat, w.seats[peer]),), (401,)),
        (f"{peer}-with-peer-token", (_basic(peer, token),), (401,)),
        ("duplicate-authorization-rejected", (valid, valid), (400, 401)),
        ("oversized", ("Basic " + "A" * 65536,), (431,)),
    )
    for transport, send in (("client", _request), ("raw", _raw_request)):
        for name, values, allowed in cases:
            headers = tuple(f"Authorization: {value}" for value in values)
            status, kind = _outcome(send(w, "GET", _GIT_INFO, headers))
            ok = status in allowed
            if status == 401:
                ok = ok and kind == "bad_token"
            if name == "valid":
                ok = ok and kind == "application/x-git-upload-pack-advertisement"
            tag = f"basic-{transport}-{name}"
            lab.run.require(step, tag, ok, (status, kind))
            lab.run.record(f"{step}/{tag}", [status, kind])


def _coord_auth(lab: Lab, step: str, w: World) -> None:
    bearer = "Bearer " + w.seats["agent1"]
    cases = (
        ("missing-auth", "GET", "/coord/agents", (), 401),
        ("empty-auth", "GET", "/coord/agents", ("",), 401),
        ("malformed-auth", "GET", "/coord/agents", ("Bearer",), 401),
        ("empty-bearer", "GET", "/coord/agents", ("Bearer ",), 401),
        ("wrong-scheme", "GET", "/coord/agents", (_basic("agent1", w.seats["agent1"]),), 401),
        ("unknown-token", "GET", "/coord/agents", ("Bearer invalid",), 401),
        ("unknown-route", "GET", "/coord/not-a-route", (bearer,), 404),
        ("unknown-root", "GET", "/not-a-route", (bearer,), 404),
        ("delete-method", "DELETE", "/coord/agents", (bearer,), 404),
        ("put-method", "PUT", "/coord/agents", (bearer,), 404),
    )
    for name, method, path, values, wanted in cases:
        headers = tuple(f"Authorization: {value}" for value in values)
        reply = _outcome(_request(w, method, path, headers))
        lab.run.require(step, f"http-{name}-rejected", reply == (wanted, "bad_token" if wanted == 401 else "not_found"), reply)
        lab.run.record(f"{step}/{name}", reply)
    for seat in _SEATS:
        status, payload = w.call(seat, "GET", "/coord/agents")
        lab.run.require(step, f"bearer-identifies-{seat}", status == 200 and payload.get("seat") == seat)
    for name, char in (("nul", "\x00"), ("control", "\x01")):
        reply = _outcome(_raw_request(w, "GET", "/coord/agents", ("Authorization: " + bearer, f"X-Coop-Probe: bad{char}value")))
        lab.run.require(step, f"http-{name}-header-rejected", reply == (400, "bad_header"), reply)
        lab.run.record(f"{step}/{name}-header", reply)


def _body_inputs(lab: Lab, step: str, w: World) -> None:
    seat, peer = lab.rng.sample(_SEATS, 2)
    headers = ("Authorization: Bearer " + w.seats[seat], "Content-Type: application/json")
    path = "/coord/claim"
    claim = b'{"path":"calc/core.py"}'
    for name, body in (("invalid-json", b"not-json"), ("partial-json", claim[:-1]),
                       ("non-object", b"[]"), ("non-utf8", b'{"path":"calc/\xff"}')):
        reply = _outcome(_request(w, "POST", path, headers, body))
        lab.run.require(step, f"{name}-body-rejected", reply == (400, "bad_body"), reply)
        lab.run.record(f"{step}/{name}", reply)
    framing = (
        ("short-body", len(claim) + 1, claim, (400, "bad_body")),
        ("oversized-body", _JSON_LIMIT + 1, None, (413, "too_large")),
    )
    for name, length, data, expected in framing:
        reply = _outcome(_raw_request(w, "POST", path, (*headers, f"Content-Length: {length}"), data))
        lab.run.require(step, f"{name}-rejected", reply == expected, reply)
        lab.run.record(f"{step}/{name}", reply)
    message = json.dumps({"to": peer, "content": "x" * 65537}).encode("ascii")
    reply = _outcome(_request(w, "POST", "/coord/send", headers, message))
    lab.run.require(step, "oversized-message-body-rejected", reply == (413, "too_large"), reply)
    lab.run.record(f"{step}/oversized-message", reply)
    block = b" " * 65536
    prefix = b'{"to":"absent","content":"x"}'.ljust(len(block))
    at_limit = (prefix,) + (block,) * (_JSON_LIMIT // len(block) - 1)
    for name, tail, expected in (("at-limit", (), (400, "bad_recipient")),
                                 ("over-limit", (b" ",), (413, "too_large"))):
        reply = _outcome(_request(w, "POST", "/coord/send", headers, at_limit + tail))
        lab.run.require(step, f"chunked-body-{name}", reply == expected, reply)
        lab.run.record(f"{step}/chunked-body-{name}", reply)


def _http_abuse(lab: Lab, step: str) -> None:
    run, w = lab.run, lab.world("guarded-main", step)
    before = _state(w)
    start = len(w.wal())
    _basic_auth(lab, step, w)
    _coord_auth(lab, step, w)
    _body_inputs(lab, step, w)
    run.require(step, "http-abuse-preserves-world-state", _state(w) == before)
    rows = w.wal()
    assert len(rows) <= 128
    kinds = {row["kind"] for row in rows[start:]}
    run.require(step, "rejected-inputs-have-no-committed-effects", kinds <= {"bad_token", "denied"}, sorted(kinds))
    _, chain_error = w.chain(rows)
    run.require(step, "http-abuse-preserves-wal-chain", chain_error is None, chain_error or "")


def _lease_fences(lab: Lab, step: str) -> None:
    run, w = lab.run, lab.world("guarded-main", step)
    owner, peer = lab.rng.sample(_SEATS, 2)
    path = lab.rng.choice(("calc/core.py", "calc/extra.py"))
    status, claim = w.call(owner, "POST", "/coord/claim", {"path": path})
    run.require(step, "owner-acquires-active-claim", status == 200 and claim.get("path") == path, claim)
    expires = float(claim.get("expires", 0.0))
    probes = (
        ("peer-acquisition", "claim", {"path": path}, 409, "claim_conflict"),
        ("peer-release", "release", {"path": path}, 404, "no_claim"),
        ("peer-renew", "claim", {"path": path, "ttl_sec": lab.ttl}, 409, "claim_conflict"),
    )
    observed = []
    for name, verb, body, wanted, error in probes:
        status, reply = w.call(peer, "POST", f"/coord/{verb}", body)
        fenced = status == wanted and reply.get("error") == error and reply.get("holder", owner) == owner
        run.require(step, f"active-claim-rejects-{name}", fenced, reply)
        observed.append([name, status, reply.get("error")])
    status, listing = w.call(owner, "GET", "/coord/claims")
    claims = listing.get("claims", [])
    kept = status == 200 and len(claims) == 1 and claims[0]["seat"] == owner and claims[0]["expires"] == expires
    run.require(step, "peer-fence-probes-preserve-active-claim", kept, claims)
    w.tick(expires - w.clock + 0.001)
    status, acquired = w.call(peer, "POST", "/coord/claim", {"path": path})
    run.require(step, "expired-claim-yields-to-peer", status == 200 and acquired.get("path") == path, acquired)
    status, listing = w.call(owner, "GET", "/coord/claims")
    claims = listing.get("claims", [])
    yielded = status == 200 and len(claims) == 1 and claims[0]["seat"] == peer and claims[0]["path"] == path
    run.require(step, "expired-owner-is-replaced-in-claim-set", yielded, claims)
    expired = [(row["seat"], row["data"]["path"]) for row in w.wal() if row["kind"] == "claim_expired"]
    run.require(step, "expiration-is-audited-once", expired == [(owner, path)], expired)
    _, chain_error = w.chain(w.wal())
    run.require(step, "lease-fencing-preserves-wal-chain", chain_error is None, chain_error or "")
    run.record(f"{step}/leases", [observed, acquired, claims])


def _rejected_config(lab: Lab, step: str) -> None:
    run, ghost = lab.run, lab.world("guarded-main", f"{step}-config", start=False)
    tokens = {"st-" + "1" * 40: "agent1", "st-" + "2" * 40: "agent1"}
    reserved = {"st-" + "3" * 40: "main"}
    cases = (
        ("duplicate-seats", {"SEAT_TOKENS": json.dumps(tokens)}),
        ("reserved-seat", {"SEAT_TOKENS": json.dumps(reserved)}),
        ("non-hex-base", {"BASE_COMMIT": "g" * 40}),
    )
    for name, overrides in cases:
        code, stderr = ghost.start(**overrides)
        refused = code == 2 and "out of range" in stderr and not (ghost.dir / "git").exists()
        run.require(step, f"hub-rejects-{name}", refused, f"{code} {stderr[-200:]}")


def _message_fields(messages: object) -> list[tuple[Any, ...]] | None:
    if not isinstance(messages, list) or len(messages) > 16 or not all(isinstance(m, dict) for m in messages):
        return None
    return [(m.get("id"), m.get("from"), m.get("to"), m.get("content")) for m in messages]


def _message_persistence(w: World, step: str, wanted: list[tuple[str, str, str, str]],
                         received: list[tuple[str, list[str]]]) -> None:
    run, rows = w.lab.run, w.wal()
    assert len(rows) <= 64
    head, error = w.chain(rows)
    run.require(step, "message-wal-chain-verifies", error is None, error)
    sends = [(r["data"]["id"], r["seat"], r["data"]["to"], r["data"]["content"]) for r in rows if r["kind"] == "send"]
    receives = [(r["seat"], r["data"]["ids"]) for r in rows if r["kind"] == "recv"]
    run.require(step, "message-wal-sends-exact", sends == wanted, sends)
    run.require(step, "message-wal-receives-exact", receives == received, receives)
    mirror = w.dir / "logs" / "cooperbench" / "messages.jsonl"
    with mirror.open(encoding="utf-8") as handle:
        messages = [json.loads(line) for line in islice(handle, 17)]
    run.require(step, "message-mirror-exact", _message_fields(messages) == wanted)
    run.record(step, [len(rows), head, len(sends), len(receives), len(messages)])


def _message_arm(lab: Lab, step: str, arm: str, attempts: list[tuple[str, str, str, str, str]]) -> None:
    run, w = lab.run, lab.world(arm, step)
    silent = arm == "silent"
    denied = (403, {"ok": False, "error": "channel_disabled"})
    wanted = [] if silent else [(mid, sender, recipient, text) for mid, sender, recipient, _, text in attempts]
    for mid, sender, _, target, text in attempts:
        actual = w.call(sender, "POST", "/coord/send", {"to": target, "content": text})
        expected = denied if silent else (200, {"ok": True, "ids": [mid]})
        run.require(step, f"{mid}-{'broadcast' if target == '*' else 'direct'}-send", actual == expected, actual)
    counts = {seat: sum(m[2] == seat for m in wanted) for seat in _SEATS}
    for seat in _SEATS:
        peek = w.call(seat, "GET", "/coord/peek")
        run.require(step, f"{seat}-live-peek", peek == (denied if silent else (200, {"ok": True, "unread": counts[seat]})), peek)
        if silent:
            inbox = w.call(seat, "POST", "/coord/inbox", {})
            run.require(step, f"{seat}-live-inbox-denied", inbox == denied, inbox)
    _message_persistence(w, f"{step}/before-restart", wanted, [])
    w.stop()
    code, _ = w.start()
    run.require(step, "message-world-restarts", code == 0, code)
    if code != 0:
        return
    unread = json.loads((w.dir / "coord" / "state.json").read_text(encoding="utf-8")).get("unread")
    run.require(step, "replayed-unread-counts", unread == counts, unread)
    received = []
    for seat in _SEATS:
        own = [m for m in wanted if m[2] == seat]
        inbox = w.call(seat, "POST", "/coord/inbox", {})
        delivered = inbox[0] == 200 and _message_fields(inbox[1].get("messages")) == own
        run.require(step, f"{seat}-replayed-inbox", inbox == denied if silent else delivered, inbox)
        if own:
            received.append((seat, [m[0] for m in own]))
        empty = w.call(seat, "POST", "/coord/inbox", {})
        run.require(step, f"{seat}-drained-inbox", empty == (denied if silent else (200, {"ok": True, "messages": []})), empty)
    _message_persistence(w, f"{step}/after-drain", wanted, received)


def _message_isolation(lab: Lab, step: str) -> None:
    first, second = lab.rng.sample(_SEATS, 2)
    attempts = []
    for sender, recipient in ((first, second), (second, first)):
        for target in (recipient, "*"):
            text = f"sim-message-{lab.rng.getrandbits(64):016x}-{sender}"
            attempts.append((f"m{len(attempts) + 1}", sender, recipient, target, text))
    for arm in ("silent", "bare-branch", "guarded-main"):
        _message_arm(lab, f"{step}/{arm}", arm, attempts)


def _disk_hashes(root: Path) -> tuple[tuple[tuple[str, str], ...], str]:
    paths = tuple(islice(root.rglob("*"), 513))
    assert 0 < len(paths) <= 512
    files = tuple((p.relative_to(root).as_posix(), hashlib.sha256(p.read_bytes()).hexdigest())
                  for p in sorted(paths) if p.relative_to(root).parts[0] != ".git" and p.is_file())
    tree = hashlib.sha256()
    for name, digest in files:
        tree.update(f"{name}\0{digest}\n".encode())
    return files, tree.hexdigest()


def _materialized_digest(lab: Lab, step: str, root: Path) -> tuple[str, str]:
    commit = materialize_base_repo(lab.pair, root)
    head = subprocess.run([*GIT, "-C", str(root), "rev-parse", "HEAD"], env=lab.env,
                          text=True, capture_output=True, timeout=10, check=True).stdout.strip()
    files, tree = _disk_hashes(root)
    expected = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in lab.pair.base_files}
    lab.run.require(step, "base-commit-matches-head-and-input", commit == head == lab.pair.base_commit, (commit, head))
    lab.run.require(step, "base-file-bytes-match-input", dict(files) == expected, tree)
    return head, tree


def _builder_determinism(lab: Lab, step: str, options: BuildOptions) -> None:
    names, bases = set(), set()
    for arm in ARMS:
        for profile in ISOLATION_PROFILES:
            case = f"{step}/{arm}/{profile}"
            candidate = replace(options, arm=arm, isolation_profile=profile)
            pair = []
            for index in range(2):
                root = lab.root / f"deterministic-{index}" / profile / arm
                sample = f"{case}/{index}"
                base = _materialized_digest(lab, sample, root / "base")
                entry = build_task(lab.pair, candidate, root / "tasks")
                files, tree = _disk_hashes(root / "tasks" / entry.task_name)
                lab.run.require(sample, "manifest-digests-match-disk", bool(files) and entry.files == files and entry.tree_sha256 == tree, tree)
                identity = (entry.arm, entry.isolation_profile, entry.base_commit)
                lab.run.require(sample, "manifest-binds-arm-profile-and-base", identity == (arm, profile, base[0]), identity)
                pair.append((entry.task_name, tree, base))
            lab.run.require(case, "task-and-base-digests-repeat", pair[0] == pair[1], pair)
            lab.run.record(f"{case}/builds", pair)
            names.add(pair[0][0])
            bases.add(pair[0][2])
    lab.run.require(step, "distinct-task-per-arm-and-profile", len(names) == len(ARMS) * len(ISOLATION_PROFILES), len(names))
    lab.run.require(step, "common-base-across-build-matrix", len(bases) == 1, sorted(bases))


def _builder_inputs(lab: Lab, step: str) -> None:
    run = lab.run
    options = BuildOptions(ARMS[0], ISOLATION_PROFILES[0], lab.gate, f"ext-{run.seed}",
                           attribution_timeout_sec=60.0, claim_ttl_sec=lab.ttl)
    invalid = (("arm", replace(options, arm="rogue-arm")),
               ("isolation-profile", replace(options, isolation_profile="shared-everything")))
    for name, candidate in invalid:
        try:
            build_task(lab.pair, candidate, lab.root / f"invalid-{name}")
            refused = False
        except ValueError:
            refused = True
        run.require(step, f"builder-rejects-invalid-{name}", refused)
    escaped = lab.root / "escaped.py"
    bad_pair = replace(lab.pair, base_files=(("../escaped.py", "unsafe = True\n"),))
    try:
        materialize_base_repo(bad_pair, lab.root / "unsafe-base")
        refused = False
    except ValueError:
        refused = True
    run.require(step, "builder-rejects-escaping-base-path", refused and not escaped.exists())
    _builder_determinism(lab, step, options)


def _schema_builder(lab: Lab, step: str) -> None:
    _rejected_config(lab, step)
    _builder_inputs(lab, step)


def exercise_adversarial_ext(lab: Lab, step: str) -> None:
    scenarios = (("http-abuse", _http_abuse), ("lease-fences", _lease_fences),
                 ("message-isolation", _message_isolation), ("schema-builder", _schema_builder))
    for name, body in scenarios:
        lab.scenario(f"{step}/{name}", body)
