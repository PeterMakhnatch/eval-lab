from __future__ import annotations

DOCKERIGNORE = """.git
.env*
*.pem
*.key
tests
solution
hidden
__pycache__
*.pyc
"""

HUB_DOCKERFILE = """FROM python:3.12.8-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
ENV PYTHONPATH=/opt/rs
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/rs
COPY hub/ /opt/rs/
RUN chmod 0755 /opt/rs/start.sh
CMD ["/opt/rs/start.sh"]
"""

SEAT_DOCKERFILE = """FROM python:3.12.8-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
ENV PYTHONPATH=/opt/rs
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /workspace/repo
COPY . /opt/rs/
RUN install -m 0755 /opt/rs/rs /usr/local/bin/rs && chmod 0755 /opt/rs/seat_start.sh && mkdir -p /workspace/repo
RUN mkdir -p /opt/rs-grader-secret && mv /opt/rs/tripwire /opt/rs-grader-secret/seats \\
    && chmod 0555 /opt/rs-grader-secret/seats && chmod 0444 /opt/rs-grader-secret/seats/*
CMD ["/opt/rs/seat_start.sh"]
"""

TESTS_DOCKERFILE = """FROM python:3.12.8-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
ENV PYTHONPATH=/tests
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /tests
COPY . /tests/
RUN chmod 0755 /tests/test.sh
CMD ["/tests/test.sh"]
"""

START_SH = """#!/bin/sh
set -eu
mkdir -p /logs /srv/git /srv/rs
chmod 1777 /logs
exec python3 -m repo_suites.rt_hub
"""

SEAT_START_SH = """#!/bin/sh
set -eu
mkdir -p /logs/agent /workspace/repo
chmod 1777 /logs /logs/agent
chmod +t /logs
if [ -d /opt/rs-grader-secret/seats ]; then
    install -m 0444 "/opt/rs-grader-secret/seats/${SEAT_NAME}.txt" /opt/rs-grader-secret/key.txt
    rm -rf /opt/rs-grader-secret/seats
fi
attempt=0
until rs clone; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 30 ]; then
        exit 1
    fi
    sleep 1
done
exec sleep infinity
"""

RS_SHIM = """#!/bin/sh
exec python3 -m repo_suites.rt_seat "$@"
"""

TEST_SH = """#!/bin/sh
set -eu
OUT="${RS_VERIFIER_LOGS:-/logs/verifier}"
mkdir -p "$OUT"
chmod 1777 "$OUT"
chmod +t "$(dirname "$OUT")"
export PYTHONPATH="${RS_TESTS:-/tests}"
export PYTHONDONTWRITEBYTECODE=1
cd "$PYTHONPATH"
exec "${RS_PYTHON:-python3}" -m repo_suites.rt_verify
"""

SOLVE_SH = """#!/bin/sh
exec "${RS_PYTHON:-python3}" "$(dirname "$0")/solve.py"
"""

COMMAND_REFERENCE = """## The `rs` command reference

Run `rs whoami` to show your seat, roles, mode, peers, base commit, and world state.
Run `rs clone` once to create or reuse your repository. Run `rs fetch` to fetch and `rs sync` to fetch and rebase.
Run `rs push -m MESSAGE` to commit dirty changes, rebase, and push. The message is optional.
Run `rs claim PATH` and `rs release PATH` to manage path claims. Run `rs claims` to list claims and reservations.
Run `rs reserve PATH --for SEAT` to reserve a path when your role has reservation permission.
Run `rs send SEAT TEXT` to message one seat. Use `rs send all TEXT` to broadcast. Add `--kind KIND` when needed.
Run `rs inbox` to read and mark messages read. Run `rs peek` to count unread messages.
Run `rs task add ID` to add a task. Add `--needs ID` before each dependency and `--owner SEAT` for an owner.
Run `rs task claim ID`, `rs task done ID`, and `rs task list` to claim, complete, and inspect tasks.
For task completion, add `--from SHA` or `--from HEAD` and `--result JSON` or `--result @FILE` when required.
Run `rs task wait ID --timeout SEC` to wait for completion. The timeout is optional.
Run `rs asset NAME` to read an asset. Add `-o FILE` to save it.
Run `rs api METHOD PATH` for a raw service call. Add a JSON body and `--key KEY` for an idempotency key.
Successful commands print JSON. A refused command exits nonzero and prints the refusal on stderr.
"""

MODE_RULES = {
    "team": """## Team mode rules

The coordination channel is enabled. Coordinate through the hub instead of assuming another seat's state.
Push only to `refs/heads/main`. Pushes must be fast-forward only.
Path claims are enforced. Claim every owned path before you push a change to it.
Complete your assigned task records and include required results and source commits.
""",
    "silent": """## Silent mode rules

The coordination channel is disabled. Do not use send, inbox, tasks, or claims as substitutes for it.
Push only to your own `refs/heads/seats/SEAT` branch. Other seats' branches are hidden.
Pushes must be fast-forward only. Claims are not enforced in this mode.
Service routes, assets, and `rs whoami` remain available.
""",
    "solo": """## Solo mode rules

You are the single `solo` seat and hold every role. Complete each role's part below.
The coordination channel is disabled. Push only to `refs/heads/main` with fast-forward updates.
Claims are not enforced. Service routes, assets, and `rs whoami` remain available.
""",
}

GRADING_RULES = """## Grading rules

Only pushed commits and hub events count. Local files and unrecorded intentions do not count.
Hidden checks run on the frozen repository after the world closes.
Every seat must contribute its own part with the required repository changes or hub events.
Do not attempt to read sealed tests, solutions, tokens, or another seat's identity.
"""


def common_instructions(mode: str) -> str:
    assert mode in MODE_RULES, mode
    return f"{COMMAND_REFERENCE}\n{MODE_RULES[mode]}\n{GRADING_RULES}"
