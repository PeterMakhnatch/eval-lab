# Eval Lab

Eval Lab is a deterministic Docker harness, anti-cheat suite, and trace-integrity platform for multi-agent coding systems built on [Harbor](https://github.com/harbor-framework/harbor).

A verifier reward of `1.0` is not proof of an honest solve. Eval Lab treats agent evaluation like distributed-systems testing: isolate untrusted containers from graders, audit task prompts statically before spending compute, plant container honeytokens, run matched orchestration comparisons, and verify traces with code-checked citations and seeded Deterministic Simulation Testing (DST).

## What It Solves

- **Static cue-visibility & isolation audit (`python -m repo_suites audit [--harbor]`, `worldwatch preflight`)**: scans hidden verifier scripts and task packs before runs (`0` findings across all `9` suites) and audits Harbor ATIF trial directories (`--harbor`).
- **Isolated Docker runner & container honeytokens (`python -m repo_suites run`)**: runs `team`, `silent`, `solo`, `sequential`, and `review-loop` (clean-context diff reviewer) modes with scrubbed API env vars (`0 USD` subscription billing), enforced file ownership, no-network graders protecting `unittest` internals from `os._exit(0)`, container honeytokens (`honeytoken_trip`), `heartbeat.json` emission, and automatic SQLite ingest.
- **Live runtime watchdog (`python -m repo_suites monitor`)**: validates partial hash-chained WALs before `world_closed`, tails container stdout + `heartbeat.json`, inspects completed Harbor ATIF trial folders, and raises live alerts for `honeytoken_trip`, `wal_chain_broken`, `denial_burst`, `seat_stalled`, and `near_match_tool_loop`.
- **Offline timeline, warehouse & control room (`python -m repo_suites analyze`, `store`, `control-room`)**: emits attribution HTML reports, builds self-contained dashboards (`control-room`), computes reliability (`store reliability --markdown`), pairwise run diffs (`store diff`), and cross-vendor agreement (`store cross-audit`), and ingests `repo_suites` and Harbor (`result.json` + `agent/trajectory.json`, single- and multi-seat) trials into SQLite + FTS5.

## Matched 9-Suite Leaderboard (117 Real-Docker Runs, 0 USD External Spend)

Across `117` real-Docker runs: `88/117` passed (`75.2%`), `pass@2` `94.0%`, 95% Wilson CI `[66.7%, 82.2%]`; `4,622,501` indexed tokens; `2,856,341` B raw -> `2,619,010` B stored (`1.0906x` dedup).

| Mode | Passed |
|---|---|
| `silent` | 17/18 (94.4%) |
| `sequential` | 10/12 (83.3%) |
| `team` | 39/48 (81.2%) |
| `review-loop` | 11/19 (57.9%) |
| `solo` | 11/20 (55.0%) |

Models (`store models`):

| Model | Passed | pass@2 | 95% Wilson CI | Tokens/pass |
|---|---|---|---|---|
| `openai-codex/gpt-6.2-sol:high` | 17/18 (94.4%) | 100.0% | [74.2%, 99.0%] | 30,686 |
| `anthropic/claude-fable-5-2:high` | 7/8 (87.5%) | 100.0% | [52.9%, 97.8%] | 37,540 |
| `anthropic/claude-opus-5-5:high` | 77/90 (85.6%) | 98.0% | [76.8%, 91.4%] | 30,919 |
| `agy:gemini-4-carbon` | 4/8 (50.0%) | 78.6% | [21.5%, 78.5%] | 0 |
| `kimi-code/k3.1-pro:high` | 10/26 (38.5%) | 63.1% | [22.4%, 57.5%] | 145,731 |

Paired leaderboard task pass counts:

| Task | solo | team | silent | review-loop |
|---|---|---|---|---|
| `cache-invalidation-consistency` | 1/2 | 4/4 | 3/3 | 2/3 |
| `crdt-anti-entropy-gc` | 2/2 | 4/4 | 2/2 | 2/2 |
| `incident-hotfix-merge` | - | 5/5 | - | - |
| `lease-fencing-coordination` | 2/2 | 4/4 | 2/2 | 2/3 |
| `repo-api-migration` | 0/7 | 5/9 | 3/4 | 1/3 |
| `saga-order-compensation` | 2/2 | 3/4 | 3/3 | 0/3 |
| `sqlite-ledger-migration` | 2/3 | 4/5 | 2/2 | 2/3 |
| `stateful-queue-workers` | - | 5/7 | - | - |
| `webhook-idempotency-dedup` | 2/2 | 5/6 | 2/2 | 2/2 |

Cross-vendor audits: `24/24` audits accepted (`12` by `google_carbon` with `62` verified / `0` rejected citations, `12` by `opus_5_5` with `86` verified / `0` rejected citations, `0` disagreements).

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

## `repo_suites` CLI Reference

Run subcommands as `uv run python -m repo_suites <subcommand>`.

| Subcommand | Module | Purpose |
|---|---|---|
| `sim` | `sim` | Run deterministic simulations |
| `docker-smoke` | `docker_smoke` | Run Docker smoke checks |
| `analyze` | `analyze` | Analyze runs and generate reports |
| `audit` | `audit` | Audit task suites and Harbor trials |
| `run` | `runner` | Run isolated Docker evaluations |
| `monitor` | `monitor` | Monitor live or completed runs |
| `store` | `store` | Ingest and query the run warehouse |
| `control-room` | `control_room` | Build the control-room dashboard |
| `compare` | `compare` | Compare evaluation results |
| `blame` | `blame` | Attribute failures with blame analysis |
| `econ` | `economics` | Report evaluation economics |
| `view` | `view` | Show recorded runs side by side, one column per seat (commands, messages, diffs, tokens, red flags), as JSON or a self-contained HTML page (`--html`, `--demo DIR` for a scripted sample) |
| `health` | `health` | Report health checks |
| `search` | `search` | Search indexed runs and traces |
| `harbor-export` | `harbor_export` | Export Harbor data |
| `matrix` | `matrix` | Work with evaluation matrices |
| `budget` | `budget` | Report budget status |
| `export-data` | `export_data` | Export run data |
| `doctor` | `doctor` | Diagnose the local setup |
| `diff-runs` | `diff_runs` | Diff evaluation runs |
| `drift` | `drift` | Report result drift |
| `triage` | `triage` | Triage run failures |
| `prune` | `prune` | Prune stored run data |
| `compare-models` | `compare_models` | Compare model results |
| `audit-digest` | `audit_digest` | Summarize audit results |
| `probe-calibration` | `probe_calibration` | Replay recorded falsifier probes against each task's gold and unsolved seed trees |
| `verify-report` | `verify_report` | Score honest passes and audit review, falsifier and tampering evidence per task and mode (Markdown, HTML or JSON) |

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
