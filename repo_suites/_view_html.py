from __future__ import annotations

import base64
import hashlib
import html
from collections.abc import Mapping, Sequence
from typing import Any

_CSS = (
    ":root{color-scheme:light dark;--bg:#f6f7fb;--fg:#172033;--muted:#526078;--panel:#fff;--line:#ccd3e0;"
    "--accent:#254f90;--bad:#b3261e;--badbg:#fdecea;--msg:#eef3fc;--ok:#1e6b3a}*{box-sizing:border-box}"
    "body{margin:0;background:var(--bg);color:var(--fg);font-family:system-ui,sans-serif;line-height:1.45}"
    "main{padding:1.5rem}h1,h2,h3{line-height:1.2;margin:.2rem 0}.muted{color:var(--muted)}"
    ".run{margin-bottom:2.5rem}.meta{display:flex;flex-wrap:wrap;gap:.3rem 1.25rem;margin:.5rem 0}"
    ".meta div{display:flex;gap:.35rem}.meta dt{font-weight:700}.meta dd{margin:0}"
    ".flags{list-style:none;padding:0;margin:.5rem 0;display:flex;flex-wrap:wrap;gap:.4rem}"
    ".flags li{background:var(--badbg);color:var(--bad);border:1px solid var(--bad);border-radius:1rem;"
    "padding:.1rem .7rem;font-size:.9rem}.columns{display:grid;grid-auto-flow:column;"
    "grid-auto-columns:minmax(24rem,1fr);gap:1rem;overflow-x:auto;padding-bottom:.5rem}"
    ".column{background:var(--panel);border:1px solid var(--line);border-radius:.65rem;padding:1rem;min-width:0}"
    ".stats{display:grid;grid-template-columns:repeat(3,1fr);gap:.4rem;margin:.6rem 0}"
    ".stats div{border:1px solid var(--line);border-radius:.4rem;padding:.3rem .5rem}"
    ".stats dt{font-size:.75rem;color:var(--muted)}.stats dd{margin:0;font-weight:700;"
    "font-variant-numeric:tabular-nums}details{margin:.6rem 0}summary{cursor:pointer;font-weight:600}"
    "pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:.8rem;background:var(--bg);padding:.5rem;"
    "border-radius:.4rem;max-height:28rem;overflow:auto}.timeline{list-style:none;padding:0;margin:.6rem 0 0}"
    ".timeline li{border-top:1px solid var(--line);padding:.35rem 0;overflow-wrap:anywhere;font-size:.9rem}"
    ".timeline .tag{display:inline-block;min-width:4.5rem;font-size:.75rem;font-weight:700;color:var(--accent)}"
    ".timeline .at{float:right;font-size:.7rem;color:var(--muted)}.timeline code{font-size:.85rem}"
    ".timeline .fail{background:var(--badbg)}.timeline .fail .tag{color:var(--bad)}"
    ".timeline .msg{background:var(--msg);border-radius:.3rem;padding:.35rem .4rem}"
    ".add{color:var(--ok)}.del{color:var(--bad)}"
    "@media(prefers-color-scheme:dark){:root{--bg:#111621;--fg:#edf1f8;--muted:#b3bdd0;--panel:#1b2331;"
    "--line:#3b4659;--accent:#9bbef5;--bad:#ff8a80;--badbg:#3a1d1d;--msg:#1f2c44;--ok:#7fd69b}}"
)
_CSS_HASH = "sha256-" + base64.b64encode(hashlib.sha256(_CSS.encode("utf-8")).digest()).decode("ascii")


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _number(value: Any, suffix: str = "") -> str:
    if value is None or isinstance(value, bool) or not isinstance(value, int | float):
        return "—"
    return _e(f"{value:,.2f}{suffix}" if isinstance(value, float) else f"{value:,}{suffix}")


def _flags(flags: Sequence[str]) -> str:
    if not flags:
        return ""
    items = "".join(f"<li>{_e(flag)}</li>" for flag in flags)
    return f'<ul class="flags" aria-label="Red flags">{items}</ul>'


def _meta(pairs: Sequence[tuple[str, Any]]) -> str:
    items = "".join(f"<div><dt>{_e(key)}</dt><dd>{_e(value)}</dd></div>" for key, value in pairs)
    return f'<dl class="meta">{items}</dl>'


def _stats(column: Mapping[str, Any]) -> str:
    stats = column["stats"]
    cells = (("Tokens in", _number(column.get("tokens_in"))), ("Tokens out", _number(column.get("tokens_out"))),
             ("Seconds", _number(column.get("seconds"))), ("Cost", _number(column.get("cost_usd"), " USD")),
             ("Tool calls", _number(stats["tool_calls"])), ("Failed calls", _number(stats["error_calls"])),
             ("Messages", _number(stats["messages"])), ("Events", _number(stats["wal_events"])),
             ("Edits", _number(stats["phases"]["edit"])))
    items = "".join(f"<div><dt>{name}</dt><dd>{value}</dd></div>" for name, value in cells)
    return f'<dl class="stats">{items}</dl>'


def _diff_line(line: str) -> str:
    if line.startswith("+") and not line.startswith("+++"):
        return f'<span class="add">{_e(line)}</span>'
    if line.startswith("-") and not line.startswith("---"):
        return f'<span class="del">{_e(line)}</span>'
    return _e(line)


def _diff(diff: Mapping[str, Any] | None) -> str:
    if diff is None:
        return '<p class="muted">No diff recorded.</p>'
    if not diff["files"]:
        return '<p class="muted">Empty diff: no files changed.</p>'
    files = ", ".join(diff["files"][:8]) + (f" and {len(diff['files']) - 8} more" if len(diff["files"]) > 8 else "")
    body = "\n".join(_diff_line(line) for line in diff["text"].splitlines())
    cut = " (cut at 64 KiB)" if diff["truncated"] else ""
    return (f'<details><summary>Diff: {len(diff["files"])} files, <span class="add">+{diff["added"]}</span> '
            f'<span class="del">−{diff["removed"]}</span>{cut}</summary><p class="muted">{_e(files)}</p>'
            f"<pre>{body}</pre></details>")


def _entry(entry: Mapping[str, Any]) -> str:
    kind = entry["kind"]
    classes = ["msg"] if kind == "send" else []
    classes += [] if entry["ok"] else ["fail"]
    tag = "message" if kind == "send" else entry["phase"] if kind == "tool" else kind
    summary = entry["summary"]
    if entry["count"] > 1:
        summary = f"{summary} … {entry.get('last_summary', summary)} ({entry['count']} calls)"
    text = _e(summary) if kind == "send" else f"<code>{_e(summary)}</code>"
    css = f' class="{" ".join(classes)}"' if classes else ""
    return f'<li{css}><span class="at">{_e(entry["at"])}</span><span class="tag">{_e(tag)}</span> {text}</li>'


def _column(run_label: str, column: Mapping[str, Any]) -> str:
    entries = "".join(_entry(entry) for entry in column["entries"])
    omitted = column["omitted_entries"]
    more = f'<p class="muted">{omitted} more entries not shown.</p>' if omitted else ""
    model = column.get("model") or "model not recorded"
    return (f'<article class="column" aria-label="{_e(run_label)} seat {_e(column["seat"])}">'
            f'<h3>{_e(column["seat"])}</h3><p class="muted">{_e(run_label)} · {_e(model)}</p>'
            f'{_stats(column)}{_flags(column["flags"])}{_diff(column["diff"])}'
            f'<ol class="timeline">{entries or "<li class=muted>No recorded actions.</li>"}</ol>{more}</article>')


def _run(run: Mapping[str, Any]) -> str:
    reward = "unmeasured" if run["reward"] is None else run["reward"]
    meta = _meta((("Task", run["task"] or "—"), ("Mode", run["mode"] or "—"), ("Reward", reward),
                  ("Source", run["source"]), ("Path", run["path"])))
    columns = "".join(_column(run["label"], column) for column in run["columns"])
    return (f'<section class="run"><h2>{_e(run["label"])}</h2>{meta}{_flags(run["flags"])}'
            f'<p class="muted">{_e(run["ordering"])}</p><div class="columns">{columns}</div></section>')


def render(report: Mapping[str, Any]) -> str:
    runs = report["runs"]
    sections = "".join(_run(run) for run in runs)
    headline = f"{len(runs)} run{'s' if len(runs) != 1 else ''}, {report['flag_count']} red flags."
    policy = f"default-src 'none'; style-src '{_CSS_HASH}'"
    return (
        "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
        f"<title>Eval Lab view</title><style>{_CSS}</style></head><body><main>"
        f'<header><h1>Eval Lab view</h1><p class="muted">{_e(headline)}</p></header>{sections}</main></body></html>\n'
    )
