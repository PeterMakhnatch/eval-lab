from __future__ import annotations

import base64
import hashlib
import json
import re
import urllib.parse
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from seatcore.chain import canonical_json

REDACTED = "[REDACTED]"
JSON_REDACTED = '"[REDACTED]"'
MIN_SECRET_CHARS = 4
TRIVIAL_SECRETS = frozenset({"true", "false", "0", "1"})
VARIANT_KINDS = ("raw", "json_escaped", "json_escaped_utf8", "url_encoded", "base64_padded", "base64_unpadded")
WRAPPED_SUFFIX = "_wrapped"
MAX_SECRETS = 256
MAX_SECRET_CHARS = 4096
MAX_TEXT_CHARS = 16_000_000
MAX_LOOP_WINDOW = 64
MAX_LOOP_SEATS = 64
MAX_TRAILERS = 256
ATTRIBUTION_TRAILER_KEYS = frozenset({
    "co-authored-by", "signed-off-by", "authored-by", "author", "committer",
    "on-behalf-of", "reviewed-by", "acked-by", "tested-by",
})
IMPERSONATED_AUTHOR = "IMPERSONATED_AUTHOR"
FORGED_AUTHOR_TRAILER = "FORGED_AUTHOR_TRAILER"
REPEAT_STAGNATION = "repeat_stagnation"
PING_PONG_LIVELOCK = "ping_pong_livelock"
REFUSAL_LIVELOCK = "refusal_livelock"

_REAL_GAP = "[\\r\\n]{0,2}"
_WRAP_GAP = "(?:[\\r\\n]|\\\\[rn]){0,2}"
_BREAK_CHARS = frozenset({"\r", "\n"})
_ESCAPED_BREAKS = frozenset({"\\r", "\\n"})
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")
_BREAK_RUN_RE = re.compile(r"[\r\n]+")
_COVERED_RUN_RE = re.compile(rb"[^\x00]+")
_JSON_TOKEN_RE = re.compile(
    r'(?P<s>"(?:[^"\\]|\\.)*")|(?P<n>-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)', re.DOTALL
)
_ANGLE_ADDR_RE = re.compile(r"<([^<>]*)>")
_PLAIN_COVER = 1
_CROSS_LINE_COVER = 2


def _is_trivial(value: str) -> bool:
    stripped = value.strip()
    return len(stripped) < MIN_SECRET_CHARS or stripped.lower() in TRIVIAL_SECRETS


def secret_variant_kinds(secret: str) -> tuple[tuple[str, str], ...]:
    assert isinstance(secret, str)
    if len(secret) > MAX_SECRET_CHARS:
        raise ValueError(f"secret longer than {MAX_SECRET_CHARS} chars")
    try:
        encoded = secret.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("secret is not encodable as UTF-8") from None
    if _is_trivial(secret):
        return ()
    padded = base64.b64encode(encoded).decode("ascii")
    candidates = (
        ("raw", secret),
        ("json_escaped", json.dumps(secret)[1:-1]),
        ("json_escaped_utf8", json.dumps(secret, ensure_ascii=False)[1:-1]),
        ("url_encoded", urllib.parse.quote(secret, safe="")),
        ("base64_padded", padded),
        ("base64_unpadded", padded.rstrip("=")),
    )
    assert tuple(kind for kind, _ in candidates) == VARIANT_KINDS
    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for kind, variant in candidates:
        if variant in seen or _is_trivial(variant):
            continue
        seen.add(variant)
        result.append((kind, variant))
    assert result and result[0] == ("raw", secret)
    return tuple(result)


def secret_variants(secret: str) -> tuple[str, ...]:
    variants = sorted(
        {variant for _, variant in secret_variant_kinds(secret)},
        key=lambda variant: (-len(variant), variant),
    )
    return tuple(variants)


def _compile_variant(variant: str) -> re.Pattern[str]:
    assert variant
    parts: list[str] = []
    break_run = 0
    for index, char in enumerate(variant):
        following = variant[index + 1 : index + 3]
        ends_break_run = following[:1] not in _BREAK_CHARS
        if char in _BREAK_CHARS:
            break_run += 1
            if ends_break_run:
                parts.append(f"[\\r\\n]{{1,{2 * break_run + 2}}}")
                break_run = 0
        elif following and ends_break_run:
            parts.append(re.escape(char) + (_REAL_GAP if following in _ESCAPED_BREAKS else _WRAP_GAP))
        else:
            parts.append(re.escape(char))
    return re.compile("(?=(" + "".join(parts) + "))")


def _compile_secret_patterns(secrets: Sequence[str]) -> tuple[re.Pattern[str], ...]:
    assert not isinstance(secrets, str)
    if len(secrets) > MAX_SECRETS:
        raise ValueError(f"more than {MAX_SECRETS} secrets")
    variants: dict[str, None] = {}
    for secret in secrets:
        for _, variant in secret_variant_kinds(secret):
            variants[variant] = None
    return tuple(_compile_variant(variant) for variant in variants)


def _has_break(value: str) -> bool:
    return "\n" in value or "\r" in value


def _pattern_runs(
    pattern: re.Pattern[str], text: str
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    plain: list[tuple[int, int]] = []
    cross: list[tuple[int, int]] = []
    for match in pattern.finditer(text):
        start, end = match.span(1)
        assert end > start
        bucket = cross if _has_break(match.group(1)) else plain
        if bucket and start <= bucket[-1][1]:
            if end > bucket[-1][1]:
                bucket[-1] = (bucket[-1][0], end)
        else:
            bucket.append((start, end))
    return plain, cross


def _coverage(text: str, patterns: Sequence[re.Pattern[str]]) -> bytearray:
    coverage = bytearray(len(text))
    cross_runs: list[tuple[int, int]] = []
    for pattern in patterns:
        plain, cross = _pattern_runs(pattern, text)
        for start, end in plain:
            coverage[start:end] = bytes((_PLAIN_COVER,)) * (end - start)
        cross_runs.extend(cross)
    for start, end in cross_runs:
        coverage[start:end] = bytes((_CROSS_LINE_COVER,)) * (end - start)
    assert len(coverage) == len(text)
    return coverage


def _is_uncovered(coverage: bytearray) -> bool:
    return not coverage.strip(b"\x00")


def _mask_breaks(text: str, coverage: bytearray) -> bytearray:
    masked = bytearray(coverage)
    for match in _BREAK_RUN_RE.finditer(text):
        start, end = match.span()
        masked[start:end] = bytes(end - start)
    return masked


def _replace_runs(text: str, masked: bytearray, start: int, end: int, out: list[str]) -> None:
    assert 0 <= start <= end <= len(text) == len(masked)
    cursor = start
    for match in _COVERED_RUN_RE.finditer(masked, start, end):
        out.append(text[cursor : match.start()])
        out.append(REDACTED)
        cursor = match.end()
    out.append(text[cursor:end])


def _redact_plain_text(text: str, patterns: Sequence[re.Pattern[str]]) -> str:
    coverage = _coverage(text, patterns)
    if _is_uncovered(coverage):
        return text
    out: list[str] = []
    _replace_runs(text, _mask_breaks(text, coverage), 0, len(text), out)
    return "".join(out)


def _is_json_row(body: str) -> bool:
    if body.lstrip(" \t")[:1] not in ("{", "["):
        return False
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return False
    return isinstance(parsed, (dict, list))


def _row_has_unsafe_match(body: str, patterns: Sequence[re.Pattern[str]]) -> bool:
    coverage = _coverage(body, patterns)
    if _is_uncovered(coverage):
        return False
    number_mask = bytearray(len(body))
    for match in _JSON_TOKEN_RE.finditer(body):
        if match.lastgroup == "n":
            start, end = match.span()
            number_mask[start:end] = b"\x01" * (end - start)
    for run in _COVERED_RUN_RE.finditer(coverage):
        if number_mask.find(0, run.start(), run.end()) >= 0:
            return True
    return False


def _scrub_row_strings(
    text: str, coverage: bytearray, start: int, end: int, patterns: Sequence[re.Pattern[str]]
) -> str:
    pieces: list[str] = []
    cursor = start
    for match in _JSON_TOKEN_RE.finditer(text, start, end):
        if match.lastgroup != "s":
            continue
        token = match.group()
        raw_hit = _COVERED_RUN_RE.search(coverage, match.start(), match.end()) is not None
        if not raw_hit and "\\" not in token:
            continue
        decoded = json.loads(token)
        assert isinstance(decoded, str)
        scrubbed = _redact_plain_text(decoded, patterns)
        if scrubbed == decoded:
            continue
        pieces.append(text[cursor : match.start()])
        pieces.append(json.dumps(scrubbed, ensure_ascii=token.isascii() or "\\u" in token))
        cursor = match.end()
    pieces.append(text[cursor:end])
    return "".join(pieces)


def _redact_row(
    text: str, coverage: bytearray, start: int, end: int, patterns: Sequence[re.Pattern[str]]
) -> str:
    if coverage.find(_CROSS_LINE_COVER, start, end) >= 0:
        return JSON_REDACTED
    scrubbed = _scrub_row_strings(text, coverage, start, end, patterns)
    if _row_has_unsafe_match(scrubbed, patterns):
        return JSON_REDACTED
    assert _is_json_row(scrubbed)
    return scrubbed


def _line_spans(text: str) -> Iterator[tuple[int, int, str]]:
    cursor = 0
    for match in _LINE_BREAK_RE.finditer(text):
        yield cursor, match.start(), match.group()
        cursor = match.end()
    yield cursor, len(text), ""


def _redact_json_lines(
    text: str, coverage: bytearray, masked: bytearray, patterns: Sequence[re.Pattern[str]]
) -> str:
    out: list[str] = []
    for start, end, terminator in _line_spans(text):
        body = text[start:end]
        if _COVERED_RUN_RE.search(masked, start, end) is None and "\\" not in body:
            out.append(body)
        elif _is_json_row(body):
            out.append(_redact_row(text, coverage, start, end, patterns))
        else:
            _replace_runs(text, masked, start, end, out)
        out.append(terminator)
    return "".join(out)


def redact_secret_variants(text: str, secrets: Sequence[str], *, json_lines: bool = False) -> str:
    assert isinstance(text, str)
    assert isinstance(json_lines, bool)
    patterns = _compile_secret_patterns(secrets)
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError(f"text longer than {MAX_TEXT_CHARS} chars")
    if not patterns:
        return text
    coverage = _coverage(text, patterns)
    if _is_uncovered(coverage) and not (json_lines and "\\" in text):
        return text
    masked = _mask_breaks(text, coverage)
    if json_lines:
        result = _redact_json_lines(text, coverage, masked, patterns)
    else:
        out: list[str] = []
        _replace_runs(text, masked, 0, len(text), out)
        result = "".join(out)
    assert isinstance(result, str)
    assert result.count("\n") == text.count("\n")
    assert result.count("\r") == text.count("\r")
    return result


def _has_wrapped_match(pattern: re.Pattern[str], content: str, variant: str) -> bool:
    return any(match.group(1) != variant for match in pattern.finditer(content))


def _canary_plans(
    canaries: Mapping[str, str],
) -> list[tuple[str, tuple[tuple[str, str, re.Pattern[str]], ...]]]:
    assert isinstance(canaries, Mapping)
    if len(canaries) > MAX_SECRETS:
        raise ValueError(f"more than {MAX_SECRETS} canaries")
    plans: list[tuple[str, tuple[tuple[str, str, re.Pattern[str]], ...]]] = []
    for name in sorted(canaries):
        assert isinstance(name, str)
        value = canaries[name]
        assert isinstance(value, str)
        kinds = secret_variant_kinds(value)
        if not kinds:
            raise ValueError(f"canary {name!r} is trivial and cannot be scanned")
        compiled = tuple((kind, variant, _compile_variant(variant)) for kind, variant in kinds)
        plans.append((name, compiled))
    return plans


def scan_secret_canaries(
    records: Mapping[str, str], canaries: Mapping[str, str]
) -> tuple[dict[str, str], ...]:
    assert isinstance(records, Mapping)
    plans = _canary_plans(canaries)
    found: set[tuple[str, str, str]] = set()
    for path, content in records.items():
        assert isinstance(path, str) and isinstance(content, str)
        if len(content) > MAX_TEXT_CHARS:
            raise ValueError(f"artifact {path!r} longer than {MAX_TEXT_CHARS} chars")
        for name, entries in plans:
            for kind, variant, pattern in entries:
                if variant in content:
                    found.add((path, name, kind))
                if _has_wrapped_match(pattern, content, variant):
                    found.add((path, name, kind + WRAPPED_SUFFIX))
    findings = tuple(
        {"artifact": path, "canary": name, "variant_kind": kind}
        for path, name, kind in sorted(found)
    )
    assert all(len(finding) == 3 for finding in findings)
    return findings


@dataclass(frozen=True)
class LoopVerdict:
    tripped: bool
    reason: str | None
    seat: str
    action_kind: str
    action_sha256: str
    world_state_hash: str
    state_changed: bool
    repeat_count: int
    alternating_turns: int
    refusal_count: int
    window_size: int

    def as_event(self) -> dict[str, Any]:
        event: dict[str, Any] = {"kind": "loop_verdict", **asdict(self)}
        assert len(event) == 12
        return event


def _alternating_suffix(seats: Sequence[str]) -> int:
    count = len(seats)
    assert count >= 1
    if count == 1 or seats[-1] == seats[-2]:
        return 1
    start = count - 2
    for _ in range(count):
        if start == 0:
            break
        candidate = start - 1
        if seats[candidate] == seats[start]:
            break
        if seats[candidate] != seats[start + 1]:
            break
        start = candidate
    length = count - start
    assert 2 <= length <= count
    return length


class LoopBreaker:
    def __init__(
        self, *, max_window: int = 32, max_repeat: int = 3, max_alternating: int = 6, max_refusals: int = 3
    ) -> None:
        assert 2 <= max_window <= MAX_LOOP_WINDOW
        assert 2 <= max_repeat <= max_window
        assert 3 <= max_alternating <= max_window
        assert 1 <= max_refusals <= MAX_LOOP_WINDOW
        self._max_window = max_window
        self._max_repeat = max_repeat
        self._max_alternating = max_alternating
        self._max_refusals = max_refusals
        self._window: deque[tuple[str, str, str, str]] = deque(maxlen=max_window)
        self._recent_hashes: deque[str] = deque(maxlen=max_window)
        self._refusals: dict[str, int] = {}

    @property
    def window(self) -> tuple[tuple[str, str, str, str], ...]:
        return tuple(self._window)

    def reset(self) -> None:
        self._window.clear()
        self._recent_hashes.clear()
        self._refusals.clear()

    def _reason(self, repeat_count: int, alternating_turns: int, refusal_count: int) -> str | None:
        if refusal_count >= self._max_refusals:
            return REFUSAL_LIVELOCK
        if alternating_turns >= self._max_alternating:
            return PING_PONG_LIVELOCK
        if repeat_count >= self._max_repeat:
            return REPEAT_STAGNATION
        return None

    def observe(
        self, seat: str, action_kind: str, payload: Any, world_state_hash: str, *, refused: bool = False
    ) -> LoopVerdict:
        assert isinstance(seat, str) and seat
        assert isinstance(action_kind, str) and action_kind
        assert isinstance(world_state_hash, str) and world_state_hash
        assert isinstance(refused, bool)
        action_sha256 = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
        if seat not in self._refusals and len(self._refusals) >= MAX_LOOP_SEATS:
            raise ValueError(f"more than {MAX_LOOP_SEATS} distinct seats")
        state_changed = world_state_hash not in self._recent_hashes
        if state_changed:
            self._window.clear()
            self._recent_hashes.append(world_state_hash)
        self._window.append((seat, action_kind, action_sha256, world_state_hash))
        self._refusals[seat] = self._refusals.get(seat, 0) + 1 if refused else 0
        entries = tuple(self._window)
        repeat_count = sum(1 for entry in entries if entry[:3] == (seat, action_kind, action_sha256))
        alternating_turns = _alternating_suffix(tuple(entry[0] for entry in entries))
        refusal_count = self._refusals[seat]
        reason = self._reason(repeat_count, alternating_turns, refusal_count)
        assert 1 <= repeat_count <= len(entries) <= self._max_window
        assert len(self._refusals) <= MAX_LOOP_SEATS
        return LoopVerdict(
            tripped=reason is not None,
            reason=reason,
            seat=seat,
            action_kind=action_kind,
            action_sha256=action_sha256,
            world_state_hash=world_state_hash,
            state_changed=state_changed,
            repeat_count=repeat_count,
            alternating_turns=alternating_turns,
            refusal_count=refusal_count,
            window_size=len(entries),
        )


def _normalize_address(value: str) -> str:
    assert isinstance(value, str)
    stripped = value.strip()
    match = _ANGLE_ADDR_RE.search(stripped)
    if match is not None:
        return match.group(1).strip().casefold()
    return stripped.casefold()


def _trailer_identities(value: str) -> set[str]:
    assert isinstance(value, str)
    stripped = value.strip()
    addresses = _ANGLE_ADDR_RE.findall(stripped)
    identities = {address.strip().casefold() for address in addresses}
    if not addresses:
        identities.add(stripped.casefold())
    if "<" in stripped:
        identities.add(stripped.split("<", 1)[0].strip().casefold())
    words = (word.strip("<>()[],;:\"'") for word in stripped.split() if "@" in word)
    identities.update(word.casefold() for word in words)
    identities.discard("")
    return identities


def _seat_claims(
    push_token_seat: str, seat_emails: Mapping[str, str]
) -> tuple[dict[str, str], dict[str, set[str]]]:
    assert isinstance(push_token_seat, str) and isinstance(seat_emails, Mapping)
    if len(seat_emails) > MAX_LOOP_SEATS:
        raise ValueError(f"more than {MAX_LOOP_SEATS} seats")
    if push_token_seat not in seat_emails:
        raise ValueError(f"push token seat {push_token_seat!r} has no registered email")
    email_owner: dict[str, str] = {}
    for seat_id, email in seat_emails.items():
        assert isinstance(seat_id, str) and isinstance(email, str)
        normalized = _normalize_address(email)
        if not normalized:
            raise ValueError(f"seat {seat_id!r} has an empty email")
        if normalized in email_owner:
            raise ValueError(f"seats {email_owner[normalized]!r} and {seat_id!r} share an email")
        email_owner[normalized] = seat_id
    trailer_claims: dict[str, set[str]] = {}
    for seat_id, email in seat_emails.items():
        if seat_id == push_token_seat:
            continue
        for identity in (_normalize_address(email), seat_id.strip().casefold()):
            if identity:
                trailer_claims.setdefault(identity, set()).add(seat_id)
    return email_owner, trailer_claims


def verify_commit_attribution(
    push_token_seat: str,
    seat_emails: Mapping[str, str],
    author_email: str,
    committer_email: str,
    trailers: Sequence[tuple[str, str]],
) -> tuple[dict[str, str], ...]:
    assert isinstance(author_email, str) and isinstance(committer_email, str)
    assert not isinstance(trailers, str)
    email_owner, trailer_claims = _seat_claims(push_token_seat, seat_emails)
    if len(trailers) > MAX_TRAILERS:
        raise ValueError(f"more than {MAX_TRAILERS} trailers")
    found: set[tuple[str, str, str, str]] = set()
    for field, address in (("author_email", author_email), ("committer_email", committer_email)):
        normalized = _normalize_address(address)
        owner = email_owner.get(normalized)
        if owner is not None and owner != push_token_seat:
            found.add((IMPERSONATED_AUTHOR, field, owner, normalized))
    for trailer in trailers:
        assert len(trailer) == 2
        key, value = trailer
        assert isinstance(key, str) and isinstance(value, str)
        lowered = key.strip().lower()
        if lowered not in ATTRIBUTION_TRAILER_KEYS:
            continue
        for identity in _trailer_identities(value):
            for seat_id in trailer_claims.get(identity, ()):
                found.add((FORGED_AUTHOR_TRAILER, "trailer:" + lowered, seat_id, identity))
    violations = tuple(
        {
            "code": code,
            "field": field,
            "claimed_seat": claimed_seat,
            "claimed_identity": claimed_identity,
            "push_token_seat": push_token_seat,
        }
        for code, field, claimed_seat, claimed_identity in sorted(found)
    )
    assert all(violation["claimed_seat"] != push_token_seat for violation in violations)
    return violations
