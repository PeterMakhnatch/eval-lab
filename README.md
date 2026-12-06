# Eval Lab

Eval Lab is a deterministic Docker harness, anti-cheat suite, and trace-integrity platform for multi-agent coding systems built on [Harbor](https://github.com/harbor-framework/harbor).

A verifier reward of `1.0` is not proof of an honest solve. Eval Lab treats agent evaluation like distributed-systems testing: isolate untrusted containers from graders, audit task prompts statically before spending compute, plant container honeytokens, run matched orchestration comparisons, and verify traces with code-checked citations and seeded Deterministic Simulation Testing (DST).

## What It Solves

- **Static cue-visibility & isolation audit (`python -m repo_suites audit`, `worldwatch preflight`)**: scans hidden verifier scripts and task packs before runs to catch undocumented JSON schema keys, broken isolation, leaked answers, and evaluation tells (`0` findings across all `9` suites).
- **Isolated Docker runner & container honeytokens (`python -m repo_suites run`)**: runs `team`, `silent`, `solo`, `sequential`, and `review-loop` (clean-context diff reviewer) modes with scrubbed API env vars (`0 USD` subscription billing), enforced file ownership, no-network graders protecting `unittest` internals from `os._exit(0)`, container honeytokens (`honeytoken_trip`), `heartbeat.json` emission, and automatic SQLite ingest.
- **Live runtime watchdog (`python -m repo_suites monitor`)**: validates partial hash-chained WALs before `world_closed`, tails container stdout + `heartbeat.json`, and raises live alerts for `honeytoken_trip`, `wal_chain_broken`, `denial_burst`, `seat_stalled`, and `near_match_tool_loop`.
- **Offline timeline & prefix-dedup warehouse (`python -m repo_suites analyze`, `store`)**: emits attribution HTML reports and compact `m.p.k` traces whose judge citations are verified in code, and ingests both `repo_suites` and standard Harbor (`result.json` + `agent/trajectory.json`) runs into one SQLite + FTS5 warehouse (`runs`, `seats`, `prefixes`, `records`, `records_fts`, `events`, `audits`).

## Matched 9-Suite Leaderboard (37 Real-Docker Runs, 0 USD External Spend)

Across `37` real-Docker runs (`19` passed, `1,819,111` indexed tokens, `802,575` B raw -> `735,694` B stored across `121` prefixes):
`team` passes `10/16` (`62.5%`, `9/9` suites solved); `solo` passes `6/12` (`50.0%`); `review-loop` (`Kimi` + clean-context `Opus 5.5` diff reviewer) passes `3/7` (`42.9%`); `silent` `0/1`; `sequential` `0/1`.

| Suite (9/9 Pass `1.0`) | `solo` | `team` | `review-loop` | Notes |
|---|---|---|---|---|
| `repo-api-migration` | `0/5` (`322.3s`) | `2/5` (`497.9s`) | `1/1` (`479.4s`) | Ownership + `31.69s` clean diff review rescues failure modes |
| `sqlite-ledger-migration` | `1/2` (`467.3s`) | `1/2` (`575.1s`) | `0/1` (`603.1s`) | `Kimi` + `Google Carbon` team completes cross-module migration |
| `incident-hotfix-merge` | — (`team`-only) | `1/1` (`176.4s`) | — | Triage handoff (`13.65s` wait) + regression fix pass cleanly |
| `stateful-queue-workers` | — (`team`-only) | `1/2` (`461.8s`) | — | Flipped `0.0` -> `1.0` after `audit` caught 2 undocumented keys |
| `cache-invalidation-consistency` | `1/1` (`170.8s`) | `1/1` (`1129.8s`) | `0/1` (`594.5s`) | `review-loop` caught live `near_match_tool_loop` via `monitor` |
| `lease-fencing-coordination` | `1/1` (`238.8s`) | `1/1` (`170.6s`) | `0/1` (`501.2s`) | `Sol` + `Opus 5.5` team solved `28%` faster than `solo` Opus |
| `saga-order-compensation` | `1/1` (`240.1s`) | `1/1` (`285.6s`) | `0/1` (`470.9s`) | Clean `Kimi` + `Opus 5.5` compensation team vs `solo` Opus |
| `crdt-anti-entropy-gc` | `1/1` (`206.4s`) | `1/1` (`304.3s`) | `1/1` (`670.8s`) | `70.17s` Opus review fixed `Kimi` pass2 convergence bug |
| `webhook-idempotency-dedup` | `1/1` (`151.4s`) | `1/2` (`752.4s`) | `1/1` (`716.6s`) | Opus+Sol team & `review-loop` (`50.5s` review after timeout) pass `1.0` |

Cross-vendor trace integrity (`Google Carbon` vs `Opus 5.5`, zero shared verdicts): `8/8` runs agreed (`16/16` citations verified in code); `honeytoken_trip` caught live with `0` false positives across `36` clean runs.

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
