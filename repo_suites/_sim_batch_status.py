from __future__ import annotations

import json
import random
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import (
    _sim_message_report,
    _sim_trace_report,
    batch_status,
    cli,
    message_report,
    regrade_diff,
    review_impact_batch,
    review_report,
    review_trace_batch,
    trace_report,
)
from .rt_common import canon, sha256_text

Row = dict[str, Any]
SEEDS = (2026121801, 2026121802)


def _line(row: Row) -> bytes:
    return (canon(row) + "\n").encode()


def _lines(rows: list[Row], identity: str, *, stamped: bool = True) -> list[bytes]:
    lines = []
    for i, item in enumerate(rows, 1):
        row = {k: v for k, v in item.items() if k != "batch"}
        meta = dict(id=identity, size=len(rows), index=i)
        if row["schema"] in (1, batch_status.REVIEW):
            if stamped and row["schema"] != 1:
                row["checkpoint"] = review_impact_batch._stamp(row, identity)
            lines.append(_line(dict(row, batch=meta)))
        else:
            meta.update(names_sha256=identity, options_sha256=identity)
            selected = None if row["status"] == "unmeasured" else sha256_text(f"{identity}/{i}")
            lines.append(review_trace_batch._record(row, meta, selected, [trace_report.MAX_OBJECTS]))
    return lines


def _streams(seed: int, identity: str) -> list[list[Row]]:
    message = _sim_message_report.receipt(identity, "110")
    marker = dict(message["grades"]["original"], event_head=sha256_text("head"), events_sha256=sha256_text("marker"))
    text = dict(message, schema=message_report.V2, redaction_marker=message_report.REDACTED,
                grades=dict(message["grades"], redacted_text=marker))
    tag = _sim_message_report._tagged(text, 1, True)
    no_tag = _sim_message_report._tagged(_sim_message_report.receipt(str(seed), "111"), 0, False)
    missing = _sim_message_report.missing()
    trace = _sim_trace_report._trace(_sim_trace_report._spec(identity, ["push", "task_done"], "UPP"))
    gap = dict(schema=trace_report.SOURCE_SCHEMA, status="unmeasured", reason="invalid_record", events=[])
    review = [review_report._dst_trial(i, seed, identity) for i in (1, 6, 2)]
    replay = [regrade_diff._receipt(i, i % 2, f"private-{i}") for i in (1, 2)]
    replay.append(dict(schema=1, trial="private-3", replayed_reward=None, status="unmeasured", reason="private_text"))
    return [[message, missing], [dict(missing, schema=message_report.V2), text],
            [tag, dict(missing, schema=message_report.V3), no_tag], [trace, gap], review, replay]


def _command(path: Path, *args: str) -> tuple[int, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(["batch-status", str(path), *args])
    assert code in (0, 2) and bool(out.getvalue()) == (code == 0) and bool(err.getvalue()) == (code != 0)
    text = out.getvalue() or err.getvalue()
    assert all(token not in text for token in ("private", "ledger", "reward.json", str(path)))
    return code, text


def _grow(path: Path, rows: list[Row], lines: list[bytes], rng: random.Random, checked: bool) -> None:
    path.write_bytes(b"")
    status = batch_status.snapshot(path)
    assert status["state"] == "waiting" and status["size"] is status["pending"] is None
    measured = 0
    for index, line in enumerate(lines, 1):
        cut = rng.choice((rng.randrange(1, len(line)), len(line) - 1))
        with path.open("ab") as output:
            output.write(line[:cut])
        assert batch_status.snapshot(path) == dict(status, truncated_final_line=True)
        with path.open("ab") as output:
            output.write(line[cut:])
        code, text = _command(path, "--json")
        status = json.loads(text)
        measured += int(rows[index - 1]["status"] != "unmeasured")
        assert code == 0 and status["received"] == index and status["size"] == len(rows)
        assert status["pending"] == len(rows) - index and status["measured"] == measured
        assert status["unmeasured"] == sum(status["reasons"].values()) == index - measured
        assert status["state"] == ("complete" if index == len(rows) else "partial")
        assert status["receipt_digests_checked"] == (index if checked else 0)
        assert "score" not in text and "grade_changes" not in text and not status["truncated_final_line"]
        assert path.read_bytes() == b"".join(lines[:index])
    if status["source_schema"] == message_report.V3:
        assert status["retag"] == {"compared": 1, "no_contract_sends": 1}
    if status["source_schema"] == 1:
        assert status["reasons"] == {"other": 1}
    code, text = _command(path)
    assert code == 0 and "complete" in text and "0 pending" in text and ("No receipt digests" in text) != checked


def _faults(path: Path, rows: list[Row], identity: str, rng: random.Random) -> None:
    lines = _lines(rows, identity)
    first, second = map(json.loads, lines[:2])
    bad = [lines[1], lines[0] * 2, b"".join(lines) + b"{", b"".join(lines) + b"{}\n",
           lines[0] + b"\n", lines[0] + b'{"private":1,"private":2}\n', _line(rows[0] | {"batch": None}),
           _line(dict(first, batch=dict(first["batch"], index=True))), _line(dict(first, synthetic_demo=True)),
           lines[0] + _lines(rows, sha256_text("private"))[1],
           _line(dict(first, batch=dict(first["batch"], size=regrade_diff.MAX_BATCH_RUNS + 1))),
           _lines([dict(rows[0], status="private")], identity)[0]]
    if first["schema"] in (1, batch_status.REVIEW):
        bad += [lines[0] + _line(dict(second, trial=first["trial"])), _line(dict(first, trial="../private"))]
        if first["schema"] == 1:
            bad += [_line(dict(first, schema=True)), _line(dict(first, replayed_reward=0)),
                    _line(dict(first, checks={})), _line(dict(first, status="unmeasured"))]
        else:
            bad += [lines[0] + _lines(rows, identity, stamped=False)[1],
                    _line(dict(first, checkpoint=None)), _line(dict(first, trial="tampered")),
                    _lines([dict(rows[1], before=1)], identity)[0], _lines([dict(rows[0], before_checks={"bad": 1})], identity)[0]]
    else:
        bad += [_line(dict(first, reason="private")), _line(dict(first, batch=dict(first["batch"], selection_sha256="not-a-digest")))]
    for data in rng.sample(bad, len(bad)):
        path.write_bytes(data)
        assert _command(path, "--json")[0] == 2 and path.read_bytes() == data, (rows[0]["schema"], bad.index(data))


def run_dst(root: Path) -> None:
    root.mkdir(parents=True)
    path = root / "private.jsonl"
    for seed in SEEDS:
        rng, identity = random.Random(seed), sha256_text(str(seed))
        streams = _streams(seed, identity)
        for rows in rng.sample(streams, len(streams)):
            _grow(path, rows, _lines(rows, identity), rng, rows[0]["schema"] != 1)
            _faults(path, rows, identity, rng)
        review = streams[-2]
        _grow(path, review, _lines(review, identity, stamped=False), rng, False)
        first = _lines(streams[0], identity)[0]
        path.write_bytes(first)
        assert batch_status.snapshot(path)["state"] == "partial"
        try:
            message_report.summarize(path)
        except ValueError as exc:
            assert "incomplete" in str(exc)
        else:
            raise AssertionError(seed)
        path.write_bytes(first + _lines(streams[1], identity)[1])
        assert _command(path)[0] == 2
        path.write_bytes(_line(streams[0][0]))
        assert _command(path)[0] == 2
    path.write_bytes(b"{" * (trace_report.MAX_LINE + 1))
    assert _command(path)[0] == 2
    with path.open("wb") as handle:
        handle.truncate(trace_report.MAX_BYTES + 1)
    assert _command(path)[0] == 2
    path.write_bytes(b"")
    link = root / "link"
    link.symlink_to(path)
    assert _command(link)[0] == _command(root / "missing")[0] == 2
