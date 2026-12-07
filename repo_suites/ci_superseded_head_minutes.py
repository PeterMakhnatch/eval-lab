from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from itertools import groupby
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple

from .rt_common import canon

MAX_INPUT_BYTES = 64 << 20
MAX_JOBS = 200_000
MAX_TEXT_CHARS = 4096
MAX_TIMESTAMP_CHARS = 64
MAX_INT = (1 << 63) - 1
MICROS_PER_MINUTE = 60_000_000
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ONE_MICROSECOND = timedelta(microseconds=1)
DOCUMENT_KEYS = frozenset(("jobs", "as_of"))
REQUIRED_KEYS = ("id", "pr", "head_sha", "head_seq", "workflow", "name", "started_at", "completed_at")
ROW_KEYS = frozenset(REQUIRED_KEYS + ("run_attempt", "queued_at"))
type Timestamp = tuple[int, str]

DESCRIPTION = """\
Measure runner-minutes an old PR head consumes after the same validation job starts on a newer head.

Input is a JSON snapshot for one repository. Example:
  {"jobs": [{"id": 71, "pr": 4, "head_sha": "abc", "head_seq": 1,
             "workflow": "CI", "name": "test (linux)",
             "started_at": "2026-01-01T10:00:00Z", "completed_at": "2026-01-01T10:08:00Z"}]}

Supply one row per physical job. Use unique positive integer IDs. Assign head_seq in
PR revision order, not runner start order; each sequence number identifies one SHA.
Match workflow and name exactly, including matrix labels. Use ISO timestamps with
a UTC offset. Set both timestamps to null for a queued job; queued_at is optional
and does not enter the calculation. For running jobs, set completed_at to null and
supply an as_of timestamp on the snapshot. No start or completion may follow as_of.

Only time from the first matching newer-head start counts, never time before the
old runner starts. Counting ends at the old runner's completion (or as_of), even if
the newer job finishes first. An optional run_attempt defaults to 1. Later attempts
do not contribute minutes. A retry never supersedes its own head, but its start
is evidence that its head ran. Output lists only jobs with positive superseded time.
"""


class Job(NamedTuple):
    id: int
    pr: int
    head_sha: str
    head_seq: int
    workflow: str
    name: str
    attempt: int
    start: Timestamp | None
    end: Timestamp | None


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON number {token}")


def load_document(path: Path) -> Any:
    with path.open("rb") as stream:
        data = stream.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError(f"input exceeds {MAX_INPUT_BYTES} bytes")
    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_constant,
    )


def _positive_int(value: Any, label: str) -> int:
    if type(value) is not int or not 1 <= value <= MAX_INT:
        raise ValueError(f"{label}: expected a positive integer")
    return value


def _text(value: Any, label: str) -> str:
    if type(value) is not str or not value or len(value) > MAX_TEXT_CHARS:
        raise ValueError(f"{label}: expected a nonempty string of at most {MAX_TEXT_CHARS} characters")
    return value


def _timestamp(value: Any, label: str) -> Timestamp | None:
    if value is None:
        return None
    problem = f"{label}: expected an ISO-8601 timestamp with a UTC offset or null"
    if type(value) is not str or not value or len(value) > MAX_TIMESTAMP_CHARS:
        raise ValueError(problem)
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(problem) from None
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(problem)
    return (moment - EPOCH) // ONE_MICROSECOND, value


def _parse_job(row: Any, index: int) -> Job:
    label = f"jobs[{index}]"
    if not isinstance(row, dict):
        raise ValueError(f"{label}: expected an object")
    missing = [key for key in REQUIRED_KEYS if key not in row]
    unknown = sorted(set(row) - ROW_KEYS)
    if missing or unknown:
        raise ValueError(f"{label}: missing keys {missing}, unknown keys {unknown}")
    queued_at = row.get("queued_at")
    if queued_at is not None and type(queued_at) is not str:
        raise ValueError(f"{label}.queued_at: expected a string or null")
    start = _timestamp(row["started_at"], f"{label}.started_at")
    end = _timestamp(row["completed_at"], f"{label}.completed_at")
    if end is not None and (start is None or end[0] < start[0]):
        raise ValueError(f"{label}: completed_at needs a started_at that does not follow it")
    attempt = _positive_int(row.get("run_attempt", 1), f"{label}.run_attempt")
    return Job(
        _positive_int(row["id"], f"{label}.id"),
        _positive_int(row["pr"], f"{label}.pr"),
        _text(row["head_sha"], f"{label}.head_sha"),
        _positive_int(row["head_seq"], f"{label}.head_seq"),
        _text(row["workflow"], f"{label}.workflow"),
        _text(row["name"], f"{label}.name"),
        attempt,
        start,
        end,
    )


def _parse_document(document: Any) -> tuple[list[Job], Timestamp | None]:
    if not isinstance(document, dict):
        raise ValueError("document: expected an object")
    unknown = sorted(set(document) - DOCUMENT_KEYS)
    rows = document.get("jobs")
    if unknown or not isinstance(rows, list) or len(rows) > MAX_JOBS:
        raise ValueError(f"document: needs a jobs list of at most {MAX_JOBS} rows and no keys besides {sorted(DOCUMENT_KEYS)}; unknown keys {unknown}")
    as_of = _timestamp(document.get("as_of"), "as_of")
    return [_parse_job(row, index) for index, row in enumerate(rows)], as_of


def _validate(jobs: list[Job], as_of: Timestamp | None) -> None:
    ids: set[int] = set()
    sha_by_seq: dict[tuple[int, int], str] = {}
    seq_by_sha: dict[tuple[int, str], int] = {}
    for job in jobs:
        if job.id in ids:
            raise ValueError(f"duplicate job id {job.id}")
        ids.add(job.id)
        if sha_by_seq.setdefault((job.pr, job.head_seq), job.head_sha) != job.head_sha:
            raise ValueError(f"pr {job.pr}: head_seq {job.head_seq} maps to more than one head_sha")
        if seq_by_sha.setdefault((job.pr, job.head_sha), job.head_seq) != job.head_seq:
            raise ValueError(f"pr {job.pr}: head_sha {job.head_sha!r} maps to more than one head_seq")
        if job.start is not None and job.end is None and as_of is None:
            raise ValueError(f"job {job.id}: open job needs an as_of snapshot")
        if as_of is not None and any(moment is not None and moment[0] > as_of[0] for moment in (job.start, job.end)):
            raise ValueError(f"job {job.id}: timestamp is later than as_of")


def _superseded(job: Job, cutoff: Timestamp | None, as_of: Timestamp | None) -> tuple[int, dict[str, Any]] | None:
    if job.attempt > 1 or cutoff is None or job.start is None:
        return None
    end = job.end if job.end is not None else as_of
    assert end is not None
    begin = cutoff if cutoff[0] > job.start[0] else job.start
    micros = end[0] - begin[0]
    if micros <= 0:
        return None
    entry = {
        "id": job.id,
        "pr": job.pr,
        "workflow": job.workflow,
        "name": job.name,
        "head_sha": job.head_sha,
        "head_seq": job.head_seq,
        "superseded_from": begin[1],
        "superseded_until": end[1],
        "superseded_runner_minutes": micros / MICROS_PER_MINUTE,
    }
    return micros, entry


def _group_affected(rows: Iterator[Job], as_of: Timestamp | None) -> Iterator[tuple[int, dict[str, Any]]]:
    cutoff: Timestamp | None = None
    for _, head in groupby(rows, key=lambda job: job.head_seq):
        next_cutoff = cutoff
        for job in head:
            if job.start is None:
                continue
            if next_cutoff is None or job.start < next_cutoff:
                next_cutoff = job.start
            entry = _superseded(job, cutoff, as_of)
            if entry is not None:
                yield entry
        cutoff = next_cutoff


def build_report(document: Any) -> dict[str, Any]:
    jobs, as_of = _parse_document(document)
    _validate(jobs, as_of)
    jobs.sort(key=lambda job: (job.pr, job.workflow, job.name, -job.head_seq))
    total_micros = 0
    affected: list[dict[str, Any]] = []
    for _, group in groupby(jobs, key=lambda job: (job.pr, job.workflow, job.name)):
        for micros, entry in _group_affected(group, as_of):
            total_micros += micros
            affected.append(entry)
    affected.sort(key=lambda entry: entry["id"])
    return {
        "schema": 1,
        "superseded_runner_minutes": total_micros / MICROS_PER_MINUTE,
        "jobs": affected,
    }


def format_text(report: dict[str, Any]) -> str:
    lines = [f"superseded_runner_minutes={report['superseded_runner_minutes']} jobs={len(report['jobs'])}"]
    for job in report["jobs"]:
        lines.append(
            f"id={job['id']} pr={job['pr']} workflow={canon(job['workflow'])} name={canon(job['name'])} "
            f"head_sha={canon(job['head_sha'])} head_seq={job['head_seq']} "
            f"minutes={job['superseded_runner_minutes']} from={job['superseded_from']} until={job['superseded_until']}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.ci_superseded_head_minutes",
        description=DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--input", type=Path, required=True, help="repository JSON file (see above)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 iff positive superseded time was measured")
    parser.add_argument("--out", type=Path, help="also write exactly the stdout bytes to this file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(load_document(args.input))
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            if args.out.exists() and args.input.samefile(args.out):
                raise ValueError("--out must not overwrite the input snapshot")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError, RecursionError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and report["superseded_runner_minutes"] > 0)


def _dst_time(minute: int) -> str:
    return (EPOCH + timedelta(minutes=minute)).isoformat()


def _dst_job(job_id: int, head: int, start: int | None, end: int | None, **fields: Any) -> dict[str, Any]:
    return {
        "id": job_id, "pr": 1, "head_sha": f"sha{head}", "head_seq": head,
        "workflow": "CI", "name": "test (linux)", "queued_at": _dst_time(0),
        "started_at": None if start is None else _dst_time(start),
        "completed_at": None if end is None else _dst_time(end), **fields,
    }


def _dst_ranked_heads() -> dict[str, Any]:
    jobs = [
        _dst_job(1, 1, 0, 100), _dst_job(2, 2, 40, 70), _dst_job(3, 3, 20, 25),
        _dst_job(4, 4, None, None), _dst_job(5, 1, 5, 95, run_attempt=2),
        _dst_job(6, 4, 0, 80, pr=2), _dst_job(7, 4, 0, 80, workflow="other"),
        _dst_job(8, 4, 0, 80, name="test (mac)"), _dst_job(9, 1, 30, None),
        _dst_job(10, 4, 100, 100),
    ]
    document = {"as_of": _dst_time(100), "jobs": jobs}
    report = build_report(document)
    observed = [(j["id"], j["superseded_runner_minutes"]) for j in report["jobs"]]
    assert observed == [(1, 80), (2, 30), (9, 70)]
    assert report["superseded_runner_minutes"] == 180
    assert build_report({**document, "jobs": jobs[::-1]}) == report
    return document


def _dst_oracle(seed: int) -> None:
    rng = Random(seed)
    horizon = 24
    jobs = []
    runners = []
    expected: dict[int, int] = {}
    for job_id in range(1, 25):
        head = rng.randint(1, 6)
        attempt = rng.choice((1, 1, 2))
        start = rng.randrange(horizon)
        end = rng.randint(start, horizon)
        runners.append((job_id, head, attempt, start, end))
        jobs.append(_dst_job(job_id, head, start, end, run_attempt=attempt))
    for tick in range(horizon):
        newest_started = max((head for _, head, _, start, _ in runners if start <= tick), default=0)
        for job_id, head, attempt, start, end in runners:
            if start <= tick < end and head < newest_started and attempt == 1:
                expected[job_id] = expected.get(job_id, 0) + 1
    rng.shuffle(jobs)
    report = build_report({"jobs": jobs})
    measured = {row["id"]: row["superseded_runner_minutes"] for row in report["jobs"]}
    assert measured == expected and report["superseded_runner_minutes"] == sum(expected.values()), seed


def _dst_call(argv: Sequence[str]) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_faults(root: Path) -> None:
    source, target = root / "invalid.json", root / "invalid-report.json"
    job = _dst_job(1, 1, 10, 20)
    other = _dst_job(2, 2, 0, 10)
    for patch in (
        {"id": 1}, {"head_sha": "sha1"}, {"head_seq": 1}, {"pr": True}, {"run_attempt": 0},
        {"started_at": None}, {"started_at": _dst_time(11)}, {"started_at": "1970-01-01T00:00"},
        {"completed_at": None},
    ):
        source.write_text(canon({"jobs": [job, {**other, **patch}]}), encoding="utf-8")
        code, out, err = _dst_call(["--input", str(source), "--out", str(target), "--strict"])
        assert code == 2 and not out and err and not target.exists(), patch
    for payload in ("{", '{"jobs": [], "jobs": []}', canon({"as_of": _dst_time(19), "jobs": [job]})):
        source.write_text(payload, encoding="utf-8")
        assert _dst_call(["--input", str(source)])[0] == 2


def _dst_cli(root: Path, document: dict[str, Any]) -> None:
    code, help_text, err = _dst_call(["--help"])
    assert code == 0 and not err and all(opt in help_text for opt in ("--input", "--out", "--strict", "--json"))
    source, target = root / "snapshot.json", root / "reports" / "minutes.json"
    source.write_text(canon(document), encoding="utf-8")
    args = ["--input", str(source)]
    assert _dst_call([])[0] == 2
    assert _dst_call([*args, "--out", str(source)])[0] == 2
    code, out, err = _dst_call([*args, "--json", "--strict", "--out", str(target)])
    assert code == 1 and not err and out == canon(build_report(document)) + "\n"
    assert target.read_bytes() == out.encode("utf-8")
    code, text, err = _dst_call(args)
    assert code == 0 and not err and "superseded_runner_minutes=180.0" in text and "id=9 " in text
    old = _dst_job(1, 1, 0, 30)
    old["completed_at"] = "1969-12-31T19:30:30-05:00"
    retry = _dst_job(2, 1, 10, 11, run_attempt=2)
    source.write_text(canon({"jobs": [old, retry]}), encoding="utf-8")
    code, out, _ = _dst_call([*args, "--json", "--strict"])
    assert code == 0 and json.loads(out)["superseded_runner_minutes"] == 0
    newer_retry = _dst_job(3, 2, 30, 31, run_attempt=2)
    report = build_report({"jobs": [old, retry, newer_retry]})
    assert report["superseded_runner_minutes"] == 0.5 and [job["id"] for job in report["jobs"]] == [1]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    document = _dst_ranked_heads()
    for seed in range(40):
        _dst_oracle(seed)
    with TemporaryDirectory(dir=root) as raw:
        _dst_faults(Path(raw))
        _dst_cli(Path(raw), document)


if __name__ == "__main__":
    raise SystemExit(main())
