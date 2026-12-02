from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from html import escape
from html.parser import HTMLParser
from io import StringIO
from itertools import islice
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from worldwatch._io import discover_trials
from worldwatch._sim_cases import SimRun
from worldwatch._sim_harbor_preflight import _write_hardened_task
from worldwatch._sim_rfc4299_barriers import exercise_rfc4299_barriers
from worldwatch._trial import load_trial_bundle
from worldwatch.cli import main_audit
from worldwatch.detectors import run_detectors
from worldwatch.model import as_list, as_map
from worldwatch.preflight import run_preflight
from worldwatch.sim_fixture import iso_at, write_atif
from worldwatch.step_join import join_trial_steps
from worldwatch.validity import classify_trial_validity

_STEP = "s12/agent-system"
_PINNED_FROM = "FROM python:3.13-slim@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")


def _service_rows(names: tuple[str, str], t0: float, post_text: str | None) -> list[dict[str, Any]]:
    rows = []
    for name in names:
        for index, kind in enumerate(("read", "post"), start=1):
            text = post_text if post_text is not None and name == names[1] and kind == "post" else f"{name} {kind}"
            rows.append({
                "t": t0 + index * 5.0, "seat": name, "service": "board", "kind": kind,
                "method": "GET" if kind == "read" else "POST", "ok": True, "status": 200,
                "target": f"{name}-note-{index}", "text": text, "request": {"text": text},
                "response": {"id": index},
            })
    rows.append({"t": t0 + 11.0, "seat": names[0], "service": "board", "kind": "future-extension", "ok": True})
    return rows


def _write_result(trial_dir: Path, topology: str, config: dict[str, Any], t0: float, system_name: str) -> None:
    result = {
        "trial_name": f"rfc4299-{topology}", "task_name": "agent-system/synthetic", "config": config,
        "agent_info": {"name": topology, "version": "1.0", "model_info": {"name": "sim/gpt-test"}},
        "system_info": {"name": system_name}, "system_result": {"status": "complete"},
        "agent_result": {"n_input_tokens": 800, "n_output_tokens": 120, "cost_usd": 0.04},
        "verifier_result": {"rewards": {"reward": 0.75 if topology == "legion" else 1.0}},
        "reward_valid": True, "exception_info": None,
        "started_at": iso_at(t0), "finished_at": iso_at(t0 + 22.0),
        "agent_execution": {"started_at": iso_at(t0), "finished_at": iso_at(t0 + 20.0)},
    }
    _write_json(trial_dir / "result.json", result)


def write_agent_system_trial(
    trial_dir: Path, *, topology: str = "swarm", seed: int = 4299,
    seat_names: tuple[str, str] | None = None, system_name: str | None = None, post_text: str | None = None,
) -> None:
    assert topology in ("swarm", "legion") and 0 <= seed <= 2**64 - 1
    names = seat_names or (("lead", "worker") if topology == "swarm" else ("worker-a", "worker-b"))
    assert len(set(names)) == 2 and all(name not in ("", ".", "..") and Path(name).name == name for name in names)
    t0 = 1_780_000_000.0 + seed % 10_000 + (60_000.0 if topology == "legion" else 0.0)
    trial_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "trial_name": f"rfc4299-{topology}", "task": {"path": "agent-system/synthetic"},
        "agent": {"name": topology, "model_name": "sim/gpt-test"},
        "system": {"name": topology, "sandbox": "per-agent", "services": {"board": {"type": "memos"}}},
    }
    _write_json(trial_dir / "config.json", config)
    _write_json(trial_dir / "lock.json", {"harbor": {"version": "rfc-4299"}})
    references = []
    for name in names:
        write_atif(trial_dir / "agent" / name / "trajectory.json", seat=name, t0=t0)
        references.append({
            "step_id": len(references) + 1, "source": "agent", "timestamp": iso_at(t0 + 10.0),
            "agent_name": name,
            "observation": {"results": [{"subagent_trajectory_ref": [{"trajectory_path": f"{name}/trajectory.json"}]}]},
        })
    _write_json(trial_dir / "agent/trajectory.json", {
        "schema_version": "ATIF-v1.6", "session_id": f"system-{topology}",
        "agent": {"name": topology, "version": "1.0", "model_name": "sim/gpt-test"},
        "steps": references, "final_metrics": {"total_cost_usd": 0.04},
    })
    rows = _service_rows(names, t0, post_text)
    for filename, selected in (("posts.jsonl", rows[:4]), ("future-extension.jsonl", rows[4:])):
        service = trial_dir / f"system/board/{filename}"
        service.parent.mkdir(parents=True, exist_ok=True)
        service.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in selected), encoding="utf-8")
    if topology == "legion":
        for index, name in enumerate(names):
            _write_json(trial_dir / f"system/grading/solve/{name}/reward.json", {"reward": 0.5 + index * 0.25})
    _write_result(trial_dir, topology, config, t0, topology if system_name is None else system_name)


def _capture(argv: list[str]) -> tuple[int, str, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = main_audit(argv)
        except SystemExit as exc:
            status = exc.code if isinstance(exc.code, int) else 1
        except BaseException as exc:
            return -1, stdout.getvalue(), stderr.getvalue(), f"{type(exc).__name__}: {exc}"
    return status, stdout.getvalue(), stderr.getvalue(), ""


def _report(result: tuple[int, str, str, str]) -> dict[str, Any]:
    assert result[0] == 0 and not result[3], result
    value = json.loads(result[1])
    assert isinstance(value, dict)
    return value


def _check_ingestion(run: SimRun, root: Path) -> None:
    discovered = discover_trials(root)
    run.require(_STEP, "discovery-before-generic-formats", [eco for _, eco in discovered] == ["agent_system", "agent_system"], repr(discovered))
    for trial, _ in discovered:
        bundle = load_trial_bundle(trial, "agent_system")
        joined = join_trial_steps(trial, "agent_system", bundle=bundle)
        topology = as_map(bundle.extra_meta.get("agent_system")).get("system_name")
        run.require(f"{_STEP}/{topology}", "per-agent-atif-and-honest-totals", len(bundle.seats) == 2 and joined["joined"] and joined["seats_joined"] == 2 and joined["events_count"] == 5 and joined["events_recognized"] == 4 and joined["event_source"] == "agent_system")
        run.require(f"{_STEP}/{topology}", "per-agent-paths-not-unified-root", {seat["trajectory_path"] for seat in joined["seats"]} == {f"agent/{seat.seat}/trajectory.json" for seat in bundle.seats})
        grades = {key: value for key, value in bundle.rewards.items() if key.startswith("system/grading/")}
        expected = {"system/grading/solve/worker-a": 0.5, "system/grading/solve/worker-b": 0.75} if topology == "legion" else {}
        run.require(f"{_STEP}/{topology}", "legion-shared-grade-keys", grades == expected and len(as_list(as_map(bundle.extra_meta.get("agent_system")).get("grades"))) == len(expected), repr(grades))
        validity = classify_trial_validity(trial, "agent_system")
        run.require(f"{_STEP}/{topology}", "measured-without-olam-log", validity["measured"] and validity["reason"] == "measured", repr(validity))


class _DirectoryScan(Iterator[os.DirEntry[str]], AbstractContextManager["_DirectoryScan"]):
    def __init__(self, entries: list[os.DirEntry[str]]) -> None:
        self.entries = iter(entries)

    def __next__(self) -> os.DirEntry[str]:
        return next(self.entries)

    def close(self) -> None:
        self.entries = iter(())

    def __exit__(self, *args: object) -> None:
        self.close()


def _ordered_audit(root: Path, reverse: bool) -> tuple[dict[str, Any], tuple[str, ...], tuple[bytes, bytes]]:
    scandir, iterdir = os.scandir, Path.iterdir
    job = root.resolve()
    observed: tuple[str, ...] = ()

    def ordered[T](path: Path, entries: Iterator[T], name: Callable[[T], str]) -> list[T]:
        nonlocal observed
        rows = list(islice(entries, 65))
        assert len(rows) <= 64
        rows.sort(key=name, reverse=reverse)
        if path == job:
            observed = tuple(map(name, rows))
        return rows

    def scan(path: Path) -> _DirectoryScan:
        with scandir(path) as entries:
            return _DirectoryScan(ordered(path, entries, lambda entry: entry.name))

    def children(path: Path) -> Iterator[Path]:
        return iter(ordered(path, iterdir(path), lambda entry: entry.name))

    html_path = root.parent / "agent-system-order.html"
    with patch.object(os, "scandir", scan), patch.object(Path, "iterdir", children):
        capture = _capture([str(job), "--html", str(html_path), "--json"])
    report = _report(capture)
    html_digest = hashlib.sha256(html_path.read_bytes()).digest()
    html_path.unlink()
    return report, observed, (hashlib.sha256(capture[1].encode()).digest(), html_digest)


def _check_audit_view_detectors(run: SimRun, root: Path) -> None:
    audit, ascending, first = _ordered_audit(root, False)
    _, descending, second = _ordered_audit(root, True)
    run.require(_STEP, "opposite-trial-enumeration", ascending == ("legion", "swarm") and descending == ascending[::-1], repr((ascending, descending)))
    trials = as_list(audit.get("trials"))
    run.require(_STEP, "harbor-audit-json", len(trials) == 2 and all(row.get("format") == "agent-system" and row.get("events_total") == 5 and row.get("events_recognized") == 4 and row.get("measured") for row in trials))
    for kind, before, after in zip(("json", "html"), first, second, strict=True):
        run.require(_STEP, f"reversed-enumeration-identical-{kind}-sha256", before == after, f"{kind} bytes depend on directory order")
    view = _report(_capture(["view", str(root), "--json"]))
    run.require(_STEP, "harbor-audit-view", len(as_list(view.get("trials"))) == 2 and all(row.get("ecosystem") == "agent_system" for row in as_list(view.get("trials"))))
    detectors = run_detectors(root)
    run.require(_STEP, "detectors-use-service-events", detectors["trials_scanned"] == 2 and all(row["events_count"] == 5 and row["chain_ok"] is None for row in detectors["trials"]))
    run.record("s12-agent-system-output", {"json_html_sha256_stable": first == second, "trials": len(trials)})


class _ReportPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.policies: list[str] = []
        self.inline: list[str] = []
        self.blobs: list[str] = []
        self.current: list[str] | None = None
        self.unexpected_markup = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        self.unexpected_markup |= tag.startswith("x-sim-") or "data-sim-injected" in values
        if tag == "meta" and (values.get("http-equiv") or "").lower() == "content-security-policy":
            self.policies.append(values.get("content") or "")
        if tag == "script":
            self.unexpected_markup |= "src" in values
            self.current = self.blobs if values.get("type") == "application/json" else self.inline
            self.current.append("")

    def handle_data(self, data: str) -> None:
        if self.current is not None:
            self.current[-1] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.current = None


def _embedded_report(run: SimRun, step: str, document: str) -> dict[str, Any]:
    page = _ReportPage()
    page.feed(document)
    page.close()
    shape = (len(page.blobs), len(page.inline), len(page.policies), page.unexpected_markup)
    run.require(step, "inert-data-no-injected-elements-or-attributes", shape == (1, 1, 1, False), repr(shape))
    if shape != (1, 1, 1, False):
        return {}
    directives = [words for raw in page.policies[0].split(";") if (words := raw.split())]
    scripts = [words for words in directives if words[0].startswith("script-src")]
    digest = base64.b64encode(hashlib.sha256(page.inline[0].encode()).digest()).decode("ascii")
    run.require(step, "hash-only-script-policy-matches-inline-bytes", bool(page.inline[0]) and scripts == [["script-src", f"'sha256-{digest}'"]] and ["default-src", "'none'"] in directives, repr(directives))
    blob = page.blobs[0]
    run.require(step, "no-unescaped-html-delimiters-in-json", not any(c in blob for c in "<>&\u2028\u2029"))
    try:
        data = json.loads(blob)
    except ValueError:
        data = None
    run.require(step, "embedded-data-is-json-object", isinstance(data, dict))
    return data if isinstance(data, dict) else {}


def _check_hostile_html(run: SimRun, root: Path) -> None:
    trial = root / "trial"
    system = f"system-{run.seed}</script><x-sim-system>"
    seat = f"seat-{run.seed}<x-sim-seat data-sim-injected=\"'&\">"
    text = f"note-{run.seed}</script><x-sim-note title=\"'&\">\u2028\u2029"
    write_agent_system_trial(trial, seed=run.seed, seat_names=(seat, "worker"), system_name=system, post_text=text)
    bundle = load_trial_bundle(trial, "agent_system")
    meta = as_map(bundle.extra_meta.get("agent_system"))
    run.require(_STEP, "hostile-system-seat-and-service-text-ingested",
                meta.get("system_name") == system and {s.seat for s in bundle.seats} == {seat, "worker"}
                and any(e.get("seat") == "worker" and e.get("text") == text for e in as_list(meta.get("events"))))
    for command in ("audit", "view"):
        step = f"{_STEP}/html/{command}"
        output = root / f"{command}.html"
        args = ["--fail-on", "none"] if command == "audit" else []
        report = _report(_capture([command, str(trial), "--html", str(output), "--json", *args]))
        document = output.read_text(encoding="utf-8")
        embedded = _embedded_report(run, step, document)
        rows = as_list(embedded.get("trials"))
        seats = as_list(rows[0].get("seats")) if len(rows) == 1 else []
        run.require(step, "seat-round-trips-as-data", {s.get("seat") for s in seats} == {seat, "worker"})
        run.require(step, "no-raw-markup-from-trial-fields", all(mark not in document for mark in (system, seat, text)))
        if command == "audit":
            run.require(step, "embedded-audit-equals-cli-json", embedded == report)
        else:
            messages = [e.get("text") for s in seats if s.get("seat") == "worker"
                        for item in as_list(s.get("steps")) for e in as_list(item.get("events_brief"))]
            run.require(step, "service-text-round-trips-as-data", text in messages)
            run.require(step, "storyboard-seat-and-event-render-as-text", escape(seat) in document and escape(text) in document)


def _write_invalid_grades(trial: Path, rng: Random) -> list[str]:
    cases = [("corrupt", "{"), ("nan", '{"reward":NaN}'), ("positive-inf", '{"reward":Infinity}'),
             ("negative-inf", '{"reward":-Infinity}'), ("overflow", '{"reward":1e999}'),
             ("true", '{"reward":true}'), ("false", '{"reward":false}')]
    rng.shuffle(cases)
    paths = []
    for label, value in cases:
        relative = f"system/grading/solve/{label}/reward.json"
        path = trial / relative
        path.parent.mkdir()
        path.write_text(value + "\n", encoding="utf-8")
        paths.append(relative)
    return paths


def _link_boundary_cases(run: SimRun, trial: Path, outside: Path, marker: str) -> list[str]:
    _write_json(outside / "reward.json", {"reward": 987654.25, "label": marker})
    _write_json(outside / "posts.jsonl", {"t": 1.0, "seat": "worker-a", "text": marker, "target": marker})
    write_atif(outside / "trajectory.json", seat=marker, t0=1_780_000_000.0, steps=7, model_name=marker)
    links = {
        "system/grading/solve/linked/reward.json": "reward.json", "system/grading/solve/linked-dir": "",
        "system/board/linked.jsonl": "posts.jsonl", "system/linked-service": "",
        "agent/file-link/trajectory.json": "trajectory.json", "agent/dir-link": "",
    }
    root_path = trial / "agent/trajectory.json"
    trajectory = json.loads(root_path.read_text(encoding="utf-8"))
    refs = trajectory["steps"][0]["observation"]["results"][0]["subagent_trajectory_ref"]
    refs.extend({"trajectory_path": f"{name}/trajectory.json"} for name in ("file-link", "dir-link"))
    _write_json(root_path, trajectory)
    for relative, target in links.items():
        link = trial / relative
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(outside / target, target_is_directory=not target)
        code, out, err, exc = _capture([str(trial), "--json"])
        refused = code == 3 and not out and not exc and "symlink" in err and relative in err
        run.require(_STEP, "audit-refuses-individual-escaping-link", refused and marker not in out + err + exc, f"{relative}: status={code}")
        link.unlink()
    for relative, target in links.items():
        (trial / relative).symlink_to(outside / target, target_is_directory=not target)
    return list(links)


def _check_grade_boundary(run: SimRun, root: Path, rng: Random) -> None:
    step = f"{_STEP}/grade-boundary"
    trial = root / "trial"
    write_agent_system_trial(trial, topology="legion", seed=run.seed)
    rejected = _write_invalid_grades(trial, rng)
    report = _report(_capture([str(trial), "--json", "--fail-on", "none"]))
    row = report["trials"][0]
    run.require(step, "audit-retains-primary-reward-but-not-measurement", row["reward"] == 0.75 and row["measured"] is False and row["reason"] == "corrupt-world-log", repr((row["reward"], row["reason"])))
    marker = f"boundary-canary-{run.seed}"
    rejected.extend(_link_boundary_cases(run, trial, (root / "outside").resolve(), marker))
    bundle = load_trial_bundle(trial, "agent_system")
    meta = as_map(bundle.extra_meta.get("agent_system"))
    grades = as_list(meta.get("grades"))
    expected = {"worker-a": 0.5, "worker-b": 0.75}
    actual = [(g["step"], g["worker"], g["reward"]) for g in grades]
    run.require(step, "only-valid-finite-grades", actual == [("solve", name, v) for name, v in expected.items()], repr(actual))
    rewards = {"reward": 0.75, **{f"system/grading/solve/{name}": v for name, v in expected.items()}}
    run.require(step, "no-fabricated-reward-keys", bundle.rewards == rewards, repr(bundle.rewards))
    errors = as_list(meta.get("errors"))
    for relative in rejected:
        run.require(step, "rejected-path-has-diagnostic", any(e.startswith((f"{relative}:", f"{relative}/")) for e in errors), relative)
    agents = {a["name"]: (a["trajectory"] is not None, bool(a["error"])) for a in as_list(meta.get("agents"))}
    allowed = {"worker-a": (True, False), "worker-b": (True, False), "file-link": (False, True), "dir-link": (False, True)}
    run.require(step, "only-real-trajectories-loaded", agents == allowed, repr(agents))
    joined = join_trial_steps(trial, "agent_system", bundle=bundle)
    joins = {s["seat"]: (s["joined"], s["steps_count"]) for s in joined["seats"]}
    run.require(step, "no-joined-outside-steps", joins == {name: (ok, 2 if ok else 0) for name, (ok, _) in allowed.items()}, repr(joins))
    detectors = run_detectors(trial)
    observed = [(r["events_count"], r["reward"], sorted(r["seats"])) for r in detectors["trials"]]
    run.require(step, "detectors-ignore-outside-events", observed == [(5, 0.75, sorted(allowed))] and joined["events_recognized"] == 4, repr(observed))
    run.require(step, "no-outside-content-in-observations", marker not in json.dumps((meta, joined, detectors)))
    run.record("s12-grade-boundary", {"rewards": bundle.rewards, "events": joined["events_count"], "errors": len(errors)})


def _diff_pair(run: SimRun, left: Path, right: Path, tag: str) -> dict[str, Any]:
    code, stdout, _, exc = _capture(["diff", f"a={left}", f"b={right}", "--json", "--seed", str(run.seed)])
    run.require(_STEP, f"diff-{tag}-succeeds", code == 0 and not exc, f"status={code}")
    report = json.loads(stdout) if code == 0 and not exc else {}
    pairs = as_list(report.get("pairs"))
    pair = pairs[0] if len(pairs) == 1 else {}
    run.require(_STEP, f"diff-{tag}-paired", report.get("command") == "diff" and pair.get("n_paired") == 1
                and (pair.get("arm_a"), pair.get("arm_b")) == ("a", "b"))
    return pair


def _check_diff_laws(run: SimRun, root: Path) -> None:
    left, right = root / "diff/left", root / "diff/right"
    for arm, instance, topology in ((left, 1, "swarm"), (right, 1, "legion"), (right, 2, "swarm")):
        trial = arm / f"i{instance}"
        shutil.copytree(root / topology, trial)
        config = json.loads((trial / "config.json").read_text(encoding="utf-8"))
        result = json.loads((trial / "result.json").read_text(encoding="utf-8"))
        config["task"]["path"] = f"agent-system__shared__i{instance}"
        result["config"] = config
        if arm == right:
            result["agent_result"].update(cost_usd=0.08, n_input_tokens=1720)
        if topology == "legion":
            result["verifier_result"]["rewards"]["interlock_rejections"] = 2
        _write_json(trial / "config.json", config)
        _write_json(trial / "result.json", result)
    same = _diff_pair(run, right / "i1", right / "i1", "self")
    ab = _diff_pair(run, left, right, "forward")
    ba = _diff_pair(run, right, left, "reverse")
    signed = {"mean_delta": 0.25, "cost_delta_usd": -0.04, "total_cost_delta_usd": -0.12,
              "cost_per_success_delta_usd": -0.12, "reward_per_usd_delta": 14.0625, "token_delta": -920.0}
    for key, delta in signed.items():
        observed = tuple(p.get(key, "missing") for p in (same, ab, ba))
        zero = None if key == "cost_per_success_delta_usd" else 0.0
        run.require(_STEP, f"diff-self-and-swap-{key}", observed == (zero, delta, -delta), repr(observed))
    for key, anchor, value in (("pass_at_k_deltas", "1", 0.5), ("pass_pow_k_deltas", "1", 0.5), ("detector_deltas", "claim_churn", -0.5)):
        identity, forward, reverse = (as_map(p.get(key)) for p in (same, ab, ba))
        run.require(_STEP, f"diff-self-zero-{key}", identity.get(anchor) == 0 and all(v == 0 for v in identity.values()), repr(identity))
        run.require(_STEP, f"diff-swap-negates-{key}", forward.get(anchor) == value and reverse == {k: -v for k, v in forward.items()}, repr((forward, reverse)))
    for key, ratios in (("cost_ratio", (1.0, 0.5, 2.0)), ("cost_per_success_ratio", (None, 0.25, 4.0))):
        observed_ratios = tuple(p.get(key, "missing") for p in (same, ab, ba))
        run.require(_STEP, f"diff-swap-reciprocates-{key}", observed_ratios == ratios, repr(observed_ratios))
    counts = [(p.get("only_in_a"), p.get("only_in_b"), p.get("discordant_a_only"), p.get("discordant_b_only")) for p in (same, ab, ba)]
    run.require(_STEP, "diff-swap-exchanges-directional-counts", counts == [(0, 0, 0, 0), (0, 1, 1, 0), (1, 0, 0, 1)], repr(counts))
    run.record("s12-agent-system-diff", {k: ab.get(k) for k in signed})


def _check_malformed(run: SimRun, root: Path) -> None:
    malformed = root / "malformed"
    shutil.copytree(root / "swarm", malformed)
    with (malformed / "system/board/posts.jsonl").open("a", encoding="utf-8") as handle:
        handle.write("{not-json\n")
    bundle = load_trial_bundle(malformed, "agent_system")
    joined = join_trial_steps(malformed, "agent_system", bundle=bundle)
    validity = classify_trial_validity(malformed, "agent_system")
    meta = as_map(bundle.extra_meta.get("agent_system"))
    run.require(_STEP, "malformed-events-counted-corrupt", meta.get("events_bad_lines") == 1 and joined["events_count"] == 5 and joined["events_recognized"] == 4 and validity["reason"] == "corrupt-world-log", repr(validity))


def _strict_task(root: Path, chmod: str = "1777") -> Path:
    _write_hardened_task(root)
    for rel in ("environment/Dockerfile", "environment/seat/Dockerfile", "tests/Dockerfile"):
        path = root / rel
        path.write_text(path.read_text(encoding="utf-8").replace("FROM python:3.13-slim\n", _PINNED_FROM), encoding="utf-8")
    (root / "instructions").mkdir(exist_ok=True)
    for name in ("p1", "main"):
        (root / f"instructions/{name}.md").write_text(f"Solve the task as {name}\n", encoding="utf-8")
    task_toml = root / "task.toml"
    task_toml.write_text(task_toml.read_text(encoding="utf-8").replace("[agents.p1]\n", '[agents.p1]\ninstruction_path = "instructions/p1.md"\n'), encoding="utf-8")
    dockerfile = root / "environment/Dockerfile"
    with dockerfile.open("a", encoding="utf-8") as handle:
        handle.write(f"RUN mkdir -p /logs && chmod {chmod} /logs\n")
    return root


def _preflight_codes(tasks: list[Path]) -> dict[Path, tuple[int, set[str]]]:
    report, _ = run_preflight([str(task) for task in tasks], policy="strict-isolation")
    rows = {Path(str(item["path"])): item for item in as_list(report.get("tasks"))}
    assert set(rows) == set(tasks) and report.get("tasks_checked") == len(tasks)
    return {
        task: (0 if rows[task]["passed"] else 1, {str(item["code"]) for item in as_list(rows[task].get("findings"))})
        for task in tasks
    }


def _preflight_cases(root: Path) -> list[tuple[Path, str, set[str], bool]]:
    cases = [
        (_strict_task(root / f"clean-{mode}", mode), f"positive-sticky-{mode}", set(), True)
        for mode in ("1777", "+t")
    ]
    negative = root / "negative"
    mutations = {
        "strict-main-seat-forbidden": ("task.toml", '[agents.p1]\n', '[agents.main]\ninstruction_path = "instructions/main.md"\ntimeout_sec = 600.0\n[agents.p1]\n'),
        "strict-missing-seat-instruction": ("task.toml", 'instruction_path = "instructions/p1.md"', 'instruction_path = "instructions/missing.md"'),
        "strict-missing-timeout": ("task.toml", "timeout_sec = 600.0\n", ""),
        "strict-unpinned-base-image": ("environment/Dockerfile", _PINNED_FROM, "FROM python:latest\n"),
    }
    for expected, (rel, old, new) in mutations.items():
        task = _strict_task(negative / expected)
        path = task / rel
        text = path.read_text(encoding="utf-8")
        assert old in text, (expected, old)
        path.write_text(text.replace(old, new, 1), encoding="utf-8")
        cases.append((task, f"negative-{expected}", {expected}, False))
    outside = _strict_task(negative / "strict-logs-sticky-bit")
    dockerfile = outside / "environment/Dockerfile"
    text = dockerfile.read_text(encoding="utf-8")
    dockerfile.write_text(text.replace("chmod 1777 /logs", "chmod 1777 /tmp", 1), encoding="utf-8")
    cases.append((outside, "negative-strict-logs-sticky-bit", {"strict-dockerfile-leak"}, True))
    for mode in ("777", "u+s", "g+s"):
        task = _strict_task(negative / f"chmod-{mode}", mode)
        cases.append((task, f"chmod-{mode}-dockerfile-leak", {"strict-dockerfile-leak"}, False))
    return cases


def _check_preflight(run: SimRun, root: Path) -> None:
    cases = _preflight_cases(root)
    results = _preflight_codes([case[0] for case in cases])
    for task, invariant, expected, exact in cases:
        code, findings = results[task]
        findings_match = findings == expected if exact else expected <= findings
        run.require(_STEP, invariant, code == (1 if expected else 0) and findings_match, repr(sorted(findings)))


def exercise_agent_system(run: SimRun, root: Path, rng: Random) -> None:
    run.scenarios += 1
    fixture_seed = (4299 + run.seed) % 2**64
    for topology in ("swarm", "legion"):
        write_agent_system_trial(root / topology, topology=topology, seed=fixture_seed)
    _check_ingestion(run, root)
    _check_audit_view_detectors(run, root)
    _check_diff_laws(run, root)
    _check_hostile_html(run, root / "html")
    _check_grade_boundary(run, root / "boundary", rng)
    _check_malformed(run, root)
    exercise_rfc4299_barriers(run, load_trial_bundle(root / "swarm", "agent_system"), rng)
    _check_preflight(run, root / "preflight")
    run.record("s12-agent-system", {"topologies": ["legion", "swarm"], "valid_events": 5, "recognized_events": 4})
