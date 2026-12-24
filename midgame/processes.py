import os
import re
from pathlib import Path

RUN_WORDS = {("run",), ("exec",)} | {
    (group, verb) for group in ("job", "jobs", "trial", "trials") for verb in ("start", "resume")
}
PYTHON = re.compile(r"python[0-9.]*")
STARTERS = {"choom", "env", "ionice", "nice", "nohup", "setsid", "stdbuf", "sudo", "timeout", "uv"}
STARTER_WORD = re.compile(r"-.*|[0-9.]+[smhd]?|[^/=]+=.*|run")
CONFIG_ENDS = (".json", ".yaml", ".yml")
SEEN = (
    "NOTE: the guard for other runs of this home sees the program harbor and python with harbor;"
    " it does not see another program that imports Harbor"
)


def is_program(word: str) -> bool:
    name = Path(word).name
    return name == "harbor" or PYTHON.fullmatch(name) is not None


def after_harbor(words: list[str]) -> list[str]:
    if words and Path(words[0]).name in STARTERS:
        rest = [place for place in range(1, len(words)) if not STARTER_WORD.fullmatch(words[place])]
        words = words[rest[0] :] if rest else []
    if not words or not is_program(words[0]):
        return []
    if Path(words[0]).name == "harbor":
        return words[1:]
    for place in range(1, len(words)):
        word, rest = words[place], words[place + 1 :]
        if words[place - 1] in ("-W", "-X"):
            continue
        if re.fullmatch(r"-[A-Za-z]*m", word):
            module = rest[0] if rest else ""
            return rest[1:] if module.split(".")[0] == "harbor" else []
        if not word.startswith("-"):
            return rest if Path(word).name == "harbor" else []
    return []


def run_words(words: list[str]) -> list[str]:
    told = after_harbor(words)
    return told if any(tuple(told[:size]) in RUN_WORDS for size in (1, 2)) else []


def paths_of(told: list[str]) -> tuple[list[str], list[str]]:
    paths = [word.split("=", 1)[-1] for word in told if "=" in word or not word.startswith("-")]
    configs = [path for path in paths if path.endswith(CONFIG_ENDS)]
    return configs, [path for path in paths if "/" in path and path not in configs]


def is_inside(home: str, folder: str | None, path: str) -> bool:
    if folder is None and not path.startswith("/"):
        return False
    whole = os.path.join(folder or "/", path)
    homes = {os.path.normpath(home), os.path.realpath(home)}
    forms = {os.path.normpath(whole), os.path.realpath(whole)}
    return any(f"{form}/".startswith(f"{place}/") for form in forms for place in homes)


def is_of_home(home: str, folder: str | None, told: list[str]) -> bool:
    configs, others = paths_of(told)
    if configs:
        others = [path for path in others if path.startswith("/")]
    else:
        others.append(".")
    return any(is_inside(home, folder, path) for path in (*configs, *others))


def job_of(told: list[str], name: str) -> str:
    configs = paths_of(told)[0]
    return Path(configs[0]).stem if configs else f"process {name}"
