from __future__ import annotations

import argparse
import json
import math
import random
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
MAX_ROWS = 100_000
MAX_LINE_BYTES = 16_384
MAX_INPUT_BYTES = 64 << 20
FACTORS = ("task", "model", "seed")
COMPONENTS = (*FACTORS, "residual")
Cell = tuple[str, str, str]


@dataclass(frozen=True)
class Observation:
    suite: str
    cell: Cell
    score: float | None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.variance_decomp",
        description="Partition normalized score variance in balanced, crossed experiments by suite.",
        epilog="The warehouse does not record experiment seeds. Supply explicit seed IDs, not run IDs. "
        "Each row is one independent score observation; repeated cells are replicates.",
    )
    parser.add_argument("--input", required=True, type=Path,
                        help="JSONL rows with suite, task, model, seed and score (0 to 1 or null)")
    parser.add_argument("--suite", help="select one experiment suite")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any selected suite has undefined ICC")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to a file instead of stdout")
    return parser


def _identifier(value: Any, field: str) -> str:
    if field == "seed" and type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty identifier")
    return value


def _parse_row(raw: Any) -> Observation:
    if not isinstance(raw, dict) or not {"suite", *FACTORS, "score"}.issubset(raw):
        raise ValueError("expected an object with suite, task, model, seed and score")
    suite = _identifier(raw["suite"], "suite")
    cell = (_identifier(raw["task"], "task"), _identifier(raw["model"], "model"),
            _identifier(raw["seed"], "seed"))
    score = raw["score"]
    if score is not None:
        if type(score) not in (int, float) or not 0 <= score <= 1:
            raise ValueError("score must be a finite number between 0 and 1 or null")
        score = float(score)
    return Observation(suite, cell, score)


def load_scores(path: Path) -> list[Observation]:
    assert isinstance(path, Path)
    rows: list[Observation] = []
    size = 0
    with path.open("rb") as stream:
        for index in range(1, MAX_ROWS + 2):
            line = stream.readline(MAX_LINE_BYTES + 1)
            if not line:
                break
            size += len(line)
            if len(line) > MAX_LINE_BYTES or size > MAX_INPUT_BYTES or index > MAX_ROWS:
                raise ValueError(f"input exceeds size or row limit at line {index}")
            try:
                rows.append(_parse_row(json.loads(line)))
            except (ValueError, UnicodeError, RecursionError) as exc:
                raise ValueError(f"invalid score record at line {index}: {exc}") from exc
    assert len(rows) <= MAX_ROWS
    return rows


def _design(rows: Sequence[Observation]) -> dict[str, Any]:
    assert 0 < len(rows) <= MAX_ROWS
    counts = Counter(row.cell for row in rows)
    levels = {factor: len({cell[index] for cell in counts}) for index, factor in enumerate(FACTORS)}
    expected = math.prod(levels.values())
    repeats = min(counts.values())
    balanced = len(counts) == expected and repeats == max(counts.values())
    unmeasured = sum(row.score is None for row in rows)
    findings = []
    if any(count < 2 for count in levels.values()):
        findings.append("each factor needs at least two levels")
    if not balanced:
        findings.append("each task/model/seed combination needs equal replication")
    if unmeasured:
        findings.append("scores are missing")
    assert len(counts) <= expected and 0 <= unmeasured <= len(rows)
    return {
        "run_count": len(rows), "unmeasured_count": unmeasured,
        "levels": levels, "observed_cells": len(counts), "expected_cells": expected,
        "replicates_per_cell": repeats if balanced else None, "findings": findings,
    }


def _center(rows: Sequence[Observation]) -> tuple[list[float], float]:
    assert rows and rows[0].score is not None
    origin = rows[0].score
    offsets = []
    for row in rows:
        assert row.score is not None and 0 <= row.score <= 1
        offsets.append(row.score - origin)
    mean_offset = math.fsum(offsets) / len(rows)
    centered = [offset - mean_offset for offset in offsets]
    return centered, origin + mean_offset


def _factor_means(rows: Sequence[Observation], centered: Sequence[float], index: int) -> dict[str, float]:
    assert 0 <= index < len(FACTORS) and len(rows) == len(centered)
    groups: dict[str, list[float]] = {}
    for row, value in zip(rows, centered, strict=True):
        groups.setdefault(row.cell[index], []).append(value)
    assert len(groups) >= 2 and len(rows) % len(groups) == 0
    per_group = len(rows) // len(groups)
    assert all(len(values) == per_group for values in groups.values())
    return {key: math.fsum(values) / per_group for key, values in groups.items()}


def _mean_square(values: Sequence[float]) -> float:
    assert values
    return math.fsum(value * value for value in values) / len(values)


def _partition(rows: Sequence[Observation]) -> tuple[float, float, dict[str, float]]:
    assert 0 < len(rows) <= MAX_ROWS
    centered, mean = _center(rows)
    effects = [_factor_means(rows, centered, index) for index in range(len(FACTORS))]
    components = {factor: _mean_square(list(effect.values()))
                  for factor, effect in zip(FACTORS, effects, strict=True)}
    residuals = [value - math.fsum(effect[key] for effect, key in zip(effects, row.cell, strict=True))
                 for row, value in zip(rows, centered, strict=True)]
    components["residual"] = _mean_square(residuals)
    total = _mean_square(centered)
    assert all(math.isfinite(value) and value >= 0 for value in components.values())
    assert math.isclose(math.fsum(components.values()), total, rel_tol=1e-10, abs_tol=1e-30)
    return mean, total, components


def _suite_report(suite: str, rows: Sequence[Observation]) -> dict[str, Any]:
    design = _design(rows)
    report: dict[str, Any] = {
        "suite": suite, **design, "mean_score": None, "total_variance": None,
        "variance_components": dict.fromkeys(COMPONENTS),
        "variance_shares": dict.fromkeys(COMPONENTS), "intraclass_correlation": None,
        "dominant_noise_source": None, "dominant_sources": [], "ok": False,
    }
    if design["findings"]:
        return report
    ordered = sorted(rows, key=lambda row: (row.cell, row.score or 0.0))
    mean, total, components = _partition(ordered)
    report.update(mean_score=mean, total_variance=total, variance_components=components)
    if total == 0:
        report["findings"].append("zero score variance; ICC is undefined")
        return report
    shares = {name: value / total for name, value in components.items()}
    assert math.isclose(math.fsum(shares.values()), 1.0, rel_tol=1e-10)
    largest = max(components.values())
    dominant = [name for name in COMPONENTS if math.isclose(components[name], largest, rel_tol=1e-10)]
    assert dominant
    report.update(variance_shares=shares, intraclass_correlation=shares["task"],
                  dominant_sources=dominant, dominant_noise_source=dominant[0] if len(dominant) == 1 else "tie",
                  ok=True)
    return report


def build_report(rows: Sequence[Observation], suite: str | None = None) -> dict[str, Any]:
    assert len(rows) <= MAX_ROWS
    if suite is not None:
        _identifier(suite, "suite")
    groups: dict[str, list[Observation]] = {}
    for row in rows:
        if suite is None or row.suite == suite:
            groups.setdefault(row.suite, []).append(row)
    suites = [_suite_report(name, group) for name, group in sorted(groups.items())]
    findings = [] if suites else ["no selected score observations"]
    return {
        "schema": SCHEMA, "suite_filter": suite, "method": "balanced_crossed_empirical_population_variance",
        "icc_definition": "task variance / total variance; same-task independent draws across models and seeds",
        "residual_definition": "all interactions and within-cell replicate variation",
        "run_count": sum(row["run_count"] for row in suites), "suites": suites, "findings": findings,
        "ok": bool(suites) and all(row["ok"] for row in suites),
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = ["Repo suites variance decomposition", f"Method: {report['method']}",
             f"ICC: {report['icc_definition']}", f"Residual: {report['residual_definition']}",
             "Descriptive components for the observed balanced design, not fitted random-effects estimates.",
             f"Runs: {report['run_count']}; suites: {len(report['suites'])}"]
    for row in report["suites"]:
        lines.append(f"Suite {row['suite']!r}: runs={row['run_count']} levels={canon(row['levels'])}")
        lines.append(f"  total_variance={row['total_variance']} "
                     f"intraclass_correlation={row['intraclass_correlation']}")
        lines.append(f"  variance_components={canon(row['variance_components'])}")
        lines.append(f"  variance_shares={canon(row['variance_shares'])}")
        lines.append(f"  dominant_noise_source={row['dominant_noise_source']} "
                     f"dominant_sources={canon(row['dominant_sources'])}")
        lines.extend(f"  finding: {finding}" for finding in row["findings"])
    lines.extend(f"finding: {finding}" for finding in report["findings"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(load_scores(args.input), args.suite)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            if args.out.resolve() == args.input.resolve() or (args.out.exists() and args.out.samefile(args.input)):
                raise ValueError("--out must not overwrite the input")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _fixture(suite: str, weights: tuple[float, float, float, float]) -> list[dict[str, Any]]:
    assert math.fsum(weights) <= 0.5 and all(weight >= 0 for weight in weights)
    rows = []
    for task in (-1, 1):
        for model in (-1, 1):
            for seed in (-1, 1):
                for replicate in (-1, 1):
                    score = 0.5 + math.fsum(weight * sign for weight, sign in zip(
                        weights, (task, model, seed, replicate), strict=True))
                    rows.append({"suite": suite, "task": f"t{task}", "model": f"m{model}",
                                 "seed": seed, "score": score})
    assert len(rows) == 16
    return rows


def _report(raw: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return build_report([_parse_row(row) for row in raw])


def _dst_partition() -> list[dict[str, Any]]:
    rows = []
    weights = (0.25, 0.125, 0.0625, 0.03125)
    for index, source in enumerate(COMPONENTS):
        rotated = (weights[-index % 4], weights[(1 - index) % 4],
                   weights[(2 - index) % 4], weights[(3 - index) % 4])
        cases = _fixture(source, rotated)
        rows.extend(cases)
        report = _report(cases)["suites"][0]
        expected = {name: weight ** 2 for name, weight in zip(COMPONENTS, rotated, strict=True)}
        assert report["ok"] and report["mean_score"] == 0.5
        assert report["variance_components"] == expected
        assert report["total_variance"] == math.fsum(expected.values())
        assert report["intraclass_correlation"] == expected["task"] / report["total_variance"]
        assert report["dominant_noise_source"] == source and report["replicates_per_cell"] == 2
    baseline = canon(_report(rows))
    for seed in range(20261207, 20261210):
        random.Random(seed).shuffle(rows)
        assert canon(_report(rows)) == baseline
    interaction = _fixture("interaction", (0, 0, 0, 0))
    for row in interaction:
        row["score"] = 0.75 if row["task"][1:] == row["model"][1:] else 0.25
    report = _report(interaction)["suites"][0]
    assert report["variance_components"] == {"task": 0, "model": 0, "seed": 0, "residual": 0.0625}
    assert report["intraclass_correlation"] == 0
    return rows


def _dst_design_faults() -> None:
    rows = _fixture("fault", (0.25, 0.125, 0, 0))
    for corrupted, finding in (
        (rows[:-1], "equal replication"),
        ([{**rows[0], "score": None}, *rows[1:]], "scores are missing"),
        ([row for row in rows if row["seed"] == 1], "at least two levels"),
        (rows[2:], "equal replication"),
    ):
        report = _report(corrupted)
        suite = report["suites"][0]
        assert not report["ok"] and not suite["ok"]
        assert any(finding in value for value in suite["findings"])
        assert suite["intraclass_correlation"] is None and suite["total_variance"] is None
    constant = _report(_fixture("constant", (0, 0, 0, 0)))["suites"][0]
    assert not constant["ok"] and constant["total_variance"] == 0
    assert constant["intraclass_correlation"] is None and constant["dominant_noise_source"] is None
    tied = _report(_fixture("tie", (0.125, 0.125, 0, 0)))["suites"][0]
    assert tied["ok"] and tied["intraclass_correlation"] == 0.5
    assert tied["dominant_noise_source"] == "tie" and tied["dominant_sources"] == ["task", "model"]
    assert not _report([])["ok"]


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _write_rows(path: Path, rows: Sequence[dict[str, Any]]) -> None:
    path.write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")


def _dst_cli(root: Path, rows: Sequence[dict[str, Any]]) -> None:
    path = root / "scores.jsonl"
    _write_rows(path, rows)
    args = ("--input", str(path))
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--suite" in output and "--strict" in output and not errors
    code, output, errors = _capture((*args, "--json", "--strict"))
    assert code == 0 and not errors and output == canon(_report(rows)) + "\n"
    assert len(json.loads(output)["suites"]) == 4
    code, text, errors = _capture((*args, "--suite", "task"))
    assert code == 0 and not errors and "dominant_noise_source=task" in text and "Suite 'model'" not in text
    target = root / "nested" / "variance.json"
    code, stdout, errors = _capture((*args, "--json", "--out", str(target)))
    assert code == 0 and not stdout and not errors and target.read_text(encoding="utf-8") == output
    for strict, expected in (((), 0), (("--strict",), 1)):
        code, text, errors = _capture((*args, "--suite", "absent", "--json", *strict))
        assert code == expected and not errors and not json.loads(text)["ok"]
    original = path.read_bytes()
    code, stdout, errors = _capture((*args, "--out", str(path)))
    assert code == 2 and not stdout and "overwrite" in errors and path.read_bytes() == original
    _write_rows(path, _fixture("bad", (0.25, 0.125, 0, 0))[:-1])
    code, text, errors = _capture((*args, "--json", "--strict"))
    assert code == 1 and not errors and not json.loads(text)["ok"]


def _dst_input_faults(root: Path) -> None:
    path = root / "corrupted.jsonl"
    valid = _fixture("valid", (0.25, 0.125, 0, 0))[0]
    for malformed in ("{", "[]", canon({**valid, "score": True}), canon({**valid, "score": -1}),
                      canon({**valid, "seed": None}), canon(valid).replace('"score":', '"no_score":')):
        path.write_text(canon(valid) + "\n" + malformed + "\n", encoding="utf-8")
        code, output, errors = _capture(("--input", str(path), "--json"))
        assert code == 2 and not output and "line 2" in errors
    for value in ("NaN", "Infinity", "1e999"):
        raw = json.dumps({**valid, "score": "invalid"}).replace('"invalid"', value)
        path.write_text(raw + "\n", encoding="utf-8")
        code, output, errors = _capture(("--input", str(path)))
        assert code == 2 and not output and "score must be" in errors
    path.write_bytes(b"x" * (MAX_LINE_BYTES + 1))
    code, output, errors = _capture(("--input", str(path)))
    assert code == 2 and not output and "size or row limit" in errors
    code, output, errors = _capture(("--input", str(root / "missing.jsonl")))
    assert code == 2 and not output and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    rows = _dst_partition()
    _dst_design_faults()
    _dst_cli(root, rows)
    _dst_input_faults(root)


if __name__ == "__main__":
    raise SystemExit(main())
