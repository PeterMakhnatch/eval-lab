from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any

from campaign import __version__, fill, report, spend_cli
from campaign import matrix as matrix_api
from campaign import scorecard as scorecard_api
from campaign.plan import Plan, PlanError, load
from campaign.runner import EventLog, Expand, Runner, Stop, drive, expand_first_run, read_funds
from campaign.system import RealSystem

DESCRIPTION = """\
Run a paid multi-arm Harbor campaign from 1 plan file.

check   validate the plan and print every command in order, with the plan sha256
run     start the arms of each lane in order, with the money, stop and plan guards
status  per arm: planned, started, with a reward, unmeasured by kind, cost, ledger
fill    the 1 rerun round of unmeasured trials into <arm>.r1-m<missing>
merge   link every trial with a reward, first runs and reruns, under DEST/<arm>
spend   recorded model spend from ROOTS.toml by lane, day and model, with key reconciliation
"""


def _raise_interrupt(signum: int, frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def _ignore_signals() -> None:
    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(number, signal.SIG_IGN)


def _silence_stdout() -> None:
    with contextlib.suppress(OSError, ValueError):
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)


def _lanes(plan: Plan, name: str | None) -> list:
    return [plan.lane(name)] if name else list(plan.lanes)


def _drive(plan: Plan, lane: str | None, expand: Expand) -> int:
    system = RealSystem()
    events = EventLog(sys.stdout, plan.state_root / "campaign.log", system.utc)
    events.write(f"{system.utc()} PLAN {plan.path} sha256 {plan.sha256} runner pid {os.getpid()}")
    runner = Runner(plan, system, os.getpid(), events, _lanes(plan, lane), expand)
    previous = {number: signal.signal(number, _raise_interrupt) for number in (signal.SIGTERM, signal.SIGHUP)}
    try:
        return drive(runner)
    except KeyboardInterrupt:
        _ignore_signals()
        runner.interrupt("interrupted", "the runner got a TERM, HUP or INT signal")
        return 130
    except BaseException as error:
        _ignore_signals()
        runner.interrupt("crash", f"the runner failed: {error!r}")
        raise
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        if events.stream_failed:
            _silence_stdout()


def cmd_check(args: argparse.Namespace) -> int:
    plan = load(args.plan)
    funds = read_funds(RealSystem(), plan, os.getpid())
    lines, problems = report.check(plan, datetime.now(UTC), funds)
    print("\n".join(lines))
    for problem in problems:
        print(f"problem: {problem}")
    return 1 if problems else 0


def _refused(plan: Plan, now: datetime) -> bool:
    problems = [problem for problem in (report.wrapper_problem(plan.argv),
                                        report.backend_problem(plan.harbor_run_args, now)) if problem]
    for problem in problems:
        print(f"campaign: refused: {problem}", file=sys.stderr)
    return bool(problems)


def cmd_run(args: argparse.Namespace) -> int:
    plan = load(args.plan)
    if _refused(plan, datetime.now(UTC)):
        return 2
    return _drive(plan, args.lane, expand_first_run)


def cmd_fill(args: argparse.Namespace) -> int:
    plan = load(args.plan)
    if not args.dry_run:
        if _refused(plan, datetime.now(UTC)):
            return 2
        return _drive(plan, args.lane, fill.expand_rerun)
    try:
        lines = fill.dry_run(plan, RealSystem(), os.getpid(), _lanes(plan, args.lane))
    except Stop as stop:
        print(f"campaign: {stop.reason}: {stop.detail}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    result = report.status(load(args.plan))
    if args.json:
        print(json.dumps(result, indent=1))
    else:
        sys.stdout.write(report.status_text(result))
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    for arm, count in report.merge(load(args.plan), args.dest).items():
        print(f"{arm} {count}")
    return 0


def cmd_scorecard(args: argparse.Namespace) -> int:
    result = scorecard_api.run_scorecard(root=args.root, arm_specs=args.arm, html_path=args.html)
    if args.json:
        sys.stdout.write(scorecard_api.canonical_json(result, max_nodes=scorecard_api.MAX_REPORT_JSON_NODES) + "\n")
        return 0
    print(result["verdict"]["text"])
    for arm in result["arms"]:
        validity = arm["validity"]
        reward = arm["mean_valid_reward"]
        reward_text = "n/a" if reward is None else f"{reward:.6f}"
        tokens = arm["tokens"]["mean_total"]
        token_text = "n/a" if tokens is None else f"{tokens:.1f}"
        print(f"{arm['arm']} ({arm['role'] or 'unclassified'}): valid {validity['valid']}/{validity['total']}, mean reward {reward_text}, mean total tokens {token_text}")
    return 0


def cmd_economics(args: argparse.Namespace) -> int:
    from campaign.economics_cli import run

    return run(args)


def _matrix_path(value: Path, cwd: Path) -> Path:
    if value.is_absolute() or str(value).startswith("~/"):
        return value
    return cwd / value


def _matrix_config(args: argparse.Namespace) -> matrix_api.MatrixConfig:
    invoked = Path.cwd()
    cwd = _matrix_path(args.cwd, invoked) if args.cwd is not None else invoked
    out = _matrix_path(args.out, invoked)
    task_dir = args.task_dir
    if task_dir is None:
        task_dir = cwd / "muster" / "tasks" / args.family / "build"
    return matrix_api.MatrixConfig(
        family=args.family,
        task_dir=_matrix_path(task_dir, invoked),
        model=args.model,
        provider=args.provider,
        k_seats=args.seats,
        max_turns_per_seat=args.max_turns,
        budget_usd=args.budget_usd,
        guard=args.guard,
        naming=args.naming,
        seed=args.seed,
        attempts=args.attempts,
        concurrency=args.concurrency,
        env=args.env,
        key_env=args.key_env,
        harbor=_matrix_path(args.harbor, invoked),
        cwd=cwd,
        output_root=_matrix_path(args.output_root, invoked) if args.output_root is not None else out / "output",
        state_root=_matrix_path(args.state_root, invoked) if args.state_root is not None else out / "state",
        ledger=_matrix_path(args.ledger, invoked) if args.ledger is not None else out / "spend-ledger.jsonl",
        roster=_matrix_path(args.roster, invoked) if args.roster is not None else None,
    )


def cmd_matrix(args: argparse.Namespace) -> int:
    out = _matrix_path(args.out, Path.cwd())
    config = _matrix_config(args)
    if not args.dry_run:
        document = matrix_api.write_matrix_plan(config, out)
        payload = {"matrix": document}
        if args.json:
            print(json.dumps(payload, indent=1, sort_keys=True))
        else:
            print(out / "plan.toml")
        return 0
    document, files = matrix_api.render_matrix_artifacts(config, out)
    rendered = files["plan.toml"]
    if args.json:
        payload = {"matrix": document, "plan_toml": rendered}
        print(json.dumps(payload, indent=1, sort_keys=True))
    else:
        sys.stdout.write(rendered)
    return 0


def _matrix_command(sub: Any) -> None:
    child = sub.add_parser(
        "matrix", help="generate a matched-budget PACE control-arm matrix",
        description="generate a matched-budget PACE control-arm matrix",
    )
    child.set_defaults(run=cmd_matrix, guard=True)
    add = child.add_argument
    add("--family", required=True)
    add("--task-dir", type=Path)
    add("--model", required=True)
    add("--provider", default="openrouter")
    add("--seats", type=int, required=True)
    add("--max-turns", type=int, required=True)
    add("--budget-usd", type=float)
    guard = child.add_mutually_exclusive_group()
    guard.add_argument("--guard", dest="guard", action="store_true")
    guard.add_argument("--no-guard", dest="guard", action="store_false")
    add("--naming", choices=("muster", "silent"), default="muster")
    add("--seed", type=int, default=0)
    add("--out", type=Path, required=True)
    add("--attempts", type=int, default=1)
    add("--concurrency", type=int, default=2)
    add("--env", choices=("docker", "daytona"), default="docker")
    add("--key-env")
    add("--harbor", type=Path, default=Path(matrix_api.DEFAULT_HARBOR))
    add("--cwd", type=Path)
    add("--output-root", type=Path)
    add("--state-root", type=Path)
    add("--ledger", type=Path)
    add("--roster", type=Path)
    add("--dry-run", action="store_true")
    add("--json", action="store_true")


def _command(sub: Any, name: str, text: str, handler: Callable[[argparse.Namespace], int]) -> Any:
    child = sub.add_parser(name, help=text, description=text)
    child.add_argument("plan", type=Path)
    child.set_defaults(run=handler)
    return child


def parser(*, private: bool = False) -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="campaign", description=DESCRIPTION, formatter_class=argparse.RawDescriptionHelpFormatter,
        exit_on_error=not private,
    )
    top.add_argument("--version", action="version", version=f"campaign {__version__}")
    sub = top.add_subparsers(dest="command", required=True, metavar="COMMAND")
    _command(sub, "check", "validate the plan and print the commands", cmd_check)
    run = _command(sub, "run", "run the lanes", cmd_run)
    run.add_argument("--lane", help="run 1 lane only")
    status = _command(sub, "status", "counts, cost and ledger state for each arm", cmd_status)
    status.add_argument("--json", action="store_true")
    filler = _command(sub, "fill", "the 1 rerun round of unmeasured trials", cmd_fill)
    filler.add_argument("--lane", help="fill 1 lane only")
    filler.add_argument("--dry-run", action="store_true", help="print the rerun plan; start and write nothing")
    merge = _command(sub, "merge", "link every trial with a reward under DEST/<arm>", cmd_merge)
    merge.add_argument("dest", type=Path)
    scorecard = sub.add_parser("scorecard", help="score PACE arms with paired verdicts and guard impact", description="score PACE arms with paired verdicts and guard impact")
    scorecard.set_defaults(run=cmd_scorecard)
    scorecard.add_argument("--root", type=Path, help="matrix root containing arm directories or output/arm directories")
    scorecard.add_argument("--arm", action="append", metavar="NAME=DIR", help="explicit arm; repeat for at least two arms")
    scorecard.add_argument("--html", type=Path, help="write a self-contained interactive HTML scorecard")
    scorecard.add_argument("--json", action="store_true", help="print canonical JSON")
    economics = sub.add_parser(
        "economics", help="compare Cost-of-Pass across arms",
        description="Compare Cost-of-Pass by arm class from a JSON bundle or a Harbor/Muster directory.",
        epilog=(
            "A bundle has one record per (task_id, arm_id), with arm_class, trials, passes, "
            "total cost_usd, and optional wave or cost_complete. Use null for unknown cost. "
            "Optional fields: human_costs by task, spans with policy, and attempt_matrix "
            "mapping each task to its repeated rewards (null means unmeasured)."
        ),
    )
    economics.set_defaults(run=cmd_economics)
    economics.add_argument("path", type=Path, help="bundle with records, or campaign/matrix root")
    economics.add_argument("--solo-class", default="solo", help="baseline class (default: solo)")
    economics.add_argument("--html", type=Path, help="atomically write an offline report outside the input")
    economics.add_argument("--json", action="store_true", help="print canonical JSON instead of the gain table")
    _matrix_command(sub)
    spend_cli.register(sub)
    return top


def main(argv: Sequence[str] | None = None) -> int:
    values = sys.argv[1:] if argv is None else argv
    private = bool(values and values[0] == "spend")
    command_parser = parser(private=private)
    if private:
        try:
            args, extra = command_parser.parse_known_args(values)
        except argparse.ArgumentError:
            return spend_cli.bad_arguments()
        if extra:
            return spend_cli.bad_arguments()
    else:
        args = command_parser.parse_args(values)
    try:
        return args.run(args)
    except (PlanError, matrix_api.MatrixError, scorecard_api.ScorecardError) as error:
        print(f"campaign: {error}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
