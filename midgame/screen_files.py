from dataclasses import dataclass
from pathlib import Path

from midgame.runs import check_rows, parse, read_screen
from midgame.screen_listing import Halt, read_listing, settled_pair
from midgame.screen_server import Places, Server, ServerError
from midgame.screen_sign import SIGN_KEY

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


def read_screen_files(allowlist: Path, ledger: Path) -> tuple[tuple[str, ...], list[dict]]:
    listed = allowlist.read_text(encoding="utf-8")
    listing = parse(listed)
    if not isinstance(listing, dict) or SIGN_KEY not in listing:
        return read_screen(listed, ledger.read_text(encoding="utf-8"))
    if not ledger.exists():
        raise FileNotFoundError(f"{ledger} does not exist")
    places = LedgerPlaces(str(ledger.parent.parent), str(allowlist), ledger)
    server = Server(places)
    try:
        signed = read_listing(server, places)
        _, rows = settled_pair(server, places, signed)
    except (Halt, ServerError) as error:
        raise ValueError(str(error)) from error
    check_rows(rows)
    return signed.tasks, rows
