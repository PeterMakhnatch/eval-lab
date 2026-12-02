from __future__ import annotations

import hashlib
import hmac
import json
import math
from collections.abc import Mapping
from typing import Any

GENESIS_HASH = "0" * 64
HEX_CHARS = frozenset("0123456789abcdef")
UNHASHED_KEYS = frozenset({"entry_hash", "hmac"})
MAX_JSON_DEPTH = 64
MAX_JSON_NODES = 100_000


def strict_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def is_sha256_hex(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in HEX_CHARS for ch in value)


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r}")


def validate_json_tree(
    root: Any,
    max_depth: int = MAX_JSON_DEPTH,
    max_nodes: int = MAX_JSON_NODES,
) -> None:
    assert max_depth >= 1 and max_nodes >= 1
    stack: list[tuple[Any, int]] = [(root, 0)]
    visited = 0
    while stack:
        visited += 1
        if visited > max_nodes:
            raise ValueError(f"JSON exceeds {max_nodes} nodes")
        node, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"JSON exceeds max depth {max_depth}")
        if isinstance(node, float):
            if not math.isfinite(node):
                raise ValueError("non-finite float in JSON")
        elif isinstance(node, Mapping):
            if len(node) + visited > max_nodes + 1:
                raise ValueError(f"JSON exceeds {max_nodes} nodes")
            for key, val in node.items():
                if not isinstance(key, str):
                    raise ValueError("non-string JSON key")
                stack.append((val, depth + 1))
        elif isinstance(node, (list, tuple)):
            if len(node) + visited > max_nodes + 1:
                raise ValueError(f"JSON exceeds {max_nodes} nodes")
            for item in node:
                stack.append((item, depth + 1))


def parse_strict_json(
    text: str,
    max_depth: int = MAX_JSON_DEPTH,
    max_nodes: int = MAX_JSON_NODES,
) -> Any:
    assert isinstance(text, str)
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
    except RecursionError as exc:
        raise ValueError("JSON nesting exceeded parser limit") from exc
    validate_json_tree(parsed, max_depth=max_depth, max_nodes=max_nodes)
    return parsed


def canonical_json(
    value: Any,
    *,
    ensure_ascii: bool = False,
    max_nodes: int = MAX_JSON_NODES,
) -> str:
    validate_json_tree(value, max_nodes=max_nodes)
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=ensure_ascii,
        allow_nan=False,
    )


def compute_entry_hash(event: Mapping[str, Any], *, ensure_ascii: bool = False) -> str:
    body = {key: val for key, val in event.items() if key not in UNHASHED_KEYS}
    try:
        encoded = canonical_json(body, ensure_ascii=ensure_ascii).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"UTF-8 encode failed: {exc}") from exc
    digest = hashlib.sha256(encoded).hexdigest()
    assert len(digest) == 64
    return digest


def compute_entry_hmac(digest: str, key: str) -> str:
    assert is_sha256_hex(digest) and bool(key)
    mac = hmac.new(key.encode("utf-8"), digest.encode("ascii"), "sha256").hexdigest()
    assert len(mac) == 64
    return mac


def match_entry_hash(row: Mapping[str, Any], eh: str) -> tuple[str | None, str | None]:
    assert isinstance(eh, str)
    primary_err: str | None = None
    try:
        computed = compute_entry_hash(row, ensure_ascii=False)
        if hmac.compare_digest(eh, computed):
            return computed, None
    except ValueError as exc:
        primary_err = str(exc)
    try:
        fallback = compute_entry_hash(row, ensure_ascii=True)
    except ValueError as exc:
        return None, primary_err or str(exc)
    if hmac.compare_digest(eh, fallback):
        return fallback, None
    if primary_err is not None:
        return None, primary_err
    return None, "entry_hash mismatch"


def verify_event_row_chain(
    row: Mapping[str, Any],
    expected_seq: int,
    prev_hash: str,
    chain_mode: bool | None,
    has_hmac: bool,
    require_seq: bool,
    hmac_key: str | None = None,
) -> tuple[bool | None, str, bool, str | None]:
    assert expected_seq >= 1
    seq_val = strict_int(row.get("seq"))
    if require_seq and seq_val != expected_seq:
        return chain_mode, prev_hash, has_hmac, f"line {expected_seq}: expected int seq={expected_seq}, got {row.get('seq')!r}"
    row_hashed = "entry_hash" in row or "prev_hash" in row or "hmac" in row
    if chain_mode is None:
        chain_mode = False if (not row_hashed and expected_seq > 1) else row_hashed
    elif chain_mode != row_hashed:
        return chain_mode, prev_hash, has_hmac, f"line {expected_seq}: mixed hashed and unhashed rows"
    if not chain_mode:
        if hmac_key is not None:
            return False, prev_hash, has_hmac, f"line {expected_seq}: missing hash chain for hmac verification"
        return False, prev_hash, has_hmac, None
    row_hmac = "hmac" in row
    if expected_seq > 1 and row_hmac != has_hmac:
        return True, prev_hash, has_hmac or row_hmac, f"line {expected_seq}: mixed hmac and non-hmac rows"
    has_hmac = has_hmac or row_hmac
    ph, eh = row.get("prev_hash"), row.get("entry_hash")
    if not is_sha256_hex(ph) or not is_sha256_hex(eh):
        return True, prev_hash, has_hmac, f"line {expected_seq}: missing or malformed prev_hash/entry_hash"
    assert isinstance(ph, str) and isinstance(eh, str)
    if not hmac.compare_digest(ph, prev_hash):
        return True, prev_hash, has_hmac, f"line {expected_seq}: prev_hash mismatch"
    matched, herr = match_entry_hash(row, eh)
    if matched is None:
        msg = herr if herr == "entry_hash mismatch" else f"canonical hash failure: {herr}"
        return True, prev_hash, has_hmac, f"line {expected_seq}: {msg}"
    if has_hmac or hmac_key is not None:
        mac = row.get("hmac")
        if not is_sha256_hex(mac):
            return True, prev_hash, has_hmac, f"line {expected_seq}: missing or malformed hmac"
        if hmac_key is not None:
            if not hmac_key:
                return True, prev_hash, has_hmac, f"line {expected_seq}: empty hmac key"
            assert isinstance(mac, str)
            if not hmac.compare_digest(mac, compute_entry_hmac(matched, hmac_key)):
                return True, prev_hash, has_hmac, f"line {expected_seq}: hmac verification failed"
    return True, eh, has_hmac, None
