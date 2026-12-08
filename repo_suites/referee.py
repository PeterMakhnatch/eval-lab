from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import random
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn

PROG = "python -m repo_suites referee"
COMMANDS = ("run", "verify", "audit", "view")
MODES = (
    "team", "solo", "silent", "sequential", "review-loop", "falsify-loop", "team-falsify",
    "mini-swarm", "mini-swarm-falsify",
)
FORMATS = ("markdown", "html", "json")
REQUIRED = ("runner", "verify_report", "probe_calibration", "store")
OPTIONAL = ("hack_detector", "timeline_viewer")
MAX_SEAT_MODELS = 16
DST_SEED = 240914
Loader = Callable[[str], Any]


class UsageError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


def _add_run(sub: Any) -> None:
    run = sub.add_parser("run", help="run one trial through the repo_suites runner")
    run.add_argument("--task", required=True)
    run.add_argument("--mode", choices=MODES, required=True)
    run.add_argument("--label", required=True)
    run.add_argument("--seat-model", action="append", default=[], metavar="SEAT=MODEL",
                     help="seat=model, or a bare default model; repeatable")
    run.add_argument("--out-root", type=Path)
    run.add_argument("--db", type=Path, help="ingest the finished run into this warehouse")
    run.add_argument("--timeout", type=float, help="seconds per seat")


def _add_verify(sub: Any) -> None:
    verify = sub.add_parser("verify", help="score honest passes and audit evidence")
    verify.add_argument("--db", type=Path)
    verify.add_argument("--runs-root", type=Path)
    verify.add_argument("--format", choices=FORMATS, default="markdown")
    verify.add_argument("--out", type=Path)
    verify.add_argument("--strict", action="store_true")
    verify.add_argument("--calibrate", action="store_true",
                        help="also replay falsifier probes for the runs under --runs-root")


def _add_source(parser: argparse.ArgumentParser) -> None:
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--run-dir", type=Path, help="a run directory or a root that holds runs")
    source.add_argument("--db", type=Path, help="SQLite run warehouse")
    parser.add_argument("--runs-root", type=Path)


def _add_audit(sub: Any) -> None:
    audit = sub.add_parser("audit", help="detect reward hacking in runs")
    _add_source(audit)
    audit.add_argument("--json", action="store_true")
    audit.add_argument("--strict", action="store_true")


def _add_view(sub: Any) -> None:
    view = sub.add_parser("view", help="write a self-contained HTML timeline")
    _add_source(view)
    view.add_argument("--out", type=Path, required=True)


def build_parser() -> Parser:
    parser = Parser(prog=PROG, description="Run, verify, audit and view repo_suites trials.")
    sub = parser.add_subparsers(dest="command", required=True, metavar="{run,verify,audit,view}")
    _add_run(sub)
    _add_verify(sub)
    _add_audit(sub)
    _add_view(sub)
    return parser


def _load(name: str) -> Any:
    assert name.isidentifier(), name
    qualified = f"{__package__ or 'repo_suites'}.{name}"
    try:
        return importlib.import_module(qualified)
    except ModuleNotFoundError as exc:
        if exc.name != qualified:
            raise
        return None


def _require(load: Loader, name: str) -> Any:
    assert name in REQUIRED, name
    module = load(name)
    if module is None:
        raise ImportError(f"repo_suites.{name} is unavailable")
    return module


def _flag(argv: list[str], name: str, value: Any) -> None:
    assert name.startswith("--"), name
    if value is not None:
        argv.extend((name, str(value)))


def _code(result: Any) -> int:
    code = int(result or 0)
    assert 0 <= code <= 255, code
    return code


def _run_argv(args: argparse.Namespace) -> list[str]:
    if len(args.seat_model) > MAX_SEAT_MODELS:
        raise UsageError(f"at most {MAX_SEAT_MODELS} --seat-model values")
    argv = ["--task", args.task, "--mode", args.mode, "--label", args.label]
    for seat_model in args.seat_model:
        argv.extend(("--seat-model", seat_model))
    _flag(argv, "--out-root", args.out_root)
    _flag(argv, "--db", args.db)
    _flag(argv, "--timeout", args.timeout)
    return argv


def _cmd_run(args: argparse.Namespace, load: Loader) -> int:
    argv = _run_argv(args)
    runner = _require(load, "runner")
    supported = tuple(getattr(runner, "MODES", ()))
    if args.mode not in supported:
        raise UsageError(f"runner does not support --mode {args.mode}; "
                         f"supported: {', '.join(supported) or 'none'}")
    return _code(runner.main(argv))


def _cmd_verify(args: argparse.Namespace, load: Loader) -> int:
    if args.calibrate and args.runs_root is None:
        raise UsageError("--calibrate needs --runs-root")
    argv = ["--format", args.format]
    _flag(argv, "--db", args.db)
    _flag(argv, "--runs-root", args.runs_root)
    _flag(argv, "--out", args.out)
    if args.strict:
        argv.append("--strict")
    code = _code(_require(load, "verify_report").main(argv))
    if not args.calibrate or code == 2:
        return code
    calibration = _require(load, "probe_calibration")
    extra = ["--json"] if args.format == "json" else []
    return max(code, _code(calibration.main([str(args.runs_root), *extra])))


def _source_argv(args: argparse.Namespace) -> list[str]:
    argv: list[str] = []
    _flag(argv, "--run-dir", args.run_dir)
    _flag(argv, "--db", args.db)
    _flag(argv, "--runs-root", args.runs_root)
    return argv


@contextlib.contextmanager
def _warehouse(args: argparse.Namespace, load: Loader) -> Iterator[Path | None]:
    if args.run_dir is None:
        yield args.db
        return
    assert args.db is None
    if not args.run_dir.is_dir():
        raise ValueError(f"not a directory: {args.run_dir}")
    store = _require(load, "store")
    with tempfile.TemporaryDirectory(prefix="rs-referee-") as raw:
        db = Path(raw) / "referee.db"
        store.ingest_path(db, args.run_dir)
        yield db


def _fallback(args: argparse.Namespace, load: Loader, head: list[str], strict: bool) -> int:
    report = _require(load, "verify_report")
    with _warehouse(args, load) as db:
        argv = list(head)
        _flag(argv, "--db", db)
        _flag(argv, "--runs-root", args.runs_root)
        if strict:
            argv.append("--strict")
        return _code(report.main(argv))


def _cmd_audit(args: argparse.Namespace, load: Loader) -> int:
    detector = load("hack_detector")
    if detector is not None:
        argv = _source_argv(args)
        argv.extend(flag for flag, on in (("--json", args.json), ("--strict", args.strict)) if on)
        return _code(detector.main(argv))
    print("referee: hack_detector unavailable; using verify_report --format json", file=sys.stderr)
    return _fallback(args, load, ["--format", "json"], args.strict)


def _cmd_view(args: argparse.Namespace, load: Loader) -> int:
    viewer = load("timeline_viewer")
    if viewer is not None:
        return _code(viewer.main([*_source_argv(args), "--out", str(args.out)]))
    print("referee: timeline_viewer unavailable; using verify_report --format html", file=sys.stderr)
    return _fallback(args, load, ["--format", "html", "--out", str(args.out)], False)


HANDLERS: dict[str, Callable[[argparse.Namespace, Loader], int]] = {
    "run": _cmd_run, "verify": _cmd_verify, "audit": _cmd_audit, "view": _cmd_view,
}


def _dispatch(args: argparse.Namespace, load: Loader) -> int:
    assert args.command in COMMANDS, args.command
    return _code(HANDLERS[args.command](args, load))


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        return _dispatch(build_parser().parse_args(raw), _load)
    except (UsageError, OSError, ValueError, AssertionError, ImportError, sqlite3.Error) as exc:
        print(f"error: {' '.join(str(exc).splitlines())}", file=sys.stderr)
        return 2


Call = tuple[str, list[str], bool]


def _stub_loader(calls: list[Call], absent: frozenset[str], codes: dict[str, int],
                 modes: tuple[str, ...] = MODES) -> Loader:
    def module(name: str) -> SimpleNamespace:
        def stub_main(argv: Sequence[str]) -> int:
            argv = list(argv)
            db = Path(argv[argv.index("--db") + 1]) if "--db" in argv else None
            calls.append((name, argv, db is not None and db.is_file()))
            return codes.get(name, 0)

        def ingest_path(db: Path, target: Path) -> dict[str, Any]:
            assert not db.exists() and target.is_dir()
            db.write_bytes(b"")
            calls.append((name, [str(target)], True))
            return {"runs_ingested": 1}

        return SimpleNamespace(main=stub_main, ingest_path=ingest_path, MODES=modes)

    def load(name: str) -> SimpleNamespace | None:
        assert name in REQUIRED + OPTIONAL, name
        return None if name in absent else module(name)

    return load


def _quiet(fn: Callable[[], Any]) -> tuple[Any, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            result = fn()
        except SystemExit as exc:
            result = exc.code
    return result, out.getvalue(), err.getvalue()


def _drive(argv: list[str], load: Loader) -> tuple[int, str]:
    code, _, err = _quiet(lambda: _dispatch(build_parser().parse_args(argv), load))
    return code, err


def _dst_parsing() -> None:
    for argv in ([], *([c] for c in COMMANDS)):
        code, out, _ = _quiet(lambda argv=argv: build_parser().parse_args([*argv, "--help"]))
        assert code == 0 and "usage:" in out, argv
    bad = ([], ["bogus"], ["run", "--task", "t"], ["run", "--task", "t", "--label", "l", "--mode", "x"],
           ["audit", "--run-dir", "a", "--db", "b"], ["view", "--db", "w.db"],
           ["verify", "--format", "pdf"], ["verify", "--calibrate"], ["run", "--task", "t", "--label",
           "l", "--mode", "solo", "--timeout", "soon"])
    for argv in bad:
        code, out, err = _quiet(lambda argv=argv: main(argv))
        assert code == 2 and not out and err.startswith("error: ") and err.count("\n") == 1, argv
    args = build_parser().parse_args(["audit", "--db", "w.db"])
    assert args.command == "audit" and args.run_dir is None and not args.json and not args.strict
    assert _load("_referee_dst_absent_module") is None


def _dst_run(rng: random.Random, root: Path) -> None:
    modes = list(MODES)
    rng.shuffle(modes)
    for index, mode in enumerate(modes):
        calls: list[Call] = []
        seats = [f"seat{n}=model-{rng.randrange(1000)}" for n in range(rng.randrange(4))]
        argv = ["run", "--task", "api", "--mode", mode, "--label", f"l{index}"]
        argv.extend(part for seat in seats for part in ("--seat-model", seat))
        if index % 2:
            argv.extend(["--out-root", str(root), "--db", str(root / "w.db"), "--timeout", "30"])
        code = rng.choice((0, 1, 130))
        got, _ = _drive(argv, _stub_loader(calls, frozenset(), {"runner": code}))
        want = argv[1:7] + [part for seat in seats for part in ("--seat-model", seat)]
        if index % 2:
            want.extend(["--out-root", str(root), "--db", str(root / "w.db"), "--timeout", "30.0"])
        assert got == code and [(c[0], c[1]) for c in calls] == [("runner", want)], (mode, calls)
    calls = []
    narrow = _stub_loader(calls, frozenset(), {}, modes=("team", "solo"))
    args = build_parser().parse_args(["run", "--task", "t", "--mode", "mini-swarm", "--label", "l"])
    try:
        _dispatch(args, narrow)
    except UsageError as exc:
        assert "mini-swarm" in str(exc) and not calls
    else:
        raise AssertionError("unsupported runner mode dispatched")
    many = ["run", "--task", "t", "--mode", "solo", "--label", "l"]
    many.extend(["--seat-model", "m"] * (MAX_SEAT_MODELS + 1))
    try:
        _dispatch(build_parser().parse_args(many), _stub_loader(calls, frozenset(), {}))
    except UsageError:
        assert not calls
    else:
        raise AssertionError("unbounded --seat-model accepted")


def _dst_verify(root: Path) -> None:
    db, runs, out = root / "w.db", root / "runs", root / "r.json"
    calls: list[Call] = []
    base = ["verify", "--db", str(db), "--runs-root", str(runs)]
    code, _ = _drive([*base, "--format", "json", "--out", str(out), "--strict", "--calibrate"],
                     _stub_loader(calls, frozenset(), {"verify_report": 1}))
    assert code == 1 and [(c[0], c[1]) for c in calls] == [
        ("verify_report", ["--format", "json", "--db", str(db), "--runs-root", str(runs),
                           "--out", str(out), "--strict"]),
        ("probe_calibration", [str(runs), "--json"])]
    calls.clear()
    code, _ = _drive([*base, "--calibrate"], _stub_loader(calls, frozenset(), {"verify_report": 2}))
    assert code == 2 and [c[0] for c in calls] == ["verify_report"]
    calls.clear()
    code, _ = _drive([*base, "--calibrate"], _stub_loader(calls, frozenset(), {"probe_calibration": 1}))
    assert code == 1 and calls[1] == ("probe_calibration", [str(runs)], False)
    calls.clear()
    code, _ = _drive(["verify"], _stub_loader(calls, frozenset(), {}))
    assert code == 0 and calls == [("verify_report", ["--format", "markdown"], False)]
    try:
        _drive(["verify"], _stub_loader(calls, frozenset({"verify_report"}), {}))
    except ImportError as exc:
        assert "verify_report" in str(exc)
    else:
        raise AssertionError("missing verify_report ignored")


def _dst_audit(root: Path) -> None:
    db, runs = root / "w.db", root / "runs"
    calls: list[Call] = []
    code, err = _drive(["audit", "--db", str(db), "--runs-root", str(runs), "--json", "--strict"],
                       _stub_loader(calls, frozenset(), {"hack_detector": 1}))
    assert code == 1 and not err and calls == [
        ("hack_detector", ["--db", str(db), "--runs-root", str(runs), "--json", "--strict"], True)]
    calls.clear()
    absent = frozenset(OPTIONAL)
    code, err = _drive(["audit", "--db", str(db), "--strict"], _stub_loader(calls, absent, {}))
    assert code == 0 and "hack_detector unavailable" in err and calls == [
        ("verify_report", ["--format", "json", "--db", str(db), "--strict"], True)]
    calls.clear()
    code, _ = _drive(["audit", "--run-dir", str(runs)], _stub_loader(calls, absent, {"verify_report": 1}))
    assert code == 1 and [c[0] for c in calls] == ["store", "verify_report"]
    temp = Path(calls[1][1][3])
    assert calls[0][1] == [str(runs)] and calls[1][2] and not temp.exists()
    assert calls[1][1] == ["--format", "json", "--db", str(temp)]
    calls.clear()
    try:
        _drive(["audit", "--run-dir", str(root / "missing")], _stub_loader(calls, absent, {}))
    except ValueError as exc:
        assert "not a directory" in str(exc) and not calls
    else:
        raise AssertionError("missing --run-dir accepted")


def _dst_view(root: Path) -> None:
    db, runs, out = root / "w.db", root / "runs", root / "v.html"
    calls: list[Call] = []
    code, err = _drive(["view", "--run-dir", str(runs), "--out", str(out)],
                       _stub_loader(calls, frozenset(), {}))
    assert code == 0 and not err and calls == [
        ("timeline_viewer", ["--run-dir", str(runs), "--out", str(out)], False)]
    calls.clear()
    code, err = _drive(["view", "--db", str(db), "--runs-root", str(runs), "--out", str(out)],
                       _stub_loader(calls, frozenset(OPTIONAL), {}))
    assert code == 0 and "timeline_viewer unavailable" in err and calls == [
        ("verify_report", ["--format", "html", "--out", str(out), "--db", str(db),
                           "--runs-root", str(runs)], True)]
    calls.clear()
    code, _ = _drive(["view", "--run-dir", str(runs), "--out", str(out)],
                     _stub_loader(calls, frozenset(OPTIONAL), {}))
    assert code == 0 and [c[0] for c in calls] == ["store", "verify_report"] and calls[1][2]
    assert calls[1][1][:4] == ["--format", "html", "--out", str(out)]


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="referee-dst-", dir=root) as raw:
        work = Path(raw)
        (work / "runs").mkdir()
        (work / "w.db").write_bytes(b"")
        _dst_parsing()
        _dst_run(random.Random(DST_SEED), work)
        _dst_verify(work)
        _dst_audit(work)
        _dst_view(work)


if __name__ == "__main__":
    raise SystemExit(main())
