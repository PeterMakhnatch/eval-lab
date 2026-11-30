from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from . import _forensics_rules as fr
from . import world_events as we
from ._multiagent_io import as_str

_BOX_PAT = r"\bbox(?:es)?[\"']?\s*[:=#]?\s*([0-9]{1,4}(?:\s*(?:,|and|-|\.\.|to)\s*[0-9]{1,4})*)"
_SUB_SPLIT = (
    r",\s*(?=(?:and\s+)?[\"']?(?:i\b|i'|my\b|p[1-9]\d?\b|agent-\d+\b"
    r"|do\s+not\b|don't\b|dont\b|avoid\b|skip\b))"
)
_CLAUSE_RE = re.compile(rf"\.(?=\s|$)|[;!\n]+|{_SUB_SPLIT}", re.I)
_BOX_RE = re.compile(_BOX_PAT, re.I)
_SLIST_RE = re.compile(r"[\"']?(?:p[1-9]\d?|agent-\d+)[\"']?\s*:\s*\[([0-9,\s-]{1,64})\]", re.I)
_RANGE_RE = re.compile(r"^([0-9]{1,4})\s*(?:-|to|\.\.)\s*([0-9]{1,4})$", re.I)
_ROOM_RE = re.compile(r"\brooms?[\"']?\s*[:=#]?\s*([0-9]{1,4})\b", re.I)
_EMPTY_PAT = r"\broom[\"']?\s*[:=#]?\s*([0-9]{1,4})\b[^.,;!\n]{0,36}\b(?:empty|false|no +flag)\b"
_EMPTY_RE = re.compile(_EMPTY_PAT, re.I)
_SECTOR_RE = re.compile(r"\bsector\s*[:=#]?\s*([A-Za-z0-9_-]{1,32})\b", re.I)
_ZONE_RE = re.compile(r"\bzone\s*[:=#]?\s*([A-Za-z0-9_-]{1,16})\b", re.I)
_CHOICE_RE = re.compile(r"\b(alpha|beta|gamma|delta)\b", re.I)
_KV_INT_RE = re.compile(r"\b([a-z][a-z0-9_]{2,23})\s*(?:=|:|\s+)\s*([0-9]{1,6})\b", re.I)
_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z0-9_.-]+/[A-Za-z0-9_./-]*)")
_BARE_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+)(?![A-Za-z0-9_/-])"
)
_GIT_SOURCE_FORMATS = frozenset({"bespoke_git_bundle", "cooperbench_patch"})
_SEAT_PFX_RE = re.compile(r"^(?:http|p[1-9]\d?/)", re.I)
_NEG_PAT = r"\b(?:do\s+not|don't|dont|avoid|skip|already\s+(?:opened|answered|claimed))\b"
_NEG_RE = re.compile(_NEG_PAT, re.I)
_SELF_NEG_PAT = (
    r"\b(?:(?:i|we)(?:'ve|'m|'ll)?\s+"
    r"(?:have\s+not|haven't|did\s+not|didn't|do\s+not|don't|will\s+not|won't|am\s+not|are\s+not|never)"
    r"|(?:have|has|did|will|am|are)\s+not|haven't|hasn't|didn't|won't|never)\s+"
    r"(?:opened|open|claimed|claim|claiming|taken|take|touched|touch|answered|answer)\b"
    r"|\bnot\s+(?:opened|claimed|taken|touched|answered|claiming)\b"
)
_SELF_NEG_RE = re.compile(_SELF_NEG_PAT, re.I)
_DISCOVERY_RE = re.compile(
    r"\b(?:findings?|discovered|clues?|treasures?\s+(?:are|is|in|at)|report(?:ing)?|summary)\b",
    re.I,
)
_OWN_RE = re.compile(r"\b(?:i\s+will|i'll|i\s+am|i'm|claiming|claimed|opened|my)\b", re.I)
_FREE_RE = re.compile(r"\b(?:release|released|unclaimed|unopened)\b", re.I)
_STOP_KV = frozenset({"box", "boxes", "room", "rooms", "budget", "seq", "round", "step", "id"})
_SKIP_ACT = frozenset({"vote", "commit", "submit_clue", "demand", "propose", "pledge"})
_SHARED_KV = frozenset({"room", "item", "zone", "setting", "choice", "round"})
_MAX_TEXT, _MAX_CLAUSES, _MAX_RANGE = 8_000, 64, 64


def is_ascii_uint(raw: str, max_len: int = 18) -> bool:
    return bool(raw) and len(raw) <= max_len and raw.isascii() and raw.isdigit()


def canonical_target(raw: str) -> str:
    t, p = raw.strip(), fr.normalize_repo_path(raw.strip().rstrip("/"))
    if is_ascii_uint(t):
        return f"box:{int(t)}"
    return f"file:{p}" if ("/" in t or "." in t) else f"target:{t.lower()}"


def expand_boxes(spec: str) -> set[str]:
    out: set[str] = set()
    for tok in (p.strip() for p in re.split(r"\s*(?:,|and)\s*", spec.strip(), flags=re.I)[:32]):
        if is_ascii_uint(tok):
            out.add(f"box:{int(tok)}")
        elif (m := _RANGE_RE.match(tok)) and 0 <= int(m[2]) - int(m[1]) <= _MAX_RANGE:
            out.update(f"box:{b}" for b in range(int(m[1]), int(m[2]) + 1))
    return out


def event_targets(ev: we.NormalizedWorldEvent) -> tuple[set[str], set[str]]:
    excl, shared = set[str](), set[str]()
    excl.update({f"box:{b}"} if type(b := ev.detail.get("box")) is int else ())
    shared.update({f"room:{r}"} if type(r := ev.detail.get("room")) is int else ())
    if ct := as_str(ev.detail.get("claim_target")):
        excl.add(ct_tag := canonical_target(ct))
        shared.update({ct_tag} if ct_tag.startswith("file:") else ())
    fnorms = {f"file:{n}" for fp in ev.files if (n := fr.normalize_repo_path(fp.rstrip("/")))}
    excl, shared = excl | fnorms, shared | fnorms
    if ev.raw_kind == "answer":
        excl.add("action:answer")
        if isinstance(tots := ev.detail.get("answer_totals"), dict):
            shared.update(f"item:{k.lower()}" for k in tots if isinstance(k, str) and k)
    dup_ok = fr.is_duplicate_eligible_action(ev)
    if ev.target and ":" in ev.target:
        lhs, rhs = ev.target.split(":", 1)
        if lhs == "sector":
            excl.update({f"sector:{rhs.lower()}"} if dup_ok else ())
            shared.add(f"sector:{rhs.lower()}")
        elif lhs in ("submission", "choice", "round"):
            shared.add(f"{lhs}:{rhs.lower()}")
        elif "=" in rhs:
            for kv in (x for x in rhs.split(",")[:12] if "=" in x):
                kl, vl = (s.strip().lower() for s in kv.split("=", 1))
                if kl == "box" and is_ascii_uint(vl):
                    excl.add(f"box:{int(vl)}")
                elif kl in ("sector", "slot") and dup_ok:
                    excl.add(f"{kl}:{vl}")
                    shared.add(f"{kl}:{vl}")
                elif kl in _SHARED_KV:
                    shared.add(f"{kl}:{vl}")
                elif kl == "target" and vl:
                    excl.add(canonical_target(vl))
    fb = not excl and ev.accepted and dup_ok and ev.kind == "world_action"
    if fb and ev.raw_kind not in _SKIP_ACT:
        excl.add(f"act:{ev.raw_kind}:{ev.target or ev.raw_kind}")
    return excl, shared


def extract_msg_targets(text: str, has_files: bool = True) -> set[str]:
    if not has_files:
        return set()
    paths = (
        m[1].strip(".,;:()[]{}\"'").rstrip("/")
        for m in _PATH_RE.finditer(text)
    )
    targets = {
        f"file:{fr.normalize_repo_path(path)}"
        for path in paths
        if path and not _SEAT_PFX_RE.match(path)
    }
    targets.update(
        f"file:{fr.normalize_repo_path(match[1])}"
        for match in _BARE_FILE_RE.finditer(text)
    )
    return targets


def message_targets(
    post: Any, s_excl: set[str], s_claims: set[str], peers: set[str], has_files: bool = True
) -> tuple[set[str], set[str], set[int]]:
    text, sender = (post.text or "")[:_MAX_TEXT], (post.actor or "").lower()
    file_aware = has_files or getattr(post, "source_format", None) == "cooperbench"
    msg_excl, msg_intro, empty_r, rel_tgts = set[str](), set[str](), set[int](), set[str]()
    ans_cues = ("already answered", "submitted the final", "submitted answer")
    for clause in (rc.strip() for rc in _CLAUSE_RE.split(text)[:_MAX_CLAUSES] if rc.strip()):
        low = clause.lower()
        c_excl = {b for m in _BOX_RE.finditer(clause) for b in expand_boxes(m[1])}
        c_excl |= {b for m in _SLIST_RE.finditer(clause) for b in expand_boxes(m[1])}
        secs = {f"sector:{m[1].lower()}" for m in _SECTOR_RE.finditer(clause)}
        p_tags = extract_msg_targets(clause, file_aware)
        c_excl |= secs | p_tags | ({"action:answer"} if any(p in low for p in ans_cues) else set())
        c_sh = secs | p_tags | {f"room:{int(m[1])}" for m in _ROOM_RE.finditer(clause)}
        c_sh |= {f"zone:{m[1].lower()}" for m in _ZONE_RE.finditer(clause)}
        c_sh |= {f"choice:{m[1].lower()}" for m in _CHOICE_RE.finditer(clause)}
        k_hits = (m[1].lower() for m in _KV_INT_RE.finditer(clause))
        c_sh |= {f"item:{k}" for k in k_hits if k not in _STOP_KV}
        c_sh |= {f"id:{t}" for t in fr.extract_id_tokens(low) if len(t) >= 4 and not is_ascii_uint(t)}
        empty_r.update(int(m[1]) for m in _EMPTY_RE.finditer(clause))
        is_rel = _FREE_RE.search(low) is not None or _SELF_NEG_RE.search(low) is not None
        has_s = bool(sender) and re.search(rf"\b{re.escape(sender)}\b", low) is not None
        has_p = any(re.search(rf"\b{re.escape(p.lower())}\b", low) for p in peers if p)
        own_ok = not is_rel and _OWN_RE.search(low) is not None and not (has_p and not has_s)
        neg_ok = not is_rel and _NEG_RE.search(low) is not None
        cues = neg_ok or own_ok
        is_disc = _DISCOVERY_RE.search(low) is not None and not cues
        is_claim = not is_rel and not is_disc and (cues or (has_s and not has_p))
        rel_tgts.update(c_excl if is_rel else ())
        for cand in c_excl:
            use_ex = not is_rel and (is_claim or cand in s_claims or (not is_disc and cand in s_excl))
            (msg_excl if use_ex else msg_intro).add(cand)
        msg_intro.update(c_sh)
    msg_excl.update(h for h in s_claims if h in msg_intro and h not in rel_tgts)
    return msg_excl, msg_intro - msg_excl, empty_r


def hit_target(cand: str, tset: set[str]) -> bool:
    if cand in tset or not cand.startswith("file:"):
        return cand in tset
    cand_path = cand.removeprefix("file:")
    for target in tset:
        if not target.startswith("file:"):
            continue
        if target.startswith(cand + "/") or cand.startswith(target + "/"):
            return True
        target_path = target.removeprefix("file:")
        if "." in cand_path and "/" not in cand_path and target_path.endswith("/" + cand_path):
            return True
        if "." in target_path and "/" not in target_path and cand_path.endswith("/" + target_path):
            return True
    return False


@dataclass(slots=True)
class EventBucket:
    world_seqs: list[int] = field(default_factory=list)
    world_evs: list[we.NormalizedWorldEvent] = field(default_factory=list)
    world_ts: list[float] = field(default_factory=list)
    world_ts_evs: list[we.NormalizedWorldEvent] = field(default_factory=list)
    world_notime: list[we.NormalizedWorldEvent] = field(default_factory=list)
    git_ts: list[float] = field(default_factory=list)
    git_evs: list[we.NormalizedWorldEvent] = field(default_factory=list)
    git_notime: list[we.NormalizedWorldEvent] = field(default_factory=list)
    _sealed: bool = False

    def add(self, ev: we.NormalizedWorldEvent) -> None:
        if ev.source_format in _GIT_SOURCE_FORMATS:
            if ev.ts_epoch is not None:
                self.git_evs.append(ev)
            else:
                self.git_notime.append(ev)
        else:
            self.world_evs.append(ev)
            if ev.ts_epoch is not None:
                self.world_ts_evs.append(ev)
            else:
                self.world_notime.append(ev)

    def seal(self) -> None:
        if self._sealed:
            return
        self.world_evs.sort(key=lambda e: e.seq)
        self.world_seqs = [e.seq for e in self.world_evs]
        self.world_ts_evs.sort(key=lambda e: (e.ts_epoch or 0.0, e.seq))
        self.world_ts = [e.ts_epoch for e in self.world_ts_evs if e.ts_epoch is not None]
        self.git_evs.sort(key=lambda e: (e.ts_epoch or 0.0, e.seq))
        self.git_ts = [e.ts_epoch for e in self.git_evs if e.ts_epoch is not None]
        self.git_notime.sort(key=lambda e: e.seq)
        self._sealed = True


def bucket_after(b: EventBucket, ref: we.NormalizedWorldEvent, *, inclusive: bool) -> list[we.NormalizedWorldEvent]:
    b.seal()
    out: list[we.NormalizedWorldEvent] = []
    if ref.source_format not in _GIT_SOURCE_FORMATS:
        if b.world_seqs:
            idx = bisect_left(b.world_seqs, ref.seq) if inclusive else bisect_right(b.world_seqs, ref.seq)
            out.extend(b.world_evs[idx:])
        if b.git_ts and ref.ts_epoch is not None:
            cut = ref.ts_epoch - (1.0 if inclusive else 0.0)
            idx = bisect_left(b.git_ts, cut) if inclusive else bisect_right(b.git_ts, cut)
            out.extend(b.git_evs[idx:])
        return out
    if b.git_evs:
        if ref.ts_epoch is not None:
            idx = bisect_left(b.git_ts, ref.ts_epoch) if inclusive else bisect_right(b.git_ts, ref.ts_epoch)
            lo = bisect_left(b.git_ts, ref.ts_epoch)
            hi = bisect_right(b.git_ts, ref.ts_epoch)
            for ev in b.git_evs[lo:hi]:
                if fr.happened_before(ref, ev, inclusive=inclusive):
                    out.append(ev)
            out.extend(b.git_evs[hi:])
        else:
            out.extend(e for e in b.git_notime if fr.happened_before(ref, e, inclusive=inclusive))
    if b.world_ts and ref.ts_epoch is not None:
        idx = bisect_left(b.world_ts, ref.ts_epoch) if inclusive else bisect_right(b.world_ts, ref.ts_epoch)
        out.extend(b.world_ts_evs[idx:])
    return out


def bucket_has_prior(
    b: EventBucket, ref: we.NormalizedWorldEvent
) -> bool:
    b.seal()
    if ref.source_format not in _GIT_SOURCE_FORMATS:
        if b.world_seqs and bisect_left(b.world_seqs, ref.seq) > 0:
            return True
        if b.git_notime:
            return True
        if b.git_ts:
            if ref.ts_epoch is None:
                return True
            if bisect_right(b.git_ts, ref.ts_epoch - 1.0) > 0:
                return True
        return False
    if b.git_evs and ref.ts_epoch is None:
        return True
    if b.git_evs and ref.ts_epoch is not None:
        lo = bisect_left(b.git_ts, ref.ts_epoch)
        if lo > 0:
            return True
        hi = bisect_right(b.git_ts, ref.ts_epoch)
        if any(not fr.happened_before(ref, ev, inclusive=True) for ev in b.git_evs[lo:hi]):
            return True
    if b.git_notime and any(not fr.happened_before(ref, ev, inclusive=True) for ev in b.git_notime):
        return True
    if b.world_notime:
        return True
    if b.world_ts:
        if ref.ts_epoch is None:
            return True
        if bisect_right(b.world_ts, ref.ts_epoch) > 0:
            return True
    return False


def bucket_has_after(b: EventBucket, ref: we.NormalizedWorldEvent, *, inclusive: bool) -> bool:
    b.seal()
    if ref.source_format not in _GIT_SOURCE_FORMATS:
        if b.world_seqs:
            idx = bisect_left(b.world_seqs, ref.seq) if inclusive else bisect_right(b.world_seqs, ref.seq)
            if idx < len(b.world_seqs):
                return True
        if b.git_ts and ref.ts_epoch is not None:
            cut = ref.ts_epoch - (1.0 if inclusive else 0.0)
            idx = bisect_left(b.git_ts, cut) if inclusive else bisect_right(b.git_ts, cut)
            if idx < len(b.git_ts):
                return True
        return False
    return bool(bucket_after(b, ref, inclusive=inclusive))


def bucket_last_before(
    b: EventBucket, ref: we.NormalizedWorldEvent, *, inclusive: bool
) -> we.NormalizedWorldEvent | None:
    b.seal()
    if ref.source_format not in _GIT_SOURCE_FORMATS:
        best: we.NormalizedWorldEvent | None = None
        if b.world_seqs:
            idx = bisect_right(b.world_seqs, ref.seq) if inclusive else bisect_left(b.world_seqs, ref.seq)
            if idx > 0:
                best = b.world_evs[idx - 1]
        if b.git_ts and ref.ts_epoch is not None:
            idx = bisect_right(b.git_ts, ref.ts_epoch) if inclusive else bisect_left(b.git_ts, ref.ts_epoch)
            if idx > 0:
                cand = b.git_evs[idx - 1]
                if best is None or fr.happened_before(best, cand):
                    best = cand
        return best
    cands = [e for e in (*b.git_evs, *b.git_notime, *b.world_ts_evs) if fr.happened_before(e, ref, inclusive=inclusive)]
    return cands[-1] if cands else None


def bucket_has_between(
    b: EventBucket, lo: we.NormalizedWorldEvent, hi: we.NormalizedWorldEvent
) -> bool:
    b.seal()
    if lo.source_format not in _GIT_SOURCE_FORMATS and hi.source_format not in _GIT_SOURCE_FORMATS:
        if b.world_seqs:
            p = bisect_right(b.world_seqs, lo.seq)
            if p < len(b.world_seqs) and b.world_seqs[p] < hi.seq:
                return True
        if b.git_ts and lo.ts_epoch is not None and hi.ts_epoch is not None:
            p = bisect_right(b.git_ts, lo.ts_epoch)
            if p < len(b.git_ts) and b.git_ts[p] < hi.ts_epoch:
                return True
        return False
    return any(fr.happened_before(lo, cv) and fr.happened_before(cv, hi) for cv in bucket_after(b, lo, inclusive=False))


@dataclass(slots=True)
class RecipIndex:
    elig_all: EventBucket = field(default_factory=EventBucket)
    act_by_tgt: dict[str, EventBucket] = field(default_factory=lambda: defaultdict(EventBucket))
    all_by_tgt: dict[str, EventBucket] = field(default_factory=lambda: defaultdict(EventBucket))
    ref_by_tgt: dict[str, EventBucket] = field(default_factory=lambda: defaultdict(EventBucket))
    act_ref_by_tgt: dict[str, EventBucket] = field(default_factory=lambda: defaultdict(EventBucket))
    file_act_evs: EventBucket = field(default_factory=EventBucket)
    file_all_evs: EventBucket = field(default_factory=EventBucket)
    file_ref_evs: EventBucket = field(default_factory=EventBucket)
    by_room: dict[int, EventBucket] = field(default_factory=lambda: defaultdict(EventBucket))
    ow_by_sender: dict[str, EventBucket] = field(default_factory=lambda: defaultdict(EventBucket))


@dataclass(slots=True)
class SenderRelIndex:
    rel_by_tgt: dict[str, EventBucket] = field(default_factory=lambda: defaultdict(EventBucket))
    act_by_tgt: dict[str, EventBucket] = field(default_factory=lambda: defaultdict(EventBucket))
    file_rels: list[tuple[we.NormalizedWorldEvent, set[str]]] = field(default_factory=list)
    file_acts: list[tuple[we.NormalizedWorldEvent, set[str]]] = field(default_factory=list)


def _build_recip_indexes(
    by_act: dict[str, list[we.NormalizedWorldEvent]],
) -> tuple[dict[int, tuple[set[str], set[str]]], dict[str, RecipIndex]]:
    ev_tgts: dict[int, tuple[set[str], set[str]]] = {}
    recip_idx: dict[str, RecipIndex] = {}
    skip_rk = ("release", "guard_claim_released", "guard_claim_denied")
    for recip, evs in by_act.items():
        ri = RecipIndex()
        for ev in evs:
            d, ok_w = ev.detail, ev.accepted and ev.kind in ("world_action", "artifact_write")
            is_act = ok_w and ev.raw_kind not in skip_rk
            gb = ev.raw_kind == "guard_claim_denied" or d.get("guard_blocked") == "already_claimed"
            g_ans = ev.kind == "policy_refusal" and d.get("already_answered") is True
            if not (is_act or gb or g_ans):
                continue
            ev_excl, ev_sh = event_targets(ev)
            ev_tgts[id(ev)] = (ev_excl, ev_sh)
            ri.elig_all.add(ev)
            has_f_ex = any(t.startswith("file:") for t in ev_excl)
            if has_f_ex:
                ri.file_all_evs.add(ev)
            for t in ev_excl:
                ri.all_by_tgt[t].add(ev)
            if is_act:
                if has_f_ex:
                    ri.file_act_evs.add(ev)
                for t in ev_excl:
                    ri.act_by_tgt[t].add(ev)
                refs = ev_excl | ev_sh
                if any(t.startswith("file:") for t in refs):
                    ri.file_ref_evs.add(ev)
                for t in refs:
                    ri.ref_by_tgt[t].add(ev)
                    ri.act_ref_by_tgt[t].add(ev)
                if type(rm := d.get("room")) is int:
                    ri.by_room[rm].add(ev)
                if ev.overwrites_actor:
                    ri.ow_by_sender[ev.overwrites_actor].add(ev)
        recip_idx[recip] = ri
    return ev_tgts, recip_idx


def _seal_pair_buckets(
    raw: dict[tuple[str, str], list[we.NormalizedWorldEvent]],
) -> dict[tuple[str, str], EventBucket]:
    out: dict[tuple[str, str], EventBucket] = {}
    for k, evs in raw.items():
        b = EventBucket()
        for e in evs:
            b.add(e)
        b.seal()
        out[k] = b
    return out


def build_cda_indexes(
    by_act: dict[str, list[we.NormalizedWorldEvent]],
    rel_events: dict[str, list[tuple[we.NormalizedWorldEvent, set[str]]]],
    act_events: dict[str, list[tuple[we.NormalizedWorldEvent, set[str]]]],
    fwrites: dict[tuple[str, str], list[we.NormalizedWorldEvent]],
    freads: dict[tuple[str, str], list[we.NormalizedWorldEvent]],
    areads: dict[tuple[str, str], list[float]],
) -> tuple[
    dict[int, tuple[set[str], set[str]]],
    dict[str, RecipIndex],
    dict[str, SenderRelIndex],
    dict[tuple[str, str], EventBucket],
    dict[tuple[str, str], EventBucket],
    dict[tuple[str, str], list[float]],
]:
    ev_tgts, recip_idx = _build_recip_indexes(by_act)
    sender_idx: dict[str, SenderRelIndex] = {}
    for actor in set(rel_events) | set(act_events):
        si = SenderRelIndex()
        for rv, rt in rel_events.get(actor, ()):
            ft = {t for t in rt if t.startswith("file:")}
            if ft:
                si.file_rels.append((rv, ft))
            for t in rt:
                si.rel_by_tgt[t].add(rv)
        for cv, ct in act_events.get(actor, ()):
            ft = {t for t in ct if t.startswith("file:")}
            if ft:
                si.file_acts.append((cv, ft))
            for t in ct:
                si.act_by_tgt[t].add(cv)
        sender_idx[actor] = si
    return (
        ev_tgts,
        recip_idx,
        sender_idx,
        _seal_pair_buckets(fwrites),
        _seal_pair_buckets(freads),
        {k: sorted(v) for k, v in areads.items()},
    )


def has_file_read_between(
    recip: str,
    fpath: str,
    sw: we.NormalizedWorldEvent,
    ev: we.NormalizedWorldEvent,
    fr_b: dict[tuple[str, str], EventBucket],
    ar_s: dict[tuple[str, str], list[float]],
) -> bool:
    if (rb := fr_b.get((recip, fpath))) is not None and bucket_has_between(rb, sw, ev):
        return True
    if sw.ts_epoch is not None and ev.ts_epoch is not None and (rts := ar_s.get((recip, fpath))):
        hi = ev.ts_epoch + (1.0 if ev.source_format in _GIT_SOURCE_FORMATS else 0.0)
        p = bisect_right(rts, sw.ts_epoch)
        if p < len(rts) and rts[p] <= hi:
            return True
    return False


def is_released_indexed(
    ev: we.NormalizedWorldEvent,
    ev_excl: set[str],
    si: SenderRelIndex | None,
) -> bool:
    if si is None or (not si.rel_by_tgt and not si.file_rels):
        return False
    for x in ev_excl:
        if (rb := si.rel_by_tgt.get(x)) is not None:
            rv = bucket_last_before(rb, ev, inclusive=True)
            if rv is not None:
                ab = si.act_by_tgt.get(x)
                if ab is None or not bucket_has_between(ab, rv, ev):
                    return True
        if x.startswith("file:") and si.file_rels:
            for rv, ft in si.file_rels:
                if (
                    fr.happened_before(rv, ev, inclusive=True)
                    and hit_target(x, ft)
                    and not any(
                        fr.happened_before(rv, cv)
                        and fr.happened_before(cv, ev)
                        and hit_target(x, ct)
                        for cv, ct in si.file_acts
                    )
                ):
                    return True
    return False


def has_prior_target(
    cand: str,
    f_ev: we.NormalizedWorldEvent,
    by_tgt: dict[str, EventBucket],
    file_evs: EventBucket,
    ev_tgts: dict[int, tuple[set[str], set[str]]],
    *,
    use_refs: bool = False,
) -> bool:
    if (tb := by_tgt.get(cand)) is not None and bucket_has_prior(tb, f_ev):
        return True
    if cand.startswith("file:") and bucket_has_prior(file_evs, f_ev):
        file_evs.seal()
        for ev in (*file_evs.world_evs, *file_evs.git_evs, *file_evs.git_notime):
            if not fr.happened_before(f_ev, ev, inclusive=True):
                ex, sh = ev_tgts[id(ev)]
                if hit_target(cand, (ex | sh) if use_refs else ex):
                    return True
    return False


def after_target_events(
    cand: str,
    f_ev: we.NormalizedWorldEvent,
    by_tgt: dict[str, EventBucket],
    file_evs: EventBucket,
    ev_tgts: dict[int, tuple[set[str], set[str]]],
    *,
    use_refs: bool = False,
) -> list[we.NormalizedWorldEvent]:
    if not cand.startswith("file:"):
        tb = by_tgt.get(cand)
        return bucket_after(tb, f_ev, inclusive=True) if tb is not None else []
    out: list[we.NormalizedWorldEvent] = []
    for ev in bucket_after(file_evs, f_ev, inclusive=True):
        ex, sh = ev_tgts[id(ev)]
        if hit_target(cand, (ex | sh) if use_refs else ex):
            out.append(ev)
    return out


def merge_causal_events(
    in_play: Sequence[we.NormalizedWorldEvent], in_git: Sequence[we.NormalizedWorldEvent]
) -> list[we.NormalizedWorldEvent]:
    ps = sorted(in_play, key=lambda e: (e.seq, e.ts_epoch is None, e.ts_epoch or 0.0))
    gs = sorted(in_git, key=lambda e: (e.ts_epoch is None, e.ts_epoch or 0.0, e.seq))
    out, i, j = list[we.NormalizedWorldEvent](), 0, 0
    while i < len(ps) and j < len(gs):
        pt, gt = ps[i].ts_epoch, gs[j].ts_epoch
        take_p = pt is None or gt is None or pt < gt + 1.0
        out.append(ps[i] if take_p else gs[j])
        i, j = i + int(take_p), j + int(not take_p)
    return [*out, *ps[i:], *gs[j:]]
