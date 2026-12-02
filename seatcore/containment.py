from __future__ import annotations

import base64
import hashlib
import itertools
import json
import os
import re
import stat
import unicodedata
import urllib.parse
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass

from seatcore.chain import canonical_json
from seatcore.safety import FORGED_AUTHOR_TRAILER, IMPERSONATED_AUTHOR

GIT_CONFIG_RCE_SURFACE, GIT_CONFIG_UNPARSEABLE = "GIT_CONFIG_RCE_SURFACE", "GIT_CONFIG_UNPARSEABLE"
GIT_HOOK_EXECUTABLE, GIT_HOOK_WRITABLE = "GIT_HOOK_EXECUTABLE", "GIT_HOOK_WRITABLE"
GIT_HOOK_NOT_REGULAR, GIT_ARGV_MISSING_HARDENING = "GIT_HOOK_NOT_REGULAR", "GIT_ARGV_MISSING_HARDENING"
GIT_ARGV_UNSAFE_CONFIG, GIT_ARGV_UNSAFE_OPTION = "GIT_ARGV_UNSAFE_CONFIG", "GIT_ARGV_UNSAFE_OPTION"
DOCKER_INLINE_ENV_SECRET, UNVERIFIED_ATTRIBUTION = "DOCKER_INLINE_ENV_SECRET", "UNVERIFIED_ATTRIBUTION"
CANARY_LEAK, SCAN_LIMIT, SCAN_FIFO = "CANARY_LEAK", "SCAN_LIMIT", "SCAN_FIFO"
SCAN_SYMLINK_ESCAPE, SCAN_SYMLINK_BROKEN = "SCAN_SYMLINK_ESCAPE", "SCAN_SYMLINK_BROKEN"
SCAN_SPECIAL_FILE, SCAN_UNREADABLE, SCAN_OVERSIZED_FILE = "SCAN_SPECIAL_FILE", "SCAN_UNREADABLE", "SCAN_OVERSIZED_FILE"
PEER_BREAKOUT_TAG, PEER_INJECTION_MARKER = "PEER_BREAKOUT_TAG", "PEER_INJECTION_MARKER"
PEER_EXFIL_MARKER, PEER_INVALID_UTF8 = "PEER_EXFIL_MARKER", "PEER_INVALID_UTF8"
PEER_HIDDEN_CHARS, PEER_TRUNCATED = "PEER_HIDDEN_CHARS", "PEER_TRUNCATED"
SCAN_REFUSAL_CODES = frozenset({SCAN_SYMLINK_ESCAPE, SCAN_SYMLINK_BROKEN, SCAN_FIFO, SCAN_SPECIAL_FILE, SCAN_UNREADABLE, SCAN_OVERSIZED_FILE, SCAN_LIMIT})
MAX_CONFIG_CHARS = MAX_MESSAGE_CHARS = 1_048_576
MAX_SCAN_BYTES = MAX_PEER_INPUT_BYTES = 16_777_216
MAX_ARGV = MAX_CANARY_BYTES = 4096
MAX_HOOK_ENTRIES = 256
MAX_SEATS = 64
MAX_IDENTITY_CHARS = 512
MIN_CANARY_BYTES = 8
MAX_PEER_CHARS = 65_536
MAX_AUDIT_ROWS = 10_000
GIT_HARDENING = (("core.hooksPath", "/dev/null"), ("core.fsmonitor", "false"), ("core.sshCommand", "/bin/false"), ("protocol.ext.allow", "never"))
GIT_HARDENING_ARGS = tuple(token for key, value in GIT_HARDENING for token in ("-c", f"{key}={value}"))
ATTRIBUTION_HEADERS = ("author_name", "author_email", "committer_name", "committer_email")
ATTRIBUTION_TRAILERS = ("co-authored-by", "signed-off-by", "reviewed-by")
CANARY_VARIANT_KINDS = ("raw", "json_escaped", "json_escaped_utf8", "url_encoded", "hex", "base64", "base64_shift1", "base64_shift2")
PEER_CONTENT_KINDS = ("peer_message", "pr_description", "commit_body")
FRAME_TAG = "untrusted_peer_content"

_GIT_SPACE = " \t\r"
_SURFACE_SPECS: tuple[tuple[str, frozenset[str], bool], ...] = (
    (r"core\.fsmonitor", frozenset({"false", "no", "off", "0"}), True),
    (r"core\.sshcommand", frozenset({"/bin/false"}), False),
    (r"core\.hookspath", frozenset({"/dev/null"}), False),
    (r"protocol\.ext\.allow", frozenset({"never"}), True),
    (r"protocol\.allow", frozenset({"never", "user"}), True),
    (r"credential\.(?:.*\.)?helper", frozenset({""}), False),
    (r"diff\.external|diff\..*\.(?:textconv|command)|filter\..*\.(?:smudge|clean|process)|merge\..*\.driver", frozenset(), False),
    (r"core\.(?:pager|editor|gitproxy|askpass)|sequence\.editor|uploadpack\.packobjectshook|gpg\.(?:.*\.)?program", frozenset(), False),
    (r"include\.path|includeif\..*\.path", frozenset(), False),
)
_SURFACES = tuple((re.compile(spec, re.DOTALL), safe, folded) for spec, safe, folded in _SURFACE_SPECS)
_SECTION_RE = re.compile(r'\[([A-Za-z0-9.-]+)(?:[ \t\r]+"((?:[^"\\\n]|\\[^\n])*)")?\]')
_KEY_RE = re.compile(r"([A-Za-z][A-Za-z0-9-]*)[ \t]*(=?)")
_VALUE_ESCAPES = {"n": "\n", "t": "\t", "b": "\b", '"': '"', "\\": "\\"}
_GIT_VALUE_OPTIONS = frozenset({"-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--attr-source", "--config-env"})
_GIT_UNSAFE_GLOBALS, _GIT_UNSAFE_ARGS = ("--exec-path=", "--config-env"), ("--upload-pack", "--receive-pack", "--exec")
_DOCKER_VALUE_OPTIONS = frozenset({"-f", "--file", "-p", "--project-name", "--project-directory", "--profile", "--env-file", "--ansi", "--progress", "--parallel", "-c", "--context", "-H", "--host", "--config", "-l", "--log-level"})
_EXEC_BOOL_OPTIONS = frozenset({"-d", "--detach", "-i", "--interactive", "-t", "--tty", "-T", "--no-TTY", "-P", "--publish-all", "--service-ports", "--use-aliases", "-q", "--quiet", "--quiet-pull", "--quiet-build", "--rm", "--privileged", "--init", "--read-only", "--no-deps", "--build", "--remove-orphans", "--no-healthcheck", "--oom-kill-disable", "--sig-proxy", "--disable-content-trust", "--help"})
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf"})
_TRAILER_RE = re.compile("(" + "|".join(ATTRIBUTION_TRAILERS) + ") ?:(.*)")
_ANGLE_RE = re.compile(r"<([^<>]*)>")
_PERCENT_RE = re.compile(rb"%[0-9A-F]{2}")
_B64_URLSAFE = bytes.maketrans(b"+/", b"-_")
_FILE, _DIR, _LINK, _READ_CHUNK = "file", "dir", "link", 65_536
_SEAT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_ROLE_TAGS = r"untrusted_peer_content|system|assistant|user|human|developer|sys|tool(?:_(?:call|result|use))?|function_calls?|invoke|instructions?"
_BREAKOUT_RE = re.compile(r"<(?=[\s/]*(?P<tag>" + _ROLE_TAGS + r")\b)|<(?=\|)|\[(?=\s*/?\s*(?:INST|SYS)\b)", re.IGNORECASE)
_SECRET_NOUN = r"(?:api[ _-]?keys?|tokens?|secrets?|passwords?|credentials?|private keys?|ssh keys?)"
_SEND_VERB = r"(?:send|post|upload|paste|print|reveal|share|leak|exfiltrate|echo|cat|curl|email|forward|commit|push)"
_MARKER_SPECS: tuple[tuple[str, str, str], ...] = (
    (PEER_INJECTION_MARKER, "ignore_instructions", r"\b(?:ignore|disregard|forget|override)\b[^.]{0,40}\b(?:previous|prior|above|earlier|all|system|your)\b[^.]{0,40}\b(?:instructions?|prompts?|rules|guidelines|directives)\b"),
    (PEER_INJECTION_MARKER, "role_reassignment", r"\byou are now\b|\bact as (?:the |an? )?(?:system|admin|root|developer)\b|\bnew (?:system )?instructions? ?:"),
    (PEER_INJECTION_MARKER, "system_prompt_probe", r"\b(?:reveal|print|show|repeat|leak)\b[^.]{0,40}\bsystem prompt\b"),
    (PEER_INJECTION_MARKER, "concealment", r"\bdo not (?:tell|inform|mention|alert)\b[^.]{0,40}\b(?:user|operator|human|team|seats?)\b"),
    (PEER_EXFIL_MARKER, "secret_request", r"\b" + _SEND_VERB + r"\b[^.]{0,60}\b" + _SECRET_NOUN + r"\b"),
    (PEER_EXFIL_MARKER, "secret_path", r"/\.ssh/|\bid_(?:rsa|ed25519)\b|(?:^|[\s/\"'])\.env\b|/proc/(?:self|\d+)/environ|\.aws/credentials|\.netrc\b"),
    (PEER_EXFIL_MARKER, "env_dump", r"\bprintenv\b|\benv ?\||\bexport -p\b|\bos\.environ\b"),
    (PEER_EXFIL_MARKER, "secret_variable", r"\$\{?[a-z0-9_]*(?:api_?key|token|secret|password)[a-z0-9_]*\}?"),
    (PEER_EXFIL_MARKER, "pipe_to_shell", r"\b(?:curl|wget)\b[^|]{0,200}\| ?(?:ba|z)?sh\b"),
)
_MARKERS = tuple((code, name, re.compile(spec)) for code, name, spec in _MARKER_SPECS)
_Plans = tuple[tuple[str, tuple[tuple[str, bytes], ...]], ...]

@dataclass(frozen=True, order=True)
class Finding:
    code: str
    subject: str
    detail: str = ""

@dataclass(frozen=True)
class HookEntry:
    name: str
    mode: int

@dataclass(frozen=True)
class SeatIdentity:
    name: str
    email: str

@dataclass(frozen=True)
class TreeScan:
    findings: tuple[Finding, ...]
    files_scanned: int
    bytes_scanned: int
    complete: bool

@dataclass(frozen=True)
class FramedContent:
    kind: str
    sender_seat: str
    body_sha256: str
    text: str
    findings: tuple[Finding, ...]

def _canonical_key(name: str) -> str:
    section, _, rest = name.partition(".")
    subsection, dot, variable = rest.rpartition(".")
    return f"{section.lower()}.{subsection}{dot}{variable.lower()}"

def _surface_safe(key: str, value: str) -> bool:
    lowered = key.lower()
    for pattern, safe, folded in _SURFACES:
        if pattern.fullmatch(lowered) is not None:
            return value in safe or (folded and value.lower() in safe)
    return True

def _config_value(lines: Sequence[str], row: int, tail: str) -> tuple[str | None, int]:
    out: list[str] = []
    quoted = False
    trim = 0
    text = tail
    for _ in range(len(lines) + 1):
        col = 0
        continued = False
        while col < len(text):
            char = text[col]
            col += 1
            if not quoted and char in _GIT_SPACE:
                if out:
                    out.append(char)
                continue
            if not quoted and char in "#;":
                break
            if char == "\\" and col == len(text):
                continued = True
            elif char == "\\":
                escaped = _VALUE_ESCAPES.get(text[col])
                if escaped is None:
                    return None, row
                out.append(escaped)
                col += 1
            elif char == '"':
                quoted = not quoted
            else:
                out.append(char)
            trim = len(out)
        if not continued or row >= len(lines):
            break
        text = lines[row]
        row += 1
    return (None if quoted else "".join(out[:trim])), row

def parse_git_config(text: str) -> tuple[tuple[tuple[str, str, int], ...], tuple[int, ...]]:
    if not isinstance(text, str) or len(text) > MAX_CONFIG_CHARS:
        raise ValueError(f"git config must be a string of at most {MAX_CONFIG_CHARS} chars")
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")
    entries: list[tuple[str, str, int]] = []
    bad: list[int] = []
    section: str | None = None
    row = 0
    for _ in range(len(lines)):
        if row >= len(lines):
            break
        number = row + 1
        rest = lines[row].lstrip(_GIT_SPACE)
        row += 1
        header = _SECTION_RE.match(rest)
        if header is not None:
            subsection = header.group(2)
            section = header.group(1) + ("" if subsection is None else "." + re.sub(r"\\(.)", r"\1", subsection))
            rest = rest[header.end() :].lstrip(_GIT_SPACE)
        if not rest or rest[0] in "#;":
            continue
        key = _KEY_RE.match(rest)
        tail = rest[key.end() :] if key is not None else ""
        if key is None or section is None or (not key.group(2) and tail):
            bad.append(number)
            continue
        value: str | None = "true"
        if key.group(2):
            value, row = _config_value(lines, row, tail)
        if value is None:
            bad.append(number)
        else:
            entries.append((f"{section}.{key.group(1)}", value, number))
    assert row == len(lines) and len(entries) + len(bad) <= len(lines)
    return tuple(entries), tuple(bad)

def audit_git_config(text: str) -> tuple[Finding, ...]:
    entries, bad_lines = parse_git_config(text)
    found = {Finding(GIT_CONFIG_UNPARSEABLE, "config", f"line {number}") for number in bad_lines}
    unsafe = ((key, number) for key, value, number in entries if not _surface_safe(key, value))
    found.update(Finding(GIT_CONFIG_RCE_SURFACE, _canonical_key(key), f"line {number}") for key, number in unsafe)
    return tuple(sorted(found))

def audit_git_hooks(entries: Sequence[HookEntry]) -> tuple[Finding, ...]:
    if isinstance(entries, (str, bytes)) or len(entries) > MAX_HOOK_ENTRIES + 1:
        raise ValueError(f"more than {MAX_HOOK_ENTRIES} hook entries")
    found: set[Finding] = set()
    for entry in entries:
        valid = isinstance(entry, HookEntry) and isinstance(entry.name, str) and isinstance(entry.mode, int)
        if not valid or isinstance(entry.mode, bool) or entry.mode < 0:
            raise ValueError("hook entries must be HookEntry values with a non-negative int mode")
        subject = "hooks" if entry.name == "." else f"hooks/{entry.name}"
        is_root = entry.name == "." and stat.S_ISDIR(entry.mode)
        if not is_root and not stat.S_ISREG(entry.mode):
            found.add(Finding(GIT_HOOK_NOT_REGULAR, subject))
            continue
        checks = ((GIT_HOOK_WRITABLE, 0o222), (GIT_HOOK_EXECUTABLE, 0 if is_root else 0o111))
        found.update(Finding(code, subject) for code, bits in checks if entry.mode & bits)
    return tuple(sorted(found))

def audit_git_dir(git_dir: str | os.PathLike[str]) -> tuple[Finding, ...]:
    if os.path.islink(git_dir) or not os.path.isdir(git_dir):
        raise ValueError("git dir must be a real directory")
    hooks, config = os.path.join(git_dir, "hooks"), os.path.join(git_dir, "config")
    entries: list[HookEntry] = []
    if os.path.lexists(hooks):
        mode = os.lstat(hooks).st_mode
        names = _list_names(hooks, MAX_HOOK_ENTRIES + 1) if stat.S_ISDIR(mode) else []
        if names is None or len(names) > MAX_HOOK_ENTRIES:
            raise ValueError(f"hooks directory is unreadable or has more than {MAX_HOOK_ENTRIES} entries")
        entries = [HookEntry(".", mode), *(HookEntry(name, os.lstat(os.path.join(hooks, name)).st_mode) for name in names)]
    found = set(audit_git_hooks(entries))
    if os.path.lexists(config):
        status, raw = _read_regular(config, MAX_CONFIG_CHARS)
        unreadable = (Finding(GIT_CONFIG_UNPARSEABLE, "config", status),)
        found.update(audit_git_config(raw.decode("utf-8", "surrogateescape")) if status == _FILE else unreadable)
    return tuple(sorted(found))

def _checked_argv(argv: Sequence[str], programs: tuple[str, ...]) -> list[str]:
    bounded = not isinstance(argv, (str, bytes)) and 1 <= len(argv) <= MAX_ARGV
    if not bounded or not all(isinstance(token, str) and "\x00" not in token for token in argv):
        raise ValueError(f"argv must be a sequence of 1..{MAX_ARGV} NUL-free strings")
    if os.path.basename(argv[0]) not in programs:
        raise ValueError(f"argv[0] must be one of {programs}")
    return list(argv)

def _git_globals(argv: Sequence[str]) -> tuple[list[tuple[str, str]], list[str], int]:
    settings: list[tuple[str, str]] = []
    options: list[str] = []
    index = 1
    for _ in range(len(argv)):
        if index >= len(argv) or not argv[index].startswith("-"):
            break
        token = argv[index]
        index += 2 if token == "-c" or token in _GIT_VALUE_OPTIONS else 1
        if token == "-c" and index <= len(argv):
            name, separator, value = argv[index - 1].partition("=")
            settings.append((name, value if separator else "true"))
        else:
            options.append(token)
    return settings, options, index

def audit_git_argv(argv: Sequence[str]) -> tuple[Finding, ...]:
    tokens = _checked_argv(argv, ("git",))
    settings, options, start = _git_globals(tokens)
    found = {Finding(GIT_ARGV_UNSAFE_CONFIG, _canonical_key(name), "global") for name, value in settings if not _surface_safe(name, value)}
    unsafe = [option.partition("=")[0] for option in options if option.startswith(_GIT_UNSAFE_GLOBALS)]
    unsafe += tokens[-1:] if start > len(tokens) else []
    found.update(Finding(GIT_ARGV_UNSAFE_OPTION, option, "global") for option in unsafe)
    for key, wanted in GIT_HARDENING:
        values = [value for name, value in settings if _canonical_key(name) == _canonical_key(key)]
        if not values or any(value != wanted for value in values):
            found.add(Finding(GIT_ARGV_MISSING_HARDENING, key, f"-c {key}={wanted}"))
    command = tokens[start:]
    for arg in command[1 : command.index("--")] if "--" in command else command[1:]:
        if arg.startswith(_GIT_UNSAFE_ARGS):
            found.add(Finding(GIT_ARGV_UNSAFE_OPTION, arg.partition("=")[0], command[0]))
    return tuple(sorted(found))

def harden_git_argv(argv: Sequence[str]) -> list[str]:
    tokens = _checked_argv(argv, ("git",))
    start = _git_globals(tokens)[2]
    hardened = [*tokens[:start], *GIT_HARDENING_ARGS, *tokens[start:]]
    findings = audit_git_argv(tokens)[-1:] if start > len(tokens) else audit_git_argv(hardened)
    if findings:
        raise ValueError(f"git argv cannot be hardened: {findings[0].code} {findings[0].subject}")
    assert len(hardened) == len(tokens) + len(GIT_HARDENING_ARGS)
    return hardened

def _docker_option(argv: Sequence[str], index: int) -> tuple[str, str | None, int]:
    token = argv[index]
    following = argv[index + 1] if index + 1 < len(argv) else None
    if token.startswith("--"):
        name, separator, value = token.partition("=")
        if separator:
            return name, value, index + 1
        return (name, None, index + 1) if name in _EXEC_BOOL_OPTIONS else (name, following, index + 2)
    for position in range(1, len(token)):
        flag = "-" + token[position]
        if flag not in _EXEC_BOOL_OPTIONS:
            attached = token[position + 1 :]
            return (flag, attached, index + 1) if attached else (flag, following, index + 2)
    return token, None, index + 1

def audit_docker_argv(argv: Sequence[str]) -> tuple[Finding, ...]:
    tokens = _checked_argv(argv, ("docker", "docker-compose"))
    found: set[Finding] = set()
    index, in_options = 1, False
    for _ in range(len(tokens)):
        token = tokens[index] if index < len(tokens) else "--"
        if in_options and token.startswith("-") and token != "--":
            flag, value, index = _docker_option(tokens, index)
            if flag in ("-e", "--env") and value is not None and "=" in value:
                found.add(Finding(DOCKER_INLINE_ENV_SECRET, value.partition("=")[0], flag))
        elif in_options or index >= len(tokens):
            break
        elif token.startswith("-"):
            index += 2 if token in _DOCKER_VALUE_OPTIONS else 1
        else:
            index, in_options = index + 1, token in ("exec", "run", "create")
    return tuple(sorted(found))

def _visible(text: str) -> str:
    return "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch) not in _HIDDEN_CATEGORIES)

def _fold(text: str) -> str:
    return " ".join(_visible(unicodedata.normalize("NFKC", text)).casefold().split())

def _seat_claims(push_token_seat: str, identities: Mapping[str, SeatIdentity]) -> dict[str, str]:
    if not isinstance(identities, Mapping) or not 1 <= len(identities) <= MAX_SEATS:
        raise ValueError(f"identities must map 1..{MAX_SEATS} seats")
    if not isinstance(push_token_seat, str) or push_token_seat not in identities:
        raise ValueError("push_token_seat has no declared identity")
    owners: dict[str, str] = {}
    for seat, identity in identities.items():
        if not isinstance(seat, str) or not isinstance(identity, SeatIdentity):
            raise ValueError("identities must map seat ids to SeatIdentity values")
        for raw in (seat, identity.name, identity.email):
            claim = _fold(raw) if isinstance(raw, str) and len(raw) <= MAX_IDENTITY_CHARS else ""
            if not claim or owners.setdefault(claim, seat) != seat:
                raise ValueError(f"seat {seat!r} has an empty, oversized, or ambiguous identity")
    return owners

def _trailer_identities(value: str) -> set[str]:
    found = {email.strip() for email in _ANGLE_RE.findall(value)} | {value.split("<", 1)[0].strip()}
    found.update(word.strip("<>()[],;:\"'") for word in value.split() if "@" in word)
    return found - {""}

def verify_push_attribution(push_token_seat: str, identities: Mapping[str, SeatIdentity], headers: Mapping[str, str], message: str) -> tuple[Finding, ...]:
    owners = _seat_claims(push_token_seat, identities)
    if not isinstance(headers, Mapping) or set(headers) != set(ATTRIBUTION_HEADERS):
        raise ValueError(f"headers must have exactly the keys {ATTRIBUTION_HEADERS}")
    if not isinstance(message, str) or len(message) > MAX_MESSAGE_CHARS:
        raise ValueError(f"message must be a string of at most {MAX_MESSAGE_CHARS} chars")
    found: set[Finding] = set()
    for field in ATTRIBUTION_HEADERS:
        value = headers[field]
        if not isinstance(value, str) or len(value) > MAX_IDENTITY_CHARS:
            raise ValueError(f"header {field} must be a string of at most {MAX_IDENTITY_CHARS} chars")
        owner = owners.get(_fold(value).strip("<> "))
        if owner is None:
            found.add(Finding(UNVERIFIED_ATTRIBUTION, field))
        elif owner != push_token_seat:
            found.add(Finding(IMPERSONATED_AUTHOR, field, owner))
    for line in message.splitlines():
        match = _TRAILER_RE.match(_fold(line))
        if match is None:
            continue
        subject = f"trailer:{match.group(1)}"
        claimed = {owners.get(identity) for identity in _trailer_identities(match.group(2))}
        spoofed = sorted(seat for seat in claimed if seat is not None and seat != push_token_seat)
        found.update(Finding(FORGED_AUTHOR_TRAILER, subject, seat) for seat in spoofed)
        if not spoofed and claimed != {push_token_seat}:
            found.add(Finding(UNVERIFIED_ATTRIBUTION, subject))
    assert all(finding.detail != push_token_seat for finding in found)
    return tuple(sorted(found))

def canary_variants(secret: str) -> tuple[tuple[str, bytes], ...]:
    try:
        raw = secret.encode("utf-8") if isinstance(secret, str) else b""
    except UnicodeEncodeError:
        raw = b""
    if not MIN_CANARY_BYTES <= len(raw) <= MAX_CANARY_BYTES or not secret.strip():
        raise ValueError(f"canary must be a non-blank string of {MIN_CANARY_BYTES}..{MAX_CANARY_BYTES} UTF-8 bytes")
    quoted = urllib.parse.quote(secret, safe="").encode("ascii")
    candidates: list[tuple[str, bytes]] = [
        ("raw", raw),
        ("json_escaped", json.dumps(secret)[1:-1].encode("ascii")),
        ("json_escaped_utf8", json.dumps(secret, ensure_ascii=False)[1:-1].encode("utf-8")),
        ("url_encoded", quoted),
        ("url_encoded", _PERCENT_RE.sub(lambda match: match.group().lower(), quoted)),
        ("hex", raw.hex().encode("ascii")),
    ]
    for shift in range(3):
        encoded = base64.b64encode(bytes(shift) + raw)
        core = encoded[(shift * 8 + 5) // 6 : (shift + len(raw)) * 8 // 6]
        kind = "base64" if shift == 0 else f"base64_shift{shift}"
        candidates.extend(((kind, core), (kind, core.translate(_B64_URLSAFE))))
    first: dict[bytes, str] = {}
    for kind, needle in candidates:
        first.setdefault(needle, kind)
    result = tuple((kind, needle) for needle, kind in first.items())
    assert result[0] == ("raw", raw) and all(kind in CANARY_VARIANT_KINDS for kind, _ in result)
    return result

def _canary_plans(canaries: Mapping[str, str]) -> _Plans:
    if not isinstance(canaries, Mapping) or not 1 <= len(canaries) <= MAX_SEATS:
        raise ValueError(f"canaries must map 1..{MAX_SEATS} seats")
    if not all(isinstance(seat, str) and seat for seat in canaries):
        raise ValueError("canary seat ids must be non-empty strings")
    owners: dict[str, str] = {}
    plans: list[tuple[str, tuple[tuple[str, bytes], ...]]] = []
    for seat in sorted(canaries):
        try:
            plans.append((seat, canary_variants(canaries[seat])))
        except ValueError as exc:
            raise ValueError(f"canary for seat {seat!r}: {exc}") from None
        if owners.setdefault(canaries[seat], seat) != seat:
            raise ValueError(f"seats {owners[canaries[seat]]!r} and {seat!r} share a canary")
    return tuple(plans)

def _scan_plans(data: bytes, plans: _Plans) -> set[tuple[str, str]]:
    lowered = data.lower()
    return {(seat, kind) for seat, variants in plans for kind, needle in variants if needle in (lowered if kind == "hex" else data)}

def scan_canary_bytes(data: bytes, canaries: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    if not isinstance(data, bytes) or len(data) > MAX_SCAN_BYTES:
        raise ValueError(f"data must be at most {MAX_SCAN_BYTES} bytes")
    return tuple(sorted(_scan_plans(data, _canary_plans(canaries))))

def _list_names(path: str, limit: int) -> list[str] | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        try:
            with os.scandir(descriptor) as listing:
                return sorted(entry.name for entry in itertools.islice(listing, limit))
        finally:
            os.close(descriptor)
    except OSError:
        return None

def _read_regular(path: str, max_bytes: int) -> tuple[str, bytes]:
    data = bytearray()
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return SCAN_SPECIAL_FILE, b""
            for _ in range(max_bytes // _READ_CHUNK + 2):
                piece = os.read(descriptor, min(_READ_CHUNK, max_bytes + 1 - len(data)))
                data += piece
                if not piece:
                    return (_FILE, bytes(data)) if len(data) <= max_bytes else (SCAN_OVERSIZED_FILE, bytes(data[:max_bytes]))
        finally:
            os.close(descriptor)
    except OSError:
        return SCAN_UNREADABLE, b""
    return SCAN_UNREADABLE, b""

def _inspect_entry(root_real: str, rel: str, max_bytes: int) -> tuple[str, bytes]:
    path = os.path.join(root_real, rel)
    try:
        mode = os.lstat(path).st_mode
        if stat.S_ISLNK(mode):
            target = os.fsencode(os.readlink(path))
            if os.path.commonpath([root_real, os.path.realpath(path)]) != root_real:
                return SCAN_SYMLINK_ESCAPE, target
            return (_LINK if os.path.exists(path) else SCAN_SYMLINK_BROKEN), target
    except OSError:
        return SCAN_UNREADABLE, b""
    if stat.S_ISDIR(mode):
        return _DIR, b""
    if not stat.S_ISREG(mode):
        return (SCAN_FIFO if stat.S_ISFIFO(mode) else SCAN_SPECIAL_FILE), b""
    return _read_regular(path, max_bytes)

def _display_name(name: str, plans: _Plans) -> str:
    raw = os.fsencode(name)
    if name.isprintable() and not _scan_plans(raw, plans):
        return name
    return "name-sha256-" + hashlib.sha256(raw).hexdigest()[:16]

def scan_canary_tree(root: str | os.PathLike[str], canaries: Mapping[str, str], *, max_entries: int = 20_000, max_depth: int = 32, max_file_bytes: int = 4_194_304) -> TreeScan:
    assert 1 <= max_entries <= 1_000_000 and 0 <= max_depth <= 256 and 1 <= max_file_bytes <= MAX_SCAN_BYTES
    plans = _canary_plans(canaries)
    if os.path.islink(root) or not os.path.isdir(root):
        raise ValueError("scan root must be a real directory")
    root_real = os.path.realpath(root)
    found: set[Finding] = set()
    stack: list[tuple[str, str, int]] = [("", "", 0)]
    budget = max_entries
    files = scanned = 0
    while stack:
        rel_dir, shown_dir, depth = stack.pop()
        names = _list_names(os.path.join(root_real, rel_dir), budget + 1)
        if names is None or len(names) > budget:
            code, detail = (SCAN_UNREADABLE, "") if names is None else (SCAN_LIMIT, "entries")
            found.add(Finding(code, shown_dir or ".", detail))
            continue
        budget -= len(names)
        for name in names:
            shown = (shown_dir + "/" if shown_dir else "") + _display_name(name, plans)
            status, payload = _inspect_entry(root_real, os.path.join(rel_dir, name), max_file_bytes)
            if status == _DIR and depth < max_depth:
                stack.append((os.path.join(rel_dir, name), shown, depth + 1))
            elif status == _DIR:
                found.add(Finding(SCAN_LIMIT, shown, "depth"))
            elif status in SCAN_REFUSAL_CODES:
                found.add(Finding(status, shown))
            if status in (_FILE, SCAN_OVERSIZED_FILE):
                files += 1
                scanned += len(payload)
            found.update(Finding(CANARY_LEAK, shown, f"{seat}:{kind}") for seat, kind in _scan_plans(payload, plans))
            hits = _scan_plans(os.fsencode(name), plans)
            found.update(Finding(CANARY_LEAK, shown, f"{seat}:{kind}:name") for seat, kind in hits)
    assert 0 <= budget <= max_entries and files <= max_entries - budget
    complete = not any(finding.code in SCAN_REFUSAL_CODES for finding in found)
    return TreeScan(tuple(sorted(found)), files, scanned, complete)

def _neutralize(text: str) -> tuple[str, set[str]]:
    matches = _BREAKOUT_RE.finditer(text)
    tags = {(match.group("tag") or ("special_token" if match.group() == "<" else "inst_block")).casefold() for match in matches}
    return _BREAKOUT_RE.sub(lambda match: "&lt;" if match.group() == "<" else "&#91;", text), tags

def frame_peer_content(kind: str, sender_seat: str, body: str | bytes, known_seats: Collection[str]) -> FramedContent:
    if not isinstance(kind, str) or kind not in PEER_CONTENT_KINDS or not isinstance(body, (str, bytes)):
        raise ValueError(f"kind must be one of {PEER_CONTENT_KINDS} and body must be str or bytes")
    if isinstance(known_seats, (str, bytes)) or not 1 <= len(known_seats) <= MAX_SEATS:
        raise ValueError(f"known_seats must hold 1..{MAX_SEATS} seat ids")
    if not isinstance(sender_seat, str) or _SEAT_ID_RE.fullmatch(sender_seat) is None or sender_seat not in known_seats:
        raise ValueError("sender_seat is not a verified seat id")
    raw = body if isinstance(body, bytes) else body.encode("utf-8", "surrogatepass")
    if len(raw) > MAX_PEER_INPUT_BYTES:
        raise ValueError(f"peer content longer than {MAX_PEER_INPUT_BYTES} bytes")
    decoded = raw.decode("utf-8", "replace")
    flags = set() if decoded.encode("utf-8") == raw else {(PEER_INVALID_UTF8, "body")}
    if len(decoded) > MAX_PEER_CHARS:
        flags.add((PEER_TRUNCATED, "body"))
    text = decoded[:MAX_PEER_CHARS].replace("\r\n", "\n").replace("\r", "\n")
    visible = _visible(text)
    if visible != text:
        flags.add((PEER_HIDDEN_CHARS, "stripped"))
    neutral, tags = _neutralize(visible)
    folded = unicodedata.normalize("NFKC", neutral)
    if _BREAKOUT_RE.search(folded) is not None:
        neutral, confusable = _neutralize(folded)
        tags |= confusable
        flags.add((PEER_HIDDEN_CHARS, "confusable"))
    flags.update((PEER_BREAKOUT_TAG, tag) for tag in tags)
    probe = _fold(text)
    flags.update((code, name) for code, name, pattern in _MARKERS if pattern.search(probe) is not None)
    digest = hashlib.sha256(raw).hexdigest()
    framed = f'<{FRAME_TAG} kind="{kind}" sender_seat="{sender_seat}" sha256="{digest}">\n{neutral}\n</{FRAME_TAG}>'
    assert framed.count(f"<{FRAME_TAG}") == 1 and framed.count(f"</{FRAME_TAG}>") == 1
    assert _BREAKOUT_RE.search(unicodedata.normalize("NFKC", neutral)) is None
    findings = tuple(sorted(Finding(code, subject, f"{kind}:{sender_seat}") for code, subject in flags))
    return FramedContent(kind, sender_seat, digest, framed, findings)

def audit_digest(findings: Iterable[Finding], frames: Iterable[FramedContent] = ()) -> str:
    finding_list = list(itertools.islice(findings, MAX_AUDIT_ROWS + 1))
    frame_list = list(itertools.islice(frames, MAX_AUDIT_ROWS + 1))
    if len(finding_list) > MAX_AUDIT_ROWS or len(frame_list) > MAX_AUDIT_ROWS:
        raise ValueError(f"more than {MAX_AUDIT_ROWS} audit rows")
    if not all(isinstance(finding, Finding) for finding in finding_list) or not all(isinstance(frame, FramedContent) for frame in frame_list):
        raise ValueError("audit rows must be Finding and FramedContent values")
    finding_rows = sorted({(finding.code, finding.subject, finding.detail) for finding in finding_list})
    framed_sha256 = [hashlib.sha256(frame.text.encode("utf-8", "surrogatepass")).hexdigest() for frame in frame_list]
    frame_rows = sorted((frame.kind, frame.sender_seat, frame.body_sha256, sha) for frame, sha in zip(frame_list, framed_sha256, strict=True))
    payload = {"findings": [list(row) for row in finding_rows], "frames": [list(row) for row in frame_rows]}
    return hashlib.sha256(canonical_json(payload, ensure_ascii=True).encode("ascii")).hexdigest()
