from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import stat
import tomllib
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from itertools import islice
from pathlib import Path
from typing import Any

from worldwatch.model import InputError, canonical_json, validate_json_tree

_OLD, _NEW = "0.24-0.26", "1.0"
_PAIRS = (("trial", "rollout"), ("trial_name", "rollout_name"), ("environment", "sandbox"),
          ("environment_type", "sandbox_type"), ("n_attempts", "n_samples"))
_DIR_PAIR = "trials/ <-> rollouts/"
_FILES = {"config.json", "result.json", "job.json", "trial.json", "rollout.json", "task.toml", "task.json",
          "manifest.json", "participants.json", "seats.json", "seat_manifest.json", "trajectory.json"}
_BLOCKS = ("job", "config", "task", "trial", "rollout", "environment", "sandbox", "orchestrator")
_ROWS = ("tasks", "trials", "rollouts", "seat_results", "participants", "seats")
_RENAME, _ENV = dict(_PAIRS), {"environment_type": "sandbox_type"}
_ROUTING = frozenset(("sender", "recipient", "visibility", "sandbox_id"))
_LINEAGE = frozenset(("seat", "under_test", "model_info"))
_SHARED = ("tool_calls", "observation")
_EXT = "worldwatch_compat"
_SECRET = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{4,}|sk-(?:or-v1|proj|ant)-[A-Za-z0-9_-]+"
                     r"|ghp_[A-Za-z0-9_]{4,}|AKIA[A-Z0-9]{16}|(?i:\bBearer\s+)[^\s\"',;{}$\[\]]+")
_ATIF = re.compile(r"ATIF-v([12])(?:\.[0-9]+)*", re.IGNORECASE)
_ENTRIES, _BYTES, _TOTAL = 8192, 8 << 20, 128 << 20
_DIR = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY


class _Fault(ValueError):
    pass


def _safe(text: str) -> str:
    return "[redacted]" if _SECRET.search(text) or not text.isprintable() else text


def _wire(value: Any) -> bytes:
    return canonical_json(value, ensure_ascii=True).encode("ascii")


def _equal(left: Any, right: Any) -> bool:
    return left is right or (type(left) is type(right) and _wire(left) == _wire(right))


def _alias(obj: dict, old: str, new: str) -> bool:
    if old not in obj or new not in obj:
        return True
    stack = [(obj[old], obj[new], new)]
    while stack:
        left, right, block = stack.pop()
        if block in _BLOCKS and isinstance(left, dict) and isinstance(right, dict):
            rename = _ENV if block == "sandbox" else _RENAME
            a, b = ({rename.get(k, k): val for k, val in side.items() if rename.get(k) not in side} for side in (left, right))
            if a.keys() != b.keys():
                return False
            stack.extend((a[k], b[k], "" if block == "sandbox" else k) for k in a)
        elif block in _ROWS and isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
            stack.extend((a, b, "config") for a, b in zip(left, right, strict=True))
        elif not _equal(left, right):
            return False
    return True


@contextmanager
def _parent(path: Path) -> Iterator[int]:
    assert path.is_absolute() and ".." not in path.parts
    if len(path.parts) > 128:
        raise _Fault("input-limit")
    fd = os.open(path.anchor, _DIR)
    try:
        for part in path.parts[1:-1]:
            if stat.S_ISLNK(os.stat(part, dir_fd=fd, follow_symlinks=False).st_mode):
                raise _Fault("symlink-escape")
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _opened(path: Path, directory: bool) -> Iterator[int]:
    with _parent(path) as parent:
        name = path.name or "."
        mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
        if stat.S_ISLNK(mode):
            raise _Fault("symlink-escape")
        required = stat.S_ISDIR if directory else stat.S_ISREG
        if not required(mode):
            raise _Fault("invalid-file-type")
        flags = _DIR if directory else os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        fd = os.open(name, flags, dir_fd=parent)
        try:
            if not required(os.fstat(fd).st_mode):
                raise _Fault("invalid-file-type")
            yield fd
        finally:
            os.close(fd)


def _children(path: Path, remaining: int) -> list[tuple[Path, int]]:
    with _opened(path, True) as fd, os.scandir(fd) as rows:
        entries = list(islice(rows, remaining + 1))
        if len(entries) > remaining:
            raise _Fault("input-limit")
        return sorted((path / e.name, e.stat(follow_symlinks=False).st_mode) for e in entries)


def _number(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise _Fault("nonfinite-json-number")
    if Decimal(text) != Decimal(str(number)):
        raise _Fault("lossy-json-number")
    return number


def _unique(pairs: list[tuple[str, Any]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise _Fault("duplicate-json-key")
    return obj


def _decoded(text: str, toml: bool) -> Any:
    if _SECRET.search(text):
        raise _Fault("inline-secret")
    data = tomllib.loads(text, parse_float=_number) if toml else json.loads(
        text, object_pairs_hook=_unique, parse_float=_number, parse_constant=_number,
    )
    validate_json_tree(data)
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            stack.extend(node)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, str) and _SECRET.search(node):
            raise _Fault("inline-secret")
    return data


def _project(record: dict, fields: frozenset[str], native: set[str], parked: set[str], shells: tuple[bool, bool]) -> dict:
    extra = record.get("extra", {})
    if not isinstance(extra, dict) or not isinstance(extra.get(_EXT, {}), dict):
        if fields.intersection(record) or parked:
            raise _Fault("lossy-alias-conflict")
        return record
    extra = extra.copy()
    box = extra.pop(_EXT, {}).copy()
    values = {k: record.get(k, box.get(k)) for k in native | parked}
    output = {k: v for k, v in record.items() if k not in fields and k != "extra"}
    output.update((k, values[k]) for k in native)
    box = {k: v for k, v in box.items() if k not in fields}
    box.update((k, values[k]) for k in parked)
    if box or shells[1]:
        extra[_EXT] = box
    if extra or shells[0]:
        output["extra"] = extra
    return output


class _Audit:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.tree: dict[Path, int] = {}
        self.findings: set[tuple[str, str, str]] = set()
        self.signals: dict[Path, set[str]] = defaultdict(set)
        self.jobs: set[Path] = set()
        self.aliases: Counter[str] = Counter()
        self.fields: Counter[str] = Counter()
        self.hashes: dict[str, Any] = {}
        self.traces: Counter[str] = Counter()
        self.seats: dict[tuple[Path, str], dict[str, bytes]] = {}
        self.seen: set[tuple[Path, str]] = set()
        self.checked = self.used = 0

    def issue(self, path: Path, code: str, detail: str = "") -> None:
        rel = str(path.relative_to(self.root)) if path.is_relative_to(self.root) else "."
        if path == self.root and not stat.S_ISDIR(self.tree.get(path, 0)):
            rel = path.name or "."
        if len(self.findings) >= 2048:
            self.findings.add((".", "input-limit", "finding limit exceeded"))
            return
        self.findings.add((_safe(rel), code, detail))

    def inventory(self, mode: int) -> None:
        self.tree[self.root] = mode
        stack = [(self.root, 0)]
        while stack:
            path, depth = stack.pop()
            mode = self.tree[path]
            if _SECRET.search(str(path)):
                self.issue(path, "inline-secret", "credential in path")
                continue
            if stat.S_ISLNK(mode):
                self.issue(path, "symlink-escape")
            elif stat.S_ISDIR(mode):
                try:
                    if depth >= 24:
                        raise _Fault("input-limit")
                    rows = _children(path, _ENTRIES - len(self.tree))
                    self.tree.update(rows)
                    stack.extend((child, depth + 1) for child, _ in reversed(rows))
                except (_Fault, OSError) as exc:
                    self.issue(path, _error_code(exc))
            elif not stat.S_ISREG(mode) and (path.suffix == ".json" or path.name == "task.toml"):
                self.issue(path, "invalid-file-type")

    def read(self, path: Path) -> bytes:
        if _SECRET.search(str(path)):
            raise _Fault("inline-secret")
        with _opened(path, False) as fd:
            size = os.fstat(fd).st_size
            if size > _BYTES or self.used + size > _TOTAL:
                raise _Fault("input-limit")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(size + 1)
            self.used += len(raw)
            if len(raw) != size:
                raise _Fault("file-changed")
            return raw

    def preserve(self, key: str, value: Any) -> None:
        if key not in self.hashes:
            self.hashes[key] = hashlib.sha256()
        self.hashes[key].update(_wire(value))
        self.hashes[key].update(b"\n")
        self.fields[key] += 1

    def projection(self, path: Path, record: dict, fields: frozenset[str], label: str, seat: Any = None) -> dict:
        extra = record.get("extra")
        parked = extra.get(_EXT) if isinstance(extra, dict) else None
        box = parked if isinstance(parked, dict) else {}
        present, saved = set(fields.intersection(record)), set(fields.intersection(box))
        names = present | saved
        conflict = sorted(k for k in present & saved if not _equal(record[k], box[k]))
        if conflict:
            self.issue(path, "lossy-alias-conflict", f"{label}: {conflict[0]} disagrees with extra.{_EXT}")
            return {}
        values = {k: record.get(k, box.get(k)) for k in names}
        shells = "extra" in record, isinstance(extra, dict) and _EXT in extra
        projected = record
        if "source" in fields and "source" in names and "sender" not in names:
            sender = seat if values["source"] == "agent" and seat else values["source"]
            projected = dict(record, sender=sender)
            names.add("sender")
        elif "source" in fields and "sender" in names and "source" not in names:
            sender = values["sender"]
            role = sender.get("role") if isinstance(sender, dict) else sender
            if seat is not None and sender == seat:
                role = "agent"
            if role not in ("system", "user", "agent"):
                self.issue(path, "unmappable-step-source", f"{label}: sender has no declared v1 role")
                return {}
            projected = dict(record, source=role)
            names.add("source")
        old = names & {"source"}
        try:
            legacy = _project(projected, fields, old, names - old, (False, False))
            modern = _project(legacy, fields, names - old, old, (False, False))
            restored = _project(modern, fields, present, saved, shells)
            if not _equal(restored, record):
                raise _Fault("lossy-alias-conflict")
        except _Fault:
            self.issue(path, "lossy-alias-conflict", f"{label}: incompatible extra.{_EXT} envelope")
            return {}
        if old:
            if legacy["source"] not in ("system", "user", "agent"):
                self.issue(path, "unmappable-step-source", f"{label}: source is not a v1 role")
                return {}
            self.preserve("v1.source", legacy["source"])
            self.preserve("v2.sender", modern["sender"])
        for key, value in values.items():
            self.preserve(key, value)
        for key in _SHARED:
            if key in modern:
                self.preserve(key, modern[key])
        return values

    def lineage(self, path: Path, trial: Path, seat: Any, record: dict) -> None:
        if not isinstance(seat, str) or not 0 < len(seat) <= 128 or seat in (".", "..") or not seat.isprintable() or "/" in seat:
            self.issue(path, "dropped-seat-lineage", "invalid seat identity")
            return
        if (trial, seat) not in self.seats and len(self.seats) >= _ENTRIES:
            raise _Fault("input-limit")
        known = self.seats.setdefault((trial, seat), {})
        for key in ("under_test", "model_info"):
            if key in record:
                value = hashlib.sha256(_wire(record[key])).digest()
                if known.setdefault(key, value) != value:
                    self.issue(path, "dropped-seat-lineage", f"conflicting {key} for the same seat")

    def trajectory(self, path: Path, doc: dict) -> None:
        steps = doc.get("steps")
        version = doc.get("schema_version")
        if "schema_version" in doc:
            match = _ATIF.fullmatch(version) if isinstance(version, str) else None
            if not match:
                raise _Fault("unsupported-schema-version")
            family = "v" + match[1]
        elif isinstance(steps, list) and any(isinstance(s, dict) and _ROUTING.intersection(s) for s in steps):
            family = "v2"
        elif isinstance(steps, list) and any(isinstance(s, dict) and s.keys() & {"source", *_SHARED} for s in steps):
            family = "v1"
        else:
            raise _Fault("unsupported-schema-version")
        self.traces[family] += 1
        if not isinstance(steps, list) or any(not isinstance(step, dict) for step in steps):
            raise _Fault("invalid-trajectory")
        header = {k: v for k, v in doc.items() if k != "steps"}
        values = self.projection(path, header, _LINEAGE | _ROUTING, "trajectory")
        seat_dir = path.parent.parent
        if path.parent.name == "agent" and seat_dir.parent.name == "seats":
            seat, trial = seat_dir.name, seat_dir.parent.parent
            self.seen.add((trial, seat))
            if (family == "v2" or "seat" in values) and values.get("seat") != seat:
                self.issue(path, "dropped-seat-lineage", "trajectory seat absent or inconsistent with its directory")
            self.lineage(path, trial, seat, values)
            for agent_key in ("agent", "agent_info"):
                agent = header.get(agent_key)
                if isinstance(agent, dict) and "model_info" in agent:
                    self.lineage(path, trial, seat, agent)
                    self.preserve("model_info", agent["model_info"])
            if family == "v1" and "seat" not in values:
                self.preserve("seat", seat)
        seat = seat_dir.name if path.parent.name == "agent" and seat_dir.parent.name == "seats" else values.get("seat")
        for i, step in enumerate(steps):
            self.projection(path, step, _ROUTING | {"source"}, f"steps[{i}]", seat)

    def harbor(self, path: Path, doc: dict) -> None:
        versions = self.signals[path.parent]
        if ((path.name == "job.json" or path.name.endswith(".job.json") or "job_name" in doc or (not doc.keys() & {"trial_name", "rollout_name"}
                and doc.keys() & {"n_attempts", "n_samples"})) and path.parent.parent.name not in ("trials", "rollouts")):
            self.jobs.add(path.parent)
        stack = [(doc, "root")]
        while stack:
            obj, label = stack.pop()
            environment = label.rsplit(".", 1)[-1] in ("environment", "sandbox")
            for old, new in (_ENV.items() if environment else _PAIRS):
                pair = f"{old} <-> {new}"
                if old not in obj and new not in obj:
                    continue
                versions.update(v for k, v in ((old, _OLD), (new, _NEW)) if k in obj)
                if not _alias(obj, old, new):
                    self.issue(path, "lossy-alias-conflict", f"{label}: {pair}")
                else:
                    self.aliases[pair] += 1
            if environment:
                continue
            versions.update(v for k, v in (("agent_execution", _OLD), ("sandbox_setup", _NEW)) if k in obj)
            for key in _BLOCKS:
                if isinstance(obj.get(key), dict):
                    stack.append((obj[key], f"{label}.{key}"))
            for key in _ROWS:
                rows = obj.get(key)
                if isinstance(rows, dict) and key in ("participants", "seats"):
                    for seat, row in rows.items():
                        if isinstance(row, dict) and row.get("seat", seat) != seat:
                            self.issue(path, "dropped-seat-lineage", f"{label}.{key}: seat disagrees with manifest key")
                    rows = [dict(v, seat=k) if isinstance(v, dict) else {"seat": k} for k, v in rows.items()]
                if not isinstance(rows, list):
                    continue
                for i, row in enumerate(rows):
                    if key in ("participants", "seats", "seat_results") and path.name != "task.toml":
                        self.manifest_seat(path, row)
                    if isinstance(row, dict):
                        stack.append((row, f"{label}.{key}[{i}]"))

    def manifest_seat(self, path: Path, row: Any) -> None:
        if isinstance(row, str):
            row = {"seat": row}
        if not isinstance(row, dict):
            raise _Fault("dropped-seat-lineage")
        seat = row.get("seat")
        owner = path.parent.parent if path.parent.name == "artifacts" else path.parent
        self.lineage(path, owner, seat, row)
        for key in _LINEAGE.intersection(row):
            self.preserve(key, row[key])
        agent = row.get("agent_info")
        if isinstance(agent, dict) and "model_info" in agent:
            self.lineage(path, owner, seat, agent)
            self.preserve("model_info", agent["model_info"])

    def document(self, path: Path) -> None:
        self.checked += 1
        doc = _decoded(self.read(path).decode("utf-8"), path.suffix == ".toml")
        if path.name in ("seats.json", "participants.json", "seat_manifest.json") and (
            isinstance(doc, list) or (isinstance(doc, dict) and not doc.keys() & {"seats", "participants", "seat_results"})
        ):
            doc = {"participants": doc}
        steps = doc.get("steps") if isinstance(doc, dict) else doc
        schema = doc.get("schema_version") if isinstance(doc, dict) else None
        bare = path == self.root and isinstance(steps, list) and any(
            isinstance(s, dict) and s.keys() & (_ROUTING | {"source", *_SHARED}) for s in steps)
        if path.name == "trajectory.json" or bare or (isinstance(schema, str) and schema[:5].upper() == "ATIF-"):
            self.trajectory(path, doc if isinstance(doc, dict) else {"steps": doc})
            return
        if path.name not in _FILES and not path.name.endswith(".job.json"):
            return
        if not isinstance(doc, dict):
            raise _Fault("invalid-document")
        if "harbor_version" in doc:
            version = str(doc["harbor_version"])
            if re.fullmatch(r"0\.(24|25|26)(?:\.\d+)?|1\.0(?:\.\d+)?", version):
                self.signals[path.parent].add(_NEW if version.startswith("1.") else _OLD)
            else:
                self.issue(path, "unsupported-schema-version", "harbor_version")
        self.harbor(path, doc)

    def scan(self) -> None:
        rows = sorted(self.tree.items())
        ancestor = next((p for p in self.root.parents if p.name in ("trials", "rollouts")), None)
        if ancestor is not None:
            rows.insert(0, (ancestor, stat.S_IFDIR))
        for path, mode in rows:
            try:
                if stat.S_ISDIR(mode) and path.name in ("trials", "rollouts"):
                    self.jobs.add(path.parent)
                    self.signals[path.parent].add(_OLD if path.name == "trials" else _NEW)
                    self.aliases[_DIR_PAIR] += 1
                elif stat.S_ISDIR(mode) and path.parent.name == "seats":
                    self.lineage(path, path.parent.parent, path.name, {})
                elif stat.S_ISREG(mode) and (path.suffix == ".json" or path.name == "task.toml"):
                    self.document(path)
                for parent in path.parents:
                    if parent == self.root.parent:
                        break
                    if parent.name == "trials":
                        other = parent.parent / "rollouts" / path.relative_to(parent)
                        if other in self.tree and not self.same_entry(path, other):
                            self.issue(path, "lossy-alias-conflict", "trials/ <-> rollouts/: colliding paths")
                        break
            except (ValueError, OSError, TypeError, RecursionError, InvalidOperation) as exc:
                self.issue(path, _error_code(exc))

    def same_entry(self, left: Path, right: Path) -> bool:
        a, b = self.tree[left], self.tree[right]
        if stat.S_ISDIR(a) and stat.S_ISDIR(b):
            return True
        return stat.S_ISREG(a) and stat.S_ISREG(b) and self.read(left) == self.read(right)

    def check_seats(self) -> None:
        trials: dict[Path, set[Path]] = defaultdict(set)
        for path, mode in sorted(self.tree.items()):
            if stat.S_ISDIR(mode) and path.parent.name in ("trials", "rollouts"):
                trials[path.parent.parent].add(path)
            elif path.name in ("config.json", "result.json") and path.parent.parent in self.jobs:
                trials[path.parent.parent].add(path.parent)
        checked = 0
        counts = Counter(owner for owner, _ in self.seats)
        for (owner, seat), known in sorted(self.seats.items()):
            for trial in sorted(trials.get(owner) or (owner,)):
                checked += 1
                if checked > 4 * _ENTRIES:
                    self.issue(owner, "input-limit", "seat manifest expansion limit")
                    return
                if max(counts[owner], counts[trial]) <= 1 and trial / "seats" not in self.tree and trial / "seats" / seat not in self.tree:
                    continue
                path = trial / "seats" / seat / "agent/trajectory.json"
                if not path.is_relative_to(self.root):
                    continue
                if (trial, seat) not in self.seen:
                    self.issue(path, "dropped-seat-lineage", "missing seat trajectory")
                else:
                    observed = self.seats[trial, seat]
                    for key in known.keys() & observed.keys():
                        if known[key] != observed[key]:
                            self.issue(path, "dropped-seat-lineage", f"{key} disagrees with job manifest")

    def report(self, target: Path) -> dict[str, Any]:
        by_job: dict[Path, set[str]] = defaultdict(set)
        for path, versions in self.signals.items():
            job = next((p for p in (path, *path.parents) if p in self.jobs), self.root)
            by_job[job].update(versions)
        versions = sorted(set().union(*by_job.values()))
        for job, detected in by_job.items():
            if len(detected) > 1:
                self.issue(job, "mixed-schema-job", "both Harbor layout families occur in this job")
        self.check_seats()
        if not (versions or self.traces or self.findings):
            self.issue(self.root, "unrecognized-schema", "no Harbor or ATIF schema markers")
        findings = [{"path": p, "code": c, "detail": d, "severity": "warn" if c in ("mixed-schema-job", "unrecognized-schema")
                     else "error"} for p, c, d in sorted(self.findings)]
        errors = any(f["severity"] == "error" for f in findings)
        return {"schema": "worldwatch-harbor-compat/v1", "target": _safe(str(target)),
                "detected_harbor_versions": versions, "detected_atif_versions": sorted(self.traces),
                "status": "incompatible" if errors else "warn" if findings else "ok", "exit_code": int(errors),
                "checked_files": self.checked, "findings": findings, "mapping_summary": {
                    "aliases": dict(sorted(self.aliases.items())), "fields": dict(sorted(self.fields.items())),
                    "field_digests": {k: self.hashes[k].hexdigest() for k in sorted(self.hashes)},
                    "extension": f"extra.{_EXT}", "trajectories": dict(sorted(self.traces.items()))}}


def _error_code(exc: Exception) -> str:
    if isinstance(exc, _Fault):
        return str(exc)
    if isinstance(exc, OSError):
        return "symlink-escape" if exc.errno == errno.ELOOP else "unreadable-file"
    return "invalid-document"


def check_harbor_compat(target: Path) -> dict[str, Any]:
    target = Path(target)
    if ".." in target.parts:
        raise InputError("parent traversal is not supported")
    raw = target.absolute()
    try:
        root = raw.parent.resolve(strict=True) / raw.name if raw.name else raw
    except (OSError, RuntimeError):
        raise InputError("cannot access compatibility target") from None
    audit = _Audit(root)
    try:
        with _parent(audit.root) as fd:
            mode = os.stat(audit.root.name or ".", dir_fd=fd, follow_symlinks=False).st_mode
    except _Fault as exc:
        audit.issue(audit.root, str(exc))
        return audit.report(target)
    except (OSError, ValueError):
        raise InputError("cannot access compatibility target") from None
    if not stat.S_ISLNK(mode) and not stat.S_ISDIR(mode) and not (stat.S_ISREG(mode) and
            (target.suffix == ".json" or target.name == "task.toml")):
        raise InputError("expected a directory, JSON file, or task.toml")
    audit.inventory(mode)
    audit.scan()
    return audit.report(target)


def render_harbor_compat(report: dict[str, Any]) -> str:
    assert report["schema"] == "worldwatch-harbor-compat/v1"
    lines = [f"Harbor compatibility: {report['status']} ({report['checked_files']} files)",
             f"Target: {report['target']}", "Harbor: " + (", ".join(report["detected_harbor_versions"]) or "not detected"),
             "ATIF: " + (", ".join(report["detected_atif_versions"]) or "not detected")]
    for key in ("aliases", "fields"):
        counts = report["mapping_summary"][key]
        lines.append(f"Mapped {key}: " + (", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "none"))
    lines.extend(f"{row['severity']}: {row['code']} at {row['path']} {row['detail']}".rstrip() for row in report["findings"])
    return "\n".join(lines)
