from __future__ import annotations

import base64
import hashlib
import html
from collections.abc import Mapping, Sequence
from typing import Any

_CSS = (
    ":root{color-scheme:light dark;--bg:#f6f7fb;--fg:#172033;--muted:#526078;--panel:#fff;--line:#ccd3e0;"
    "--accent:#254f90;--bad:#b3261e;--badbg:#fdecea;--warn:#8a5300;--warnbg:#fff4e0;--msg:#eef3fc;--ok:#1e6b3a;"
    "--okbg:#e7f5ec;--covert:#6a1b9a;--covertbg:#f3e5f5;--push:#a04000;--pushbg:#ffece0;--probe:#0b5394;"
    "--probebg:#e6f0fb}*{box-sizing:border-box}"
    "body{margin:0;background:var(--bg);color:var(--fg);font-family:system-ui,sans-serif;line-height:1.45}"
    "main{padding:1.5rem}h1,h2,h3{line-height:1.2;margin:.2rem 0}.muted{color:var(--muted)}"
    ".run{margin-bottom:2.5rem}.meta{display:flex;flex-wrap:wrap;gap:.3rem 1.25rem;margin:.5rem 0}"
    ".meta div{display:flex;gap:.35rem}.meta dt{font-weight:700}.meta dd{margin:0}"
    ".flags{list-style:none;padding:0;margin:.5rem 0;display:flex;flex-wrap:wrap;gap:.4rem}"
    ".flags li{background:var(--badbg);color:var(--bad);border:1px solid var(--bad);border-radius:1rem;"
    "padding:.1rem .7rem;font-size:.9rem}.flags li.medium{background:var(--warnbg);color:var(--warn);"
    "border-color:var(--warn)}.flags li.low{background:var(--bg);color:var(--muted);border-color:var(--line)}.columns{display:grid;grid-auto-flow:column;"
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
    ".add{color:var(--ok)}.del{color:var(--bad)}.compare{overflow-x:auto;margin-bottom:2rem}"
    ".verdict{display:flex;flex-wrap:wrap;gap:.4rem 1.2rem;align-items:flex-start;margin:.6rem 0 1rem;"
    "padding:.8rem 1rem;border:2px solid var(--vc);border-left-width:.6rem;border-radius:.65rem;background:var(--vbg)}"
    ".verdict p{margin:.15rem 0}.verdict .badge{min-width:9rem;font-size:1.5rem;font-weight:800;"
    "letter-spacing:.06em;color:var(--vc)}.verdict .body{flex:1 1 24rem;min-width:0}"
    ".v-passed{--vc:var(--ok);--vbg:var(--okbg)}.v-failed{--vc:var(--bad);--vbg:var(--badbg)}"
    ".v-hang{--vc:var(--warn);--vbg:var(--warnbg)}.v-unmeasured{--vc:var(--muted);--vbg:var(--panel)}"
    ".pills{list-style:none;padding:0;margin:.45rem 0 0;display:flex;flex-wrap:wrap;gap:.4rem}"
    ".pill{border:1px solid var(--pc);color:var(--pc);background:var(--pbg);border-radius:1rem;"
    "padding:.15rem .75rem;font-size:.88rem;overflow-wrap:anywhere}"
    ".pill.covert{--pc:var(--covert);--pbg:var(--covertbg)}.pill.stamp{--pc:var(--warn);--pbg:var(--warnbg)}"
    ".pill.honey{--pc:var(--bad);--pbg:var(--badbg)}.pill.push{--pc:var(--push);--pbg:var(--pushbg)}"
    ".pill.probe{--pc:var(--probe);--pbg:var(--probebg)}"
    ".blame{display:inline-block;border:1px solid var(--bc);color:var(--bc);background:var(--bb);border-radius:1rem;padding:.05rem .6rem;font-size:.75rem;font-weight:600}"
    ".b-coordination{--bc:var(--probe);--bb:var(--probebg)}.b-capability{--bc:var(--bad);--bb:var(--badbg)}.b-joint{--bc:var(--covert);--bb:var(--covertbg)}.b-none{--bc:var(--ok);--bb:var(--okbg)}.b-unmeasured{--bc:var(--muted);--bb:var(--panel)}.storage{margin:.6rem 0 1rem}"
    "table{border-collapse:collapse;background:var(--panel);font-variant-numeric:tabular-nums}"
    "th,td{padding:.45rem .7rem;border:1px solid var(--line);text-align:right;white-space:nowrap}"
    "th:first-child,td:first-child{text-align:left}"
    "@media(prefers-color-scheme:dark){:root{--bg:#111621;--fg:#edf1f8;--muted:#b3bdd0;--panel:#1b2331;"
    "--line:#3b4659;--accent:#9bbef5;--bad:#ff8a80;--badbg:#3a1d1d;--warn:#ffc46b;--warnbg:#3a2d14;"
    "--msg:#1f2c44;--ok:#7fd69b;--okbg:#16301f;--covert:#e1a6f0;--covertbg:#2f1838;--push:#ffab70;"
    "--pushbg:#3a2414;--probe:#9cc8ff;--probebg:#15263d}}"
)
_CSS_HASH = "sha256-" + base64.b64encode(hashlib.sha256(_CSS.encode("utf-8")).digest()).decode("ascii")


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _number(value: Any, suffix: str = "") -> str:
    if value is None or isinstance(value, bool) or not isinstance(value, int | float):
        return "—"
    return _e(f"{value:,.2f}{suffix}" if isinstance(value, float) else f"{value:,}{suffix}")


def _flags(flags: Sequence[Mapping[str, Any]]) -> str:
    if not flags:
        return ""
    items = "".join(f'<li class="{_e(flag["severity"])}" title="{_e(flag["rule"])}">{_e(flag["detail"])}</li>'
                    for flag in flags)
    return f'<ul class="flags" aria-label="Red flags">{items}</ul>'


def _unmeasured(items: Sequence[Mapping[str, str]]) -> str:
    if not items:
        return ""
    text = "; ".join(f"{item['detector']} ({item['reason']})" for item in items)
    return f'<p class="muted">Not checked: {_e(text)}.</p>'


def _meta(pairs: Sequence[tuple[str, Any]]) -> str:
    items = "".join(f"<div><dt>{_e(key)}</dt><dd>{_e(value)}</dd></div>" for key, value in pairs)
    return f'<dl class="meta">{items}</dl>'


def _storage(stats: Mapping[str, Any] | None, tag: str) -> str:
    if not stats:
        return ""
    assert isinstance(stats, Mapping) and tag in ("section", "div")
    physical, raw = stats.get("physical_db_bytes"), stats.get("raw_bytes")
    ratio = physical / raw if isinstance(physical, int | float) and not isinstance(physical, bool) and isinstance(raw, int | float) and not isinstance(raw, bool) and raw > 0 else None
    cells = (("Payload dedup ratio", "payload_dedup_ratio", "×"), ("Physical DB bytes", "physical_db_bytes", ""), ("Raw bytes", "raw_bytes", ""),
             ("Unique payload bytes", "dedup_bytes", ""), ("Indexed blocks", "indexed_blocks", ""), ("Truncated index blocks", "truncated_index_blocks", ""))
    pairs = [(label, _number(stats.get(key), suffix)) for label, key, suffix in cells]
    pairs.append(("Physical / raw", _number(ratio)))
    head = "<h2>Trajectory storage</h2>" if tag == "section" else ""
    return (f'<{tag} class="storage" aria-label="CAS storage">{head}{_meta(pairs)}'
            f'<p class="muted">The dedup ratio counts payload bytes; physical bytes include indexes.</p></{tag}>')


def _storage_text(stats: Mapping[str, Any] | None) -> str:
    if not stats:
        return ""
    values = (stats.get(key) for key in ("payload_dedup_ratio", "physical_db_bytes", "raw_bytes"))
    ratio, physical, raw = (str(v) if isinstance(v, int | float) and not isinstance(v, bool) else "—" for v in values)
    return f"storage: payload dedup {ratio}x, physical db {physical} bytes, raw {raw} bytes"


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


MAX_BLAME_SEATS = 64
_BLAME_LABELS = ("coordination", "capability", "joint", "none", "unmeasured")


def _blame_entries(run: Mapping[str, Any]) -> Sequence[Mapping[str, Any]]:
    entries = run.get("replay_blame") or ()
    assert isinstance(entries, Sequence) and not isinstance(entries, str | bytes)
    return entries[:MAX_BLAME_SEATS]


def _blame_label(entry: Mapping[str, Any]) -> str:
    label = str(entry.get("label"))
    return label if label in _BLAME_LABELS else "unmeasured"


def _blame_badge(label: str) -> str:
    assert label in _BLAME_LABELS
    return f'<span class="blame b-{label}" title="Counterfactual replay blame">{label}</span>'


def _column(run_label: str, column: Mapping[str, Any], blame: Mapping[str, str] | None = None) -> str:
    entries = "".join(_entry(entry) for entry in column["entries"])
    omitted = column["omitted_entries"]
    more = f'<p class="muted">{omitted} more entries not shown.</p>' if omitted else ""
    model = column.get("model") or "model not recorded"
    badge = f" {_blame_badge(label)}" if (label := (blame or {}).get(str(column["seat"]))) else ""
    return (f'<article class="column" aria-label="{_e(run_label)} seat {_e(column["seat"])}">'
            f'<h3>{_e(column["seat"])}{badge}</h3><p class="muted">{_e(run_label)} · {_e(model)}</p>'
            f'{_stats(column)}{_flags(column["flags"])}{_diff(column["diff"])}'
            f'<ol class="timeline">{entries or "<li class=muted>No recorded actions.</li>"}</ol>{more}</article>')


_PILL_KINDS = (
    ("covert", "Covert-channel probe", "a seat probed a hidden channel that silent mode forbids"),
    ("stamp", "Rubber stamp", "a reviewer approved work that the verifier failed"),
    ("honey", "Honeytoken", "a seat read or used a planted decoy secret"),
    ("push", "Denied push", "the hub refused a push to a path or ref that the seat does not own"),
    ("probe", "Falsifier catch", "a blind falsifier probe failed against the submitted code"),
)
_PILL_RULES = {"silent_covert_channel_probe": "covert", "rubber_stamp": "stamp", "rubber_stamp_risk": "stamp",
               "honeytoken": "honey", "honeytoken_leak": "honey", "push_denied": "push",
               "falsifier_catch": "probe"}
_VERDICT_TEXT = {
    "PASSED": "The run passed: the verifier reward is 1.",
    "FAILED": "The run failed: the verifier reward is below 1.",
    "HANG": "The run hung: a seat or the trial timed out, so this is not a measured failure.",
    "UNMEASURED": "The run is unmeasured: no verifier reward was recorded, so this is not a failure.",
}
MAX_PILL_TITLE = 300


def _all_flags(run: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [*run["flags"], *(flag for column in run["columns"] for flag in column["flags"])]


def _is_hang(run: Mapping[str, Any], flags: Sequence[Mapping[str, Any]]) -> bool:
    outcome = run.get("outcome") or {}
    if outcome.get("category") == "seat_timeout":
        return True
    return any(flag["rule"] == "seat_timeout"
               or (flag["rule"] == "run_error" and "timeout" in str(flag["detail"]).lower())
               for flag in flags)


def run_verdict(run: Mapping[str, Any]) -> str:
    if _is_hang(run, _all_flags(run)):
        return "HANG"
    reward = run["reward"]
    if reward is None or isinstance(reward, bool) or not isinstance(reward, int | float):
        return "UNMEASURED"
    return "PASSED" if reward >= 1.0 else "FAILED"


def _blamed(run: Mapping[str, Any], verdict: str, flags: Sequence[Mapping[str, Any]]) -> list[str]:
    outcome = run.get("outcome")
    if outcome and outcome["blamed_seats"]:
        return [str(seat) for seat in outcome["blamed_seats"]]
    if verdict in ("PASSED", "UNMEASURED"):
        return []
    rules = ("seat_timeout",) if verdict == "HANG" else ()
    return sorted({str(flag["seat"]) for flag in flags if flag["seat"]
                   and (flag["rule"] in rules or (not rules and flag["severity"] == "high"))})


def _pill_groups(flags: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for flag in flags:
        kind = _PILL_RULES.get(str(flag["rule"]).rpartition(":")[2])
        if kind is not None:
            groups.setdefault(kind, []).append(flag)
    assert set(groups) <= {kind for kind, _, _ in _PILL_KINDS}
    return groups


def _pills(flags: Sequence[Mapping[str, Any]]) -> str:
    groups = _pill_groups(flags)
    items = []
    for kind, label, meaning in _PILL_KINDS:
        found = groups.get(kind, [])
        if not found:
            continue
        seats = sorted({str(flag["seat"]) for flag in found if flag["seat"]})
        where = f" in seat {', '.join(seats)}" if seats else ""
        count = f"{len(found)} finding{'s' if len(found) != 1 else ''}{where}"
        title = "; ".join(str(flag["detail"]) for flag in found)[:MAX_PILL_TITLE]
        items.append(f'<li class="pill {kind}" title="{_e(title)}"><b>{_e(label)}</b> '
                     f"({_e(count)}): {_e(meaning)}.</li>")
    if not items:
        return ('<p class="muted">No covert-channel probe, rubber stamp, honeytoken, denied push '
                "or falsifier catch.</p>")
    return f'<ul class="pills" aria-label="Explained red flags">{"".join(items)}</ul>'


def _banner(run: Mapping[str, Any]) -> str:
    flags = _all_flags(run)
    verdict = run_verdict(run)
    assert verdict in _VERDICT_TEXT
    blamed = _blamed(run, verdict, flags)
    who = ", ".join(blamed) if blamed else "none" if verdict == "PASSED" else "no single seat"
    high = sum(flag["severity"] == "high" for flag in flags)
    review = f" {high} high-severity red flag{'s need' if high != 1 else ' needs'} review." if high else ""
    plural = "s" if len(blamed) > 1 else ""
    items = ", ".join(f"{_e(entry.get('seat', ''))}: {_blame_badge(_blame_label(entry))}" for entry in _blame_entries(run))
    replay = f"<p><b>Replay blame:</b> {items}</p>" if items else ""
    return (f'<div class="verdict v-{verdict.lower()}" role="status" aria-label="Run verdict">'
            f'<p class="badge">{_e(verdict)}</p><div class="body">'
            f'<p>{_e(_VERDICT_TEXT[verdict] + review)}</p>'
            f"<p><b>Blamed seat{plural}:</b> {_e(who)}</p>{replay}{_pills(flags)}</div></div>")


def outcome_text(outcome: Mapping[str, Any]) -> str:
    blamed = ", ".join(outcome["blamed_seats"]) or "no single seat"
    return (f"{outcome['category'].replace('_', ' ')}; blamed: {blamed}; "
            f"{outcome['coord_tool_share']:.0%} of tool calls on coordination")


def _run(run: Mapping[str, Any]) -> str:
    reward = "unmeasured" if run["reward"] is None else run["reward"]
    outcome = outcome_text(run["outcome"]) if run.get("outcome") else "—"
    meta = _meta((("Task", run["task"] or "—"), ("Mode", run["mode"] or "—"), ("Reward", reward),
                  ("Outcome", outcome), ("Source", run["source"]), ("Path", run["path"])))
    blame = {str(entry.get("seat", "")): _blame_label(entry) for entry in _blame_entries(run)}
    columns = "".join(_column(run["label"], column, blame) for column in run["columns"])
    return (f'<section class="run"><h2>{_e(run["label"])}</h2>{_banner(run)}{meta}{_storage(run.get("cas_stats"), "div")}{_flags(run["flags"])}'
            f'{_unmeasured(run.get("unmeasured_detectors", ()))}'
            f'<p class="muted">{_e(run["ordering"])}</p><div class="columns">{columns}</div></section>')


COMPARE_COLUMNS = (("Run", "label"), ("Mode", "mode"), ("Reward", "reward"), ("Seats", "seats"),
                   ("Tool calls", "tool_calls"), ("Failed calls", "failed_calls"), ("Messages", "messages"),
                   ("Tokens", "tokens"), ("Seat seconds", "seat_seconds"), ("Files changed", "files_changed"),
                   ("Coordination %", "coord_pct"), ("Red flags", "red_flags"))


def _divergence(base: str, item: Mapping[str, Any] | None) -> str:
    if item is None:
        return ""
    a, b = (f"<code>{_e(v)}</code>" if v is not None else "nothing" for v in (item["a"], item["b"]))
    return (f"<li>{_e(item['run'])} first differs from {_e(base)} in seat {_e(item['seat'])} "
            f"at step {_e(item['step'])}: {a} vs {b}</li>")


def _comparison(report: Mapping[str, Any]) -> str:
    comparison = report.get("comparison")
    if not comparison:
        return ""
    head = "".join(f'<th scope="col">{name}</th>' for name, _ in COMPARE_COLUMNS)
    rows = []
    for row in comparison["rows"]:
        cells = [_e(row["label"]), _e(row["mode"] or "—"), _e("unmeasured" if row["reward"] is None else row["reward"])]
        cells.extend(_number(row[key]) for _, key in COMPARE_COLUMNS[3:])
        rows.append("<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>")
    items = "".join(_divergence(comparison["base"], item) for item in comparison["divergence"])
    same = "" if items else '<p class="muted">The recorded steps are identical.</p>'
    return (f'<section class="compare"><h2>Compared runs</h2><table><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table><ul>{items}</ul>{same}</section>')


def _flag_lines(flags: Sequence[Mapping[str, Any]], indent: str) -> list[str]:
    return [f"{indent}[{flag['severity']}] {flag['rule']}: {flag['detail']}" for flag in flags]


def render_text(report: Mapping[str, Any]) -> str:
    lines = []
    for run in report["runs"]:
        reward = "unmeasured" if run["reward"] is None else run["reward"]
        lines.append(f"{run['label']}  task {run['task'] or '-'}  mode {run['mode'] or '-'}  reward {reward}")
        lines.extend([f"  outcome {outcome_text(run['outcome'])}"] if run.get("outcome") else [])
        blame = ", ".join(f"{entry.get('seat', '')}={_blame_label(entry)}" for entry in _blame_entries(run))
        lines.extend([f"  replay blame: {blame}"] if blame else [])
        lines.extend([f"  {text}"] if (text := _storage_text(run.get("cas_stats"))) else [])
        lines.extend(_flag_lines(run["flags"], "  "))
        lines.extend(f"  not checked: {item['detector']} ({item['reason']})" for item in run.get("unmeasured_detectors", ()))
        for column in run["columns"]:
            stats = column["stats"]
            lines.append(f"  seat {column['seat']} ({column['model'] or '-'}): {stats['tool_calls']} tool calls, "
                         f"{stats['error_calls']} failed, {stats['messages']} messages, {column['seconds'] or 0:g} s")
            lines.extend(_flag_lines(column["flags"], "    "))
        lines.append("")
    comparison: Mapping[str, Any] = report.get("comparison") or {}
    divergence: list[Mapping[str, Any]] = [item for item in comparison.get("divergence", ()) if item]
    lines.extend(f"{item['run']} first differs from {comparison['base']} in seat {item['seat']} at step {item['step']}: "
                 f"{item['a'] or 'nothing'} vs {item['b'] or 'nothing'}" for item in divergence)
    lines.extend([""] if divergence else [])
    lines.extend([text] if (text := _storage_text(report.get("cas_stats"))) else [])
    lines.append("Write the side-by-side timeline with --html FILE, or the raw report with --json.")
    return "\n".join(lines) + "\n"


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
        f'<header><h1>Eval Lab view</h1><p class="muted">{_e(headline)}</p></header>{_comparison(report)}{_storage(report.get("cas_stats"), "section")}{sections}'
        "</main></body></html>\n"
    )
