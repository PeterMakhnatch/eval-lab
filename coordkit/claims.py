from __future__ import annotations

import builtins
from typing import Any

from .codec import Reject, clamp_ttl, clean_str, strict_int

MAX_CLAIMS_TOTAL = 64
MAX_CLAIMS_PER_AGENT = 8
MAX_PREFIX_CHARS = 256
MAX_CHECK_PATHS = 64
TTL_MIN_SEC = 10
TTL_DEFAULT_SEC = 300
TTL_MAX_SEC = 3600


def _reject_prefix(reason: str) -> None:
    raise Reject(400, "invalid_prefix", reason=reason)


def normalize_prefix(raw: Any) -> str:
    if isinstance(raw, str) and len(raw) > MAX_PREFIX_CHARS:
        _reject_prefix("too_long")
    cleaned = clean_str(raw, MAX_PREFIX_CHARS)
    if cleaned is None:
        _reject_prefix("not_clean")
    assert isinstance(cleaned, str)
    if cleaned.startswith("/"):
        _reject_prefix("absolute")
    if "\\" in cleaned:
        _reject_prefix("backslash")
    if "\x00" in cleaned:
        _reject_prefix("nul")
    if ":" in cleaned:
        _reject_prefix("colon")
    path = cleaned[:-1] if cleaned.endswith("/") else cleaned
    if not path:
        _reject_prefix("empty")
    segments = path.split("/")
    assert len(segments) <= MAX_PREFIX_CHARS
    for segment in segments:
        if not segment:
            _reject_prefix("empty_segment")
        if segment in (".", ".."):
            _reject_prefix("dot_segment")
    normalized = "/".join(segments)
    assert 0 < len(normalized) <= MAX_PREFIX_CHARS
    return normalized


def prefixes_overlap(a: str, b: str) -> bool:
    return a.startswith(b) or b.startswith(a)


def _clean_agent(raw: Any) -> str:
    agent = clean_str(raw, 64)
    if agent is None:
        raise Reject(400, "invalid_agent")
    return agent


class PathClaimTable:
    def __init__(self) -> None:
        self._claims: dict[int, dict[str, Any]] = {}
        self._next_lease_id = 1

    @staticmethod
    def _view(claim: dict[str, Any]) -> dict[str, Any]:
        return {
            "lease_id": claim["lease_id"],
            "agent": claim["agent"],
            "prefix": claim["prefix"],
            "acquired_at": claim["acquired_at"],
            "expires_at": claim["expires_at"],
            "ttl_sec": claim["ttl_sec"],
        }

    def _ordered(self) -> builtins.list[dict[str, Any]]:
        assert len(self._claims) <= MAX_CLAIMS_TOTAL
        return [self._claims[lease_id] for lease_id in sorted(self._claims)]

    def _assert_invariants(self) -> None:
        claims = self._ordered()
        assert len(claims) <= MAX_CLAIMS_TOTAL
        counts: dict[str, int] = {}
        for claim in claims:
            agent = claim["agent"]
            counts[agent] = counts.get(agent, 0) + 1
            assert counts[agent] <= MAX_CLAIMS_PER_AGENT
            assert claim["lease_id"] < self._next_lease_id
            assert claim["ttl_sec"] >= TTL_MIN_SEC
            assert claim["ttl_sec"] <= TTL_MAX_SEC
        for index, left in enumerate(claims):
            for right in claims[index + 1:]:
                assert left["agent"] == right["agent"] or not prefixes_overlap(left["prefix"], right["prefix"])

    def expire(self, now: float) -> builtins.list[dict[str, Any]]:
        expired = [claim for claim in self._ordered() if claim["expires_at"] <= now]
        for claim in expired:
            del self._claims[claim["lease_id"]]
        self._assert_invariants()
        return [self._view(claim) for claim in expired]

    def claim(self, agent: Any, prefix: Any, now: float, ttl_sec: Any = None) -> dict[str, Any]:
        self.expire(now)
        owner = _clean_agent(agent)
        normalized = normalize_prefix(prefix)
        ttl = clamp_ttl(ttl_sec, TTL_MIN_SEC, TTL_DEFAULT_SEC, TTL_MAX_SEC)
        expires_at = round(now + ttl, 6)
        for existing in self._ordered():
            if existing["agent"] == owner and existing["prefix"] == normalized:
                existing["expires_at"] = expires_at
                existing["ttl_sec"] = ttl
                self._assert_invariants()
                return self._view(existing)
        conflicts = [
            claim for claim in self._ordered()
            if claim["agent"] != owner and prefixes_overlap(normalized, claim["prefix"])
        ]
        if conflicts:
            conflict = conflicts[0]
            raise Reject(409, "path_claim_conflict", prefix=conflict["prefix"], holder=conflict["agent"], lease_id=conflict["lease_id"], expires_at=conflict["expires_at"])
        own_count = sum(claim["agent"] == owner for claim in self._claims.values())
        if own_count >= MAX_CLAIMS_PER_AGENT:
            raise Reject(409, "claim_limit", limit=MAX_CLAIMS_PER_AGENT)
        if len(self._claims) >= MAX_CLAIMS_TOTAL:
            raise Reject(429, "claim_table_full")
        lease_id = self._next_lease_id
        self._next_lease_id += 1
        self._claims[lease_id] = {
            "lease_id": lease_id, "agent": owner, "prefix": normalized,
            "acquired_at": now, "expires_at": expires_at, "ttl_sec": ttl,
        }
        self._assert_invariants()
        return self._view(self._claims[lease_id])

    def _fenced_claim(self, agent: Any, lease_id: Any) -> dict[str, Any]:
        parsed_id = strict_int(lease_id)
        if parsed_id is None:
            raise Reject(400, "invalid_lease_id")
        claim = self._claims.get(parsed_id)
        if claim is None:
            raise Reject(409, "stale_lease_fence", lease_id=parsed_id)
        owner = _clean_agent(agent)
        if claim["agent"] != owner:
            raise Reject(403, "lease_not_owned", holder=claim["agent"])
        return claim

    def renew(self, agent: Any, lease_id: Any, now: float, ttl_sec: Any = None) -> dict[str, Any]:
        self.expire(now)
        claim = self._fenced_claim(agent, lease_id)
        ttl = clamp_ttl(ttl_sec, TTL_MIN_SEC, TTL_DEFAULT_SEC, TTL_MAX_SEC)
        claim["expires_at"] = round(now + ttl, 6)
        claim["ttl_sec"] = ttl
        self._assert_invariants()
        return self._view(claim)

    def release(self, agent: Any, lease_id: Any, now: float) -> dict[str, Any]:
        self.expire(now)
        claim = self._fenced_claim(agent, lease_id)
        result = {"released": claim["prefix"], "lease_id": claim["lease_id"], "agent": claim["agent"]}
        del self._claims[claim["lease_id"]]
        self._assert_invariants()
        return result

    def list(self, now: float) -> builtins.list[dict[str, Any]]:
        self.expire(now)
        return [self._view(claim) for claim in self._ordered()]

    def _deciding_claim(self, agent: str, path: str) -> tuple[str, dict[str, Any] | None]:
        held: dict[str, Any] | None = None
        for claim in self._ordered():
            if claim["agent"] != agent and prefixes_overlap(path, claim["prefix"]):
                return "blocked", claim
            if held is None and claim["agent"] == agent and path.startswith(claim["prefix"]):
                held = claim
        return ("held", held) if held is not None else ("free", None)

    def check_paths(self, agent: Any, paths: Any, now: float) -> dict[str, Any]:
        self.expire(now)
        owner = _clean_agent(agent)
        if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_CHECK_PATHS:
            raise Reject(400, "invalid_paths")
        normalized: list[str] = []
        for path in paths:
            try:
                normalized.append(normalize_prefix(path))
            except Reject as exc:
                if exc.status == 400 and exc.body.get("error") == "invalid_prefix":
                    raise Reject(400, "invalid_paths") from None
                raise
        verdicts: builtins.list[dict[str, Any]] = []
        blocked = 0
        free = 0
        for path in normalized:
            verdict, claim = self._deciding_claim(owner, path)
            blocked += verdict == "blocked"
            free += verdict == "free"
            verdicts.append({"path": path, "verdict": verdict, "holder": claim["agent"] if claim else None, "lease_id": claim["lease_id"] if claim else None})
        return {"ok": blocked == 0 and free == 0, "blocked": blocked, "free": free, "paths": verdicts}

    def compose_path_rules(self, agent: Any, now: float) -> dict[str, Any]:
        self.expire(now)
        owner = _clean_agent(agent)
        own = sorted(claim["prefix"] for claim in self._claims.values() if claim["agent"] == owner)
        deny = sorted(claim["prefix"] for claim in self._claims.values() if claim["agent"] != owner)
        leases = {claim["prefix"]: claim["lease_id"] for claim in self._ordered() if claim["agent"] == owner}
        return {"agent": owner, "allow": own, "deny": deny, "leases": leases}

    def snapshot(self) -> dict[str, Any]:
        return {"next_lease_id": self._next_lease_id, "claims": [self._view(claim) for claim in self._ordered()]}
