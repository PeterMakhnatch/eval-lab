from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from itertools import islice
from pathlib import Path
from typing import Any

from worldwatch._chain import read_jsonl_static
from worldwatch._trial import TrialBundle
from worldwatch.dashboard import esc as escape_html
from worldwatch.model import MAX_TRIALS, as_list, as_map, finite_float, sanitize_surrogates

GUARD_KEYS = (
    "unread_blocks", "claim_lock_rejections", "barrier_events", "barrier_rejections",
    "review_events", "review_rejections", "chain_verified", "chain_tampered",
)
_EXACT_GUARD_KINDS = ("guard_unread_block", "guard_claim_denied")
_GUARD_KIND_PREFIXES = ("claims.", "barriers.", "reviews.")
_RESERVED_SYSTEM_DIRS = frozenset({"grading", "snapshots"})
_LOG_SUFFIX = ".jsonl"
_MAX_EVENTS = 200_000
_MAX_DIR_ENTRIES = 1_024
_MAX_SERVICES = 64
_MAX_LOGS = 256
_MAX_K_DIGITS = 6
_MAX_SHOWN_KS = 8
_MAX_HTML_ROWS = 256
_ARM_HEAD = (
    "<tr><th>Arm</th><th>Role</th><th>Min measured / task</th><th>pass@1</th><th>pass^1</th>"
    "<th>Highest k (pass@k / pass^k / consistency gap)</th></tr>"
)
_DELTA_HEAD = "<tr><th>Contrast</th><th>Arms</th><th>pass@k deltas</th><th>pass^k deltas</th></tr>"
_NOTE = (
    '<p class="meta">pass@k estimates the chance that at least 1 of k attempts on a task passes. '
    "pass^k estimates the chance that all k attempts pass. Both are unbiased, use measured trials only, "
    "and average over tasks. k stops at the smallest measured attempt count of any task.</p>"
)


def esc(value: Any) -> str:
    raw = "" if value is None else sanitize_surrogates(str(value))
    cleaned = "".join(char if char.isprintable() else f"\\u{ord(char):06x}" for char in raw)
    return escape_html(cleaned)


def _is_k(key: Any) -> bool:
    if not isinstance(key, str) or not key.isascii() or not key.isdigit():
        return False
    return len(key) <= _MAX_K_DIGITS and str(int(key)) == key and int(key) >= 1


def _k_order(key: Any) -> int:
    if not _is_k(key):
        raise ValueError(f"reliability k is not a canonical positive integer: {key!r}")
    return int(key)


def _oriented(value: Any, reverse: bool) -> float:
    number = finite_float(value)
    if number is None:
        raise ValueError("reliability delta is not a finite number")
    oriented = round(-number if reverse else number, 6)
    return 0.0 if oriented == 0.0 else oriented


def orient_reliability_deltas(
    pair: Mapping[str, Any], reverse: bool,
) -> tuple[dict[str, float], dict[str, float]]:
    assert isinstance(reverse, bool)
    at_raw, pow_raw = as_map(pair.get("pass_at_k_deltas")), as_map(pair.get("pass_pow_k_deltas"))
    assert len(at_raw) <= MAX_TRIALS and len(pow_raw) <= MAX_TRIALS
    shared = sorted((key for key in at_raw if key in pow_raw), key=_k_order)
    at_deltas = {key: _oriented(at_raw[key], reverse) for key in shared}
    pow_deltas = {key: _oriented(pow_raw[key], reverse) for key in shared}
    assert at_deltas.keys() == pow_deltas.keys() and list(at_deltas) == shared
    return at_deltas, pow_deltas


def _is_guard_kind(kind: str) -> bool:
    return kind in _EXACT_GUARD_KINDS or kind.startswith(_GUARD_KIND_PREFIXES)


def _tally(counts: dict[str, int], rows: Iterable[Any]) -> None:
    for row in islice(rows, _MAX_EVENTS):
        if not isinstance(row, Mapping):
            continue
        label = row.get("event") or row.get("kind")
        kind = label if isinstance(label, str) else ""
        rejected = row.get("ok") is False
        counts["unread_blocks"] += kind == "guard_unread_block"
        counts["claim_lock_rejections"] += kind == "guard_claim_denied" or (kind.startswith("claims.") and rejected)
        if kind.startswith("barriers."):
            counts["barrier_events"] += 1
            counts["barrier_rejections"] += rejected
        if kind.startswith("reviews."):
            counts["review_events"] += 1
            counts["review_rejections"] += rejected


def _contained(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def _sorted_entries(directory: Path) -> list[os.DirEntry[str]] | None:
    try:
        with os.scandir(directory) as scan:
            entries = list(islice(scan, _MAX_DIR_ENTRIES + 1))
    except OSError:
        return None
    if len(entries) > _MAX_DIR_ENTRIES:
        return None
    return sorted(entries, key=lambda entry: entry.name)


def _service_dirs(trial: Path, root: Path) -> tuple[list[Path], bool]:
    system = trial / "system"
    if not os.path.lexists(system):
        return [], True
    entries = _sorted_entries(system) if _contained(system, root) else None
    if entries is None:
        return [], False
    services: list[Path] = []
    complete = True
    for entry in entries:
        if entry.name in _RESERVED_SYSTEM_DIRS or not entry.is_dir():
            continue
        path = Path(entry.path)
        if len(services) >= _MAX_SERVICES or not _contained(path, root):
            complete = False
            continue
        services.append(path)
    return services, complete


def _service_logs(trial: Path) -> tuple[list[Path], bool]:
    root = trial.resolve()
    services, complete = _service_dirs(trial, root)
    logs: list[Path] = []
    for service in services:
        entries = _sorted_entries(service)
        if entries is None:
            complete = False
            continue
        for entry in entries:
            if not entry.name.endswith(_LOG_SUFFIX) or entry.is_dir(follow_symlinks=False):
                continue
            path = Path(entry.path)
            if len(logs) >= _MAX_LOGS or not _contained(path, root):
                complete = False
                continue
            logs.append(path)
    assert len(logs) <= _MAX_LOGS
    return logs, complete


def _chain_flags(verified: int, tampered: int, complete: bool) -> tuple[int, int]:
    assert verified >= 0 and tampered >= 0
    if tampered > 0:
        return 0, 1
    return int(verified > 0 and complete), 0


def summarize_agent_system_guard(bundle: TrialBundle) -> dict[str, int]:
    counts = dict.fromkeys(GUARD_KEYS, 0)
    system = as_map(bundle.extra_meta.get("agent_system"))
    _tally(counts, as_list(system.get("events")))
    logs, complete = _service_logs(bundle.path)
    verified = tampered = 0
    for path in logs:
        rows, chain_ok, _ = read_jsonl_static(path, require_seq=False, root=bundle.path)
        verified += chain_ok is True
        tampered += chain_ok is False
        if not _is_guard_kind(path.name[: -len(_LOG_SUFFIX)]):
            _tally(counts, rows)
    counts["chain_verified"], counts["chain_tampered"] = _chain_flags(verified, tampered, complete)
    assert tuple(counts) == GUARD_KEYS and all(type(value) is int and value >= 0 for value in counts.values())
    assert counts["barrier_rejections"] <= counts["barrier_events"]
    assert counts["review_rejections"] <= counts["review_events"]
    return counts


def _fmt(value: Any, signed: bool = False) -> str:
    number = finite_float(value)
    if number is None:
        return "n/a"
    return format(number, "+.4f" if signed else ".4f")


def _ordered_ks(mapping: Mapping[str, Any]) -> list[str]:
    return sorted((key for key in islice(mapping, MAX_TRIALS) if _is_k(key)), key=int)


def _row(values: Iterable[Any], cells: Iterable[str]) -> str:
    label = esc(" ".join(str(value) for value in values))
    return f'<tr data-filter="{label}">' + "".join(cells) + "</tr>"


def _arm_rows(arms: Sequence[Mapping[str, Any]]) -> list[str]:
    rows = []
    for arm in islice(arms, _MAX_HTML_ROWS):
        at, power = as_map(arm.get("pass_at_k")), as_map(arm.get("pass_pow_k"))
        gap, ks = as_map(arm.get("consistency_gap")), _ordered_ks(at)
        summary = "n/a"
        if ks:
            top = ks[-1]
            summary = f"k={top}: {_fmt(at.get(top))} / {_fmt(power.get(top))} / {_fmt(gap.get(top))}"
        cells = (
            f"<td><strong>{esc(arm.get('arm'))}</strong></td><td>{esc(arm.get('role') or 'unclassified')}</td>",
            f'<td class="num">{esc(arm.get("min_measured_per_key", 0))}</td>',
            f'<td class="num">{esc(_fmt(at.get("1")))}</td><td class="num">{esc(_fmt(power.get("1")))}</td>',
            f'<td class="num">{esc(summary)}</td>',
        )
        rows.append(_row((arm.get("arm"), arm.get("role")), cells))
    return rows


def _delta_text(deltas: Mapping[str, Any]) -> str:
    ks = _ordered_ks(deltas)
    if not ks:
        return "n/a"
    shown = ks if len(ks) <= _MAX_SHOWN_KS else [*ks[: _MAX_SHOWN_KS - 1], ks[-1]]
    text = "; ".join(f"k={k}: {_fmt(deltas.get(k), signed=True)}" for k in shown)
    hidden = len(ks) - len(shown)
    return f"{text} ({hidden} more k values in JSON)" if hidden else text


def _delta_rows(comparisons: Mapping[str, Any]) -> list[str]:
    rows = []
    for key, pair in islice(comparisons.items(), _MAX_HTML_ROWS):
        if not isinstance(pair, Mapping):
            continue
        at, power = as_map(pair.get("pass_at_k_deltas")), as_map(pair.get("pass_pow_k_deltas"))
        if not at and not power:
            continue
        cells = (
            f"<td>{esc(key)}</td><td>{esc(pair.get('arm_a'))} vs {esc(pair.get('arm_b'))}</td>",
            f'<td class="num">{esc(_delta_text(at))}</td><td class="num">{esc(_delta_text(power))}</td>',
        )
        rows.append(_row((key, pair.get("arm_a"), pair.get("arm_b")), cells))
    return rows


def reliability_section_html(arms: Sequence[Mapping[str, Any]], comparisons: Mapping[str, Any]) -> str:
    arm_rows, delta_rows = _arm_rows(arms), _delta_rows(comparisons)
    parts = [
        "<h2>Reliability (pass@k and pass^k)</h2>", _NOTE,
        f"<table><thead>{_ARM_HEAD}</thead><tbody>{''.join(arm_rows)}</tbody></table>",
    ]
    if delta_rows:
        parts.append(
            "<h2>Role contrast reliability deltas</h2>"
            f"<table><thead>{_DELTA_HEAD}</thead><tbody>{''.join(delta_rows)}</tbody></table>"
        )
    section = "".join(parts).replace("$", "&#36;")
    assert section.count("<tr data-filter=") == len(arm_rows) + len(delta_rows)
    assert "$" not in section
    return section
