from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import factorial, fsum
from typing import Any

from muster.render import number, table
from muster.roster import ORACLE, roster_key

MAX_SHAPLEY_SEATS = 10
MAX_REWARD_MAGNITUDE = 1e300
EFFICIENCY_EPS = 1e-9
EPS = 1e-9

Assignment = tuple[tuple[str, str], ...]


def compute_shapley(
    seats: Sequence[tuple[str, bool]],
    means: Mapping[Assignment, Mapping[str, Any]],
    keys: Sequence[str],
    null: str,
) -> dict[str, Any]:
    names = [seat for seat, _ in seats]
    count = len(names)
    report: dict[str, Any] = {"status": "ok", "max_seats": MAX_SHAPLEY_SEATS, "seat_count": count, "values": {}}
    if count > MAX_SHAPLEY_SEATS:
        return report | {"status": "too_many_seats"}
    if len(set(names)) != count:
        return report | {"status": "duplicate_seats"}
    if null == ORACLE:
        return report | {"status": "null_is_oracle"}
    lattice: list[Assignment] = [
        tuple((seat, ORACLE if mask >> index & 1 else null) for index, seat in enumerate(names))
        for mask in range(1 << count)
    ]
    values = {key: _key_report(names, lattice, means, key) for key in keys}
    solved = any(entry["status"] == "ok" for entry in values.values())
    return report | {
        "status": "ok" if solved else "incomplete",
        "seats": names,
        "keys": list(keys),
        "null_policy": null,
        "values": values,
    }


def _is_reward(value: Any) -> bool:
    return type(value) in (int, float) and abs(value) <= MAX_REWARD_MAGNITUDE


def _key_report(
    names: list[str], lattice: list[Assignment], means: Mapping[Assignment, Mapping[str, Any]], key: str
) -> dict[str, Any]:
    required = len(lattice)
    assert required == 1 << len(names) <= 1 << MAX_SHAPLEY_SEATS
    cells = [means.get(roster, {}).get(key) for roster in lattice]
    missing = sorted(roster_key(roster) for roster, cell in zip(lattice, cells, strict=True) if cell is None)
    invalid = sorted(
        roster_key(roster)
        for roster, cell in zip(lattice, cells, strict=True)
        if cell is not None and not _is_reward(cell)
    )
    entry: dict[str, Any] = {
        "status": "ok",
        "present": required - len(missing) - len(invalid),
        "required": required,
        "missing_rosters": missing,
        "values": {},
    }
    if invalid:
        return entry | {"status": "invalid", "invalid_rosters": invalid}
    if missing:
        return entry | {"status": "incomplete"}
    return entry | _solve(names, lattice, [float(cell) for cell in cells if cell is not None])


def _integers(cells: list[float]) -> tuple[list[int], int]:
    ratios = [cell.as_integer_ratio() for cell in cells]
    scale = max(denominator for _, denominator in ratios)
    assert scale >= 1 and scale & (scale - 1) == 0
    return [numerator * (scale // denominator) for numerator, denominator in ratios], scale


def _solve(names: list[str], lattice: list[Assignment], cells: list[float]) -> dict[str, Any]:
    count, size = len(names), len(cells)
    assert size == len(lattice) == 1 << count and count <= MAX_SHAPLEY_SEATS
    scaled, scale = _integers(cells)
    fact = [factorial(k) for k in range(count + 1)]
    sizes = [mask.bit_count() for mask in range(size)]
    full = size - 1
    totals = [0] * count
    harmful = 0
    for mask in range(full):
        weight = fact[sizes[mask]] * fact[count - sizes[mask] - 1]
        for index in range(count):
            bit = 1 << index
            if mask & bit:
                continue
            marginal = scaled[mask | bit] - scaled[mask]
            totals[index] += weight * marginal
            harmful += marginal / scale < -EPS
    gain = scaled[full] - scaled[0]
    assert sum(totals) == fact[count] * gain
    phi = {seat: totals[index] / (fact[count] * scale) for index, seat in enumerate(names)}
    solo = [scaled[1 << index] - scaled[0] for index in range(count)]
    last = [scaled[full] - scaled[full ^ (1 << index)] for index in range(count)]
    best = max(range(size), key=lambda mask: (scaled[mask], -sizes[mask], -mask))
    total_gain = gain / scale
    error = abs(fsum(phi.values()) - total_gain)
    assert error <= EFFICIENCY_EPS * max(1.0, *(abs(cell) for cell in cells))
    return {
        "values": phi,
        "baseline": cells[0],
        "grand": cells[full],
        "total_gain": total_gain,
        "solo_sum": sum(solo) / scale,
        "synergy": (gain - sum(solo)) / scale,
        "solo": {seat: solo[index] / scale for index, seat in enumerate(names)},
        "last": {seat: last[index] / scale for index, seat in enumerate(names)},
        "best": cells[best],
        "best_roster": roster_key(lattice[best]),
        "coordination_tax": (scaled[best] - scaled[full]) / scale,
        "harmful_joins": harmful,
        "interactions": _interactions(names, scaled, scale, fact, sizes),
        "efficiency_error": error,
    }


def _interactions(
    names: list[str], scaled: list[int], scale: int, fact: list[int], sizes: list[int]
) -> list[dict[str, Any]]:
    count = len(names)
    assert len(scaled) == len(sizes) == 1 << count and len(fact) == count + 1
    rows: list[dict[str, Any]] = []
    for first in range(count):
        for second in range(first + 1, count):
            one, two = 1 << first, 1 << second
            total = 0
            for mask in range(len(scaled)):
                if mask & (one | two):
                    continue
                weight = fact[sizes[mask]] * fact[count - sizes[mask] - 2]
                joint = scaled[mask | one | two] - scaled[mask | one] - scaled[mask | two] + scaled[mask]
                total += weight * joint
            rows.append({"seats": [names[first], names[second]], "index": total / (fact[count - 1] * scale)})
    assert len(rows) == count * (count - 1) // 2
    return rows


def render_shapley_section(report: dict[str, Any]) -> str:
    entries = [(key, report["values"][key]) for key in report.get("keys", ())]
    solved = [(key, entry) for key, entry in entries if entry["status"] == "ok"]
    if not solved:
        return ""
    null, required = report["null_policy"], 1 << report["seat_count"]
    seat_rows = [
        [key, seat, *(number(entry[field][seat], signed=True) for field in ("solo", "values", "last"))]
        for key, entry in solved
        for seat in report["seats"]
    ]
    total_rows = [
        [
            key,
            number(entry["baseline"]),
            number(entry["grand"]),
            *(number(entry[field], signed=True) for field in ("total_gain", "solo_sum", "synergy")),
            number(entry["coordination_tax"]),
            entry["harmful_joins"],
            entry["best_roster"],
        ]
        for key, entry in solved
    ]
    header = ["key", f"all {null}", f"all {ORACLE}", "gain", "alone sum", "synergy", "tax", "harmful joins"]
    lines = [
        f"Shapley attribution: the exact value of each seat over the {required} rosters of {ORACLE} and {null} seats",
        table(["key", "seat", "alone", "shapley", "last"], seat_rows, right=range(2, 5)),
        "",
        f"Shapley totals: synergy is the gain minus the sum of the gains of each seat alone; "
        f"tax is the best roster minus all {ORACLE}",
        table([*header, "best roster"], total_rows, right=range(1, 8)),
    ]
    skipped = [
        f"{key} ({entry['status']}, {entry['present']} of {entry['required']} rosters)"
        for key, entry in entries
        if entry["status"] != "ok"
    ]
    if skipped:
        lines.append(f"Shapley not computed: {', '.join(skipped)}")
    return "\n".join(lines)
