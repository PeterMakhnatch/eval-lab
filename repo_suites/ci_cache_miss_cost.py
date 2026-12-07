from __future__ import annotations

import argparse
import json
import random
import tempfile
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

SCHEMA = 1
DEFAULT_MIN_MISSES = 2
MAX_FILE_BYTES = 64 << 20
MAX_LINE_BYTES = 64 << 10
MAX_EVENTS = 200_000
MAX_SCOPES = 64
MAX_TEXT_CHARS = 1024
MAX_MS = (1 << 63) - 1
COMMON = ("id", "kind", "repo", "version", "key", "at_ms", "result")
FIELDS = {
    "save": frozenset((*COMMON, "scope")),
    "restore": frozenset((*COMMON, "readable_scopes")),
}
RESULTS = {"save": ("saved", "failed"), "restore": ("miss", "hit", "skipped")}

DESCRIPTION = """\
Rank repeated CI dependency-cache misses by summed measured install time.

EVENTS is UTF-8 JSONL, one event per line, in any order. Each event needs a unique
id and the exact cache identity (repo, version, key). Use a common clock in ms.
  save:    at_ms = save completion; scope; result = saved or failed
  restore: at_ms = attempt start; readable_scopes; result = miss, hit or skipped
           install_ms = measured dependency-install duration, not job duration
Ids, identities and scopes are nonempty strings. readable_scopes is an explicit
list of distinct scopes the restore can read (possibly empty). Times are
nonnegative integers. Omit install_ms or use null if no measurement exists.

Only misses strictly after a successful save of the exact identity in a readable
scope count. File order and install completion time do not establish eligibility.
Missing measurements count toward --min-misses but contribute no time. A measured
zero is valid. Fully unmeasured groups count toward --strict but are not ranked.
Ties sort by repo, version and key. Totals describe observed time, not predicted savings.
"""

EPILOG = """\
example events.jsonl:
  {"id":"s1","kind":"save","repo":"a/b","version":"v1","key":"npm","at_ms":1000,"scope":"main","result":"saved"}
  {"id":"r1","kind":"restore","repo":"a/b","version":"v1","key":"npm","at_ms":2000,"readable_scopes":["main"],"result":"miss","install_ms":42000}
  {"id":"r2","kind":"restore","repo":"a/b","version":"v1","key":"npm","at_ms":3000,"readable_scopes":["main"],"result":"miss"}
run: python -m repo_suites.ci_cache_miss_cost events.jsonl --strict --json --out report.json
"""


type Identity = tuple[str, str, str]
type Earliest = dict[tuple[str, str, str, str], int]


class Miss(NamedTuple):
    identity: Identity
    at_ms: int
    scopes: tuple[str, ...]
    install_ms: int | None


@dataclass(slots=True)
class InstallCost:
    misses: int = 0
    measured: int = 0
    total_ms: int = 0


class RankedKey(TypedDict):
    repo: str
    version: str
    key: str
    misses: int
    measured_misses: int
    total_install_ms: int


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def _no_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_TEXT_CHARS:
        raise ValueError(f"{name} must be a nonempty string of at most {MAX_TEXT_CHARS} characters")
    if not value.isascii():
        value.encode("utf-8")
    return value


def _millis(value: object, name: str) -> int:
    if type(value) is not int or not 0 <= value <= MAX_MS:
        raise ValueError(f"{name} must be an integer from 0 to {MAX_MS}")
    return value


def _scopes(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or len(raw) > MAX_SCOPES:
        raise ValueError(f"readable_scopes must be an array of at most {MAX_SCOPES} scopes")
    scopes = tuple(_text(item, "readable_scopes") for item in raw)
    if len(set(scopes)) != len(scopes):
        raise ValueError("readable_scopes must not repeat a scope")
    return scopes


def _check_record(record: Any) -> str:
    if not isinstance(record, dict):
        raise ValueError("event must be a JSON object")
    kind = record.get("kind")
    if not isinstance(kind, str) or kind not in FIELDS:
        raise ValueError("kind must be 'save' or 'restore'")
    fields = record.keys()
    required = FIELDS[kind]
    allowed = required if kind == "save" else required | {"install_ms"}
    if not required <= fields <= allowed:
        raise ValueError(f"{kind}: missing {sorted(required - fields)}, unexpected {sorted(fields - allowed)}")
    if record["result"] not in RESULTS[kind]:
        raise ValueError(f"result must be one of {', '.join(RESULTS[kind])}")
    return kind


def _parse_line(raw: bytes) -> dict[str, Any]:
    try:
        record = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constant
        )
    except (UnicodeDecodeError, RecursionError) as exc:
        raise ValueError(f"not valid UTF-8 JSON: {type(exc).__name__}") from None
    kind = _check_record(record)
    for name in ("id", "repo", "version", "key"):
        _text(record[name], name)
    _millis(record["at_ms"], "at_ms")
    if kind == "save":
        _text(record["scope"], "scope")
    else:
        record["readable_scopes"] = _scopes(record["readable_scopes"])
        if record.get("install_ms") is not None:
            _millis(record["install_ms"], "install_ms")
    return record


def _read_lines(path: Path) -> Iterator[tuple[int, bytes]]:
    if not path.is_file():
        raise ValueError(f"expected a regular events file: {path}")
    total = 0
    with path.open("rb") as handle:
        for number in range(1, MAX_EVENTS + 2):
            raw = handle.readline(MAX_LINE_BYTES + 1)
            if not raw:
                return
            if number > MAX_EVENTS:
                raise ValueError(f"more than {MAX_EVENTS} events")
            if len(raw) > MAX_LINE_BYTES:
                raise ValueError(f"line {number} exceeds {MAX_LINE_BYTES} bytes")
            total += len(raw)
            if total > MAX_FILE_BYTES:
                raise ValueError(f"events file exceeds {MAX_FILE_BYTES} bytes")
            yield number, raw


def _load_events(path: Path) -> tuple[Earliest, list[Miss]]:
    earliest: Earliest = {}
    misses: list[Miss] = []
    seen: set[str] = set()
    for number, raw in _read_lines(path):
        try:
            record = _parse_line(raw)
            if record["id"] in seen:
                raise ValueError(f"duplicate event id {record['id']!r}")
        except ValueError as exc:
            raise ValueError(f"{path}: line {number}: {exc}") from None
        seen.add(record["id"])
        identity = (record["repo"], record["version"], record["key"])
        if record["kind"] == "save" and record["result"] == "saved":
            slot = (*identity, record["scope"])
            earliest[slot] = min(earliest.get(slot, record["at_ms"]), record["at_ms"])
        elif record["kind"] == "restore" and record["result"] == "miss":
            misses.append(Miss(identity, record["at_ms"], record["readable_scopes"], record.get("install_ms")))
    return earliest, misses


def build_report(path: Path, min_misses: int = DEFAULT_MIN_MISSES) -> dict[str, Any]:
    if min_misses < 1:
        raise ValueError("min_misses must be positive")
    earliest, misses = _load_events(path)
    groups: defaultdict[Identity, InstallCost] = defaultdict(InstallCost)
    eligible = unmeasured = 0
    for miss in misses:
        if not any(earliest.get((*miss.identity, scope), MAX_MS) < miss.at_ms for scope in miss.scopes):
            continue
        eligible += 1
        cost = groups[miss.identity]
        cost.misses += 1
        if miss.install_ms is None:
            unmeasured += 1
        else:
            cost.measured += 1
            cost.total_ms += miss.install_ms
    ranked: list[RankedKey] = []
    repeated = 0
    for (repo, version, key), cost in groups.items():
        if cost.misses < min_misses:
            continue
        repeated += 1
        if cost.measured:
            ranked.append(RankedKey(
                repo=repo, version=version, key=key, misses=cost.misses,
                measured_misses=cost.measured, total_install_ms=cost.total_ms,
            ))
    ranked.sort(key=lambda row: (-row["total_install_ms"], row["repo"], row["version"], row["key"]))
    assert 0 <= unmeasured <= eligible <= len(misses) and len(ranked) <= repeated
    return {
        "schema": SCHEMA, "min_misses": min_misses, "eligible_misses": eligible,
        "unmatched_misses": len(misses) - eligible, "unmeasured_misses": unmeasured,
        "repeated_keys": repeated, "ranked": ranked,
    }


def _min_misses(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.ci_cache_miss_cost",
        description=DESCRIPTION,
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("events", type=Path, metavar="EVENTS", help="JSONL cache events file")
    parser.add_argument(
        "--min-misses", type=_min_misses, default=DEFAULT_MIN_MISSES, metavar="N",
        help=f"eligible misses a key needs to be repeated (default {DEFAULT_MIN_MISSES})",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 for repeated keys, even if unmeasured")
    parser.add_argument("--out", type=Path, metavar="PATH", help="also write the report to PATH")
    return parser


def _format_text(report: dict[str, Any]) -> str:
    lines = [
        f"Eligible misses: {report['eligible_misses']} ({report['unmeasured_misses']} unmeasured); "
        f"unmatched misses: {report['unmatched_misses']}; repeated keys: {report['repeated_keys']}",
        "install_ms\tmeasured/misses\trepo\tversion\tkey",
    ]
    for row in report["ranked"]:
        identity = "\t".join(canon(row[field]) for field in ("repo", "version", "key"))
        lines.append(f"{row['total_install_ms']}\t{row['measured_misses']}/{row['misses']}\t{identity}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.events, args.min_misses)
        text = canon(report) if args.json else _format_text(report)
        if args.out is not None:
            if args.out.exists() and args.out.samefile(args.events):
                raise ValueError("--out must not overwrite the events file")
            args.out.write_text(text + "\n", encoding="utf-8")
        print(text)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(args.strict and report["repeated_keys"] > 0)


def _dst_group(key: str, installs: Sequence[int | None]) -> list[dict[str, Any]]:
    identity = {"repo": "a/b", "version": "v1", "key": key}
    events: list[dict[str, Any]] = [
        dict(identity, id=f"{key}-save", kind="save", result="saved", scope="main", at_ms=20)
    ]
    for n, duration in enumerate(installs):
        events.append(dict(identity, id=f"{key}-{n}", kind="restore", result="miss", at_ms=21 + n,
                           readable_scopes=["branch", "main"], install_ms=duration))
    return events


def _dst_capture(*argv: str) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_write(path: Path, events: Sequence[dict[str, Any]]) -> None:
    path.write_text("".join(canon(event) + "\n" for event in events), encoding="utf-8")


def _dst_ranking(path: Path) -> None:
    unknown = _dst_group("unknown", [None, None])
    del unknown[1]["install_ms"]
    events = (_dst_group("slow", [97, 3]) + _dst_group("fast", [2, 1, 0])
              + _dst_group("tie", [100, None]) + _dst_group("zero", [0, None])
              + unknown + _dst_group("once", [200]))
    _dst_write(path, events)
    target = path.with_suffix(".report")
    code, text, err = _dst_capture(str(path), "--json", "--strict", "--out", str(target))
    assert (code, err) == (1, "") and text == target.read_text(encoding="utf-8")
    report = json.loads(text)
    assert text == canon(report) + "\n" and report["repeated_keys"] == 5
    assert report["eligible_misses"] == 12 and report["unmeasured_misses"] == 4
    assert [(r["key"], r["misses"], r["measured_misses"], r["total_install_ms"]) for r in report["ranked"]] == [
        ("slow", 2, 2, 100), ("tie", 2, 1, 100), ("fast", 3, 3, 3), ("zero", 2, 1, 0)
    ]
    code, table, err = _dst_capture(str(path), "--min-misses", "3")
    assert (code, err) == (0, "") and '3\t3/3\t"a/b"\t"v1"\t"fast"' in table and '"slow"' not in table
    assert _dst_capture(str(path), "--min-misses", "4", "--strict")[0] == 0
    _dst_write(path, unknown)
    code, text, _ = _dst_capture(str(path), "--strict", "--json")
    assert code == 1 and not json.loads(text)["ranked"]


def _dst_matching(path: Path) -> None:
    save, miss = _dst_group("npm", [17])
    faults = [
        {"at_ms": 19}, {"at_ms": 20}, {"repo": "other/repo"}, {"version": "v2"},
        {"key": "npm-linux"}, {"key": "np"}, {"readable_scopes": []},
        {"readable_scopes": ["topic"]}, {"readable_scopes": ["MAIN"]},
    ]
    events = [save, miss, save | {"id": "later", "at_ms": 50},
              save | {"id": "failed", "scope": "topic", "result": "failed"},
              save | {"id": "branch-save", "scope": "branch"},
              miss | {"id": "fallback", "readable_scopes": ["topic", "main"], "install_ms": 5},
              miss | {"id": "hit", "result": "hit"}, miss | {"id": "skip", "result": "skipped"}]
    events.extend(miss | patch | {"id": f"fault-{n}"} for n, patch in enumerate(faults))
    for seed in range(8):
        _dst_write(path, random.Random(seed).sample(events, len(events)))
        report = build_report(path, 1)
        assert report["eligible_misses"] == 2 and report["unmatched_misses"] == len(faults), seed
        assert report["ranked"] == [dict(repo="a/b", version="v1", key="npm", misses=2,
                                         measured_misses=2, total_install_ms=22)], seed


def _dst_faults(path: Path) -> None:
    save, miss = _dst_group("npm", [9])
    prefix = (canon(save) + "\n").encode()
    target = path.with_suffix(".out")
    target.write_bytes(b"previous")
    invalid = [
        b"not-json", b"\xff", b"[]", b"x" * (MAX_LINE_BYTES + 1),
        canon(miss).replace('"kind":', '"kind":"save","kind":').encode(),
        canon(save).encode(), *(canon(miss | fault).encode() for fault in (
            {"kind": []}, {"id": ""}, {"result": "saved"}, {"readable_scopes": "main"},
            {"readable_scopes": [1]}, {"at_ms": True}, {"at_ms": -1}, {"install_ms": 1.5},
        )),
    ]
    for raw in invalid:
        path.write_bytes(prefix + raw)
        code, out, err = _dst_capture(str(path), "--json", "--out", str(target))
        assert (code, out) == (2, "") and "line 2" in err and target.read_bytes() == b"previous"
    path.write_bytes(prefix)
    assert _dst_capture(str(path), "--out", str(path))[0] == 2 and path.read_bytes() == prefix
    assert _dst_capture(str(path), "--min-misses", "0")[0] == 2
    assert _dst_capture(str(path.with_suffix(".missing")))[0] == 2
    code, help_text, err = _dst_capture("--help")
    assert (code, err) == (0, "") and "readable_scopes" in help_text


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        path = Path(raw) / "events.jsonl"
        _dst_ranking(path)
        _dst_matching(path)
        _dst_faults(path)


if __name__ == "__main__":
    raise SystemExit(main())
