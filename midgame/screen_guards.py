from midgame.screen_listing import BUSY, DISK, MEMORY, QUOTA
from midgame.screen_server import Server

QUOTA_LIMIT = 0.78
DISK_START_MIN_MB = 20 * 1024
MEMORY_MIN_MB = 2000


def quota_problems(quota: float | None) -> list[tuple[int, str]]:
    if quota is None or quota < QUOTA_LIMIT:
        return []
    text = f"the newest job used {quota:.0%} of the weekly quota, the limit is {QUOTA_LIMIT:.0%}"
    return [(QUOTA, text)]


def busy_problems(server: Server, launched: list[str]) -> list[tuple[int, str]]:
    own = [job for job in launched if server.alive(job)]
    others = [job for job in server.harbor_runs() if job not in own]
    found = (("a harbor run of this tool", own), ("another harbor run of this home", others))
    return [(BUSY, f"{whose} is alive: {', '.join(jobs)}") for whose, jobs in found if jobs]


def disk_problems(server: Server) -> list[tuple[int, str]]:
    disk = server.disk_mb()
    text = f"{disk} MB of disk is free, {DISK_START_MIN_MB} MB is necessary"
    return [(DISK, text)] if disk < DISK_START_MIN_MB else []


def memory_problems(server: Server) -> list[tuple[int, str]]:
    memory = server.memory_mb()
    text = f"{memory} MB of memory is available, {MEMORY_MIN_MB} MB is necessary"
    return [(MEMORY, text)] if memory < MEMORY_MIN_MB else []


def room_problems(server: Server) -> list[tuple[int, str]]:
    return [*disk_problems(server), *memory_problems(server)]
