from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import TYPE_CHECKING

from evallab._seat_cli_common import resolve_input as _resolve_input

if TYPE_CHECKING:
    from evallab.fetch import HarborBackend


def _print_summary(manifest: dict[str, object], out_dir: Path, html_path: Path | None) -> None:
    print(f"Seat RL export: {manifest['format']}")
    print(f"Target trainer: {manifest['target_trainer']}")
    print(f"Trajectories: {out_dir / 'trajectories.jsonl'}")
    print(f"Manifest: {out_dir / 'manifest.json'}")
    if html_path is not None:
        print(f"HTML preview: {html_path}")


def _seat_rl_export_command(
    args: argparse.Namespace, root: Path, *, harbor: HarborBackend | None = None
) -> int:
    from evallab.evidence.seat_rl_export import export_trials

    manifest = export_trials(
        _resolve_input(root, args.path),
        args.out_dir,
        output_format=args.format,
        min_reward=args.min_reward,
        allow_failed_reward=args.allow_failed_reward,
        drop_blind_acts=args.drop_blind_acts,
        include_supporting_seats=args.include_supporting_seats,
        target_trainer=args.target_trainer,
        html_path=args.html,
    )
    if args.json:
        print(json.dumps(manifest, allow_nan=False, sort_keys=True, indent=2))
    else:
        _print_summary(manifest, args.out_dir, args.html)
    return 0


def register_seat_rl_parser(seat_commands: argparse._SubParsersAction) -> None:
    parser = seat_commands.add_parser(
        "rl-export",
        help="Export validity-gated, observation-masked seat trajectories for SFT/RL",
    )
    parser.add_argument("path", type=Path, metavar="PATH")
    parser.add_argument("--out-dir", type=Path, required=True, help="output directory path")
    parser.add_argument(
        "--format",
        choices=("chat-masked", "episode-grouped"),
        default="chat-masked",
        help="trajectory format (default: chat-masked)",
    )
    parser.add_argument(
        "--target-trainer",
        choices=("superset", "verifiers", "prime-rl", "skyrl", "drmas-verl", "c3"),
        default="superset",
        help="target trainer schema (default: superset)",
    )
    parser.add_argument("--min-reward", type=float, default=0.0, help="minimum admitted reward")
    parser.add_argument(
        "--allow-failed-reward",
        action="store_true",
        help="admit measured trials below the minimum reward",
    )
    parser.add_argument(
        "--drop-blind-acts",
        action="store_true",
        help="mask batch-blind and duplicate-unseen assistant turns",
    )
    parser.add_argument(
        "--include-supporting-seats",
        action="store_true",
        help="make supporting seats trainable",
    )
    parser.add_argument("--html", type=Path, default=None, help="write a standalone HTML preview")
    parser.add_argument("--json", action="store_true", help="emit the deterministic JSON manifest")
    parser.set_defaults(func=_seat_rl_export_command)
