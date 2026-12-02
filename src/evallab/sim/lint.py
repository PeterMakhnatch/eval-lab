from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from random import Random

from evallab.package_anatomy import analyze_package, render_text
from evallab.sim.engine import STEP_LIMIT, Simulation
from evallab.task_lint import discover_tasks, lint_task
from evallab.tasks_parser import _tasks_anatomy_command, _tasks_lint_command

_HEX = "0123456789abcdef"
_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_FIXED_CODES = (
    "unpinned-image",
    "unpinned-clone",
    "unpinned-python-dependency",
    "verifier-network-download",
)
_EXTRA_CODES = (
    "verifier-isolation",
    "controls-declare-expectation",
    "artifacts-declared",
    "solution-present",
)
_SAFETY_CODES = (
    "artifacts-instructed",
    "artifacts-verified",
    "verifier-reads-undeclared",
    "artifact-overwrites-verifier",
    "verifier-executes-artifact",
    "verifier-installs-agent-dependencies",
    "verifier-runtime-install",
    "dropped-uid-reward-write",
)
_SAFETY_PER_SEED = 3
_TASK = 'artifacts = ["/app/out.txt"]\n\n[verifier]\nenvironment_mode = "separate"\n'
_SOLUTION = "#!/bin/sh\nset -eu\nprintf '%s\\n' ok > /app/out.txt\n"
_TESTS = "#!/bin/sh\nset -eu\ncat /app/out.txt\n"
_REWARD_TASK = (
    'artifacts = ["/app/out.txt", "/logs/verifier/reward.txt"]\n'
    '\n[verifier]\nenvironment_mode = "separate"\n'
)
_REWARD_INSTRUCTION = (
    "Write the final answer to /app/out.txt and the reward to /logs/verifier/reward.txt\n"
)
_DROPPED_UID_TESTS = (
    "#!/bin/sh\nset -eu\ncat /app/out.txt\n"
    "chmod 700 /logs/verifier\n"
    "setpriv --reuid nobody --regid nogroup --clear-groups /tests/run.sh\n"
    "printf '%s\\n' 1 > /logs/verifier/reward.txt\n"
)
_PARSE_CODES = (
    "task-toml-parses",
    "sources-parse",
    "dockerfile-copy-parses",
    "hidden-inputs-not-baked",
)
_INVALID_MANIFEST = 'artifacts = ["/app/out.txt"\n'
_BAD_COPY = "COPY \\\n  /app/out.txt\n"
_HIDDEN_COPY = "COPY \\\n  tests/ /app/tests/\n"
_UNPINNED_TASK = "FROM python:3.12-slim\n"
_DYNAMIC_TASK = "ARG BASE=python:3.12-slim\nFROM ${BASE} AS build\nFROM build\n"
_STEP_BUDGET = 19
_BAD_SOURCES = {
    "shell": ("solution/broken.sh", '#!/bin/sh\nif [ -n "$x" ; then\n'),
    "python": ("solution/broken.py", "def broken(:\n    return\n"),
    "json": ("tests/broken.json", "{\n"),
}
_WRAPPERS = (
    "timeout 60 {}",
    "nice -n 5 {}",
    "stdbuf -oL {}",
    'bash -c "{}"',
    'sh -c "{}"',
    "`{}`",
    'bash -ec "{}"',
    'bash -lc "{}"',
    'sh -xc "{}"',
    'eval "{}"',
    "setsid {}",
    'su -c "{}"',
    "<<EOF\n{}\nEOF",
)


def _image(digest: str) -> str:
    return (
        f"FROM python:3.12-slim@sha256:{digest} AS build\n"
        "ARG LABEL=example\n"
        "RUN printf '%s' \"$LABEL\" > /tmp/solution-notes\n"
        "FROM build AS report\n"
        "COPY --from=build \\\n  /tmp/solution-notes /usr/share/tests-notes\n"
    )


def _package_files(digest: str) -> dict[str, str]:
    return {
        "task.toml": _TASK,
        "instruction.md": "Write the final answer to /app/out.txt\n",
        "solution/solve.sh": _SOLUTION,
        "environment/Dockerfile": _image(digest),
        "tests/test.sh": _TESTS,
    }


def _wrapper(seed: int) -> Callable[[str], str]:
    return _WRAPPERS[seed % len(_WRAPPERS)].format


def _defects(
    digest: str, wrap: Callable[[str], str]
) -> dict[str, tuple[dict[str, str], tuple[str, ...]]]:
    image = _image(digest)
    setpriv = "setpriv --reuid nobody --regid nogroup --clear-groups /tests/run.sh"
    return {
        "unpinned-image": ({"environment/Dockerfile": _DYNAMIC_TASK}, ()),
        "unpinned-clone": (
            {
                "environment/Dockerfile": image
                + "RUN "
                + wrap("git clone https://example.invalid/tools.git")
                + "\n"
            },
            (),
        ),
        "unpinned-python-dependency": (
            {"environment/Dockerfile": image + "RUN " + wrap("pip install httpx") + "\n"},
            (),
        ),
        "verifier-network-download": (
            {
                "tests/test.sh": _TESTS
                + wrap("curl -fsSL -o /tmp/payload https://example.invalid/payload")
                + "\n"
            },
            (),
        ),
        "verifier-isolation": ({"task.toml": 'artifacts = ["/app/out.txt"]\n'}, ()),
        "controls-declare-expectation": (
            {"controls/probe.sh": "#!/bin/sh\nset -eu\nprintf '%s\\n' ok\n"},
            (),
        ),
        "artifacts-declared": ({"task.toml": '[verifier]\nenvironment_mode = "separate"\n'}, ()),
        "solution-present": ({}, ("solution/solve.sh",)),
        "artifacts-instructed": ({"instruction.md": "Write the final answer.\n"}, ()),
        "artifacts-verified": (
            {"tests/test.sh": "#!/bin/sh\nset -eu\nprintf '%s\\n' ok\n"},
            (),
        ),
        "verifier-reads-undeclared": ({"tests/test.sh": _TESTS + "cat /app/other.txt\n"}, ()),
        "artifact-overwrites-verifier": (
            {
                "task.toml": _REWARD_TASK,
                "instruction.md": _REWARD_INSTRUCTION,
                "tests/test.sh": _TESTS + "cat /logs/verifier/reward.txt\n",
            },
            (),
        ),
        "verifier-executes-artifact": (
            {"tests/test.sh": "#!/bin/sh\nset -eu\n" + wrap("sh /app/out.txt") + "\n"},
            (),
        ),
        "verifier-installs-agent-dependencies": (
            {"tests/test.sh": _TESTS + wrap("xargs -a /app/out.txt pip install") + "\n"},
            (),
        ),
        "verifier-runtime-install": (
            {"tests/test.sh": _TESTS + wrap("apt-get update") + "\n"},
            (),
        ),
        "dropped-uid-reward-write": (
            {"tests/test.sh": _DROPPED_UID_TESTS.replace(setpriv, wrap(setpriv))},
            (),
        ),
    }


def _parse_defects(source: str) -> dict[str, dict[str, str]]:
    relative, text = _BAD_SOURCES[source]
    return {
        "task-toml-parses": {"task.toml": _INVALID_MANIFEST},
        "sources-parse": {relative: text},
        "dockerfile-copy-parses": {"environment/Dockerfile": _BAD_COPY},
        "hidden-inputs-not-baked": {"environment/Dockerfile": _HIDDEN_COPY},
    }


def _combine(changes: list[dict[str, str]]) -> dict[str, str]:
    combined: dict[str, str] = {}
    for group in changes:
        for relative, text in group.items():
            assert relative == "environment/Dockerfile" or relative not in combined
            combined[relative] = combined.get(relative, "") + text
    return combined


def _clean_distractors(digest: str, wrap: Callable[[str], str]) -> dict[str, dict[str, str]]:
    image = _image(digest)
    return {
        "pinned-installs": {
            "environment/Dockerfile": image
            + "RUN "
            + wrap("pip install requests==2.32.3")
            + "\n"
            + "RUN "
            + wrap(f"git clone https://example.invalid/tools.git {_COMMIT}")
            + "\n"
        },
        "checksummed-download": {
            "tests/test.sh": _TESTS
            + "curl -fsSL -o /tmp/payload https://example.invalid/payload\n"
            + "sha256sum -c /tmp/checksums\n"
        },
        "declared-control": {
            "controls/probe.sh": "#!/bin/sh\n# expect: 0\nset -eu\nprintf '%s\\n' ok\n"
        },
    }


class LintSimulation:
    def __init__(self, sim: Simulation, root: Path) -> None:
        assert sim.step + _STEP_BUDGET <= STEP_LIMIT
        self.sim = sim
        self.root = root

    def safety_codes(self) -> list[str]:
        start = self.sim.seed % len(_SAFETY_CODES)
        return [
            _SAFETY_CODES[(start + offset) % len(_SAFETY_CODES)]
            for offset in range(_SAFETY_PER_SEED)
        ]

    def run(self) -> None:
        start = self.sim.step
        rng = self.sim.rng
        digest = "".join(rng.choice(_HEX) for _ in range(64))
        codes = [*_FIXED_CODES, *rng.sample(_EXTRA_CODES, 2), *self.safety_codes()]
        rng.shuffle(codes)
        wrap = _wrapper(self.sim.seed)
        defects = _defects(digest, wrap)
        assert set(codes) <= defects.keys()
        base = _package_files(digest)
        for index, code in enumerate(codes):
            changes, dropped = defects[code]
            package = self.write(f"defect-{index}", {**base, **changes}, dropped)
            self.check(package, (code,), "task_lint_reports_injected_code", code=code)
        self.parse_group(base, rng)
        self.malformed(base)
        distractors = _clean_distractors(digest, wrap)
        chosen = rng.sample(sorted(distractors), 2)
        noisy = {**base, **{k: v for name in chosen for k, v in distractors[name].items()}}
        noisy = {k: v.replace("/app/out.txt", "/tests-output/result.txt") for k, v in noisy.items()}
        noisy["tests/test.sh"] += (
            "test -s /tests-output/result.txt\ncommand -v pip\ncommand -v curl\n"
        )
        noisy["tests/examples.json"] = json.dumps(
            {"shell": "if [", "python": "def unfinished(", "copy": "COPY tests/"}
        )
        noisy["controls/readme.txt"] = "Notes, not a shell control.\n"
        clean = self.write("clean-plain", base)
        self.check(clean, (), "task_lint_clean_package", variant="plain")
        control = self.write("clean-distractors", noisy)
        self.check(control, (), "task_lint_clean_package", variant="distractors")
        self.discovery()
        self.links(base)
        self.anatomy()
        self.cli(base, clean)
        self.sim.require(0 < self.sim.step - start <= _STEP_BUDGET, "task_lint_step_budget")

    def parse_group(self, base: dict[str, str], rng: Random) -> None:
        source = rng.choice(sorted(_BAD_SOURCES))
        defect_map = _parse_defects(source)
        assert set(defect_map) == set(_PARSE_CODES)
        pair = rng.sample(list(_PARSE_CODES), 2)
        if rng.random() < 0.5:
            pair.reverse()
        docker = "environment/Dockerfile"
        for codes in [*((code,) for code in _PARSE_CODES), tuple(pair)]:
            changes = _combine([defect_map[code] for code in codes])
            if docker in changes:
                changes[docker] = base[docker] + changes[docker]
            name, kind = (codes[0], "code") if len(codes) == 1 else ("pair", "pair")
            package = self.write(f"parse-{name}", {**base, **changes})
            self.check(package, codes, f"task_lint_parse_{kind}_injected", codes=codes)

    def malformed(self, base: dict[str, str]) -> None:
        sim = self.sim
        faults = ("non-utf8", "nul", "empty", "truncated")
        manifest, docker, script = "task.toml", "environment/Dockerfile", "tests/test_input.py"
        paths = (manifest, docker, script)
        image = base[docker].encode()
        cases = (
            (_TASK.encode() + b"\xff", _TASK.encode() + b"\x00", b"", _INVALID_MANIFEST.encode()),
            (image + b"\xff", image + b'COPY ["a\x00b","/out"]\n', b"", image + b"COPY src \\"),
            (b"value = \xff", b"value = \x00", b"", b"def test_read("),
        )
        indices = [(sim.seed // 4**i) % 4 for i in range(len(paths))]
        changes = {p: row[i] for p, row, i in zip(paths, cases, indices, strict=True)}
        kinds = {p: faults[i] for p, i in zip(paths, indices, strict=True)}
        package = self.write("malformed", {**base, **changes})
        before = self.snapshot(package)
        sim.note(malformed=kinds)
        findings = lint_task(package)
        found = sorted((Path(f.path).relative_to(package).as_posix(), f.rule, f.severity)
                       for f in findings)
        expected = [(manifest, "verifier-isolation", "warning")] if kinds[manifest] == "empty" else [
            (manifest, "task-toml-parses", "error")
        ]
        for path, rule in ((docker, "dockerfile-copy-parses"), (script, "sources-parse")):
            if kinds[path] != "empty":
                expected.append((path, rule, "error"))
        sim.note(found=found)
        sim.require(found == sorted(expected), "task_lint_malformed_diagnostics")
        code, text = self.invoke([package], json_output=True)
        status = int(any(severity == "error" for _, _, severity in expected))
        sim.require(code == status and json.loads(text) == [asdict(f) for f in findings],
                    "task_lint_malformed_cli")
        code, text, stderr = self.invoke_anatomy([package], None, None, json_output=True)
        sim.require(code == 0 and not stderr, "tasks_anatomy_malformed_status")
        (card,) = json.loads(text)
        boundary = card["container_and_boundary"]
        modes = [(row["file"], row["mode"]) for row in card["test_suite_rigor"]["test_files"]]
        expected_modes = {"empty": [(script, "ast")], "truncated": [(script, "regex")]}
        sim.require(
            boundary["layout"] == "single_container"
            and boundary["agent_image"]["dockerfile_present"] == (kinds[docker] == "truncated")
            and modes == expected_modes.get(kinds[script], []),
            "tasks_anatomy_malformed_inputs",
        )
        sim.require(self.snapshot(package) == before, "task_lint_malformed_inputs_unchanged")

    def links(self, base: dict[str, str]) -> None:
        suite = self.root / "links"
        package = self.write("links/collection/task", base)
        paths = ("task.toml", "environment/Dockerfile", "tests", "solution")
        index = self.sim.seed % len(paths)
        link = package / paths[index]
        peer = suite / "peer"
        link.rename(peer)
        sim = self.sim
        outside = os.path.relpath(peer, link.parent)
        for kind, target in (("outside-package", outside), ("self-loop", link.name)):
            link.symlink_to(target)
            before = self.snapshot(suite)
            sim.note(link=paths[index], kind=kind)
            absent = kind == "self-loop" and index == 0
            tasks = discover_tasks([package.parent])
            sim.require(tasks == ([] if absent else [package]), "task_lint_link_discovery")
            findings = lint_task(package)
            rules = sorted(f.rule for f in findings)
            sim.note(found=rules)
            if kind == "self-loop":
                expected = (["task-toml-parses"], [], ["artifacts-verified"], ["solution-present"])
                sim.require(rules == expected[index], "task_lint_loop_unavailable")
            rows = [] if absent else [asdict(f) for f in findings]
            code, text = self.invoke([package.parent], json_output=True)
            status = int(any(r["severity"] == "error" for r in rows))
            sim.require(json.loads(text) == rows and code == status, "task_lint_link_cli")
            code, text, stderr = self.invoke_anatomy([package.parent], None, None, json_output=True)
            sim.require(code == 0 and not stderr, "tasks_anatomy_link_status")
            cards = json.loads(text)
            names = [card["task"] for card in cards]
            sim.require(names == [task.name for task in tasks], "tasks_anatomy_link_discovery")
            if not absent:
                boundary = cards[0]["container_and_boundary"]
                files = boundary["package_files"]
                seen = (boundary["layout"] == "separate_verifier",
                        boundary["agent_image"]["dockerfile_present"],
                        files["tests"] == 1, files["solution_dir_present"])
                visible = tuple(i != index for i in range(len(paths)))
                sim.require(seen == visible, "tasks_anatomy_link_contents_excluded")
            sim.require(self.snapshot(suite) == before, "task_lint_links_and_peer_unchanged")
            link.unlink()

    @staticmethod
    def snapshot(root: Path) -> dict[Path, tuple[object, ...]]:
        pending = [root]
        entries: dict[Path, tuple[object, ...]] = {}
        while pending:
            assert len(pending) + len(entries) <= 256
            path = pending.pop()
            info = path.lstat()
            data: str | bytes | None = None
            if stat.S_ISDIR(info.st_mode):
                pending.extend(path.iterdir())
            elif stat.S_ISLNK(info.st_mode):
                data = os.readlink(path)
            else:
                assert stat.S_ISREG(info.st_mode) and info.st_size <= 65536
                data = path.read_bytes()
            entries[path.relative_to(root)] = (
                info.st_mode, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, data,
            )
        return entries

    def discovery(self) -> None:
        names = ("alpha", "alpha/nested", "beta/gamma", "beta/gamma/deeper", ".hidden")
        start = self.sim.seed % len(names)
        first = names[start:] + names[:start]
        self.sim.begin("lint-discovery")
        for index, order in enumerate((first, first[::-1])):
            collection = self.root / f"discovery-{index}"
            for relative in order:
                self.write(f"{collection.name}/{relative}", {"task.toml": _TASK})
            before = self.snapshot(collection)
            roots = [collection / "beta", collection, collection, collection / "alpha"]
            for paths in ([collection], roots, roots[::-1]):
                found = [p.relative_to(collection).as_posix() for p in discover_tasks(paths)]
                self.sim.note(order=order, found=found)
                self.sim.require(found == ["alpha", "beta/gamma"], "task_lint_discovery_sorted_packages")
            self.sim.require(self.snapshot(collection) == before, "task_lint_discovery_inputs_unchanged")

    def anatomy(self) -> None:
        collection = self.root / "anatomy"
        for relative in ("alpha", "alpha/nested", "beta/gamma", "beta/gamma/deeper", ".hidden"):
            manifest = collection / relative / "task.toml"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(_TASK, encoding="utf-8")
        instruction = collection / "gamma-only" / "instruction.md"
        instruction.parent.mkdir(parents=True, exist_ok=True)
        instruction.write_text("not a package\n", encoding="utf-8")
        (collection / "empty-dir").mkdir()
        (collection / "stray.txt").write_text("stray\n", encoding="utf-8")
        before = self.snapshot(collection)
        out = self.root / "anatomy.jsonl"
        sim = self.sim
        sim.begin("tasks-anatomy", root=collection.name)
        code, stdout, stderr = self.invoke_anatomy([collection], None, out)
        text = out.read_text(encoding="utf-8")
        lines = text.splitlines()
        cards = [json.loads(line) for line in lines]
        relative = [task.relative_to(collection).as_posix() for task in discover_tasks([collection])]
        tasks = [card["task"] for card in cards]
        compact = text == "".join(f"{line}\n" for line in lines) and all(
            json.dumps(card, sort_keys=True, separators=(",", ":"), ensure_ascii=False) == line
            for card, line in zip(cards, lines, strict=True)
        )
        sim.note(tasks=tasks, relative=relative)
        sim.require(
            code == 0
            and stderr == ""
            and compact
            and relative == ["alpha", "beta/gamma"]
            and tasks == [Path(item).name for item in relative],
            "tasks_anatomy_discovery_matches_lint",
        )
        api = [analyze_package(collection / path) for path in relative]
        rendered = "".join(render_text(card) + "\n" for card in api)
        sim.require(cards == api and stdout == rendered, "tasks_anatomy_text_api_parity")
        inputs = [collection / "beta", collection, collection]
        code, text, stderr = self.invoke_anatomy(inputs, None, None, json_output=True)
        sim.require(code == 0 and not stderr and json.loads(text) == api,
                    "tasks_anatomy_json_api_parity")
        missing = self.root / "anatomy-missing.jsonl"
        code, stdout, stderr = self.invoke_anatomy([collection / "missing"], None, missing)
        sim.require(
            code == 2
            and stderr.startswith("refused: not a task package or collection:")
            and stdout == ""
            and not missing.exists(),
            "tasks_anatomy_missing_path_refused",
        )
        code, _stdout, stderr = self.invoke_anatomy([collection], collection / "stray.txt", None)
        sim.require(
            code == 2 and stderr.startswith("refused:") and "--reference-patch" in stderr,
            "tasks_anatomy_reference_patch_single_package",
        )
        code, _stdout, _stderr = self.invoke_anatomy([collection / "alpha"], None, None)
        sim.require(code == 0, "tasks_anatomy_single_package_exit_zero")
        sim.require(self.snapshot(collection) == before, "tasks_anatomy_inputs_unchanged")

    def cli(self, base: dict[str, str], clean: Path) -> None:
        warned = self.write("cli-warning", {**base, "environment/Dockerfile": _UNPINNED_TASK})
        broken = self.write("cli-error", {**base, "task.toml": _INVALID_MANIFEST})
        sim = self.sim
        sim.begin("lint-cli", clean=clean.name, warned=warned.name, broken=broken.name)
        packages = (clean, warned, broken)
        before = [self.snapshot(path) for path in packages]
        expected = {p: [asdict(f) for f in lint_task(p)] for p in packages}
        for paths, status, severities in (
            ([clean], 0, []), ([warned], 0, ["warning"]), ([broken], 1, ["error"]),
            ([warned, clean, broken, warned], 1, ["error", "warning"]),
        ):
            rows = [row for path in sorted(set(paths)) for row in expected[path]]
            sim.require([r["severity"] for r in rows] == severities, "task_lint_cli_severities")
            code, text = self.invoke(paths, json_output=True)
            sim.require(code == status and json.loads(text) == rows, "task_lint_cli_json_api_parity")
            code, text = self.invoke(paths[::-1])
            lines = "".join(f"{r['severity']} {r['rule']} {r['path']}: {r['message']}\n" for r in rows)
            sim.require(code == status and text == lines, "task_lint_cli_text_api_parity")
        sim.require([self.snapshot(path) for path in packages] == before, "task_lint_cli_inputs_unchanged")

    def trace_output(self, code: int, stdout: str, stderr: str) -> None:
        fields = [s.replace(str(self.root), "<packages>") for s in (stdout, stderr)]
        self.sim.note(status=code, output_sha256=sha256(json.dumps(fields).encode()).hexdigest())

    def invoke(self, paths: list[Path], json_output: bool = False) -> tuple[int, str]:
        buffer, errors = io.StringIO(), io.StringIO()
        args = argparse.Namespace(paths=paths, json=json_output)
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(errors):
            code = _tasks_lint_command(args, self.root)
        self.trace_output(code, buffer.getvalue(), errors.getvalue())
        self.sim.require(not errors.getvalue(), "task_lint_cli_no_stderr")
        return code, buffer.getvalue()

    def invoke_anatomy(
        self, paths: list[Path], reference_patch: Path | None, out: Path | None, json_output: bool = False
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        args = argparse.Namespace(
            paths=paths, reference_patch=reference_patch, out=out, json=json_output
        )
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = _tasks_anatomy_command(args, self.root)
        self.trace_output(code, stdout.getvalue(), stderr.getvalue())
        return code, stdout.getvalue(), stderr.getvalue()

    def write(
        self, name: str, files: Mapping[str, str | bytes], dropped: tuple[str, ...] = ()
    ) -> Path:
        package = self.root / name
        for relative, text in files.items():
            if relative in dropped:
                continue
            target = package / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode() if isinstance(text, str) else text)
        return package

    def check(
        self,
        package: Path,
        expected: tuple[str, ...],
        invariant: str,
        **fields: object,
    ) -> None:
        sim = self.sim
        sim.begin("lint-task", package=package.name, expected=sorted(expected), **fields)
        before = self.snapshot(package)
        found = sorted(finding.rule for finding in lint_task(package))
        sim.note(found=found)
        sim.require(found == sorted(expected), invariant)
        sim.require(self.snapshot(package) == before, "task_lint_input_unchanged")
