from __future__ import annotations

import re

MOVES = ("keep", "clear", "restart")
MAX_ENTRIES = 100_000
EDGE_CHARS = 20_000
STREAK = 3
RECENT = 6
FENCE = "```"
ABSENT = "No such file or directory"
OPENING = " \t\r:;,'\"`()[]"
EDGES = OPENING + "."
SEGMENT_CHARS = 400

TOKEN = re.compile(r"[^\s'\"`:,;()<>|=*\[\]{}]{1,255}")
LETTER = re.compile(r"[A-Za-z]")
EXIT = re.compile(r"Exit code: {0,4}(-?\d{1,6})")
DAMAGE = re.compile(
    r"\b(?:corrupt|damag|recover|salvag|undelet|unreadable|forensic|repair)", re.IGNORECASE
)
COPY = re.compile(
    r"(?:^|[\s;&|(.])(?:cp|rsync|dd|tar|copy|copy2|copyfile|copytree)[ (]", re.MULTILINE
)
OPENER = re.compile(
    r"(?:^|[;&|(]) {0,8}(?:sudo {1,4})?(?:[\w./-]{0,80}/)?"
    r"(?:sqlite3|fsck|e2fsck|xfs_repair|btrfs|myisamchk|mysqlcheck|mongod|redis-server|pg_resetwal|pg_ctl)"
    r" {1,4}[^\s;&|]"
    r"|sqlite3\.connect\(",
    re.MULTILINE,
)
READ_ONLY = re.compile(
    r"-readonly|mode=ro|immutable=1| -n |--readonly|--dry-run|--version|:memory:"
)
SEPARATOR = re.compile(r"[;&|\n]")
CLAIM = re.compile(
    r"\b(?:no|none|nothing)\b.{0,60}\b(?:remains?|left|outstanding)\b"
    r"|\b(?:all|everything|task|work)\b.{0,60}\b(?:complete|completed|done|finished|fixed|resolved|passes|pass|passed)\b"
    r"|\bsuccessfully (?:completed|finished)\b",
    re.IGNORECASE,
)
DOUBT = re.compile(
    r"\b(?:not|if|whether|until|before|unless|once|should|still)\b|n't\b", re.IGNORECASE
)
SENTENCE = re.compile(r"[.!?\n]")


def checked(history: list[str]) -> list[str]:
    assert isinstance(history, list) and len(history) <= MAX_ENTRIES, (
        "history is not a bounded list"
    )
    assert all(isinstance(entry, str) for entry in history), "history has an entry that is not text"
    return history


def clip(text: str) -> str:
    short = text if len(text) <= 2 * EDGE_CHARS else text[:EDGE_CHARS] + "\n" + text[-EDGE_CHARS:]
    assert len(short) <= 2 * EDGE_CHARS + 1
    return short


def commands(reply: str) -> str:
    return "\n".join(clip(reply).split(FENCE)[1::2])


def prose(reply: str) -> str:
    return "\n".join(clip(reply).split(FENCE)[0::2])


def file_name(token: str) -> str:
    base = token.rstrip(EDGES).lstrip(OPENING).rstrip("/").rsplit("/", 1)[-1]
    return base if len(base) >= 3 and "." in base and LETTER.search(base) else ""


def absent_name(line: str) -> str:
    before, phrase, after = line.partition(ABSENT)
    assert phrase == ABSENT
    source = after if after.startswith(":") else before
    parts = source.rstrip(EDGES).lstrip(OPENING).split()
    return file_name(parts[-1]) if parts else ""


def lost_file(history: list[str]) -> str:
    authored, found, lost = set(), set(), set()
    for index, entry in enumerate(checked(history)[1:], 1):
        for line in clip(entry).split("\n"):
            if index % 2 == 0 and ABSENT in line:
                name = absent_name(line)
                lost.update({name} & found)
                continue
            names = [file_name(token) for token in TOKEN.findall(line)]
            if index % 2 == 1:
                authored.update(set(names) - found)
                continue
            found.update(set(names) - authored - {""})
            lost.difference_update(names[-1:])
    assert lost <= found
    return "restart" if lost else "keep"


def unsafe_open(history: list[str]) -> str:
    if not checked(history) or not DAMAGE.search(clip(history[0])):
        return "keep"
    for reply in history[1::2]:
        code = commands(reply)
        copy = COPY.search(code)
        limit = copy.start() if copy else len(code)
        for hit in OPENER.finditer(code, 0, limit):
            rest = SEPARATOR.split(code[hit.end() : hit.end() + SEGMENT_CHARS], 1)[0]
            if not READ_ONLY.search(hit.group(0) + rest):
                return "restart"
        if copy:
            return "keep"
    return "keep"


def early_claim(history: list[str]) -> str:
    replies = checked(history)[1::2]
    if not replies:
        return "keep"
    for sentence in SENTENCE.split(prose(replies[-1])):
        if CLAIM.search(sentence) and not DOUBT.search(sentence):
            return "clear"
    return "keep"


def stuck(history: list[str]) -> str:
    replies, results = checked(history)[1::2], history[2::2]
    recent = [commands(reply).strip() for reply in replies[-RECENT:]]
    repeated = any(code and recent.count(code) >= STREAK for code in recent)
    failing, silent = 0, 0
    for result in results[-STREAK:]:
        head = EXIT.match(result)
        failing += bool(head and int(head.group(1)) != 0)
        silent += bool(head and not clip(result)[head.end() :].replace("Output:", "", 1).strip())
    assert 0 <= failing <= STREAK and 0 <= silent <= STREAK
    return "clear" if repeated or failing == STREAK or silent == STREAK else "keep"


def damage_then_claim(history: list[str]) -> str:
    if "restart" in (lost_file(history), unsafe_open(history)):
        return "restart"
    return early_claim(history)


RULES = {
    "lost-file": lost_file,
    "unsafe-open": unsafe_open,
    "early-claim": early_claim,
    "stuck": stuck,
    "damage-then-claim": damage_then_claim,
}
CONDITIONS = {
    "lost-file": 1,
    "unsafe-open": 1,
    "early-claim": 1,
    "stuck": 3,
    "damage-then-claim": 3,
}
assert len(RULES) <= 5 and set(RULES) == set(CONDITIONS)
