from __future__ import annotations

import argparse
import json
import math
import re
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon, sha256_text

MAX_ENTRIES = 50_000
MAX_DEPTH = 8
MAX_FILES = 2_048
MAX_BYTES = 64 << 20
MAX_TOTAL_BYTES = 512 << 20
MAX_TURNS = 200_000
MAX_MESSAGES = 20_000
MAX_TOKENS = 1_000_000_000
RING_NAME = re.compile(r"llm_request\.(\d{1,6})\.jsonl")


@dataclass(frozen=True)
class Usage:
    prompt: int | None
    read: int | None
    write: int | None


@dataclass(frozen=True)
class Turn:
    model: str
    usage: Usage
    prefix: tuple[str, ...] | None


@dataclass
class Totals:
    turns: int = 0
    prompt_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    prompt_known: int = 0
    read_known: int = 0
    write_known: int = 0
    read_denominator: int = 0
    write_denominator: int = 0
    prefix_comparisons: int = 0
    prefix_unavailable: int = 0
    prefix_changes: int = 0
    estimated_lost_reads: int = 0
    loss_known: int = 0
    priced_changes: int = 0
    wasted_usd: float = 0.0

    def add(self, turn: Turn) -> None:
        self.turns += 1
        p, r, w = turn.usage.prompt, turn.usage.read, turn.usage.write
        if p is not None:
            self.prompt_known += 1
            self.prompt_tokens += p
        if r is not None:
            self.read_known += 1
            self.cache_read_tokens += r
            self.read_denominator += p or 0
        if w is not None:
            self.write_known += 1
            self.cache_write_tokens += w
            self.write_denominator += p or 0

    def report(self) -> dict[str, Any]:
        assert 0 <= self.cache_read_tokens <= self.read_denominator <= self.prompt_tokens
        assert 0 <= self.cache_write_tokens <= self.write_denominator <= self.prompt_tokens
        result = vars(self).copy()
        result.update(
            cache_read_ratio=self.cache_read_tokens / self.read_denominator if self.read_denominator else None,
            cache_write_ratio=self.cache_write_tokens / self.write_denominator if self.write_denominator else None,
            estimated_wasted_spend_usd=(
                round(self.wasted_usd, 9) if self.priced_changes
                else 0.0 if self.prefix_comparisons and not self.prefix_changes and not self.prefix_unavailable
                else None
            ),
        )
        del result["wasted_usd"]
        return result


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _model(*values: Any) -> str:
    return next((value for value in values if isinstance(value, str) and value), "unknown")


def _count(raw: Mapping[str, Any], *keys: str) -> int | None:
    values = [raw[key] for key in keys if key in raw and raw[key] is not None]
    if any(type(value) is not int or not 0 <= value <= MAX_TOKENS for value in values):
        raise ValueError("invalid token count")
    if values and any(value != values[0] for value in values):
        raise ValueError("conflicting token counts")
    return values[0] if values else None


def _usage(raw: Mapping[str, Any], *, pi: bool = False) -> Usage:
    details = _mapping(raw.get("prompt_tokens_details"))
    read = _count(raw, "cached_tokens", "cache_read_tokens", "cacheRead", "cache_read_input_tokens")
    write = _count(raw, "cache_write_tokens", "cacheWrite", "cache_creation_input_tokens")
    detail_read = _count(details, "cached_tokens")
    if read is not None and detail_read is not None and read != detail_read:
        raise ValueError("conflicting cache read counts")
    read = read if read is not None else detail_read
    if pi or "cache_read_input_tokens" in raw or "cache_creation_input_tokens" in raw:
        fresh = _count(raw, "input", "input_tokens")
        prompt = fresh + read + write if fresh is not None and read is not None and write is not None else None
    else:
        prompt = _count(raw, "prompt_tokens", "input_tokens")
    if prompt is None:
        return Usage(None, None, None)
    if (read or 0) + (write or 0) > prompt:
        raise ValueError("cache tokens exceed prompt tokens")
    return Usage(prompt, read, write)


def _prefix(raw: Mapping[str, Any]) -> tuple[str, ...] | None:
    messages = raw.get("messages")
    if messages is None:
        return None
    if not isinstance(messages, list) or len(messages) > MAX_MESSAGES or not all(isinstance(m, dict) for m in messages):
        raise ValueError("invalid request messages")
    envelope = {key: raw.get(key) for key in ("system", "system_prompt", "tools", "tool_choice")}
    return (sha256_text(canon(envelope)), *(sha256_text(canon(message)) for message in messages))


def _read(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a regular log: {path.name}")
    with path.open("rb") as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"log exceeds byte limit: {path.name}")
    return data


def _object(path: Path) -> Mapping[str, Any]:
    raw = json.loads(_read(path))
    if not isinstance(raw, dict):
        raise ValueError(f"expected JSON object: {path.name}")
    return raw


def _events(path: Path) -> list[Mapping[str, Any]]:
    rows = []
    for index, line in enumerate(_read(path).splitlines(), 1):
        if index > MAX_TURNS:
            raise ValueError(f"too many log lines: {path.name}")
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"invalid JSON: {path.name} line {index}") from exc
        if not isinstance(row, dict):
            raise ValueError(f"expected JSON object: {path.name} line {index}")
        rows.append(row)
    return rows


def _ring_turn(path: Path) -> Turn:
    request: Mapping[str, Any] = {}
    model_config: Mapping[str, Any] = {}
    usage: Mapping[str, Any] = {}
    for event in _events(path):
        if isinstance(event.get("input"), dict):
            if request:
                raise ValueError(f"multiple inputs: {path.name}")
            request = event["input"]
            model_config = _mapping(event.get("model_config"))
        for candidate in (event.get("usage"), event.get("data")):
            raw = _mapping(candidate)
            nested = _mapping(raw.get("usage"))
            if nested:
                usage = nested
            elif any(key in raw for key in ("prompt_tokens", "input_tokens", "cached_tokens")):
                usage = raw
    if not request:
        raise ValueError(f"missing request: {path.name}")
    return Turn(_model(request.get("model"), model_config.get("model_name")), _usage(usage), _prefix(request))


def _native_turns(path: Path, seat: str) -> list[Turn]:
    summary_path = path.parent / "summary.json"
    summary = _object(summary_path) if summary_path.is_file() else {}
    fallback = _mapping(summary.get("seat_models")).get(seat)
    pending: Mapping[str, Any] = {}
    turns = []
    for event in _events(path):
        if isinstance(event.get("input"), dict):
            pending = event["input"]
        message = _mapping(event.get("message"))
        if event.get("type") != "message_end" or message.get("role") != "assistant":
            continue
        raw = _mapping(message.get("usage"))
        model = _model(message.get("model"), pending.get("model"), fallback)
        turns.append(Turn(model, _usage(raw, pi=True), _prefix(pending)))
        pending = {}
    return turns


def _trajectory_turns(raw: Mapping[str, Any]) -> list[Turn]:
    steps = raw.get("steps", [])
    if not isinstance(steps, list) or len(steps) > MAX_TURNS:
        raise ValueError("invalid trajectory steps")
    default_model = _model(_mapping(raw.get("agent")).get("model_name"))
    turns = []
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("invalid trajectory step")
        if step.get("source") != "agent":
            continue
        metrics = _mapping(step.get("metrics"))
        model = _model(step.get("model_name"), step.get("model"), default_model)
        turns.append(Turn(model, _usage(metrics), None))
    return turns


def _discover(root: Path) -> list[Path]:
    if not root.is_dir() or root.is_symlink():
        raise ValueError("target must be a non-symlink directory")
    queue = [(root, 0)]
    paths: list[Path] = []
    entries = size = 0
    for _ in range(MAX_ENTRIES):
        if not queue:
            return sorted(paths)
        directory, depth = queue.pop()
        for child in directory.iterdir():
            entries += 1
            if entries > MAX_ENTRIES:
                raise ValueError("directory entry limit exceeded")
            if child.is_symlink():
                continue
            if child.is_dir():
                if depth < MAX_DEPTH:
                    queue.append((child, depth + 1))
                continue
            name = child.name
            if name.endswith(".stdout.log") or name == "trajectory.json" or RING_NAME.fullmatch(name):
                paths.append(child)
                size += child.stat().st_size
                if len(paths) > MAX_FILES or size > MAX_TOTAL_BYTES:
                    raise ValueError("audit input limit exceeded")
    raise ValueError("directory traversal limit exceeded")


def _agent_root(path: Path, root: Path) -> Path:
    for parent in path.parents:
        if parent.name == "agent" or parent == root:
            return parent
    raise AssertionError("path outside root")


def _sources(root: Path) -> list[tuple[str, str, list[Path]]]:
    rings: dict[Path, list[Path]] = {}
    sources = []
    for path in _discover(root):
        if RING_NAME.fullmatch(path.name):
            rings.setdefault(_agent_root(path, root), []).append(path)
        elif path.name == "trajectory.json":
            sources.append((str(path.parent.relative_to(root)), "atif", [path]))
        else:
            seat = path.name.removesuffix(".stdout.log")
            sources.append((str((path.parent / seat).relative_to(root)), "native", [path]))
    selected = [source for source in sources if source[1] != "atif" or _agent_root(source[2][0], root) not in rings]
    for agent, paths in rings.items():
        indices = [(int(path.name.split(".")[1]), path) for path in paths]
        if sorted(index for index, _ in indices) != list(range(len(indices))) or len({p.parent for p in paths}) != 1:
            raise ValueError("invalid request ring layout")
        selected.append((str(agent.relative_to(root)), "request_ring", [path for _, path in sorted(indices, reverse=True)]))
    if not selected:
        raise ValueError("no supported seat logs found")
    return sorted(selected)


def _streams(seat: str, kind: str, paths: list[Path]) -> list[tuple[str, list[Turn]]]:
    if kind == "native":
        return [(seat, _native_turns(paths[0], Path(seat).name))]
    if kind == "request_ring":
        return [(seat, [_ring_turn(path) for path in paths])]
    assert kind == "atif" and len(paths) == 1
    raw = _object(paths[0])
    streams = [(seat, _trajectory_turns(raw))]
    subs = raw.get("subagent_trajectories") or {}
    if isinstance(subs, dict):
        entries = list(subs.items())
    elif isinstance(subs, list):
        entries = [(str(index), sub) for index, sub in enumerate(subs, 1)]
    else:
        raise ValueError("invalid subagent trajectories")
    if len(entries) > MAX_FILES:
        raise ValueError("too many subagent trajectories")
    for name, sub in entries:
        if not isinstance(sub, dict):
            raise ValueError("invalid subagent trajectory")
        streams.append((f"{seat}/subagent:{name}", _trajectory_turns(sub)))
    return streams


def _transition(before: Turn, after: Turn, rows: tuple[Totals, Totals], rate: float | None) -> dict[str, Any] | None:
    if before.model != after.model:
        return None
    if before.prefix is None or after.prefix is None:
        for row in rows:
            row.prefix_unavailable += 1
        return None
    for row in rows:
        row.prefix_comparisons += 1
    old, new = before.prefix, after.prefix
    if len(old) <= len(new) and old == new[:len(old)]:
        return None
    shared = next((i for i, (a, b) in enumerate(zip(old, new, strict=False)) if a != b), min(len(old), len(new)))
    p, r, previous = after.usage.prompt, after.usage.read, before.usage.read
    lost = min(max(0, previous - r), p - r) if p is not None and r is not None and previous is not None else None
    wasted = lost * rate / 1_000_000 if lost is not None and rate is not None else None
    for row in rows:
        row.prefix_changes += 1
        if lost is not None:
            row.loss_known += 1
            row.estimated_lost_reads += lost
        if wasted is not None:
            row.priced_changes += 1
            row.wasted_usd += wasted
    return {"common_prefix_components": shared, "old_components": len(old), "new_components": len(new),
            "estimated_lost_read_tokens": lost, "estimated_wasted_spend_usd": wasted}


def _accumulate(seat: str, turns: list[Turn], totals: Totals, models: dict[str, Totals],
                rates: Mapping[str, float], findings: list[dict[str, Any]]) -> None:
    before = None
    for index, turn in enumerate(turns, 1):
        model = models.setdefault(turn.model, Totals())
        totals.add(turn)
        model.add(turn)
        if before is not None:
            finding = _transition(before, turn, (totals, model), rates.get(turn.model))
            if finding is not None:
                findings.append({"seat": seat, "model": turn.model, "before_turn": index - 1, "turn": index, **finding})
        before = turn


def audit(target: Path, rates: Mapping[str, float]) -> dict[str, Any]:
    assert isinstance(target, Path)
    assert all(math.isfinite(rate) and 0 <= rate <= 1_000_000 for rate in rates.values())
    seats: dict[str, Any] = {}
    models: dict[str, Totals] = {}
    findings: list[dict[str, Any]] = []
    incomplete = []
    count = 0
    for label, kind, paths in _sources(target):
        for seat, turns in _streams(label, kind, paths):
            if seat in seats:
                raise ValueError(f"duplicate seat stream: {seat}")
            count += len(turns)
            if count > MAX_TURNS or len(seats) >= MAX_FILES:
                raise ValueError("audit turn or seat limit exceeded")
            totals = Totals()
            _accumulate(seat, turns, totals, models, rates, findings)
            names = sorted({turn.model for turn in turns})
            seats[seat] = {"source": kind, "models": names, **totals.report()}
            if (not turns or "unknown" in names or totals.prompt_known != totals.turns
                    or totals.read_known != totals.turns or totals.write_known != totals.turns
                    or totals.prefix_unavailable):
                incomplete.append(seat)
    return {"schema": 1, "ok": not findings and not incomplete, "turns": count,
            "seats": seats, "models": {name: totals.report() for name, totals in sorted(models.items())},
            "prefix_changes": findings, "incomplete_seats": incomplete,
            "estimate_basis": "observed cache-read decline on changed prefixes, priced at uncached minus read rate; excludes write premiums; not causal proof",
            "price_delta_usd_per_million": dict(rates)}


def _price(raw: str) -> tuple[str, float]:
    model, separator, prices = raw.partition("=")
    try:
        input_rate, read_rate = map(float, prices.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected MODEL=INPUT,READ") from exc
    if not separator or not model or not 0 <= read_rate <= input_rate <= 1_000_000:
        raise argparse.ArgumentTypeError("expected finite rates with 0 <= READ <= INPUT <= 1000000")
    return model, input_rate - read_rate


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.prompt_cache_audit",
                                     description="Audit native seat logs, Harbor request rings (retained turns), or ATIF trajectories.")
    parser.add_argument("target", type=Path, help="run, Harbor trial, or job directory")
    parser.add_argument("--price", type=_price, action="append", default=[], metavar="MODEL=INPUT,READ",
                        help="uncached and cache-read USD per million input tokens; repeat per model")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on prefix changes or incomplete telemetry")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _text(report: Mapping[str, Any]) -> str:
    lines = ["Prompt cache audit", f"ok={report['ok']} turns={report['turns']}"]
    for group in ("seats", "models"):
        for name, row in sorted(report[group].items()):
            lines.append(f"{group} {name}: prompt={row['prompt_tokens']} read={row['cache_read_tokens']} "
                         f"write={row['cache_write_tokens']} read_ratio={row['cache_read_ratio']} "
                         f"write_ratio={row['cache_write_ratio']} prefix_changes={row['prefix_changes']} "
                         f"unavailable={row['prefix_unavailable']} wasted_usd={row['estimated_wasted_spend_usd']}")
    for row in report["prefix_changes"]:
        lines.append(f"possible cache bust: {row['seat']} {row['model']} turn {row['turn']} "
                     f"lost_reads={row['estimated_lost_read_tokens']} wasted_usd={row['estimated_wasted_spend_usd']}")
    lines.append(f"incomplete_seats={canon(report['incomplete_seats'])}")
    lines.append(report["estimate_basis"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        rates = dict(args.price)
        if len(rates) != len(args.price):
            raise ValueError("duplicate model price")
        report = audit(args.target, rates)
        rendered = (canon(report) if args.json else _text(report)) + "\n"
        if args.out is not None:
            args.out.write_text(rendered, encoding="utf-8")
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))
    print(rendered, end="")
    return int(args.strict and not report["ok"])


def _dst_ring(root: Path, seat: str, messages: Sequence[list[dict[str, str]]], reads: Sequence[int]) -> None:
    assert len(messages) == len(reads) > 0
    agent = root / "seats" / seat / "agent"
    agent.mkdir(parents=True, exist_ok=True)
    for index, (prompt, read) in enumerate(zip(messages, reads, strict=True)):
        rows = [{"input": {"model": "m", "messages": prompt}},
                {"data": {"usage": {"prompt_tokens": 200 + index * 100, "cached_tokens": read, "cache_write_tokens": 10}}}]
        (agent / f"llm_request.{len(reads) - index - 1}.jsonl").write_text("\n".join(map(canon, rows)), encoding="utf-8")


def _dst_cli(args: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_native(root: Path) -> None:
    root.mkdir(exist_ok=True)
    rows = [{"type": "message_end", "message": {"role": "assistant", "model": "pi", "usage": usage}}
            for usage in ({"input": 50, "cacheRead": 100, "cacheWrite": 50},
                          {"input": 20, "cacheRead": 200, "cacheWrite": 0})]
    (root / "solo.stdout.log").write_text("\n".join(map(canon, rows)), encoding="utf-8")
    report = audit(root, {})
    row = report["models"]["pi"]
    assert row["prompt_tokens"] == 420 and row["cache_read_tokens"] == 300 and row["cache_write_tokens"] == 50
    assert row["prefix_unavailable"] == 1 and report["incomplete_seats"] == ["solo"]
    assert not report["prefix_changes"] and not report["ok"]


def _dst_atif(root: Path) -> None:
    agent = root / "agent"
    agent.mkdir(parents=True, exist_ok=True)
    steps = [
        {"source": "user", "message": "task"},
        {"source": "agent", "metrics": {"prompt_tokens": 200, "cached_tokens": 100}},
        {"source": "agent", "metrics": {"prompt_tokens": 300, "cache_write_tokens": 20}},
        {"source": "agent", "model_name": "other", "metrics": {"prompt_tokens": 20, "cached_tokens": 0, "cache_write_tokens": 0}},
    ]
    trajectory = {"agent": {"model_name": "m"}, "steps": steps}
    (agent / "trajectory.json").write_text(canon(trajectory), encoding="utf-8")
    report = audit(root, {})
    row = report["models"]["m"]
    assert row["prompt_tokens"] == 500 and row["cache_read_ratio"] == 0.5
    assert row["cache_write_ratio"] == 20 / 300
    assert row["read_known"] == row["write_known"] == 1
    assert row["prefix_unavailable"] == 1 and not report["prefix_changes"]
    assert report["models"]["other"]["cache_write_ratio"] == 0.0
    assert not report["ok"] and report["incomplete_seats"] == ["agent"]
    assert _usage({"input_tokens": 10, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 30}) == Usage(60, 20, 30)
    assert _usage({"prompt_tokens": 50, "prompt_tokens_details": {"cached_tokens": 20}}) == Usage(50, 20, None)
    for invalid in ({"prompt_tokens": 20, "cached_tokens": 21}, {"prompt_tokens": True}):
        try:
            _usage(invalid)
        except ValueError:
            continue
        raise AssertionError("invalid usage accepted")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    target = root / "trial"
    first = {"role": "system", "content": "stable secret fixture"}
    next_message = {"role": "user", "content": "append only"}
    _dst_ring(target, "a", ([first], [first, next_message]), (0, 180))
    _dst_ring(target, "b", ([first], [first, next_message]), (100, 120))
    rates = {"m": 8.0}
    clean = audit(target, rates)
    assert clean["ok"] and clean == audit(target, rates)
    assert clean["models"]["m"]["cache_read_ratio"] == 0.4
    assert clean["models"]["m"]["cache_write_ratio"] == 0.04
    assert clean["models"]["m"]["prefix_comparisons"] == 2
    assert "stable secret fixture" not in canon(clean)
    code, output, errors = _dst_cli((str(target), "--json", "--strict", "--price", "m=10,2"))
    assert code == 0 and not errors and json.loads(output) == clean
    assert clean["models"]["m"]["estimated_wasted_spend_usd"] == 0.0
    _dst_ring(target, "a", ([first], [{**first, "content": "changed"}]), (180, 20))
    fault = audit(target, rates)
    assert not fault["ok"] and len(fault["prefix_changes"]) == 1
    flag = fault["prefix_changes"][0]
    assert flag["seat"] == "seats/a/agent" and flag["turn"] == 2
    assert flag["estimated_lost_read_tokens"] == 160 and flag["estimated_wasted_spend_usd"] == 0.00128
    assert audit(target, {})["prefix_changes"][0]["estimated_wasted_spend_usd"] is None
    argv = (str(target), "--json", "--price", "m=10,2")
    code, output, errors = _dst_cli(argv)
    assert code == 0 and not errors and json.loads(output) == fault
    out = root / "report.json"
    code, output, errors = _dst_cli((*argv, "--strict", "--out", str(out)))
    assert code == 1 and not errors and out.read_text(encoding="utf-8") == output
    code, output, errors = _dst_cli((str(target),))
    assert code == 0 and "possible cache bust" in output and not errors
    code, output, errors = _dst_cli(("--help",))
    assert code == 0 and "--strict" in output and not errors
    code, _, errors = _dst_cli((str(target), "--price", "m=nan,2"))
    assert code == 2 and "error:" in errors
    broken = target / "seats/a/agent/llm_request.0.jsonl"
    broken.write_text("{", encoding="utf-8")
    code, _, errors = _dst_cli(argv)
    assert code == 2 and "invalid JSON" in errors
    _dst_native(root / "native")
    _dst_atif(root / "atif")


if __name__ == "__main__":
    raise SystemExit(main())
