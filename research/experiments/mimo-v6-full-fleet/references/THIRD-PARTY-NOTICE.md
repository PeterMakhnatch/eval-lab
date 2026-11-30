# Third-Party Licence Notice (MiMo Reference Patches & Witness Files)

The `567` patch files in `research/experiments/mimo-v6-full-fleet/references/*.patch`
and the `207` witness files (`111` task directories) in
`research/answer-keys/mimo-weak-tests-v2/witnesses/` derive from third-party
open-source repositories referenced by Xiaomi's `XiaomiMiMo/MiMo-V2.6-RL-oss`
task set (`fix_commit` SHAs recorded in `references.csv`).

Those third-party patches and witness files are **NOT** licensed under this
repository's Apache-2.0 `LICENSE`. Each file remains subject to the upstream
licence of its source repository.

## Current audit status (`THIRD-PARTY.csv`)

Per-task provenance and upstream SPDX metadata are tracked in
`research/experiments/mimo-v6-full-fleet/references/THIRD-PARTY.csv`:

- Total reference tasks covered: `567` (`111` also appear in `witnesses/`, all `111` accounted for).
- Resolved in the `2026-11-29` GitHub commit-search snapshot: `60 / 567`
  (`507` remain `status=pending` due to GitHub's 30 req/min commit-search rate limit).
- SPDX breakdown across the `60` resolved tasks:
  - `MIT`: `21`
  - `Apache-2.0`: `18`
  - `BSD-3-Clause`: `12`
  - `BSD-2-Clause`: `2`
  - `NOASSERTION`: `4` (`DataDog/dd-trace-js`, `Theano/Theano` x2, `pydicom/pydicom` — manual review required)
  - `LGPL-3.0`: `1` (`format-code-task-000784` -> `deeplook/svglib`)
  - `no_nonfork_hit(raw=0)`: `2` (`format-code-task-000525`, `format-code-task-001849`)

## Known copyleft exposure from prior 20-task pre-audit

An earlier 20-task manual pre-audit (tracked in `research-context` `LICENSE-CHECK.md`)
also identified GPL/AGPL upstream repositories inside the `567`-task cohort:
- `OSMNames` (`GPL-3.0`)
- `Scoary` (`GPL-3.0`)
- `rotki` (`AGPL-3.0`)

Any GPL, AGPL, LGPL, `NOASSERTION`, or unresolved (`pending`) patch or witness
file requires upstream licence/source-offer compliance or removal/replacement
with a clean-room pointer (`fix_commit` SHA + upstream repo link only) before
external redistribution.

## Completing the remaining rows offline-resumable

Run from the repository root with authenticated `gh`:

```bash
python3 scripts/audit_mimo_licences.py --resume
```
