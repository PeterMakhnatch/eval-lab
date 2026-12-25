import contextlib
import fcntl
import ipaddress
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

SLOTS = 12
NETWORKS_MAX = 500
DOCKER_SECONDS = 60
DEFAULT_BRIDGE = "172.17."
SHOW = "{{range .IPAM.Config}}{{.Subnet}} {{end}}"


def docker(*words: str, check: bool) -> str:
    found = subprocess.run(
        ["docker", *words], capture_output=True, text=True, timeout=DOCKER_SECONDS, check=check
    )
    return found.stdout


def alive(process: int) -> bool:
    assert process > 0
    try:
        os.kill(process, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def subnets_in_use() -> set[str]:
    names = docker("network", "ls", "-q", check=True).split()
    assert 0 < len(names) < NETWORKS_MAX, "docker network ls gives no usable list"
    found = set(docker("network", "inspect", "-f", SHOW, *names, check=False).split())
    known = any(subnet.startswith(DEFAULT_BRIDGE) for subnet in found)
    assert known, "the default bridge network is not in the list"
    return found


def subnets_of(slot: int) -> tuple[str, str]:
    assert 0 <= slot < SLOTS
    return f"10.213.{slot}.0/28", f"10.213.{slot}.16/28"


def is_taken(pair: tuple[str, str], used: set[str]) -> bool:
    old = [ipaddress.ip_network(other) for other in used if ":" not in other]
    return any(ipaddress.ip_network(mine).overlaps(other) for mine in pair for other in old)


def take_slot(folder: Path) -> tuple[Path, tuple[str, str]]:
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        used = subnets_in_use()
        for slot in range(SLOTS):
            mark, pair = folder / f"{slot}.pid", subnets_of(slot)
            owner = mark.read_text().strip() if mark.exists() else ""
            held = owner.isdigit() and int(owner) > 0 and alive(int(owner))
            if held or is_taken(pair, used):
                continue
            mark.write_text(str(os.getpid()))
            return mark, pair
    raise RuntimeError(f"all {SLOTS} network slots are in use")


@contextlib.contextmanager
def slot(folder: Path) -> Iterator[tuple[str, str]]:
    mark, pair = take_slot(folder)
    try:
        yield pair
    finally:
        mark.unlink(missing_ok=True)
