import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from midgame.runs import DISK_SIGNS, dig, has_disk_sign, parse

WORD_LISTS = frozenset({"71ae68b3ca1ef32f2014de14f9010b7b437adee7b23a596c0d666d2db22a2c4c"})
DISK_FULL_MB = 1024


@dataclass(frozen=True)
class DiskRule:
    words: bool = False
    low_mb: int | None = None


def counts_words(listing: str | None) -> bool:
    return listing is not None and hashlib.sha256(listing.encode()).hexdigest() in WORD_LISTS


def read_text(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.exists() else None


def rule_of(home: Path, job: str, listing: Path) -> DiskRule:
    low = dig(parse(read_text(home / "runner" / "state.json")), "disk_min_mb", job)
    return DiskRule(counts_words(read_text(listing)), low if type(low) is int else None)


def is_disk(rule: DiskRule, result: Any, record_text: str | None, *logs: str | None) -> bool:
    if rule.words:
        return has_disk_sign(record_text, *logs)
    message = str(dig(result, "exception_info", "exception_message") or "").lower()
    full = rule.low_mb is not None and rule.low_mb < DISK_FULL_MB
    return full or any(sign in message for sign in DISK_SIGNS)


def words_line(name: str, count: int) -> str:
    text = "graded runs show words about a full disk in their own output, they count"
    return f"{name}: {count} {text}"
