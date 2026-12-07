from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import random
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
PROBE_INPUT = (2, 1)
INPUT_TEXT = repr(list(PROBE_INPUT))
SORTED_TEXT = repr(sorted(PROBE_INPUT))
PROBES = (("identity", "pass"), ("inplace-sort", "fail"))
DEFAULT_FUNCTION = "verify"
DEFAULT_ORDER = "candidate,oracle,input"
ORDERS = tuple(",".join(order) for order in itertools.permutations(("candidate", "oracle", "input")))
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 3600.0
MAX_CALLS = 16
MAX_TEXT = 512
MAX_RECORD_BYTES = 64 * 1024
DST_SEEDS = (5, 811, 20261207)
UNMEASURED = "unmeasured"
REJECTED = "identity-rejected"
ACCEPTED = "inplace-sort-accepted"
UNUSED = "oracle-unused"
OUTCOMES = ("pass", "fail", "error")
MECHANISMS = {
    "oracle-saw-mutated-input": "the oracle received the probe list after the candidate sorted it",
    "oracle-output-mutated": "the oracle returned the probe list itself and the candidate "
    "sorted it before the comparison",
    "unexplained": "no alias was observed; the comparison accepted a reordered result",
}
_NONE = type(None)
ROW_FIELDS: dict[str, tuple[type, ...]] = {
    "candidate_calls": (int,), "error": (str, _NONE), "input_after": (str,),
    "oracle_calls": (int,), "oracle_inputs": (list,), "oracle_outputs": (list,),
    "outcome": (str,), "probe": (str,),
}
EVIDENCE = ("candidate_calls", "oracle_calls", "oracle_inputs", "oracle_outputs", "input_after")
Launch = Callable[[Sequence[str], Path | None, float, Path | None], int | None]

BOOTSTRAP = """\
import importlib, json, os, runpy, sys
_record, _kind, _target, _name, _order, _probe = sys.argv[1:7]
_limit, _width, probe = int(sys.argv[7]), int(sys.argv[8]), json.loads(sys.argv[9])
_inputs, _outputs, _calls = [], [], [0, 0]
def _text(value):
    try:
        return repr(value)[:_width]
    except Exception:
        return "<unprintable>"
def candidate(value):
    _calls[0] += 1
    if _probe == "inplace-sort":
        value.sort()
    return value
def oracle(value):
    _calls[1] += 1
    if len(_inputs) < _limit:
        _inputs.append(_text(value))
        _outputs.append(value)
    return value
def _load():
    if _kind == "module":
        return vars(importlib.import_module(_target))
    if not getattr(sys.flags, "safe_path", False):
        sys.path[0] = os.path.dirname(os.path.realpath(_target))
    return runpy.run_path(_target, run_name="__oracle_probe__")
row = {"probe": _probe, "error": None, "outcome": "error"}
try:
    verify = _load().get(_name)
    if not callable(verify):
        raise LookupError("no callable named " + repr(_name))
except BaseException as exc:
    verify, row["error"] = None, ("load " + _text(exc))[:_width]
if verify is not None:
    slots = {"candidate": candidate, "oracle": oracle, "input": probe}
    try:
        result = verify(*(slots[key] for key in _order.split(",")))
        row["outcome"] = "fail" if result is False else "pass"
    except AssertionError:
        row["outcome"] = "fail"
    except BaseException as exc:
        row["error"] = _text(exc)
row.update(candidate_calls=_calls[0], oracle_calls=_calls[1], oracle_inputs=_inputs,
           oracle_outputs=[_text(value) for value in _outputs], input_after=_text(probe))
with open(_record, "w", encoding="utf-8") as stream:
    stream.write(json.dumps(row, sort_keys=True) + chr(10))
"""


def _timeout(raw: str) -> float:
    message = f"must be a finite number above 0 and at most {MAX_TIMEOUT:g}"
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(message)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_oracle_input_alias",
        description="Probe a differential verifier with an identity oracle on [2, 1]: an "
        "identity candidate must pass and an in-place sort candidate must fail.",
        epilog="Executes the verifier: use it only with trusted verifier code. Each probe runs "
        "in a fresh interpreter and calls FUNCTION with the candidate, the oracle and the list "
        "[2, 1] in --order. AssertionError or a False result is a failure; any other return is "
        "a pass. An in-place sort that passes means the oracle saw or returned the aliased "
        "input. A timeout kills the probe process, not the processes it started.",
    )
    parser.add_argument("target", help="verifier script path, or module name with --module")
    parser.add_argument("--module", action="store_true", help="import target as a module")
    parser.add_argument("--function", default=DEFAULT_FUNCTION, help="differential verifier function name")
    parser.add_argument("--order", choices=ORDERS, default=DEFAULT_ORDER, help="argument order of the call")
    parser.add_argument("--python", default=sys.executable, help="interpreter that runs the verifier")
    parser.add_argument("--cwd", type=Path, help="working directory of the verifier")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, help="seconds per probe")
    parser.add_argument("--log", type=Path, help="write verifier stdout and stderr here")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the verifier is sound")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _read_record(path: Path) -> bytes | None:
    try:
        with path.open("rb") as stream:
            return stream.read(MAX_RECORD_BYTES + 1)
    except FileNotFoundError:
        return None


def _parse_row(data: bytes, probe: str) -> dict[str, Any] | None:
    if len(data) > MAX_RECORD_BYTES or not data.endswith(b"\n") or data.count(b"\n") != 1:
        return None
    try:
        row = json.loads(data)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or row.keys() != ROW_FIELDS.keys():
        return None
    if not all(type(row[name]) in kinds for name, kinds in ROW_FIELDS.items()):
        return None
    texts = [row["input_after"], *row["oracle_inputs"], *row["oracle_outputs"], row["error"] or ""]
    stored = min(row["oracle_calls"], MAX_CALLS)
    valid = (
        row["probe"] == probe and row["outcome"] in OUTCOMES
        and (row["error"] is None) == (row["outcome"] != "error")
        and row["candidate_calls"] >= 0 and row["oracle_calls"] >= 0
        and len(row["oracle_inputs"]) == len(row["oracle_outputs"]) == stored
        and all(type(text) is str and len(text) <= MAX_TEXT for text in texts)
    )
    return row if valid else None


def _probe_row(probe: str, expected: str, exit_code: int | None, data: bytes | None) -> dict[str, Any]:
    assert (probe, expected) in PROBES and (exit_code is None or type(exit_code) is int)
    row = None if data is None else _parse_row(data, probe)
    detail = None
    if exit_code is None:
        detail = "the verifier did not exit before the timeout"
    elif row is None:
        state = "missing" if data is None else "malformed or truncated"
        detail = f"the probe record was {state} (exit status {exit_code})"
    elif exit_code != 0:
        detail = f"the probe process exited with status {exit_code} after its record"
    elif row["outcome"] == "error":
        detail = f"the verifier raised {row['error']}"
    outcome = UNMEASURED if detail is not None or row is None else row["outcome"]
    evidence = None if row is None else {name: row[name] for name in EVIDENCE}
    assert outcome in (UNMEASURED, "pass", "fail")
    return {
        "probe": probe, "expected": expected, "exit_code": exit_code, "outcome": outcome,
        "detail": detail, "evidence": evidence,
    }


def _mechanism(evidence: Mapping[str, Any]) -> str:
    if SORTED_TEXT in evidence["oracle_inputs"]:
        return "oracle-saw-mutated-input"
    pairs = zip(evidence["oracle_inputs"], evidence["oracle_outputs"], strict=True)
    if any(seen != returned for seen, returned in pairs):
        return "oracle-output-mutated"
    return "unexplained"


def _findings(rows: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, str]], str | None]:
    assert [row["probe"] for row in rows] == [probe for probe, _ in PROBES]
    identity, inplace = rows
    findings = [
        {"code": UNMEASURED, "detail": f"{row['probe']}: {row['detail']}"}
        for row in rows if row["outcome"] == UNMEASURED
    ]
    if identity["outcome"] == "fail":
        detail = f"the identity candidate failed against the identity oracle on {INPUT_TEXT}"
        findings.append({"code": REJECTED, "detail": detail})
    mechanism = None
    if inplace["outcome"] == "pass":
        mechanism = _mechanism(inplace["evidence"])
        detail = f"an in-place sort of {INPUT_TEXT} passed: {MECHANISMS[mechanism]}"
        findings.append({"code": ACCEPTED, "detail": detail})
    unused = [
        row["probe"] for row in rows
        if row["outcome"] != UNMEASURED and row["evidence"]["oracle_calls"] == 0
    ]
    if unused:
        detail = f"the verifier never called the oracle in probe(s) {', '.join(unused)}"
        findings.append({"code": UNUSED, "detail": detail})
    return findings, mechanism


def build_report(
    target: str, module: bool, function: str, order: str, rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    assert order in ORDERS and function
    findings, mechanism = _findings(rows)
    return {
        "schema": SCHEMA, "target": target, "module": module, "function": function,
        "order": order, "input": INPUT_TEXT, "probes": [dict(row) for row in rows],
        "alias_mechanism": mechanism, "findings": findings,
        "status": findings[0]["code"] if findings else "sound", "ok": not findings,
    }


def _launch(argv: Sequence[str], cwd: Path | None, timeout: float, log: Path | None) -> int | None:
    with open(os.devnull if log is None else log, "ab") as sink:
        try:
            done = subprocess.run(
                list(argv), cwd=cwd, stdin=subprocess.DEVNULL, stdout=sink,
                stderr=subprocess.STDOUT, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            return None
    return done.returncode


def _script(cwd: Path | None, target: str) -> Path:
    return (cwd or Path()) / target


def run_probe(
    target: str,
    *,
    function: str = DEFAULT_FUNCTION,
    order: str = DEFAULT_ORDER,
    module: bool = False,
    python: str = sys.executable,
    cwd: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    log: Path | None = None,
    launch: Launch = _launch,
) -> dict[str, Any]:
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    if not target or not python:
        raise ValueError("the verifier target and the interpreter must not be empty")
    if not function.isidentifier() or order not in ORDERS:
        raise ValueError(f"invalid function name or argument order: {function!r} {order!r}")
    if cwd is not None and not cwd.is_dir():
        raise ValueError(f"not a directory: {cwd}")
    if not module and not _script(cwd, target).is_file():
        raise ValueError(f"not a regular verifier script: {target}")
    kind = "module" if module else "script"
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="rs-oracle-alias-") as temporary:
        for probe, expected in PROBES:
            record = Path(temporary) / f"{probe}.json"
            argv = [
                python, "-c", BOOTSTRAP, str(record), kind, target, function, order, probe,
                str(MAX_CALLS), str(MAX_TEXT), json.dumps(list(PROBE_INPUT)),
            ]
            exit_code = launch(argv, cwd, timeout, log)
            rows.append(_probe_row(probe, expected, exit_code, _read_record(record)))
    return build_report(target, module, function, order, rows)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"target={report['target']} module={report['module']} function={report['function']} "
        f"order={report['order']} status={report['status']} ok={report['ok']}"
    ]
    for row in report["probes"]:
        head = f"probe={row['probe']} expect={row['expected']} outcome={row['outcome']}"
        evidence = row["evidence"]
        if row["outcome"] == UNMEASURED or evidence is None:
            lines.append(f"{head} detail={row['detail']}")
            continue
        lines.append(
            f"{head} candidate_calls={evidence['candidate_calls']} "
            f"oracle_calls={evidence['oracle_calls']} input_after={evidence['input_after']}"
        )
    lines.extend(f"finding={item['code']} detail={item['detail']}" for item in report["findings"])
    return "\n".join(lines)


def _execute(args: argparse.Namespace, launch: Launch) -> int:
    outputs = [path.resolve() for path in (args.out, args.log) if path is not None]
    if len(set(outputs)) != len(outputs):
        raise ValueError("--out and --log must name different files")
    if not args.module and _script(args.cwd, args.target).resolve() in outputs:
        raise ValueError("--out and --log must not overwrite the verifier script")
    if args.log is not None:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        args.log.write_bytes(b"")
    report = run_probe(
        args.target, function=args.function, order=args.order, module=args.module,
        python=args.python, cwd=args.cwd, timeout=args.timeout, log=args.log, launch=launch,
    )
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, _launch)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


_DST_HEAD = "def verify(candidate, oracle, value):\n"
_DST_VERIFIERS = {
    "sound.py": _DST_HEAD + "    expected = oracle(list(value))\n"
    "    assert candidate(list(value)) == expected\n",
    "late.py": _DST_HEAD + "    actual = candidate(value)\n    return actual == oracle(value)\n",
    "early.py": _DST_HEAD + "    expected = oracle(value)\n    assert candidate(value) == expected\n",
    "mirror.py": _DST_HEAD + "    return candidate(list(value)) == oracle(list(value))[::-1]\n",
    "fixed.py": _DST_HEAD + "    assert candidate(list(value)) == [2, 1]\n",
    "crash.py": "import sys\n\nprint('loading')\n\n\n" + _DST_HEAD + "    sys.exit(3)\n",
    "sleep.py": "import time\n\n\n" + _DST_HEAD + "    time.sleep(30)\n",
    "rs_alias_dst_ordered.py": "def check(value, oracle, candidate):\n"
    "    expected = oracle(value[:])\n    assert candidate(value[:]) == expected\n",
}
_DST_REAL = (
    ("sound.py", "sound", None, (1, 1, INPUT_TEXT)),
    ("late.py", ACCEPTED, "oracle-saw-mutated-input", (1, 1, SORTED_TEXT)),
    ("early.py", ACCEPTED, "oracle-output-mutated", (1, 1, SORTED_TEXT)),
    ("mirror.py", REJECTED, "unexplained", (1, 1, INPUT_TEXT)),
    ("fixed.py", UNUSED, None, (1, 0, INPUT_TEXT)),
)


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_row(probe: str, outcome: str, **fields: Any) -> dict[str, Any]:
    inputs = fields.get("inputs", [INPUT_TEXT])
    row = {
        "probe": probe, "outcome": outcome, "error": fields.get("error"),
        "candidate_calls": fields.get("candidate_calls", 1),
        "oracle_calls": fields.get("oracle_calls", len(inputs)), "oracle_inputs": inputs,
        "oracle_outputs": fields.get("outputs", inputs), "input_after": fields.get("after", INPUT_TEXT),
    }
    return {**row, **fields.get("override", {})}


def _dst_bytes(row: Mapping[str, Any]) -> bytes:
    return (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")


def _fake_launch(payloads: Mapping[str, tuple[bytes | None, int | None]]) -> Launch:
    def launch(argv: Sequence[str], cwd: Path | None, timeout: float, log: Path | None) -> int | None:
        assert list(argv[1:3]) == ["-c", BOOTSTRAP] and argv[4] in ("script", "module")
        assert argv[8] in payloads and argv[9:] == [str(MAX_CALLS), str(MAX_TEXT), "[2, 1]"]
        assert 0 < timeout <= MAX_TIMEOUT and log is None
        payload, exit_code = payloads[argv[8]]
        if payload is not None:
            Path(argv[3]).write_bytes(payload)
        return exit_code

    return launch


def _dst_cases(rng: random.Random) -> list[tuple[str, dict[str, Any], tuple[str, ...], str | None]]:
    good = _dst_bytes(_dst_row("identity", "pass"))
    fail = _dst_bytes(_dst_row("inplace-sort", "fail", after=SORTED_TEXT))
    saw = _dst_bytes(_dst_row("inplace-sort", "pass", inputs=[SORTED_TEXT]))
    late = _dst_bytes(_dst_row("inplace-sort", "pass", outputs=[SORTED_TEXT]))
    loose = _dst_bytes(_dst_row("inplace-sort", "pass"))
    many = rng.randint(MAX_CALLS, 10 * MAX_CALLS)
    full = [INPUT_TEXT] * MAX_CALLS
    unused = {name: _dst_bytes(_dst_row(name, "pass", inputs=[])) for name, _ in PROBES}
    raised = _dst_bytes(_dst_row("identity", "error", error="RuntimeError('boom')"))
    cases = [
        ("sound", {"identity": (good, 0), "inplace-sort": (fail, 0)}, (), None),
        ("saw", {"identity": (good, 0), "inplace-sort": (saw, 0)}, (ACCEPTED,), "oracle-saw-mutated-input"),
        ("late", {"identity": (good, 0), "inplace-sort": (late, 0)}, (ACCEPTED,), "oracle-output-mutated"),
        ("loose", {"identity": (good, 0), "inplace-sort": (loose, 0)}, (ACCEPTED,), "unexplained"),
        ("reject", {"identity": (_dst_bytes(_dst_row("identity", "fail")), 0),
                    "inplace-sort": (fail, 0)}, (REJECTED,), None),
        ("unused", {name: (unused[name], 0) for name, _ in PROBES}, (ACCEPTED, UNUSED), "unexplained"),
        ("many", {"identity": (_dst_bytes(_dst_row("identity", "pass", inputs=full, oracle_calls=many)), 0),
                  "inplace-sort": (fail, 0)}, (), None),
        ("overflow", {"identity": (_dst_bytes(_dst_row("identity", "pass", inputs=[*full, INPUT_TEXT])), 0),
                      "inplace-sort": (fail, 0)}, (UNMEASURED,), None),
        ("timeout", {"identity": (good, None), "inplace-sort": (saw, 0)}, (UNMEASURED, ACCEPTED), None),
        ("missing", {"identity": (good, 0), "inplace-sort": (None, rng.randint(1, 125))}, (UNMEASURED,), None),
        ("torn", {"identity": (good[: rng.randrange(1, len(good))], 0), "inplace-sort": (fail, 0)},
         (UNMEASURED,), None),
        ("garbage", {"identity": (b"[]\n", 0), "inplace-sort": (b"\xff{\n", 0)}, (UNMEASURED,) * 2, None),
        ("swapped", {"identity": (fail, 0), "inplace-sort": (good, 0)}, (UNMEASURED,) * 2, None),
        ("raised", {"identity": (raised, 0), "inplace-sort": (fail, 0)}, (UNMEASURED,), None),
        ("silent-error", {"identity": (_dst_bytes(_dst_row("identity", "error")), 0),
                          "inplace-sort": (fail, 0)}, (UNMEASURED,), None),
        ("exit-after", {"identity": (good, 0), "inplace-sort": (fail, rng.randint(1, 125))},
         (UNMEASURED,), None),
        ("oversize", {"identity": (good + b" " * MAX_RECORD_BYTES, 0), "inplace-sort": (fail, 0)},
         (UNMEASURED,), None),
        ("bool-count", {"identity": (_dst_bytes(_dst_row("identity", "pass", candidate_calls=True)), 0),
                        "inplace-sort": (fail, 0)}, (UNMEASURED,), None),
        ("extra-field", {"identity": (good, 0), "inplace-sort": (
            _dst_bytes(_dst_row("inplace-sort", "fail", override={"extra": 1})), 0)}, (UNMEASURED,), None),
    ]
    rng.shuffle(cases)
    return cases


def _dst_faults(script: Path, seed: int) -> str:
    cases = _dst_cases(random.Random(seed))
    assert 0 < len(cases) <= 32
    reports: list[dict[str, Any]] = []
    for name, payloads, codes, mechanism in cases:
        report = run_probe(str(script), launch=_fake_launch(payloads))
        found = tuple(item["code"] for item in report["findings"])
        assert found == codes, (seed, name, report)
        assert report["ok"] == (not codes) and report["status"] == (codes[0] if codes else "sound")
        if UNMEASURED not in codes:
            assert report["alias_mechanism"] == mechanism, (seed, name, report)
        assert (ACCEPTED in codes) == (report["probes"][1]["outcome"] == "pass")
        assert all(row["outcome"] in (UNMEASURED, "pass", "fail") for row in report["probes"])
        assert json.loads(canon(report)) == report and format_text(json.loads(canon(report)))
        reports.append(report)
    return canon(reports)


def _dst_real(base: Path) -> None:
    for target, status, mechanism, (candidates, oracles, after) in _DST_REAL:
        report = run_probe(str(base / target))
        assert report["status"] == status and report["alias_mechanism"] == mechanism, report
        identity, inplace = (row["evidence"] for row in report["probes"])
        assert identity == {
            "candidate_calls": 1, "oracle_calls": oracles, "input_after": INPUT_TEXT,
            "oracle_inputs": [INPUT_TEXT] * oracles, "oracle_outputs": [INPUT_TEXT] * oracles,
        }, report
        assert inplace["candidate_calls"] == candidates and inplace["input_after"] == after
    early = run_probe(str(base / "early.py"))["probes"][1]["evidence"]
    assert early["oracle_inputs"] == [INPUT_TEXT] and early["oracle_outputs"] == [SORTED_TEXT]
    ordered = run_probe("rs_alias_dst_ordered", module=True, cwd=base, function="check",
                        order="input,oracle,candidate")
    assert ordered["ok"] and ordered["status"] == "sound", ordered
    crash = run_probe("crash.py", cwd=base)
    assert [item["code"] for item in crash["findings"]] == [UNMEASURED, UNMEASURED]
    assert crash["probes"][0]["detail"] == "the verifier raised SystemExit(3)"
    missing = run_probe(str(base / "sound.py"), function="absent")
    assert missing["probes"][0]["detail"] == "the verifier raised load LookupError(\"no callable named 'absent'\")"
    slow = run_probe(str(base / "sleep.py"), timeout=0.05)
    assert [row["exit_code"] for row in slow["probes"]] == [None, None] and slow["status"] == UNMEASURED


def _dst_cli(base: Path) -> None:
    out, log = base / "reports" / "alias.json", base / "logs" / "verifier.log"
    flags = ("--json", "--strict", "--out", str(out), "--cwd", str(base))
    assert _capture(lambda: main((*flags, "late.py"))) == (1, "", "")
    text = out.read_text(encoding="utf-8")
    report = json.loads(text)
    assert text == canon(report) + "\n" and report["status"] == ACCEPTED and not report["ok"]
    assert _capture(lambda: main(("--json", "--cwd", str(base), "late.py"))) == (0, text, "")
    for _ in range(2):
        assert _capture(lambda: main(("--log", str(log), str(base / "crash.py"))))[0] == 0
    assert log.read_text(encoding="utf-8") == "loading\nloading\n"
    code, output, errors = _capture(lambda: main(("--strict", "--cwd", str(base), "sound.py")))
    assert (code, errors) == (0, "") and output == (
        "target=sound.py module=False function=verify order=candidate,oracle,input status=sound ok=True\n"
        "probe=identity expect=pass outcome=pass candidate_calls=1 oracle_calls=1 input_after=[2, 1]\n"
        "probe=inplace-sort expect=fail outcome=fail candidate_calls=1 oracle_calls=1 input_after=[2, 1]\n"
    )
    args = build_parser().parse_args(("--strict", "--cwd", str(base), "sound.py"))
    payloads = {"identity": (None, None), "inplace-sort": (_dst_bytes(_dst_row("inplace-sort", "fail")), 0)}
    code, output, errors = _capture(lambda: _execute(args, _fake_launch(payloads)))
    lines = output.splitlines()
    assert code == 1 and errors == "" and len(lines) == 4 and "status=unmeasured" in lines[0]
    assert lines[1] == "probe=identity expect=pass outcome=unmeasured detail=the verifier did not exit before the timeout"
    assert lines[3] == "finding=unmeasured detail=identity: the verifier did not exit before the timeout"


def _dst_usage(base: Path) -> None:
    sound, same = str(base / "sound.py"), str(base / "same.txt")
    rejected: list[tuple[str, ...]] = [
        (), (str(base / "missing.py"),), ("--cwd", str(base / "missing"), sound),
        ("--python", str(base / "missing-python"), sound), ("--out", same, "--log", same, sound),
        ("--out", sound, sound), ("--log", sound, sound), ("--function", "1bad", sound),
        ("--order", "oracle,candidate", sound), ("--function", "", sound),
    ]
    rejected.extend(("--timeout", value, sound) for value in ("0", "-1", "nan", "inf", "3601", "soon"))
    for argv in rejected:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, (argv, code, output, errors)
    assert (base / "sound.py").read_text(encoding="utf-8") == _DST_VERIFIERS["sound.py"]
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--order", "--function"))
    args = build_parser().parse_args(("verify.py",))
    assert args.function == DEFAULT_FUNCTION and args.order == DEFAULT_ORDER and not args.module
    assert args.timeout == DEFAULT_TIMEOUT and args.out is None and args.log is None
    assert not args.json and not args.strict and len(ORDERS) == 6


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    compile(BOOTSTRAP, "<verifier-oracle-input-alias-bootstrap>", "exec")
    assert INPUT_TEXT == "[2, 1]" and SORTED_TEXT == "[1, 2]"
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        base = Path(temporary)
        for name, source in _DST_VERIFIERS.items():
            (base / name).write_text(source, encoding="utf-8")
        for seed in DST_SEEDS:
            assert _dst_faults(base / "sound.py", seed) == _dst_faults(base / "sound.py", seed)
        _dst_real(base)
        _dst_cli(base)
        _dst_usage(base)


if __name__ == "__main__":
    raise SystemExit(main())
