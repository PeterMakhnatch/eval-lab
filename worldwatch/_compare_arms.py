from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from worldwatch._audit_discover import ArmSpec, discover_arm_specs
from worldwatch._io import check_no_symlink_ancestors, read_regular_text, read_tolerant_json_object
from worldwatch._trial import TrialBundle, load_trial_bundle
from worldwatch.model import MAX_TRIALS, InputError, as_map

_FAM_INST_RE = re.compile(r"^([A-Za-z0-9_.-]+?)-(i\d+)$")
_HARBOR_TAIL_RE = re.compile(r"^[A-Za-z0-9]{6,12}$")
_HARBOR_HASH7_RE = re.compile(r"^[A-Za-z0-9]{7}$")
_INST_TOKEN_RE = re.compile(r"^i\d+$")
_COOPER_MODE_RE = re.compile(r"-(?:solo|silent|talk)$", re.IGNORECASE)
_BESPOKE_MODE_RE = re.compile(r"-(?:team|silent|solo|guard)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _PartitionEntry:
    source: ArmSpec
    trial_dir: Path
    ecosystem: str
    key: tuple[str, str, str]
    comms_mode: str
    identity: str


def _parse_arm_spec(spec: str) -> tuple[str | None, Path]:
    if "=" in spec and not os.path.exists(spec):
        label, _, raw_path = spec.partition("=")
        if label.strip() and raw_path.strip():
            return label.strip(), Path(raw_path.strip())
    return None, Path(spec)


def _normalize_instance_token(family: str, raw_inst: Any) -> str:
    if isinstance(raw_inst, int) and not isinstance(raw_inst, bool):
        return f"i{raw_inst:02d}"
    txt = str(raw_inst or "").strip()
    if family and txt.startswith(f"{family}-") and len(txt) > len(family) + 1:
        txt = txt[len(family) + 1 :]
    if txt.isdigit():
        return f"i{int(txt):02d}"
    if len(txt) == 2 and txt[0] == "i" and txt[1].isdigit():
        return f"i{int(txt[1]):02d}"
    return txt or "default"


def _key_from_task_toml(toml_path: Path, *, root: Path | None = None) -> tuple[str, str, str] | None:
    text, err = read_regular_text(toml_path, max_bytes=262_144, root=root)
    if err is not None or text is None:
        return None
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    meta = as_map(doc.get("metadata"))
    fam, cond, inst = meta.get("family"), meta.get("condition"), meta.get("instance")
    if isinstance(fam, str) and fam.strip() and isinstance(cond, str) and cond.strip() and inst is not None:
        fam_clean = fam.strip()
        return (fam_clean, cond.strip(), _normalize_instance_token(fam_clean, inst))
    return None


def _key_from_task_path(raw_path: str, *, bespoke: bool = False) -> tuple[str, str, str] | None:
    clean = raw_path.strip().rstrip("/")
    if not clean or clean in ("sim-task", "bespoke-sim"):
        return None
    tp = Path(clean)
    if bespoke and tp.name == "task" and tp.parent.name:
        stem = _BESPOKE_MODE_RE.sub("", tp.parent.name)
        if stem:
            return ("bespoke", "default", stem)
    parts3 = tp.name.split("__")
    if len(parts3) == 3 and all(parts3):
        return (parts3[0], parts3[1], _normalize_instance_token(parts3[0], parts3[2]))
    toml_cand = tp / "task.toml"
    if check_no_symlink_ancestors(toml_cand) is None and not os.path.islink(tp) and os.path.isfile(toml_cand):
        meta_key = _key_from_task_toml(toml_cand, root=tp)
        if meta_key is not None:
            return meta_key
    segs = [s for s in tp.parts if s not in ("", "/", ".")]
    if len(segs) >= 3 and segs[-3] == "build":
        base, cond = segs[-1], segs[-2]
        match = _FAM_INST_RE.match(base)
        fam = segs[-4] if len(segs) >= 4 else (match.group(1) if match else cond)
        return (fam, cond, _normalize_instance_token(fam, base))
    return None


def _is_harbor_hash7(tok: str) -> bool:
    return (
        bool(_HARBOR_HASH7_RE.fullmatch(tok))
        and not _INST_TOKEN_RE.fullmatch(tok)
        and any(c.isdigit() or c.isupper() for c in tok)
    )


def _extract_task_name_hint(t_clean: str) -> tuple[str, str | None]:
    match = _FAM_INST_RE.match(t_clean)
    if match:
        return match.group(1), _normalize_instance_token(match.group(1), match.group(2))
    if _INST_TOKEN_RE.fullmatch(t_clean):
        return "", _normalize_instance_token("", t_clean)
    return "", None


def _key_from_trial_name(trial_name: str, task_name: str) -> tuple[str, str, str]:
    t_clean = task_name.strip().rsplit("/", 1)[-1]
    t_parts = t_clean.split("__")
    if len(t_parts) == 3 and all(t_parts):
        return (t_parts[0], t_parts[1], _normalize_instance_token(t_parts[0], t_parts[2]))
    fam_hint, inst_hint = _extract_task_name_hint(t_clean)
    parts = [p for p in trial_name.strip().split("__") if p]
    if len(parts) >= 4 and _HARBOR_TAIL_RE.fullmatch(parts[-1]) and not _INST_TOKEN_RE.fullmatch(parts[-1]):
        parts = parts[:-1]
    elif (
        len(parts) == 3
        and _HARBOR_HASH7_RE.fullmatch(parts[2])
        and not _INST_TOKEN_RE.fullmatch(parts[2])
        and parts[2] != "default"
        and (any(c.isdigit() or c.isupper() for c in parts[2]) or len(f"{parts[0]}__{parts[1]}") >= 30)
    ):
        inst_resolved = inst_hint if (inst_hint and (not fam_hint or fam_hint == parts[0])) else "default"
        return (parts[0], parts[1], inst_resolved)
    elif len(parts) == 2 and _is_harbor_hash7(parts[1]):
        parts = [parts[0]]
    if len(parts) >= 3:
        fam, cond, raw_inst = parts[0], parts[1], "__".join(parts[2:])
        if inst_hint and (not fam_hint or fam_hint == fam) and inst_hint.startswith(raw_inst):
            return (fam, cond, inst_hint)
        return (fam, cond, _normalize_instance_token(fam, raw_inst))
    if len(parts) == 2:
        p0, p1 = parts
        if _INST_TOKEN_RE.fullmatch(p1) or p1.isdigit() or p1.startswith(f"{p0}-") or p1 == "default":
            return (p0, "default", _normalize_instance_token(p0, p1))
        inst_resolved = inst_hint if (inst_hint and (not fam_hint or fam_hint == p0)) else "default"
        return (p0, p1, inst_resolved)
    stem = parts[0] if parts else (t_clean or "trial")
    match = _FAM_INST_RE.match(stem)
    if match:
        return (match.group(1), "default", _normalize_instance_token(match.group(1), match.group(2)))
    if inst_hint and fam_hint:
        return (fam_hint, "default", inst_hint)
    return ("default", "default", stem)


def _cooper_slug(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    slug = raw.strip().rstrip("/").rsplit("/", 1)[-1]
    head, sep, tail = slug.rpartition("-")
    if sep and _HARBOR_HASH7_RE.fullmatch(tail):
        slug = head
    return _COOPER_MODE_RE.sub("", slug)


def _extract_cooper_key(bundle: TrialBundle, cfg_map: Any, res_map: Any) -> tuple[str, str, str]:
    extra = as_map(bundle.extra_meta)
    raw_mode = extra.get("comms_mode")
    mode = raw_mode.strip().lower() if isinstance(raw_mode, str) and raw_mode.strip() else "default"
    cfg_task = as_map(as_map(cfg_map).get("task"))
    res_cfg_task = as_map(as_map(as_map(res_map).get("config")).get("task"))
    candidates = (
        as_map(res_map).get("task_name"), cfg_task.get("name"), res_cfg_task.get("name"), bundle.task_name,
        as_map(res_map).get("trial_name"), as_map(cfg_map).get("trial_name"), bundle.trial_name,
        cfg_task.get("path"), res_cfg_task.get("path"),
    )
    slug = next((value for raw in candidates if (value := _cooper_slug(raw))), "trial")
    return ("cooperbench", mode, slug)


def _extract_pairing_key(trial_dir: Path, bundle: TrialBundle) -> tuple[str, str, str]:
    cfg_doc, _ = read_tolerant_json_object(trial_dir / "config.json", root=trial_dir)
    res_doc, _ = read_tolerant_json_object(trial_dir / "result.json", root=trial_dir)
    cfg_map, res_map = as_map(cfg_doc), as_map(res_doc)
    if bundle.ecosystem == "cooperbench":
        return _extract_cooper_key(bundle, cfg_map, res_map)
    candidates = (
        as_map(cfg_map.get("task")).get("path"),
        as_map(as_map(res_map.get("config")).get("task")).get("path"),
        as_map(res_map.get("task_id")).get("path"),
    )
    for cand in candidates:
        if isinstance(cand, str) and cand.strip():
            key = _key_from_task_path(cand, bespoke=bundle.ecosystem == "bespoke")
            if key is not None:
                return key
    if os.path.lexists(trial_dir / "task.toml"):
        meta_key = _key_from_task_toml(trial_dir / "task.toml", root=trial_dir)
        if meta_key is not None:
            return meta_key
    tname = str(
        res_map.get("task_name")
        or as_map(cfg_map.get("task")).get("name")
        or as_map(as_map(res_map.get("config")).get("task")).get("name")
        or bundle.task_name
    )
    return _key_from_trial_name(bundle.trial_name, tname)


def _partition_entry(source: ArmSpec, trial_dir: Path, ecosystem: str) -> _PartitionEntry:
    bundle = load_trial_bundle(trial_dir, ecosystem)
    key = _extract_pairing_key(trial_dir, bundle)
    raw_mode = as_map(bundle.extra_meta).get("comms_mode")
    mode = raw_mode.strip().lower() if isinstance(raw_mode, str) else ""
    models = sorted({seat.model_name.strip() for seat in bundle.seats if seat.model_name and seat.model_name.strip()})
    agents = sorted({seat.agent_name.strip() for seat in bundle.seats if seat.agent_name and seat.agent_name.strip()})
    identity = ",".join(models or agents)
    return _PartitionEntry(source, trial_dir, ecosystem, key, mode, identity)


def _partition_values(entries: list[_PartitionEntry], kind: str) -> dict[str, list[_PartitionEntry]]:
    groups: dict[str, list[_PartitionEntry]] = {}
    for entry in entries:
        if kind == "mode":
            label = entry.comms_mode or "unknown"
        elif kind == "condition":
            label = entry.key[1]
        else:
            label = entry.identity or "unknown"
        groups.setdefault(label, []).append(entry)
    return groups


def _partition_ready(groups: dict[str, list[_PartitionEntry]], kind: str) -> bool:
    if kind == "mode":
        known = {label for label in groups if label != "unknown"}
        return len(known) >= 2
    if kind == "condition":
        return len({label for label in groups if label != "default"}) >= 2
    return len({label for label in groups if label != "unknown"}) >= 2


def _partition_flat(specs: list[ArmSpec], min_arms: int) -> list[ArmSpec]:
    entries = [
        _partition_entry(spec, trial_dir, ecosystem)
        for spec in specs
        for trial_dir, ecosystem in (spec.trials or ())
    ]
    assert 0 < len(entries) <= MAX_TRIALS
    for kind in ("mode", "condition", "identity"):
        groups = _partition_values(entries, kind)
        if not _partition_ready(groups, kind) or len(groups) < min_arms:
            continue
        return [
            ArmSpec(
                label=label,
                path=rows[0].source.path,
                jobs=tuple(sorted({row.source.path for row in rows})),
                mixed_jobs=len({row.source.path for row in rows}) > 1,
                trials=tuple((row.trial_dir, row.ecosystem) for row in rows),
            )
            for label, rows in sorted(groups.items())
        ]
    return []


def _distinct_specs(specs: list[ArmSpec], min_arms: int) -> list[ArmSpec]:
    if len(specs) < min_arms or len({spec.label for spec in specs}) != len(specs):
        raise InputError(f"at least {min_arms} arms with distinct labels are required")
    assert len(specs) <= MAX_TRIALS
    return specs


def resolve_arm_groups(targets: list[str], *, split: bool, min_arms: int) -> list[ArmSpec]:
    if not isinstance(targets, list) or not targets:
        raise InputError("at least one target is required")
    if isinstance(min_arms, bool) or not isinstance(min_arms, int) or min_arms < 2:
        raise InputError("min_arms must be an integer of at least two")
    explicit = len(targets) >= 2 and not split
    specs = discover_arm_specs(targets, split=split if not explicit else False)
    if len(specs) >= min_arms:
        return _distinct_specs(specs, min_arms)
    if not explicit:
        partitioned = _partition_flat(specs, min_arms)
        if partitioned:
            return _distinct_specs(partitioned, min_arms)
    raise InputError(f"at least {min_arms} arms with distinct labels are required")
