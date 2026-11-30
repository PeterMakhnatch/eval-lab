from __future__ import annotations

import urllib.error
import urllib.request
from collections.abc import Mapping
from http.client import HTTPException, HTTPSConnection
from typing import Any

from seatcore.chain import parse_strict_json

MAX_HTTP_BYTES = 262_144
OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
OPENROUTER_CREDITS_URL = "https://openrouter.ai/api/v1/credits"


def is_valid_api_token(token: str) -> bool:
    if not isinstance(token, str) or not (1 <= len(token) <= 4096):
        return False
    return all(0x21 <= ord(ch) <= 0x7E and ch not in ('"', "'") for ch in token)


def fetch_openrouter_bytes(
    url: str,
    api_key: str,
    *,
    timeout: float = 15.0,
    max_bytes: int = MAX_HTTP_BYTES,
) -> tuple[bytes | None, str | None]:
    assert url.startswith("https://openrouter.ai/")
    assert 0.1 <= timeout <= 120.0 and 1 <= max_bytes <= 16 * 1024 * 1024
    ep = url.rsplit("/", 1)[-1]
    if not is_valid_api_token(api_key):
        return None, f"OPENROUTER_API_KEY has invalid token format before querying {ep}"
    try:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code} from {ep}"
    except (urllib.error.URLError, HTTPException, TimeoutError, OSError, ValueError, UnicodeError) as exc:
        return None, f"{type(exc).__name__} querying {ep}"
    if len(raw) > max_bytes:
        return None, f"{ep} response exceeds {max_bytes} bytes"
    assert len(raw) <= max_bytes
    return raw, None


def fetch_openrouter_json(
    url: str,
    api_key: str,
    *,
    timeout: float = 15.0,
    max_bytes: int = MAX_HTTP_BYTES,
) -> tuple[Mapping[str, Any] | None, str | None]:
    raw, err = fetch_openrouter_bytes(url, api_key, timeout=timeout, max_bytes=max_bytes)
    if err is not None or raw is None:
        return None, err
    ep = url.rsplit("/", 1)[-1]
    try:
        parsed = parse_strict_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"invalid JSON from {ep}: {type(exc).__name__}"
    return (parsed, None) if isinstance(parsed, Mapping) else (None, "root is not a JSON object")


def fetch_https_bytes(
    host: str,
    path: str,
    api_key: str,
    *,
    timeout: float = 15.0,
    max_bytes: int = MAX_HTTP_BYTES,
    connection_cls: Any = HTTPSConnection,
) -> bytes | None:
    assert host == "openrouter.ai" and path.startswith("/api/v1/")
    assert 0.1 <= timeout <= 120.0 and 1 <= max_bytes <= 16 * 1024 * 1024
    connection = connection_cls(host, timeout=timeout)
    try:
        connection.request("GET", path, headers={"Authorization": f"Bearer {api_key}"})
        with connection.getresponse() as response:
            return response.read(max_bytes) if response.status == 200 else None
    except (OSError, HTTPException, ValueError):
        return None
    finally:
        connection.close()
