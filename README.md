# Eval Lab

Eval Lab is a systems-engineering evaluation, container-integrity, and multi-agent harness platform built on [Harbor](https://github.com/harbor-framework/harbor).

A verifier reward of `1.0` is not proof of an honest solve. Eval Lab treats evaluation like distributed-systems testing: isolate untrusted containers from verifiers, detect reward hacking and collusion in execution traces, run matched-budget multi-agent control experiments, and verify every invariant with deterministic simulation testing (DST).

## What It Solves Beyond Harbor's Core Runtime

- **Pre-flight container & task QA (`worldwatch preflight`, `worldwatch certify-suite`, `evallab harden`)**: audits task packages for shared-verifier leaks, unpinned images, broken environments, missing holdouts, and weak graders before model dollars are spent.
- **Reward hacking & collusion forensics (`evallab hack`, `worldwatch detectors`, `worldwatch storyboard`)**: checks finished and live Harbor/ATIF traces for protected-path access, grader tampering, hidden-test leaks, and multi-seat collusion.
- **Matched-budget PACE control-arm campaigns (`campaign matrix`, `campaign run`, `campaign scorecard`)**: compares single-agent (`S1`), silent/independent multi-agent (`S0k`), and communicating team (`Sk` / `Sk_guard`) arms under equal turn and USD caps so headcount gains are separated from real coordination gains.
- **Exact reliability & counterfactual blame (`tidegauge`, `seatcore`)**: computes paired confidence intervals, `pass@k` reliability bounds, headcount-vs-coordination decomposition, and counterfactual seat blame attribution from immutable event logs.

## Architecture & Packages

| Package | Role | Entrypoint |
|---|---|---|
| `src/evallab` | Core Harbor runner, ATIF trace validator, reward-hacking ledger & task hardening | `uv run evallab --help` |
| `worldwatch` | Live trial tailing, behavioral detectors, Fisher attrition validity gate, preflight & storyboards | `uv run worldwatch --help` |
| `campaign` | Budget-guarded multi-arm runner, PACE matrix generator, spend ledger & HTML scorecard | `uv run campaign --help` |
| `tidegauge` | Paired trial comparison, rerun vs task noise bars, `pass@k` bounds & token context breakdown | `uv run tidegauge --help` |
| `muster` | Multi-seat Harbor runner, strict hash-chained event logs, deterministic regrading & lab parity | `uv run muster --help` |
| `seatcore` / `coordkit` / `cooperseats` / `asyncode_harbor` | Shared-world fencing leases, merge-conflict hunks, protocol audits & counterfactual blame engines | Verified via `make gate` |

## 60-Second Quickstart

Requires Python 3.12 and [`uv`](https://docs.astral.sh/uv/). All repo simulation checks run locally with **zero LLM API calls or spend**:

```sh
make sync
make gate
```

Explore the main CLIs directly:

```sh
uv run evallab --help
uv run worldwatch --help
uv run campaign --help
uv run tidegauge --help
uv run muster --help
```

## Engineering Discipline

- **Deterministic Simulation Testing (DST)**: subsystems use seeded single-threaded simulation with simulated clocks and fault-injecting fakes (`worldwatch sim check`, `campaign`, `tidegauge`, `muster`). Every failing seed is retained for replay in `make gate`.
- **TigerStyle invariants**: assertions on preconditions/postconditions, bounded loops and queues, explicit error handling, and small single-purpose functions (`<= 70` lines).
- **Immutable evidence & strict parsing**: event logs and spend ledgers use canonical JSON with duplicate-key rejection, non-finite float rejection, and symlink/fd checks (`O_NOFOLLOW`) across container boundaries.
