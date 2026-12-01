# Third-Party Licence Notice (MiMo Reference Patches & Witness Files)

The `567` patch files in `research/experiments/mimo-v6-full-fleet/references/*.patch`
and the `207` witness files (`111` task directories) in
`research/answer-keys/mimo-weak-tests-v2/witnesses/` derive from third-party
open-source repositories referenced by Xiaomi's `XiaomiMiMo/MiMo-V2.6-RL-oss`
task set (`fix_commit` SHAs recorded in `references.csv`).

Those third-party patches and witness files are **NOT** licensed under this
repository's Apache-2.0 `LICENSE`. Each file remains subject to the upstream
licence of its source repository.

## Completed audit status (`THIRD-PARTY.csv` — 567 / 567 resolved)

Per-task provenance and upstream SPDX metadata are tracked in
`research/experiments/mimo-v6-full-fleet/references/THIRD-PARTY.csv` (resumable audit
via `python3 scripts/audit_mimo_licences.py --resume` completed `2026-11-30`):

- Total reference tasks covered: `567` (`0` pending, `0` `rate_limit_exhausted`; all `111` witness task directories accounted for).
- Full SPDX breakdown across all `567` tasks:
  - Permissive (`422` total): `MIT` (`169`), `Apache-2.0` (`150`), `BSD-3-Clause` (`79`), `BSD-2-Clause` (`13`), `ISC` (`7`), `MIT-0` (`2`), `CC0-1.0` (`2`)
  - Strong copyleft (`36` total): `GPL-3.0` (`20`), `GPL-2.0` (`8`), `AGPL-3.0` (`8`)
  - Weak copyleft (`12` total): `LGPL-3.0` (`8`), `MPL-2.0` (`4`)
  - Unclassified / manual review (`97` total): `NOASSERTION` (`65`), `NONE` (`11`), `no_nonfork_hit(raw=0)` (`21`)

## Copyleft & manual-review inventory (`48` copyleft + `97` manual review)

The full `567 / 567` sweep confirmed `36` strong-copyleft (`GPL-2.0`, `GPL-3.0`,
`AGPL-3.0`) and `12` weak-copyleft (`LGPL-3.0`, `MPL-2.0`) upstream repositories
inside the cohort — including `OSMNames/OSMNames` (`GPL-2.0`), `AdmiralenOla/Scoary`
(`GPL-3.0`), `rotki/rotki` (`AGPL-3.0` x2), `grafana-cold-storage/oncall`
(`AGPL-3.0` x2), `mealie-recipes/mealie` (`AGPL-3.0`), `mergeability/mergeable`
(`AGPL-3.0`), `opendatateam/udata` (`AGPL-3.0`), `yearn/yearn-vaults-v2`
(`AGPL-3.0`), and `canonical/snapcraft` (`GPL-3.0`).

In the `111` witness subset (`in_witnesses=1`), `5` are strong copyleft
(`AGPL-3.0`: `2`, `GPL-3.0`: `2`, `GPL-2.0`: `1`), `4` are weak copyleft
(`LGPL-3.0`: `2`, `MPL-2.0`: `2`), and `24` require manual review
(`NOASSERTION`: `17`, `NONE`: `3`, empty/`no_nonfork_hit`: `4`).

Any GPL, AGPL, LGPL, MPL, `NOASSERTION`, `NONE`, or unmatched (`no_nonfork_hit`)
patch or witness file requires upstream licence/source-offer compliance or
removal/replacement with a clean-room pointer (`fix_commit` SHA + upstream repo
link only) before any external redistribution.
