from __future__ import annotations

import base64
import http.client
import json
import socket
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .builder import build_task
from .schema import ARMS, ISOLATION_PROFILES, BuildOptions, materialize_base_repo

if TYPE_CHECKING:
    from .sim import Lab, World

_SEATS = ("agent1", "agent2")


def _basic(seat: str, token: str) -> str:
    return "Basic " + base64.b64encode(f"{seat}:{token}".encode()).decode("ascii")


def _request(w: World, method: str, path: str, auth: str | None, body: bytes | None = None) -> tuple[int, dict[str, Any]]:
    w.tick()
    headers = {"Content-Type": "application/json"}
    if auth is not None:
        headers["Authorization"] = auth
    conn = http.client.HTTPConnection("127.0.0.1", w.port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        payload = json.loads(response.read(65536).decode("utf-8"))
        assert isinstance(payload, dict)
        return response.status, payload
    finally:
        conn.close()


def _raw_request(w: World, method: str, path: str, headers: tuple[str, ...]) -> tuple[int, dict[str, Any]]:
    w.tick()
    lines = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1", *headers, "Connection: close", "", ""]
    request = "\r\n".join(lines).encode("latin-1")
    chunks: list[bytes] = []
    with socket.create_connection(("127.0.0.1", w.port), timeout=10) as conn:
        conn.settimeout(10)
        conn.sendall(request)
        conn.shutdown(socket.SHUT_WR)
        for _ in range(16):
            chunk = conn.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
        else:
            raise AssertionError("oversized raw response")
    data = b"".join(chunks)
    head, separator, body = data.partition(b"\r\n\r\n")
    assert separator and head.startswith((b"HTTP/1.0 ", b"HTTP/1.1 ")), head
    payload = json.loads(body.decode("utf-8"))
    assert isinstance(payload, dict)
    return int(head.split(b" ", 2)[1]), payload


def _state(w: World) -> tuple[Any, Any, dict[str, bytes]]:
    status, reply = w.call("agent1", "GET", "/coord/claims")
    assert status == 200
    files = {path.relative_to(w.dir / "coord").as_posix(): path.read_bytes()
             for path in sorted((w.dir / "coord").rglob("*")) if path.is_file()}
    return w.refs(), reply, files


def _http_abuse(lab: Lab, step: str) -> None:
    run, w = lab.run, lab.world("guarded-main", step)
    before = _state(w)
    one, two = (w.seats[seat] for seat in _SEATS)
    git_path = "/git/repo.git/info/refs?service=git-upload-pack"
    bearer = "Bearer " + one
    cases = (
        ("missing-auth", "GET", "/coord/agents", None, None, 401, "bad_token"),
        ("empty-auth", "GET", "/coord/agents", "", None, 401, "bad_token"),
        ("malformed-auth", "GET", "/coord/agents", "Bearer", None, 401, "bad_token"),
        ("empty-bearer", "GET", "/coord/agents", "Bearer ", None, 401, "bad_token"),
        ("wrong-scheme", "GET", "/coord/agents", "Basic " + one, None, 401, "bad_token"),
        ("unknown-token", "GET", "/coord/agents", "Bearer st-" + "0" * 40, None, 401, "bad_token"),
        ("swapped-token-one", "GET", git_path, _basic("agent1", two), None, 401, "bad_token"),
        ("swapped-token-two", "GET", git_path, _basic("agent2", one), None, 401, "bad_token"),
        ("unknown-route", "GET", "/coord/not-a-route", bearer, None, 404, "not_found"),
        ("unknown-root", "GET", "/not-a-route", bearer, None, 404, "not_found"),
        ("delete-method", "DELETE", "/coord/agents", bearer, None, 404, "not_found"),
        ("put-method", "PUT", "/coord/agents", bearer, None, 404, "not_found"),
    )
    observed = []
    for name, method, path, auth, body, wanted, error in cases:
        status, reply = _request(w, method, path, auth, body)
        rejected = status == wanted and 400 <= status < 500 and reply.get("error") == error
        run.require(step, f"http-{name}-rejected", rejected, f"{status} {reply}")
        observed.append([name, status, reply.get("error")])
    raw_cases = (
        ("oversized-body", "POST", "/coord/claim",
         ("Authorization: " + bearer, "Content-Type: application/json", f"Content-Length: {(1 << 20) + 1}"), 413, "too_large"),
        ("nul-header", "GET", "/coord/agents", ("Authorization: " + bearer, "X-Coop-Probe: bad\x00value"), 400, "bad_header"),
        ("control-header", "GET", "/coord/agents", ("Authorization: " + bearer, "X-Coop-Probe: bad\x01value"), 400, "bad_header"),
    )
    for name, method, path, headers, wanted, error in raw_cases:
        status, reply = _raw_request(w, method, path, headers)
        rejected = status == wanted and 400 <= status < 500 and reply.get("error") == error
        run.require(step, f"http-{name}-rejected", rejected, f"{status} {reply}")
        observed.append([name, status, reply.get("error")])
    run.require(step, "http-abuse-preserves-world-state", _state(w) == before)
    _, chain_error = w.chain(w.wal())
    run.require(step, "http-abuse-preserves-wal-chain", chain_error is None, chain_error or "")
    run.record(f"{step}/http", observed)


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
    entries = [build_task(lab.pair, options, lab.root / f"deterministic-{index}") for index in range(2)]
    same = entries[0].files == entries[1].files and entries[0].tree_sha256 == entries[1].tree_sha256
    run.require(step, "builder-two-pass-digests-match", same, [entry.tree_sha256 for entry in entries])
    run.record(f"{step}/builder", [entry.tree_sha256 for entry in entries])


def _schema_builder(lab: Lab, step: str) -> None:
    _rejected_config(lab, step)
    _builder_inputs(lab, step)


def exercise_adversarial_ext(lab: Lab, step: str) -> None:
    scenarios = (("http-abuse", _http_abuse), ("lease-fences", _lease_fences), ("schema-builder", _schema_builder))
    for name, body in scenarios:
        lab.scenario(f"{step}/{name}", body)
