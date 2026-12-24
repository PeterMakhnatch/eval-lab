import fcntl
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from midgame.screen_images import BASE_TAG, is_image_name

TERM_WAIT_SEC, KILL_WAIT_SEC = 180, 30
FOLDERS_MAX = 5000
RUN_WORDS = {("run",), ("exec",)} | {
    (group, verb) for group in ("job", "jobs", "trial", "trials") for verb in ("start", "resume")
}
LAUNCH = 'echo $$ > "$1"; exec choom -n 1000 -- "$2" run -c "$3"'


class ServerError(Exception):
    pass


@dataclass(frozen=True)
class Places:
    home: str
    allowlist: str
    job_hours: int | None = field(default=None, kw_only=True)

    @property
    def jobs(self) -> str:
        return f"{self.home}/jobs"

    @property
    def folder(self) -> str:
        return f"{self.home}/screen"

    @property
    def ledger(self) -> str:
        return f"{self.folder}/ledger.jsonl"

    @property
    def state(self) -> str:
        return f"{self.folder}/state.json"

    @property
    def stop(self) -> str:
        return f"{self.folder}/STOP"

    @property
    def lock(self) -> str:
        return f"{self.home}/screen/lock"

    @property
    def harbor(self) -> str:
        return f"{self.home}/venv/bin/harbor"

    def config(self, job: str) -> str:
        return f"{self.folder}/configs/{job}.json"

    def pid(self, job: str) -> str:
        return f"{self.folder}/pids/{job}.pid"

    def log(self, job: str) -> str:
        return f"{self.folder}/logs/{job}.log"


def starts_runs(words: list[str]) -> bool:
    for place, word in enumerate(words):
        module = word == "-m"
        if not module and Path(word).name != "harbor":
            continue
        rest = words[place + 1 :]
        if module and not (rest and (rest[0] == "harbor" or rest[0].startswith("harbor."))):
            return False
        told = rest[1:] if module else rest
        return any(tuple(told[:size]) in RUN_WORDS for size in (1, 2))
    return False


class Server:
    def __init__(self, places: Places, proc: str = "/proc"):
        self.places = places
        self.proc = Path(proc)
        self.children: list[subprocess.Popen] = []
        self.lock_file: Any = None

    def now(self) -> datetime:
        return datetime.now(UTC)

    def sleep(self, seconds: float) -> None:
        assert 0 < seconds <= 600
        time.sleep(seconds)

    def say(self, text: str) -> None:
        print(f"{self.now():%Y-%m-%d %H:%M:%SZ} {text}", flush=True)

    def lock(self) -> bool:
        path = Path(self.places.lock)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.lock_file = open(path, "w")  # noqa: SIM115
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        except OSError as error:
            raise ServerError(f"cannot lock {path}: {error}") from error
        return True

    def disk_mb(self) -> int:
        try:
            return shutil.disk_usage("/").free // 2**20
        except OSError as error:
            raise ServerError(f"cannot read the free disk space: {error}") from error

    def device(self, path: str) -> int:
        try:
            return os.stat(path).st_dev
        except OSError as error:
            raise ServerError(f"cannot look at {path}: {error}") from error

    def memory_mb(self) -> int:
        text = self.read(str(self.proc / "meminfo")) or ""
        found = re.search(r"^MemAvailable:\s+(\d+) kB$", text, re.MULTILINE)
        if not found:
            raise ServerError("cannot read the available memory")
        return int(found.group(1)) // 1024

    def exists(self, path: str) -> bool:
        return os.path.lexists(path)

    def read(self, path: str) -> str | None:
        try:
            return Path(path).read_bytes().decode("utf-8", errors="replace")
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as error:
            raise ServerError(f"cannot read {path}: {error}") from error

    def write(self, path: str, text: str) -> None:
        target = Path(path)
        fresh = target.with_name(target.name + ".new")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(fresh, "w", encoding="utf-8") as file:
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            os.replace(fresh, target)
        except OSError as error:
            raise ServerError(f"cannot write {path}: {error}") from error

    def append(self, path: str, text: str) -> None:
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as file:
                file.write(text)
        except OSError as error:
            raise ServerError(f"cannot add to {path}: {error}") from error

    def folders(self, path: str) -> list[str]:
        try:
            with os.scandir(path) as entries:
                names = sorted(
                    entry.name for entry in entries if entry.is_dir(follow_symlinks=False)
                )
        except FileNotFoundError:
            return []
        except OSError as error:
            raise ServerError(f"cannot list {path}: {error}") from error
        if len(names) > FOLDERS_MAX:
            raise ServerError(f"{path} has more than {FOLDERS_MAX} folders")
        return names

    def launch(self, job: str) -> None:
        home, places = self.places.home, self.places
        values = dict(os.environ)
        values.update(
            TMPDIR=f"{home}/tmp",
            PYTHONPATH=home,
            PATH=f"/root/.local/bin:{values.get('PATH', os.defpath)}",
        )
        command = [
            "/bin/sh",
            "-c",
            LAUNCH,
            "sh",
            places.pid(job),
            places.harbor,
            places.config(job),
        ]
        try:
            for path in (places.pid(job), places.log(job)):
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            with open(places.log(job), "ab") as log:
                child = subprocess.Popen(
                    command,
                    cwd=home,
                    env=values,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        except OSError as error:
            raise ServerError(f"cannot start {job}: {error}") from error
        self.children.append(child)

    def pid(self, job: str) -> int | None:
        text = (self.read(self.places.pid(job)) or "").strip()
        return int(text) if text.isdigit() and int(text) > 1 else None

    def alive(self, job: str) -> bool:
        for child in self.children:
            child.poll()
        pid = self.pid(job)
        if pid is None:
            return False
        try:
            words = (self.proc / str(pid) / "cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            return False
        except OSError as error:
            raise ServerError(f"cannot look at process {pid}: {error}") from error
        return self.places.config(job).encode() in words

    def harbor_runs(self) -> list[str]:
        found = []
        for name in filter(str.isdigit, self.folders(str(self.proc))):
            try:
                raw = (self.proc / name / "cmdline").read_bytes()
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError as error:
                raise ServerError(f"cannot look at process {name}: {error}") from error
            words = raw.decode("utf-8", errors="replace").split("\0")
            if starts_runs(words) and self.is_of_home(name, words):
                jobs = [Path(word.split("=")[-1]).stem for word in words if word.endswith(".json")]
                found.append(jobs[0] if jobs else f"process {name}")
        return found

    def is_of_home(self, name: str, words: list[str]) -> bool:
        inside = f"{self.places.home}/"
        if any(word.split("=")[-1].startswith(inside) for word in words):
            return True
        try:
            place = os.readlink(self.proc / name / "cwd")
        except (FileNotFoundError, ProcessLookupError):
            return False
        except OSError as error:
            raise ServerError(f"cannot look at process {name}: {error}") from error
        homes = {self.places.home, os.path.realpath(self.places.home)}
        return any(f"{place}/".startswith(f"{home}/") for home in homes)

    def signal(self, job: str, number: int, group: bool) -> None:
        pid = self.pid(job)
        if pid is None or not self.alive(job):
            return
        try:
            if group and os.getpgid(pid) == pid:
                os.killpg(pid, number)
            else:
                os.kill(pid, number)
        except ProcessLookupError:
            return
        except OSError as error:
            raise ServerError(f"cannot stop process {pid}: {error}") from error

    def stop(self, job: str) -> bool:
        for number, wait, group in (
            (signal.SIGTERM, TERM_WAIT_SEC, False),
            (signal.SIGKILL, KILL_WAIT_SEC, True),
        ):
            self.signal(job, number, group)
            for _ in range(wait):
                if not self.alive(job):
                    return True
                time.sleep(1)
        return not self.alive(job)

    def docker(self, *words: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                ["docker", *words],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ServerError(
                f"docker {words[0]} gave no answer: {type(error).__name__}"
            ) from error

    def images(self) -> list[str]:
        done = self.docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}")
        if done.returncode != 0:
            raise ServerError(f"docker cannot list images: {done.stderr.strip()[:200]}")
        return sorted(set(done.stdout.split()))

    def image_ids(self) -> dict[str, str]:
        form = "{{.Repository}}:{{.Tag}} {{.ID}}"
        done = self.docker("image", "ls", "--no-trunc", "--format", form)
        if done.returncode != 0:
            raise ServerError(f"docker cannot list images: {done.stderr.strip()[:200]}")
        pairs = [line.split() for line in done.stdout.splitlines()]
        if any(len(pair) != 2 for pair in pairs):
            raise ServerError("docker gave an image list without IDs")
        return {name: image_id for name, image_id in pairs}

    def remove_image(self, name: str) -> bool:
        assert re.fullmatch(rf"alexgshaw/[a-z0-9._-]+:{BASE_TAG}", name), name
        return self.docker("image", "rm", name).returncode == 0

    def remove_base_image(self, name: str, owned: frozenset[str]) -> bool:
        if name not in owned or not is_image_name(name):
            raise ServerError(f"refused to remove {name}: it is no base image of this screen")
        return self.docker("image", "rm", name).returncode == 0
