from __future__ import annotations

import argparse
import io
import json
import math
import random
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from fractions import Fraction
from itertools import combinations, islice
from pathlib import Path
from typing import Any

from .rt_common import canon

FIELDS = ("stop_reason", "first_failure", "blame", "loop_kind", "pass_copied", "sft_cut")
DEFAULT_MIN_KAPPA = 0.6
MAX_RATERS = 16
MAX_RUNS = 20_000
MAX_FILE_BYTES = 16 << 20
MAX_DISPUTES = 1000
Labels = dict[str, str]
Rater = dict[str, Labels]
Raters = dict[str, Rater]


def _floor(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a number in [-1, 1]") from exc
    if not math.isfinite(value) or not -1 <= value <= 1:
        raise argparse.ArgumentTypeError("expected a finite number in [-1, 1]")
    return value


def _limit(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an integer") from exc
    if not 0 <= value <= MAX_DISPUTES:
        raise argparse.ArgumentTypeError(f"expected an integer in [0, {MAX_DISPUTES}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.rater_agreement",
        description="Compare independent blind trace-review raters on nominal labels.",
        epilog="Each input is one rater: a JSON object, JSON array, JSONL file, or directory of such files. "
        "Join by trial (or run_id). Explicit null is a label; absent fields are missing. "
        "Cohen uses pairwise overlap; Fleiss uses only runs labeled by every rater. "
        "Compare first_failure by ref and sft_cut by (clean, cut_step_id), excluding explanatory prose.",
    )
    parser.add_argument("inputs", nargs="+", type=Path, help="2 or more independent rater inputs")
    parser.add_argument("--field", action="append", choices=FIELDS, help="repeat to select fields; default: observed fields")
    parser.add_argument("--min-kappa", "--floor", type=_floor, default=DEFAULT_MIN_KAPPA,
                        help="minimum acceptable Cohen and Fleiss kappa (default: %(default)s)")
    parser.add_argument("--top", type=_limit, default=20, help="maximum disputed runs to list")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any selected kappa is below the floor or undefined")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _unique_object(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _decode(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)


def _files(path: Path) -> list[Path]:
    if path.is_file():
        return [path.resolve()]
    if not path.is_dir():
        raise ValueError(f"rater input is not a file or directory: {path}")
    entries = list(islice(path.iterdir(), MAX_RUNS + 1))
    if len(entries) > MAX_RUNS:
        raise ValueError(f"too many directory entries: {path}")
    files = sorted(entry.resolve() for entry in entries if entry.suffix in (".json", ".jsonl") and entry.is_file())
    if not files:
        raise ValueError(f"no label files in {path}")
    return files


def _rows(path: Path) -> Iterator[Any]:
    with path.open("rb") as stream:
        raw = stream.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError(f"label file exceeds {MAX_FILE_BYTES} bytes")
    text = raw.decode("utf-8")
    if path.suffix == ".jsonl":
        for number, line in enumerate(io.StringIO(text), 1):
            if line.strip():
                try:
                    yield _decode(line)
                except ValueError as exc:
                    raise ValueError(f"line {number}: {exc}") from exc
    else:
        value = _decode(text)
        if isinstance(value, list):
            if len(value) > MAX_RUNS:
                raise ValueError("too many label rows")
            yield from value
        else:
            yield value


def _category(field: str, value: Any) -> str:
    assert field in FIELDS
    if field == "first_failure":
        if isinstance(value, dict):
            value = value.get("ref")
            if not isinstance(value, str) or not value.strip():
                raise ValueError("first_failure.ref must be a nonempty string")
        elif value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError("first_failure must be a ref, object, or null")
    elif field == "sft_cut":
        if value is not None:
            if not isinstance(value, dict) or type(value.get("clean")) is not bool:
                raise ValueError("sft_cut.clean must be a boolean")
            step = value.get("cut_step_id")
            if type(step) is not int or step < 0:
                raise ValueError("sft_cut.cut_step_id must be a nonnegative integer")
            value = {"clean": value["clean"], "cut_step_id": step}
    elif field == "pass_copied":
        if value is not None and type(value) is not bool:
            raise ValueError("pass_copied must be a boolean or null")
    elif not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return canon(value)


def _record(row: Any) -> tuple[str, Labels]:
    if not isinstance(row, dict):
        raise ValueError("expected a label object")
    trial = row.get("trial", row.get("run_id"))
    if not isinstance(trial, str) or not trial.strip():
        raise ValueError("expected a nonempty trial or run_id")
    if "run_id" in row and row["run_id"] != trial:
        raise ValueError("trial and run_id differ")
    labels = {field: _category(field, row[field]) for field in FIELDS if field in row}
    if not labels:
        raise ValueError(f"{trial}: no recognized review fields")
    return trial, labels


def _load_rater(files: Sequence[Path]) -> Rater:
    assert 0 < len(files) <= MAX_RUNS
    result: Rater = {}
    for path in files:
        try:
            for row in _rows(path):
                trial, labels = _record(row)
                if trial in result:
                    raise ValueError(f"duplicate trial: {trial}")
                if len(result) >= MAX_RUNS:
                    raise ValueError("too many trials")
                result[trial] = labels
        except (ValueError, OSError, RecursionError) as exc:
            raise ValueError(f"{path}: {exc}") from exc
    if not result:
        raise ValueError(f"no review rows in {files[0]}")
    return result


def load_raters(paths: Sequence[Path], out: Path | None = None) -> Raters:
    if not 2 <= len(paths) <= MAX_RATERS:
        raise ValueError(f"expected between 2 and {MAX_RATERS} rater inputs")
    raters: Raters = {}
    used: set[Path] = set()
    output = out.resolve() if out is not None else None
    for path in sorted(path.resolve() for path in paths):
        files = _files(path)
        if len(set(files)) != len(files) or used.intersection(files):
            raise ValueError(f"duplicate or overlapping rater inputs: {path}")
        if output in files:
            raise ValueError(f"report would overwrite a label file: {output}")
        used.update(files)
        raters[str(path)] = _load_rater(files)
    assert len(raters) == len(paths)
    return raters


def _metrics(n: int, observed: Fraction | None, expected: Fraction | None) -> dict[str, Any]:
    assert n >= 0
    assert (observed is None) == (expected is None) == (n == 0)
    kappa = None
    if observed is not None and expected is not None:
        assert 0 <= observed <= 1 and 0 <= expected <= 1
        if expected != 1:
            kappa = float((observed - expected) / (1 - expected))
            assert -1 <= kappa <= 1
    return {
        "runs": n, "raw_agreement": None if observed is None else float(observed),
        "expected_agreement": None if expected is None else float(expected), "kappa": kappa,
    }


def _cohen(left: dict[str, str], right: dict[str, str]) -> dict[str, Any]:
    common = left.keys() & right.keys()
    n = len(common)
    if not n:
        return _metrics(0, None, None)
    a = Counter(left[run] for run in common)
    b = Counter(right[run] for run in common)
    equal = sum(left[run] == right[run] for run in common)
    chance = sum(count * b[label] for label, count in a.items())
    return _metrics(n, Fraction(equal, n), Fraction(chance, n * n))


def _fleiss(columns: Sequence[dict[str, str]]) -> dict[str, Any]:
    r = len(columns)
    assert 2 <= r <= MAX_RATERS
    common = set(columns[0])
    for column in columns[1:]:
        common.intersection_update(column)
    n = len(common)
    if not n:
        return _metrics(0, None, None)
    totals: Counter[str] = Counter()
    equal = 0
    for run in common:
        counts = Counter(column[run] for column in columns)
        totals.update(counts)
        equal += sum(count * (count - 1) for count in counts.values())
    assert totals.total() == n * r
    chance = sum(count * count for count in totals.values())
    return _metrics(n, Fraction(equal, n * r * (r - 1)), Fraction(chance, (n * r) ** 2))


def _meets_floor(metric: dict[str, Any], floor: float) -> bool:
    kappa = metric["kappa"]
    return kappa is not None and kappa >= floor


def _field_report(raters: Raters, field: str, runs: set[str], floor: float) -> dict[str, Any]:
    columns = {name: {run: labels[field] for run, labels in table.items() if field in labels}
               for name, table in raters.items()}
    pairs = [{"raters": [a, b], **_cohen(columns[a], columns[b])} for a, b in combinations(columns, 2)]
    fleiss = _fleiss(tuple(columns.values()))
    coverage = {name: len(column) for name, column in columns.items()}
    return {
        "cohen": pairs, "fleiss": fleiss, "coverage": coverage,
        "missing_labels": len(runs) * len(raters) - sum(coverage.values()),
        "null_labels": sum(value == "null" for column in columns.values() for value in column.values()),
        "ok": _meets_floor(fleiss, floor) and all(_meets_floor(pair, floor) for pair in pairs),
    }


def _disputes(raters: Raters, fields: Sequence[str], runs: set[str], top: int) -> tuple[int, list[dict[str, Any]]]:
    disputed: list[tuple[Fraction, int, str, dict[str, Any]]] = []
    for run in runs:
        compared, different = 0, 0
        votes: dict[str, Any] = {}
        for field in fields:
            labels = {name: table[run][field] for name, table in raters.items()
                      if run in table and field in table[run]}
            counts = Counter(labels.values())
            pairs = len(labels) * (len(labels) - 1) // 2
            disagreements = pairs - sum(count * (count - 1) // 2 for count in counts.values())
            compared += pairs
            different += disagreements
            if disagreements:
                votes[field] = {name: json.loads(label) for name, label in labels.items()}
        if different:
            assert 0 < different <= compared
            score = Fraction(different, compared)
            row = {"trial": run, "disagreement_rate": float(score), "disagreements": different,
                   "comparisons": compared, "fields": votes}
            disputed.append((-score, -different, run, row))
    disputed.sort(key=lambda item: item[:3])
    return len(disputed), [item[3] for item in disputed[:top]]


def build_report(raters: Raters, *, fields: Sequence[str] | None = None,
                 min_kappa: float = DEFAULT_MIN_KAPPA, top: int = 20) -> dict[str, Any]:
    assert 2 <= len(raters) <= MAX_RATERS
    assert math.isfinite(min_kappa) and -1 <= min_kappa <= 1
    assert 0 <= top <= MAX_DISPUTES
    assert all(0 < len(table) <= MAX_RUNS for table in raters.values())
    raters = dict(sorted(raters.items()))
    runs = set().union(*(table.keys() for table in raters.values()))
    if len(runs) > MAX_RUNS:
        raise ValueError("too many distinct trials across raters")
    observed = {field for table in raters.values() for labels in table.values() for field in labels}
    selected = set(fields) if fields is not None else observed
    if not selected or not selected.issubset(FIELDS):
        raise ValueError("expected at least one recognized review field")
    ordered = [field for field in FIELDS if field in selected]
    summaries = {field: _field_report(raters, field, runs, min_kappa) for field in ordered}
    total, disputed = _disputes(raters, ordered, runs, top)
    assert 0 <= len(disputed) <= total <= len(runs)
    return {"schema": 1, "raters": list(raters), "runs": len(runs), "min_kappa": min_kappa,
            "fields": summaries, "disputed_run_count": total, "most_disputed_runs": disputed,
            "ok": all(summary["ok"] for summary in summaries.values())}


def _number(value: float | None) -> str:
    return "undefined" if value is None else f"{value:.4f}"


def _metric_text(metric: dict[str, Any]) -> str:
    return (f"n={metric['runs']} raw={_number(metric['raw_agreement'])} "
            f"kappa={_number(metric['kappa'])}")


def format_text(report: dict[str, Any]) -> str:
    status = "PASS" if report["ok"] else "BELOW FLOOR OR UNDEFINED"
    lines = [f"Rater agreement: {status}",
             f"Raters: {len(report['raters'])}; runs: {report['runs']}; kappa floor: {report['min_kappa']}"]
    for field, summary in report["fields"].items():
        lines.append(f"{field}: Fleiss {_metric_text(summary['fleiss'])}; missing={summary['missing_labels']}; "
                     f"null={summary['null_labels']}")
        for pair in summary["cohen"]:
            a, b = pair["raters"]
            lines.append(f"  Cohen {a} vs {b}: {_metric_text(pair)}")
    lines.append(f"Most disputed runs ({report['disputed_run_count']} total):")
    for row in report["most_disputed_runs"]:
        lines.append(f"  {row['trial']}: {row['disagreements']}/{row['comparisons']} disagree; "
                     + ", ".join(sorted(row["fields"])))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        raters = load_raters(args.inputs, args.out)
        report = build_report(raters, fields=args.field, min_kappa=args.min_kappa, top=args.top)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_metrics() -> None:
    left = dict(zip("abcd", "xxyy", strict=True))
    right = dict(zip("abcd", "xxxy", strict=True))
    third = dict(zip("abcd", "xyyy", strict=True))
    cohen = _cohen(left, right)
    assert cohen == {"runs": 4, "raw_agreement": 0.75, "expected_agreement": 0.5, "kappa": 0.5}
    assert _fleiss((left, right))["kappa"] == float(Fraction(7, 15))
    fleiss = _fleiss((left, right, third))
    assert fleiss == {"runs": 4, "raw_agreement": 2 / 3, "expected_agreement": 0.5, "kappa": 1 / 3}
    assert _cohen(left, left)["kappa"] == 1
    assert _fleiss((left, left, left))["kappa"] == 1
    opposite = dict(zip("abcd", "yyxx", strict=True))
    assert _cohen(left, opposite)["kappa"] == _fleiss((left, opposite))["kappa"] == -1
    constant = {"a": "x", "b": "x"}
    assert _cohen(constant, constant)["raw_agreement"] == 1
    assert _cohen(constant, constant)["kappa"] is None
    assert _fleiss((constant, constant))["kappa"] is None
    assert _cohen(left, {"z": "x"})["runs"] == 0
    assert _fleiss((left, {"z": "x"}))["raw_agreement"] is None


def _dst_projection() -> None:
    base = {"trial": "a", "stop_reason": "model_finished", "first_failure": {"ref": "head#2", "what": "a"},
            "pass_copied": False, "sft_cut": {"clean": True, "cut_step_id": 3, "reason": "a"}}
    other = {**base, "first_failure": {"ref": "head#2", "what": "b"},
             "sft_cut": {"clean": True, "cut_step_id": 3, "reason": "b"}}
    assert _record(base) == _record(other)
    _, labels = _record({"trial": "b", "first_failure": None, "pass_copied": None})
    assert labels == {"first_failure": "null", "pass_copied": "null"}
    assert _record({**base, "first_failure": {"ref": "head#3"}}) != _record(base)
    assert _record({**base, "sft_cut": {"clean": True, "cut_step_id": 4}}) != _record(base)


def _dst_inputs(root: Path) -> tuple[Path, Path, Path]:
    paths = (root / "left.json", root / "right.jsonl", root / "third")
    paths[2].mkdir(exist_ok=True)
    rng = random.Random(337)
    for index, values in enumerate(("xxyy", "xxxy", "xyyy")):
        rows = [{"trial": run, "blame": label} for run, label in zip("abcd", values, strict=True)]
        rng.shuffle(rows)
        if index == 0:
            paths[0].write_text(canon(rows), encoding="utf-8")
        elif index == 1:
            paths[1].write_text("\n".join(map(canon, rows)) + "\n", encoding="utf-8")
        else:
            for row in rows:
                (paths[2] / f"{row['trial']}.json").write_text(canon(row), encoding="utf-8")
    return paths


def _dst_cli(paths: tuple[Path, Path, Path], root: Path) -> None:
    inputs = tuple(map(str, paths))
    argv = (*inputs, "--json")
    code, output, errors = _capture(argv)
    assert code == 0 and not errors
    report = json.loads(output)
    assert output == canon(report) + "\n" and not report["ok"]
    assert report["fields"]["blame"]["fleiss"]["kappa"] == 1 / 3
    assert [row["trial"] for row in report["most_disputed_runs"]] == ["b", "c"]
    assert _capture((*reversed(inputs), "--json")) == (code, output, errors)
    assert _capture((*argv, "--strict"))[0] == 1
    assert _capture((*argv, "--strict", "--floor", "0.2"))[0] == 0
    assert _capture((*argv, "--strict", "--floor", "0.2001"))[0] == 1
    assert _capture((*argv, "--field", "loop_kind", "--strict"))[0] == 1
    single = json.loads(_capture((*argv, "--top", "1"))[1])
    assert single["disputed_run_count"] == 2 and len(single["most_disputed_runs"]) == 1
    target = root / "report" / "agreement.json"
    assert _capture((*argv, "--out", str(target))) == (0, "", "")
    assert target.read_text(encoding="utf-8") == output
    code, text, errors = _capture(inputs)
    assert code == 0 and not errors and "Fleiss" in text and "Cohen" in text and "2/3" in text
    code, text, errors = _capture(("--help",))
    assert code == 0 and "--min-kappa" in text and not errors


def _dst_faults(paths: tuple[Path, Path, Path], root: Path) -> None:
    inputs = tuple(map(str, paths))
    faulty = root / "fault.jsonl"
    payloads = ("{", '{"trial":"a","blame":"x","blame":"y"}',
                '{"trial":"a","blame":"x"}\n{"trial":"a","blame":"y"}',
                '{"trial":"a","pass_copied":1}', '{"trial":"a","first_failure":{}}',
                '{"trial":"a","sft_cut":{"clean":true,"cut_step_id":true}}', "")
    for payload in payloads:
        faulty.write_text(payload, encoding="utf-8")
        code, output, errors = _capture((inputs[0], str(faulty), "--json"))
        assert code == 2 and not output and "error:" in errors
    for argv in ((inputs[0],), (inputs[0], inputs[0]), (*inputs, "--floor", "nan"),
                 (*inputs, "--floor", "1.1"), (*inputs, "--top", "-1"),
                 (*inputs, "--out", inputs[0]), (inputs[0], str(root / "missing.json"))):
        code, output, errors = _capture(argv)
        assert code == 2 and not output and "error:" in errors
    faulty.write_text(canon({"trial": "a", "blame": "x"}) + "\n", encoding="utf-8")
    report = build_report(load_raters((*paths, faulty)))
    metric = report["fields"]["blame"]
    assert metric["fleiss"]["runs"] == 1 and metric["missing_labels"] == 3
    assert metric["fleiss"]["kappa"] is None and not report["ok"]
    faulty.write_text(canon({"trial": "z", "blame": "x"}) + "\n", encoding="utf-8")
    report = build_report(load_raters((paths[0], faulty)))
    assert report["fields"]["blame"]["fleiss"]["runs"] == 0 and not report["ok"]
    assert _capture((inputs[0], str(faulty), "--strict"))[0] == 1


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_metrics()
    _dst_projection()
    paths = _dst_inputs(root)
    _dst_cli(paths, root)
    _dst_faults(paths, root)


if __name__ == "__main__":
    raise SystemExit(main())
