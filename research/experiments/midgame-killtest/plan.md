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
