from __future__ import annotations

import argparse
import json
import random
import sys
from collections import defaultdict
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
DEFAULT_MAX_ATTRITION = 0.10
MAX_RUNS = 100_000
MAX_MODELS = 16
MAX_NAME_CHARS = 256
MAX_JSON_BYTES = 32 << 20


@dataclass(frozen=True)
class ScheduledRun:
    label: str
    task: str
    models: tuple[str, ...]


@dataclass
class Counts:
    scheduled: int = 0
    started: int = 0
    completed: int = 0
    scored: int = 0
    reward_sum: float = 0.0

    def add(self, started: bool, completed: bool, reward: float | None) -> None:
        assert not completed or started
        assert reward is None or (completed and 0 <= reward <= 1)
        self.scheduled += 1
        self.started += started
        self.completed += completed
        if reward is not None:
            self.scored += 1
            self.reward_sum += reward
        assert 0 <= self.scored <= self.completed <= self.started <= self.scheduled <= MAX_RUNS

    def report(self, threshold: float) -> dict[str, Any]:
        assert 0 < self.scheduled <= MAX_RUNS and 0 <= threshold <= 1
        losses = (self.scheduled - self.started, self.started - self.completed, self.completed - self.scored)
        missing = self.scheduled - self.scored
        assert sum(losses) == missing and all(loss >= 0 for loss in losses)
        assert 0 <= self.reward_sum <= self.scored
        bound = missing / self.scheduled
        return {
            "scheduled": self.scheduled, "started": self.started, "completed": self.completed,
            "scored": self.scored, "lost_before_start": losses[0],
            "lost_before_completion": losses[1], "lost_before_score": losses[2],
            "unscored": missing, "attrition_rate": bound, "survivorship_bias_bound": bound,
            "mean_scored_reward": self.reward_sum / self.scored if self.scored else None,
            "scheduled_mean_min": self.reward_sum / self.scheduled,
            "scheduled_mean_max": (self.reward_sum + missing) / self.scheduled,
            "flagged": bound > threshold,
        }


def _threshold(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("threshold must be in [0, 1]") from exc
    if not 0 <= value <= 1:
        raise argparse.ArgumentTypeError("threshold must be in [0, 1]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.attrition_audit",
        description="Audit attrition of scheduled native repo_suites runs using their output directories.",
        epilog="A run starts when the runner creates its label directory, completes when summary.json "
               "is written, and scores when the summary contains a measured reward in [0, 1].",
    )
    parser.add_argument("--schedule", type=Path, required=True,
                        help='JSON object with runs: [{"label":"run-1","task":"suite-name","model":"model-name"}]; '
                             'use "models": ["m1", "m2"] instead of "model" for mixed runs')
    parser.add_argument("--runs-dir", type=Path, required=True, help="native runner --out-root")
    parser.add_argument("--max-attrition", "--threshold", type=_threshold, default=DEFAULT_MAX_ATTRITION,
                        help="maximum scheduled-to-scored loss fraction (default: %(default)s)")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any aggregate exceeds the threshold")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a regular JSON file: {path}")
    with path.open("rb") as stream:
        raw = stream.read(MAX_JSON_BYTES + 1)
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError(f"JSON exceeds {MAX_JSON_BYTES} bytes: {path}")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object: {path}")
    return value


def _name(value: Any) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_NAME_CHARS:
        raise ValueError("expected a nonempty bounded name")
    if value != value.strip() or not value.isprintable():
        raise ValueError("invalid name")
    return value


def _model_names(values: Any) -> tuple[str, ...]:
    if not isinstance(values, list) or not 0 < len(values) <= MAX_MODELS:
        raise ValueError("expected a bounded nonempty model list")
    names = tuple(sorted({_name(value) for value in values}))
    return names


def _schedule(path: Path) -> list[ScheduledRun]:
    rows = _read_json(path).get("runs")
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_RUNS:
        raise ValueError(f"schedule must contain 1..{MAX_RUNS} runs")
    runs = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) not in ({"label", "task", "model"}, {"label", "task", "models"}):
            raise ValueError("schedule entries require label, task and model or models")
        label, task = _name(row["label"]), _name(row["task"])
        if label in (".", "..") or "/" in label or "\\" in label or label in seen:
            raise ValueError(f"invalid or duplicate run label: {label!r}")
        models = _model_names(row["models"] if "models" in row else [row["model"]])
        seen.add(label)
        runs.append(ScheduledRun(label, task, models))
    assert len(runs) == len(seen) == len(rows)
    return sorted(runs, key=lambda run: run.label)


def _validate_identity(data: dict[str, Any], run: ScheduledRun, path: Path) -> None:
    seat_models = data.get("seat_models")
    if not isinstance(seat_models, dict) or not 0 < len(seat_models) <= MAX_MODELS:
        raise ValueError(f"missing or invalid seat_models: {path}")
    actual = _model_names(list(seat_models.values()))
    if data.get("task") != run.task or actual != run.models or data.get("label", run.label) != run.label:
        raise ValueError(f"run identity disagrees with schedule: {path}")


def _observe(root: Path, run: ScheduledRun) -> tuple[bool, bool, float | None]:
    directory = root / run.label
    if directory.is_symlink():
        raise ValueError(f"run directory is a symlink: {directory}")
    if not directory.exists():
        return False, False, None
    if not directory.is_dir():
        raise ValueError(f"not a run directory: {directory}")
    heartbeat_path = directory / "heartbeat.json"
    if heartbeat_path.exists() or heartbeat_path.is_symlink():
        heartbeat = _read_json(heartbeat_path)
        _validate_identity(heartbeat, run, heartbeat_path)
    summary_path = directory / "summary.json"
    if not summary_path.exists() and not summary_path.is_symlink():
        return True, False, None
    summary = _read_json(summary_path)
    _validate_identity(summary, run, summary_path)
    if summary.get("label") != run.label:
        raise ValueError(f"summary missing run label: {summary_path}")
    reward = summary.get("reward")
    if reward is None:
        return True, True, None
    if type(reward) not in (int, float) or not 0 <= reward <= 1:
        raise ValueError(f"invalid reward: {summary_path}")
    if summary.get("error") is not None:
        raise ValueError(f"summary contains both a reward and an execution error: {summary_path}")
    return True, True, float(reward)


def _group_rows(groups: dict[tuple[str, ...], Counts], keys: tuple[str, ...], threshold: float) -> list[dict[str, Any]]:
    assert 1 <= len(keys) <= 2 and len(groups) <= MAX_RUNS * MAX_MODELS
    return [dict(zip(keys, key, strict=True)) | counts.report(threshold) for key, counts in sorted(groups.items())]

def audit(schedule_path: Path, runs_dir: Path, max_attrition: float = DEFAULT_MAX_ATTRITION) -> dict[str, Any]:
    assert isinstance(schedule_path, Path) and isinstance(runs_dir, Path)
    if not 0 <= max_attrition <= 1:
        raise ValueError("threshold must be in [0, 1]")
    if runs_dir.is_symlink() or not runs_dir.is_dir():
        raise ValueError(f"not a run root directory: {runs_dir}")
    runs = _schedule(schedule_path)
    overall = Counts()
    suites: dict[tuple[str, ...], Counts] = defaultdict(Counts)
    models: dict[tuple[str, ...], Counts] = defaultdict(Counts)
    cells: dict[tuple[str, ...], Counts] = defaultdict(Counts)
    for run in runs:
        observed = _observe(runs_dir, run)
        overall.add(*observed)
        suites[(run.task,)].add(*observed)
        for model in run.models:
            models[(model,)].add(*observed)
            cells[(run.task, model)].add(*observed)
    assert overall.scheduled == len(runs) == sum(count.scheduled for count in suites.values())
    total = overall.report(max_attrition)
    by_suite = _group_rows(suites, ("task",), max_attrition)
    by_model = _group_rows(models, ("model",), max_attrition)
    by_suite_model = _group_rows(cells, ("task", "model"), max_attrition)
    flags = sum(row["flagged"] for row in (total, *by_suite, *by_model, *by_suite_model))
    return {
        "schema": SCHEMA, "ok": flags == 0, "flagged_aggregates": flags, "max_attrition": max_attrition,
        "overall": total, "by_suite": by_suite, "by_model": by_model, "by_suite_model": by_suite_model,
        "assumptions": [
            "The supplied schedule is authoritative; unscheduled directories are not counted.",
            "A started run has a runner output directory; a completed run has a valid terminal summary.",
            "Missing rewards are unmeasured, not zero. Zero rewards are scored.",
            "For rewards in [0, 1], the missing fraction bounds possible absolute survivorship bias; it is not an estimate of actual bias.",
            "Mixed-model runs count once per distinct scheduled model and once in suite and overall totals.",
        ],
    }


def _format_row(label: str, row: dict[str, Any]) -> str:
    return (f"{label}: scheduled={row['scheduled']} started={row['started']} completed={row['completed']} "
            f"scored={row['scored']} lost={row['lost_before_start']}/{row['lost_before_completion']}/"
            f"{row['lost_before_score']} bias_bound={row['survivorship_bias_bound']:.2%} "
            f"flagged={str(row['flagged']).lower()}")


def format_text(report: dict[str, Any]) -> str:
    lines = ["Repo suites attrition audit",
             f"max_attrition={report['max_attrition']:.2%} flagged_aggregates={report['flagged_aggregates']}",
             _format_row("overall", report["overall"])]
    for key, fields in (("by_suite", ("task",)), ("by_model", ("model",)), ("by_suite_model", ("task", "model"))):
        lines.extend(_format_row(" / ".join(row[field] for field in fields), row) for row in report[key])
    lines.extend(report["assumptions"])
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None:
            target = args.out.resolve()
            if target == args.schedule.resolve() or target.is_relative_to(args.runs_dir.resolve()):
                raise ValueError("report output must not overwrite schedule or run evidence")
        report = audit(args.schedule, args.runs_dir, args.max_attrition)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _write_json(path: Path, value: Any) -> None:
    path.write_text(canon(value) + "\n", encoding="utf-8")


def _fixture(root: Path) -> tuple[Path, Path]:
    rng = random.Random(391)
    runs_dir = root / "runs"
    runs_dir.mkdir(exist_ok=True)
    schedule = root / "schedule.json"
    rows = []
    for index in range(8):
        label = f"r{index}"
        task = "api" if index < 4 else "cache"
        models = ["m1", "m2"] if index == 3 else ["m1" if index < 4 else "m2"]
        if len(models) == 1:
            rows.append({"label": label, "task": task, "model": models[0]})
        else:
            rows.append({"label": label, "task": task, "models": models})
        directory = runs_dir / label
        directory.mkdir(exist_ok=True)
        metadata = {"task": task, "seat_models": {str(i): model for i, model in enumerate(models)}}
        _write_json(directory / "heartbeat.json", {**metadata, "started_at": index})
        _write_json(directory / "summary.json", {**metadata, "label": label, "error": None,
                                                  "reward": 0 if index == 0 else rng.choice((0, 1))})
    (runs_dir / "unscheduled").mkdir(exist_ok=True)
    rng.shuffle(rows)
    _write_json(schedule, {"runs": rows})
    return schedule, runs_dir


def _dst_happy(schedule: Path, runs_dir: Path) -> None:
    report = audit(schedule, runs_dir, 0)
    total = report["overall"]
    assert report["ok"] and report["flagged_aggregates"] == 0
    assert (total["scheduled"], total["started"], total["completed"], total["scored"]) == (8, 8, 8, 8)
    assert total["mean_scored_reward"] == total["scheduled_mean_min"] == total["scheduled_mean_max"]
    assert [row["scheduled"] for row in report["by_suite"]] == [4, 4]
    assert [row["scheduled"] for row in report["by_model"]] == [4, 5]
    assert [row["scheduled"] for row in report["by_suite_model"]] == [4, 1, 4]
    assert report == audit(schedule, runs_dir, 0)
    empty = runs_dir.parent / "empty"
    empty.mkdir(exist_ok=True)
    lost = audit(schedule, empty)["overall"]
    assert lost["scheduled"] == lost["lost_before_start"] == 8
    assert lost["started"] == lost["completed"] == lost["scored"] == 0
    assert lost["mean_scored_reward"] is None and lost["flagged"]
    assert (lost["scheduled_mean_min"], lost["scheduled_mean_max"]) == (0, 1)


def _dst_losses(schedule: Path, runs_dir: Path) -> None:
    for name in ("summary.json", "heartbeat.json"):
        (runs_dir / "r1" / name).unlink()
    (runs_dir / "r1").rmdir()
    (runs_dir / "r2" / "summary.json").unlink()
    path = runs_dir / "r3" / "summary.json"
    summary = _read_json(path)
    summary["reward"], summary["error"] = None, "injected verifier fault"
    _write_json(path, summary)
    report = audit(schedule, runs_dir, 0.375)
    total = report["overall"]
    assert (total["scheduled"], total["started"], total["completed"], total["scored"]) == (8, 7, 6, 5)
    assert [total[key] for key in ("lost_before_start", "lost_before_completion", "lost_before_score")] == [1, 1, 1]
    assert total["survivorship_bias_bound"] == 0.375 and not total["flagged"]
    assert total["scheduled_mean_max"] - total["scheduled_mean_min"] == 0.375
    assert report["by_suite"][0]["scored"] == 1 and report["by_suite"][0]["mean_scored_reward"] == 0
    assert report["by_suite_model"][1]["scored"] == 0
    assert report["by_suite_model"][1]["mean_scored_reward"] is None
    assert report["by_suite_model"][1]["survivorship_bias_bound"] == 1
    assert not report["ok"] and report["flagged_aggregates"] == 4
    assert audit(schedule, runs_dir, 1)["ok"]
    assert audit(schedule, runs_dir, 0.374)["overall"]["flagged"]


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, schedule: Path, runs_dir: Path) -> None:
    base = ("--schedule", str(schedule), "--runs-dir", str(runs_dir))
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--max-attrition" in output and not errors
    code, output, errors = _capture(base)
    assert code == 0 and "lost=1/1/1" in output and not errors
    target = root / "report" / "audit.json"
    code, output, errors = _capture((*base, "--json", "--strict", "--out", str(target)))
    assert code == 1 and not errors and output == target.read_text(encoding="utf-8")
    assert output == canon(audit(schedule, runs_dir)) + "\n"
    code, output, errors = _capture((*base, "--json", "--strict", "--threshold", "1"))
    assert code == 0 and json.loads(output)["ok"] and not errors
    for raw in ("-0.1", "1.01", "nan", "inf", "-inf", "bad"):
        code, output, errors = _capture((*base, "--max-attrition", raw))
        assert code == 2 and not output and "error:" in errors
    for target in (schedule, runs_dir / "r0" / "summary.json"):
        code, output, errors = _capture((*base, "--out", str(target)))
        assert code == 2 and not output and "error:" in errors


def _dst_invalid(schedule: Path, runs_dir: Path) -> None:
    argv = ("--schedule", str(schedule), "--runs-dir", str(runs_dir), "--json", "--strict")
    path = runs_dir / "r0" / "summary.json"
    valid = _read_json(path)
    for fault in ({"reward": True}, {"reward": -1}, {"reward": 2}, {"task": "wrong"}, {"seat_models": {"a": "wrong"}}):
        _write_json(path, valid | fault)
        code, output, errors = _capture(argv)
        assert code == 2 and not output and "error:" in errors
    path.write_text("{broken", encoding="utf-8")
    assert _capture(argv)[0] == 2
    _write_json(path, valid)
    original = _read_json(schedule)
    for rows in ([], [original["runs"][0]] * 2, [{"label": "../escape", "task": "api", "model": "m1"}]):
        _write_json(schedule, {"runs": rows})
        code, output, errors = _capture(argv)
        assert code == 2 and not output and "error:" in errors
    _write_json(schedule, original)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    schedule, runs_dir = _fixture(root)
    _dst_happy(schedule, runs_dir)
    _dst_losses(schedule, runs_dir)
    _dst_cli(root, schedule, runs_dir)
    _dst_invalid(schedule, runs_dir)


if __name__ == "__main__":
    raise SystemExit(main())
