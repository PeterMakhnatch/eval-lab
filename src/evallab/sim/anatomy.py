from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from random import Random
from typing import Any

from evallab.package_anatomy import (
    DockerInstruction,
    PatchFile,
    _is_executed_from_image,
    analyze_package,
    baked_files,
    dumps_card,
    load_package,
    parse_dockerfile,
    parse_unified_diff,
)
from evallab.sim.engine import STEP_LIMIT, Simulation

_STEP_BUDGET = 18
_HEX = "0123456789abcdef"
_JOINED_ARGS = "apt-get update &&" + " " * 6 + "apt-get install -y curl"
_BAKED_CASES = 12
_PACKAGE_SEEDS = 3
_Baked = tuple[str, list[DockerInstruction], list[str], dict[str, tuple[str, int]]]
_RUNNER_DIRS = ("tests", "ci", "checks", "spec")
_RUNNER_COMMANDS = ("pytest", "python -m pytest", "uv run pytest", "py.test")
_RUNNER_FLAGS = ("", " -q", " -x", " --tb short")
_RUNNER_FORMS = ("plain", "dot_slash", "hidden", "hidden_slash", "dot_slash_hidden")
_RUNNER_FILES = 2


def _token(rng: Random, count: int) -> str:
    assert 1 <= count <= 64
    return "".join(rng.choice(_HEX) for _ in range(count))


def _write(root: Path, files: dict[str, str]) -> None:
    assert root.name
    assert 1 <= len(files) <= 16
    for relative, text in files.items():
        assert relative and "\x00" not in text
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert root.is_dir()


def _snapshot(root: Path) -> dict[Path, tuple[object, ...]]:
    pending = [root]
    entries: dict[Path, tuple[object, ...]] = {}
    for _ in range(64):
        if not pending:
            break
        path = pending.pop()
        info = path.lstat()
        mode = info.st_mode
        payload: bytes | str | None = None
        if stat.S_ISDIR(mode):
            pending.extend(path.iterdir())
            assert len(pending) + len(entries) < 64
        elif stat.S_ISLNK(mode):
            payload = os.readlink(path)
        else:
            assert stat.S_ISREG(mode) and info.st_size <= 4096
            payload = path.read_bytes()
        entries[path.relative_to(root)] = (
            mode, info.st_ino, info.st_uid, info.st_gid, info.st_mtime_ns, info.st_ctime_ns, payload,
        )
    assert not pending and entries
    return entries


def _readonly_card(sim: Simulation, task: Path, fence: Path) -> dict[str, Any]:
    assert task.is_relative_to(fence)
    before = _snapshot(fence)
    card = analyze_package(task)
    sim.note(card_sha256=hashlib.sha256(dumps_card(card).encode()).hexdigest())
    sim.require(before == _snapshot(fence), "anatomy_disk_unchanged")
    return card


def _runner_operand(form: str, name: str) -> tuple[str, bool]:
    assert form in _RUNNER_FORMS
    assert name in _RUNNER_DIRS
    operands = {
        "plain": (name, False),
        "dot_slash": (f"./{name}", False),
        "hidden": (f".{name}", True),
        "hidden_slash": (f".{name}/", True),
        "dot_slash_hidden": (f"./.{name}/", True),
    }
    assert len(operands) == len(_RUNNER_FORMS)
    return operands[form]


def _runner_baked(rng: Random, name: str) -> tuple[list[str], list[str]]:
    assert name in _RUNNER_DIRS
    visible = [f"/app/{name}/test_{_token(rng, 8)}.py" for _ in range(_RUNNER_FILES)]
    hidden = [f"/app/.{name}/test_{_token(rng, 8)}.py" for _ in range(_RUNNER_FILES)]
    assert len(set(visible) | set(hidden)) == 2 * _RUNNER_FILES
    return sorted(visible), sorted(hidden)


def _diff_text(marker: str) -> str:
    assert marker.isalnum() and len(marker) == 8
    rows = [
        "diff --git a/src/mod.py b/src/mod.py",
        "index 1111111..2222222 100644",
        "--- a/src/mod.py",
        "+++ b/src/mod.py",
        "@@ -1,3 +10,4 @@ def alpha():",
        " context-one",
        "-removed-one",
        f"+added-{marker}",
        " context-two",
        "@@ -20,2 +40,2 @@ def beta():",
        "-removed-two",
        f"+added-two-{marker}",
        "diff --git a/src/fresh.py b/src/fresh.py",
        "new file mode 100644",
        "index 0000000..3333333 100644",
        "--- /dev/null",
        "+++ b/src/fresh.py",
        "@@ -0,0 +1,2 @@ fresh ctx",
        "+created-a",
        f"+created-{marker}",
        "diff --git a/src/gone.py b/src/gone.py",
        "deleted file mode 100644",
        "index 4444444..0000000 100644",
        "--- a/src/gone.py",
        "+++ /dev/null",
        "@@ -5,1 +0,0 @@ gone ctx",
        "-deleted-line",
        "diff --git a/old name.txt b/new name.txt",
        "similarity index 100%",
        "rename from old name.txt",
        "rename to new name.txt",
        "diff --git a/image.bin b/image.bin",
        "Binary files a/image.bin and b/image.bin differ",
        "diff --git a/new.bin b/new.bin",
        "new file mode 100644",
        "GIT binary patch",
        "diff --git a/short file.txt b/short file.txt",
        "--- a/short file.txt",
        "+++ b/short file.txt",
        "@@ -7,8 +9,6 @@ clipped",
        f"+partial-{marker}",
    ]
    assert len(rows) == 41
    return "\n".join(rows)


def _diff_expected(marker: str) -> list[PatchFile]:
    modified = [
        {"start": 10, "ctx": "def alpha():", "patch_line": 5, "lines": [
            (" ", "context-one", 6), ("-", "removed-one", 7),
            ("+", f"added-{marker}", 8), (" ", "context-two", 9),
        ]},
        {"start": 40, "ctx": "def beta():", "patch_line": 10, "lines": [
            ("-", "removed-two", 11), ("+", f"added-two-{marker}", 12),
        ]},
    ]
    return [
        PatchFile("src/mod.py", False, False, modified),
        PatchFile("src/fresh.py", True, False, [{
            "start": 1, "ctx": "fresh ctx", "patch_line": 18,
            "lines": [("+", "created-a", 19), ("+", f"created-{marker}", 20)],
        }]),
        PatchFile("src/gone.py", False, True, [{
            "start": 0, "ctx": "gone ctx", "patch_line": 26, "lines": [("-", "deleted-line", 27)],
        }]),
        PatchFile("new name.txt", False, False, []),
        PatchFile("image.bin", False, False, []),
        PatchFile("new.bin", True, False, []),
        PatchFile("short file.txt", False, False, [{
            "start": 9, "ctx": "clipped", "patch_line": 40, "lines": [("+", f"partial-{marker}", 41)],
        }]),
    ]


def _baked_workdir_cases() -> list[_Baked]:
    return [
        (
            "absolute_workdir",
            [
                DockerInstruction(1, "WORKDIR", "/opt/app"),
                DockerInstruction(2, "COPY", "readme.txt notes.txt"),
            ],
            ["environment/readme.txt"],
            {"/opt/app/notes.txt": ("environment/readme.txt", 2)},
        ),
        (
            "relative_workdir",
            [
                DockerInstruction(1, "WORKDIR", "/opt"),
                DockerInstruction(2, "WORKDIR", "nested"),
                DockerInstruction(3, "COPY", "readme.txt out.txt"),
            ],
            ["environment/readme.txt"],
            {"/opt/nested/out.txt": ("environment/readme.txt", 3)},
        ),
        (
            "directory",
            [DockerInstruction(4, "COPY", "tests/ /app/tests/")],
            ["environment/tests/nested/a.py", "environment/tests/test.sh"],
            {
                "/app/tests/nested/a.py": ("environment/tests/nested/a.py", 4),
                "/app/tests/test.sh": ("environment/tests/test.sh", 4),
            },
        ),
        (
            "glob",
            [DockerInstruction(5, "COPY", "*.py /app/code/")],
            ["environment/a.py", "environment/b.py", "environment/c.txt"],
            {
                "/app/code/a.py": ("environment/a.py", 5),
                "/app/code/b.py": ("environment/b.py", 5),
            },
        ),
    ]


def _baked_form_cases() -> list[_Baked]:
    return [
        (
            "json_array",
            [DockerInstruction(6, "COPY", '["foo.txt", "/app/foo.txt"]')],
            ["environment/foo.txt"],
            {"/app/foo.txt": ("environment/foo.txt", 6)},
        ),
        (
            "from_stage",
            [DockerInstruction(7, "COPY", "--from=builder foo.txt /app/foo.txt")],
            ["environment/foo.txt"],
            {},
        ),
        (
            "two_sources",
            [DockerInstruction(8, "COPY", "a.txt b.txt /app/out/")],
            ["environment/a.txt", "environment/b.txt"],
            {
                "/app/out/a.txt": ("environment/a.txt", 8),
                "/app/out/b.txt": ("environment/b.txt", 8),
            },
        ),
        (
            "multi_source",
            [DockerInstruction(9, "COPY", "a.txt b.txt /app/out")],
            ["environment/a.txt", "environment/b.txt"],
            {
                "/app/out/a.txt": ("environment/a.txt", 9),
                "/app/out/b.txt": ("environment/b.txt", 9),
            },
        ),
    ]


def _baked_dot_cases() -> list[_Baked]:
    return [
        (
            "dotenv",
            [DockerInstruction(10, "COPY", ".env /app/.env")],
            ["environment/.env"],
            {"/app/.env": ("environment/.env", 10)},
        ),
        (
            "dot_dir",
            [DockerInstruction(11, "COPY", ".config /app/cfg/")],
            ["environment/.config/x"],
            {"/app/cfg/x": ("environment/.config/x", 11)},
        ),
        (
            "dot_slash",
            [DockerInstruction(12, "COPY", "./readme.txt /app/readme.txt")],
            ["environment/readme.txt"],
            {"/app/readme.txt": ("environment/readme.txt", 12)},
        ),
        (
            "copy_dot",
            [DockerInstruction(13, "COPY", ". /srv/")],
            [
                "environment/.config/x",
                "environment/.dockerignore",
                "environment/.env",
                "environment/Dockerfile",
                "environment/foo.txt",
            ],
            {
                "/srv/.config/x": ("environment/.config/x", 13),
                "/srv/.env": ("environment/.env", 13),
                "/srv/foo.txt": ("environment/foo.txt", 13),
            },
        ),
    ]


def _baked_cases() -> list[_Baked]:
    cases = _baked_workdir_cases()
    cases.extend(_baked_form_cases())
    cases.extend(_baked_dot_cases())
    assert len(cases) == _BAKED_CASES
    return cases


def _package_files(marker: str, digest: str) -> dict[str, str]:
    assert len(marker) == 12 and set(marker) <= set(_HEX)
    assert len(digest) == 64 and set(digest) <= set(_HEX)
    image = f"python:3.12-slim@sha256:{digest}"
    return {
        "task.toml": (
            'schema_version = "1"\n'
            "\n"
            "[task]\n"
            f'name = "sim-anatomy-{marker}"\n'
            "\n"
            "[environment]\n"
            'workdir = "/app"\n'
            f'docker_image = "{image}"\n'
            "\n"
            "[verifier]\n"
            "timeout_sec = 900.0\n"
        ),
        "instruction.md": f"Keep marker {marker} in the hidden assertion.\n",
        "environment/Dockerfile": (
            f"FROM {image}\n"
            "WORKDIR /app\n"
            "COPY .env /app/.env\n"
            "COPY tests/ /app/tests/\n"
        ),
        "environment/.env": f"MARKER={marker}\n",
        "environment/tests/test_hidden.py": "def test_baked():\n    assert True\n",
        "tests/test.sh": "#!/bin/sh\nset -eu\npython -m unittest discover -s /tests\n",
        "tests/test_hidden.py": (
            "def test_hidden():\n"
            f"    assert {marker!r} == {marker!r}\n"
            "    assert 1 + 1 == 2\n"
        ),
    }


def _check_links(sim: Simulation, base: Path, marker: str) -> None:
    outside = base / "outside"
    files = {
        "environment/Dockerfile": f"FROM sentinel:{marker}\n",
        "tests/test.sh": "pytest tests\n",
        "tests/test_external.py": "def test_external():\n    assert False\n",
        "solution/answer.txt": marker,
    }
    _write(outside, files)
    for shape in ("escape", "self", "nested"):
        task = base / shape
        _write(task, {"instruction.md": "inside\n"})
        paths = tuple(files) if shape == "nested" else ("environment/Dockerfile", "tests", "solution")
        for rel in paths:
            link = task / rel
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(link.name if shape == "self" else os.path.relpath(outside / rel, link.parent))
        if shape == "nested":
            for directory in ("tests", "solution"):
                (task / directory / "cycle").symlink_to(".")
                (task / directory / "elsewhere").symlink_to(os.path.relpath(outside, task / directory))
        card = _readonly_card(sim, task, base)
        image = card["container_and_boundary"]["agent_image"]
        sim.require(not image["dockerfile_present"] and image["base_image"] is None, f"anatomy_link_image_{shape}")
        sim.require(card["grader_script_mechanics"]["entrypoint"] is None, f"anatomy_link_runner_{shape}")
        sim.require(card["test_suite_rigor"]["test_files"] == [], f"anatomy_link_tests_{shape}")
        before = _snapshot(base)
        sim.require(load_package(task).files == {"instruction.md": "inside\n"}, f"anatomy_link_content_{shape}")
        sim.require(before == _snapshot(base), "anatomy_link_loader_readonly")


def _check_bytes(sim: Simulation, base: Path, marker: str) -> None:
    image = f"fixture:{marker}"
    filename = f"test_{marker}.py"
    docker = f"FROM {image}\nCOPY input /kept\n".encode()
    patch = f"diff --git a/{filename} b/{filename}\n@@ -1,3 +1,3 @@\n+assert True".encode()
    cases = (
        ("empty", b"", b""),
        ("non_utf8", docker + b"\xff", patch + b"\xff"),
        ("nul", docker + b"\x00", patch + b"\x00"),
        ("truncated", docker + b"COPY input \\", patch),
    )
    for label, recipe, diff in cases:
        task = base / label
        _write(task, {"environment/input": marker})
        (task / "tests").mkdir()
        (task / "environment/Dockerfile").write_bytes(recipe)
        (task / "tests/changes.patch").write_bytes(diff)
        card = _readonly_card(sim, task, task)
        facts = card["container_and_boundary"]["agent_image"]
        kept = label == "truncated"
        sim.require(facts["dockerfile_present"] is kept, f"anatomy_bytes_recipe_{label}")
        sim.require(facts["base_image"] == (image if kept else None), f"anatomy_bytes_image_{label}")
        sim.require(facts["copy_count"] == int(kept), f"anatomy_bytes_copy_{label}")
        reset = card["grader_script_mechanics"]["reset_list"]
        sim.require(reset["files_touched_by_hidden_patch"] == ([filename] if kept else []), f"anatomy_bytes_diff_{label}")
        sim.require(card["test_suite_rigor"]["fragment_files"] == int(kept), f"anatomy_bytes_fragment_{label}")


def _require_package(
    sim: Simulation,
    root: Path,
    index: int,
    marker: str,
    digest: str,
    seen: list[str],
) -> None:
    assert 0 <= index < _PACKAGE_SEEDS
    assert len(seen) <= index
    files = _package_files(marker, digest)
    base = root / "packages" / str(index)
    one = base / "one" / "pkg"
    two = base / "two" / "pkg"
    assert one.name == two.name == "pkg"
    _write(one, files)
    _write(two, dict(reversed(files.items())))
    first = _readonly_card(sim, one, base)
    second = _readonly_card(sim, two, base)
    assert isinstance(first, dict) and isinstance(second, dict)
    card = dumps_card(first)
    other = dumps_card(second)
    assert isinstance(card, str) and isinstance(other, str) and card
    sim.require(card == other, "anatomy_card_identical")
    reordered = json.loads(json.dumps(second), object_pairs_hook=lambda pairs: dict(reversed(pairs)))
    sim.require(json.loads(card) == reordered and dumps_card(reordered) == card, "anatomy_card_key_order")
    sim.require(first["package_digest"] == second["package_digest"], "anatomy_package_digest_identical")
    sim.require(first["task"] == "pkg" and second["task"] == "pkg", "anatomy_shared_basename")
    sim.require(digest in card, "anatomy_seed_in_card")
    sim.require(first["package_digest"] not in seen, "anatomy_seed_packages_differ")
    seen.append(first["package_digest"])
    if index == 0:
        _check_links(sim, base / "links", marker)
    if index == 1:
        _check_bytes(sim, base / "bytes", marker)


class AnatomySimulation:
    def __init__(self, sim: Simulation, root: Path) -> None:
        assert sim.step + _STEP_BUDGET <= STEP_LIMIT
        self.sim = sim
        self.root = root
        self.rng = sim.rng
        self.start_step = sim.step
        root.mkdir(parents=True, exist_ok=True)
        assert root.is_dir()

    def run(self) -> None:
        self.check_diff()
        self.check_dockerfile()
        self.check_baked()
        self.check_determinism()
        self.check_runner()
        self.sim.require(self.sim.step - self.start_step <= _STEP_BUDGET, "anatomy_step_budget")

    def check_diff(self) -> None:
        marker = _token(self.rng, 8)
        text = _diff_text(marker)
        self.sim.begin("anatomy-diff", marker=marker)
        parsed = parse_unified_diff(text)
        expected = _diff_expected(marker)
        self.sim.require(len(parsed) == len(expected), "anatomy_diff_file_count")
        for actual, wanted in zip(parsed, expected, strict=True):
            self.sim.require(actual == wanted, f"anatomy_diff_{wanted.path}")
        head, tail = text.rsplit("\n", 1)
        cut = int(marker, 16) % (len(tail) - 1) + 1
        for length in (0, cut):
            last = PatchFile("short file.txt", False, False, [{
                "start": 9, "ctx": "clipped", "patch_line": 40,
                "lines": [("+", tail[1:length], 41)] if length else [],
            }])
            self.sim.require(
                parse_unified_diff(head + "\n" + tail[:length]) == [*expected[:-1], last],
                f"anatomy_diff_eof_{length}",
            )

    def check_dockerfile(self) -> None:
        sim = self.sim
        sim.begin("anatomy-dockerfile")
        text = (
            "from scratch AS builder\n"
            "run apt-get update && \\\n    apt-get install -y curl\n"
            "\n# comment\n"
            "FROM scratch AS final\n"
            "workdir   /app\n"
            "COPY --from=builder note.txt /stage.txt\n"
            'COPY --chown=1000:1000 ["note file.txt", "final note.txt"]\n'
            "RUN cat <<'END'\nplain text\nEND\n"
            'RUN echo "two words # literal"\n'
        )
        parsed = parse_dockerfile(text)
        body_lines = [(item.line, item.op) for item in parsed if 11 <= item.line <= 12]
        if body_lines:
            sim.note(discrepancy="heredoc_body_as_instruction", expected=[], observed=body_lines)
            sim.require(
                all(pair in ((11, "PLAIN"), (12, "END")) for pair in body_lines),
                "anatomy_heredoc_no_other_instructions",
            )
        sim.require(
            [(item.line, item.op) for item in parsed if not 11 <= item.line <= 12]
            == [(1, "FROM"), (2, "RUN"), (6, "FROM"), (7, "WORKDIR"), (8, "COPY"), (9, "COPY"), (10, "RUN"), (13, "RUN")],
            "anatomy_dockerfile_source_lines",
        )
        args = {item.line: item.args for item in parsed}
        sim.require(
            (args[1], args[2], args[6], args[7], args[8], args[9], args[13]) == (
                "scratch AS builder", _JOINED_ARGS, "scratch AS final", "/app", "--from=builder note.txt /stage.txt",
                '--chown=1000:1000 ["note file.txt", "final note.txt"]', 'echo "two words # literal"',
            ) and args[10].startswith("cat <<'END'"),
            "anatomy_dockerfile_operands",
        )
        context = ["environment/note.txt", "environment/note file.txt"]
        expected = {"/app/final note.txt": ("environment/note file.txt", 9)}
        sim.require(baked_files(parsed, context) == expected, "anatomy_dockerfile_baked")

    def check_runner(self) -> None:
        rng = self.rng
        forms = list(_RUNNER_FORMS)
        rng.shuffle(forms)
        name = rng.choice(_RUNNER_DIRS)
        visible, hidden = _runner_baked(rng, name)
        baked = [*visible, *hidden]
        rng.shuffle(baked)
        self.sim.begin("anatomy-runner", name=name, forms=",".join(forms))
        for form in forms:
            operand, is_hidden = _runner_operand(form, name)
            line = f"{rng.choice(_RUNNER_COMMANDS)} {operand}{rng.choice(_RUNNER_FLAGS)}"
            expected = hidden if is_hidden else visible
            assert expected and set(expected) <= set(baked)
            self.sim.require(_is_executed_from_image(line, baked) == expected, f"anatomy_runner_{form}")
        file = visible[0].removeprefix("/app/")
        for label, script, wanted in (
            ("not_run", "", []),
            ("external", "pytest /tests/test_external.py", []),
            ("value_flag", f"pytest -k {name} missing/", []),
            ("quoted", f'pytest --tb short "./{name}/"', visible),
            ("file", f"pytest {file}", visible[:1]),
            ("repeated", f"pytest {name}\npytest {name}\npytest .{name}", sorted(baked)),
        ):
            self.sim.require(_is_executed_from_image(script, baked) == wanted, f"anatomy_runner_{label}")

    def check_baked(self) -> None:
        cases = _baked_cases()
        assert len(cases) == _BAKED_CASES
        for index, (label, instructions, env_paths, expected) in enumerate(cases):
            assert index < _BAKED_CASES
            assert label
            self.sim.begin("anatomy-baked", case=label)
            self.sim.require(baked_files(instructions, env_paths) == expected, f"anatomy_baked_{label}")

    def check_determinism(self) -> None:
        seen: list[str] = []
        for index in range(_PACKAGE_SEEDS):
            assert index < _PACKAGE_SEEDS
            marker = _token(self.rng, 12)
            digest = _token(self.rng, 64)
            self.sim.begin("anatomy-package", index=index, marker=marker)
            _require_package(self.sim, self.root, index, marker, digest, seen)
        assert len(seen) == _PACKAGE_SEEDS
