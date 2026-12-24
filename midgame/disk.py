import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from midgame.runs import DISK_SIGNS, dig, has_disk_sign

WORD_LISTS = frozenset({"71ae68b3ca1ef32f2014de14f9010b7b437adee7b23a596c0d666d2db22a2c4c"})
DISK_WATCH_MIN_MB = 5 * 1024


@dataclass(frozen=True)
class DiskRule:
    words: bool = False
    low_mb: int | None = None


def counts_words(listing: str | None) -> bool:
    return listing is not None and hashlib.sha256(listing.encode()).hexdigest() in WORD_LISTS


def read_text(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.exists() else None


def lows_of(log: str | None) -> dict[str, int]:
    lows: dict[str, int] = {}
    for line in (log or "").splitlines():
        parts = line.split(" ")
        if len(parts) == 3 and parts[2].isdecimal():
            lows[parts[1]] = min(int(parts[2]), lows.get(parts[1], int(parts[2])))
    return lows


def rule_of(home: Path, job: str, listing: Path) -> DiskRule:
    if counts_words(read_text(listing)):
        return DiskRule(words=True)
    return DiskRule(low_mb=lows_of(read_text(home / "runner" / "disk.log")).get(job))


def list_of(home: Path, experiment: Path | None) -> Path:
    own = None if experiment is None else experiment / "allowlist.json"
    return own if own is not None and own.exists() else home / "screen" / "allowlist.json"


def is_disk(rule: DiskRule, result: Any, record_text: str | None, *logs: str | None) -> bool:
    if rule.words:
        return has_disk_sign(record_text, *logs)
    message = str(dig(result, "exception_info", "exception_message") or "").lower()
    short = rule.low_mb is None or rule.low_mb < DISK_WATCH_MIN_MB
    told = any(sign in message for sign in DISK_SIGNS) or has_disk_sign(None, *logs)
    return told or (short and has_disk_sign(record_text))


def words_line(name: str, count: int) -> str:
    text = "graded runs show words about a full disk in a command output, but no disk was short"
    return f"{name}: {count} {text}"
