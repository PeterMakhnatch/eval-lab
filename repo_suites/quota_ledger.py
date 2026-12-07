from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_ENTRIES = 200_000
MAX_LEDGER_LINES = 400_000
MAX_LEDGER_BYTES = 64 << 20
MAX_LINE_BYTES = 1 << 16
MAX_REJECTED_LISTED = 64
MAX_BUCKETS = 1024
MAX_WEIGHTS = 64
MAX_NAME_CHARS = 200
MAX_TOKENS = 10**12
MAX_TIMESTAMP = 1e12
MAX_CREDITS = 1e15
MAX_WEIGHT = 1e6
HOUR = 3600.0
DEFAULT_MODEL = "unspecified"
LEDGER_KEYS = frozenset(("ts", "model", "tokens_in", "tokens_out", "id", "credits"))
_RUNS_SQL = ("SELECT run_key, tokens_in, tokens_out, COALESCE((SELECT MAX(ts) FROM events "
             "WHERE events.run_key = runs.run_key), ingested_at) FROM runs ORDER BY run_key LIMIT ?")
_SEATS_SQL = ("SELECT seats.run_key, seats.seat, seats.model, seats.tokens_in, seats.tokens_out "
              "FROM seats JOIN runs USING(run_key) ORDER BY seats.run_key, seats.seat LIMIT ?")
Weights = tuple[float, float]


class Entry(NamedTuple):
    ts: float
    key: str
    model: str
    tokens_in: int
    tokens_out: int
    credits: float | None


Charged = tuple[Entry, float]


@dataclass
class Ledger:
    entries: dict[str, Entry] = field(default_factory=dict)
    rejected: list[dict[str, str]] = field(default_factory=list)
    rejected_count: int = 0
    duplicates: int = 0
    sources: dict[str, int] = field(default_factory=dict)

    def reject(self, source: str, at: str, reason: str) -> None:
        self.rejected_count += 1
        if len(self.rejected) < MAX_REJECTED_LISTED:
            self.rejected.append({"source": source, "at": at, "reason": reason})

    def add(self, source: str, at: str, entry: Entry) -> None:
        known = self.entries.get(entry.key)
        if known == entry:
            self.duplicates += 1
        elif known is not None:
            self.reject(source, at, "conflicting duplicate id; the first record is kept")
        elif len(self.entries) >= MAX_ENTRIES:
            raise ValueError(f"ledger exceeds {MAX_ENTRIES} entries")
        else:
            self.entries[entry.key] = entry
            self.sources[source] = self.sources.get(source, 0) + 1


def _count(value: Any) -> bool:
    return type(value) is int and 0 <= value <= MAX_TOKENS


def _amount(value: Any, limit: float) -> bool:
    return type(value) in (int, float) and 0 <= value <= limit


def _name(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_NAME_CHARS


def _ledger_entry(raw: bytes, number: int) -> Entry:
    if len(raw) > MAX_LINE_BYTES:
        raise ValueError(f"line exceeds {MAX_LINE_BYTES} bytes")
    try:
        row = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid JSON") from exc
    if not isinstance(row, dict):
        raise ValueError("line is not a JSON object")
    model, ident, explicit = row.get("model", DEFAULT_MODEL), row.get("id", "-"), row.get("credits", 0)
    checks = (
        (row.keys() <= LEDGER_KEYS, "unknown keys"),
        (_amount(row.get("ts"), MAX_TIMESTAMP), "ts must be a finite nonnegative number"),
        (_count(row.get("tokens_in")) and _count(row.get("tokens_out")), "tokens_in and tokens_out must be nonnegative integers"),
        (_name(model), "model must be a nonempty string"),
        (_name(ident), "id must be a nonempty string"),
        (_amount(explicit, MAX_CREDITS), "credits must be a finite nonnegative number"),
    )
    for passed, reason in checks:
        if not passed:
            raise ValueError(reason)
    key = f"id:{ident}" if "id" in row else f"line:{number}"
    credits = float(explicit) if "credits" in row else None
    return Entry(float(row["ts"]), key, model, row["tokens_in"], row["tokens_out"], credits)


def _load_ledger(ledger: Ledger, path: Path) -> None:
    if path.stat().st_size > MAX_LEDGER_BYTES:
        raise ValueError(f"ledger file exceeds {MAX_LEDGER_BYTES} bytes")
    with path.open("rb") as handle:
        for number, raw in enumerate(handle, 1):
            if number > MAX_LEDGER_LINES:
                raise ValueError(f"ledger file exceeds {MAX_LEDGER_LINES} lines")
            if not raw.strip():
                continue
            try:
                entry = _ledger_entry(raw.rstrip(b"\r\n"), number)
            except ValueError as exc:
                ledger.reject("ledger", f"line {number}", str(exc))
            else:
                ledger.add("ledger", f"line {number}", entry)


def _db_entry(ledger: Ledger, at: Sequence[str], ts: float, model: Any, tokens_in: Any, tokens_out: Any) -> None:
    if not (_count(tokens_in) and _count(tokens_out)):
        ledger.reject("db", "/".join(at), "token counts are missing or invalid")
        return
    name = model if _name(model) else DEFAULT_MODEL
    ledger.add("db", "/".join(at), Entry(float(ts), "db:" + canon(list(at)), name, tokens_in, tokens_out, None))


def _run_entries(ledger: Ledger, run: Sequence[Any], seats: Sequence[Sequence[Any]]) -> None:
    key, tokens_in, tokens_out, ts = run
    name = str(key)
    if not _amount(ts, MAX_TIMESTAMP):
        ledger.reject("db", name, "run has no valid timestamp")
        return
    if all(seat[2] is None and seat[3] is None for seat in seats):
        models = {seat[1] for seat in seats if _name(seat[1])}
        model = models.pop() if len(models) == 1 else DEFAULT_MODEL
        _db_entry(ledger, (name,), ts, model, tokens_in, tokens_out)
        return
    for seat, model, seat_in, seat_out in seats:
        _db_entry(ledger, (name, str(seat)), ts, model, seat_in, seat_out)


def _load_db(ledger: Ledger, db_path: Path) -> None:
    if not db_path.is_file():
        raise ValueError(f"database does not exist or is not a file: {db_path}")
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        runs = conn.execute(_RUNS_SQL, (MAX_ENTRIES + 1,)).fetchall()
        seat_rows = conn.execute(_SEATS_SQL, (MAX_ENTRIES + 1,)).fetchall()
    if len(runs) > MAX_ENTRIES or len(seat_rows) > MAX_ENTRIES:
        raise ValueError(f"database exceeds {MAX_ENTRIES} runs or seats")
    seats: dict[Any, list[Sequence[Any]]] = {}
    for key, *rest in seat_rows:
        seats.setdefault(key, []).append(rest)
    for run in runs:
        _run_entries(ledger, run, seats.get(run[0], ()))


def _credits(entry: Entry, default: Weights, weights: Mapping[str, Weights]) -> float:
    if entry.credits is not None:
        return entry.credits
    weight_in, weight_out = weights.get(entry.model, default)
    return entry.tokens_in * weight_in + entry.tokens_out * weight_out


def _totals(rows: Sequence[Charged]) -> dict[str, Any]:
    tokens_in = sum(entry.tokens_in for entry, _ in rows)
    tokens_out = sum(entry.tokens_out for entry, _ in rows)
    return {"entries": len(rows), "tokens_in": tokens_in, "tokens_out": tokens_out,
            "tokens_total": tokens_in + tokens_out, "credits": math.fsum(cost for _, cost in rows)}


def _window(args: argparse.Namespace, now: float) -> tuple[str, float, float | None]:
    span, anchor = args.window_hours * HOUR, args.reset_anchor
    if anchor is None:
        return "rolling", now - span, None
    if anchor > now:
        raise ValueError("--reset-anchor must not be later than now (default: latest ledger timestamp)")
    start = anchor + math.floor((now - anchor) / span) * span
    if start > now:
        start -= span
    if start + span <= now:
        start += span
    assert start <= now < start + span, (start, now, span)
    return "fixed", start, start + span


def _buckets(rows: Sequence[Charged], start: float, now: float, size: float) -> list[dict[str, Any]]:
    count = max(1, math.ceil((now - start) / size))
    if count > MAX_BUCKETS:
        raise ValueError(f"the window needs {count} buckets; the limit is {MAX_BUCKETS}")
    groups: list[list[Charged]] = [[] for _ in range(count)]
    for row in rows:
        index = min(int((row[0].ts - start) // size), count - 1)
        assert index >= 0, (row[0].ts, start)
        groups[index].append(row)
    return [{"index": index, "start": start + index * size, **_totals(group)} for index, group in enumerate(groups)]


def _models(rows: Sequence[Charged], total: float) -> list[dict[str, Any]]:
    groups: dict[str, list[Charged]] = {}
    for row in rows:
        groups.setdefault(row[0].model, []).append(row)
    table: list[dict[str, Any]] = [{"model": model, **_totals(group)} for model, group in groups.items()]
    for item in table:
        item["credit_share"] = item["credits"] / total if total > 0 else 0.0
    return sorted(table, key=lambda item: (-item["credits"], item["model"]))


def _hours(amount: float, rate: float) -> float | None:
    if amount == 0:
        return 0.0
    return amount / rate if rate > 0 else None


def _quota(args: argparse.Namespace, used: float, rate: float, to_reset: float | None) -> dict[str, Any] | None:
    limit = args.quota
    if limit is None:
        return None
    assert limit > 0 and 0 < args.gate <= 1 and used >= 0 and rate >= 0
    gate_credits = args.gate * limit
    sustainable = limit / args.window_hours
    to_exhaustion = _hours(max(limit - used, 0.0), rate)
    projected = rate > sustainable if to_reset is None else to_exhaustion is not None and to_exhaustion < to_reset
    return {
        "limit": limit, "used": used, "remaining": max(limit - used, 0.0), "used_fraction": used / limit,
        "gate_fraction": args.gate, "gate_credits": gate_credits, "gate_breached": used >= gate_credits,
        "exhausted": used >= limit, "sustainable_credits_per_hour": sustainable, "burn_ratio": rate / sustainable,
        "hours_to_gate": _hours(max(gate_credits - used, 0.0), rate), "hours_to_exhaustion": to_exhaustion,
        "hours_to_reset": to_reset, "exhaustion_projected": projected,
    }


def _findings(counts: Mapping[str, Any], quota: Mapping[str, Any] | None, rate: float) -> list[dict[str, str]]:
    found: dict[str, str] = {}
    if counts["rejected"]:
        found["rejected_usage"] = f"{counts['rejected']} usage records were rejected; their usage is unknown, not zero"
    if counts["after_now"]:
        found["usage_after_now"] = f"{counts['after_now']} entries are later than now and are not counted"
    if quota is not None and quota["exhausted"]:
        found["quota_exhausted"] = f"window usage {quota['used']:g} reached the quota {quota['limit']:g}"
    elif quota is not None:
        if quota["gate_breached"]:
            found["gate_breached"] = f"window usage is {quota['used_fraction']:.1%} of the quota; the gate is {quota['gate_fraction']:.1%}"
        if quota["exhaustion_projected"]:
            reset = quota["hours_to_reset"]
            basis = "above the sustainable rate" if reset is None else f"before the reset in {reset:.2f} h"
            found["exhaustion_projected"] = (f"burn rate {rate:g} credits/h uses the remaining quota in "
                                             f"{quota['hours_to_exhaustion']:.2f} h, {basis}")
    return [{"code": code, "detail": found[code]} for code in sorted(found)]


def analyze(ledger: Ledger, args: argparse.Namespace) -> dict[str, Any]:
    pairs = args.weight or ()
    weights = dict(pairs)
    if len(pairs) > MAX_WEIGHTS or len(weights) != len(pairs):
        raise ValueError(f"--weight accepts at most {MAX_WEIGHTS} models, each of them once")
    assert len(ledger.entries) <= MAX_ENTRIES and len(ledger.rejected) <= MAX_REJECTED_LISTED
    kept = [entry for entry in ledger.entries.values() if entry.model.startswith(args.model_prefix)]
    latest = max((entry.ts for entry in kept), default=args.reset_anchor or 0.0)
    now = latest if args.now is None else args.now
    mode, start, reset_at = _window(args, now)
    charged = [(entry, _credits(entry, args.default_weight, weights)) for entry in kept if entry.ts <= now]
    window = [row for row in charged if row[0].ts > start or (mode == "fixed" and row[0].ts == start)]
    used = _totals(window)
    burn_seconds = args.burn_minutes * 60.0
    burn = _totals([row for row in charged if row[0].ts > now - burn_seconds])
    burn["lookback_seconds"] = burn_seconds
    burn["credits_per_hour"] = rate = burn["credits"] / (burn_seconds / HOUR)
    burn["tokens_per_hour"] = burn["tokens_total"] / (burn_seconds / HOUR)
    quota = _quota(args, used["credits"], rate, None if reset_at is None else (reset_at - now) / HOUR)
    counts = {"total": len(kept), "in_window": len(window), "after_now": len(kept) - len(charged),
              "filtered": len(ledger.entries) - len(kept), "duplicates": ledger.duplicates,
              "rejected": ledger.rejected_count, "sources": dict(sorted(ledger.sources.items()))}
    findings = _findings(counts, quota, rate)
    return {
        "schema": SCHEMA, "ok": not findings, "mode": mode, "now": now, "window_start": start,
        "window_seconds": args.window_hours * HOUR, "reset_at": reset_at, "entries": counts,
        "ledger": _totals(charged), "window": used, "burn": burn, "quota": quota,
        "models": _models(window, used["credits"]), "rejected": list(ledger.rejected), "findings": findings,
        "buckets": _buckets(window, start, now, args.bucket_minutes * 60.0),
    }


def build_report(args: argparse.Namespace) -> dict[str, Any]:
    if args.db is None and args.ledger is None:
        raise ValueError("expected --db or --ledger")
    ledger = Ledger()
    if args.db is not None:
        _load_db(ledger, args.db)
    if args.ledger is not None:
        _load_ledger(ledger, args.ledger)
    return analyze(ledger, args)


def _pairs(row: Mapping[str, Any], keys: Iterable[str] | None = None) -> str:
    return " ".join(f"{key}={json.dumps(row[key]) if isinstance(row[key], str) else row[key]}" for key in keys or row)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [_pairs(report, ("schema", "ok", "mode", "now", "window_start", "window_seconds", "reset_at"))]
    lines.extend(f"{name} {_pairs(report[name])}" for name in ("entries", "ledger", "window", "burn", "quota") if report[name] is not None)
    lines.extend(f"model {_pairs(row)}" for row in report["models"])
    lines.extend(f"bucket {_pairs(row)}" for row in report["buckets"] if row["entries"])
    lines.extend(f"rejected {_pairs(row)}" for row in report["rejected"])
    lines.extend(f"finding={row['code']} {row['detail']}" for row in report["findings"])
    return "\n".join(lines)


def _bounded(low: float, high: float) -> Callable[[str], float]:
    def parse(raw: str) -> float:
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be a number from {low:g} to {high:g}")
        return value
    return parse


def _weights(raw: str) -> Weights:
    try:
        values = [float(part) for part in raw.split(":")]
    except ValueError:
        values = []
    if len(values) != 2 or not all(0 <= value <= MAX_WEIGHT for value in values):
        raise argparse.ArgumentTypeError(f"expected IN:OUT credits per token from 0 to {MAX_WEIGHT:g}")
    return values[0], values[1]


def _model_weights(raw: str) -> tuple[str, Weights]:
    model, separator, pair = raw.rpartition("=")
    if not separator or not _name(model):
        raise argparse.ArgumentTypeError("expected MODEL=IN:OUT")
    return model, _weights(pair)


def build_parser() -> argparse.ArgumentParser:
    description = "Report subscription credit burn rate and token use from a run warehouse or a JSONL ledger."
    parser = argparse.ArgumentParser(prog="python -m repo_suites.quota_ledger", description=description)
    minutes, stamp = _bounded(1 / 60, 527_040), _bounded(0, MAX_TIMESTAMP)
    parser.add_argument("--db", type=Path, help="run warehouse; uses seat token counts, else run token counts")
    parser.add_argument("--ledger", type=Path, help="JSONL lines: ts, tokens_in, tokens_out; optional model, id, credits")
    parser.add_argument("--quota", type=_bounded(1e-9, MAX_CREDITS), help="credits allowed in 1 window")
    parser.add_argument("--window-hours", type=_bounded(1 / 60, 8784), default=5.0)
    parser.add_argument("--reset-anchor", type=stamp, help="epoch seconds of a known reset; uses fixed, not rolling, windows")
    parser.add_argument("--now", type=stamp, help="epoch seconds (default: latest ledger timestamp)")
    parser.add_argument("--burn-minutes", type=minutes, default=60.0, help="burn-rate lookback")
    parser.add_argument("--bucket-minutes", type=minutes, default=60.0)
    parser.add_argument("--gate", type=_bounded(0.01, 1), default=0.9, help="quota fraction that is a finding")
    parser.add_argument("--default-weight", type=_weights, default=(1.0, 1.0), metavar="IN:OUT", help="credits per input and output token")
    parser.add_argument("--weight", type=_model_weights, action="append", metavar="MODEL=IN:OUT")
    parser.add_argument("--model-prefix", default="", help="count only models with this prefix")
    parser.add_argument("--strict", action="store_true", help="exit 1 when the report has findings")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            if args.out.exists() and any(args.out.samefile(source) for source in (args.db, args.ledger) if source):
                raise ValueError("--out must not overwrite an input")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(text, end="")
    return int(args.strict and not report["ok"])


_DST_ROW = b'{"ts":1,"tokens_in":1,"tokens_out":1'
_DST_FAULTS: tuple[tuple[bytes, str], ...] = (
    (b"{", "invalid JSON"), (b"\xff\xfe\x00", "invalid JSON"), (b"[" * 50_000, "invalid JSON"),
    (b"[1,2]", "not a JSON object"), (b"x" * (MAX_LINE_BYTES + 1), "exceeds"),
    (_DST_ROW + b',"cost":2}', "unknown keys"), (_DST_ROW + b',"model":""}', "model must"),
    (_DST_ROW + b',"id":7}', "id must"), (_DST_ROW + b',"credits":-1}', "credits must"),
    (_DST_ROW + b',"credits":null}', "credits must"), (b'{"ts":NaN,"tokens_in":1,"tokens_out":1}', "ts must"),
    (b'{"ts":1e400,"tokens_in":1,"tokens_out":1}', "ts must"), (b'{"ts":true,"tokens_in":1,"tokens_out":1}', "ts must"),
    (b'{"ts":1,"tokens_in":-1,"tokens_out":1}', "tokens_in"), (b'{"ts":1,"tokens_in":1.5,"tokens_out":1}', "tokens_in"),
    (b'{"ts":1,"tokens_in":1}', "tokens_in"),
)


def _line(ts: float, tokens_in: int, tokens_out: int, **extra: Any) -> bytes:
    return canon({"ts": ts, "tokens_in": tokens_in, "tokens_out": tokens_out, **extra}).encode("utf-8")


def _report(*argv: str | Path | float) -> dict[str, Any]:
    return build_report(build_parser().parse_args([str(item) for item in argv]))


def _codes(report: Mapping[str, Any]) -> list[str]:
    return [item["code"] for item in report["findings"]]


def _run(*argv: str | Path) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main([str(item) for item in argv])
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_rolling(root: Path, base: float) -> tuple[str | Path, ...]:
    path = root / "quota.jsonl"
    path.write_bytes(b"\n".join((
        _line(base - 6 * HOUR, 1000, 100, model="m-a"), _line(base - 4 * HOUR, 2000, 200, model="m-a"),
        _line(base - 0.5 * HOUR, 4000, 500, model="m-b"), _line(base, 1000, 0, model="m-b", credits=250),
    )) + b"\n")
    flags = ("--ledger", path, "--quota", "10000", "--weight", "m-a=1:5")
    report = _report(*flags)
    quota = report["quota"]
    assert report["mode"] == "rolling" and report["now"] == base and report["reset_at"] is None
    assert report["ledger"]["credits"] == 9250.0 and report["window"]["credits"] == 7750.0
    assert report["window"]["tokens_in"] == 7000 and report["window"]["tokens_out"] == 700
    assert report["burn"]["credits_per_hour"] == 4750.0 and report["burn"]["tokens_per_hour"] == 5500.0
    assert [row["credits"] for row in report["buckets"]] == [0.0, 3000.0, 0.0, 0.0, 4750.0]
    assert [(row["model"], row["credits"]) for row in report["models"]] == [("m-b", 4750.0), ("m-a", 3000.0)]
    assert quota["used_fraction"] == 0.775 and quota["remaining"] == 2250.0 and not quota["gate_breached"]
    assert quota["sustainable_credits_per_hour"] == 2000.0 and quota["burn_ratio"] == 2.375
    assert quota["hours_to_exhaustion"] == 2250 / 4750 and quota["hours_to_gate"] == 1250 / 4750
    assert quota["hours_to_reset"] is None and _codes(report) == ["exhaustion_projected"]
    earlier = _report(*flags, "--now", base - HOUR)
    assert earlier["entries"]["after_now"] == 2 and earlier["window"]["credits"] == 3000.0
    assert earlier["burn"]["credits_per_hour"] == 0.0 and earlier["quota"]["hours_to_exhaustion"] is None
    scoped = _report("--ledger", path, "--model-prefix", "m-b")
    assert scoped["ok"] and scoped["quota"] is None and scoped["entries"]["filtered"] == 2 and scoped["window"]["credits"] == 4750.0
    idle = _report(*flags, "--now", base - HOUR, "--quota", 3000)["quota"]
    assert idle["exhausted"] and idle["hours_to_exhaustion"] == idle["hours_to_gate"] == 0.0 and _codes(earlier) == ["usage_after_now"]
    assert _codes(_report(*flags, "--quota", 8000)) == ["exhaustion_projected", "gate_breached"]
    spent = _report(*flags, "--quota", 7000)
    assert _codes(spent) == ["quota_exhausted"] and spent["quota"]["hours_to_exhaustion"] == 0.0
    report = _report(*flags, "--reset-anchor", base - 12 * HOUR)
    assert report["mode"] == "fixed" and report["window_start"] == base - 2 * HOUR
    assert report["reset_at"] == base + 3 * HOUR and report["window"]["credits"] == 4750.0
    assert report["quota"]["hours_to_reset"] == 3.0 and len(report["buckets"]) == 2
    assert report["quota"]["hours_to_exhaustion"] == 5250 / 4750 and _codes(report) == ["exhaustion_projected"]
    roomy = _report(*flags, "--reset-anchor", base - 12 * HOUR, "--quota", 100000)
    assert roomy["ok"] and roomy["quota"]["hours_to_exhaustion"] == 95250 / 4750 > 3
    inclusive = _report(*flags, "--now", base - 1.5 * HOUR, "--reset-anchor", base - 6 * HOUR)
    assert inclusive["window_start"] == base - 6 * HOUR and inclusive["window"]["credits"] == 4500.0
    assert inclusive["quota"]["hours_to_reset"] == 0.5 and inclusive["entries"]["after_now"] == 2
    return flags


def _dst_faults(root: Path, seed: int) -> str:
    rng = random.Random(seed)
    base = 2_000_000.0
    offsets = [(index * 977) % (8 * 3600) for index in range(40)]
    clean = [_line(base - offset, 100 + 37 * index, 11 * index, model=f"m-{index % 3}", id=f"e{index}")
             for index, offset in enumerate(offsets)]
    path = root / f"faults-{seed}.jsonl"
    flags = ("--ledger", path, "--quota", "1000000")
    path.write_bytes(b"\n".join(clean) + b"\n")
    reference = _report(*flags)
    in_window = [index for index, offset in enumerate(offsets) if offset < 5 * 3600]
    assert reference["ok"] and reference["entries"]["sources"] == {"ledger": 40}
    assert reference["ledger"]["tokens_in"] == sum(100 + 37 * index for index in range(40))
    assert reference["window"]["credits"] == float(sum(100 + 48 * index for index in in_window))
    lines = [*clean, *rng.sample(clean, 3), b"", b"  \r"]
    rng.shuffle(lines)
    for fault, _ in _DST_FAULTS:
        lines.insert(rng.randrange(len(lines) + 1), fault)
    lines.extend((_line(base, 9, 9, model="m-0", id="e0"), clean[5][:20]))
    path.write_bytes(b"\n".join(lines))
    expected = {f"line {number}": reason for number, line in enumerate(lines, 1) for fault, reason in _DST_FAULTS if line == fault}
    expected[f"line {len(lines) - 1}"] = "conflicting duplicate id"
    expected[f"line {len(lines)}"] = "invalid JSON"
    report = _report(*flags)
    got = {item["at"]: item["reason"] for item in report["rejected"]}
    assert got.keys() == expected.keys() and all(expected[at] in got[at] for at in got), (got, expected)
    assert report["entries"]["rejected"] == len(_DST_FAULTS) + 2 and report["entries"]["duplicates"] == 3
    stable = ("mode", "now", "window_start", "ledger", "window", "burn", "quota", "models", "buckets")
    assert _codes(report) == ["rejected_usage"] and all(report[key] == reference[key] for key in stable)
    assert _run(*flags, "--json")[0] == 0 and _run(*flags, "--json", "--strict")[0] == 1
    return canon({key: report[key] for key in stable})


def _dst_db(root: Path, seed: int) -> str:
    rng = random.Random(seed)
    base = 3_000_000.0
    missing = "token counts are missing or invalid"
    runs: list[tuple[Any, ...]] = [
        ("seated", 999, 999, base), ("runlevel", 300, 30, base - 50), ("mixed", 10, 1, base - 60),
        ("partial", 0, 0, base - 70), ("pending", None, None, base - 80), ("timeless", 7, 7, None),
        ("corrupt", -5, 1, base - 90), ("textual", "many", 1, base - 95),
    ]
    seats: list[tuple[Any, ...]] = [
        ("seated", "a", "m-a", 100, 10), ("seated", "b", "m-b", 200, 20), ("runlevel", "a", "m-a", None, None),
        ("runlevel", "b", "m-a", None, None), ("mixed", "a", "m-a", None, None), ("mixed", "b", "m-b", None, None),
        ("partial", "a", None, 5, 5), ("partial", "b", "m-b", 5, None), ("orphan", "a", "m-a", 1, 1),
    ]
    rng.shuffle(runs)
    rng.shuffle(seats)
    db = root / f"ledger-{seed}.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT OR REPLACE INTO runs(run_key,tokens_in,tokens_out,ingested_at) VALUES (?,?,?,?)", runs)
        conn.executemany("INSERT OR REPLACE INTO seats(run_key,seat,model,tokens_in,tokens_out) VALUES (?,?,?,?,?)", seats)
        events = (("seated", 1, base - 300), ("seated", 2, base - 100))
        conn.executemany("INSERT OR REPLACE INTO events(run_key,seq,ts) VALUES (?,?,?)", events)
    before = db.read_bytes()
    report = _report("--db", db)
    assert report["now"] == base - 50 and report["entries"]["sources"] == {"db": 5} and _codes(report) == ["rejected_usage"]
    assert report["window"] == {"entries": 5, "tokens_in": 615, "tokens_out": 66, "tokens_total": 681, "credits": 681.0}
    assert [(row["model"], row["credits"]) for row in report["models"]] == [("m-a", 440.0), ("m-b", 220.0), (DEFAULT_MODEL, 21.0)]
    assert {item["at"]: item["reason"] for item in report["rejected"]} == {
        "partial/b": missing, "pending": missing, "corrupt": missing, "textual": missing, "timeless": "run has no valid timestamp"}
    extra = root / "extra.jsonl"
    extra.write_bytes(_line(base, 19, 0, model="m-b") + b"\n")
    both = _report("--db", db, "--ledger", extra)
    assert both["entries"]["sources"] == {"db": 5, "ledger": 1} and both["window"]["credits"] == 700.0
    assert both["now"] == base and db.read_bytes() == before
    return canon(report)


def _dst_cli(root: Path, base: tuple[str | Path, ...]) -> None:
    noisy = root / "noisy.jsonl"
    noisy.write_bytes(b"{\n" * (MAX_REJECTED_LISTED + 5))
    report = _report("--ledger", noisy)
    assert report["entries"]["rejected"] == MAX_REJECTED_LISTED + 5 and len(report["rejected"]) == MAX_REJECTED_LISTED
    assert report["entries"]["total"] == 0 and report["now"] == 0.0 and report["window"]["credits"] == 0.0
    garbage, bare = root / "garbage.db", root / "bare.db"
    garbage.write_bytes(b"not a database " * 64)
    with closing(sqlite3.connect(bare)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS other(value)")
    for db in (garbage, bare, root / "missing.db", root):
        code, output, errors = _run("--db", db)
        assert code == 2 and output == "" and "error:" in errors, db
    assert not (root / "missing.db").exists()
    code, output, errors = _run("--help")
    assert code == 0 and "--quota" in output and "--reset-anchor" in output and errors == ""
    code, output, errors = _run(*base, "--json")
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    assert json.loads(output) == _report(*base)
    assert _run(*base, "--json", "--strict") == (1, output, "")
    target = root / "nested" / "quota.json"
    assert _run(*base, "--json", "--out", target) == (0, "", "")
    assert target.read_text(encoding="utf-8") == output
    code, text, errors = _run(*base)
    assert code == 0 and errors == "" and "finding=exhaustion_projected" in text
    assert 'model="m-b" entries=2' in text and "bucket index=4" in text and "quota limit=10000.0" in text
    ledger = Path(base[1])
    before = ledger.read_bytes()
    bad: list[tuple[str | Path, ...]] = [
        (), ("--ledger", root / "missing.jsonl"), ("--ledger", root), (*base, "--out", ledger),
        (*base, "--weight", "m-a=2:2"), (*base, "--weight", "m-b"), (*base, "--weight", "=1:1"),
        (*base, "--default-weight", "1:nan"), (*base, "--default-weight", "1"),
        (*base, "--reset-anchor", "1000001"), (*base, "--bucket-minutes", "0.1"),
        (*base, "--gate", "1.5"), (*base, "--now", "-1"), (*base, "--now"),
    ]
    numeric = ("--quota", "--window-hours", "--burn-minutes", "--bucket-minutes", "--gate")
    bad.extend((*base, option, value) for option in numeric for value in ("0", "-1", "nan", "inf", "x"))
    for argv in bad:
        code, output, errors = _run(*argv)
        assert code == 2 and output == "" and "error:" in errors, argv
    assert ledger.read_bytes() == before


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    flags = _dst_rolling(root, 1_000_000.0)
    assert len({_dst_faults(root, seed) for seed in range(20261206, 20261210)}) == 1
    assert len({_dst_db(root, seed) for seed in range(20261206, 20261210)}) == 1
    _dst_cli(root, flags)
    args = build_parser().parse_args(())
    assert args.db is None and args.ledger is None and args.out is None and args.quota is None
    assert not args.strict and not args.json and args.window_hours == 5.0 and args.gate == 0.9


if __name__ == "__main__":
    raise SystemExit(main())
