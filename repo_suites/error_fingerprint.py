from __future__ import annotations

import argparse
import json
import random
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import harbor_import, tool_usage, trace_audit
from .rt_common import canon, sha256_text

SCHEMA = 1
FINGERPRINT_VERSION = "repo-suites-error-fingerprint/1"
FINGERPRINT_CHARS = 16
MAX_RUNS = tool_usage.MAX_RUNS
MAX_CLUSTERS = 4096
MAX_CLUSTER_TOOLS = 32
MAX_TOP = 256
MAX_COUNT = trace_audit.MAX_RECORDS
MAX_ERROR_CHARS = 16_000
MAX_ERROR_LINES = 400
MAX_TEMPLATE_CHARS = 160
DEFAULT_TOP = 10
DEFAULT_MIN_COUNT = 1
DEFAULT_SORT = "frequency"
DEFAULT_LIMITS = {"max_count": 20, "max_wasted_turns": 5}
SORT_ORDERS = {"frequency": ("count", "seat_count", "wasted_turns"), "seats": ("seat_count", "count", "wasted_turns"),
               "wasted": ("wasted_turns", "count", "seat_count")}
NO_OUTPUT = "(no output)"
OTHER = "(other)"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PREFIX_RE = re.compile(r"^E\s{2,}")
EXCEPTION_RE = re.compile(
    r"^(?:[A-Za-z_]\w*\.)*[A-Z]\w*(?:Error|Exception|Exit|Interrupt|Failure|Warning)(?::|$)"
)
SIGNAL_RE = re.compile(
    r"\b(?:error|fatal|fail(?:ed|ure)?|denied|refused|rejected|cannot|can't|unable|not found"
    r"|no such|invalid|unknown|timed out|timeout|panic|abort(?:ed)?|conflict|traceback|exception"
    r"|exit (?:code|status) [1-9])",
    re.IGNORECASE,
)
MASK_RE = re.compile(
    r"(?P<keep>\b(?:exit (?:code|status)|status(?: code)?|errno|signal|http(?: error)?)[ :=]{0,3}\d{1,3}\b)"
    r"|(?P<ts>\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|(?<![\w:.])\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?)"
    r"|(?P<uuid>\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b)"
    r"|(?P<url>\b[a-z][a-z0-9+.-]{1,15}://[^\s'\"<>)\]]+)"
    r"|(?P<path>(?<![\w.<>-])(?:~|\.{1,2})?(?:/[\w.@+~-]+)+/?)"
    r"|(?P<n>\b0x[0-9a-f]+\b|\b[0-9a-f]{7,}\b|(?<![\w.])\d+(?:\.\d+)*)",
    re.IGNORECASE,
)
DST_SEEDS = 16
DST_FAMILIES = 6
DST_POOL = (("shell", "pytest -q"), ("shell", "rg needle src"), ("edit", "apply_patch"))
DST_NOISE = ("{not json", "[1, 2]", "",
             '{"isError":true,"result":"ValueError: orphan","toolCallId":"orphan","type":"tool_execution_end"}')
_capture = tool_usage._capture
Event = tuple[str, str, str, bool]
Streams = dict[tuple[str, str], list[Event]]
Loaded = tuple[Path, str, str, Mapping[tuple[str, str], Sequence[Event]]]


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    assert 0 <= low <= high

    def parse(raw: str) -> int:
        if not (raw.isascii() and raw.isdigit() and len(raw) <= 12 and low <= int(raw) <= high):
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}")
        return int(raw)

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.error_fingerprint",
                                     description="Cluster tool-call errors across runs by a stable fingerprint.")
    parser.add_argument("paths", nargs="+", type=Path, help="run directories or directories of runs")
    parser.add_argument("--seat", help="cluster only errors of this seat")
    parser.add_argument("--tool", help="cluster only errors of this tool")
    parser.add_argument("--sort", choices=tuple(SORT_ORDERS), default=DEFAULT_SORT, help="first ranking key")
    parser.add_argument("--top", type=_bounded_int(1, MAX_TOP), default=DEFAULT_TOP)
    limit = _bounded_int(0, MAX_COUNT)
    parser.add_argument("--min-count", type=_bounded_int(1, MAX_COUNT), default=DEFAULT_MIN_COUNT,
                        help="hide clusters with fewer errors")
    parser.add_argument("--max-count", type=limit, default=DEFAULT_LIMITS["max_count"],
                        help="largest error count of 1 cluster that is not a breach")
    parser.add_argument("--max-wasted-turns", type=limit, default=DEFAULT_LIMITS["max_wasted_turns"],
                        help="largest wasted turn count of 1 cluster that is not a breach")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a cluster breaches a limit")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def signature(text: str) -> str:
    assert isinstance(text, str)
    half = MAX_ERROR_CHARS // 2
    clipped = text if len(text) <= MAX_ERROR_CHARS else f"{text[:half]}\n{text[len(text) - half:]}"
    raw = ANSI_RE.sub("", clipped).splitlines()
    if len(raw) > MAX_ERROR_LINES:
        raw = raw[: MAX_ERROR_LINES // 2] + raw[len(raw) - MAX_ERROR_LINES // 2:]
    lines = [line for line in (PREFIX_RE.sub("", item.strip()) for item in raw) if line]
    typed = [line for line in lines if EXCEPTION_RE.match(line)]
    if typed:
        return typed[-1]
    return next((line for line in lines if SIGNAL_RE.search(line)), lines[0] if lines else NO_OUTPUT)


def _mask(match: re.Match[str]) -> str:
    kind = match.lastgroup
    assert kind is not None
    return match.group(0).lower() if kind == "keep" else f"<{kind}>"


def template(line: str) -> str:
    assert isinstance(line, str) and len(line) <= MAX_ERROR_CHARS + 1
    shape = " ".join(MASK_RE.sub(_mask, line).split())[:MAX_TEMPLATE_CHARS].rstrip()
    return shape or NO_OUTPUT


def fingerprint(text: str) -> tuple[str, str]:
    shape = template(signature(text))
    key = sha256_text(f"{FINGERPRINT_VERSION}\0{shape}")[:FINGERPRINT_CHARS]
    assert len(key) == FINGERPRINT_CHARS and 0 < len(shape) <= MAX_TEMPLATE_CHARS
    return key, shape


def _native_streams(run_dir: Path) -> Streams:
    streams: Streams = {}
    for log in sorted(run_dir.glob("*.stdout.log"))[: trace_audit.MAX_SOURCES]:
        seat = log.name.removesuffix(".stdout.log").removesuffix(".pass2")
        events = streams.setdefault((log.name, seat), [])
        for step in trace_audit.parse_seat_log(log)["steps"][: trace_audit.MAX_STEPS]:
            if step["kind"] == "tool":
                failed = bool(step["is_error"])
                output = str(step["output"]) if failed else ""
                events.append((step["tool"] or tool_usage.UNNAMED_TOOL, step["normalized"], output, failed))
    return streams


def _harbor_streams(run_dir: Path) -> tuple[str, Streams]:
    report, trace = harbor_import.load_harbor_run(run_dir, max_field_chars=MAX_ERROR_CHARS)
    records = trace["records"]
    assert len(records) <= trace_audit.MAX_RECORDS
    streams: Streams = {}
    for index, record in enumerate(records):
        if record["kind"] != "tool_input":
            continue
        result = records[index + 1] if index + 1 < len(records) else {}
        paired = result.get("kind") == "tool_result" and result.get("seat") == record["seat"]
        failed = not paired or bool(result.get("is_error"))
        output = str(result.get("text", "")) if paired and failed else ""
        event = (record["tool"] or tool_usage.UNNAMED_TOOL, record["normalized"], output, failed)
        streams.setdefault((record["source"], record["seat"]), []).append(event)
    return str(report["label"]), streams


def load_run(run_dir: Path, kind: str) -> tuple[str, Streams]:
    assert kind in ("native", "harbor")
    if kind == "harbor":
        return _harbor_streams(run_dir)
    return run_dir.name, _native_streams(run_dir)


def _empty_cluster(shape: str) -> dict[str, Any]:
    return {"template": shape, "count": 0, "wasted_turns": 0, "stream_count": 0, "max_streak": 0,
            "runs": set(), "seats": set(), "tools": {}, "first_seen": None}


def _record(cluster: dict[str, Any], repeat: bool, streak: int, origin: tuple[int, str, str], call: tuple[str, str]) -> None:
    run_index, label, seat = origin
    tool, command = call
    tools = cluster["tools"]
    name = tool if tool in tools or len(tools) < MAX_CLUSTER_TOOLS - 1 else OTHER
    tools[name] = tools.get(name, 0) + 1
    cluster["count"] += 1
    cluster["wasted_turns"] += int(repeat)
    cluster["stream_count"] += int(not repeat)
    cluster["max_streak"] = max(cluster["max_streak"], streak)
    cluster["runs"].add(run_index)
    cluster["seats"].add(seat)
    if cluster["first_seen"] is None:
        cluster["first_seen"] = {"run": label, "seat": seat, "tool": tool, "command": command}


def _walk_stream(
    events: Sequence[Event], origin: tuple[int, str, str], tool_filter: str | None,
    clusters: dict[str, dict[str, Any]],
) -> tuple[int, int]:
    assert len(events) <= MAX_COUNT
    seen: set[str] = set()
    previous = ""
    streak = calls = errors = 0
    for tool, command, output, failed in events:
        selected = tool_filter is None or tool == tool_filter
        calls += int(selected)
        if not failed or not selected:
            previous, streak = "", 0
            continue
        errors += 1
        key, shape = fingerprint(output)
        if key not in clusters and len(clusters) >= MAX_CLUSTERS - 1:
            key, shape = OTHER, OTHER
        cluster = clusters.get(key)
        if cluster is None:
            cluster = clusters[key] = _empty_cluster(shape)
        streak = streak + 1 if key == previous else 1
        previous = key
        _record(cluster, key in seen, streak, origin, (tool, command))
        seen.add(key)
    assert errors <= calls <= len(events)
    return calls, errors


def _accumulate(
    loaded: Sequence[Loaded], seat: str | None, tool: str | None
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], set[str]]:
    assert len(loaded) <= MAX_RUNS
    runs: list[dict[str, Any]] = []
    clusters: dict[str, dict[str, Any]] = {}
    seats: set[str] = set()
    for run_index, (path, kind, label, streams) in enumerate(loaded):
        calls = errors = 0
        for (stream, name), events in streams.items():
            if seat is not None and name != seat:
                continue
            assert stream
            seats.add(name)
            stream_calls, stream_errors = _walk_stream(events, (run_index, label, name), tool, clusters)
            calls += stream_calls
            errors += stream_errors
        runs.append({"label": label, "source": kind, "path": str(path), "calls": calls, "errors": errors})
    if seat is not None and seat not in seats:
        raise ValueError(f"no tool streams for seat: {seat}")
    assert len(clusters) <= MAX_CLUSTERS
    return runs, clusters, seats


def _finish(key: str, cluster: Mapping[str, Any]) -> dict[str, Any]:
    count, streams = cluster["count"], cluster["stream_count"]
    assert 0 < streams <= count and cluster["wasted_turns"] == count - streams
    assert 1 <= cluster["max_streak"] <= count
    assert 0 < len(cluster["runs"]) <= streams and 0 < len(cluster["seats"]) <= streams
    assert sum(cluster["tools"].values()) == count and cluster["first_seen"] is not None
    tools = sorted(cluster["tools"].items(), key=lambda item: (-item[1], item[0]))
    return {
        "fingerprint": key, "template": cluster["template"], "count": count, "run_count": len(cluster["runs"]),
        "seat_count": len(cluster["seats"]), "seats": sorted(cluster["seats"]), "stream_count": streams,
        "wasted_turns": cluster["wasted_turns"], "max_streak": cluster["max_streak"],
        "tools": [{"tool": tool, "count": hits} for tool, hits in tools], "first_seen": cluster["first_seen"],
    }


def _breaches(ranked: Sequence[Mapping[str, Any]], limits: Mapping[str, int]) -> list[dict[str, Any]]:
    return [
        {"fingerprint": row["fingerprint"], "metric": metric, "value": row[metric], "limit": limits[key]}
        for row in ranked
        for metric, key in (("count", "max_count"), ("wasted_turns", "max_wasted_turns"))
        if row[metric] > limits[key]
    ]


def summarize(
    loaded: Sequence[Loaded], *, seat: str | None = None, tool: str | None = None,
    sort: str = DEFAULT_SORT, top: int = DEFAULT_TOP, min_count: int = DEFAULT_MIN_COUNT,
    limits: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    assert sort in SORT_ORDERS and 0 < top <= MAX_TOP and 0 < min_count <= MAX_COUNT
    bounds = dict(limits or DEFAULT_LIMITS)
    assert set(bounds) == set(DEFAULT_LIMITS) and all(value >= 0 for value in bounds.values())
    runs, raw, seats = _accumulate(loaded, seat, tool)
    order = SORT_ORDERS[sort]
    ranked = sorted((_finish(key, cluster) for key, cluster in raw.items()),
                    key=lambda row: (*(-row[field] for field in order), row["fingerprint"]))
    calls = sum(row["calls"] for row in runs)
    errors = sum(row["errors"] for row in runs)
    assert sum(row["count"] for row in ranked) == errors <= calls
    breaches = _breaches(ranked, bounds)
    shown = [{"rank": rank, **row} for rank, row in enumerate(ranked, 1) if row["count"] >= min_count][:top]
    totals = {
        "runs": len(runs), "seats": len(seats), "calls": calls, "errors": errors,
        "error_rate": round(errors / calls, 6) if calls else 0.0, "clusters": len(ranked), "shown": len(shown),
        "recurring_clusters": sum(1 for row in ranked if row["run_count"] > 1),
        "wasted_turns": sum(row["wasted_turns"] for row in ranked),
    }
    return {
        "schema": SCHEMA, "fingerprint_version": FINGERPRINT_VERSION, "sort": sort,
        "filters": {"seat": seat, "tool": tool, "top": top, "min_count": min_count}, "limits": bounds,
        "runs": runs, "totals": totals, "clusters": shown, "breaches": breaches, "ok": not breaches,
    }


def build_report(paths: Sequence[Path], **options: Any) -> dict[str, Any]:
    loaded = [(path, kind, *load_run(path, kind)) for path, kind in tool_usage.discover_runs(paths)]
    return summarize(loaded, **options)


def format_text(report: Mapping[str, Any]) -> str:
    counts = " ".join(f"{key}={value}" for key, value in report["totals"].items())
    lines = [f"schema={report['schema']} ok={report['ok']} sort={report['sort']} {counts}"]
    for row in report["clusters"]:
        tools = ",".join(f"{item['tool']}:{item['count']}" for item in row["tools"])
        first = row["first_seen"]
        lines.extend((
            f"#{row['rank']} fingerprint={row['fingerprint']} count={row['count']} runs={row['run_count']} "
            f"seats={row['seat_count']} wasted_turns={row['wasted_turns']} max_streak={row['max_streak']} tools={tools}",
            f"  template={row['template']}",
            f"  seats={','.join(row['seats'])}",
            f"  first_seen run={first['run']} seat={first['seat']} tool={first['tool']} command={first['command']}",
        ))
    lines.extend(
        f"breach fingerprint={row['fingerprint']} metric={row['metric']} value={row['value']} limit={row['limit']}"
        for row in report["breaches"]
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    limits = {"max_count": args.max_count, "max_wasted_turns": args.max_wasted_turns}
    try:
        report = build_report(args.paths, seat=args.seat, tool=args.tool, sort=args.sort,
                              top=args.top, min_count=args.min_count, limits=limits)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(rendered)
    return int(args.strict and not report["ok"])


def _dst_error(family: int, rng: random.Random) -> str:
    assert 0 <= family < DST_FAMILIES
    tmp = f"/tmp/rs-{rng.getrandbits(32):08x}/work"
    line = rng.randrange(1, 900)
    stamp = f"2026-0{rng.randrange(1, 10)}-1{rng.randrange(10)}T0{rng.randrange(10)}:{rng.randrange(10, 60)}:07Z"
    return (
        f"Traceback (most recent call last):\n  File \"{tmp}/app.py\", line {line}, in <module>\n"
        f"    import yaml\nModuleNotFoundError: No module named 'yaml'",
        f"\x1b[31mfatal:\x1b[0m unable to access 'https://hub.invalid/{rng.getrandbits(40):010x}.git/': "
        f"The requested URL returned error: {rng.choice((403, 502))}",
        f"{stamp} [{rng.getrandbits(64):016x}] ERROR rs-tool: command not found (pid {rng.randrange(1, 10**8)})",
        f"=== FAILURES ===\nE   AssertionError: assert {rng.randrange(100)} == {rng.randrange(100, 200)}\n"
        f"{tmp}/tests/test_api.py:{line}: AssertionError",
        f"warming up\ncat: {tmp}/missing-{rng.getrandbits(28):07x}.txt: No such file or directory\nexit code 1",
        "",
    )[family]


def _dst_normalize() -> tuple[str, ...]:
    rng = random.Random(7)
    prints = tuple(fingerprint(_dst_error(family, rng))[0] for family in range(DST_FAMILIES))
    assert len(set(prints)) == DST_FAMILIES
    for family in range(DST_FAMILIES):
        for _ in range(8):
            text = _dst_error(family, rng)
            key, shape = fingerprint(text)
            assert key == prints[family], (family, shape)
            assert template(shape) == shape and fingerprint(shape) == (key, shape), shape
    assert fingerprint("")[1] == fingerprint(" \n\t")[1] == NO_OUTPUT
    assert fingerprint("ok\nexit code 1")[1] == "exit code 1" != fingerprint("ok\nexit code 127")[1]
    assert fingerprint("OSError: [Errno 2] No such file: '/a/b'")[1] == "OSError: [errno 2] No such file: '<path>'"
    assert fingerprint("KeyError: 'alpha'")[0] != fingerprint("KeyError: 'beta'")[0]
    assert fingerprint("x\n" * 50_000 + "ValueError: tail 9")[1] == "ValueError: tail <n>"
    assert template("id 0a1b2c3d-0a1b-0a1b-0a1b-0a1b2c3d4e5f at 0xdeadbeef in 12.5s") == "id <uuid> at <n> in <n>s"
    assert template("sha256 E501 python3.12 a/1/b ~/x/y ./z") == "sha256 E501 python3.12 a/<n>/b <path> <path>"
    assert len(fingerprint("error: " + "word " * 4_000)[1]) <= MAX_TEMPLATE_CHARS
    return prints


def _dst_oracle(streams: Mapping[str, Sequence[int]]) -> dict[int, dict[str, Any]]:
    expected: dict[int, dict[str, Any]] = {}
    for seat, families in streams.items():
        for index, family in enumerate(families):
            if family < 0:
                continue
            row = expected.setdefault(family, {"count": 0, "wasted_turns": 0, "max_streak": 0, "seats": set()})
            start = index
            for _ in range(index):
                if families[start - 1] != family:
                    break
                start -= 1
            row["count"] += 1
            row["wasted_turns"] += int(family in families[:index])
            row["max_streak"] = max(row["max_streak"], index - start + 1)
            row["seats"].add(seat)
    return expected


def _dst_write(run_dir: Path, noisy: Path, seat: str, families: Sequence[int], rng: random.Random) -> None:
    lines: list[str] = []
    for index, family in enumerate(families):
        tool, command = rng.choice(DST_POOL)
        text = _dst_error(family, rng) if family >= 0 else "ok"
        result: Any = {"content": [{"type": "text", "text": text}]} if rng.random() < 0.5 else text
        lines.append(canon({"type": "tool_execution_start", "toolCallId": f"call-{index}",
                            "toolName": tool, "args": {"command": command}}))
        lines.append(canon({"type": "tool_execution_end", "toolCallId": f"call-{index}",
                            "isError": family >= 0, "result": result}))
    (run_dir / f"{seat}.stdout.log").write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    for _ in range(rng.randrange(1, 4) if lines else 0):
        lines.insert(rng.randrange(1, len(lines) + 1), rng.choice(DST_NOISE))
    torn = canon({"type": "tool_execution_start", "toolCallId": "torn"})[:17] if lines else ""
    (noisy / f"{seat}.stdout.log").write_text("".join(line + "\n" for line in lines) + torn, encoding="utf-8")


def _dst_check(report: Mapping[str, Any], expected: Mapping[int, Mapping[str, Any]], prints: Sequence[str]) -> None:
    rows = {row["fingerprint"]: row for row in report["clusters"]}
    assert len(rows) == len(expected) == report["totals"]["clusters"]
    for family, want in expected.items():
        got = rows[prints[family]]
        assert all(got[key] == want[key] for key in ("count", "wasted_turns", "max_streak")), (family, got, want)
        assert got["seats"] == sorted(want["seats"]) and got["seat_count"] == len(want["seats"])
        assert got["run_count"] == want.get("runs", 1)
    assert report["totals"]["errors"] == sum(want["count"] for want in expected.values())


def _dst_seed(root: Path, seed: int, prints: Sequence[str]) -> dict[int, dict[str, Any]]:
    rng = random.Random(seed)
    run_dir = root / "seeds" / f"seed-{seed:03d}"
    noisy = root / "noisy" / run_dir.name
    run_dir.mkdir(parents=True)
    noisy.mkdir(parents=True)
    streams: dict[str, list[int]] = {}
    for seat in ("a", "b", "c")[: rng.randrange(1, 4)]:
        families: list[int] = []
        for _ in range(rng.randrange(0, 30)):
            repeat = bool(families) and rng.random() < 0.4
            families.append(families[-1] if repeat else max(rng.randrange(-3, DST_FAMILIES), -1))
        streams[seat] = families
        _dst_write(run_dir, noisy, seat, families, rng)
    expected = _dst_oracle(streams)
    report = build_report([run_dir], top=MAX_TOP)
    assert canon(report) == canon(build_report([run_dir], top=MAX_TOP))
    _dst_check(report, expected, prints)
    assert report["totals"]["calls"] == sum(len(families) for families in streams.values())
    faulty = build_report([noisy], top=MAX_TOP)
    assert faulty["clusters"] == report["clusters"] and faulty["totals"] == report["totals"]
    return expected


def _dst_merge(per_seed: Sequence[Mapping[int, Mapping[str, Any]]]) -> dict[int, dict[str, Any]]:
    merged: dict[int, dict[str, Any]] = {}
    for expected in per_seed:
        for family, want in expected.items():
            row = merged.setdefault(
                family, {"count": 0, "wasted_turns": 0, "max_streak": 0, "seats": set(), "runs": 0})
            row["count"] += want["count"]
            row["wasted_turns"] += want["wasted_turns"]
            row["max_streak"] = max(row["max_streak"], want["max_streak"])
            row["seats"] |= want["seats"]
            row["runs"] += 1
    return merged


def _dst_ranking() -> None:
    def errors(*names: str) -> list[Event]:
        return [("shell", "make", f"{name} step failed", True) for name in names]

    streams = {
        ("s1.log", "s1"): errors("alpha", "alpha", "beta", "beta", "beta", "beta", "beta", "gamma"),
        ("s2.log", "s2"): [*errors("alpha"), ("shell", "ls", "", False), *errors("alpha", "gamma")],
        ("s3.log", "s3"): [*errors("alpha", "alpha", "gamma"), ("edit", "patch", "gamma step failed", True)],
        ("s4.log", "s4"): errors("gamma"),
    }
    loaded: list[Loaded] = [(Path("run"), "native", "run", streams)]
    names = {fingerprint(f"{name} step failed")[0]: name for name in ("alpha", "beta", "gamma")}
    orders = {"frequency": ["alpha", "gamma", "beta"], "seats": ["gamma", "alpha", "beta"],
              "wasted": ["beta", "alpha", "gamma"]}
    for sort, order in orders.items():
        report = summarize(loaded, sort=sort)
        assert [names[row["fingerprint"]] for row in report["clusters"]] == order, sort
        assert [row["rank"] for row in report["clusters"]] == [1, 2, 3]
    rows = {names[row["fingerprint"]]: row for row in summarize(loaded)["clusters"]}
    assert [(rows[name]["count"], rows[name]["seat_count"], rows[name]["wasted_turns"],
             rows[name]["max_streak"]) for name in orders["frequency"]] == [(6, 3, 3, 2), (5, 4, 1, 2), (5, 1, 4, 5)]
    assert rows["gamma"]["tools"] == [{"tool": "shell", "count": 4}, {"tool": "edit", "count": 1}]
    edited = summarize(loaded, tool="edit")
    assert edited["totals"]["calls"] == edited["totals"]["errors"] == 1 and len(edited["clusters"]) == 1
    hidden = summarize(loaded, min_count=6, top=1, limits={"max_count": 5, "max_wasted_turns": 3})
    assert [names[row["fingerprint"]] for row in hidden["clusters"]] == ["alpha"]
    assert [(names[row["fingerprint"]], row["metric"]) for row in hidden["breaches"]] == [
        ("alpha", "count"), ("beta", "wasted_turns")]
    letters = "ghijklmnop"
    flood = [("shell", "x", f"unknown option --{''.join(letters[int(digit)] for digit in str(index))}", True)
             for index in range(MAX_CLUSTERS + 100)]
    capped = summarize([(Path("run"), "native", "run", {("s.log", "s"): flood})], top=MAX_TOP)
    assert capped["totals"]["clusters"] == MAX_CLUSTERS and capped["totals"]["errors"] == len(flood)
    assert capped["clusters"][0]["fingerprint"] == OTHER and capped["clusters"][0]["count"] == 101


def _harbor_step(index: int, command: str, content: str) -> dict[str, Any]:
    call_id = f"call-{index}"
    return {"step_id": index, "source": "agent", "tool_calls": [
        {"tool_call_id": call_id, "function_name": "bash", "arguments": {"command": command}}],
        "observation": {"results": [{"source_call_id": call_id, "content": content}]}}


def _dst_harbor(root: Path) -> Path:
    trial = root / "harbor" / "trial-1"
    (trial / "agent").mkdir(parents=True)
    (trial / "result.json").write_text(canon({"trial_name": "dst-trial"}), encoding="utf-8")
    crash = "Traceback (most recent call last):\n  File \"/w/{0}/t.py\", line {0}\nValueError: bad seed {0}\nexit code 1"
    steps = [_harbor_step(2, "pytest -q", crash.format(17)), _harbor_step(3, "pytest -q -x", crash.format(99)),
             _harbor_step(4, "pytest -q", "2 passed\nexit code 0"),
             _harbor_step(5, "ls /x", "ls: /x: No such file or directory\nexit code 2")]
    trajectory = {"steps": [{"step_id": 1, "source": "user", "message": "solve"}, *steps],
                  "subagent_trajectories": {"reviewer": {"steps": [_harbor_step(1, "pytest", crash.format(5))]}}}
    (trial / "agent" / "trajectory.json").write_text(canon(trajectory), encoding="utf-8")
    report = build_report([trial.parent])
    crashed, listed = report["clusters"]
    assert report["runs"] == [{"label": "dst-trial", "source": "harbor", "path": str(trial.resolve()),
                               "calls": 5, "errors": 4}]
    assert crashed["template"] == "ValueError: bad seed <n>" and crashed["seats"] == ["main", "reviewer"]
    assert (crashed["count"], crashed["stream_count"], crashed["wasted_turns"], crashed["max_streak"]) == (3, 2, 1, 2)
    assert crashed["first_seen"]["seat"] == "main" and crashed["tools"] == [{"tool": "bash", "count": 3}]
    assert listed["template"] == "ls: <path>: No such file or directory" and listed["count"] == 1
    assert report["totals"]["error_rate"] == 0.8 and report["ok"] and not report["breaches"]
    return trial


def _dst_faults(root: Path, native: Path, trial: Path) -> None:
    broken = root / "broken" / "trial"
    (broken / "agent").mkdir(parents=True)
    (broken / "result.json").write_text("{}", encoding="utf-8")
    (broken / "agent" / "trajectory.json").write_text("{\"steps\": [", encoding="utf-8")
    (root / "empty").mkdir()
    (root / "file.txt").write_text("x", encoding="utf-8")
    linked = root / "linked"
    linked.mkdir()
    (linked / "alias").symlink_to(native, target_is_directory=True)
    for argv in ((), (str(broken),), (str(root / "missing"),), (str(root / "empty"),),
                 (str(root / "file.txt"),), (str(linked),), (str(native), "--seat", "zz"),
                 (str(native), "--top", "0"), (str(native), "--min-count", "0"),
                 (str(native), "--max-count", "-1"), (str(native), "--max-wasted-turns", "x"),
                 (str(native), "--sort", "random"), (str(native), "--out", str(root / "file.txt" / "x"))):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    forward = build_report([native, trial])
    assert canon(forward) == canon(build_report([trial, native, native]))
    assert len(forward["runs"]) == 2


def _dst_cli(root: Path, native: Path, trial: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--max-wasted-turns" in output and "--sort" in output and errors == ""
    paths = (str(native), str(trial))
    strict = ("--max-wasted-turns", "0", "--strict")
    code, output, errors = _capture(lambda: main((*paths, "--json", *strict)))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n" and not report["ok"]
    assert {row["metric"] for row in report["breaches"]} == {"wasted_turns"}
    code, output, _ = _capture(lambda: main((*paths, "--json", "--max-wasted-turns", "0")))
    assert code == 0 and json.loads(output) == report
    relaxed = ("--max-count", str(MAX_COUNT), "--max-wasted-turns", str(MAX_COUNT), "--strict")
    code, output, _ = _capture(lambda: main((*paths, *relaxed)))
    assert code == 0 and output.startswith("schema=1 ok=True sort=frequency") and "breach " not in output
    assert "  template=ValueError: bad seed <n>" in output
    code, output, _ = _capture(lambda: main((str(trial), "--seat", "reviewer", "--top", "1", "--sort", "wasted")))
    assert code == 0 and "seats=reviewer" in output and "main" not in output and "sort=wasted" in output
    code, output, _ = _capture(lambda: main((str(trial), "--tool", "absent", "--min-count", "2", "--sort", "seats")))
    assert code == 0 and "calls=0 errors=0 error_rate=0.0 clusters=0" in output and "#1" not in output
    target = root / "nested" / "errors.json"
    code, output, errors = _capture(lambda: main((*paths, "--json", *strict, "--out", str(target))))
    assert code == 1 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    args = build_parser().parse_args((str(native),))
    assert args.top == DEFAULT_TOP and args.min_count == DEFAULT_MIN_COUNT and args.sort == DEFAULT_SORT
    assert args.seat is None and args.tool is None and args.out is None and not args.strict and not args.json
    assert {"max_count": args.max_count, "max_wasted_turns": args.max_wasted_turns} == DEFAULT_LIMITS


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    prints = _dst_normalize()
    per_seed = [_dst_seed(root, seed, prints) for seed in range(DST_SEEDS)]
    many = build_report([root / "seeds"], top=MAX_TOP)
    assert many["totals"]["runs"] == DST_SEEDS and many["totals"]["recurring_clusters"] == DST_FAMILIES
    _dst_check(many, _dst_merge(per_seed), prints)
    assert canon(many["clusters"]) == canon(build_report([root / "noisy"], top=MAX_TOP)["clusters"])
    _dst_ranking()
    native = root / "seeds" / "seed-000"
    trial = _dst_harbor(root)
    _dst_faults(root, native, trial)
    _dst_cli(root, native, trial)


if __name__ == "__main__":
    raise SystemExit(main())
