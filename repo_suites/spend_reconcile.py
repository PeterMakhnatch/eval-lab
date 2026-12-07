from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from decimal import Decimal, InvalidOperation
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_SEATS = 100_000
MAX_PROVIDER_RECORDS = 1_000_000
MAX_PROVIDER_BYTES = 256 * 1024 * 1024
MAX_PRICES = 256
DEFAULT_TOLERANCE_PCT = 1.0
DEFAULT_TOLERANCE_TOKENS = 0
MILLION = Decimal(1_000_000)
MICRO_USD = Decimal("0.000001")
STATUSES = ("match", "undercount", "overcount", "unmetered", "unreported", "model_mismatch")
FAIL_STATUSES = frozenset(("undercount", "unmetered", "model_mismatch"))
DST_SEEDS = (20261206, 20261207, 20261208, 20261209)
DST_MODELS = ("m-small", "m-large")
DST_FAULTS = (
    ("meter_drop_in", "undercount"), ("meter_drop_out", "undercount"), ("meter_inflate", "overcount"),
    ("jitter", "match"), ("provider_lost", "unreported"), ("seat_unmetered", "unmetered"),
    ("model_swap", "model_mismatch"),
)
METERED_SQL = (
    "SELECT runs.run_key, runs.label, seats.seat, seats.model, seats.tokens_in, seats.tokens_out "
    "FROM seats JOIN runs USING(run_key) WHERE ? IS NULL OR runs.label = ? "
    "ORDER BY runs.run_key, seats.seat LIMIT ?"
)

Key = tuple[str, str]


class Price(NamedTuple):
    input_per_mtok: Decimal
    output_per_mtok: Decimal


class MeteredSeat(NamedTuple):
    run_key: str
    label: str
    seat: str
    model: str
    tokens_in: int
    tokens_out: int


class ProviderRecord(NamedTuple):
    run: str
    seat: str
    model: str
    tokens_in: int
    tokens_out: int


class ProviderTotal(NamedTuple):
    models: tuple[str, ...]
    tokens_in: int
    tokens_out: int
    usd: Decimal | None
    records: int


def _tolerance_pct(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number from 0 to 100") from exc
    if not math.isfinite(value) or not 0 <= value <= 100:
        raise argparse.ArgumentTypeError("must be a finite number from 0 to 100")
    return value


def _tolerance_tokens(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a nonnegative integer") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return value


def _price(raw: str) -> tuple[str, Price]:
    model, equals, rates = raw.partition("=")
    rate_in, colon, rate_out = rates.partition(":")
    message = "expected MODEL=IN:OUT with finite nonnegative USD per million tokens"
    if not model or not equals or not colon:
        raise argparse.ArgumentTypeError(message)
    try:
        values = (Decimal(rate_in), Decimal(rate_out))
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not all(value.is_finite() and value >= 0 for value in values):
        raise argparse.ArgumentTypeError(message)
    return model, Price(*values)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.spend_reconcile",
        description="Reconcile metered seat token spend in a run warehouse against provider-reported usage.",
    )
    parser.add_argument("--db", required=True, type=Path, help="run warehouse with metered seat tokens")
    parser.add_argument("--provider", required=True, type=Path, help="provider usage as JSON array or JSONL")
    parser.add_argument("--label", help="reconcile only runs with this label")
    parser.add_argument("--tolerance-pct", type=_tolerance_pct, default=DEFAULT_TOLERANCE_PCT)
    parser.add_argument("--tolerance-tokens", type=_tolerance_tokens, default=DEFAULT_TOLERANCE_TOKENS)
    parser.add_argument("--price", type=_price, action="append", default=[], help="MODEL=IN:OUT USD per Mtok")
    parser.add_argument("--strict", action="store_true", help="exit 1 on undercount, unmetered, or model mismatch")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _count(value: Any, field: str, where: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{where}: {field} must be a nonnegative integer")
    return value


def _text(value: Any, field: str, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where}: {field} must be a nonempty string")
    return value


def _provider_record(item: Any, index: int) -> ProviderRecord:
    where = f"provider record {index}"
    if not isinstance(item, dict):
        raise ValueError(f"{where}: expected an object")
    return ProviderRecord(
        _text(item.get("run"), "run", where), _text(item.get("seat"), "seat", where),
        _text(item.get("model"), "model", where), _count(item.get("tokens_in"), "tokens_in", where),
        _count(item.get("tokens_out"), "tokens_out", where),
    )


def load_provider(path: Path) -> list[ProviderRecord]:
    if not path.is_file():
        raise ValueError(f"provider usage file does not exist: {path}")
    if path.stat().st_size > MAX_PROVIDER_BYTES:
        raise ValueError(f"provider usage file exceeds {MAX_PROVIDER_BYTES} bytes")
    text = path.read_text(encoding="utf-8")
    if text.lstrip().startswith("["):
        items = json.loads(text)
        assert isinstance(items, list)
    else:
        lines = text.splitlines()
        if len(lines) > MAX_PROVIDER_RECORDS:
            raise ValueError(f"provider usage exceeds {MAX_PROVIDER_RECORDS} records")
        items = [json.loads(line) for line in lines if line.strip()]
    if len(items) > MAX_PROVIDER_RECORDS:
        raise ValueError(f"provider usage exceeds {MAX_PROVIDER_RECORDS} records")
    return [_provider_record(item, index) for index, item in enumerate(items)]


def load_metered(db_path: Path, label: str | None = None) -> list[MeteredSeat]:
    if not db_path.is_file():
        raise ValueError(f"database does not exist or is not a file: {db_path}")
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(METERED_SQL, (label, label, MAX_SEATS + 1)).fetchall()
    if len(rows) > MAX_SEATS:
        raise ValueError(f"warehouse exceeds {MAX_SEATS} seats")
    seats = []
    for run_key, run_label, seat, model, tokens_in, tokens_out in rows:
        where = f"metered seat {run_key}/{seat}"
        seats.append(MeteredSeat(
            _text(run_key, "run_key", where), run_label if isinstance(run_label, str) else "",
            _text(seat, "seat", where), model if isinstance(model, str) else "",
            _count(tokens_in, "tokens_in", where), _count(tokens_out, "tokens_out", where),
        ))
    return seats


def _cost(price: Price | None, tokens_in: int, tokens_out: int) -> Decimal | None:
    if price is None:
        return None
    return (tokens_in * price.input_per_mtok + tokens_out * price.output_per_mtok) / MILLION


def _usd(value: Decimal | None) -> float | None:
    return None if value is None else float(value.quantize(MICRO_USD))


def _allowance(count: int, pct: float, tokens: int) -> int:
    assert count >= 0 and 0 <= pct <= 100 and tokens >= 0
    return max(tokens, math.ceil(Decimal(count) * Decimal(repr(pct)) / 100))


def _index_metered(metered: Sequence[MeteredSeat]) -> tuple[dict[Key, MeteredSeat], dict[str, set[str]]]:
    assert len(metered) <= MAX_SEATS
    by_key: dict[Key, MeteredSeat] = {}
    labels: dict[str, set[str]] = {}
    for seat in metered:
        key = (seat.run_key, seat.seat)
        if key in by_key:
            raise ValueError(f"duplicate metered seat: {seat.run_key}/{seat.seat}")
        by_key[key] = seat
        if seat.label:
            labels.setdefault(seat.label, set()).add(seat.run_key)
    return by_key, labels


def _resolve_run(run: str, run_keys: set[str], labels: Mapping[str, set[str]]) -> str:
    if run in run_keys:
        return run
    owners = labels.get(run, set())
    if len(owners) > 1:
        raise ValueError(f"provider run label is ambiguous across {len(owners)} runs: {run}")
    return next(iter(owners)) if owners else run


def _aggregate(
    records: Sequence[ProviderRecord], run_keys: set[str], labels: Mapping[str, set[str]],
    prices: Mapping[str, Price], unpriced: set[str],
) -> dict[Key, ProviderTotal]:
    assert len(records) <= MAX_PROVIDER_RECORDS
    totals: dict[Key, ProviderTotal] = {}
    for record in records:
        key = (_resolve_run(record.run, run_keys, labels), record.seat)
        price = prices.get(record.model)
        if price is None:
            unpriced.add(record.model)
        cost = _cost(price, record.tokens_in, record.tokens_out)
        old = totals.get(key, ProviderTotal((), 0, 0, Decimal(0), 0))
        usd = None if old.usd is None or cost is None else old.usd + cost
        totals[key] = ProviderTotal(
            tuple(sorted({*old.models, record.model})), old.tokens_in + record.tokens_in,
            old.tokens_out + record.tokens_out, usd, old.records + 1,
        )
    return totals


def _status(seat: MeteredSeat | None, total: ProviderTotal | None, allowances: tuple[int, int]) -> str:
    if seat is None:
        return "unmetered"
    if total is None:
        return "unreported"
    if seat.model and total.models != (seat.model,):
        return "model_mismatch"
    deltas = (total.tokens_in - seat.tokens_in, total.tokens_out - seat.tokens_out)
    if any(delta > allowed for delta, allowed in zip(deltas, allowances, strict=True)):
        return "undercount"
    if any(-delta > allowed for delta, allowed in zip(deltas, allowances, strict=True)):
        return "overcount"
    return "match"


def _row(
    key: Key, seat: MeteredSeat | None, total: ProviderTotal | None, pct: float, tokens: int,
    prices: Mapping[str, Price], unpriced: set[str],
) -> tuple[dict[str, Any], Decimal | None, Decimal | None]:
    provider_in = total.tokens_in if total else 0
    provider_out = total.tokens_out if total else 0
    allowances = (_allowance(provider_in, pct, tokens), _allowance(provider_out, pct, tokens))
    metered_usd = None
    metered = None
    if seat is not None:
        price = prices.get(seat.model)
        if price is None:
            unpriced.add(seat.model)
        metered_usd = _cost(price, seat.tokens_in, seat.tokens_out)
        metered = {"model": seat.model, "tokens_in": seat.tokens_in, "tokens_out": seat.tokens_out,
                   "usd": _usd(metered_usd)}
    provider = None if total is None else {
        "models": list(total.models), "tokens_in": total.tokens_in, "tokens_out": total.tokens_out,
        "usd": _usd(total.usd), "records": total.records,
    }
    row = {
        "run_key": key[0], "label": seat.label if seat else None, "seat": key[1],
        "status": _status(seat, total, allowances), "metered": metered, "provider": provider,
        "delta_in": provider_in - (seat.tokens_in if seat else 0),
        "delta_out": provider_out - (seat.tokens_out if seat else 0),
        "allowance_in": allowances[0], "allowance_out": allowances[1],
    }
    return row, metered_usd, total.usd if total else None


def _summary(rows: Sequence[Mapping[str, Any]], costs: Sequence[tuple[Decimal | None, Decimal | None]]) -> dict[str, Any]:
    assert len(rows) == len(costs)
    totals = {"metered_tokens_in": 0, "metered_tokens_out": 0, "provider_tokens_in": 0,
              "provider_tokens_out": 0, "undercount_tokens": 0}
    spend = {"metered": Decimal(0), "provider": Decimal(0), "undercount": Decimal(0)}
    for row, (metered_usd, provider_usd) in zip(rows, costs, strict=True):
        for side in ("metered", "provider"):
            part = row[side] or {"tokens_in": 0, "tokens_out": 0}
            totals[f"{side}_tokens_in"] += part["tokens_in"]
            totals[f"{side}_tokens_out"] += part["tokens_out"]
        spend["metered"] += metered_usd or 0
        spend["provider"] += provider_usd or 0
        if row["status"] in ("undercount", "unmetered"):
            totals["undercount_tokens"] += max(0, row["delta_in"]) + max(0, row["delta_out"])
            if provider_usd is not None:
                spend["undercount"] += max(Decimal(0), provider_usd - (metered_usd or 0))
    return {**totals, **{f"{name}_usd": _usd(value) for name, value in spend.items()}}


def reconcile(
    metered: Sequence[MeteredSeat], records: Sequence[ProviderRecord],
    tolerance_pct: float = DEFAULT_TOLERANCE_PCT, tolerance_tokens: int = DEFAULT_TOLERANCE_TOKENS,
    prices: Mapping[str, Price] | None = None,
) -> dict[str, Any]:
    assert math.isfinite(tolerance_pct) and 0 <= tolerance_pct <= 100 and tolerance_tokens >= 0
    prices = prices or {}
    assert len(prices) <= MAX_PRICES
    by_key, labels = _index_metered(metered)
    unpriced: set[str] = set()
    totals = _aggregate(records, {key[0] for key in by_key}, labels, prices, unpriced)
    keys = sorted({*by_key, *totals})
    assert len(keys) <= MAX_SEATS + MAX_PROVIDER_RECORDS
    built = [_row(key, by_key.get(key), totals.get(key), tolerance_pct, tolerance_tokens, prices, unpriced)
             for key in keys]
    rows = [row for row, _, _ in built]
    counts = {status: sum(row["status"] == status for row in rows) for status in STATUSES}
    assert sum(counts.values()) == len(rows)
    return {
        "schema": SCHEMA, "tolerance_pct": tolerance_pct, "tolerance_tokens": tolerance_tokens,
        "ok": not any(counts[status] for status in FAIL_STATUSES), "counts": counts,
        "totals": _summary(rows, [(metered_usd, provider_usd) for _, metered_usd, provider_usd in built]),
        "unpriced_models": sorted(model for model in unpriced if model) if prices else [],
        "rows": rows,
    }


def _price_map(pairs: Sequence[tuple[str, Price]]) -> dict[str, Price]:
    if len(pairs) > MAX_PRICES:
        raise ValueError(f"at most {MAX_PRICES} --price entries")
    prices = dict(pairs)
    if len(prices) != len(pairs):
        raise ValueError("duplicate --price model")
    return prices


def reconcile_files(
    db_path: Path, provider_path: Path, label: str | None = None,
    tolerance_pct: float = DEFAULT_TOLERANCE_PCT, tolerance_tokens: int = DEFAULT_TOLERANCE_TOKENS,
    prices: Mapping[str, Price] | None = None,
) -> dict[str, Any]:
    metered = load_metered(db_path, label)
    records = load_provider(provider_path)
    if label is not None:
        run_keys = {seat.run_key for seat in metered}
        records = [record for record in records if record.run == label or record.run in run_keys]
    return reconcile(metered, records, tolerance_pct, tolerance_tokens, prices)


def format_text(report: Mapping[str, Any]) -> str:
    counts = " ".join(f"{status}={report['counts'][status]}" for status in STATUSES)
    totals = report["totals"]
    lines = [
        f"schema={report['schema']} ok={report['ok']} rows={len(report['rows'])} {counts}",
        f"undercount_tokens={totals['undercount_tokens']} metered_usd={totals['metered_usd']} "
        f"provider_usd={totals['provider_usd']} undercount_usd={totals['undercount_usd']} "
        f"unpriced={','.join(report['unpriced_models']) or 'none'}",
    ]
    lines.extend(
        f"run={row['run_key']} seat={row['seat']} status={row['status']} "
        f"delta_in={row['delta_in']} delta_out={row['delta_out']}"
        for row in report["rows"]
    )
    return "\n".join(lines)


def _execute(args: argparse.Namespace) -> int:
    if args.out is not None and args.out.resolve() in (args.db.resolve(), args.provider.resolve()):
        raise ValueError("--out must not overwrite an input file")
    report = reconcile_files(
        args.db, args.provider, args.label, args.tolerance_pct, args.tolerance_tokens, _price_map(args.price)
    )
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(" ".join(str(exc).splitlines()))
    raise AssertionError("unreachable")


def _dst_parts(rng: random.Random, total: int, count: int) -> list[int]:
    assert 0 < count <= 8
    bounds = [0, *sorted(rng.randint(0, total) for _ in range(count - 1)), total]
    return [bounds[index + 1] - bounds[index] for index in range(count)]


def _dst_world(seed: int) -> tuple[list[MeteredSeat], list[ProviderRecord]]:
    rng = random.Random(seed)
    metered: list[MeteredSeat] = []
    records: list[ProviderRecord] = []
    for run_index in range(rng.randint(3, 6)):
        run_key, label = f"rk{seed}-{run_index:02d}", f"run-{run_index:02d}"
        for seat_index in range(rng.randint(2, 4)):
            seat, model = f"seat-{seat_index}", rng.choice(DST_MODELS)
            tokens_in, tokens_out = rng.randint(2_000, 90_000), rng.randint(200, 9_000)
            metered.append(MeteredSeat(run_key, label, seat, model, tokens_in, tokens_out))
            count = rng.randint(1, 4)
            parts = zip(_dst_parts(rng, tokens_in, count), _dst_parts(rng, tokens_out, count), strict=True)
            records.extend(ProviderRecord(rng.choice((run_key, label)), seat, model, part_in, part_out)
                           for part_in, part_out in parts)
    rng.shuffle(records)
    return metered, records


def _dst_fault(
    fault: str, metered: list[MeteredSeat], records: list[ProviderRecord], rng: random.Random
) -> tuple[list[MeteredSeat], list[ProviderRecord], Key]:
    index = rng.randrange(len(metered))
    target = metered[index]
    mine = [record.run in (target.run_key, target.label) and record.seat == target.seat for record in records]
    slack_in = _allowance(target.tokens_in, DEFAULT_TOLERANCE_PCT, DEFAULT_TOLERANCE_TOKENS)
    slack_out = _allowance(target.tokens_out, DEFAULT_TOLERANCE_PCT, DEFAULT_TOLERANCE_TOKENS)
    changed = {
        "meter_drop_in": target._replace(tokens_in=target.tokens_in - slack_in - 1),
        "meter_drop_out": target._replace(tokens_out=target.tokens_out - slack_out - 1),
        "meter_inflate": target._replace(tokens_in=target.tokens_in + slack_in + 1),
        "jitter": target._replace(tokens_in=target.tokens_in - slack_in),
    }
    seats = [*metered[:index], changed.get(fault, target), *metered[index + 1:]]
    other = DST_MODELS[1 - DST_MODELS.index(target.model)]
    if fault == "provider_lost":
        return seats, [record for record, owned in zip(records, mine, strict=True) if not owned], (target.run_key, target.seat)
    if fault == "seat_unmetered":
        ghost = ProviderRecord(target.label, "seat-ghost", target.model, 500, 50)
        return seats, [*records, ghost], (target.run_key, "seat-ghost")
    if fault == "model_swap":
        records = [record._replace(model=other) if owned else record for record, owned in zip(records, mine, strict=True)]
    return seats, records, (target.run_key, target.seat)


def _dst_faults(seed: int, metered: list[MeteredSeat], records: list[ProviderRecord], prices: dict[str, Price]) -> None:
    rng = random.Random(seed ^ 0x5EED)
    for fault, expected in DST_FAULTS:
        seats, faulty, key = _dst_fault(fault, metered, records, rng)
        report = reconcile(seats, faulty, prices=prices)
        statuses = {(row["run_key"], row["seat"]): row["status"] for row in report["rows"]}
        assert statuses.pop(key) == expected, (seed, fault, key)
        assert set(statuses.values()) <= {"match"}, (seed, fault)
        assert report["ok"] == (expected not in FAIL_STATUSES), (seed, fault)
        assert report["counts"][expected] == 1 or expected == "match"
        undercount = report["totals"]["undercount_tokens"]
        assert (undercount > 0) == (expected in ("undercount", "unmetered")), (seed, fault)
        if expected in ("undercount", "unmetered"):
            assert report["totals"]["undercount_usd"] > 0, (seed, fault)


def _dst_clean(seed: int, metered: list[MeteredSeat], records: list[ProviderRecord], prices: dict[str, Price]) -> str:
    report = reconcile(metered, records, prices=prices)
    assert report["ok"] and report["counts"]["match"] == len(metered) == len(report["rows"])
    totals = report["totals"]
    assert totals["metered_tokens_in"] == totals["provider_tokens_in"] == sum(seat.tokens_in for seat in metered)
    assert totals["metered_usd"] == totals["provider_usd"] and totals["undercount_usd"] == 0
    assert totals["undercount_tokens"] == 0 and report["unpriced_models"] == []
    shuffled = list(records)
    random.Random(seed).shuffle(shuffled)
    rendered = canon(report)
    assert canon(reconcile(list(reversed(metered)), shuffled, prices=prices)) == rendered
    unpriced = reconcile(metered, records, prices={DST_MODELS[0]: prices[DST_MODELS[0]]})
    assert unpriced["unpriced_models"] == [DST_MODELS[1]] or DST_MODELS[1] not in {s.model for s in metered}
    loose = reconcile(metered, records, tolerance_tokens=10**9)
    assert loose["ok"] and loose["totals"]["metered_usd"] == 0 and loose["unpriced_models"] == []
    return rendered


def _dst_write(root: Path, metered: Sequence[MeteredSeat], records: Sequence[ProviderRecord], array: bool) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    db, provider = root / "warehouse.db", root / ("usage.json" if array else "usage.jsonl")
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT INTO runs(run_key,label) VALUES (?,?)",
                         sorted({(seat.run_key, seat.label) for seat in metered}))
        conn.executemany("INSERT INTO seats(run_key,seat,model,tokens_in,tokens_out) VALUES (?,?,?,?,?)",
                         [(s.run_key, s.seat, s.model, s.tokens_in, s.tokens_out) for s in metered])
    items = [record._asdict() for record in records]
    text = canon(items) if array else "".join(canon(item) + "\n" for item in items)
    provider.write_text(text, encoding="utf-8")
    return db, provider


def _dst_files(seed: int, root: Path, metered: list[MeteredSeat], records: list[ProviderRecord],
               prices: dict[str, Price], rendered: str) -> tuple[Path, Path]:
    db, provider = _dst_write(root, metered, records, seed % 2 == 1)
    assert canon(reconcile_files(db, provider, prices=prices)) == rendered
    label = metered[0].label
    narrowed = reconcile_files(db, provider, label=label)
    assert narrowed["ok"] and {row["label"] for row in narrowed["rows"]} == {label}
    return db, provider


def _dst_malformed(root: Path, metered: list[MeteredSeat]) -> None:
    good = {"run": "r", "seat": "s", "model": "m", "tokens_in": 1, "tokens_out": 1}
    for bad in (None, [], {**good, "tokens_in": -1}, {**good, "tokens_out": True}, {**good, "run": ""},
                {key: value for key, value in good.items() if key != "model"}, {**good, "tokens_in": 1.5}):
        try:
            _provider_record(bad, 0)
        except ValueError:
            continue
        raise AssertionError(f"accepted malformed provider record: {bad}")
    twin = metered[0]._replace(run_key="rk-twin")
    for args in (([*metered, twin], [ProviderRecord(twin.label, twin.seat, twin.model, 1, 1)]),
                 ([*metered, metered[0]], [])):
        try:
            reconcile(*args)
        except ValueError:
            continue
        raise AssertionError("accepted an ambiguous or duplicate metered seat")
    broken = root / "broken.jsonl"
    broken.write_text('{"run": "r"\n', encoding="utf-8")
    for path in (broken, root / "absent.jsonl"):
        try:
            load_provider(path)
        except ValueError:
            continue
        raise AssertionError(f"accepted unreadable provider usage: {path}")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, db: Path, provider: Path, faulty: tuple[Path, Path]) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and "--tolerance-pct" in output and "--strict" in output and errors == ""
    base = ["--db", str(db), "--provider", str(provider), "--price", "m-small=0.15:0.60", "--price", "m-large=3:15"]
    code, output, errors = _capture(lambda: main([*base, "--json", "--strict"]))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["ok"]
    target = root / "nested" / "reconcile.json"
    code, output, errors = _capture(lambda: main([*base, "--json", "--out", str(target)]))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _capture(lambda: main(base))
    assert code == 0 and output.startswith("schema=1 ok=True") and "status=match" in output
    bad = ["--db", str(faulty[0]), "--provider", str(faulty[1])]
    code, output, _ = _capture(lambda: main([*bad, "--strict"]))
    assert code == 1 and "status=undercount" in output
    code, output, _ = _capture(lambda: main([*bad, "--tolerance-pct", "100", "--strict"]))
    assert code == 0 and "status=undercount" not in output
    code, _, _ = _capture(lambda: main(bad))
    assert code == 0
    before = db.read_bytes()
    for argv in ([*base, "--tolerance-pct", "nan"], [*base, "--tolerance-pct", "101"],
                 [*base, "--tolerance-tokens", "-1"], [*base, "--price", "m=1"], [*base, "--price", "m=x:1"],
                 [*base, "--price", "m-small=1:1"], [*base, "--out", str(db)],
                 ["--db", str(root / "missing.db"), "--provider", str(provider)], ["--provider", str(provider)]):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    assert db.read_bytes() == before and not (root / "missing.db").exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    prices = {DST_MODELS[0]: Price(Decimal("0.15"), Decimal("0.60")), DST_MODELS[1]: Price(Decimal(3), Decimal(15))}
    files: tuple[Path, Path] | None = None
    for seed in DST_SEEDS:
        metered, records = _dst_world(seed)
        assert _dst_world(seed) == (metered, records)
        rendered = _dst_clean(seed, metered, records, prices)
        _dst_faults(seed, metered, records, prices)
        files = _dst_files(seed, root / f"seed-{seed}", metered, records, prices, rendered)
        _dst_malformed(root / f"seed-{seed}", metered)
    assert files is not None
    metered, records = _dst_world(DST_SEEDS[0])
    seats, _, _ = _dst_fault("meter_drop_in", metered, records, random.Random(DST_SEEDS[0]))
    _dst_cli(root, files[0], files[1], _dst_write(root / "faulty", seats, records, False))
    args = build_parser().parse_args(["--db", "d", "--provider", "p"])
    assert args.tolerance_pct == DEFAULT_TOLERANCE_PCT and args.tolerance_tokens == DEFAULT_TOLERANCE_TOKENS
    assert args.price == [] and args.label is None and not args.strict and not args.json and args.out is None


if __name__ == "__main__":
    raise SystemExit(main())
