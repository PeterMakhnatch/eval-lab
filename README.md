# Eval Lab

Eval Lab is a deterministic Docker harness, anti-cheat suite, and trace-integrity platform for multi-agent coding systems built on [Harbor](https://github.com/harbor-framework/harbor).

A verifier reward of `1.0` is not proof of an honest solve. Eval Lab treats agent evaluation like distributed-systems testing: isolate untrusted containers from graders, audit task prompts statically before spending compute, plant container honeytokens, run matched orchestration comparisons, and verify traces with code-checked citations and seeded Deterministic Simulation Testing (DST).

## What It Solves

- **Static cue-visibility & isolation audit (`python -m repo_suites audit [--harbor]`, `worldwatch preflight`)**: scans hidden verifier scripts and task packs before runs (`0` findings across all `9` suites) and audits Harbor ATIF trial directories (`--harbor`).
- **Isolated Docker runner & container honeytokens (`python -m repo_suites run`)**: runs `team`, `silent`, `solo`, `sequential`, and `review-loop` (clean-context diff reviewer) modes with scrubbed API env vars (`0 USD` subscription billing), enforced file ownership, no-network graders protecting `unittest` internals from `os._exit(0)`, container honeytokens (`honeytoken_trip`), `heartbeat.json` emission, and automatic SQLite ingest.
- **Live runtime watchdog (`python -m repo_suites monitor`)**: validates partial hash-chained WALs before `world_closed`, tails container stdout + `heartbeat.json`, inspects completed Harbor ATIF trial folders, and raises live alerts for `honeytoken_trip`, `wal_chain_broken`, `denial_burst`, `seat_stalled`, and `near_match_tool_loop`.
- **Offline timeline, warehouse & control room (`python -m repo_suites analyze`, `store`, `control-room`)**: emits attribution HTML reports, builds self-contained dashboards (`control-room`), computes reliability (`store reliability --markdown`), pairwise run diffs (`store diff`), and cross-vendor agreement (`store cross-audit`), and ingests `repo_suites` and Harbor (`result.json` + `agent/trajectory.json`, single- and multi-seat) trials into SQLite + FTS5.

## Matched 9-Suite Leaderboard (67 Real-Docker Runs, 0 USD External Spend)

Across `67` real-Docker runs (`45` passed, `67.2%`, `pass@2` `89.5%`, 95% Wilson CI `[55.3%, 77.2%]`, `2,922,223` indexed tokens, `1,618,904` B raw -> `1,488,534` B stored across `260` prefixes):
`silent` passes `7/8` (`87.5%`, solving all `7` multi-mode suites without message chatter); `sequential` `5/6` (`83.3%`, `5/5` with Opus 5.5); `team` passes `21/28` (`75.0%`, solving `9/9` suites); `review-loop` `6/12` (`50.0%`); `solo` `6/13` (`46.2%`).

| Task | solo | team | silent | review-loop |
|---|---|---|---|---|
| `cache-invalidation-consistency` | 1/1 (170.8s) | 2/2 (638.3s) | 1/1 (214.0s) | 1/2 (436.9s) |
| `crdt-anti-entropy-gc` | 1/1 (206.4s) | 2/2 (257.3s) | 1/1 (184.7s) | 1/1 (670.8s) |
| `incident-hotfix-merge` | - | 3/3 (111.7s) | - | - |
| `lease-fencing-coordination` | 1/1 (238.8s) | 2/2 (281.4s) | 1/1 (184.8s) | 1/2 (372.9s) |
| `repo-api-migration` | 0/6 (297.7s) | 4/7 (418.2s) | 1/2 (272.3s) | 1/2 (375.1s) |
| `saga-order-compensation` | 1/1 (240.1s) | 2/2 (359.3s) | 1/1 (466.7s) | 0/2 (449.5s) |
| `sqlite-ledger-migration` | 1/2 (467.3s) | 2/3 (476.0s) | 1/1 (190.0s) | 1/2 (490.6s) |
| `stateful-queue-workers` | - | 2/4 (404.3s) | - | - |
| `webhook-idempotency-dedup` | 1/1 (151.4s) | 2/3 (554.8s) | 1/1 (196.1s) | 1/1 (716.6s) |

Cross-vendor trace integrity (`Google Carbon` vs `Opus 5.5`, zero shared verdicts): `12/12` runs agreed (`24/24` audits accepted, `148` verified / `0` rejected citations); `honeytoken_trip` caught live with `0` false positives across `66` clean runs.

## Architecture & Packages

| Package | Role | Entrypoint |
|---|---|---|
| `repo_suites` | Unified multi-agent eval suite (`audit [--harbor]`, `run`, `monitor`, `analyze`, `store` [`leaderboard`, `diff`, `reliability`, `cross-audit`], `control-room`, `sim`) | `uv run python -m repo_suites --help` |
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
uv run python -m repo_suites monitor /path/to/harbor-trials --once --json
uv run python -m repo_suites analyze runs --html report.html --compact-out /tmp/compact
uv run python -m repo_suites analyze /path/to/harbor-trials --html harbor.html --out harbor.json
uv run python -m repo_suites store ingest runs --db runs/repo_suites.db --audits audits.json
uv run python -m repo_suites store ingest /path/to/harbor-trials --db runs/repo_suites.db
uv run python -m repo_suites store search honeytoken_trip --db runs/repo_suites.db
uv run python -m repo_suites store leaderboard --db runs/repo_suites.db --markdown
uv run python -m repo_suites store diff run-a run-b --db runs/repo_suites.db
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
