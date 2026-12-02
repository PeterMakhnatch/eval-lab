from __future__ import annotations

import base64
import hashlib
import math
from collections.abc import Callable
from html import escape
from typing import Any, NoReturn

from campaign.cost_of_pass import MAX_ARMS, MAX_TASKS, VERDICTS

REPORT_SCHEMA = "campaign-economics-report/v1"
MAX_REASONS = 16
MAX_RELIABILITY_ROWS = 64
MAX_ANOMALIES = 64
_VARIANCE_FIELDS = {"within_var": "Within-task variance", "between_var": "Between-task variance", "icc": "Intraclass correlation"}
_MAX_TEXT = 256
_MAX_SEARCH = 640

_VERDICT_TONE = {"FRONTIER_GAIN": ("ok", "\u25b2"), "PARITY": ("info", "="), "NO_ECONOMIC_GAIN": ("bad", "\u25bc"),
                 "INCOMPLETE_EVIDENCE": ("warn", "!")}
_RELATION_TONE = {"GAIN": ("ok", "\u25b2"), "PARITY": ("info", "="), "NO_GAIN": ("bad", "\u25bc"),
                  "BASELINE": ("muted", "\u25cf")}
_SENTINEL_TONE = {"continue": ("ok", "\u2713"), "throttle_seat": ("warn", "!"), "abort_trial": ("warn", "!"),
                  "halt_campaign": ("bad", "\u25a0")}
_STATUS_OPTIONS = (("", "All tasks"), ("solved", "Solved"), ("unsolved", "Unsolved"), ("beats-human", "Beats human"),
                   ("unpriced", "Has unpriced cells"), ("infeasible", "Has infeasible cells"))
_NUM = ' class="num"'

_LIGHT = ("--bg:#f4f6f9;--panel:#fff;--ink:#14171c;--muted:#566070;--line:#d5dae3;--accent:#2152c9;"
          "--ok:#16693b;--warn:#85540a;--bad:#b0231b;--info:#2152c9;--track:#e4e8ef;--shadow:0 1px 2px #0002")
_DARK = ("--bg:#0e1117;--panel:#171c25;--ink:#e9ecf3;--muted:#9ba5b8;--line:#2b3343;--accent:#82a8ff;"
         "--ok:#62d696;--warn:#f2bb5e;--bad:#ff8b80;--info:#82a8ff;--track:#262d3b;--shadow:0 1px 2px #0008")

STYLE = (
    ":root{color-scheme:light dark;" + _LIGHT + "}:root[data-theme=dark]{color-scheme:dark;" + _DARK + "}"
    ":root[data-theme=light]{color-scheme:light;" + _LIGHT + "}"
    "@media (prefers-color-scheme:dark){:root[data-theme=auto]{" + _DARK + "}}"
    "*{box-sizing:border-box}[hidden]{display:none!important}"
    "body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,'Segoe UI',Roboto,sans-serif}"
    "a{color:var(--accent)}:focus-visible{outline:3px solid var(--accent);outline-offset:2px}main{max-width:76rem;margin:0 auto;padding:1rem}"
    ".skip{position:absolute;left:-999px}.skip:focus{left:.5rem;top:.5rem;background:var(--panel);padding:.5rem;z-index:9}"
    "header.top{display:flex;flex-wrap:wrap;gap:.75rem;align-items:flex-start;justify-content:space-between}"
    "h1{font-size:1.6rem;margin:.2rem 0}h2{font-size:1.2rem;margin:2rem 0 .6rem}h3{font-size:1rem;margin:0}"
    ".muted,small{color:var(--muted)}small{display:block;font-size:.8rem}"
    "button,input,select{font:inherit;color:var(--ink);background:var(--panel);border:1px solid var(--line);border-radius:.4rem;"
    "padding:.4rem .7rem;min-height:2.5rem}button{cursor:pointer}"
    ".badge{display:inline-flex;gap:.35rem;align-items:center;border:1px solid var(--tone,var(--muted));color:var(--tone,var(--muted));"
    "border-radius:99rem;padding:.05rem .65rem;font-weight:600;font-size:.85rem;white-space:nowrap}"
    ".t-ok{--tone:var(--ok)}.t-warn{--tone:var(--warn)}.t-bad{--tone:var(--bad)}.t-info{--tone:var(--info)}.t-muted{--tone:var(--muted)}"
    ".kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(11.5rem,1fr));gap:.75rem;margin:1rem 0}"
    ".card,.panel{background:var(--panel);border:1px solid var(--line);border-radius:.6rem;padding:.8rem 1rem;box-shadow:var(--shadow)}"
    ".kpi .label{font-size:.8rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}"
    ".kpi .value{font-size:1.45rem;font-weight:700;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}"
    ".grid,ol.waves{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,21rem),1fr));gap:.9rem}"
    "ol.waves{list-style:none;padding:0;margin:.9rem 0 0}.class h3{overflow-wrap:anywhere}"
    ".class header{display:flex;justify-content:space-between;gap:.5rem;align-items:center;margin-bottom:.3rem}"
    ".barrow{display:grid;grid-template-columns:minmax(8rem,38%) 1fr auto;gap:.6rem;align-items:center;margin:.35rem 0}"
    ".barrow svg{width:100%;height:.8rem;display:block}.track{fill:var(--track)}"
    ".fill.class{fill:var(--accent)}.fill.solo{fill:var(--muted)}.fill.human{fill:var(--warn)}.fill.wave{fill:var(--ok)}"
    ".barlabel{overflow-wrap:anywhere;font-size:.9rem}.barvalue{font-variant-numeric:tabular-nums;font-weight:600}"
    "dl{display:grid;grid-template-columns:1fr auto;gap:.15rem .8rem;margin:.6rem 0 0;font-size:.9rem}dt{color:var(--muted)}"
    "dd{margin:0;text-align:right;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}"
    ".scroll{overflow:auto;max-height:34rem;border:1px solid var(--line);border-radius:.6rem;background:var(--panel)}"
    "table{border-collapse:collapse;width:100%;font-size:.9rem}thead th{position:sticky;top:0;background:var(--panel);z-index:1}"
    "th,td{padding:.45rem .7rem;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}"
    "td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}td.name{overflow-wrap:anywhere;min-width:8rem}"
    ".filters{display:flex;flex-wrap:wrap;gap:.6rem;align-items:end;margin:.5rem 0}.chips{display:flex;flex-wrap:wrap;gap:.3rem}"
    ".filters label{display:grid;gap:.15rem;font-size:.85rem;color:var(--muted)}.filters input[type=search]{min-width:min(100%,16rem)}"
    ".chip{border:1px solid var(--line);border-radius:.3rem;padding:0 .4rem;font-size:.78rem;color:var(--muted)}"
    ".panel{border-left:.4rem solid var(--tone,var(--muted))}.note{font-size:.85rem;color:var(--muted);max-width:60rem}"
    "#sentinel h2{margin-top:0}ul.reasons{margin:.4rem 0;padding-left:1.2rem}.panel .scroll{margin-top:.7rem}"
    ".rel .barrow{grid-template-columns:1fr auto;margin:0}.rel .barlabel{display:none}"
    "@media (max-width:40rem){main{padding:.6rem}.barrow{grid-template-columns:1fr auto}"
    ".barrow .barlabel{grid-column:1/-1}.barrow svg{grid-column:1}h1{font-size:1.3rem}}"
)

SCRIPT = (
    "(()=>{const root=document.documentElement,btn=document.getElementById('theme-toggle'),"
    "dark=window.matchMedia('(prefers-color-scheme: dark)');"
    "const apply=t=>{root.setAttribute('data-theme',t);btn.textContent=t==='dark'?'Switch to light':'Switch to dark';"
    "btn.setAttribute('aria-pressed',String(t==='dark'))};apply(dark.matches?'dark':'light');btn.hidden=false;"
    "btn.addEventListener('click',()=>apply(root.getAttribute('data-theme')==='dark'?'light':'dark'));"
    "const form=document.getElementById('task-filters'),rows=Array.from(document.querySelectorAll('#frontier tbody tr')),"
    "q=document.getElementById('task-search'),s=document.getElementById('task-status'),c=document.getElementById('task-class'),"
    "count=document.getElementById('task-count'),empty=document.getElementById('task-empty');"
    "if(!form||!q||!s||!c||!count||!empty)return;"
    "const run=()=>{const text=q.value.trim().toLowerCase(),st=s.value,cl=c.value;let n=0;"
    "for(const r of rows){const ok=(!text||r.getAttribute('data-search').includes(text))"
    "&&(!st||r.getAttribute('data-status').split(' ').includes(st))&&(!cl||r.getAttribute('data-winner-class')===cl);"
    "r.hidden=!ok;if(ok)n+=1}count.textContent=n+' of '+rows.length+' tasks shown';empty.hidden=n!==0||rows.length===0};"
    "form.hidden=false;form.addEventListener('input',run);form.addEventListener('change',run);"
    "form.addEventListener('submit',e=>e.preventDefault());form.addEventListener('reset',()=>window.setTimeout(run,0));run()})();"
)


def _e(value: Any, limit: int = _MAX_TEXT) -> str:
    raw = "" if value is None else str(value)
    if len(raw) > limit:
        raw = raw[:limit] + "\u2026"
    cleaned = "".join(ch if ch.isprintable() else f"\\u{ord(ch):06x}" for ch in raw)
    return escape(cleaned, quote=True)


def _fail(name: str) -> NoReturn:
    raise ValueError(f"invalid economics report: {name}")


def _get(row: dict[str, Any], key: str) -> Any:
    return row[key] if key in row else _fail(f"missing {key}")


def _map(value: Any, name: str) -> dict[str, Any]:
    return value if isinstance(value, dict) else _fail(name)


def _seq(value: Any, name: str, limit: int) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) and len(value) <= limit else _fail(name)


def _real(value: Any, name: str) -> float | None:
    if value is None:
        return None
    return float(value) if type(value) in (int, float) and math.isfinite(value) else _fail(name)


def _count(value: Any, name: str) -> int:
    return value if type(value) is int and value >= 0 else _fail(name)


def _text(value: Any, name: str) -> str:
    return value if isinstance(value, str) else _fail(name)


def _texts(value: Any, name: str, limit: int) -> list[str]:
    return [_text(item, name) for item in _seq(value, name, limit)]


def _usd(value: float | None) -> str:
    if value is None:
        return "n/a"
    sign, mag = ("-", -value) if value < 0 else ("", value)
    if mag == 0:
        return "USD 0.00"
    if mag < 1e-8:
        return "\u2248USD 0"
    text = f"{mag:,.8f}" if mag < 0.01 else f"{mag:,.4f}"
    whole, frac = text.split(".")
    return f"USD {sign}{whole}.{frac.rstrip('0').ljust(2, '0')}"


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _mean(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return math.fsum(present) / len(present) if present else None


def _bar(label: str, value: float | None, scale: float, tone: str, note: str = "",
         fmt: Callable[[float | None], str] = _usd) -> str:
    ratio = 0.0 if value is None or scale <= 0 or value <= 0 else min(100.0, max(0.8, value / scale * 100.0))
    small = f"<small>{_e(note)}</small>" if note else ""
    return (
        f'<div class="barrow" data-bar="{tone}"><span class="barlabel">{_e(label)}{small}</span>'
        '<svg viewBox="0 0 100 10" preserveAspectRatio="none" aria-hidden="true" focusable="false">'
        f'<rect class="track" width="100" height="10"/><rect class="fill {tone}" width="{ratio:.3f}" height="10"/></svg>'
        f'<span class="barvalue">{fmt(value)}</span></div>'
    )


def _badge(tone: str, mark: str, label: str) -> str:
    return f'<span class="badge t-{tone}"><span aria-hidden="true">{mark}</span>{_e(label)}</span>'


def _dl(pairs: list[tuple[str, str]]) -> str:
    return "<dl>" + "".join(f"<dt>{_e(k)}</dt><dd>{v}</dd>" for k, v in pairs) + "</dl>"


_READERS: dict[str, Callable[[Any, str], Any]] = {
    "text": _text, "opt": lambda v, n: None if v is None else _text(v, n), "real": _real,
    "count": _count, "flag": lambda v, n: bool(v), "texts": lambda v, n: _texts(v, n, MAX_ARMS),
    "reals": lambda v, n: [_real(x, n) for x in _seq(v, n, MAX_TASKS)],
}
_FRONTIER_SPEC = (
    ("task", "task_id", "text"), ("lm", "lm_cost_of_pass_usd", "real"), ("arm", "winner_arm_id", "opt"),
    ("cls", "winner_class", "opt"), ("human", "human_cost_usd", "real"),
    ("grounded", "grounded_cost_of_pass_usd", "real"), ("beats", "beats_human", "flag"),
    ("savings", "human_savings_usd", "real"), ("unpriced", "unpriced_cells", "count"),
    ("infeasible", "infeasible_cells", "count"),
)
_CLASS_SPEC = (
    ("cls", "arm_class", "text"), ("arms", "arm_ids", "texts"), ("relation", "relation", "text"),
    ("solved", "solved_tasks", "count"), ("wins", "wins_vs_solo", "count"), ("losses", "losses_vs_solo", "count"),
    ("ties", "ties_vs_solo", "count"), ("lm", "mean_cost_of_pass_usd", "real"),
    ("grounded", "mean_grounded_cost_of_pass_usd", "real"), ("beats", "beats_human_tasks", "count"),
    ("gain", "mean_gain_over_solo_usd", "real"), ("newly", "newly_solved_tasks", "count"),
)
_WAVE_SPEC = (
    ("wave", "wave", "count"), ("arms", "arm_ids", "texts"), ("frontier", "frontier_usd", "reals"),
    ("mean", "mean_frontier_usd", "real"), ("gain", "mean_gain_usd", "real"),
    ("newly", "newly_solved_tasks", "count"),
)
_CF_SPEC = (
    ("cls", "arm_class", "text"), ("wins", "frontier_wins", "count"), ("share", "frontier_win_share", "real"),
    ("essential", "essential_tasks", "count"), ("penalty", "mean_counterfactual_penalty_usd", "real"),
    ("relative", "relative_gain", "real"),
)


def _load_rows(report: dict[str, Any], key: str, limit: int, spec: tuple[tuple[str, str, str], ...],
               ) -> list[dict[str, Any]]:
    rows = []
    for raw in _seq(_get(report, key), key, limit):
        row = _map(raw, f"{key} row")
        rows.append({name: _READERS[kind](_get(row, source), source) for name, source, kind in spec})
    return rows


def _task_row(row: dict[str, Any]) -> str:
    flags = [("solved", "solved") if row["lm"] is not None else ("unsolved", "unsolved")]
    flags += [(token, label) for token, label, on in (
        ("beats-human", "beats human", row["beats"]),
        ("unpriced", f"unpriced \u00d7{row['unpriced']}", row["unpriced"]),
        ("infeasible", f"infeasible \u00d7{row['infeasible']}", row["infeasible"])) if on]
    tokens = [token for token, _ in flags]
    search = " ".join([row["task"], row["arm"] or "", row["cls"] or "", *tokens]).lower()
    chips = "".join(f'<span class="chip">{_e(label)}</span>' for _, label in flags)
    return (
        f'<tr data-task-id="{_e(row["task"])}" data-status="{" ".join(tokens)}" '
        f'data-winner-class="{_e(row["cls"] or "")}" data-search="{_e(search, _MAX_SEARCH)}">'
        f'<th scope="row" class="name">{_e(row["task"])}</th>'
        f'<td class="name">{_e(row["arm"] or "\u2014")}</td><td class="name">{_e(row["cls"] or "\u2014")}</td>'
        f'<td class="num">{_usd(row["lm"])}</td><td class="num">{_usd(row["human"])}</td>'
        f'<td class="num">{_usd(row["grounded"])}</td><td class="num">{_usd(row["savings"])}</td>'
        f'<td><span class="chips">{chips}</span></td></tr>'
    )


def _frontier_section(rows: list[dict[str, Any]], classes: list[str]) -> str:
    options = "".join(f'<option value="{v}">{_e(t)}</option>' for v, t in _STATUS_OPTIONS)
    class_opts = '<option value="">All winner classes</option>' + "".join(
        f'<option value="{_e(c)}">{_e(c)}</option>' for c in classes)
    head = "".join(f'<th scope="col"{numeric}>{t}</th>' for t, numeric in (
        *((t, "") for t in ("Task", "Winner arm", "Winner class")),
        *((t, ' class="num"') for t in ("LM Cost-of-Pass", "Human cost", "Grounded", "Human savings")),
        ("Flags", "")))
    body = "".join(_task_row(r) for r in rows)
    return (
        '<section aria-labelledby="h-frontier"><h2 id="h-frontier">Task frontier</h2>'
        '<p class="note">Per task, the cheapest Cost-of-Pass across all arms. Grounded cost is the lower of '
        'LM and human cost. Unsolved tasks have no LM Cost-of-Pass.</p>'
        '<form id="task-filters" class="filters" hidden>'
        '<label>Search<input id="task-search" type="search" autocomplete="off" placeholder="task, arm, class"></label>'
        f'<label>Status<select id="task-status">{options}</select></label>'
        f'<label>Winner class<select id="task-class">{class_opts}</select></label>'
        '<button type="reset">Clear</button>'
        f'<p id="task-count" role="status" class="muted">{len(rows)} of {len(rows)} tasks shown</p></form>'
        '<div class="scroll" tabindex="0" role="region" aria-label="Task frontier table">'
        f'<table id="frontier"><caption class="muted">{len(rows)} tasks</caption>'
        f'<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'
        '<p id="task-empty" class="note" hidden>No tasks match the filters.</p></section>'
    )


def _kpi(name: str, label: str, value: str, sub: str = "", tone: str = "muted") -> str:
    small = f"<small>{sub}</small>" if sub else ""
    return (
        f'<div class="card kpi t-{tone}" data-kpi="{name}"><div class="label">{_e(label)}</div>'
        f'<div class="value">{value}</div>{small}</div>'
    )


def _kpis(report: dict[str, Any], rows: list[dict[str, Any]], human_mean: float | None) -> str:
    verdict = _text(_get(report, "verdict"), "verdict")
    if verdict not in VERDICTS:
        _fail("verdict")
    tone, mark = _VERDICT_TONE[verdict]
    summary = _map(_get(report, "summary"), "summary")
    counts = _map(_get(report, "counts"), "counts")
    total = len(rows)
    solved = _count(_get(summary, "solved_tasks"), "solved_tasks")
    humans = sum(r["human"] is not None for r in rows)
    gains = _texts(_get(report, "gain_classes"), "gain_classes", MAX_ARMS)
    unpriced, missing, infeasible = (
        _count(_get(counts, k), k) for k in ("unpriced_cells", "missing_cells", "infeasible_cells"))
    complete = not report.get("incomplete_cost_coverage") and not unpriced and not missing
    return '<div class="kpis">' + "".join((
        _kpi("verdict", "Verdict", _badge(tone, mark, verdict), "", tone),
        _kpi("solved", "Tasks solved", f"{solved}/{total}", f"{_pct(solved / total if total else None)} of tasks"),
        _kpi("mean-grounded", "Mean grounded Cost-of-Pass",
             _usd(_real(_get(summary, "mean_grounded_cost_of_pass_usd"), "mean_grounded")),
             "all tasks priced" if solved == total and total else "n/a unless every task is priced"),
        _kpi("mean-lm", "Mean LM Cost-of-Pass",
             _usd(_real(_get(summary, "mean_lm_cost_of_pass_usd"), "mean_lm")), f"over {solved} solved tasks"),
        _kpi("human-savings", "Savings vs human",
             _usd(_real(_get(summary, "human_savings_usd"), "human_savings")), "summed over tasks"),
        _kpi("beats-human", "Tasks beating human",
             str(_count(_get(summary, "beats_human_tasks"), "beats_human_tasks")), f"of {humans} with human cost"),
        _kpi("coverage", "Human baseline coverage", f"{humans}/{total}",
             f"mean {_usd(human_mean)}" if humans else "no human costs"),
        _kpi("gain-classes", "Gain classes", _e(", ".join(gains)) if gains else "none", "", "ok" if gains else "muted"),
        _kpi("cost-coverage", "Cost coverage", "complete" if complete else "incomplete",
             f"{unpriced} unpriced \u00b7 {missing} missing \u00b7 {infeasible} infeasible",
             "ok" if complete else "warn"),
    )) + "</div>"


def _class_rows(report: dict[str, Any]) -> list[dict[str, Any]]:
    rows = _load_rows(report, "classes", MAX_ARMS, _CLASS_SPEC)
    if any(row["relation"] not in _RELATION_TONE for row in rows):
        _fail("relation")
    return rows


def _class_card(row: dict[str, Any], solo: dict[str, Any] | None, solo_name: str, ctx: dict[str, Any]) -> str:
    total, scale = ctx["total"], ctx["scale"]
    tone, mark = _RELATION_TONE[row["relation"]]
    solo_bar = (_bar(f"Solo ({solo_name})", solo["lm"], scale, "solo", f"solved {solo['solved']}/{total}")
                if solo else _bar(f"Solo ({solo_name})", None, scale, "solo", "no solo class in report"))
    human_bar = _bar("Human baseline", ctx["human_mean"], scale, "human",
                     f"priced {ctx['humans']}/{total} tasks")
    saving = (solo["grounded"] - row["grounded"]
              if solo and solo["grounded"] is not None and row["grounded"] is not None else None)
    pairs = [
        (f"Grounded mean ({total} tasks)", _usd(row["grounded"]) if row["grounded"] is not None
         else "n/a \u2013 unsolved tasks"),
        ("Grounded saving vs solo", _usd(saving)),
        ("Mean gain on improved tasks", _usd(row["gain"])),
        ("Wins / ties / losses vs solo", f"{row['wins']} / {row['ties']} / {row['losses']}"),
        ("Newly solved vs solo", str(row["newly"])),
        ("Tasks beating human", str(row["beats"])),
    ]
    return (
        f'<article class="card class" data-arm-class="{_e(row["cls"])}" data-relation="{row["relation"]}">'
        f'<header><h3>{_e(row["cls"])}</h3>{_badge(tone, mark, row["relation"])}</header>'
        f'<small>{len(row["arms"])} arms: {_e(", ".join(row["arms"]), 160)}</small>'
        + _bar(f"Class {row['cls']}", row["lm"], scale, "class", f"solved {row['solved']}/{total}")
        + solo_bar + human_bar + _dl(pairs) + "</article>"
    )


def _classes_section(report: dict[str, Any], rows: list[dict[str, Any]], tasks: list[dict[str, Any]]) -> str:
    solo_name = _text(_get(report, "solo_class"), "solo_class")
    humans = [t["human"] for t in tasks]
    human_mean = _mean(humans)
    solo = next((r for r in rows if r["cls"] == solo_name), None)
    values = [r["lm"] for r in rows] + [human_mean]
    ctx = {
        "total": len(tasks), "humans": sum(h is not None for h in humans), "human_mean": human_mean,
        "scale": max((v for v in values if v is not None), default=1.0) or 1.0,
    }
    cards = "".join(_class_card(r, solo, solo_name, ctx) for r in rows)
    body = f'<div class="grid">{cards}</div>' if rows else '<p class="note">No modelled arm classes.</p>'
    return (
        '<section id="classes" aria-labelledby="h-classes"><h2 id="h-classes">Cost-of-Pass by arm class</h2>'
        '<p class="note">Bars share one scale. Class and solo LM means average only the tasks that arm class '
        'solved; the coverage under each label shows how many. The human baseline averages only tasks with a '
        'human cost. Compare coverage before comparing bars.</p>' + body + "</section>"
    )


def _wave_rows(report: dict[str, Any]) -> list[dict[str, Any]]:
    return _load_rows(report, "waves", MAX_ARMS, _WAVE_SPEC)


def _waves_section(rows: list[dict[str, Any]], human_mean: float | None, humans: int, total: int) -> str:
    means = [_mean(r["frontier"]) for r in rows]
    scale = max((v for v in [*means, human_mean] if v is not None), default=1.0) or 1.0
    items = []
    for index, (row, solved_mean) in enumerate(zip(rows, means, strict=True)):
        solved = sum(v is not None for v in row["frontier"])
        previous = "human baseline" if index == 0 else f"wave {rows[index - 1]['wave']}"
        items.append(
            f'<li class="card" data-wave="{row["wave"]}"><h3>Wave {row["wave"]}</h3>'
            f'<small>cumulative arms: {_e(", ".join(row["arms"]), 160)}</small>'
            + _bar("Frontier mean", solved_mean, scale, "wave", f"solved {solved}/{len(row['frontier'])}")
            + _dl([
                ("Mean over all tasks", _usd(row["mean"]) if row["mean"] is not None else "n/a \u2013 unsolved tasks"),
                (f"Mean gain vs {previous}", _usd(row["gain"])),
                ("Newly solved", str(row["newly"])),
            ]) + "</li>")
    base = _bar("Human baseline", human_mean, scale, "human", f"priced {humans}/{total} tasks")
    body = f'<ol class="waves" id="waves">{"".join(items)}</ol>' if items else '<p class="note">No waves reported.</p>'
    return (
        '<section aria-labelledby="h-waves"><h2 id="h-waves">Wave frontier progression</h2>'
        '<p class="note">Each wave adds its arms to all earlier arms and re-computes the grounded per-task '
        'frontier. Gain compares each step with the previous step; wave 1 compares with the human baseline.</p>'
        f'<div class="card">{base}</div>' + body + "</section>"
    )


def _table(label: str, headers: tuple[str, ...], body: str, num_from: int = 99) -> str:
    head = "".join(f'<th scope="col"{_NUM if i >= num_from else ""}>{h}</th>' for i, h in enumerate(headers))
    return (f'<div class="scroll" tabindex="0" role="region" aria-label="{label}"><table><thead><tr>{head}</tr>'
            f"</thead><tbody>{body}</tbody></table></div>")


def _counterfactual_section(report: dict[str, Any]) -> str:
    rows = _load_rows(report, "counterfactuals", MAX_ARMS, _CF_SPEC)
    body = "".join(
        f'<tr data-arm-class="{_e(r["cls"])}"><th scope="row" class="name">{_e(r["cls"])}</th>'
        f'<td class="num">{r["wins"]}</td><td class="num">{_pct(r["share"])}</td><td class="num">{r["essential"]}</td>'
        f'<td class="num">{_usd(r["penalty"])}</td><td class="num">{_pct(r["relative"])}</td></tr>' for r in rows)
    heads = ("Class", "Frontier wins", "Win share", "Essential tasks", "Mean penalty", "Relative penalty")
    return (
        '<section id="counterfactuals" aria-labelledby="h-cf"><h2 id="h-cf">If a class were removed</h2>'
        '<p class="note">Essential tasks become unsolved without the class. Penalty is the mean extra grounded '
        f'cost on tasks that stay solved.</p>{_table("Counterfactual table", heads, body, 1)}</section>'
    ) if rows else ""


def _sentinel_section(raw: Any) -> str:
    data = {"verdict": raw} if isinstance(raw, str) else _map(raw, "sentinel")
    verdict = _text(_get(data, "verdict"), "sentinel verdict")
    if verdict not in _SENTINEL_TONE:
        _fail("sentinel verdict")
    tone, mark = _SENTINEL_TONE[verdict]
    fields = (("campaign_id", "Campaign", "text", _e), ("span_count", "Spans", "count", str),
              ("known_cost_usd", "Known cost", "real", _usd), ("unpriced_span_count", "Unpriced spans", "count", str))
    pairs = [(label, show(_READERS[kind](data[key], key))) for key, label, kind, show in fields if key in data]
    anomalies = _anomaly_rows(data.get("anomalies", []))
    role = "alert" if verdict == "halt_campaign" else "status"
    return (
        f'<section id="sentinel" class="panel t-{tone}" role="{role}" data-verdict="{_e(verdict)}" '
        f'aria-labelledby="h-sentinel"><h2 id="h-sentinel">Budget sentinel</h2>'
        f'{_badge(tone, mark, verdict)}{_dl(pairs) if pairs else ""}{anomalies}</section>'
    )


def _anomaly_rows(raw: Any) -> str:
    keys = ("kind", "trial_id", "subject", "observed", "limit")
    body = "".join("<tr>" + "".join(f'<td class="name">{_e(_map(item, "anomaly").get(k))}</td>' for k in keys) + "</tr>"
                   for item in raw[:MAX_ANOMALIES])
    note = f"<p>Showing {MAX_ANOMALIES} of {len(raw)} anomalies.</p>" if len(raw) > MAX_ANOMALIES else ""
    return note + _table("Sentinel anomalies", ("Kind", "Trial", "Subject", "Observed", "Limit"), body) if body else ""


def _reliability_block(label: str | None, data: dict[str, Any]) -> str:
    arm = _e(label or "")
    entries = _seq(_get(data, "rows"), "reliability rows", MAX_RELIABILITY_ROWS)
    rows = [
        f'<tr data-arm-id="{arm}" data-k="{_e(r["k"])}"><th scope="row" class="num">{_e(r["k"])}</th>'
        f'<td>{_bar("pass@k", _real(r["pass_at"]["point"], "pass_at"), 1.0, "class", fmt=_pct)}</td>'
        f'<td>{_bar("pass^k", _real(r["pass_pow"]["point"], "pass_pow"), 1.0, "wave", fmt=_pct)}</td></tr>'
        for r in entries]
    measured, tasks = _count(_get(data, "measured_count"), "measured_count"), _count(_get(data, "task_count"), "task_count")
    pairs = [("Tasks", str(tasks)), ("Measured attempts", str(measured)),
             ("Passed attempts", str(_count(_get(data, "pass_count"), "pass_count"))),
             ("Pass rate", _pct(_real(_get(data, "pass_rate"), "pass_rate"))),
             ("Unmeasured attempts", str(_count(_get(data, "unmeasured_count"), "unmeasured_count")))]
    variance = data.get("variance")
    if isinstance(variance, dict):
        pairs += [(name, f"{variance[key]:.4g}") for key, name in _VARIANCE_FIELDS.items()
                  if type(variance.get(key)) in (int, float)]
    title = f"<h3>{_e(label)}</h3>" if label is not None else ""
    return (
        f'<article class="card">{title}{_dl(pairs)}<div class="scroll" tabindex="0" role="region" '
        f'aria-label="Reliability by k"><table class="rel"><thead><tr><th scope="col" class="num">k</th>'
        f'<th scope="col">pass@k</th><th scope="col">pass^k</th></tr></thead><tbody>{"".join(rows)}'
        "</tbody></table></div></article>"
    )


def _reliability_section(raw: Any) -> str:
    data = _map(raw, "reliability")
    if "by_arm" in data:
        arms = _map(data["by_arm"], "by_arm")
        if len(arms) > MAX_ARMS:
            _fail("by_arm")
        blocks = [_reliability_block(name, _map(arms[name], "reliability arm")) for name in sorted(arms)]
    else:
        blocks = [_reliability_block(None, data)]
    return (
        '<section id="reliability" aria-labelledby="h-rel"><h2 id="h-rel">Reliability</h2>'
        '<p class="note">pass@k: chance at least one of k attempts passes. pass^k: chance all k attempts pass. '
        'Unmeasured attempts do not count as failures.</p>'
        f'<div class="grid">{"".join(blocks)}</div></section>'
    )


def _header(report: dict[str, Any]) -> str:
    counts = _map(_get(report, "counts"), "counts")
    meta = " \u00b7 ".join((
        f"solo class {_e(_text(_get(report, 'solo_class'), 'solo_class'))}",
        f"tolerance {_e(_real(_get(report, 'tolerance'), 'tolerance'))}",
        f"{_count(_get(counts, 'tasks'), 'tasks')} tasks",
        f"{_count(_get(counts, 'arms'), 'arms')} arms",
        f"{_count(_get(counts, 'records'), 'records')} records",
    ))
    reasons = _texts(_get(report, "reasons"), "reasons", MAX_REASONS)
    listing = ('<ul class="reasons" id="reasons">' + "".join(
        f'<li data-reason="{_e(r)}">{_e(r)}</li>' for r in reasons) + "</ul>") if reasons else ""
    return (
        '<header class="top"><div><h1>Campaign economics report</h1>'
        f'<p class="muted">{meta}</p>{listing}</div>'
        '<button id="theme-toggle" type="button" aria-pressed="false" hidden>Switch theme</button></header>'
    )


def _csp(style: str, script: str) -> str:
    def digest(text: str) -> str:
        return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii") + "'"
    return ("default-src 'none'; img-src 'none'; connect-src 'none'; base-uri 'none'; form-action 'none'; "
            f"style-src {digest(style)}; script-src {digest(script)}")


def _render(report: dict[str, Any]) -> str:
    data = _map(report, "report")
    if data.get("schema") != REPORT_SCHEMA:
        _fail("schema")
    tasks = _load_rows(data, "frontier", MAX_TASKS, _FRONTIER_SPEC)
    classes = _class_rows(data)
    humans = [t["human"] for t in tasks]
    human_mean = _mean(humans)
    waves = _wave_rows(data)
    sections = [
        _kpis(data, tasks, human_mean),
        _classes_section(data, classes, tasks),
        _waves_section(waves, human_mean, sum(h is not None for h in humans), len(tasks)),
        _counterfactual_section(data),
        _frontier_section(tasks, sorted({t["cls"] for t in tasks if t["cls"] is not None})),
    ]
    if data.get("sentinel") is not None:
        sections.insert(1, _sentinel_section(data["sentinel"]))
    if data.get("reliability") is not None:
        sections.insert(len(sections) - 1, _reliability_section(data["reliability"]))
    verdict = _e(data["verdict"])
    return (
        '<!doctype html><html lang="en" data-theme="auto"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f'<meta http-equiv="Content-Security-Policy" content="{_csp(STYLE, SCRIPT)}">'
        '<meta name="referrer" content="no-referrer"><title>Campaign economics report</title>'
        f"<style>{STYLE}</style></head><body>"
        '<a class="skip" href="#main">Skip to report</a>'
        f'<main id="main" data-schema="{REPORT_SCHEMA}" data-verdict="{verdict}">'
        + _header(data) + "".join(sections) +
        f"</main><script>{SCRIPT}</script></body></html>"
    )


def render_html(report: dict[str, Any]) -> str:
    try:
        return _render(report)
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid economics report") from exc
