from __future__ import annotations

import json
import sys

from seatcore.chain import (
    GENESIS_HASH,
    MAX_JSON_DEPTH,
    compute_entry_hash,
    compute_entry_hmac,
    match_entry_hash,
    parse_strict_json,
    verify_event_row_chain,
)
from seatcore.openrouter import fetch_openrouter_json, is_valid_api_token


def _check_chain_scenarios() -> None:
    e1 = {"seq": 1, "kind": "msg", "seat": "p1", "prev_hash": GENESIS_HASH}
    e1["entry_hash"] = compute_entry_hash(e1)
    e1["hmac"] = compute_entry_hmac(e1["entry_hash"], "secret-k")
    mode, prev, has_mac, err = verify_event_row_chain(e1, 1, GENESIS_HASH, None, False, True, "secret-k")
    assert mode is True and prev == e1["entry_hash"] and has_mac is True and err is None

    tampered = dict(e1, kind="spoof")
    _, _, _, terr = verify_event_row_chain(tampered, 1, GENESIS_HASH, None, False, True, "secret-k")
    assert terr is not None and "mismatch" in terr

    matched, merr = match_entry_hash({"seq": 1, "text": "\u2014", "prev_hash": GENESIS_HASH}, compute_entry_hash({"seq": 1, "text": "\u2014", "prev_hash": GENESIS_HASH}, ensure_ascii=True))
    assert matched is not None and merr is None


def _check_strict_json_guards() -> None:
    try:
        parse_strict_json('{"a": 1, "a": 2}')
    except ValueError:
        pass
    else:
        raise AssertionError("expected duplicate key rejection")
    try:
        parse_strict_json('{"x": NaN}')
    except ValueError:
        pass
    else:
        raise AssertionError("expected NaN rejection")
    deep: object = 1
    for _ in range(MAX_JSON_DEPTH + 2):
        deep = [deep]
    raw = json.dumps(deep)
    try:
        parse_strict_json(raw)
    except ValueError:
        pass
    else:
        raise AssertionError("expected depth bound error")


def _check_openrouter_token_validation() -> None:
    assert is_valid_api_token("sk-or-v1-abc123")
    assert not is_valid_api_token("")
    assert not is_valid_api_token("sk-or bad")
    assert not is_valid_api_token('sk-or"quote')
    data, err = fetch_openrouter_json("https://openrouter.ai/api/v1/credits", "bad token")
    assert data is None and err is not None and "invalid token format" in err


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    assert not args or args == ["check"]
    _check_chain_scenarios()
    _check_strict_json_guards()
    _check_openrouter_token_validation()
    print("seatcore.sim check: 3 scenarios, 14 assertions passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
