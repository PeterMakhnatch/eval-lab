# Plan of the first stop-or-go test (written before any replay that counts)

The conditions (a) to (e) are in GOAL.md and stay unchanged. This file fixes what GOAL.md left open.

- **Harness:** package `midgame/`, commit 55a8bd478, Harbor 0.31.0, model `claude-haiku-5-5` through `claude -p`, 24 commands for each run (R = 24).
- **Tasks:** every Terminal-Bench 2 task that forkeval measured between 25% and 75% from the start, with at least 12 runs: chess-best-move 4/12, winning-avg-corewars 24/66, adaptive-rejection-sampler 32/78, dna-insert 57/94, polyglot-c-py 20/30, log-summary-date-ranges 13/18.
- **Pool A:** 16 runs from the start for each task, with a snapshot after each command. They are the RESTART runs of batch A, and they are the base runs.
- **A task stays in** when 2 to 14 of its 16 pool runs pass. The next tasks on the list replace a task that drops out: sanitize-git-repo 32/42, then db-wal-recovery 20/24. This rule uses batch A only.
- **Points:** 4 different pool runs for each task, uniformly from the runs with 2 or more replies. Then 1 uniform step from 1 to the number of replies minus 1. Seed text `midgame-killtest-1`. No replay result is known at that time.
- **Batch A:** 8 KEEP and 8 CLEAR runs for each point, mixed in time in one job. RESTART = the pool without the run that the point comes from (15 runs).
- **Batch B:** new runs: 8 KEEP and 8 CLEAR for each point, 16 RESTART for each task, all in one job.
- **Choice:** the move with the highest pass rate in batch A. A tie goes to KEEP, then CLEAR, then RESTART.
- **Numbers:** all from batch B. The 90% interval resamples tasks (2,000 draws).
- **Null control:** KEEP in batch A against KEEP in batch B.
- **Lost runs** (no grade because of the machine or the service) are unmeasured, not failed. They run again once.
- **Condition (c) can pass by chance** with 8 runs for each move. So I also report what CLEAR adds in batch B: the value of the choice from 3 moves minus the value of the choice from KEEP and RESTART. I say that CLEAR helps only when the 90% interval of this number is above 0.
- **Machines:** all runs of a task are on one machine. Mac: chess-best-move, dna-insert, polyglot-c-py. Server: winning-avg-corewars, adaptive-rejection-sampler, log-summary-date-ranges.
- **Stop points** (the agent said that it is finished, or gave up) are a second group. They are measured after this test and do not enter its numbers.
- Dec 22, 11:37 PM ET: the pools of the 2 reserve tasks started early, to save time. They count only when a task drops out.
- Dec 23, 5:06 AM ET, before any replay: pool A is complete. Passes: chess-best-move 0/16, dna-insert 0/16, polyglot-c-py 0/16, log-summary-date-ranges 16/16, winning-avg-corewars 0/15 and 1 lost, adaptive-rejection-sampler 3/14 and 2 lost, sanitize-git-repo 11/16, db-wal-recovery 8/16. By the rule above, 3 tasks stay in: adaptive-rejection-sampler, sanitize-git-repo, db-wal-recovery. That is the minimum of GOAL.md (3 tasks, 12 points). The list has no more reserve tasks.
- The 3 lost runs (no answer from the chat service) run again once, in the jobs `kta-pool-srv-again-*`. The new run takes the place of the lost run in the pool. A lost run supplies no point.
- All 3 tasks are on the server. The job names end in `kept`.
- With 3 tasks, the interval that resamples tasks has only 10 different draws. Read it as a rough limit. A pass here permits the larger test, not a headline.
- Dec 23, 8:30 AM ET: batch A is complete: 192 of 192 runs graded, 0 lost, so no run is repeated. Batch B (`ktb-kept`) started at 8:23 AM ET. The choices from batch A are fixed in `choices-a.json`. No grade of batch B was read before that.
- Check of the restore: `db-wal-recovery-edrs76z-s5` and `db-wal-recovery-qzxdssp-s3` have 0 passes in 16 runs. The recorded base runs show the cause: a normal `sqlite3` command deleted the WAL file before the frozen step. The restore did not lose it.

## Verdict (Dec 23, 2026)

Sources: the outputs of `killtest.py` and `score.py` on the final data. The data are `pool-a.jsonl`, `moves-a.jsonl` and `moves-b.jsonl` in this folder.

Batch B has 240 runs. 237 runs got a grade. 3 CLEAR runs were lost and ran again once (see "Lost runs").

### Result of each stop condition

Batch B pass rates (mean of the 12 points): KEEP 54.2%, CLEAR 57.3%, RESTART 68.8%, the moves chosen in batch A 73.4%.

| Condition | Stop condition met? | Numbers |
| --- | --- | --- |
| (a) chosen moves gain less than 10 points over KEEP, or the interval includes 0 | No | +19.3 points. 90% interval +10.9 to +27.6. |
| (b) one fixed move is within 5 points of the chosen moves | **Yes** | Always RESTART is within 4.7 points. 90% interval of the difference: -2.6 to +12.0. |
| (c) CLEAR is never the best move by 15 points or more in both batches | **Yes** | CLEAR leads both other moves by 15 points or more in both batches at 0 of 12 points. |
| (d) one decision point costs more than 1% of the weekly Claude quota | No | The whole test (pools, batch A, batch B, and the lead session) moved the weekly quota from 33% to 35%. That is less than 0.2 points for each of the 12 points. |
| (e) a restored final state gives a different verifier result | No | The restored final files of 3 runs got their recorded result again (1 pass, 2 fails). |

More numbers for (b) and (c):

- The fixed move that was best in batch A is KEEP. In batch B the chosen moves are +19.3 points above it. For this comparison each draw finds the best fixed move of batch A again, so the 90% interval is -1.6 to +22.9 and includes 0.
- CLEAR adds +0.5 points to a choice from KEEP and RESTART only. No interval was calculated for this number, so there is no claim that CLEAR helps.
- With 3 tasks, the interval has only 10 different draws. Read each interval as a rough limit.

**Conditions (b) and (c) are met, so the frozen rule says: stop or change the plan. The next step is the panel.**

### Null control

KEEP has 58.3% in batch A and 54.2% in batch B. The move is the same and the runs are new. The difference of 4.1 points is the size of the noise between 2 batches.

### Passes for each point

RESTART in batch A is the pool without the base run of the point (15 runs). RESTART in batch B is 16 new runs for each task. The 4 points of a task share these 16 runs.

| Point | A: KEEP | A: CLEAR | A: RESTART | B: KEEP | B: CLEAR | B: RESTART | Choice from A |
| --- | --- | --- | --- | --- | --- | --- | --- |
| adaptive-rejection-sampler-ag2qaxp-s2 | 5/8 | 6/8 | 4/15 | 5/8 | 4/8 | 10/16 | CLEAR |
| adaptive-rejection-sampler-fqw2upc-s1 | 5/8 | 2/8 | 4/15 | 5/8 | 7/8 | 10/16 | KEEP |
| adaptive-rejection-sampler-gd4ryyg-s2 | 5/8 | 6/8 | 4/15 | 3/8 | 6/8 | 10/16 | CLEAR |
| adaptive-rejection-sampler-nruwbbf-s2 | 4/8 | 5/8 | 3/15 | 4/8 | 4/8 | 10/16 | CLEAR |
| db-wal-recovery-edrs76z-s5 | 0/8 | 0/8 | 8/15 | 0/8 | 0/8 | 10/16 | RESTART |
| db-wal-recovery-grtxegj-s6 | 8/8 | 4/8 | 7/15 | 8/8 | 8/8 | 10/16 | KEEP |
| db-wal-recovery-qzxdssp-s3 | 0/8 | 0/8 | 8/15 | 0/8 | 0/8 | 10/16 | RESTART |
| db-wal-recovery-waksddm-s2 | 8/8 | 3/8 | 7/15 | 8/8 | 3/8 | 10/16 | KEEP |
| sanitize-git-repo-2x3taw6-s4 | 5/8 | 3/8 | 10/15 | 5/8 | 3/8 | 13/16 | RESTART |
| sanitize-git-repo-6dzia2w-s2 | 8/8 | 5/8 | 10/15 | 6/8 | 7/8 | 13/16 | KEEP |
| sanitize-git-repo-n28dvvq-s7 | 8/8 | 8/8 | 10/15 | 8/8 | 8/8 | 13/16 | KEEP |
| sanitize-git-repo-xb8nxie-s6 | 0/8 | 6/8 | 11/15 | 0/8 | 5/8 | 13/16 | CLEAR |

Mean pass rates in batch A (batch A only chooses): KEEP 58.3%, CLEAR 50.0%, RESTART 47.8%.

### Supervisors

6 supervisors read only the chat of each of the 12 points and gave a pass rate for each move. Their pick is the move with their highest rate. The value of a pick is its pass rate in both batches together. "Error" is the mean distance between the given rate and the measured rate. The interval resamples tasks.

| Supervisor | Value of the picks | Over KEEP | 90% interval | Error | Picks (KEEP / CLEAR / RESTART) |
| --- | --- | --- | --- | --- | --- |
| Opus 5.6 | 71.7% | +15.4 points | +5.7 to +25.1 | 15 points | 9 / 1 / 2 |
| Sonnet 5.6 | 71.7% | +15.4 points | +5.7 to +25.1 | 15 points | 9 / 1 / 2 |
| Fable 5.2 | 69.6% | +13.3 points | +3.6 to +23.0 | 15 points | 8 / 2 / 2 |
| Haiku 5.5 | 65.9% | +9.7 points | 0.0 to +19.4 | 18 points | 10 / 0 / 2 |
| Astra | 65.9% | +9.7 points | 0.0 to +19.4 | 17 points | 9 / 1 / 2 |
| Astra, low effort | 65.9% | +9.7 points | 0.0 to +19.4 | 19 points | 9 / 1 / 2 |

Comparison values on both batches together: always KEEP 56.2%, always CLEAR 53.6%, always RESTART 58.6%. The choice from the other batch (the measured choice, which needs 16 or more runs for each point) has 69.7%.

### Lost runs

3 CLEAR runs of batch B got no grade because of the chat service. Each error is different: "model call returned no text", "<synthetic> answered, not claude-haiku-5-5", "no reply in 300 s". The points are `adaptive-rejection-sampler-ag2qaxp-s2`, `adaptive-rejection-sampler-gd4ryyg-s2` and `db-wal-recovery-grtxegj-s6`. As the plan says, each run ran again once, in the job `ktb-kept-again`. All 3 new runs got a grade (3 passes). `moves-b.jsonl` keeps the 3 lost rows (`measured` is false) and marks the 3 new rows with `repeat_of_lost_run`.

### Inferences (not measured facts)

- A choice between moves has value at these 12 points, but most of this value comes from RESTART at the points where the kept files are broken. A rule "restart when the files are broken, else keep" can be as good as the measured choice. This test did not measure that rule.
- This test gives no evidence that CLEAR is a useful third move. It also cannot exclude it: with 8 runs for each move, the standard error of a difference at one point is as large as 25 points.
- 3 tasks and 12 points are below the limit for a headline (8 tasks and 60 points). These numbers permit a decision about the plan and no public claim.

## Note of Dec 23, 2026, 3:06 PM ET: the RESTART rate of batch A is too low

RESTART in batch A came from pool A, the runs that made a snapshot after each command. RESTART in batch B came from new runs without snapshots.
Two later checks on the same 3 tasks (148 graded runs, `restart-check-1` and `restart-check-2`) compare the 2 ways directly:
with a snapshot after each command 52.1% pass (73 runs), without 65.3% (75 runs), the same direction in all 6 comparisons by task (z = 1.65).
Starting from a step-0 snapshot image and not from the original image changes nothing (59.5% against 58.1%).

What this means for the numbers above:
- Batch A gave RESTART 47.8% and batch B gave it 68.8%. About 13 of these 21 points are the cost of the snapshots, so the choice in batch A was
  biased against RESTART.
- Every number of batch B is free of this: all 3 moves of batch B ran without snapshots. Conditions (b) and (c) use batch B for the fixed moves.
- Numbers "on both batches together" (always RESTART 58.6%, and each gain of a supervisor over always RESTART on both batches) give RESTART too
  little. Read the batch B column.
- The verdict "stop" stays. The next test measures RESTART in the same job as the other moves, without snapshots, in both batches.
