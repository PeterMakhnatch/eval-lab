import contextlib
import os
from argparse import ArgumentParser, Namespace
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from midgame._sim_fakes import patched
from mixswarm import nd_net, nd_run

Plant = tuple[tuple[Any, str, Any], str]
SONNET, OPUS = "claude-sonnet-5-6", "claude-opus-5-6"
AGENT_OPTIONS, HARBOR, TAKE_SLOT = nd_run.agent_options, nd_run.harbor, nd_net.take_slot
SHAPE_OF, PARSER_OF = nd_run.shape_of, nd_run.parser_of


@contextlib.contextmanager
def slot_is_kept(folder: Path) -> Iterator[tuple[str, str]]:
    yield TAKE_SLOT(folder)[1]


def forgotten_option(options: Any, plugin: Path) -> dict[str, str]:
    found = AGENT_OPTIONS(options, plugin)
    found.pop("nudge_told", None)
    return found


def without_the_kind(options: Any, plugin: Path) -> dict[str, str]:
    found = AGENT_OPTIONS(options, plugin)
    found.pop("nudge_kind", None)
    return found


def parser_without_the_kind() -> ArgumentParser:
    parser = PARSER_OF()
    del parser._option_string_actions["--nudge-kind"]
    return parser


def shape_without_the_kind(options: Any) -> str:
    return SHAPE_OF(Namespace(**{**vars(options), "nudge_kind": "told"}))


def lane_without_a_lock(command: list[str], log: Path, values: dict[str, str]) -> int:
    with patched((nd_run.os, "dup", lambda handle: os.open(os.devnull, os.O_RDONLY))):
        return HARBOR(command, log, values)


RUN_PLANTS: dict[str, Plant] = {
    "a network slot is kept": ((nd_net, "slot", slot_is_kept), "the_network_slot_goes_back"),
    "a network in use is taken": (
        (nd_net, "is_taken", lambda pair, used: False),
        "a_run_has_its_own_2_networks",
    ),
    "a slot of a live run is taken": (
        (nd_net, "alive", lambda process: False),
        "a_live_slot_is_not_taken",
    ),
    "each slot has the subnets of slot 0": (
        (nd_net, "subnets_of", lambda slot: ("10.213.0.0/28", "10.213.0.16/28")),
        "a_slot_has_its_own_subnets",
    ),
    "harbor does not get nudge_told": (
        (nd_run, "agent_options", forgotten_option),
        "harbor_gets_each_option",
    ),
    "harbor does not get nudge_kind": (
        (nd_run, "agent_options", without_the_kind),
        "harbor_gets_each_option",
    ),
    "the runner does not know the word --nudge-kind": (
        (nd_run, "parser_of", parser_without_the_kind),
        "each_kind_of_message_starts_a_run",
    ),
    "each kind of message is sent as told": (
        (nd_run, "agent_options", without_the_kind),
        "each_kind_of_message_reaches_the_plugin",
    ),
    "a plugin without nudge_kind takes it": (
        (nd_run, "KIND_FROM", 7),
        "only_a_sound_run_starts",
    ),
    "the job name does not have the kind": (
        (nd_run, "shape_of", shape_without_the_kind),
        "the_job_name_has_the_kind_of_the_message",
    ),
    "a grade run asks a model": (
        (nd_run, "GRADER", nd_run.AGENT),
        "only_a_grade_run_has_the_grader",
    ),
    "2 purchases in 1 second have 1 job": (
        (nd_run, "purchase_mark", lambda: "u00000000"),
        "2_purchases_in_1_second_have_2_jobs",
    ),
    "S and O have the models exchanged": (
        (nd_run, "MODELS", nd_run.MODELS | {"S": OPUS, "O": SONNET}),
        "harbor_gets_the_models",
    ),
    "harbor has no usable time limit": (
        (nd_run, "HARBOR_SECONDS", 30 * 24 * 3600),
        "harbor_has_its_time_limit",
    ),
    "harbor does not hold the lock of the lane": (
        (nd_run, "harbor", lane_without_a_lock),
        "harbor_holds_the_lock_of_the_lane",
    ),
    "a trial saved before the time limit is lost": (
        (nd_run, "finished_trials", lambda folder: []),
        "a_run_without_1_trial_has_failed",
    ),
}
