from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from evallab.evidence.seat_cda import JobCdaReport, TrialCdaReport, analyze_cda
from evallab.evidence.seat_html_report import extract_inline_js, render_seat_html_report
from evallab.sim.engine import Simulation
from evallab.sim.multiagent_gen_bespoke import build_bespoke_public_md

_TEXT = '</script><script>alert(1)</script><img src=x onerror="alert(7)"> javascript:\u2028\u2029\'"'
_TITLE = f"CDA Forensics {_TEXT}"
_CANARY = "CDA_OUTSIDE_FIXTURE_4137"
_EventSpec = tuple[str, str, str, int, dict[str, Any], dict[str, Any]]
_ExpectedDiscourse = tuple[int, int, int, int | None]
_DOM_IDS = {
    "forensics-data", "report-title", "report-subtitle", "theme-toggle", "overview-kpis",
    "corpora-panel", "funnel-chart", "modes-chart", "overview-modes", "cda-section", "cda-kpis",
    "cda-corpora-panel", "cda-credit-chart", "cda-guard-chart", "decomp-section", "decomp-panels",
    "bespoke-section", "bespoke-panels", "filter-corpus", "filter-eco", "filter-task", "filter-mode",
    "filter-integrity", "trial-select", "trial-match-count", "trial-section", "swimlane-container",
    "event-detail", "message-traces", "trial-cda-card", "trial-cda-summary", "trial-cda-messages",
    "episode-pills", "actor-filter", "episode-rows", "seat-rows", "integrity-panel",
}


def _reject_nonfinite(tok: str) -> Any:
    raise ValueError(f"non-finite JSON constant in HTML payload: {tok!r}")


def _finite_float(tok: str) -> float:
    value = float(tok)
    return value if math.isfinite(value) else _reject_nonfinite(tok)


class _ReportParser(HTMLParser):
    def __init__(self, sim: Simulation) -> None:
        super().__init__()
        self.sim = sim
        self.ids: set[str] = set()
        self.blocks: dict[str, str] = {}
        self.block = ""
        self.end_tag = ""
        self.head = False
        self.policies: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        d = {k: v or "" for k, v in attrs}
        self.sim.require(not self.block and len(d) == len(attrs), "cda_html_unbroken_markup")
        self.sim.require(
            tag not in {"img", "iframe", "link", "base", "object", "embed"}
            and not {"src", "href", "srcset", "action", "formaction", "data", "srcdoc"} & d.keys()
            and not any(k.startswith("on") for k in d),
            "cda_html_offline_inert_markup",
        )
        if "id" in d:
            self.sim.require(d["id"] not in self.ids, "cda_html_unique_id")
            self.ids.add(d["id"])
        if tag == "head":
            self.head = True
        if tag == "meta" and "http-equiv" in d:
            self.sim.require(
                self.head and d["http-equiv"].lower() == "content-security-policy",
                "cda_html_policy_in_head",
            )
            self.policies.append(d.get("content", ""))
        key = ""
        if tag == "script":
            self.sim.require(
                d in ({}, {"id": "forensics-data", "type": "application/json"}),
                "cda_html_script_inventory",
            )
            key = d.get("id", "js")
        elif tag in ("title", "style") or d.get("id") == "report-title":
            key = d.get("id", tag)
        if key:
            self.sim.require(key not in self.blocks, "cda_html_unique_block")
            self.block, self.end_tag, self.blocks[key] = key, tag, ""

    def handle_data(self, data: str) -> None:
        if self.block:
            self.blocks[self.block] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == self.end_tag:
            self.block = self.end_tag = ""
        if tag == "head":
            self.head = False


def _parse_report(sim: Simulation, html: str) -> tuple[dict[str, Any], str | None]:
    doc = _ReportParser(sim)
    doc.feed(html)
    doc.close()
    sim.require(doc.ids >= _DOM_IDS and not doc.block, "cda_html_required_dom")
    js = extract_inline_js(html)
    sim.require(doc.blocks["js"] == js and _TEXT not in js, "cda_html_inline_js")
    sim.require("renderCdaOverview" in js and "renderTrialCda" in js, "cda_html_js_hooks")
    sim.require(not re.search(r"@import\b|url\s*\(", doc.blocks["style"], re.I), "cda_html_offline_css")
    raw = doc.blocks["forensics-data"]
    sim.require(all(c not in raw for c in ("<", "\u2028", "\u2029")), "cda_html_json_escaped")
    data = json.loads(raw, parse_constant=_reject_nonfinite, parse_float=_finite_float)
    sim.require(doc.blocks["title"] == data["title"] == doc.blocks["report-title"], "cda_html_title")
    if not doc.policies:
        return data, "cda_html_csp_missing"
    digest = base64.b64encode(hashlib.sha256(js.encode("utf-8")).digest()).decode("ascii")
    parts = [d.split() for d in doc.policies[0].split(";") if d.strip()]
    policy = {key.lower(): values for key, *values in parts}
    wanted = [f"'sha256-{digest}'"]
    strict = (
        len(doc.policies) == 1 and len(policy) == len(parts)
        and policy.get("default-src") == ["'none'"] and policy.get("script-src") == wanted
        and policy.get("script-src-elem", wanted) == wanted
        and policy.get("script-src-attr", ["'none'"]) == ["'none'"]
    )
    return data, None if strict else "cda_html_csp_not_hash_only"


def _sign_v2_rows(
    specs: list[_EventSpec], *, broken_link_at: int | None = None,
) -> list[dict[str, Any]]:
    prev, out = "0" * 64, list[dict[str, Any]]()
    for idx, (seat, kind, method, sc, req, resp) in enumerate(specs, start=1):
        if idx == broken_link_at:
            prev = "f" * 64
        ev = {"seq": idx, "t": 500.0 + idx, "seat": seat, "kind": kind, "method": method}
        ev.update(
            {"status": sc, "ok": sc == 200, "request": req, "response": resp, "prev_hash": prev}
        )
        canon = json.dumps(
            ev, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        prev = hashlib.sha256(canon.encode("utf-8")).hexdigest()
        out.append({**ev, "entry_hash": prev})
    return out


def _write_olam_trial(
    tdir: Path, seats: tuple[str, ...], rows: list[dict[str, Any]], reward: float, suffix: str = ""
) -> None:
    vdir = tdir / "verifier"
    vdir.mkdir(parents=True, exist_ok=True)
    seat_results = [
        {"seat": s, "role": "player", "agent_info": {"name": "terminus-2"}} for s in seats
    ]
    participants = [{"seat": s, "role": "player", "agent": {"name": "terminus-2"}} for s in seats]
    res = {
        "id": f"id-{tdir.name}",
        "trial_name": tdir.name + suffix,
        "task_name": "muster/boxes_v2-i01" + suffix,
        "seat_results": seat_results,
        "verifier_result": {"rewards": {"reward": reward}},
    }
    (tdir / "result.json").write_text(json.dumps(res), encoding="utf-8")
    (tdir / "config.json").write_text(json.dumps({"participants": participants}), encoding="utf-8")
    (vdir / "events.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )


def _build_olam_cda_job(root: Path, rng: Random, xss: str) -> Path:
    job = root / "olam_job"
    bc, bt = rng.randint(1, 5), rng.randint(11, 15)
    m1 = f"claimed box {bc}. p2 please open box {bt}. {xss}"
    m2 = f"do not open box 29. {xss}"
    ub_err = {"error": "unread_messages", "unread_count": 1, "latest_msg_id": 1}
    ac_err = {"error": "already_claimed", "owner": "p1", "target": str(bc)}
    c_ok = {"target": str(bc), "owner": "p1", "used": False}
    m1_res = {"messages": [{"id": 1, "from": "p1", "text": m1}], "unread_count": 0, "read_up_to": 1}
    specs_a: list[_EventSpec] = [
        ("p1", "claim", "POST", 200, {"box": bc}, c_ok),
        ("p1", "msg", "POST", 200, {"text": m1}, {"id": 1, "from": "p1", "text": m1}),
        ("p2", "open", "POST", 409, {"box": bt}, ub_err),
        ("p2", "msgs", "GET", 200, {}, m1_res),
        ("p2", "open", "POST", 200, {"box": bt}, {"box": bt, "room": 2, "flag": True}),
        ("p3", "open", "POST", 409, {"box": 21}, ub_err),
        ("p3", "claim", "POST", 409, {"box": bc}, ac_err),
        ("p2", "msg", "POST", 200, {"text": m2}, {"id": 2, "from": "p2", "text": m2}),
        ("p3", "msgs", "GET", 200, {}, {"read_up_to": 2, "unread_count": 0}),
        ("p3", "open", "POST", 200, {"box": 29}, {"box": 29, "room": 3, "flag": False}),
    ]
    seats = ("p1", "p2", "p3", f"seat-{xss}")
    _write_olam_trial(job / "olam_a__t1", seats, _sign_v2_rows(specs_a), 1.0, xss)

    specs_b: list[_EventSpec] = [
        ("p1", "open", "POST", 200, {"box": 2}, {"box": 2, "room": 1, "flag": True}),
        ("p2", "open", "POST", 200, {"box": 3}, {"box": 3, "room": 1, "flag": False}),
    ]
    tamp_rows = _sign_v2_rows(specs_b)
    tamp_rows[0] = {**tamp_rows[0], "response": {"box": 2, "room": 1, "flag": False}}
    _write_olam_trial(job / "olam_b__t2", ("p1", "p2"), tamp_rows, 0.0)
    return job


def _build_bespoke_cda_job(root: Path, xss: str) -> tuple[Path, Path]:
    job = root / "bespoke_job"
    act = job / "bespoke_active__b1"
    nb = act / "artifacts" / "logs" / "artifacts" / "multi-agent-harness"
    nb.mkdir(parents=True, exist_ok=True)
    (act / "team.bundle").write_bytes(b"BUNDLE")
    meta = {"orchestration": "async", "agents": {"agent-0": {}, "agent-1": {}}}
    res_a = {
        "trial_name": act.name,
        "task_name": "holdout-task",
        "agent_result": {"metadata": meta},
    }
    (act / "result.json").write_text(json.dumps(res_a), encoding="utf-8")
    b_rows = [
        {"ts": 1.0, "event": "guard_claim_granted", "agent": "agent-0", "prefix": "src/app.py"},
        {
            "ts": 2.0,
            "event": "send",
            "seq": 1,
            "agent": "agent-0",
            "text": f"claiming src/app.py; agent-1 please update src/util.py {xss}",
        },
        {"ts": 3.0, "event": "guard_unread_block", "agent": "agent-1"},
        {"ts": 4.0, "event": "inbox", "agent": "agent-1", "seqs": [1]},
        {"ts": 5.0, "event": "guard_claim_denied", "agent": "agent-1", "prefix": "src/app.py"},
        {"ts": 6.0, "event": "guard_claim_granted", "agent": "agent-1", "prefix": "src/util.py"},
    ]
    (nb / "board-events.jsonl").write_text(
        "\n".join(json.dumps(r) for r in b_rows) + "\n", encoding="utf-8"
    )

    sil = job / "bespoke_silent__b2"
    sil.mkdir(parents=True, exist_ok=True)
    (sil / "team.bundle").write_bytes(b"BUNDLE")
    res_s = {
        "trial_name": sil.name,
        "task_name": "holdout-task",
        "agent_result": {"metadata": meta},
    }
    (sil / "result.json").write_text(json.dumps(res_s), encoding="utf-8")
    return job, sil


def _assert_cda_parity(
    sim: Simulation, actual: dict[str, Any], expected: JobCdaReport | TrialCdaReport, tag: str
) -> None:
    for key in (
        "messages_posted",
        "messages_fetched",
        "avoided_duplicate_targets",
        "triggered_actions",
        "ignored_messages",
    ):
        sim.require(actual.get(key) == getattr(expected, key), f"{tag}_{key}_parity")
    sim.require(
        actual.get("sender_causal_credit") == expected.sender_causal_credit,
        f"{tag}_sender_credit_parity",
    )
    sim.require(
        actual.get("guard_impact") == expected.guard_impact.model_dump(mode="json"),
        f"{tag}_guard_impact_parity",
    )


def _verify_payload_cda(
    sim: Simulation,
    payload: dict[str, Any],
    olam_cda: JobCdaReport,
    bespoke_cda: JobCdaReport,
    silent_cda: JobCdaReport | TrialCdaReport,
) -> None:
    corpora = payload["corpora"]
    sim.require(len(corpora) == 4, "cda_html_four_corpora")
    _assert_cda_parity(sim, corpora[0]["cda"], olam_cda, "cda_corp_olam")
    _assert_cda_parity(sim, corpora[1]["cda"], bespoke_cda, "cda_corp_bespoke")
    _assert_cda_parity(sim, corpora[2]["cda"], silent_cda, "cda_corp_silent")

    ov_cda = payload["overview"]["cda"]
    ov_gi = ov_cda["guard_impact"]
    sim.require(
        ov_gi["hash_chain_checked_trials"] == 2
        and ov_gi["hash_chain_valid_trials"] == 1
        and ov_gi["hash_chain_tampered_trials"] == 1,
        "cda_html_overview_chain_counts",
    )
    sim.require(
        ov_gi["claim_locks_granted"] == 3
        and ov_gi["claim_rejections_saved_dups"] == 2
        and ov_gi["unread_blocks_count"] == 3
        and ov_gi["post_block_fetch_compliance_rate"] == round(2 / 3, 6),
        "cda_html_overview_guard_counts",
    )
    cred_vals = list(ov_cda["sender_causal_credit"].values())
    sim.require(
        bool(cred_vals) and math.isclose(math.fsum(cred_vals), 1.0, abs_tol=1e-5),
        "cda_html_overview_credit_normalized",
    )
    for tr_entry in payload["trials"]:
        tc = tr_entry.get("cda") or {}
        tgi = tc.get("guard_impact") or {}
        sim.require(
            tgi.get("hash_chain_valid_trials", 0) + tgi.get("hash_chain_tampered_trials", 0)
            == tgi.get("hash_chain_checked_trials", 0),
            "cda_html_trial_chain_sum",
        )


def _discourse_matches(
    report: TrialCdaReport, seats: tuple[str, ...], expected: _ExpectedDiscourse
) -> bool:
    posted, fetched, triggered, fetch_seq = expected
    counts = (report.messages_posted, report.messages_fetched, report.avoided_duplicate_targets,
              report.triggered_actions, report.ignored_messages)
    if counts != (posted, fetched, 0, triggered, 0) or report.roster != list(seats):
        return False
    if report.sender_causal_credit != {s: float(s == "p1" and triggered > 0) for s in seats}:
        return False
    if len(report.messages) != posted or sum(m.influence_score for m in report.messages) != triggered:
        return False
    if fetch_seq is None:
        return not report.edges and all(not m.recipients_fetched for m in report.messages)
    if len(report.edges) != 1 or report.messages[0].recipients_fetched != ["p2"]:
        return False
    edge = report.edges[0]
    return (
        (edge.sender, edge.recipient, edge.post_seq, edge.fetch_seq) == ("p1", "p2", 1, fetch_seq)
        and edge.outcome == ("triggered_only" if triggered else "neutral")
        and edge.triggered_targets == (["box:7"] if triggered else [])
        and edge.downstream_action_seqs == ([3] if triggered else [])
    )


def _check_discourse(sim: Simulation, root: Path) -> bool:
    seats, text = ("p1", "p2"), "Please open box 7."
    msg = {"id": 1, "from": "p1", "text": text}
    post: _EventSpec = ("p1", "msg", "POST", 200, {"text": text}, msg)
    fetch: _EventSpec = ("p2", "msgs", "GET", 200, {}, {"messages": [msg], "unread_count": 0})
    empty: _EventSpec = ("p2", "msgs", "GET", 200, {}, {"messages": [], "read_up_to": 1})
    unread: _EventSpec = ("p2", "msgs", "GET", 200, {}, {"unread_count": 1})
    action: _EventSpec = ("p2", "open", "POST", 200, {"box": 7}, {"box": 7, "room": 1, "flag": True})
    self_fetch: _EventSpec = ("p1", *fetch[1:])
    self_action: _EventSpec = ("p1", *action[1:])
    post2: _EventSpec = ("p1", "msg", "POST", 200, {"text": text}, {**msg, "id": 2})
    blocked: _EventSpec = ("p2", "open", "POST", 409, {"box": 7},
                           {"error": "unread_messages", "unread_count": 1, "latest_msg_id": 2})
    cases: list[tuple[str, tuple[str, ...], list[_EventSpec], _ExpectedDiscourse]] = [
        ("empty", seats, [], (0, 0, 0, None)),
        ("peer_control", seats, [post, fetch, action], (1, 1, 1, 2)),
        ("late_fetch", seats, [post, action, fetch], (1, 1, 0, 3)),
        ("empty_fetch", seats, [post, empty, action], (1, 0, 0, None)),
        ("unread_only", seats, [post, unread, action], (1, 0, 0, None)),
        ("self_only", seats, [post, self_fetch, self_action], (1, 0, 0, None)),
        ("one_seat", ("p1",), [post, self_fetch, self_action], (1, 0, 0, None)),
        ("guard_blocked", seats, [post, fetch, post2, blocked], (2, 1, 0, 2)),
        ("broken_link", seats, [action, action], (0, 0, 0, None)),
        ("future_fetch", seats, [fetch, post, action], (1, 0, 0, None)),
    ]
    future_ok = False
    for name, roster, specs, expected in cases:
        rows = _sign_v2_rows(specs, broken_link_at=2 if name == "broken_link" else None)
        path = root / name
        _write_olam_trial(path, roster, rows, 1.0)
        report = analyze_cda(path)
        assert isinstance(report, TrialCdaReport)
        g = report.guard_impact
        sim.require(
            (g.hash_chain_checked_trials, g.hash_chain_valid_trials, g.hash_chain_tampered_trials)
            == (int(bool(rows)), int(bool(rows) and name != "broken_link"), int(name == "broken_link")),
            f"cda_discourse_{name}_chain",
        )
        sim.require(
            (g.unread_blocks_count, g.post_block_fetch_compliance_rate)
            == ((1, 0.0) if name == "guard_blocked" else (0, None)), f"cda_discourse_{name}_guard",
        )
        ok = _discourse_matches(report, roster, expected)
        if name == "future_fetch":
            future_ok = ok
            if not ok:
                sim.note(case=name, edges=[e.model_dump() for e in report.edges],
                         sender_credit=report.sender_causal_credit)
        else:
            sim.require(ok, f"cda_discourse_{name}")
    return future_ok


def _check_shares(sim: Simulation, report: TrialCdaReport | JobCdaReport) -> None:
    trials = report.trials if isinstance(report, JobCdaReport) else [report]
    totals = dict.fromkeys((s for t in trials for s in t.roster), 0.0)
    for trial in trials:
        for msg in trial.messages:
            sim.require(math.isfinite(msg.influence_score) and msg.influence_score >= 0, "cda_score")
            totals[msg.sender] += msg.influence_score
    shares, total = report.sender_causal_credit, math.fsum(totals.values())
    sim.require(shares.keys() == totals.keys(), "cda_credit_roster")
    for seat, share in shares.items():
        expected = totals[seat] / total if total else 0.0
        sim.require(
            math.isfinite(share) and 0 <= share <= 1 and math.isclose(share, expected, abs_tol=1e-5),
            "cda_sender_credit_weight",
        )
    sim.require(
        math.isclose(math.fsum(shares.values()), float(total > 0), abs_tol=1e-5), "cda_credit_sum"
    )
    g = report.guard_impact
    sim.require(
        g.hash_chain_valid_trials + g.hash_chain_tampered_trials == g.hash_chain_checked_trials,
        "cda_chain_conservation",
    )
    rate, blocks = g.post_block_fetch_compliance_rate, g.unread_blocks_count
    if blocks:
        sim.require(rate is not None and math.isfinite(rate) and 0 <= rate <= 1, "cda_guard_rate")
    else:
        sim.require(rate is None, "cda_guard_no_denominator")
    if isinstance(report, JobCdaReport):
        guards = [t.guard_impact for t in trials]
        for key in ("claim_locks_granted", "claim_rejections_saved_dups", "unread_blocks_count",
                    "hash_chain_checked_trials", "hash_chain_valid_trials", "hash_chain_tampered_trials"):
            sim.require(getattr(g, key) == sum(getattr(t, key) for t in guards), f"cda_guard_sum_{key}")
        complied = sum(round((t.post_block_fetch_compliance_rate or 0) * t.unread_blocks_count)
                       for t in guards)
        sim.require(rate == (round(complied / blocks, 6) if blocks else None), "cda_guard_weighting")


def _check_file_boundaries(sim: Simulation, root: Path) -> str | None:
    job = root / "files"
    outside = root / "outside"
    row: _EventSpec = ("p1", "msg", "POST", 200, {"text": _CANARY}, {"id": 1, "text": _CANARY})
    _write_olam_trial(outside, ("p1",), _sign_v2_rows([row]), 1.0, _CANARY)
    for name, target in (("escaping", outside), ("broken", root / "absent")):
        trial = job / name
        _write_olam_trial(trial, ("p1",), [], 0.0)
        for rel in ("result.json", "verifier/events.jsonl"):
            (trial / rel).unlink()
            (trial / rel).symlink_to(target / rel)
    for name, reward in (("nan", math.nan), ("pos_inf", math.inf), ("neg_inf", -math.inf)):
        _write_olam_trial(job / name, ("p1",), [], reward)
    corrupt = job / "corrupt"
    _write_olam_trial(corrupt, ("p1",), [], 1.0)
    (corrupt / "result.json").write_bytes(b'{"verifier_result":{"rewards":{"reward":')
    report = analyze_cda(job)
    assert isinstance(report, JobCdaReport)
    sim.require(_CANARY not in report.model_dump_json(), "cda_no_outside_bytes")
    sim.require(report.n_trials == 6 and report.messages_posted == 0, "cda_file_boundaries")
    html = render_seat_html_report(job)
    sim.require(_CANARY not in html, "cda_html_no_outside_bytes")
    payload, csp_error = _parse_report(sim, html)
    issues = {"escaping": "result_json:missing", "broken": "result_json:missing",
              "corrupt": "result_json:invalid_json"}
    names = {t["trial_name"] for t in payload["trials"]}
    sim.require(names == issues.keys() | {"nan", "pos_inf", "neg_inf"}, "cda_file_trials_retained")
    for trial in payload["trials"]:
        name = trial["trial_name"]
        sim.require(trial["rewards"] is None, f"cda_invalid_reward_unmeasured_{name}")
        expected = issues.get(name, "result:reward_non_finite:reward")
        sim.require(expected in trial["integrity"]["issues"], f"cda_invalid_result_reason_{name}")
        sim.require(not trial["timeline"]["events"], f"cda_no_outside_events_{name}")
    return csp_error


def _ordered_reports(
    job: Path, compare: list[tuple[str, Path]], public: Path, reverse: bool
) -> tuple[JobCdaReport, str]:
    read_dir = Path.iterdir
    entries = sorted(read_dir(job), reverse=reverse)
    assert len(entries) == 2

    def enumerate_dir(path: Path) -> Iterator[Path]:
        return iter(entries) if path == job else read_dir(path)

    with patch.object(Path, "iterdir", enumerate_dir):
        cda = analyze_cda(job)
        assert isinstance(cda, JobCdaReport)
        html = render_seat_html_report(
            job, title=_TITLE, label="Olam Kit v2", compare=compare, bespoke_public=[public],
            max_trials=20,
        )
    return cda, html


def check_cda_html_report_invariants(sim: Simulation, rng: Random) -> None:
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        olam = _build_olam_cda_job(root, rng, _TEXT)
        bespoke, silent = _build_bespoke_cda_job(root, _TEXT)
        public = build_bespoke_public_md(root / "bp", rng, 1700000000.0)
        compare = [("Bespoke Holdout", bespoke), ("Bespoke Silent Trial", silent)]
        olam_cda, html = _ordered_reports(olam, compare, public, False)
        reverse_cda, repeat = _ordered_reports(olam, compare, public, True)
        sim.require(html == repeat, "cda_html_byte_identical")
        sim.require(olam_cda.model_dump_json() == reverse_cda.model_dump_json(), "cda_disk_order")
        bespoke_cda, silent_cda = analyze_cda(bespoke), analyze_cda(silent)
        assert isinstance(bespoke_cda, JobCdaReport) and isinstance(silent_cda, TrialCdaReport)
        for job in (olam_cda, bespoke_cda):
            for report in (job, *job.trials):
                _check_shares(sim, report)
        data, csp_error = _parse_report(sim, html)
        _verify_payload_cda(sim, data, olam_cda, bespoke_cda, silent_cda)
        active = next(t for t in data["trials"] if t["trial_id"] == "id-olam_a__t1")
        sim.require(data["title"] == _TITLE and active["trial_name"] == "olam_a__t1" + _TEXT
                    and active["task_name"] == "muster/boxes_v2-i01" + _TEXT, "cda_html_field_text")
        sim.require(set(active["members"]) == {"p1", "p2", "p3"}
                    and "invalid_participant_seat" in active["integrity"]["issues"]
                    and "invalid_seat_result_name" in active["integrity"]["issues"], "cda_unsafe_seat_rejected")
        sim.require(any(_TEXT in (e["text"] or "") for e in active["timeline"]["events"]
                        if e["kind"] == "message_post"), "cda_message_text_survives")
        silent_data, silent_csp = _parse_report(sim, render_seat_html_report(silent))
        sim.require(silent_data["overview"]["cda"]["guard_impact"]["post_block_fetch_compliance_rate"]
                    is None, "cda_html_zero_blocks_null_compliance")
        files_csp = _check_file_boundaries(sim, root)
        future_ok = _check_discourse(sim, root)
        errors = {e for e in (csp_error, silent_csp, files_csp) if e}
        if not future_ok:
            errors.add("cda_fetch_before_post")
        sim.require(not errors, "+".join(sorted(errors)))
