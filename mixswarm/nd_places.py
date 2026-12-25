import argparse
from dataclasses import dataclass
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
COMMIT_LENGTH = 40


@dataclass(frozen=True)
class Places:
    home: Path
    python: Path
    plugins: Path
    tasks: Path
    task_prefix: str = ""
    path_first: Path | None = None

    def __post_init__(self) -> None:
        for place in (self.home, self.python, self.plugins, self.tasks):
            assert place.is_absolute(), f"{place} is not a full path"
        assert "/" not in self.task_prefix

    @property
    def jobs(self) -> Path:
        return self.home / "jobs"

    @property
    def tmp(self) -> Path:
        return self.home / "tmp"

    @property
    def units(self) -> Path:
        return self.home / "nd"

    def words(self) -> list[str]:
        found = ["--home", str(self.home), "--python", str(self.python)]
        found += ["--plugins", str(self.plugins), "--tasks", str(self.tasks)]
        found += [f"--task-prefix={self.task_prefix}"]
        return found + (["--path-first", str(self.path_first)] if self.path_first else [])

    def plugin(self, name: str) -> Path:
        assert name[:1] == "v" and name[1:].isdigit(), "a plugin name is v and a number"
        home = self.plugins / f"mixswarm-{name}"
        assert (home / "mixswarm" / "harbor_agent.py").is_file(), f"no plugin at {home}"
        return home

    def plugin_mark(self, name: str) -> str:
        commit = (self.plugin(name) / "COMMIT").read_text().strip()
        assert len(commit) == COMMIT_LENGTH, f"no commit mark for plugin {name}"
        return f"{name} {commit[:12]}"


def add_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--home", type=Path, required=True, help="gets jobs/, tmp/ and nd/")
    parser.add_argument("--python", type=Path, required=True, help="the Python that has Harbor")
    parser.add_argument("--plugins", type=Path, required=True, help="has mixswarm-vN/ with COMMIT")
    parser.add_argument("--tasks", type=Path, required=True, help="has 1 folder for each task")
    parser.add_argument("--task-prefix", default="", help="stands before the task name in --tasks")
    parser.add_argument("--path-first", type=Path, help="a folder for the start of PATH")


def read(options: argparse.Namespace) -> Places:
    full = {
        name: getattr(options, name).absolute() for name in ("home", "python", "plugins", "tasks")
    }
    first = options.path_first.absolute() if options.path_first else None
    return Places(**full, task_prefix=options.task_prefix, path_first=first)
