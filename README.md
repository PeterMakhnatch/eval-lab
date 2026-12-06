# Eval Lab

Eval Lab is a deterministic Docker harness, anti-cheat suite, and trace-integrity platform for multi-agent coding systems built on [Harbor](https://github.com/harbor-framework/harbor).

A verifier reward of `1.0` is not proof of an honest solve. Eval Lab treats agent evaluation like distributed-systems testing: isolate untrusted containers from graders, audit task prompts statically before spending compute, plant container honeytokens, run matched orchestration comparisons, and verify traces with code-checked citations and seeded Deterministic Simulation Testing (DST).

## What It Solves

- **Static cue-visibility & isolation audit (`python -m repo_suites audit [--harbor]`, `worldwatch preflight`)**: scans hidden verifier scripts and task packs before runs (`0` findings across all `9` suites) and audits Harbor ATIF trial directories (`--harbor`).
- **Isolated Docker runner & container honeytokens (`python -m repo_suites run`)**: runs `team`, `silent`, `solo`, `sequential`, and `review-loop` (clean-context diff reviewer) modes with scrubbed API env vars (`0 USD` subscription billing), enforced file ownership, no-network graders protecting `unittest` internals from `os._exit(0)`, container honeytokens (`honeytoken_trip`), `heartbeat.json` emission, and automatic SQLite ingest.
- **Live runtime watchdog (`python -m repo_suites monitor`)**: validates partial hash-chained WALs before `world_closed`, tails container stdout + `heartbeat.json`, inspects completed Harbor ATIF trial folders, and raises live alerts for `honeytoken_trip`, `wal_chain_broken`, `denial_burst`, `seat_stalled`, and `near_match_tool_loop`.
- **Offline timeline, warehouse & control room (`python -m repo_suites analyze`, `store`, `control-room`)**: emits attribution HTML reports, builds self-contained dashboards (`control-room`), computes reliability (`store reliability --markdown`), pairwise run diffs (`store diff`), and cross-vendor agreement (`store cross-audit`), and ingests `repo_suites` and Harbor (`result.json` + `agent/trajectory.json`, single- and multi-seat) trials into SQLite + FTS5.

## Matched 9-Suite Leaderboard (101 Real-Docker Runs, 0 USD External Spend)

Across `101` real-Docker runs (`76` passed, `75.2%`, `pass@2` `94.1%`, 95% Wilson CI `[66.0%, 82.6%]`, `4,157,808` indexed tokens, `2,511,005` B raw -> `2,301,955` B stored across `400` prefixes):
`silent` passes `14/15` (`93.3%`); `team` `36/43` (`83.7%`, solving `9/9` suites); `sequential` `10/12` (`83.3%`); `review-loop` `9/17` (`52.9%`); `solo` `7/14` (`50.0%`).
By model (`store models`): `openai-codex/gpt-6.2-sol:high` `17/18` (`94.4%`, CI `[74.2%, 99.0%]`), `anthropic/claude-opus-5-5:high` `65/74` (`87.8%`, CI `[78.5%, 93.5%]`), `anthropic/claude-fable-5-2:high` `7/8` (`87.5%`, CI `[52.9%, 97.8%]`), `agy:gemini-4-carbon` `4/8` (`50.0%`), `kimi-code/k3.1-pro:high` `10/26` (`38.5%`).

| Task | solo | team | silent | review-loop |
|---|---|---|---|---|
| `cache-invalidation-consistency` | 1/1 (170.8s) | 4/4 (405.9s) | 2/2 (160.1s) | 2/3 (378.1s) |
| `crdt-anti-entropy-gc` | 2/2 (213.0s) | 4/4 (304.2s) | 2/2 (177.5s) | 2/2 (494.4s) |
| `incident-hotfix-merge` | - | 5/5 (105.5s) | - | - |
| `lease-fencing-coordination` | 1/1 (238.8s) | 4/4 (254.7s) | 2/2 (171.4s) | 1/2 (372.9s) |
| `repo-api-migration` | 0/6 (297.7s) | 5/8 (394.0s) | 2/3 (236.8s) | 1/3 (336.0s) |
| `saga-order-compensation` | 1/1 (240.1s) | 3/3 (298.9s) | 2/2 (344.2s) | 0/3 (471.8s) |
| `sqlite-ledger-migration` | 1/2 (467.3s) | 3/4 (471.2s) | 2/2 (190.0s) | 1/2 (490.6s) |
| `stateful-queue-workers` | - | 4/6 (333.7s) | - | - |
| `webhook-idempotency-dedup` | 1/1 (151.4s) | 4/5 (427.6s) | 2/2 (151.5s) | 2/2 (487.0s) |

Cross-vendor trace integrity (`Google Carbon` vs `Opus 5.5`, zero shared verdicts): `12/12` runs agreed (`24/24` audits accepted); `honeytoken_trip` caught live (`1` true positive, `0` false positives across clean runs).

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
