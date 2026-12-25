import os
from pathlib import Path
from typing import IO


def append_line(path: Path, line: str) -> None:
    assert "\n" not in line
    with open(path, "a") as out:
        out.write(line + "\n")


def start_output(sink: IO[bytes], line: str) -> None:
    assert "\n" not in line
    sink.truncate(0)
    sink.write(line.encode() + b"\n")
    sink.flush()


def write_text(path: Path, text: str) -> None:
    path.write_text(text)


def replace(draft: Path, path: Path) -> None:
    assert draft.parent == path.parent
    os.replace(draft, path)


def save_whole(path: Path, text: str) -> None:
    draft = path.with_name(f"{path.name}.new")
    write_text(draft, text)
    replace(draft, path)
