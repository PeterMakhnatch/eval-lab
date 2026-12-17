from __future__ import annotations

import hashlib
import math
import os
import re
from collections import Counter
from itertools import islice
from pathlib import Path
from typing import Any

from seatcore.chain import canonical_json, is_sha256_hex, parse_strict_json, strict_int
from seatcore.io import read_regular_text

type Record = dict[str, Any]
_MAX_CASES = 64
_ID = re.compile(r"[a-z0-9][a-z0-9_]{0,79}")


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _identifier(value: Any) -> str:
    _require(isinstance(value, str) and bool(_ID.fullmatch(value)), "invalid public identifier")
    return value


def _revision(value: Any) -> str:
    _require(is_sha256_hex(value), "invalid revision hash")
    return value


def _object(value: Any) -> Record:
    _require(isinstance(value, dict), "expected a JSON object")
    return value


def _items(value: Any) -> list[Any]:
    _require(isinstance(value, list) and 1 <= len(value) <= 1024, "invalid or empty list")
    return value


def _read(root: Path, path: Path) -> Record:
    text, error = read_regular_text(path, max_bytes=1_048_576, root=root)
    if error:
        raise ValueError(f"unsafe, unreadable or oversized {path.name}")
    if text is None:
        raise ValueError(f"missing {path.name}")
    try:
        return _object(parse_strict_json(text))
    except ValueError:
        raise ValueError(f"invalid or duplicate-key JSON in {path.name}") from None


def _folders(path: Path) -> list[Path]:
    folders = []
    with os.scandir(path) as entries:
        for index, entry in enumerate(islice(entries, 129)):
            _require(index < 128, "too many directory entries")
            _require(not entry.is_symlink(), "symlink in case tree")
            if entry.is_dir(follow_symlinks=False):
                folders.append(Path(entry.path))
    return sorted(folders)


def _sources(root: Path) -> tuple[dict[str, str], list[Path]]:
    tree = root / "examples" / "case_studies"
    _require(len(tree.parts) <= 64 and ".." not in tree.parts, "unsafe repository path")
    _require(not any(p.is_symlink() for p in (tree, *tree.parents)), "symlink in repository path")
    public = _read(root, root / "data/public_tasks.json")
    _require(public.get("format") == "mac_bench.public_tasks.v1", "expected MAC_Bench v1 catalog")
    catalog = {}
    for entry in _items(public.get("tasks")):
        task = _identifier(_object(entry).get("task_id"))
        _require(task not in catalog, "duplicate catalog task")
        catalog[task] = _revision(entry.get("world_revision"))
    cases = []
    for section in _folders(tree):
        cases.extend(_folders(section))
        _require(len(cases) <= _MAX_CASES, "too many case directories")
    _require(bool(cases), "no case directories")
    return catalog, cases


def _content(document: Record, category: str, name: str) -> Record:
    _require(document.get("format") == "mac_bench.case_material.v1", "expected case material v1")
    _require(document.get("category") == category, "wrong case material category")
    files = _items(document.get("files"))
    matches = [entry for entry in files if _object(entry).get("name") == name]
    _require(len(matches) == 1, f"missing or duplicate embedded {name}")
    member = matches[0]
    body = _object(member.get("content"))
    _require(member.get("encoding") == "json", f"expected JSON in {name}")
    try:
        digest = hashlib.sha256(canonical_json(body).encode()).hexdigest()
    except UnicodeError:
        raise ValueError(f"invalid Unicode in {name}") from None
    _require(digest == member.get("content_sha256"), f"content hash mismatch in {name}")
    return body


def _goals(evaluation: Record) -> tuple[int, int]:
    goals = _items(evaluation.get("goals"))
    seen = set()
    passed = 0
    for item in goals:
        goal = _object(item)
        key = goal.get("id")
        _require(
            isinstance(key, str) and bool(key) and key not in seen, "invalid or duplicate goal"
        )
        seen.add(key)
        if "passed" in goal:
            _require("status" not in goal and isinstance(goal["passed"], bool), "ambiguous goal")
            passed += int(goal["passed"])
        else:
            _require(goal.get("status") in ("passed", "failed"), "unmeasured goal")
            passed += int(goal["status"] == "passed")
    gc = evaluation.get("gc")
    _require(
        gc is not None
        and type(gc) in (int, float)
        and 0 <= gc <= 1
        and math.isclose(gc, passed / len(goals)),
        "goal count disagrees with gc",
    )
    return passed, len(goals)


def _outcome(episode: Record, evaluation: Record) -> Record:
    _require(episode.get("format") == "collaboration.episode.v2", "expected episode v2")
    _require(episode.get("status") == "completed", "evaluation did not complete")
    verdict = evaluation.get("status")
    _require(verdict in ("passed", "failed"), "unmeasured evaluation")
    success = verdict == "passed"
    _require(
        episode.get("evaluation_status") == verdict
        and evaluation.get("task_success") is success
        and episode.get("task_success") is success,
        "conflicting task outcomes",
    )
    passed, total = _goals(evaluation)
    _require(
        type(episode.get("gc")) in (int, float) and episode["gc"] == evaluation["gc"],
        "conflicting goal completion",
    )
    agents = _items(episode.get("agents_used"))
    _require(
        all(isinstance(a, str) and a for a in agents) and len(set(agents)) == len(agents),
        "invalid or duplicate agents",
    )
    peak = strict_int(episode.get("active_agents_peak"))
    _require(peak is not None and 0 <= peak <= len(agents), "invalid peak agents")
    stop = episode.get("stop_reason")
    _require(isinstance(stop, str) and bool(stop), "missing stop reason")
    return {
        "status": "completed",
        "evaluation_status": verdict,
        "task_success": success,
        "goals_passed": passed,
        "goals_total": total,
        "agents_used": len(agents),
        "active_agents_peak": peak,
        "token_stop": stop == "budget:tokens",
    }


def _case(run: Record, grading: Record, catalog: dict[str, str]) -> Record:
    identity = _object(run.get("identity"))
    for key in ("case_id", "task_id", "method", "execution_revision", "grading_revision"):
        _require(run.get(key) == grading.get(key) == identity.get(key), f"mismatched {key}")
    episode = _content(run, "05_run", "result.json")
    evaluation = _content(grading, "04_evaluation", "evaluation.json")
    task = _identifier(run.get("task_id"))
    _require(task in catalog, "task missing from catalog")
    _require(
        episode.get("task_id") == task
        and episode.get("baseline") == _identifier(run.get("method")),
        "episode task or method mismatch",
    )
    _require(
        isinstance(episode.get("instance_id"), str)
        and episode["instance_id"] == identity.get("original_instance_id"),
        "episode instance mismatch",
    )
    world = _revision(episode.get("world_revision"))
    available = _object(grading.get("availability"))
    verifier = _object(available.get("historical_verifier")).get("availability")
    _require(verifier in ("included", "not_located"), "unknown historical verifier availability")
    return {
        "case_id": _identifier(run.get("case_id")),
        "task_id": task,
        **_outcome(episode, evaluation),
        "historical_verifier": verifier,
        "verifier_revision": _revision(evaluation["verifier_revision"])
        if "verifier_revision" in evaluation
        else None,
        "execution_revision": _revision(run.get("execution_revision")),
        "grading_revision": _revision(run.get("grading_revision")),
        "world_id": _identifier(episode.get("world_id")),
        "world_revision": world,
        "catalog_world_revision": catalog[task],
        "world_revision_changed": world != catalog[task],
    }


def analyze_mac_bench(root: Path) -> Record:
    candidates = []
    try:
        catalog, paths = _sources(root)
    except OSError:
        raise ValueError("cannot read MAC_Bench catalog or case tree") from None
    for path in paths:
        name = path.name if _ID.fullmatch(path.name) else None
        key = name
        try:
            run = _read(root, path / "run.json")
            key = _identifier(run.get("case_id"))
            _require(key == name, "case_id differs from directory")
            row = _case(run, _read(root, path / "evaluation.json"), catalog)
            candidates.append((key, row, None))
        except ValueError as exc:
            candidates.append((key, {"case_id": name}, str(exc)))
    counts = Counter(key for key, _, _ in candidates if key is not None)
    cases, excluded = [], []
    for key, row, reason in candidates:
        if key is not None and counts[key] > 1:
            reason = "duplicate case_id"
        if reason:
            excluded.append({"case_id": row["case_id"], "reason": reason})
        else:
            cases.append(row)
    cases.sort(key=lambda row: row["case_id"])
    successful = sum(row["task_success"] for row in cases)
    assert len(cases) + len(excluded) == len(paths)
    return {
        "format": "evallab.mac_bench.v1",
        "catalog_tasks": len(catalog),
        "completed_evaluations": len(cases),
        "task_successes": successful,
        "task_failures": len(cases) - successful,
        "token_stops": sum(r["token_stop"] for r in cases),
        "historical_verifier_not_located": sum(
            r["historical_verifier"] == "not_located" for r in cases
        ),
        "world_revisions_changed": sum(r["world_revision_changed"] for r in cases),
        "cases": cases,
        "excluded": excluded,
    }


def render_mac_bench(report: Record) -> str:
    lines = [
        f"MAC_Bench v1    Evaluations completed {report['completed_evaluations']}    "
        f"Tasks passed {report['task_successes']}    Failed {report['task_failures']}    "
        f"Excluded {len(report['excluded'])}",
        "Case                          Verdict  Goals   Agents used/peak  Token stop  Verifier     World → catalog",
    ]
    for r in report["cases"]:
        goals = f"{r['goals_passed']}/{r['goals_total']}"
        agents = f"{r['agents_used']}/{r['active_agents_peak']}"
        stop = "yes" if r["token_stop"] else "no"
        lines.append(
            f"{r['case_id']:<29} {r['evaluation_status']:<8} {goals:<7} {agents:<17} "
            f"{stop:<11} {r['historical_verifier']:<12} {r['world_revision'][:10]} → "
            f"{r['catalog_world_revision'][:10]}"
        )
    for row in report["excluded"]:
        lines.append(f"Excluded {row['case_id'] or 'case'} — {row['reason']}")
    lines.append(
        "Verifier availability comes from the case archive. A catalog change alone does not establish a grading error."
    )
    return "\n".join(lines)
