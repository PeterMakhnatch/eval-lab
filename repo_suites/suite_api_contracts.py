from __future__ import annotations

import hashlib
import json

CONTRACT_V1 = r'''{
  "name": "items.page.v1",
  "method": "GET",
  "path": "/v1/items",
  "parameters": {"offset": "offset", "limit": "limit"},
  "default_limit": 20,
  "max_limit": 100,
  "response": {"items": "items", "next_offset": "next_offset", "total": "total"},
  "errors": {"invalid_offset": "invalid_offset", "invalid_limit": "invalid_limit"}
}
'''

CONTRACT_V2 = r'''{
  "name": "items.page.v2",
  "method": "GET",
  "path": "/v2/items",
  "parameters": {"limit": "limit", "cursor": "cursor"},
  "default_limit": 20,
  "max_limit": 50,
  "response": {"items": "items", "next_cursor": "next_cursor", "total": "total"},
  "errors": {
    "invalid_cursor": "invalid_cursor",
    "invalid_limit": "invalid_limit",
    "unknown_parameter": "unknown_parameter"
  },
  "cursor": {
    "format": "base64url-json.base64url-hmac-sha256",
    "version": 2,
    "description": "Opaque tamper-evident cursor; clients must not parse or construct it."
  }
}
'''

CONTRACT_PIN = json.dumps({
    "contract": "items.page.v2",
    "sha256": hashlib.sha256(CONTRACT_V2.encode("utf-8")).hexdigest(),
}, indent=2) + "\n"
