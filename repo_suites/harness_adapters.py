from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import shutil
import tempfile
from collections.abc import Collection, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from types import MappingProxyType
from typing import Any, NotRequired, TypedDict


@dataclass(frozen=True, slots=True)
class AdapterSpec:
    name: str
    executable: str
    arguments: tuple[str, ...]


SPECS = MappingProxyType({spec.name: spec for spec in (
    AdapterSpec("omp", "omp", (
        "-p", "--model", "{model}", "--cwd", "{workdir}", "--max-time", "{seconds}",
        "--no-pty", "--mode=json", "--", "{prompt}",
    )),
    AdapterSpec("mini-swarm", "swarm", (
        "--model", "{model}", "--agents", "{workers}", "--time", "{minutes}",
        "--exit-immediately", "--compact", "--task", "{prompt}",
    )),
    AdapterSpec("claude-code", "claude", ("--print", "--model", "{model}", "--output-format=json", "--", "{prompt}")),
    AdapterSpec("codex", "codex", (
        "exec", "--model", "{model}", "--cd", "{workdir}", "--sandbox", "workspace-write", "--json", "--", "{prompt}",
    )),
    AdapterSpec("custom-cmd", "custom-cmd", ("--model", "{model}", "--", "{prompt}")),
)})

_PAID_API_KEYS = frozenset((
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY", "XAI_API_KEY", "DEEPSEEK_API_KEY",
))


def build_argv(
    name: str, model: str, prompt: str, workdir: str | Path, *,
    compact: bool = False, max_workers: int = 3, timeout_s: int = 300,
) -> list[str]:
    if name not in SPECS:
        raise ValueError(f"unknown adapter: {name!r}")
    if not isinstance(workdir, (str, Path)) or not all(isinstance(s, str) and s and "\0" not in s for s in (model, prompt, str(workdir))):
        raise ValueError("model, prompt and workdir must be nonempty and contain no NUL")
    if type(max_workers) is not int or max_workers < 1:
        raise ValueError("max_workers must be a positive integer")
    if type(timeout_s) is not int or not 1 <= timeout_s <= 2**31 - 1:
        raise ValueError("timeout_s must be a positive 32-bit integer")
    if not isinstance(compact, bool) or (compact and name != "mini-swarm"):
        raise ValueError("compact must be boolean and is supported only by mini-swarm")
    spec = SPECS[name]
    values = {"{model}": model, "{prompt}": prompt}
    if name in ("omp", "codex"):
        values["{workdir}"] = str(Path(workdir).absolute())
    if name == "omp":
        values["{seconds}"] = str(timeout_s)
    if name == "mini-swarm":
        values.update({"{minutes}": str(timeout_s / 60), "{workers}": str(max_workers)})
    return [spec.executable, *(values.get(arg, arg) for arg in spec.arguments if compact or arg != "--compact")]


def scrubbed_adapter_env(
    base_env: Mapping[str, str] | None = None, *, whitelist: Collection[str] = (),
) -> dict[str, str]:
    if isinstance(whitelist, str) or len(whitelist) > len(_PAID_API_KEYS) or not _PAID_API_KEYS.issuperset(whitelist):
        raise ValueError("whitelist must contain only known paid API key names")
    clean = dict(os.environ if base_env is None else base_env)
    for key in _PAID_API_KEYS:
        if key not in whitelist:
            clean.pop(key, None)
    return clean


_MAX_USAGE_CHARS = 16 << 20
_MAX_USAGE_LINES = 200_000
_MAX_LINE_CHARS = 4 << 20
_Counts = tuple[int | None, int | None, float | None]


def _tokens(value: object) -> int | None:
    if isinstance(value, str) and len(value) <= 64 and re.fullmatch(r"[0-9]+", value):
        return int(value)
    return value if type(value) is int and value >= 0 else None


def _cost(value: object) -> float | None:
    if isinstance(value, str):
        if len(value) > 64:
            return None
        value = value.strip().removeprefix("$").removesuffix("USD").strip()
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _first(raw: dict, *names: str) -> object:
    return next((raw[key] for key in names if key in raw), None)


def _usage_values(raw: dict) -> _Counts:
    message = raw.get("message")
    nested = message if isinstance(message, dict) else raw
    usage = nested.get("usage")
    source = usage if isinstance(usage, dict) else nested
    tokens_in = _tokens(_first(source, "input", "input_tokens", "prompt_tokens", "tokens_in"))
    tokens_out = _tokens(_first(source, "output", "output_tokens", "completion_tokens", "tokens_out"))
    if tokens_in is None:
        tokens_in = _tokens(_first(raw, "input_tokens", "tokens_in"))
    if tokens_out is None:
        tokens_out = _tokens(_first(raw, "output_tokens", "tokens_out"))
    cost = _first(raw, "total_cost_usd", "cost_usd", "cost")
    if cost is None and source is not raw:
        cost = _first(source, "total_cost_usd", "cost_usd", "cost")
    return tokens_in, tokens_out, _cost(cost.get("total") if isinstance(cost, dict) else cost)



def _usage_reason(raw: dict) -> str | None:
    for key in ("exit_reason", "stopReason", "subtype", "stop_reason", "finish_reason", "status"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:80]
    return None


def _usage_apply(total: dict, values: _Counts, replace: bool = False) -> None:
    for key, value in zip(("tokens_in", "tokens_out", "cost_usd"), values, strict=True):
        if value is None:
            continue
        if replace or total[key] is None:
            total[key] = value
        else:
            total[key] += value


def _usage_omp_agent(event: dict) -> dict:
    total: dict = {"tokens_in": None, "tokens_out": None, "cost_usd": None}
    messages = event.get("messages")
    if not isinstance(messages, list):
        return total
    if len(messages) > 4096:
        raise ValueError("OMP agent_end exceeds 4096 messages")
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "assistant":
            _usage_apply(total, _usage_values(message))
            reason = _usage_reason(message)
            if reason:
                total["exit_reason"] = reason
    return total


def _usage_text(line: str, total: dict) -> str | None:
    footer = re.fullmatch(r"Agents:\s*([^;]{1,4096});\s*cost\s+\$([0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?)", line, re.IGNORECASE)
    if footer:
        cost = _cost(footer[2])
        if cost is not None:
            total["cost_usd"] = cost
        reasons = []
        for item in footer[1].split(","):
            agent, separator, status = item.rpartition(":")
            status = status.strip()
            if not separator or not agent.strip() or not status or len(status) > 80:
                return "unknown"
            reasons.append(status)
        return reasons[0] if reasons and all(reason == reasons[0] for reason in reasons) else "unknown"
    pair_patterns = (
        r"^(?:usage|tokens?)\s*:\s*([0-9]+)\s*(?:input|in|prompt)(?:\s+tokens?)?\s*[,;]\s*([0-9]+)\s*(?:output|out|completion)(?:\s+tokens?)?$",
        r"^usage\s*:\s*(?:input|in|prompt)(?:_tokens)?\s*=\s*([0-9]+)\s*[,;]\s*(?:output|out|completion)(?:_tokens)?\s*=\s*([0-9]+)$",
        r"^(?:usage\s*:\s*)?tokens_in\s*=\s*([0-9]+)\s+tokens_out\s*=\s*([0-9]+)(?:\s+cost_usd\s*=\s*(\S+))?$",
    )
    for pattern in pair_patterns:
        match = re.fullmatch(pattern, line, re.IGNORECASE)
        if match:
            _usage_apply(total, (_tokens(match[1]), _tokens(match[2]),
                                 _cost(match[3]) if match.lastindex == 3 else None), True)
            return None
    patterns = (
        (r"^(?:usage\s*:\s*)?(?:tokens?[ _](?:in|input)|input[ _]tokens?|prompt[ _]tokens?)(?:\s*[:=]\s*|\s+)([0-9]+)$", "tokens_in", True),
        (r"^(?:usage\s*:\s*)?(?:tokens?[ _](?:out|output)|output[ _]tokens?|completion[ _]tokens?)(?:\s*[:=]\s*|\s+)([0-9]+)$", "tokens_out", True),
        (r"^(?:total\s+)?cost(?:[_ ]usd)?(?:\s*[:=]\s*|\s+)(?:\$\s*)?([0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?)(?:\s*usd)?$", "cost_usd", False),
    )
    for pattern, key, integer in patterns:
        match = re.fullmatch(pattern, line, re.IGNORECASE)
        if match:
            value = _tokens(match[1]) if integer else _cost(match[1])
            if value is not None:
                total[key] = value
            return None
    match = re.fullmatch(r"^exit[_ ]reason\s*[:=]\s*([A-Za-z0-9_.-]{1,80})$", line, re.IGNORECASE)
    return match[1] if match else None


def _usage_custom_event(event: dict) -> tuple[_Counts, bool, str | None] | None:
    kind = event.get("type", event.get("event", ""))
    if not isinstance(kind, str):
        return None
    kind = kind.lower()
    final = ("final", "result", "summary", "done", "run_end", "agent_end", "usage_summary")
    delta = ("usage", "step_end", "message_end", "turn_end", "iteration_end")
    if kind and kind not in final and kind not in delta:
        return None
    values = _usage_values(event)
    if not kind and values == (None, None, None) and not _usage_reason(event):
        return None
    replace = not kind or kind in final or event.get("cumulative") is True
    return values, replace, _usage_reason(event) if replace else None


def parse_usage(name: str, stdout_text: str) -> dict[str, int | float | str | None]:
    if name not in SPECS:
        raise ValueError(f"unknown adapter: {name!r}")
    if not isinstance(stdout_text, str):
        raise TypeError("stdout_text must be str")
    if len(stdout_text) > _MAX_USAGE_CHARS:
        raise ValueError("adapter stdout exceeds the character limit")
    total: dict[str, Any] = {"tokens_in": None, "tokens_out": None, "cost_usd": None, "exit_reason": "unknown"}
    omp_seen = False
    omp_fallback = None
    for index, match in enumerate(re.finditer(r"[^\n]+", stdout_text)):
        if index >= _MAX_USAGE_LINES or match.end() - match.start() > _MAX_LINE_CHARS:
            raise ValueError("adapter stdout exceeds the line limit")
        line = match[0].strip()
        if not line:
            continue
        try:
            event = json.loads(line) if line.startswith("{") else None
        except (ValueError, RecursionError):
            event = None
        if not isinstance(event, dict):
            if name in ("mini-swarm", "custom-cmd"):
                reason = _usage_text(line, total)
                if reason is not None:
                    total["exit_reason"] = reason
            continue
        event_kind = event.get("type")
        if name == "omp":
            if event_kind == "message_end":
                message = event.get("message")
                if isinstance(message, dict) and message.get("role") == "assistant":
                    omp_seen = True
                    _usage_apply(total, _usage_values(event))
                    reason = _usage_reason(message)
                    if reason is not None:
                        total["exit_reason"] = reason
            elif event_kind == "agent_end":
                if not omp_seen:
                    omp_fallback = _usage_omp_agent(event)
                reason = _usage_reason(event)
                if reason is not None:
                    total["exit_reason"] = reason
        elif name == "claude-code" and event_kind == "result":
            _usage_apply(total, _usage_values(event), True)
            reason = _usage_reason(event)
            if reason is not None:
                total["exit_reason"] = reason
            elif event.get("is_error") is True:
                total["exit_reason"] = "error"
        elif name == "codex" and event_kind in ("turn.completed", "turn.failed"):
            _usage_apply(total, _usage_values(event))
            total["exit_reason"] = event_kind[5:]
        elif name in ("mini-swarm", "custom-cmd"):
            parsed = _usage_custom_event(event)
            if parsed is not None:
                values, replace, reason = parsed
                _usage_apply(total, values, replace)
                if reason is not None:
                    total["exit_reason"] = reason
    if not omp_seen and omp_fallback is not None:
        if total["exit_reason"] != "unknown":
            omp_fallback.pop("exit_reason", None)
        total.update(omp_fallback)
    if total["cost_usd"] is not None and not math.isfinite(total["cost_usd"]):
        total["cost_usd"] = None
    return total


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.harness_adapters",
        description="Inspect harness adapters without starting a harness or contacting a provider.",
        epilog=(
            "Launch argv with cwd=workdir, timeout=timeout_s, and env=scrubbed_adapter_env(). "
            "Pass whitelist by keyword to retain specific paid API keys. Only mini-swarm uses "
            "compact and max_workers. custom-cmd is a PATH executable with the interface "
            "'custom-cmd --model MODEL -- PROMPT'."
        ),
        allow_abbrev=False,
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--list", dest="mode", action="store_const", const="list",
                        help="list the adapter names and executables (default)")
    action.add_argument("--check", dest="mode", action="store_const", const="check",
                        help="check which adapter executables are available on PATH")
    action.add_argument("--probe", choices=tuple(SPECS), metavar="NAME",
                        help="locate one executable and show its example argument vector")
    parser.set_defaults(mode="list")
    parser.add_argument("--json", action="store_true", help="print a JSON report")
    parser.add_argument("--strict", action="store_true", help="exit 1 for a missing executable")
    parser.add_argument("--out", type=Path, help="also write the printed report to this file")
    return parser


class _AdapterRow(TypedDict):
    name: str
    executable: str
    status: NotRequired[str]
    path: NotRequired[str | None]
    argv: NotRequired[list[str]]


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    mode = "probe" if args.probe else args.mode
    names = (args.probe,) if args.probe else tuple(SPECS)
    rows: list[_AdapterRow] = []
    for name in names:
        exe = SPECS[name].executable
        row: _AdapterRow = {"name": name, "executable": exe}
        if mode != "list":
            row["path"] = shutil.which(exe)
            row["status"] = "available" if row["path"] is not None else "missing"
        if mode == "probe":
            row["argv"] = build_argv(name, "example-model", "Describe this workspace.", Path("/workspace"))
        rows.append(row)
    ok = all(row.get("status") != "missing" for row in rows)
    if args.json:
        text = json.dumps({"mode": mode, "ok": ok, "adapters": rows}, sort_keys=True, allow_nan=False)
    else:
        text = "\n".join(_adapter_line(row) for row in rows)
    if args.out is not None:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            parser.error(str(exc))
    print(text)
    return int(args.strict and not ok)


def _adapter_line(row: _AdapterRow) -> str:
    text = f"{row['name']}: {row['executable']}"
    if "status" in row:
        text += f" ({row['status']})"
    if path := row.get("path"):
        text += f" at {path}"
    if "argv" in row:
        text += "\n  argv: " + json.dumps(row["argv"])
    return text


def _dst_commands(root: Path) -> None:
    from unittest.mock import patch

    cwd = root / "workspace with spaces"
    model, prompt = "provider/model", "--literal prompt\n'quoted' {model}"
    expected = {
        "omp": ["omp", "-p", "--model", model, "--cwd", str(cwd.absolute()), "--max-time", "90", "--no-pty", "--mode=json", "--", prompt],
        "mini-swarm": ["swarm", "--model", model, "--agents", "2", "--time", "1.5", "--exit-immediately", "--compact", "--task", prompt],
        "claude-code": ["claude", "--print", "--model", model, "--output-format=json", "--", prompt],
        "codex": ["codex", "exec", "--model", model, "--cd", str(cwd.absolute()), "--sandbox", "workspace-write", "--json", "--", prompt],
        "custom-cmd": ["custom-cmd", "--model", model, "--", prompt],
    }
    assert SPECS.keys() == expected.keys()
    for name, args in expected.items():
        assert build_argv(name, model, prompt, cwd, compact=name == "mini-swarm", max_workers=2, timeout_s=90) == args
    default = build_argv("mini-swarm", model, prompt, cwd)
    assert "--compact" not in default and default[default.index("--agents") + 1] == "3"
    assert default[default.index("--time") + 1] == "5.0"
    keys = [p + "_API_KEY" for p in ("ANTHROPIC", "OPENAI", "GEMINI", "GOOGLE", "OPENROUTER", "XAI", "DEEPSEEK")]
    public = {"PATH": "/bin", "LANG": "C"}
    source = {**public, **dict.fromkeys(keys, "fixture-value")}
    for key in keys:
        assert scrubbed_adapter_env(source, whitelist=(key,)) == {**public, key: "fixture-value"}
    with patch.dict(os.environ, source, clear=True):
        assert scrubbed_adapter_env() == public and scrubbed_adapter_env({}) == {}
        assert dict(os.environ) == source
    assert source == {**public, **dict.fromkeys(keys, "fixture-value")}


def _dst_usage() -> None:
    omp = "\n".join((
        '{"type":"message_end","message":{"role":"user","content":"tokens_in: 999"}}',
        '{"type":"message_end","message":{"role":"assistant","stopReason":"tool_use","usage":{"input":10,"output":2,"cost":{"total":0.01}}}}',
        '{"type":"message_end","message":{"role":"assistant","stopReason":"end_turn","usage":{"input":5,"output":3,"cost":{"total":0.02}}}}',
        '{"type":"agent_end","messages":[{"role":"assistant","usage":{"input":15,"output":5,"cost":{"total":0.03}}}]}'))
    assert parse_usage("omp", omp) == {"tokens_in": 15, "tokens_out": 5, "cost_usd": 0.03, "exit_reason": "end_turn"}
    fallback = '{"type":"agent_end","messages":[{"role":"assistant","usage":{"input":7,"output":2}}]}'
    assert parse_usage("omp", fallback) == {"tokens_in": 7, "tokens_out": 2, "cost_usd": None, "exit_reason": "unknown"}
    claude = '{"type":"result","subtype":"success","total_cost_usd":0.125,"usage":{"input_tokens":100,"output_tokens":20,"cache_read_input_tokens":900}}'
    assert parse_usage("claude-code", claude) == {"tokens_in": 100, "tokens_out": 20, "cost_usd": 0.125, "exit_reason": "success"}
    codex = '\n'.join(('{"type":"turn.completed","usage":{"input_tokens":11,"output_tokens":4}}',
                       '{"type":"turn.completed","usage":{"input_tokens":7,"output_tokens":2}}',
                       '{"type":"turn.failed","error":{"message":"stopped"}}'))
    assert parse_usage("codex", codex) == {"tokens_in": 18, "tokens_out": 6, "cost_usd": None, "exit_reason": "failed"}
    swarm = '\n'.join(('{"type":"usage","usage":{"prompt_tokens":4,"completion_tokens":1},"cost_usd":0.01}',
                       '{"type":"final","usage":{"prompt_tokens":9,"completion_tokens":3},"cost_usd":0.02,"status":"done"}'))
    assert parse_usage("mini-swarm", swarm) == {"tokens_in": 9, "tokens_out": 3, "cost_usd": 0.02, "exit_reason": "done"}
    text = 'input tokens: 12\noutput tokens: 4\nCost: $0.075\nExit reason: completed'
    assert parse_usage("custom-cmd", text) == {"tokens_in": 12, "tokens_out": 4, "cost_usd": 0.075, "exit_reason": "completed"}
    noise = "Cost:" + " " * 16_384 + "unreported"
    assert parse_usage("custom-cmd", noise + "\nTokens out 3")["tokens_out"] == 3
    compact = 'Usage: tokens_in=8 tokens_out=2 cost_usd=0.01'
    assert parse_usage("custom-cmd", compact)["cost_usd"] == 0.01
    footer = 'Agents: alpha: completed; cost $0.1234'
    assert parse_usage("mini-swarm", footer) == {"tokens_in": None, "tokens_out": None, "cost_usd": 0.1234, "exit_reason": "completed"}
    mixed = 'Agents: alpha: completed, beta: failed; cost $0.5678'
    assert parse_usage("mini-swarm", mixed) == {"tokens_in": None, "tokens_out": None, "cost_usd": 0.5678, "exit_reason": "unknown"}
    bad = 'I used tokens_in: 999\ntokens_in: -4\ntokens_out: NaN\nCost: $NaN\n{"type":null,"usage":{"input_tokens":-2,"output_tokens":3},"cost_usd":Infinity}'
    assert parse_usage("custom-cmd", bad) == {"tokens_in": None, "tokens_out": None, "cost_usd": None, "exit_reason": "unknown"}
    exact = '{"type":"final","usage":{"input_tokens":9007199254740993,"output_tokens":0}}'
    assert parse_usage("custom-cmd", exact)["tokens_in"] == 9007199254740993
    overflow = '\n'.join(('{"type":"usage","cost_usd":1e308}', '{"type":"usage","cost_usd":1e308}'))
    assert parse_usage("mini-swarm", overflow)["cost_usd"] is None
    assert parse_usage("omp", '{not json}\nplain tokens_in: 100')["tokens_in"] is None
    assert parse_usage("codex", '{"type":"token_count","usage":{"input_tokens":999}}')["tokens_in"] is None
    assert parse_usage("custom-cmd", '{"type":[]}')["tokens_in"] is None
    assert set(parse_usage("mini-swarm", "")) == {"tokens_in", "tokens_out", "cost_usd", "exit_reason"}
    for faulty_name, faulty_text in (("unknown", ""), ("omp", "x" * (_MAX_LINE_CHARS + 1))):
        try:
            parse_usage(faulty_name, faulty_text)
            raise AssertionError("fault accepted")
        except ValueError:
            pass


def _dst_cli_call(*argv: str) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path) -> None:
    from unittest.mock import patch

    code, help_text, errors = _dst_cli_call("--help")
    assert code == 0 and not errors
    assert all(flag in help_text for flag in ("--list", "--check", "--probe", "--json", "--strict", "--out"))
    for args in (("--probe", "absent"), ("--check", "--list"), ("--out", str(root))):
        code, output, errors = _dst_cli_call(*args)
        assert code == 2 and not output and errors
    out = root / "reports" / "inventory.json"
    with patch.dict(os.environ, {"PATH": str(root)}):
        code, output, errors = _dst_cli_call("--list", "--strict", "--json", "--out", str(out))
        assert code == 0 and not errors and out.read_text(encoding="utf-8") == output
        assert [row["name"] for row in json.loads(output)["adapters"]] == list(SPECS)
        assert _dst_cli_call("--check")[0] == 0 and _dst_cli_call("--check", "--strict")[0] == 1
        rng = random.Random(2403)
        names = list(SPECS)
        rng.shuffle(names)
        installed = set()
        for name in names:
            exe = SPECS[name].executable
            path = root / exe
            path.touch(mode=0o600)
            code, output, errors = _dst_cli_call("--probe", name, "--strict", "--json")
            row, = json.loads(output)["adapters"]
            assert code == 1 and not errors and row["name"] == name and row["status"] == "missing"
            path.chmod(0o700)
            installed.add(name)
            code, output, errors = _dst_cli_call("--probe", name, "--strict")
            assert code == 0 and not errors and str(path) in output and "argv:" in output
            code, output, errors = _dst_cli_call("--check", "--strict", "--json")
            report = json.loads(output)
            assert not errors and report["ok"] == (len(installed) == len(names))
            assert code == int(not report["ok"])
            assert {r["name"] for r in report["adapters"] if r["status"] == "available"} == installed


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="harness-adapters-") as temp:
        scratch = Path(temp)
        _dst_commands(scratch)
        _dst_usage()
        _dst_cli(scratch)


if __name__ == "__main__":
    raise SystemExit(main())
