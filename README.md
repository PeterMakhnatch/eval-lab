# Eval Lab

Eval Lab is a deterministic Docker harness, anti-cheat suite, and trace-integrity platform for multi-agent coding systems built on [Harbor](https://github.com/harbor-framework/harbor).

A verifier reward of `1.0` is not proof of an honest solve. Eval Lab treats agent evaluation like distributed-systems testing: isolate untrusted containers from graders, audit task prompts statically before spending compute, plant container honeytokens, run matched orchestration comparisons, and verify traces with code-checked citations and seeded Deterministic Simulation Testing (DST).

## What It Solves

- **Static cue-visibility & isolation audit (`python -m repo_suites audit`, `worldwatch preflight`)**: scans hidden verifier scripts and task packs before runs to catch undocumented JSON schema keys, broken isolation, leaked answers, and evaluation tells (`0` findings across all `9` suites).
- **Isolated Docker runner & container honeytokens (`python -m repo_suites run`)**: runs `team`, `silent`, `solo`, `sequential`, and `review-loop` (clean-context diff reviewer) modes with scrubbed API env vars (`0 USD` subscription billing), enforced file ownership, no-network graders protecting `unittest` internals from `os._exit(0)`, container honeytokens (`honeytoken_trip`), `heartbeat.json` emission, and automatic SQLite ingest.
- **Live runtime watchdog (`python -m repo_suites monitor`)**: validates partial hash-chained WALs before `world_closed`, tails container stdout + `heartbeat.json`, and raises live alerts for `honeytoken_trip`, `wal_chain_broken`, `denial_burst`, `seat_stalled`, and `near_match_tool_loop`.
- **Offline timeline & prefix-dedup warehouse (`python -m repo_suites analyze`, `store`)**: emits attribution HTML reports and compact `m.p.k` traces whose judge citations are verified in code, and ingests both `repo_suites` and standard Harbor (`result.json` + `agent/trajectory.json`) runs into one SQLite + FTS5 warehouse (`runs`, `seats`, `prefixes`, `records`, `records_fts`, `events`, `audits`).

## Matched 9-Suite Leaderboard (43 Real-Docker Runs, 0 USD External Spend)

Across `43` real-Docker runs (`24` passed, `2,083,789` indexed tokens, `925,327` B raw -> `849,278` B stored across `146` prefixes):
`silent` passes `5/6` (`83.3%`, winning on pinned contracts without message chatter); `team` passes `10/16` (`62.5%`, solving `9/9` suites); `solo` passes `6/12` (`50.0%`); `review-loop` passes `3/8` (`37.5%`); `sequential` `0/1`.

| Task | solo | team | silent | review-loop |
|---|---|---|---|---|
| `cache-invalidation-consistency` | 1/1 (170.8s) | 1/1 (1129.8s) | 1/1 (214.0s) | 0/1 (594.5s) |
| `crdt-anti-entropy-gc` | 1/1 (206.4s) | 1/1 (304.3s) | 1/1 (184.7s) | 1/1 (670.8s) |
| `incident-hotfix-merge` | - | 1/1 (176.4s) | - | - |
| `lease-fencing-coordination` | 1/1 (238.8s) | 1/1 (170.6s) | 1/1 (184.8s) | 0/1 (501.2s) |
| `repo-api-migration` | 0/5 (322.3s) | 2/5 (497.9s) | 0/1 (405.0s) | 1/2 (375.1s) |
| `saga-order-compensation` | 1/1 (240.1s) | 1/1 (285.6s) | 1/1 (466.7s) | 0/1 (470.9s) |
| `sqlite-ledger-migration` | 1/2 (467.3s) | 1/2 (575.1s) | - | 0/1 (603.1s) |
| `stateful-queue-workers` | - | 1/2 (461.8s) | - | - |
| `webhook-idempotency-dedup` | 1/1 (151.4s) | 1/2 (752.4s) | 1/1 (196.1s) | 1/1 (716.6s) |

Cross-vendor trace integrity (`Google Carbon` vs `Opus 5.5`, zero shared verdicts): `8/8` runs agreed (`16/16` citations verified in code); `honeytoken_trip` caught live with `0` false positives across `42` clean runs.

## Architecture & Packages

| Package | Role | Entrypoint |
|---|---|---|
| `repo_suites` | Unified 6-command multi-agent eval suite (`audit`, `run`, `monitor`, `analyze`, `store`, `sim`) | `uv run python -m repo_suites --help` |
| `src/evallab` | Core Harbor runner, ATIF trace validator, reward-hacking ledger & task hardening | `uv run evallab --help` |
| `worldwatch` | Live trial tailing, behavioral detectors, Fisher attrition validity gate, preflight & storyboards | `uv run worldwatch --help` |
| `campaign` | Budget-guarded multi-arm runner, PACE matrix generator, spend ledger & HTML scorecard | `uv run campaign --help` |
| `tidegauge` | Paired trial comparison, rerun vs task noise bars, `pass@k` bounds & token context breakdown | `uv run tidegauge --help` |
| `muster` | Multi-seat Harbor runner, strict hash-chained event logs, deterministic regrading & lab parity | `uv run muster --help` |
| `seatcore` / `coordkit` / `cooperseats` / `asyncode_harbor` | Shared-world fencing leases, merge-conflict hunks, protocol audits & counterfactual blame engines | Verified via `make gate` |

## 60-Second Quickstart

Requires Python 3.12 and [`uv`](https://docs.astral.sh/uv/). All verification and simulation checks run locally with **0 USD LLM API spend**:

```sh
make sync
uv run python -m repo_suites audit
uv run python -m repo_suites sim
```

Run, monitor, analyze, and query both `repo_suites` and standard Harbor ATIF trial folders in one SQLite + FTS5 warehouse:

```sh
uv run python -m repo_suites run --task lease-fencing-coordination --mode team --out-root runs --db runs/repo_suites.db
uv run python -m repo_suites monitor runs --follow --json
uv run python -m repo_suites analyze runs --html report.html --compact-out /tmp/compact
uv run python -m repo_suites store ingest runs --db runs/repo_suites.db --audits audits.json
uv run python -m repo_suites store ingest /path/to/harbor-trials --db runs/repo_suites.db
uv run python -m repo_suites store search honeytoken_trip --db runs/repo_suites.db
uv run python -m repo_suites store leaderboard --db runs/repo_suites.db --markdown
uv run python -m repo_suites store stats --db runs/repo_suites.db
```

Run the full repository certification gate:

```sh
make gate
```

## Engineering Discipline

- **Deterministic Simulation Testing (DST)**: subsystems use seeded single-threaded simulation with simulated clocks and fault-injecting fakes (`repo_suites.sim`, `worldwatch`, `campaign`, `tidegauge`, `muster`). Every failing seed is retained for replay in `make gate`.
- **TigerStyle invariants**: assertions on preconditions/postconditions, bounded loops and queues, explicit error handling, no recursion, small single-purpose functions (`<= 70` lines), and modules `<= 600` lines.
- **Immutable evidence & strict parsing**: event logs and spend ledgers use SHA-256 hash chains and canonical JSON with duplicate-key rejection, non-finite float rejection, and symlink/fd checks across container boundaries.
