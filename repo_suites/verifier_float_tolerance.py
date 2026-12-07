from __future__ import annotations

import argparse
import io
import json
import math
import random
import shlex
import struct
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
RULES = ("isclose", "approx", "allclose")
DEFAULT_RULE = "isclose"
DEFAULT_ABS_TOL = 1e-12
DEFAULT_REL_TOL = 1e-9
DEFAULT_MARGIN_ULPS = 1
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_EXPECTED = (
    0.0, math.ulp(0.0), sys.float_info.min, 1e-9, 1.0, -1.0,
    float(1 << 53), 1e300, -1e300, sys.float_info.max,
)
MAX_EXPECTED = 64
MAX_MARGIN_ULPS = 1 << 16
MAX_TIMEOUT_SECONDS = 600.0
MAX_UNMEASURED = 8
MAX_COMMAND_PARTS = 64
ACTUAL_FIELD = "{actual}"
EXPECTED_FIELD = "{expected}"
VERDICTS = ("accept", "reject", "unmeasured")
SKIPPED = f"skipped after {MAX_UNMEASURED} unmeasured probes"
DST_SEEDS = (20261207, 0x5EED)
_SIGN_BIT = 1 << 63
_INFINITY_ORDINAL = 0x7FF0_0000_0000_0000

Verdict = tuple[str, str]
Verifier = Callable[[float, float], Verdict]
Model = Callable[[float, float, float, float], bool]
Plan = list[tuple[str, str, float, bool]]


@dataclass(frozen=True)
class Tolerance:
    rule: str
    abs_tol: float
    rel_tol: float

    def __post_init__(self) -> None:
        if self.rule not in RULES:
            raise ValueError(f"unknown rule: {self.rule}")
        if not (math.isfinite(self.abs_tol) and self.abs_tol >= 0):
            raise ValueError("absolute tolerance must be finite and nonnegative")
        if not 0 <= self.rel_tol < 1:
            raise ValueError("relative tolerance must be at least 0 and below 1")

    def within(self, expected: float, actual: float) -> bool:
        assert math.isfinite(expected) and math.isfinite(actual)
        center, value = Fraction(expected), Fraction(actual)
        absolute, relative = Fraction(self.abs_tol), Fraction(self.rel_tol)
        gap = abs(value - center)
        if self.rule == "allclose":
            return gap <= absolute + relative * abs(center)
        scale = max(abs(center), abs(value)) if self.rule == "isclose" else abs(center)
        return gap <= max(absolute, relative * scale)

    def dominant(self, expected: float) -> str:
        relative = Fraction(self.rel_tol) * abs(Fraction(expected))
        absolute = Fraction(self.abs_tol)
        if relative == 0 == absolute:
            return "none"
        return "relative" if relative > absolute else "absolute"


def _ordinal(value: float) -> int:
    assert not math.isnan(value)
    bits = struct.unpack("<Q", struct.pack("<d", value))[0]
    return -(bits ^ _SIGN_BIT) if bits & _SIGN_BIT else bits


def _from_ordinal(ordinal: int) -> float:
    assert abs(ordinal) <= _INFINITY_ORDINAL
    bits = -ordinal | _SIGN_BIT if ordinal < 0 else ordinal
    return struct.unpack("<d", struct.pack("<Q", bits))[0]


def _boundary(tolerance: Tolerance, expected: float, direction: int) -> tuple[int, int]:
    assert direction in (-1, 1) and math.isfinite(expected)
    inside, outside = _ordinal(expected), direction * _INFINITY_ORDINAL
    for _ in range(65):
        if abs(outside - inside) == 1:
            break
        middle = (inside + outside) // 2
        if tolerance.within(expected, _from_ordinal(middle)):
            inside = middle
        else:
            outside = middle
    assert abs(outside - inside) == 1 and (outside - inside) * direction == 1
    return inside, outside


def _plan(tolerance: Tolerance, expected: float, margin_ulps: int) -> tuple[bool, Plan]:
    assert 0 <= margin_ulps <= MAX_MARGIN_ULPS
    center = _ordinal(expected)
    rows: Plan = [("exact", "none", expected, True)]
    if expected == 0:
        rows.append(("signed-zero", "none", -0.0, True))
    exact_only = True
    for side, direction in (("below", -1), ("above", 1)):
        inside, outside = _boundary(tolerance, expected, direction)
        exact_only = exact_only and inside == center
        near = inside - direction * margin_ulps
        if (near - center) * direction > 0:
            rows.append(("inside", side, _from_ordinal(near), True))
        far = outside + direction * margin_ulps
        if abs(far) < _INFINITY_ORDINAL:
            rows.append(("outside", side, _from_ordinal(far), False))
        rows.append(("infinity", side, direction * math.inf, False))
    rows.append(("nan", "none", math.nan, False))
    assert 4 <= len(rows) <= 9
    return exact_only, rows


def _float32(value: float) -> float:
    try:
        return struct.unpack("<f", struct.pack("<f", value))[0]
    except OverflowError:
        return math.copysign(math.inf, value)


def _digits(abs_tol: float) -> int:
    return min(15, max(0, math.ceil(-math.log10(abs_tol)))) if abs_tol > 0 else 15


MODELS: Mapping[str, Model] = {
    "isclose": lambda ref, val, abs_tol, rel_tol: math.isclose(
        val, ref, rel_tol=rel_tol, abs_tol=abs_tol),
    "approx": lambda ref, val, abs_tol, rel_tol: abs(val - ref) <= max(rel_tol * abs(ref), abs_tol),
    "allclose": lambda ref, val, abs_tol, rel_tol: abs(val - ref) <= abs_tol + rel_tol * abs(ref),
    "float32": lambda ref, val, abs_tol, rel_tol: math.isclose(
        _float32(val), _float32(ref), rel_tol=rel_tol, abs_tol=abs_tol),
    "rounded": lambda ref, val, abs_tol, rel_tol: (
        round(val, _digits(abs_tol)) == round(ref, _digits(abs_tol))),
    "nan-blind": lambda ref, val, abs_tol, rel_tol: (
        not abs(val - ref) > max(rel_tol * abs(ref), abs_tol)),
}


def model_verifier(name: str, tolerance: Tolerance) -> Verifier:
    if name not in MODELS:
        raise ValueError(f"unknown model: {name}")
    model = MODELS[name]

    def verify(expected: float, actual: float) -> Verdict:
        accepted = model(expected, actual, tolerance.abs_tol, tolerance.rel_tol)
        return ("accept" if accepted else "reject"), ""

    return verify


def command_verifier(template: Sequence[str], timeout: float) -> Verifier:
    if isinstance(template, str) or not 0 < len(template) <= MAX_COMMAND_PARTS:
        raise ValueError(f"expected a command of 1 to {MAX_COMMAND_PARTS} words")
    if not any(ACTUAL_FIELD in part for part in template):
        raise ValueError(f"the verifier command must contain {ACTUAL_FIELD}")
    if not 0 < timeout <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"timeout must be above 0 and at most {MAX_TIMEOUT_SECONDS:g} seconds")

    def verify(expected: float, actual: float) -> Verdict:
        argv = [
            part.replace(EXPECTED_FIELD, repr(expected)).replace(ACTUAL_FIELD, repr(actual))
            for part in template
        ]
        try:
            proc = subprocess.run(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            return "unmeasured", f"timeout after {timeout:g} s"
        except OSError as exc:
            return "unmeasured", f"cannot start: {exc.strerror or type(exc).__name__}"
        if proc.returncode in (0, 1):
            return ("reject" if proc.returncode else "accept"), ""
        return "unmeasured", f"exit {proc.returncode}"

    return verify


def _expected_values(expected: Sequence[float]) -> list[float]:
    if isinstance(expected, str) or not 0 < len(expected) <= MAX_EXPECTED:
        raise ValueError(f"expected 1 to {MAX_EXPECTED} reference values")
    if not all(type(value) is float and math.isfinite(value) for value in expected):
        raise ValueError("every reference value must be a finite float")
    return [_from_ordinal(ordinal) for ordinal in dict.fromkeys(map(_ordinal, expected))]


def _probe_row(
    kind: str, side: str, actual: float, want_accept: bool, verdict: str, detail: str
) -> dict[str, Any]:
    assert verdict in VERDICTS
    if verdict == "unmeasured":
        status = "unmeasured"
    elif (verdict == "accept") == want_accept:
        status = "ok"
    else:
        status = f"false-{verdict}"
    return {
        "kind": kind, "side": side, "actual": repr(actual), "actual_hex": float(actual).hex(),
        "want": "accept" if want_accept else "reject", "got": verdict, "status": status,
        "detail": detail,
    }


def _summary(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    counts = {"probes": 0, "false_accept": 0, "false_reject": 0, "unmeasured": 0}
    findings: list[str] = []
    for case in cases:
        for probe in case["probes"]:
            counts["probes"] += 1
            if probe["status"] == "ok":
                continue
            counts[probe["status"].replace("-", "_")] += 1
            detail = f" ({probe['detail']})" if probe["detail"] else ""
            findings.append(
                f"expected={case['expected']} {probe['kind']} {probe['side']} "
                f"actual={probe['actual']}: {probe['status']}{detail}"
            )
    assert counts["probes"] >= len(findings)
    return {"counts": counts, "findings": findings, "ok": counts["probes"] > 0 and not findings}


def build_report(
    verifier: Verifier, target: str, tolerance: Tolerance,
    expected: Sequence[float] = DEFAULT_EXPECTED, margin_ulps: int = DEFAULT_MARGIN_ULPS,
) -> dict[str, Any]:
    if type(margin_ulps) is not int or not 0 <= margin_ulps <= MAX_MARGIN_ULPS:
        raise ValueError(f"margin must be an integer from 0 to {MAX_MARGIN_ULPS} ulps")
    assert target
    cases: list[dict[str, Any]] = []
    unmeasured = 0
    for value in _expected_values(expected):
        exact_only, plan = _plan(tolerance, value, margin_ulps)
        probes = []
        for kind, side, actual, want_accept in plan:
            verdict, detail = "unmeasured", SKIPPED
            if unmeasured < MAX_UNMEASURED:
                verdict, detail = verifier(value, actual)
            unmeasured += verdict == "unmeasured"
            probes.append(_probe_row(kind, side, actual, want_accept, verdict, detail))
        cases.append({
            "expected": repr(value), "expected_hex": float(value).hex(),
            "dominant": tolerance.dominant(value), "exact_only": exact_only, "probes": probes,
        })
    return {
        "schema": SCHEMA, "target": target, "rule": tolerance.rule,
        "abs_tol": tolerance.abs_tol, "rel_tol": tolerance.rel_tol,
        "margin_ulps": margin_ulps, "cases": cases, **_summary(cases),
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} target={report['target']} rule={report['rule']} "
        f"abs_tol={report['abs_tol']!r} rel_tol={report['rel_tol']!r} "
        f"margin_ulps={report['margin_ulps']}"
    ]
    marks = {"ok": "PASS", "unmeasured": "UNMEASURED"}
    for case in report["cases"]:
        lines.append(f"expected={case['expected']} dominant={case['dominant']} "
                     f"exact_only={case['exact_only']}")
        for probe in case["probes"]:
            detail = f" ({probe['detail']})" if probe["detail"] else ""
            lines.append(
                f"  {marks.get(probe['status'], 'FAIL')} {probe['kind']} {probe['side']} "
                f"actual={probe['actual']} want={probe['want']} got={probe['got']}{detail}"
            )
    counts = report["counts"]
    lines.append(
        f"ok={report['ok']} probes={counts['probes']} false_accept={counts['false_accept']} "
        f"false_reject={counts['false_reject']} unmeasured={counts['unmeasured']}"
    )
    return "\n".join(lines)


def _command(raw: str) -> tuple[str, ...]:
    try:
        return tuple(shlex.split(raw))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"cannot split the command: {exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_float_tolerance",
        description="Probe a numeric verifier with the representable values just inside and "
        "just outside its declared absolute and relative tolerances.",
    )
    parser.add_argument(
        "--expected", action="append", type=float, metavar="VALUE",
        help="reference value to probe around; repeat it, and write --expected=-1.5 for a "
        "negative value (default: zero, subnormal, unit and large magnitudes)",
    )
    parser.add_argument("--abs-tol", type=float, default=DEFAULT_ABS_TOL,
                        help="declared absolute tolerance, taken as its binary64 value")
    parser.add_argument("--rel-tol", type=float, default=DEFAULT_REL_TOL,
                        help="declared relative tolerance, taken as its binary64 value")
    parser.add_argument(
        "--rule", choices=RULES, default=DEFAULT_RULE,
        help="declared combination: isclose is max(abs, rel*max(|actual|, |expected|)), "
        "approx is max(abs, rel*|expected|), allclose is abs + rel*|expected|",
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--model", choices=tuple(MODELS),
                        help="probe a built-in verifier idiom (default: the declared rule)")
    target.add_argument(
        "--verifier-cmd", type=_command, metavar="COMMAND",
        help=f"probe this command, run without a shell once for each probe; {ACTUAL_FIELD} and "
        f"{EXPECTED_FIELD} are replaced, exit 0 accepts, exit 1 rejects, other exits are unmeasured",
    )
    parser.add_argument(
        "--margin-ulps", type=int, default=DEFAULT_MARGIN_ULPS,
        help="representable values to leave between each probe and the exact boundary for the "
        "rounding of a float verifier; 0 probes the 2 values adjacent to the boundary",
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS,
                        help="seconds for each run of the verifier command")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 for a false accept, a false reject or an unmeasured probe")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _report_for(args: argparse.Namespace) -> dict[str, Any]:
    tolerance = Tolerance(args.rule, args.abs_tol, args.rel_tol)
    if args.verifier_cmd is not None:
        verifier, target = command_verifier(args.verifier_cmd, args.timeout), "command"
    else:
        name = args.model or args.rule
        verifier, target = model_verifier(name, tolerance), f"model:{name}"
    expected = DEFAULT_EXPECTED if args.expected is None else args.expected
    return build_report(verifier, target, tolerance, expected, args.margin_ulps)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = _report_for(args)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(rendered)
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _statuses(report: Mapping[str, Any], expected: float | None = None) -> list[tuple[str, str]]:
    return [
        (probe["kind"], probe["status"])
        for case in report["cases"] if expected is None or case["expected"] == repr(expected)
        for probe in case["probes"]
    ]


def _dst_boundary(tolerance: Tolerance, expected: float, direction: int) -> None:
    inside, outside = _boundary(tolerance, expected, direction)
    center = _ordinal(expected)
    assert (inside - center) * direction >= 0
    for step in range(4):
        near = inside - direction * step
        if (near - center) * direction >= 0:
            assert tolerance.within(expected, _from_ordinal(near))
        far = outside + direction * step
        if abs(far) < _INFINITY_ORDINAL:
            assert not tolerance.within(expected, _from_ordinal(far))
    if tolerance.rule == "isclose":
        return
    relative = Fraction(tolerance.rel_tol) * abs(Fraction(expected))
    absolute = Fraction(tolerance.abs_tol)
    bound = absolute + relative if tolerance.rule == "allclose" else max(absolute, relative)
    edge = (Fraction(expected) + direction * bound) * direction
    assert Fraction(_from_ordinal(inside)) * direction <= edge
    assert abs(outside) == _INFINITY_ORDINAL or Fraction(_from_ordinal(outside)) * direction > edge


def _dst_seeded(seed: int) -> None:
    rng = random.Random(seed)
    limit = _INFINITY_ORDINAL - 1
    for _ in range(12):
        expected = _from_ordinal(rng.randint(-limit, limit))
        abs_tol = rng.choice((0.0, math.ulp(0.0), 1e-12, 1e-6, 1.0, 1e300))
        rel_tol = rng.choice((0.0, 1e-15, 1e-9, 1e-3, 0.5))
        for rule in RULES:
            tolerance = Tolerance(rule, abs_tol, rel_tol)
            for direction in (-1, 1):
                _dst_boundary(tolerance, expected, direction)
        tolerance = Tolerance("approx", abs_tol, rel_tol)
        report = build_report(model_verifier("approx", tolerance), "model:approx", tolerance,
                              (expected,), margin_ulps=rng.choice((0, 1, 3)))
        assert report["counts"]["false_reject"] == report["counts"]["unmeasured"] == 0
        assert canon(report) == canon(json.loads(canon(report)))


def _dst_models() -> None:
    for abs_tol, rel_tol in ((DEFAULT_ABS_TOL, DEFAULT_REL_TOL), (1e-6, 0.0), (0.0, 1e-9)):
        for rule in RULES:
            tolerance = Tolerance(rule, abs_tol, rel_tol)
            report = build_report(model_verifier(rule, tolerance), f"model:{rule}", tolerance)
            assert report["ok"] and not report["findings"], report["findings"]
            assert len(report["cases"]) == len(DEFAULT_EXPECTED)
            assert report == build_report(model_verifier(rule, tolerance), f"model:{rule}", tolerance)
    tolerance = Tolerance("approx", 1e-6, 0.0)
    report = build_report(model_verifier("float32", tolerance), "model:float32", tolerance)
    large = next(case for case in report["cases"] if case["expected"] == "1e+300")
    assert large["exact_only"] and large["dominant"] == "absolute"
    assert [probe["kind"] for probe in large["probes"]] == [
        "exact", "outside", "infinity", "outside", "infinity", "nan"]
    assert _statuses(report, 1e300).count(("outside", "false-accept")) == 2
    assert ("infinity", "false-accept") in _statuses(report, 1e300)
    tolerance = Tolerance(DEFAULT_RULE, DEFAULT_ABS_TOL, DEFAULT_REL_TOL)
    report = build_report(model_verifier("rounded", tolerance), "model:rounded", tolerance)
    assert _statuses(report, 0.0).count(("inside", "false-reject")) == 2
    assert _statuses(report, 1e300).count(("inside", "false-reject")) == 2
    assert report["counts"]["false_reject"] > 0 and not report["ok"]
    report = build_report(model_verifier("nan-blind", tolerance), "model:nan-blind", tolerance)
    failed = [row for row in _statuses(report) if row[1] != "ok"]
    assert failed == [("nan", "false-accept")] * len(DEFAULT_EXPECTED)
    assert report["counts"]["false_accept"] == len(report["findings"]) == len(DEFAULT_EXPECTED)
    tolerance = Tolerance("approx", DEFAULT_ABS_TOL, DEFAULT_REL_TOL)
    report = build_report(model_verifier("allclose", tolerance), "model:allclose", tolerance, (1e-3,))
    assert _statuses(report).count(("outside", "false-accept")) == 2
    tolerance = Tolerance("isclose", 0.0, DEFAULT_REL_TOL)
    report = build_report(model_verifier("isclose", tolerance), "model:isclose", tolerance, (-0.0,), 0)
    case = report["cases"][0]
    assert report["ok"] and case["expected"] == "0.0" and case["exact_only"]
    assert case["dominant"] == "none"
    assert [probe["actual"] for probe in case["probes"]] == [
        "0.0", "-0.0", "-5e-324", "-inf", "5e-324", "inf", "nan"]


def _dst_rounding() -> None:
    tolerance = Tolerance(DEFAULT_RULE, DEFAULT_ABS_TOL, DEFAULT_REL_TOL)
    verifier = model_verifier("isclose", tolerance)
    tiny = math.ulp(0.0)
    report = build_report(verifier, "model:isclose", tolerance, (tiny,), margin_ulps=0)
    assert report["findings"] == [
        f"expected={tiny!r} outside below actual={-DEFAULT_ABS_TOL!r}: false-accept"]
    assert not tolerance.within(tiny, -DEFAULT_ABS_TOL)
    assert build_report(verifier, "model:isclose", tolerance, (tiny,), margin_ulps=1)["ok"]
    bad_values: tuple[Any, ...] = (
        (), (math.nan,), (math.inf,), (1,), "1.0", (0.0,) * (MAX_EXPECTED + 1))
    for bad in bad_values:
        try:
            build_report(verifier, "model:isclose", tolerance, bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted reference values {bad!r}")
    for rule, abs_tol, rel_tol in (("exact", 0.0, 0.0), ("approx", -1.0, 0.0), ("approx", math.inf, 0.0),
                                   ("approx", 0.0, 1.0), ("approx", 0.0, math.nan)):
        try:
            Tolerance(rule, abs_tol, rel_tol)
        except ValueError:
            continue
        raise AssertionError(f"accepted tolerance {(rule, abs_tol, rel_tol)!r}")


def _dst_command_faults(seed: int) -> None:
    tolerance = Tolerance("approx", DEFAULT_ABS_TOL, DEFAULT_REL_TOL)
    verifier = command_verifier(("verify", ACTUAL_FIELD, f"--want={EXPECTED_FIELD}"), 2.0)
    planned = sum(len(_plan(tolerance, value, 1)[1]) for value in DEFAULT_EXPECTED)
    faults = set(random.Random(seed).sample(range(planned), 3))
    calls: list[list[str]] = []

    def scripted(argv: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        assert options["timeout"] == 2.0 and argv[0] == "verify" and len(argv) == 3
        calls.append(argv)
        index = len(calls) - 1
        if index in faults:
            if index == min(faults):
                raise subprocess.TimeoutExpired(argv, options["timeout"])
            if index == max(faults):
                raise FileNotFoundError(2, "No such file or directory")
            return subprocess.CompletedProcess(argv, 3)
        actual, expected = float(argv[1]), float(argv[2].removeprefix("--want="))
        accepted = MODELS["approx"](expected, actual, DEFAULT_ABS_TOL, DEFAULT_REL_TOL)
        return subprocess.CompletedProcess(argv, int(not accepted))

    with patch.object(subprocess, "run", side_effect=scripted):
        report = build_report(verifier, "command", tolerance)
    assert len(calls) == planned == report["counts"]["probes"]
    assert report["counts"] == {
        "probes": planned, "false_accept": 0, "false_reject": 0, "unmeasured": 3}
    assert not report["ok"] and len(report["findings"]) == 3
    details = sorted(finding.rsplit("(", 1)[1] for finding in report["findings"])
    assert details == ["cannot start: No such file or directory)", "exit 3)", "timeout after 2 s)"]
    calls.clear()
    faults = set(range(planned))
    with patch.object(subprocess, "run", side_effect=scripted):
        report = build_report(verifier, "command", tolerance)
    assert len(calls) == MAX_UNMEASURED and report["counts"]["unmeasured"] == planned
    assert sum(SKIPPED in finding for finding in report["findings"]) == planned - MAX_UNMEASURED
    assert "UNMEASURED" in format_text(report) and "FAIL" not in format_text(report)


def _dst_command_real(root: Path) -> None:
    code = ("import math, sys; "
            "sys.exit(not math.isclose(float(sys.argv[1]), float(sys.argv[2]), abs_tol=1e-12))")
    command = shlex.join((sys.executable, "-I", "-S", "-c", code, ACTUAL_FIELD, EXPECTED_FIELD))
    argv = ("--verifier-cmd", command, "--expected", "0", "--json", "--strict")
    target = root / "nested" / "command.json"
    code_seen, output, errors = _capture((*argv, "--out", str(target)))
    report = json.loads(output)
    assert code_seen == 0 and errors == "" and report["ok"] and report["target"] == "command"
    assert report["counts"]["probes"] == 9 and output == canon(report) + "\n"
    assert target.read_text(encoding="utf-8") == output
    code_seen, output, errors = _capture((*argv, "--abs-tol", "1e-9"))
    assert code_seen == 1 and errors == ""
    assert [row for row in _statuses(json.loads(output)) if row[1] != "ok"] == [
        ("inside", "false-reject")] * 2
    missing = shlex.join((str(root / "missing-verifier"), ACTUAL_FIELD))
    code_seen, output, errors = _capture(("--verifier-cmd", missing, "--expected", "1", "--strict"))
    assert code_seen == 1 and errors == "" and "UNMEASURED exact none" in output
    assert "ok=False" in output and "unmeasured=8" in output


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--abs-tol", "--rel-tol",
                                           "--margin-ulps", "--verifier-cmd", "--model"))
    for bad in (
        ("--rel-tol", "1"), ("--rel-tol=-1e-9",), ("--abs-tol=-1",), ("--abs-tol", "nan"),
        ("--expected", "inf"), ("--expected", "x"), ("--margin-ulps=-1",), ("--margin-ulps", "1.5"),
        ("--timeout", "0", "--verifier-cmd", "verify {actual}"), ("--verifier-cmd", "verify"),
        ("--verifier-cmd", "verify '{actual}"), ("--verifier-cmd", ""), ("--rule", "exact"),
        ("--model", "isclose", "--verifier-cmd", "verify {actual}"), ("--out",),
        ("--out", str(root)),
    ):
        code, output, errors = _capture(bad)
        assert code == 2 and output == "" and "error:" in errors, bad
    target = root / "report.json"
    argv = ("--json", "--expected=-1e300", "--expected", "0", "--expected=-0.0")
    code, output, errors = _capture((*argv, "--strict", "--out", str(target)))
    report = json.loads(output)
    assert code == 0 and errors == "" and report["ok"] and report["target"] == "model:isclose"
    assert [case["expected"] for case in report["cases"]] == ["-1e+300", "0.0"]
    assert output == canon(report) + "\n" == target.read_text(encoding="utf-8")
    assert _capture(argv) == (0, output, "")
    faulty = ("--model", "float32", "--rule", "approx", "--abs-tol", "1e-6", "--rel-tol", "0")
    code, output, errors = _capture((*faulty, "--strict"))
    assert code == 1 and errors == "" and "FAIL outside above" in output
    assert "target=model:float32 rule=approx abs_tol=1e-06 rel_tol=0.0 margin_ulps=1" in output
    assert "ok=False" in output and "PASS exact none" in output
    assert _capture(faulty) == (0, output, "")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for value in (*DEFAULT_EXPECTED, -0.0, math.inf, -math.inf, -math.ulp(0.0)):
        assert _from_ordinal(_ordinal(value)) == value
    assert _ordinal(-0.0) == _ordinal(0.0) == 0 and _ordinal(math.inf) == _INFINITY_ORDINAL
    assert _from_ordinal(1) == math.ulp(0.0) and _from_ordinal(-1) == -math.ulp(0.0)
    assert _from_ordinal(_ordinal(1.0) + 1) == math.nextafter(1.0, math.inf)
    for seed in DST_SEEDS:
        _dst_seeded(seed)
        _dst_command_faults(seed)
    _dst_models()
    _dst_rounding()
    _dst_command_real(root)
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
