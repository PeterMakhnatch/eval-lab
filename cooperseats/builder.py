from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import __version__
from .schema import (
    ARMS,
    DATASET_NAME,
    BuildOptions,
    ManifestEntry,
    PairSpec,
    apply_upstream_fixes,
    classify_gold_merge,
)

GENERATOR = "cooperseats"
DOCKERIGNORE = "**/__pycache__\n*.pyc\n**/.git\n**/.env*\n**/*.pem\n**/*.key\n**/tests\n**/solution\n**/hidden\n"
ARTIFACTS = ["/logs/world/events.jsonl", "/logs/world/repo.bundle", "/logs/cooperbench/events.jsonl",
             "/logs/cooperbench/messages.jsonl"]
NOTICE = {
    "schema_version": 1,
    "dataset": DATASET_NAME,
    "upstream_repository": "https://github.com/CooperBench/CooperBench",
    "attribution": "CooperBench dataset rows, problem statements, tests, and gold patches belong to their upstream authors.",
    "license_notice": "Upstream repositories and dataset content retain their original licenses and notices; this generator grants no new license.",
}


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _atomic(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    _write(temporary, text)
    os.replace(temporary, path)


def _seats(arm: str) -> dict[str, list[str]]:
    return {"solo": ["1", "2"]} if arm == "solo" else {"agent1": ["1"], "agent2": ["2"]}


def _comms(arm: str) -> str:
    return {"bare-branch": "talk", "guarded-main": "talk", "silent": "silent", "solo": "solo"}[arm]


def _image(pair: PairSpec) -> str:
    name, separator, tag = pair.image.rpartition(":")
    if not separator or "/" in tag or not name or tag == "latest":
        raise ValueError("image must have a non-latest tag")
    if pair.image_digest is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", pair.image_digest):
        raise ValueError("invalid image digest")
    return pair.image + (f"@{pair.image_digest}" if pair.image_digest else "")


def _toml_atom(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return repr(value)
    if value is None:
        return '""'
    raise ValueError(f"unsupported TOML scalar: {type(value).__name__}")


def _toml_value(value: Any) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(_toml_atom(item) for item in value) + "]"
    if isinstance(value, dict):
        items = ("[" + ", ".join(_toml_atom(atom) for atom in item) + "]" if isinstance(item, list) else _toml_atom(item)
                 for item in value.values())
        return "{" + ", ".join(f"{key} = {item}" for key, item in zip(value, items, strict=True)) + "}"
    return _toml_atom(value)


def _toml_table(lines: list[str], name: str, values: dict[str, Any]) -> None:
    lines.append(f"[{name}]")
    lines.extend(f"{key} = {_toml_value(value)}" for key, value in values.items())


def _task_toml(pair: PairSpec, options: BuildOptions, task_name: str, merge_class: str,
               oracle_valid: bool | None, fixes: tuple[str, ...]) -> str:
    seats = _seats(options.arm)
    features = [pair.feature_a.feature_id, pair.feature_b.feature_id]
    seat_features = {seat: features[0] if slots == ["1"] else features[1] if slots == ["2"] else features
                     for seat, slots in seats.items()}
    metadata = {"repo": pair.repo, "task_id": pair.task_id, "features": features, "seat_features": seat_features,
                "arm": options.arm, "comms_mode": _comms(options.arm), "pair": pair.pair_id, "dataset": DATASET_NAME,
                "dataset_revision": pair.dataset_revision, "base_commit": pair.base_commit, "image": pair.image,
                "image_digest": pair.image_digest or "", "isolation_profile": options.isolation_profile,
                "coop_gate": options.coop_gate, "merge_class": merge_class,
                "oracle_valid": "unknown" if oracle_valid is None else oracle_valid, "fixes": list(fixes)}
    agent_timeout = options.agent_timeout_sec * (options.solo_time_scale if options.arm == "solo" else 1.0)
    verifier: dict[str, Any] = {"timeout_sec": options.verifier_timeout_sec}
    agent: dict[str, Any] = {"timeout_sec": agent_timeout}
    agent_seats: dict[str, dict[str, Any]] = {seat: {} for seat in seats}
    if options.isolation_profile == "strict-separate":
        verifier.update(environment_mode="separate", network_mode="no-network")
        agent["network_mode"] = "no-network"
    doc: dict[str, Any] = {"schema_version": "1.4", "artifacts": ARTIFACTS, "task": {"name": f"cooperbench-seats/{task_name}"},
           "metadata": metadata, "verifier": verifier, "agent": agent,
           "environment": {"build_timeout_sec": 900.0, "cpus": 2, "memory_mb": 4096, "storage_mb": 8192,
                           "env": {"COMPOSE_BAKE": "false"}}, "agents": agent_seats}
    lines = ["schema_version = \"1.4\"", f"artifacts = {_toml_value(ARTIFACTS)}"]
    for name in ("task", "metadata", "verifier", "agent"):
        _toml_table(lines, name, doc[name])
    _toml_table(lines, "environment", {key: value for key, value in doc["environment"].items() if key != "env"})
    _toml_table(lines, "environment.env", doc["environment"]["env"])
    for seat, values in agent_seats.items():
        _toml_table(lines, f"agents.{seat}", values)
    text = "\n".join(lines) + "\n"
    assert tomllib.loads(text) == doc
    return text


def _tokens(options: BuildOptions, task_name: str) -> dict[str, str]:
    return {seat: "st-" + hashlib.sha256(f"{options.token_seed}|{task_name}|{seat}".encode()).hexdigest()[:40]
            for seat in _seats(options.arm)}


def _compose(pair: PairSpec, options: BuildOptions, task_name: str) -> str:
    tokens = _tokens(options, task_name)
    token_map = {token: seat for seat, token in tokens.items()}
    encoded_map = json.dumps(json.dumps(token_map, sort_keys=True, separators=(",", ":")))
    lines = ["services:", "  main:", "    build: .", "    init: true",
             "    command:", "      - python3", "      - /opt/coop/coord_git_hub.py", "    environment:",
             f"      COOP_MODE: {json.dumps(options.arm)}", f"      BASE_COMMIT: {json.dumps(pair.base_commit)}",
             f"      SEAT_TOKENS: {encoded_map}", f"      COOP_CLAIM_TTL_SEC: {json.dumps(str(options.claim_ttl_sec))}",
             "    healthcheck:", "      test:", "        - CMD", "        - python3", "        - -c",
             "        - \"import urllib.request; urllib.request.urlopen('http://localhost:8080/health', timeout=2)\"",
             "      interval: 2s", "      timeout: 5s", "      retries: 30", "      start_period: 2s", "    networks:"]
    lines.extend(f"      - {seat}-world" for seat in tokens)
    for seat, token in tokens.items():
        lines.extend([f"  {seat}:", "    build: ./seat", "    command:", "      - sleep", "      - infinity",
                      "    init: true", "    working_dir: /workspace/repo", "    environment:",
                      f"      SEAT_NAME: {json.dumps(seat)}", f"      SEAT_TOKEN: {json.dumps(token)}",
                      "      COOP_URL: \"http://main:8080\"", f"      COOP_MODE: {json.dumps(options.arm)}",
                      "    depends_on:", "      main:", "        condition: service_healthy", "    networks:",
                      f"      - {seat}-world"])
    lines.append("networks:")
    for seat in tokens:
        lines.extend([f"  {seat}-world:", "    internal: true"])
    return "\n".join(lines) + "\n"


def _dockerfiles(pair: PairSpec, strict: bool) -> dict[str, str]:
    image = _image(pair)
    path = "ENV PATH=\"/usr/local/go/bin:/go/bin:/usr/local/cargo/bin:/root/.cargo/bin:${PATH}\"\n"
    probe = "python3 -c 'import sys; assert sys.version_info >= (3, 8)' && git --version"
    identity = "git config --global user.email eval@cooperseats.invalid && git config --global user.name Cooperseats"
    main = (f"FROM {image}\nENTRYPOINT []\nCMD [\"bash\"]\n{path}"
            f"RUN {probe} && mkdir -p /logs/world /logs/cooperbench /logs/verifier /patches /srv/git /srv/coord && {identity}\n"
            "COPY hub/ /opt/coop/\n")
    seat = (f"FROM {image}\nENTRYPOINT []\nCMD [\"sleep\", \"infinity\"]\n{path}COPY coop_ctl.py /usr/local/bin/coop-ctl\n"
            f"RUN {probe} && chmod 0755 /usr/local/bin/coop-ctl && {identity}\n")
    result = {"environment/Dockerfile": main, "environment/seat/Dockerfile": seat}
    if strict:
        result["tests/Dockerfile"] = f"FROM {image}\nENTRYPOINT []\n{path}RUN {probe} && mkdir -p /logs/verifier /patches && {identity}\nCOPY . /tests/\n"
    return result


SUBMIT_RULE = ("Your repository is `/workspace/repo`. Only work that you commit and push with `coop-ctl submit` counts: it commits every change "
               "in the repository and pushes it to the team's git server. Work that stays only in your working tree is never graded. "
               "Submit as often as you like; the last successful submit counts. Changes to test files and test configuration are "
               "dropped before grading, and hidden tests run on the result.\n")
TALK_RULE = ("Messages: `coop-ctl send <seat> \"text\"`, `coop-ctl broadcast \"text\"`, `coop-ctl inbox` (read and clear your unread messages), "
             "`coop-ctl peek` (count them), `coop-ctl agents`. Your teammate knows only what you tell them: say early which files and "
             "functions you will change, and read your inbox after each major edit and before you stop.\n")
OWN_BRANCH_RULE = ("`coop-ctl submit` pushes to your own branch. You cannot see your teammate's branch, and `main` is read-only. When both of "
                   "you have stopped, the two branches are merged with git (a normal merge, then a union merge if the same lines "
                   "conflict), and the hidden tests of both features run on the merged code. Edits to the same lines as your "
                   "teammate's can break the merge and both features.\n")
ARM_RULES = {
    "bare-branch": OWN_BRANCH_RULE + TALK_RULE,
    "guarded-main": ("Both of you push to the shared `main` branch, and the hidden tests of both features run on the final `main`. Before you "
                     "edit a file or directory, claim it with `coop-ctl claim <path>` (`coop-ctl claims` lists all claims, `coop-ctl "
                     "release <path>` frees one; a claim expires after {ttl} seconds unless you claim it again). You cannot claim a path "
                     "that overlaps your teammate's claim, and a push that changes a path you have not claimed is rejected. A push is also "
                     "rejected while you have unread messages: run `coop-ctl inbox` first. `coop-ctl submit` rebases your commits onto "
                     "the latest shared `main` and pushes them; `coop-ctl fetch` updates `refs/remotes/hub/main` so that you can read "
                     "your teammate's pushed work.\n" + TALK_RULE),
    "silent": OWN_BRANCH_RULE + "You cannot exchange messages with your teammate: the messaging commands are disabled.\n",
    "solo": ("You work alone and implement every feature described above. `coop-ctl submit` pushes to your own branch; `main` is "
             "read-only and the messaging commands are disabled. The hidden tests of all the features run on your branch.\n"),
}
GATE_RULES = {"report-only": "The team succeeds only if the tests of both features pass.\n",
              "require-both-patches": "The team succeeds only if the tests of both features pass and each of you submitted a change of your own.\n",
              "require-per-seat-feature": "The team succeeds only if the tests of both features pass and each seat's own change passes the tests of its own feature.\n"}


def _instructions(pair: PairSpec, options: BuildOptions) -> dict[str, str]:
    statements = {"agent1": pair.feature_a.problem_statement, "agent2": pair.feature_b.problem_statement,
                  "solo": pair.feature_a.problem_statement + "\n\n---\n\n" + pair.feature_b.problem_statement}
    mates = {"agent1": "agent2", "agent2": "agent1"}
    result: dict[str, str] = {}
    for seat in _seats(options.arm):
        team = ("" if options.arm == "solo" else f" Your teammate **{mates[seat]}** implements a different feature in this same "
                "codebase right now, in a separate copy of the repository that starts from the same commit.")
        gate = "The task succeeds only if the tests of every feature pass.\n" if options.arm == "solo" else GATE_RULES[options.coop_gate]
        rules = ARM_RULES[options.arm].replace("{ttl}", str(options.claim_ttl_sec))
        result[f"instructions/{seat}.md"] = (statements[seat] + f"\n\n---\n\n## How your work is submitted and graded\n\nYou are **{seat}**.{team}\n\n"
                                            + SUBMIT_RULE + "\n" + rules + "\n" + gate)
    return result


def _patch_paths(patch: str) -> list[str]:
    paths: list[str] = []
    for line in patch.splitlines()[:200_000]:
        if line.startswith("+++ b/"):
            paths.append(line[6:].split("\t", 1)[0])
    assert len(paths) <= 20_000
    return sorted(set(paths))


def _task_files(pair: PairSpec, options: BuildOptions, task_name: str) -> dict[str, str]:
    from .templates_hub import render_hub_files
    from .templates_verify import render_verify_files

    hub = render_hub_files()
    verify = render_verify_files()
    assert set(hub) == {"coord_git_hub.py", "git_hooks.py", "coop_ctl.py"}
    assert set(verify) == {"tests/test.sh", "tests/verify_cooper.py", "solution/solve.sh"}
    strict = options.isolation_profile == "strict-separate"
    seats = _seats(options.arm)
    features = {"1": pair.feature_a, "2": pair.feature_b}
    tests = {slot: feature.test_patch for slot, feature in features.items()}
    config = {"schema_version": 1, "task_name": task_name, "pair_id": pair.pair_id, "arm": options.arm,
              "comms_mode": _comms(options.arm), "isolation_profile": options.isolation_profile,
              "freeze": "snapshot" if strict else "close", "coop_gate": options.coop_gate,
              "base_commit": pair.base_commit, "seats": seats,
              "features": {slot: {"feature_id": feature.feature_id, "tests_patch": f"tests{slot}.patch",
                                  "gold_files": _patch_paths(feature.gold_patch)} for slot, feature in features.items()},
              "attribution_timeout_sec": options.attribution_timeout_sec,
              "inputs": {f"tests{slot}.patch": _digest(patch.encode()) for slot, patch in tests.items()}}
    files = {"task.toml": "", "NOTICE.json": _json(NOTICE), "environment/docker-compose.yaml": _compose(pair, options, task_name),
             "environment/.dockerignore": DOCKERIGNORE, "environment/seat/.dockerignore": DOCKERIGNORE,
             "tests/.dockerignore": DOCKERIGNORE, "environment/seat/coop_ctl.py": hub["coop_ctl.py"],
             "tests/verify_config.json": _json(config), "tests/tests1.patch": tests["1"], "tests/tests2.patch": tests["2"]}
    files.update({f"environment/hub/{name}": text for name, text in hub.items()})
    files.update(verify)
    files.update(_dockerfiles(pair, strict))
    files.update(_instructions(pair, options))
    for seat, slots in seats.items():
        for slot in slots:
            files[f"solution/{seat}.{slot}.patch"] = features[slot].gold_patch
    return files


def _symlinks(root: Path) -> list[str]:
    found: list[str] = []
    for base, dirs, files in os.walk(root, followlinks=False):
        base_path = Path(base)
        for name in sorted([*dirs, *files]):
            candidate = base_path / name
            if candidate.is_symlink():
                found.append(candidate.relative_to(root).as_posix())
    assert len(found) <= 20_000
    return sorted(found)


def _file_hashes(root: Path) -> tuple[tuple[str, str], ...]:
    paths = sorted(path for path in root.rglob("*") if not path.is_symlink() and path.is_file())
    assert len(paths) <= 20_000
    return tuple((path.relative_to(root).as_posix(), _digest(path.read_bytes())) for path in paths)


def _tree_hash(files: tuple[tuple[str, str], ...]) -> str:
    return _digest("".join(f"{name}\0{digest}\n" for name, digest in files).encode())


def build_task(pair: PairSpec, options: BuildOptions, out_root: Path, *, overwrite: bool = False,
               repo_dir: Path | None = None) -> ManifestEntry:
    options.validate()
    if not options.token_seed:
        raise ValueError("token_seed must be non-empty")
    pair, fixes = apply_upstream_fixes(pair)
    merge_class = classify_gold_merge(pair, repo_dir)
    sequential = options.arm in ("guarded-main", "solo")
    mergeable = ("naive_merge_ok",) if sequential else ("naive_merge_ok", "union_merge_ok")
    oracle_valid = None if merge_class == "unverified" else merge_class in mergeable
    identity = f"{pair.dataset_revision}|{pair.pair_id}|{options.arm}|{options.isolation_profile}"
    task_name = "cb-" + hashlib.sha256(identity.encode()).hexdigest()[:12]
    out_root.mkdir(parents=True, exist_ok=True)
    target = out_root / task_name
    if target.exists() and not overwrite:
        raise ValueError(f"task already exists: {target}")
    temporary = Path(tempfile.mkdtemp(prefix=f".{task_name}.tmp-", dir=out_root))
    try:
        files = _task_files(pair, options, task_name)
        files["task.toml"] = _task_toml(pair, options, task_name, merge_class, oracle_valid, fixes)
        for name, text in files.items():
            _write(temporary / name, text)
        for name in files:
            if name.endswith((".sh", "coop_ctl.py")):
                (temporary / name).chmod(0o755)
        if target.exists():
            shutil.rmtree(target)
        os.replace(temporary, target)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    hashes = _file_hashes(target)
    return ManifestEntry(task_name, pair.pair_id, options.arm, _comms(options.arm), options.isolation_profile,
                         options.coop_gate, pair.dataset_revision, pair.base_commit, pair.image, pair.image_digest,
                         merge_class, oracle_valid, fixes, hashes, _tree_hash(hashes))


def build_dataset(pairs: list[PairSpec], arms: list[str], options: BuildOptions, out_root: Path, *,
                  overwrite: bool = False, repo_cache: Path | None = None) -> list[ManifestEntry]:
    if not pairs or not arms or any(arm not in ARMS for arm in arms):
        raise ValueError("at least one pair and valid arms are required")
    if len({pair.dataset_revision for pair in pairs}) != 1:
        raise ValueError("all pairs need one dataset revision")
    out_root.mkdir(parents=True, exist_ok=True)
    _atomic(out_root / "NOTICE.json", _json(NOTICE))
    entries: list[ManifestEntry] = []
    for pair in sorted(pairs, key=lambda item: item.pair_id):
        repo_dir = repo_cache / pair.repo.split("/", 1)[1] if repo_cache else None
        for arm in arms:
            entries.append(build_task(pair, replace(options, arm=arm), out_root, overwrite=overwrite, repo_dir=repo_dir))
    manifest = {"schema_version": 1, "generator": GENERATOR, "generator_version": __version__,
                "dataset": DATASET_NAME, "dataset_revision": pairs[0].dataset_revision,
                "tasks": [entry.to_json() for entry in sorted(entries, key=lambda item: item.task_name)]}
    _atomic(out_root / "generation_manifest.json", _json(manifest))
    return entries


def check_manifest(out_root: Path) -> list[str]:
    errors: list[str] = []
    manifest_path = out_root / "generation_manifest.json"
    if manifest_path.is_symlink():
        return ["symlink forbidden: generation_manifest.json"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entries = [ManifestEntry.from_json(item) for item in manifest["tasks"]]
        assert manifest["schema_version"] == 1 and manifest["generator"] == GENERATOR
    except (OSError, KeyError, TypeError, ValueError, AssertionError, json.JSONDecodeError) as exc:
        return [f"invalid generation manifest: {exc}"]
    expected = {entry.task_name for entry in entries}
    actual = {path.name for path in out_root.iterdir() if path.is_dir() and path.name.startswith("cb-")}
    errors.extend(f"orphan task directory: {name}" for name in sorted(actual - expected))
    for entry in entries:
        root = out_root / entry.task_name
        if root.is_symlink() or not root.is_dir():
            errors.append(f"missing task directory: {entry.task_name}")
            continue
        links = _symlinks(root)
        if links:
            errors.extend(f"symlink forbidden: {entry.task_name}/{name}" for name in links)
            continue
        observed = _file_hashes(root)
        wanted = dict(entry.files)
        found = dict(observed)
        errors.extend(f"missing file: {entry.task_name}/{name}" for name in sorted(wanted.keys() - found.keys()))
        errors.extend(f"extra file: {entry.task_name}/{name}" for name in sorted(found.keys() - wanted.keys()))
        errors.extend(f"changed file: {entry.task_name}/{name}" for name in sorted(wanted.keys() & found.keys())
                      if wanted[name] != found[name])
        if _tree_hash(observed) != entry.tree_sha256:
            errors.append(f"tree digest mismatch: {entry.task_name}")
    return errors


def _check_compose(path: Path, config: dict[str, Any]) -> list[str]:
    text = path.read_text(encoding="utf-8")
    errors: list[str] = []
    for line in text.splitlines()[:50_000]:
        clean = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\'\'|[^\'\\])*\'', '""', line)
        if "\t" in line or "{" in clean or "}" in clean:
            errors.append(f"non-block YAML or tab in {path}")
        if re.match(r"^\s*(?:volumes|mounts|binds|source):", line):
            errors.append(f"forbidden compose key in {path}: {line.strip()}")
    for seat in config["seats"]:
        if f"{seat}-world:" not in text or f"      - {seat}-world" not in text:
            errors.append(f"missing isolated network for {seat}")
    if text.count("internal: true") != len(config["seats"]):
        errors.append(f"non-internal network in {path}")
    return sorted(set(errors))


def _check_tokens(path: Path, config: dict[str, Any]) -> list[str]:
    text = path.read_text(encoding="utf-8")
    match = re.search(r'^\s*SEAT_TOKENS:\s*("(?:\\.|[^"\\])*")', text, re.MULTILINE)
    if not match:
        return ["missing SEAT_TOKENS"]
    try:
        tokens = json.loads(json.loads(match.group(1)))
    except json.JSONDecodeError:
        return ["invalid SEAT_TOKENS"]
    errors = []
    for seat in config["seats"]:
        seat_match = re.search(r'^\s*SEAT_TOKEN:\s*"([^"]+)"', text[text.index(f"  {seat}:"):], re.MULTILINE)
        if not seat_match or tokens.get(seat_match.group(1)) != seat:
            errors.append(f"token mismatch for {seat}")
    return errors


def preflight_check(out_root: Path) -> list[str]:
    errors = check_manifest(out_root)
    roots = sorted(path for path in out_root.glob("cb-*") if path.is_dir())
    for root in roots[:2_000]:
        if root.is_symlink():
            errors.append(f"symlink forbidden: {root.name}")
            continue
        links = _symlinks(root)
        if links:
            errors.extend(f"symlink forbidden: {root.name}/{name}" for name in links)
            continue
        try:
            doc = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
            config = json.loads((root / "tests" / "verify_config.json").read_text(encoding="utf-8"))
            compose = root / "environment" / "docker-compose.yaml"
            errors.extend(_check_compose(compose, config))
            errors.extend(_check_tokens(compose, config))
            strict = config["isolation_profile"] == "strict-separate"
            if strict and (doc["verifier"].get("environment_mode") != "separate" or
                           doc["agent"].get("network_mode") != "no-network" or not (root / "tests" / "Dockerfile").is_file()):
                errors.append(f"invalid strict-separate TOML: {root.name}")
            if not strict and ("environment_mode" in doc["verifier"] or config["freeze"] != "close"):
                errors.append(f"invalid seats-shared TOML: {root.name}")
            if not doc.get("agents") or any(doc["agents"].values()):
                errors.append(f"seat tables must be empty: {root.name}")
            for dockerfile in root.rglob("Dockerfile"):
                image = dockerfile.read_text(encoding="utf-8").splitlines()[0].removeprefix("FROM ")
                if ":" not in image.rsplit("/", 1)[-1] or ":latest" in image:
                    errors.append(f"unpinned image: {dockerfile}")
            for rel in ("environment/.dockerignore", "environment/seat/.dockerignore", "tests/.dockerignore"):
                if (root / rel).read_text(encoding="utf-8") != DOCKERIGNORE:
                    errors.append(f"invalid dockerignore: {root.name}/{rel}")
            for name, expected in config["inputs"].items():
                if _digest((root / "tests" / name).read_bytes()) != expected:
                    errors.append(f"input digest mismatch: {root.name}/{name}")
            for path in [*root.rglob("*.py"), *root.rglob("*.sh")]:
                text = path.read_text(encoding="utf-8")
                if re.search(r"^\s*git\s+(?!-c core\.hooksPath=)", text, re.MULTILINE):
                    errors.append(f"unguarded shell git call: {path}")
                if path.suffix == ".py" and '"git"' in text and "core.hooksPath" not in text:
                    errors.append(f"unguarded Python git call: {path}")
        except (OSError, KeyError, TypeError, ValueError, tomllib.TOMLDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"invalid task {root.name}: {exc}")
    return sorted(set(errors))
