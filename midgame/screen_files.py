from dataclasses import dataclass
from pathlib import Path
from typing import Any

from midgame.runs import check_rows, parse, read_screen
from midgame.screen_listing import (
    Halt,
    for_reading,
    parse_safely,
    read_listing,
    settled_pair,
)
from midgame.screen_server import Places, Server, ServerError
from midgame.screen_sign import (
    changed_agent_problem,
    changed_count_problem,
    changed_design_problem,
    is_strict,
)

STATE_FILE = "state.json"


@dataclass(frozen=True)
class LedgerPlaces(Places):
    path: Path

    @property
    def ledger(self) -> str:
        return str(self.path)

    @property
    def state(self) -> str:
        return str(self.path.with_name(STATE_FILE))


def state_beside(ledger: Path) -> Any:
    try:
        return parse_safely(ledger.with_name(STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None


def key_problem(state: Any) -> str:
    problem = changed_count_problem(state, False) or changed_agent_problem(state, None)
    return problem or changed_design_problem(state, None)


def read_screen_files(allowlist: Path, ledger: Path) -> tuple[tuple[str, ...], list[dict]]:
    listed = allowlist.read_text(encoding="utf-8")
    if not is_strict(parse(listed)):
        problem = key_problem(state_beside(ledger))
        if problem:
            raise ValueError(problem)
        return read_screen(listed, ledger.read_text(encoding="utf-8"))
    if not ledger.exists():
        raise FileNotFoundError(f"{ledger} does not exist")
    places = LedgerPlaces(str(ledger.parent.parent), str(allowlist), ledger)
    server = Server(places)
    try:
        signed = for_reading(read_listing(server, places))
        _, rows = settled_pair(server, places, signed)
    except (Halt, ServerError) as error:
        raise ValueError(str(error)) from error
    check_rows(rows)
    return signed.tasks, rows
