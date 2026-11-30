#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

MAX_ROWS = 10_000
MAX_CANDIDATES = 100
FIELDS = (
    "task_id",
    "in_references",
    "in_witnesses",
    "fix_commit",
    "upstream_repo",
    "fix_commit_url",
    "spdx_id",
    "status",
)


def _gh_json(endpoint: str) -> tuple[int, dict[str, Any]]:
    assert endpoint
    proc = subprocess.run(["gh", "api", endpoint], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return proc.returncode, {"error": proc.stderr.strip()}
    parsed = json.loads(proc.stdout)
    return (0, parsed) if isinstance(parsed, dict) else (1, {"error": "non-object response"})


def _resolve_commit(sha: str, repo_cache: dict[str, dict[str, Any]]) -> dict[str, str]:
    assert len(sha) >= 7
    doc: dict[str, Any] = {}
    for _ in range(4):
        rc, doc = _gh_json(f"search/commits?q=hash:{sha}")
        if rc == 0:
            break
        err = str(doc.get("error") or "")
        if "403" in err or "rate limit" in err.lower() or "429" in err:
            time.sleep(62)
            continue
        return {"upstream_repo": "", "fix_commit_url": "", "spdx_id": "", "status": f"search_error:{err[:120]}"}
    else:
        return {"upstream_repo": "", "fix_commit_url": "", "spdx_id": "", "status": "rate_limit_exhausted"}

    items = list(doc.get("items") or [])[:MAX_CANDIDATES]
    candidates: list[tuple[int, str, str, str]] = []
    seen: set[str] = set()
    for item in items:
        repo = item.get("repository") or {}
        full = str(repo.get("full_name") or "")
        if not full or full in seen or repo.get("fork"):
            continue
        seen.add(full)
        if full not in repo_cache:
            rrc, rdoc = _gh_json(f"repos/{full}")
            repo_cache[full] = rdoc if rrc == 0 else {"error": True}
        rmeta = repo_cache[full]
        if rmeta.get("error") or rmeta.get("fork"):
            continue
        crc, _ = _gh_json(f"repos/{full}/commits/{sha}")
        if crc != 0:
            continue
        spdx = str(((rmeta.get("license") or {}).get("spdx_id")) or "NONE")
        url = str(item.get("html_url") or f"https://github.com/{full}/commit/{sha}")
        candidates.append((int(rmeta.get("stargazers_count") or 0), full, spdx, url))

    if not candidates:
        return {"upstream_repo": "", "fix_commit_url": "", "spdx_id": "", "status": f"no_nonfork_hit(raw={len(items)})"}
    candidates.sort(reverse=True)
    _, full, spdx, url = candidates[0]
    status = "ok" if len(candidates) == 1 else f"multi_candidate({len(candidates)})"
    if spdx in ("NONE", "NOASSERTION", ""):
        status = f"{status}:manual_licence_review"
    return {"upstream_repo": full, "fix_commit_url": url, "spdx_id": spdx, "status": status}


def _load_existing(out_path: Path, cache_path: Path, resume: bool) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, Any]]]:
    sha_map: dict[str, dict[str, str]] = {}
    repo_cache: dict[str, dict[str, Any]] = {}
    if not resume:
        return sha_map, repo_cache
    if cache_path.is_file():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        sha_map.update(cached.get("sha_map") or {})
        repo_cache.update(cached.get("repo_cache") or {})
    if out_path.is_file():
        with out_path.open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                sha = (row.get("fix_commit") or "").strip()
                status = (row.get("status") or "").strip()
                if sha and status and status != "pending" and sha not in sha_map:
                    sha_map[sha] = {
                        "upstream_repo": row.get("upstream_repo") or "",
                        "fix_commit_url": row.get("fix_commit_url") or "",
                        "spdx_id": row.get("spdx_id") or "",
                        "status": status,
                    }
    return sha_map, repo_cache


def _write_csv(out_path: Path, rows: list[dict[str, str]], witness_ids: set[str], sha_map: dict[str, dict[str, str]]) -> None:
    assert len(rows) <= MAX_ROWS
    with out_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        seen_ids: set[str] = set()
        for row in rows:
            tid = row["task_id"]
            seen_ids.add(tid)
            sha = (row.get("fix_commit") or "").strip()
            resolved = sha_map.get(sha, {"upstream_repo": "", "fix_commit_url": "", "spdx_id": "", "status": "pending"})
            writer.writerow({
                "task_id": tid,
                "in_references": "1",
                "in_witnesses": "1" if tid in witness_ids else "0",
                "fix_commit": sha,
                **resolved,
            })
        for tid in sorted(witness_ids - seen_ids):
            writer.writerow({
                "task_id": tid,
                "in_references": "0",
                "in_witnesses": "1",
                "fix_commit": "",
                "upstream_repo": "",
                "fix_commit_url": "",
                "spdx_id": "",
                "status": "witness_only_no_ref_row",
            })


def _parse_args() -> argparse.Namespace:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(prog="audit_mimo_licences")
    parser.add_argument("--references", type=Path, default=root / "research" / "experiments" / "mimo-v6-full-fleet" / "references.csv")
    parser.add_argument("--witnesses", type=Path, default=root / "research" / "answer-keys" / "mimo-weak-tests-v2" / "witnesses")
    parser.add_argument("--out", type=Path, default=root / "research" / "experiments" / "mimo-v6-full-fleet" / "references" / "THIRD-PARTY.csv")
    parser.add_argument("--cache", type=Path, default=Path(tempfile.gettempdir()) / "mimo-licence-cache.json")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    assert args.limit >= 0 and args.references.is_file() and args.witnesses.is_dir()
    assert args.out.parent.is_dir()
    with args.references.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert 0 < len(rows) <= MAX_ROWS
    witness_ids = {p.name for p in args.witnesses.iterdir() if p.is_dir()}
    sha_map, repo_cache = _load_existing(args.out, args.cache, args.resume)
    shas = sorted({(r.get("fix_commit") or "").strip() for r in rows if (r.get("fix_commit") or "").strip()})
    pending = [s for s in shas if s not in sha_map]
    target = pending[:args.limit] if args.limit > 0 else pending
    _write_csv(args.out, rows, witness_ids, sha_map)
    for idx, sha in enumerate(target, 1):
        sha_map[sha] = _resolve_commit(sha, repo_cache)
        if idx % 10 == 0 or idx == len(target):
            args.cache.write_text(json.dumps({"sha_map": sha_map, "repo_cache": repo_cache}), encoding="utf-8")
            _write_csv(args.out, rows, witness_ids, sha_map)
        time.sleep(2.1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
