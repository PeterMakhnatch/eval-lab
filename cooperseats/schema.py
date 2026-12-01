from __future__ import annotations

import itertools
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

ARMS = ("bare-branch", "guarded-main", "silent", "solo")
ISOLATION_PROFILES = ("seats-shared", "strict-separate")
COOP_GATES = ("report-only", "require-both-patches", "require-per-seat-feature")
MERGE_CLASSES = ("naive_merge_ok", "union_merge_ok", "union_syntax_error", "merge_conflict", "unverified")
DATASET_NAME = "CodeConflict/cooperbench-dataset"
GIT = ("git", "-c", "core.hooksPath=/dev/null")
FIXTURE_GIT_ENV = {"GIT_AUTHOR_NAME": "Cooperseats Fixture", "GIT_AUTHOR_EMAIL": "fixture@cooperseats.invalid", "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00", "GIT_COMMITTER_NAME": "Cooperseats Fixture", "GIT_COMMITTER_EMAIL": "fixture@cooperseats.invalid", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00"}
GITHUB_DIR_FOR_REPO = {"dottxt-ai/outlines": "dottxt_ai_outlines_task", "stanfordnlp/dspy": "dspy_task", "go-chi/chi": "go_chi_task", "huggingface/datasets": "huggingface_datasets_task", "run-llama/llama_index": "llama_index_task", "openai/tiktoken": "openai_tiktoken_task", "pallets/click": "pallets_click_task", "pallets/jinja": "pallets_jinja_task", "python-pillow/Pillow": "pillow_task", "react-hook-form/react-hook-form": "react_hook_form_task", "samuelcolvin/dirty-equals": "samuelcolvin_dirty_equals_task", "typst/typst": "typst_task"}
REQUIRED_COLUMNS = ("instance_id", "repo", "base_commit", "problem_statement", "patch", "test_patch", "cooperbench_task_id", "cooperbench_feature_id")


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    feature_id: str
    problem_statement: str
    gold_patch: str
    test_patch: str


@dataclass(frozen=True, slots=True)
class PairSpec:
    repo: str
    task_id: str
    base_commit: str
    image: str
    image_digest: str | None
    dataset_revision: str
    feature_a: FeatureSpec
    feature_b: FeatureSpec
    base_files: tuple[tuple[str, str], ...] = ()

    @property
    def pair_id(self) -> str:
        repo_name = self.repo.split("/", 1)[1].replace("_", "-")
        return f"cb-{repo_name}-t{self.task_id}-f{self.feature_a.feature_id}-{self.feature_b.feature_id}".lower()


@dataclass(frozen=True, slots=True)
class BuildOptions:
    arm: str = "bare-branch"
    isolation_profile: str = "seats-shared"
    coop_gate: str = "require-both-patches"
    token_seed: str = ""
    agent_timeout_sec: float = 1800.0
    verifier_timeout_sec: float = 1800.0
    attribution_timeout_sec: float = 120.0
    solo_time_scale: float = 2.0
    claim_ttl_sec: int = 900

    def validate(self) -> None:
        import math
        if self.arm not in ARMS or self.isolation_profile not in ISOLATION_PROFILES or self.coop_gate not in COOP_GATES:
            raise ValueError("unknown arm, isolation profile, or coop gate")
        values = (self.agent_timeout_sec, self.verifier_timeout_sec, self.attribution_timeout_sec)
        if any(not math.isfinite(value) or not 0.0 < value <= 86400.0 for value in values):
            raise ValueError("timeouts must be finite and in (0, 86400]")
        if not math.isfinite(self.solo_time_scale) or not 0.0 < self.solo_time_scale <= 100.0:
            raise ValueError("solo_time_scale must be finite and in (0, 100]")
        if isinstance(self.claim_ttl_sec, bool) or not 1 <= self.claim_ttl_sec <= 900:
            raise ValueError("claim_ttl_sec must be in [1, 900]")
        if self.solo_time_scale * self.agent_timeout_sec > 86400.0:
            raise ValueError("scaled solo timeout exceeds 86400")


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    task_name: str
    pair_id: str
    arm: str
    comms_mode: str
    isolation_profile: str
    coop_gate: str
    dataset_revision: str
    base_commit: str
    image: str
    image_digest: str | None
    merge_class: str
    oracle_valid: bool | None
    fixes: tuple[str, ...]
    files: tuple[tuple[str, str], ...]
    tree_sha256: str

    def to_json(self) -> dict[str, Any]:
        result = {field: getattr(self, field) for field in self.__dataclass_fields__}
        result["fixes"] = list(self.fixes)
        result["files"] = [list(item) for item in self.files]
        return result

    @classmethod
    def from_json(cls, value: Mapping[str, Any]) -> ManifestEntry:
        try:
            data = dict(value)
            data["fixes"] = tuple(data["fixes"])
            data["files"] = tuple(tuple(item) for item in data["files"])
            entry = cls(**data)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("invalid manifest entry") from exc
        assert entry.merge_class in MERGE_CLASSES
        return entry


def _rows(path: Path) -> list[Mapping[str, Any]]:
    if path.stat().st_size > 256 * 1024 * 1024:
        raise ValueError("dataset input exceeds 256 MiB")
    text = path.read_text(encoding="utf-8")
    try:
        value = json.loads(text)
        rows = value.get("rows") if isinstance(value, dict) else value
    except json.JSONDecodeError:
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    if not isinstance(rows, list) or len(rows) > 100_000 or not all(isinstance(row, dict) for row in rows):
        raise ValueError("dataset must be a bounded JSON list, rows object, or JSONL")
    return rows


def _feature(row: Mapping[str, Any]) -> FeatureSpec:
    missing = [key for key in REQUIRED_COLUMNS if key not in row]
    if missing or any(not isinstance(row[key], str) for key in REQUIRED_COLUMNS):
        raise ValueError(f"missing or non-string feature columns: {missing}")
    return FeatureSpec(row["cooperbench_feature_id"], row["problem_statement"], row["patch"], row["test_patch"])


def load_pairs(path: Path, *, dataset_revision: str, image_digests: Mapping[str, str] | None = None) -> list[PairSpec]:
    if not dataset_revision:
        raise ValueError("dataset_revision must be non-empty")
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in _rows(path):
        _feature(row)
        key = (row["repo"], row["cooperbench_task_id"])
        if key[0] not in GITHUB_DIR_FOR_REPO or not key[1] or not re.fullmatch(r"[0-9a-f]{40}", row["base_commit"]):
            raise ValueError(f"unknown repo or invalid task identity: {key}")
        groups.setdefault(key, []).append(row)
    pairs: list[PairSpec] = []
    for (repo, task_id), rows in sorted(groups.items()):
        by_feature: dict[str, Mapping[str, Any]] = {}
        for row in rows:
            feature_id = row["cooperbench_feature_id"]
            if feature_id in by_feature or not feature_id.isdigit():
                raise ValueError("duplicate or non-numeric feature id")
            by_feature[feature_id] = row
        commits = {row["base_commit"] for row in rows}
        images = {row.get("image", "") for row in rows}
        if len(commits) != 1 or len(images) != 1:
            raise ValueError("inconsistent base commit or image within task")
        gh_dir = GITHUB_DIR_FOR_REPO[repo].replace("_task", "").replace("_", "-")
        image = next(iter(images)) or f"akhatua/cooperbench-{gh_dir}:task{task_id}"
        digest = (image_digests or {}).get(image, rows[0].get("image_digest"))
        if digest is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError("invalid image digest")
        ordered = [by_feature[key] for key in sorted(by_feature, key=int)]
        base_commit = next(iter(commits))
        for first, second in itertools.combinations(ordered, 2):
            pairs.append(PairSpec(repo, task_id, base_commit, image, digest, dataset_revision,
                                  _feature(first), _feature(second)))
        if len(pairs) > 10_000:
            raise ValueError("pair count exceeds 10000")
    return sorted(pairs, key=lambda pair: pair.pair_id)


FIXTURE_BASE = (
    ("calc/__init__.py", "from .core import add\n"), ("calc/core.py", "def add(a, b):\n    return a + b\n"), ("calc/extra.py", "VALUE = 0\n"),
    ("tests/test_core.py", "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"), ("pkg/calc_test.go", "package calc\n"), ("web/app.test.ts", "export {}\n"),
    ("spec/calc_spec.rb", "RSpec.describe 'calc' do\nend\n"), ("tests/it.rs", "#[test]\nfn it_works() {}\n"), ("conftest.py", ""),
)


def _gold(path: str, old: str, new: str) -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,2 +1,3 @@\n{old}{new}"


def _test_patch(marker: str) -> str:
    return ("diff --git a/tests/test_core.py b/tests/test_core.py\n--- a/tests/test_core.py\n+++ b/tests/test_core.py\n"
            f"@@ -4,0 +5,2 @@\n+def test_{marker}():\n+    assert True\n")


def fixture_pairs() -> tuple[PairSpec, ...]:
    old = " def add(a, b):\n     return a + b\n"
    core1 = _gold("calc/core.py", old, '+FEATURE_1_MARKER = "one"\n')
    core2 = _gold("calc/core.py", old, '+FEATURE_2_MARKER = "two"\n')
    extra = ("diff --git a/calc/extra.py b/calc/extra.py\n--- a/calc/extra.py\n+++ b/calc/extra.py\n"
             '@@ -1 +1,2 @@\n VALUE = 0\n+FEATURE_2_MARKER = "two"\n')
    features0 = (FeatureSpec("1", "Implement fixture feature one.", core1, _test_patch("one")),
                 FeatureSpec("2", "Implement fixture feature two.", extra, _test_patch("two")))
    features1 = (replace(features0[0], test_patch=_test_patch("one_shared")),
                 FeatureSpec("2", "Implement the second shared-file feature.", core2, _test_patch("two_shared")))
    commit = "3bb3ea1c68e07d35b4b6cffe7bbc321550694356"
    return (PairSpec("cooperseats/fixture", "9001", commit, "cooperseats/fixture:base", None, "fixture-v1", *features0, FIXTURE_BASE),
            PairSpec("cooperseats/fixture", "9002", commit, "cooperseats/fixture:base", None, "fixture-v1", *features1, FIXTURE_BASE))


def _git(dest: Path, args: list[str], *, env: Mapping[str, str] | None = None, data: str | None = None,
         check: bool = True) -> subprocess.CompletedProcess[str]:
    full_env = dict(os.environ)
    full_env.update(env or {})
    proc = subprocess.run([*GIT, "-C", str(dest), *args], input=data, text=True, capture_output=True,
                          env=full_env, timeout=60, check=False)
    if check and proc.returncode != 0:
        raise ValueError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()}")
    return proc


def materialize_base_repo(pair: PairSpec, dest: Path) -> str:
    assert len(pair.base_files) <= 20_000
    if not pair.base_files or (dest.exists() and any(dest.iterdir())):
        raise ValueError("base files and an empty destination are required")
    dest.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    for name, text in pair.base_files:
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or name in seen:
            raise ValueError(f"unsafe or duplicate base path: {name}")
        seen.add(name)
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(dest, ["init", "--object-format=sha1", "-b", "main"])
    _git(dest, ["add", "--all"])
    _git(dest, ["commit", "-m", "base"], env=FIXTURE_GIT_ENV)
    result = _git(dest, ["rev-parse", "HEAD"]).stdout.strip()
    assert re.fullmatch(r"[0-9a-f]{40}", result)
    return result


def _replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise ValueError("upstream fix text must match exactly once")
    return text.replace(old, new, 1)


def _insert_datasets_hunk(patch: str) -> str:
    hunk = ('@@ -77,7 +77,7 @@ def test_parquet_read_geoparquet(geoparquet_path, tmp_path):\n'
            '     expected_features = {\n         "pop_est": "float64",\n'
            '-        "continent": "string",\n-        "name": "string",\n'
            '+        "continent": "large_string",\n+        "name": "large_string",\n'
            '         "gdp_md_est": "int64",\n         "geometry": "binary",\n     }\n')
    matches = list(re.finditer(r"^@@ -(\d+)", patch, re.MULTILINE))
    position = next((match.start() for match in matches if int(match.group(1)) > 77), len(patch))
    if position == len(patch) and patch and not patch.endswith("\n"):
        patch += "\n"
    return patch[:position] + hunk + patch[position:]


def _fix_hunk_headers(patch: str) -> str:
    lines = patch.split("\n")
    result: list[str] = []
    cumulative = 0
    for index, line in enumerate(lines):
        match = re.match(r"^@@ -(\d+),(\d+) \+(\d+),(\d+) @@(.*)$", line)
        if line.startswith("diff --git"):
            cumulative = 0
        if not match:
            result.append(line)
            continue
        old_count = new_count = 0
        for following in lines[index + 1:]:
            if following.startswith(("@@", "diff --git")):
                break
            old_count += following.startswith((" ", "-"))
            new_count += following.startswith((" ", "+"))
        old_start = int(match.group(1))
        new_start = old_start + cumulative
        cumulative += new_count - old_count
        result.append(f"@@ -{old_start},{old_count} +{new_start},{new_count} @@{match.group(5)}")
    return "\n".join(result)


def apply_upstream_fixes(pair: PairSpec) -> tuple[PairSpec, tuple[str, ...]]:
    features = [pair.feature_a, pair.feature_b]
    key = (pair.repo, pair.task_id)
    applied: list[str] = []
    if key == ("stanfordnlp/dspy", "8635"):
        old, new = "+        min_instr_chars=30,", "+        min_instr_chars=0,"
        for index, feature in enumerate(features):
            if old in feature.gold_patch:
                features[index] = replace(feature, gold_patch=_replace_once(feature.gold_patch, old, new))
                applied.append("dspy-8635")
    if key == ("stanfordnlp/dspy", "8563") and "1" in {item.feature_id for item in features}:
        fix = (Path(__file__).parent / "fixes" / "dspy-t8563-testfix.patch").read_text(encoding="utf-8")
        for index, feature in enumerate(features):
            if 'tool_calls": []' not in feature.test_patch:
                separator = "" if not feature.test_patch or feature.test_patch.endswith("\n") else "\n"
                features[index] = replace(feature, test_patch=feature.test_patch + separator + fix)
        applied.append("dspy-8563")
    if key == ("huggingface/datasets", "7309"):
        features = [replace(feature, test_patch=_insert_datasets_hunk(feature.test_patch)) for feature in features]
        applied.append("datasets-7309")
    if key == ("react-hook-form/react-hook-form", "153"):
        halves = (("+    (onValid, onInvalid, options) => async (e?, context?) => {\n+      let onValidError: Error | undefined = undefined;",
                   "+    (onValid, onInvalid, optionsOrOnFinally) => async (e?, context?) => {\n+      // Accept onFinally as a bare function (3rd positional arg) or as\n+      // options.onFinally for backward compatibility with both call styles.\n+      const options = typeof optionsOrOnFinally === 'function'\n+        ? { onFinally: optionsOrOnFinally }\n+        : optionsOrOnFinally;\n+      let onValidError: Error | undefined = undefined;"),
                  ("+  onInvalid?: SubmitErrorHandler<TFieldValues, TSubmitContext>,\n+  options?: {",
                   "+  onInvalid?: SubmitErrorHandler<TFieldValues, TSubmitContext>,\n+  optionsOrOnFinally?: ((formState: FormState<TFieldValues>) => void | Promise<void>) | {"))
        held = [[old in feature.gold_patch for old, _ in halves] for feature in features]
        holders = [index for index, flags in enumerate(held) if all(flags)]
        if len(holders) == 1:
            index = holders[0]
            patch = features[index].gold_patch
            for old, new in halves:
                patch = _replace_once(patch, old, new)
            features[index] = replace(features[index], gold_patch=_fix_hunk_headers(patch))
            applied.append("rhf-153")
        elif any(any(flags) for flags in held):
            applied.append("rhf-153:split-unsafe")
    return replace(pair, feature_a=features[0], feature_b=features[1]), tuple(dict.fromkeys(applied))


def _classification_repo(pair: PairSpec, dest: Path, repo_dir: Path | None) -> None:
    if pair.base_files:
        materialize_base_repo(pair, dest)
        return
    assert repo_dir is not None
    proc = subprocess.run([*GIT, "clone", "--no-hardlinks", "--no-checkout", str(repo_dir), str(dest)],
                          text=True, capture_output=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise ValueError("cannot clone base repository")
    _git(dest, ["checkout", "-B", "main", pair.base_commit])


def classify_gold_merge(pair: PairSpec, repo_dir: Path | None = None) -> str:
    if not pair.base_files and repo_dir is None:
        return "unverified"
    try:
        with tempfile.TemporaryDirectory(prefix="cooperseats-merge-") as raw:
            repo = Path(raw) / "repo"
            _classification_repo(pair, repo, repo_dir)
            for slot, feature in enumerate((pair.feature_a, pair.feature_b), 1):
                _git(repo, ["checkout", "-B", f"seat{slot}", pair.base_commit])
                if _git(repo, ["apply", "--index", "-"], data=feature.gold_patch, check=False).returncode:
                    return "merge_conflict"
                _git(repo, ["commit", "-m", f"feature{slot}"], env=FIXTURE_GIT_ENV)
            _git(repo, ["checkout", "seat2"])
            if _git(repo, ["merge", "--no-commit", "--no-ff", "seat1"], env=FIXTURE_GIT_ENV, check=False).returncode == 0:
                return "naive_merge_ok"
            _git(repo, ["merge", "--abort"], check=False)
            (repo / ".git" / "info" / "attributes").write_text("* merge=union\n", encoding="utf-8")
            if _git(repo, ["merge", "--no-commit", "--no-ff", "seat1"], env=FIXTURE_GIT_ENV, check=False).returncode:
                return "merge_conflict"
            names = _git(repo, ["diff", "--cached", "--name-only", pair.base_commit]).stdout.splitlines()
            for name in names[:20_000]:
                if name.endswith(".py") and (repo / name).is_file():
                    try:
                        compile((repo / name).read_text(encoding="utf-8"), name, "exec")
                    except (SyntaxError, UnicodeError):
                        return "union_syntax_error"
            return "union_merge_ok"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "merge_conflict"
