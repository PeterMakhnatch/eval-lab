from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from random import Random

from evallab.sim.engine import STEP_LIMIT, Simulation
from evallab.verifier_mutation import (
    MAX_FILE_BYTES,
    Mutant,
    generate_mutants,
    language_of,
    select_mutants,
)

_FILE_COUNT = 6
_LANGUAGES = ("python", "c-family", "json")
_PY_NAMES = ("values", "items", "scores", "marks", "numbers", "readings")
_JS_NAMES = ("items", "values", "rows", "entries", "samples", "records")
_JSON_LABELS = ("ok", "check", "verifier")
_JSON_FLAGS = ("alpha", "beta", "gamma", "delta")


@dataclass(frozen=True, slots=True)
class Snippet:
    path: str
    oracle: bytes
    base: bytes | None


def _python_oracle(rng: Random, index: int) -> str:
    name = _PY_NAMES[index]
    threshold = rng.randrange(1, 20)
    equal_to = rng.randrange(1, 20)
    step = rng.randrange(1, 5)
    cap = rng.randrange(1, 30)
    floor = rng.randrange(0, 10)
    start = rng.choice(("True", "False"))
    lines = [
        f"def check_{index}({name}):",
        "    total = 0",
        f"    allowed = {start}",
        f"    for value in {name}:",
        f"        if value < {threshold} and allowed:",
        f"            total = total + {step}",
        f"        elif value == {equal_to}:",
        "            allowed = not allowed",
        "        else:",
        "            total = total - 1",
        f"    result = min(total, {cap})",
        f"    return result > {floor} or allowed",
        "",
    ]
    return "\n".join(lines)


def _js_oracle(rng: Random, index: int) -> str:
    name = _JS_NAMES[index]
    threshold = rng.randrange(1, 20)
    equal_to = rng.randrange(1, 20)
    step = rng.randrange(1, 5)
    cap = rng.randrange(1, 30)
    floor = rng.randrange(0, 10)
    start = rng.choice(("true", "false"))
    lines = [
        f"function check_{index}({name}) {{",
        "  let total = 0;",
        f"  const allowed = {start};",
        f"  for (const value of {name}) {{",
        f"    if (value < {threshold} && allowed) {{",
        f"      total = total + {step};",
        f"    }} else if (value === {equal_to}) {{",
        "      allowed = !allowed;",
        "    }",
        "  }",
        f"  const result = Math.min(total, {cap});",
        f"  return result > {floor} || allowed;",
        "}",
        "",
    ]
    return "\n".join(lines)


def _json_texts(rng: Random, index: int) -> tuple[str, str]:
    body = {
        "passed": rng.choice((True, False)),
        "count": rng.randrange(0, 20),
        "ratio": rng.choice((0.5, 1.5, 2.25)),
        "label": rng.choice(_JSON_LABELS),
        "flags": [rng.choice(_JSON_FLAGS), rng.choice(_JSON_FLAGS)],
        "limits": {"max": rng.randrange(1, 10)},
    }
    oracle = json.dumps({f"check_{index}": body}, indent=2) + "\n"
    changed = dict(body)
    changed["count"] = body["count"] + 1
    base = json.dumps({f"check_{index}": changed}, indent=2) + "\n"
    return oracle, base


def _snippet(rng: Random, index: int, language: str) -> Snippet:
    with_base = rng.random() < 0.5
    if language == "python":
        oracle, path = _python_oracle(rng, index), f"tests/check_{index}.py"
        base = oracle.replace(" and allowed:", " or allowed:", 1)
    elif language == "c-family":
        oracle, path = _js_oracle(rng, index), f"tests/check_{index}.js"
        base = oracle.replace("&& allowed", "|| allowed", 1)
    else:
        oracle, base = _json_texts(rng, index)
        path = f"tests/check_{index}.json"
    oracle_bytes = oracle.encode("utf-8")
    assert len(oracle_bytes) <= MAX_FILE_BYTES
    if not with_base:
        return Snippet(path, oracle_bytes, None)
    base_bytes = base.encode("utf-8")
    assert base_bytes != oracle_bytes
    assert len(base_bytes) <= MAX_FILE_BYTES
    return Snippet(path, oracle_bytes, base_bytes)


def generated_files(rng: Random) -> list[Snippet]:
    languages = list(_LANGUAGES) * 2
    rng.shuffle(languages)
    assert len(languages) == _FILE_COUNT
    snippets = [_snippet(rng, index, language) for index, language in enumerate(languages)]
    assert {language_of(snippet.path) for snippet in snippets} == set(_LANGUAGES)
    return snippets


def _expected_id(path: str, operator: str, mutated: bytes) -> str:
    digest = hashlib.sha256(f"{path}\0{operator}\0".encode() + mutated).hexdigest()
    return digest[:10]


def _compiles(mutated: bytes) -> bool:
    try:
        compile(mutated, "<mutant>", "exec", dont_inherit=True)
    except (SyntaxError, ValueError):
        return False
    return True


def _boundary_oracle(extra: int = 0) -> bytes:
    prefix = b"value = 1\n"
    assert extra in (0, 1)
    return prefix + b"#" * (MAX_FILE_BYTES - len(prefix) + extra)


def _malformed_inputs() -> tuple[tuple[str, bytes], ...]:
    return (
        ("empty.py", b""),
        ("empty.js", b""),
        ("empty.json", b""),
        ("binary.py", b"\x00\x01\x02\x03"),
        ("binary.js", b"\x00\x01\x02\x03"),
        ("binary.json", b"\x00\x01\x02\x03"),
        ("nul.py", b"value = 1\x00\n"),
        ("nul.js", b"const value = 1;\x00"),
        ("nul.json", b'{"value": 1}\x00'),
        ("non-utf8.py", b"value = \xff\n"),
        ("non-utf8.js", b"const value = \xff;"),
        ("non-utf8.json", b'{"value": "\xff"}'),
        ("invalid.py", b"def broken(:\n"),
        ("invalid.js", b"function broken( {\n"),
        ("invalid.json", b'{"ok": true,}\n'),
    )


def _decoy_inputs() -> tuple[tuple[Snippet, bytes], ...]:
    python_prefix = b'text = "left < right and True"\n# left < right and True\n'
    javascript_prefix = (
        b'const text = "left < right && true";\n'
        b"// left < right && true\n"
        b"/* left < right && true */\n"
    )
    return (
        (Snippet("decoy.py", python_prefix + b"ready = True\n", None), python_prefix),
        (
            Snippet("decoy.js", javascript_prefix + b"const ready = true;\n", None),
            javascript_prefix,
        ),
    )


def _uppercase_inputs() -> tuple[tuple[str, bytes, str], ...]:
    return (
        ("CHECK.PY", b"ready = True\n", "python"),
        ("CHECK.JS", b"const ready = true;\n", "c-family"),
        ("CHECK.JSON", b'{"ok": true}\n', "json"),
    )


def _ids(mutants: list[tuple[Mutant, bytes]]) -> list[str]:
    return [mutant.id for mutant, _ in mutants]


class MutationSimulation:
    def __init__(self, sim: Simulation) -> None:
        assert sim.step <= STEP_LIMIT
        self.sim = sim

    def run(self) -> None:
        snippets = generated_files(self.sim.rng)
        generated = self.generate(snippets)
        self.select(snippets, generated)

    def generate(self, snippets: list[Snippet]) -> list[list[tuple[Mutant, bytes]]]:
        sim = self.sim
        sim.begin(
            "verifier-mutation-generate",
            files=len(snippets),
            with_base=sum(1 for snippet in snippets if snippet.base is not None),
        )
        generated: list[list[tuple[Mutant, bytes]]] = []
        for snippet in snippets:
            mutants = generate_mutants(snippet.path, snippet.oracle, snippet.base)
            sim.note(
                file=snippet.path,
                mutants=len(mutants),
                operators=sorted({mutant.operator for mutant, _ in mutants}),
            )
            sim.require(len(mutants) > 0, "mutation_mutants_present")
            self.check_mutants(snippet, mutants)
            repeat = generate_mutants(snippet.path, snippet.oracle, snippet.base)
            sim.require(_ids(repeat) == _ids(mutants), "mutation_repeat_ids")
            generated.append(mutants)
        self.check_generation_adversarial(snippets, generated)
        return generated

    def check_generation_adversarial(
        self, snippets: list[Snippet], generated: list[list[tuple[Mutant, bytes]]]
    ) -> None:
        self.check_boundaries()
        self.check_malformed()
        self.check_decoys()
        self.check_uppercase_and_unknown()
        before = [(snippet.path, snippet.oracle, snippet.base) for snippet in snippets]
        replayed: dict[str, list[str]] = {}
        for snippet in reversed(snippets):
            mutants = generate_mutants(snippet.path, snippet.oracle, snippet.base)
            replayed[snippet.path] = _ids(mutants)
        expected = {
            snippet.path: _ids(mutants)
            for snippet, mutants in zip(snippets, generated, strict=True)
        }
        self.sim.require(replayed == expected, "mutation_generation_file_order_deterministic")
        after = [(snippet.path, snippet.oracle, snippet.base) for snippet in snippets]
        self.sim.require(after == before, "mutation_generation_inputs_immutable")

    def check_boundaries(self) -> None:
        sim = self.sim
        exact = _boundary_oracle()
        oversize = _boundary_oracle(1)
        assert len(exact) == MAX_FILE_BYTES
        assert len(oversize) == MAX_FILE_BYTES + 1
        snippet = Snippet("boundary.py", exact, None)
        mutants = generate_mutants(snippet.path, exact)
        sim.require(len(mutants) > 0, "mutation_exact_limit_present")
        self.check_mutants(snippet, mutants)
        sim.require(
            all(len(mutated) == MAX_FILE_BYTES for _, mutated in mutants),
            "mutation_exact_limit_not_truncated",
        )
        sim.require(
            generate_mutants("boundary.py", oversize) == [],
            "mutation_oversize_empty",
        )
        without_base = _ids(generate_mutants("boundary.py", exact))
        with_oversize_base = _ids(generate_mutants("boundary.py", exact, oversize))
        sim.require(with_oversize_base == without_base, "mutation_oversize_base_ignored")

    def check_malformed(self) -> None:
        for path, payload in _malformed_inputs():
            self.sim.note(malformed=path, bytes=len(payload))
            self.sim.require(
                generate_mutants(path, payload) == [],
                "mutation_malformed_empty",
            )

    def check_decoys(self) -> None:
        for snippet, prefix in _decoy_inputs():
            mutants = generate_mutants(snippet.path, snippet.oracle)
            self.sim.require(len(mutants) > 0, "mutation_decoy_real_code_mutated")
            self.check_mutants(snippet, mutants)
            self.sim.require(
                all(mutated.startswith(prefix) for _, mutated in mutants),
                "mutation_decoy_strings_comments_untouched",
            )

    def check_uppercase_and_unknown(self) -> None:
        sim = self.sim
        for path, oracle, language in _uppercase_inputs():
            sim.require(language_of(path) == language, "mutation_uppercase_language")
            snippet = Snippet(path, oracle, None)
            mutants = generate_mutants(path, oracle)
            sim.require(len(mutants) > 0, "mutation_uppercase_mutants_present")
            self.check_mutants(snippet, mutants)
        sim.require(language_of("package.json") is None, "mutation_manifest_excluded")
        sim.require(language_of("verifier.txt") is None, "mutation_unknown_language")
        sim.require(
            generate_mutants("verifier.txt", b"print(1)\n") == [],
            "mutation_unknown_language_empty",
        )

    def check_mutants(self, snippet: Snippet, mutants: list[tuple[Mutant, bytes]]) -> None:
        sim = self.sim
        seen: set[str] = set()
        for mutant, mutated in mutants:
            sim.require(mutant.file == snippet.path, "mutation_file_identity")
            sim.require(mutated != snippet.oracle, "mutation_bytes_differ")
            sim.require(
                hashlib.sha256(mutated).hexdigest() == mutant.mutated_sha256,
                "mutation_sha256_matches",
            )
            sim.require(
                _expected_id(snippet.path, mutant.operator, mutated) == mutant.id,
                "mutation_id_matches",
            )
            if snippet.path.lower().endswith(".py"):
                sim.require(_compiles(mutated), "mutation_python_compiles")
            sim.require(mutant.id not in seen, "mutation_ids_unique")
            seen.add(mutant.id)

    def select(self, snippets: list[Snippet], generated: list[list[tuple[Mutant, bytes]]]) -> None:
        sim = self.sim
        combined = [mutant for mutants in generated for mutant, _ in mutants]
        original_ids = [mutant.id for mutant in combined]
        seed = f"verifier-mutation-{sim.seed}"
        sim.begin(
            "verifier-mutation-select",
            mutants=len(combined),
            files=len(snippets),
            limit=len(snippets),
        )
        for limit in (0, 1, 2, len(snippets), len(combined) + 3):
            chosen = select_mutants(combined, limit=limit, seed=seed)
            sim.note(limit=limit, chosen=len(chosen))
            sim.require(len(chosen) <= limit, "mutation_selection_within_limit")
            sim.require(len(chosen) == min(limit, len(combined)), "mutation_selection_fills")
            sim.require(
                len({mutant.id for mutant in chosen}) == len(chosen),
                "mutation_selection_unique",
            )
            if limit == 0:
                sim.require(chosen == [], "mutation_selection_empty_zero")
            repeat = select_mutants(combined, limit=limit, seed=seed)
            sim.require(
                [mutant.id for mutant in repeat] == [mutant.id for mutant in chosen],
                "mutation_selection_deterministic",
            )
        chosen = select_mutants(combined, limit=len(snippets), seed=seed)
        sim.require(
            {mutant.file for mutant in chosen} == {snippet.path for snippet in snippets},
            "mutation_selection_one_per_file",
        )
        self.check_selection_permutations(combined, seed)
        sim.require(
            [mutant.id for mutant in combined] == original_ids,
            "mutation_selection_input_immutable",
        )

    def check_selection_permutations(self, combined: list[Mutant], seed: str) -> None:
        limit = len(combined) + 3
        expected = select_mutants(combined, limit=limit, seed=seed)
        expected_ids = [mutant.id for mutant in expected]
        permutations = (
            list(reversed(combined)),
            combined[1:] + combined[:1],
            sorted(combined, key=lambda mutant: (mutant.file, mutant.id)),
        )
        for permutation in permutations:
            before = [mutant.id for mutant in permutation]
            chosen = select_mutants(permutation, limit=limit, seed=seed)
            self.sim.require(
                [mutant.id for mutant in chosen] == expected_ids,
                "mutation_selection_file_order_deterministic",
            )
            self.sim.require(
                [mutant.id for mutant in permutation] == before,
                "mutation_selection_permutation_immutable",
            )
