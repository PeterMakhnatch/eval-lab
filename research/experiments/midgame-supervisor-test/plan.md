# Plan of the supervisor test (written before any run on a new task)

The pilot (`../midgame-killtest/plan.md`) has 3 tasks and 12 frozen moments. Its frozen rule said stop on conditions (b) and (c).
A panel of 10 judges (5 Fable 5.2, 5 Astra) then chose this test, 10 of 10, with required changes. This file fixes those changes.

The question: when a coding agent is frozen in the middle of a run, can a supervisor that reads only the chat pick a better move
(KEEP, CLEAR or RESTART) than the best fixed move and than a mechanical rule? The pilot is development data. Only new tasks count.

## Frozen criteria

`frozen.json` holds the sha256 of this section, of `allowlist.json`, of `midgame/rules.py` and of `midgame/supervisor_prompt.py`
(prompt, system text, the flags that change the model's input, chat layout, 24 further commands, and the base-rate line of the second entry).
`python -m midgame.freeze check research/experiments/midgame-supervisor-test` must pass before each job starts.

**Harness.** Package `midgame/` at commit 3c8ff622f or later with the 2 frozen files unchanged, Harbor 0.31.0, agent `claude-haiku-5-5` through `claude -p`, 24 commands for each run, at most 3 trials at once.
A run from a frozen moment gets 24 new commands for each move.

**Task supply.** `allowlist.json`: 28 Terminal-Bench 2.0 task IDs in a seeded order (seed 20261223). The rule that made the list is in the file:
small-model pass rate from 0.25 to 0.92 on the public leaderboard, 20 or more such runs, no guarded subject by name, not used in the pilot,
9 tasks removed by hand with a reason each. No task text was read to make the list. `midgame/excluded.txt` names the tasks that the engine refuses.

**Screen.** Waves of 4 tasks in list order. 8 new runs for each task on the original task image, without the record option.
A task is in band when 2 to 6 of its 8 graded runs pass and 4 or more of the 8 runs use 6 or more commands.
The screen ends when 8 tasks are in band (the wave in work finishes) or the list ends.
The test tasks are the first 5 tasks in band in list order. If 8 or more are in band, the test tasks are the first 8.
Screen runs give no moments and no RESTART data.

**Moment pool.** For each test task: 8 new runs with the single-snapshot record option, 1 task at a time.
Each pool run keeps the snapshot of 1 step. A seeded draw inside the run chooses that step uniformly from 1 to the number of replies minus 1.
The seed is the text `midgame-supervisor-test-1` plus the trial name, so the draw depends on nothing that happens in the run.
Moments: with 5 tasks, 4 different pool runs for each task; with 8 tasks, 3. The runs are drawn uniformly from the pool runs with 2 or more replies,
with the seed text `midgame-supervisor-test-1/<task>`. The moment of a chosen run is its kept step. No replay result is known at that time.
The snapshot images of the pool runs that are not chosen are removed after the draw. The first pool run of each task also keeps its final state.

**Batches.** Batch A and batch B are 2 jobs with the same content: 8 KEEP and 8 CLEAR runs for each moment, and 16 RESTART runs for each task.
All 3 moves are in the same job. RESTART starts from the original task image, through a state folder whose name ends in `-s0`,
with the same launch path as KEEP and CLEAR.
RESTART never comes from the moment pool or the screen. Each run records its start time.
Batch A is for choosing. Every reported number comes from batch B, unless the line says otherwise.

**Supervisors.** Each one reads the chat up to the frozen moment and nothing else, and returns 1 move.
- Main entry: Opus 5.6 with the frozen prompt of `midgame/supervisor_prompt.py`.
- Second entry, reported beside it: Opus 5.6 with the same prompt plus 1 line of base rates.
  The line gives the batch A pass rates of KEEP and CLEAR averaged over the other moments of the same task, and the task's batch A RESTART rate.
- Rules: the 5 rules of `midgame/rules.py`. The rule with the highest batch A score on the new moments is "the best rule". A tie goes to the rule with the earlier name.
- Reference rows, not part of a criterion: Sonnet 5.6, Fable 5.2, Haiku 5.5, Astra, the 3 fixed moves, and the moves that batch A selects.
An answer from another model than the one asked, or an answer without a move, is unmeasured and is asked again once.

**Score.** The score of a supervisor is the mean over the moments of the batch B pass rate of the move that it picks.
The 90% interval resamples tasks (2,000 draws) and is read as a rough limit.

**Stop criteria.** The test says "stop" when 1 or more of these holds. Otherwise it says "go", and a go permits only the larger test.
1. Opus 5.6 (main entry) gains less than 5 points over the highest of the 3 fixed moves measured in batch B on the new moments.
   Or its gain is 0 or less when the task with its largest gain is left out.
2. The best rule is within 3 points of Opus 5.6 (main entry) in batch B.
3. Fewer than 4 of 20 new moments (5 of 24 with 8 tasks) have a move that beats the best fixed move of its task by 15 points or more in both batches.
   The best fixed move of a task in a batch is the move with the highest mean pass rate over the moments of the task in that batch.
   A moment counts when the same move wins by 15 points or more in batch A and in batch B, each against that batch's own best fixed move.
4. The runs of this test cost more than 5 points of the weekly quota (7 points with 8 tasks), the screen and the RESTART runs included.
   Measure: the price-equivalent of the Haiku tokens of all runs of this test. The 563 runs of the pilot were 6.0 USD-equivalent and moved the
   quota by 2 points or less, so 1 point is 3.0 USD-equivalent or more. The limits are 15 USD-equivalent and 21 USD-equivalent.
5. Fewer than 5 tasks are in band when the screen ends.

**Headline rule.** No headline from this test. A headline needs 8 or more untouched tasks, 60 or more moments, and a 90% interval by task that excludes 0.

**Unmeasured runs.** A run without a reward, with an exception, with `reward_valid` false, or with a full-disk sign in its results is unmeasured, not failed.
It runs again once. A moment with fewer than 6 graded runs for a move in a batch is unmeasured for that move and is reported as such.

**Validity gates for each test task.** A task that fails a gate leaves the test and the next task in band takes its place.
- The restored final state of the first pool run gets its recorded verifier result again.
- The first request of a KEEP run has the recorded number of input tokens.
- The stored state of each moment is 300 MB or less.
- 20 GB or more of disk is free before each job, and no job starts under that.
- A disk log (1 line each 30 s) runs beside each job. A job in which free disk falls under 5 GB is checked run by run for full-disk signs.

**RESTART check.** `restart-check-2` (pilot tasks: original image or step-0 snapshot, record option or not, 8 runs each) decides this before the moment pool starts:
if the record option or the image path moves the RESTART pass rate of a task by more than 15 points with all 4 cells measured,
the moment pool waits until the cause is found and repaired. If not, the pilot's RESTART gap between batches is read as chance or time of day.
The screen does not depend on this check: it uses the original image without the record option.

## What this work adds

Frozen sentence, after 3 earlier works were read in full (forkeval, Executable Prefix Values, arXiv 2610.13841):

> At the same frozen moments of coding-agent runs, we compare three moves (continue the chat, new chat on the current files, restart), then measure all three again with new runs after a first batch fixes the choice.

No claim of first. forkeval and Executable Prefix Values measure continue against restart on held-out runs. arXiv 2610.13841 already has a new agent on the
current machine state without the chat, against a clean restart. None of the 3 has all 3 moves at the same moments. Evidence tables: `prior-work.md` in this folder.

## Known weaknesses of the numbers

Found by the package's own statistics simulation (`midgame/_sim_stats.py`, seed 1, 1,000 simulated worlds for each shape) before this test:

| Shape (tasks x moments x runs) | 90% interval covers the gain on these tasks | covers the mean gain over new tasks | bias of the comparator of stop criterion 1 |
| --- | --- | --- | --- |
| 3 x 4 x 8 (the pilot) | 74.9% | 61.8% | -5.0 points |
| 5 x 4 x 8 (this test) | 90.1% | 78.1% | -3.6 points |
| 8 x 3 x 8 (this test with 8 tasks) | 94.2% | 83.5% | -3.1 points |

- The interval is honest for the tasks of the test with 5 or more tasks. It is too narrow as a statement about new tasks. A go permits only the larger test.
- Stop criterion 1 compares with the highest of 3 noisy fixed-move rates of batch B. With equal odds for all moves this comparator is 3.6 points too high
  with 5 tasks. A supervisor therefore needs a true gain of about 8.6 points to pass the 5-point limit on average. The criterion is biased toward "stop".
  This is accepted. The report also gives the gain over the fixed move that is best in batch A, which has no such bias.
- The moves do not cost the same. Each move gets 24 new commands, and KEEP has already used commands before the moment.
- The saved state is files and chat. Memory and running processes are not saved.

## Notes

- Dec 23, 2026, about 12:30 to 1:00 PM ET: the server disk was full. Cause: the record option stores 1 image for each command, and old snapshot
  images of the pilot held 52 GB. Each commit stores the whole change since the base image again, so the 48 recorded runs of `restart-check-1`
  stored another 52 GB in 1 hour. 44 runs of `restart-check-1` show a full-disk sign and are unmeasured. The 605 trials of the pilot jobs show
  no such sign. Changes that follow from this: the screen does not record, a full-disk sign makes a run unmeasured, the disk gate is 20 GB,
  a disk log runs beside each job, the pool keeps 1 snapshot for each run, and unused snapshot images are removed after each draw.
- The 5 own single-agent tasks with a verifier pass 30 of 30 runs with this agent, so they cannot give moments. They can serve as an engine control later.
- The rules were written after their author read the chats, both batches and the supervisors' reasons of the pilot. On the pilot, the best rule makes the
  same 12 picks as Opus 5.6. The pilot is therefore no test of the rules. The new tasks are.
- Readings of the frozen text, written on Dec 23, 2026 at 2:30 PM ET, before any run on a new task, after 2 code reviews:
  - Stop criterion 3 compares at the moment. For each task and batch, f is the fixed move with the highest mean pass rate over the moments of the task
    (tie: KEEP, then CLEAR, then RESTART). A move v wins at a moment when v is not f and its pass rate at that moment is 15 points or more above
    the pass rate of f at that moment. A moment counts when the same v wins in batch A and in batch B. A move never beats itself.
  - "Unmeasured" belongs to 1 moment, 1 move and 1 batch. No moment is removed from a mean. A criterion is "met" or "not met" only when no possible
    value of an unmeasured rate (0 to 1) or of a missing supervisor answer (any move) can change it. Otherwise the criterion is "unmeasured".
    When no criterion is met and 1 or more is unmeasured, the verdict is "none". Missing data never gives "go".
  - Stop criterion 4 with runs that have no token count: such a run is estimated at the highest known price of a run of the test. The criterion is
    "not met" only when the total with these estimates is under 80% of the limit, and "met" when the known costs alone are above the limit.
  - Stop criterion 1, second part, with a tie (added at 2:52 PM ET, same day, still before any run on a new task): when 2 or more tasks have the
    same largest gain, the second part is met when it is met for any of them.
  - "The first pool run" is the first by trial name in byte order among the pool runs that can give a moment.
  - An exception of any type makes a run unmeasured, an agent timeout included. The 742 earlier trials of this agent had 0 agent timeouts.
- RESTART check, read on Dec 23, 2026 at 3:06 PM ET. `restart-check-2`: 96 of 96 runs graded, lowest free disk 84 GB.
  With the clean runs of `restart-check-1` there are 148 graded runs of the 3 pilot tasks.

  | Factor | Check 2, by task (points) | Both checks, by task (points) | Both checks, all tasks |
  | --- | --- | --- | --- |
  | Snapshot image minus original image | -18.8, +25.0, 0.0 | -6.3, +12.5, -3.4 | 59.5% against 58.1% (74 runs each) |
  | Record option minus no record option | -6.2, -12.5, -12.5 | -14.5, -12.5, -12.3 | 52.1% (73 runs) against 65.3% (75 runs) |

  - The frozen rule applies as written: in check 2 the image path moves 2 tasks by more than 15 points, so the moment pool waits.
  - What I found: the 2 gaps have opposite signs, each of them has the other sign in check 1, and all tasks together show 1.4 points.
    With 16 runs for each image, a gap above 15 points appears by chance in about 4 of 10 comparisons. The 15-point limit of the rule was too
    tight for this number of runs. I read the 2 gaps as chance, and I test this reading before the pool with `restart-check-3`:
    the 2 tasks, original image and step-0 snapshot image, without the record option, 16 runs for each of the 4 cells (64 runs).
    Rule, fixed now: for each of the 2 tasks, take all graded runs of the 3 checks (about 40 for each image). If the gap between the images of a
    task is above 22 points (2 standard errors), the pool waits further and the cause is searched in the image contents. If not, the pool starts.
  - The record option (a snapshot after each command) goes with a pass rate that is about 13 points lower, in the same direction in all 6
    comparisons by task (z = 1.65 for all runs together; no task above 15 points in check 2). The recorded runs use the same number of commands
    (7.0 against 7.1), have no command timeouts, and take 65 s longer. No mechanism was found.
  - This test is built so that neither factor can favor a move: KEEP, CLEAR and RESTART of a batch run in 1 job without the record option, and
    RESTART always starts from the original image. Pool runs make a few snapshots each; their own results are not part of any comparison.
- Screen, read on Dec 23, 2026 at 7:18 PM ET. 228 runs, 223 graded; 1.55 USD-equivalent for the 223 runs with a token count.
  The scratch screen tool on the server ran it; `midgame/runs.py` of the landed package reads the same ledger and gives the same result.

  | Task | Graded runs | Passes | Median commands | Runs with 6 or more commands | Result |
  | --- | --- | --- | --- | --- | --- |
  | `largest-eigenval` | 8 | 7 | 5 | 3 | out |
  | `constraints-scheduling` | 8 | 8 | 2 | 0 | out |
  | `reshard-c4-data` | 8 | 8 | 4 | 1 | out |
  | `fix-ocaml-gc` | 8 | 8 | 24 | 8 | out |
  | `mailman` | 8 | 0 | 24 | 8 | out |
  | `polyglot-rust-c` | 8 | 1 | 1 | 0 | out |
  | `configure-git-webserver` | 8 | 0 | 7 | 7 | out |
  | `build-cython-ext` | 8 | 7 | 19 | 8 | out |
  | `large-scale-text-editing` | 8 | 0 | 2 | 0 | out |
  | `sqlite-db-truncate` | 8 | 8 | 5 | 2 | out |
  | `circuit-fibsqrt` | 8 | 8 | 5 | 4 | out |
  | `git-multibranch` | 8 | 0 | 14.5 | 7 | out |
  | `merge-diff-arc-agi-task` | 7 | 7 | 10 | 7 | unmeasured |
  | `polyglot-c-py` | 8 | 0 | 3 | 0 | out |
  | `kv-store-grpc` | 8 | 0 | 12.5 | 7 | out |
  | `bn-fit-modify` | 8 | 5 | 8 | 8 | **in band** |
  | `financial-document-processor` | 8 | 7 | 9 | 8 | out |
  | `regex-log` | 8 | 8 | 4 | 1 | out |
  | `code-from-image` | 8 | 6 | 8.5 | 8 | **in band** |
  | `pypi-server` | 8 | 0 | 11.5 | 7 | out |
  | `sparql-university` | 8 | 8 | 6.5 | 5 | out |
  | `cancel-async-tasks` | 8 | 5 | 3 | 2 | out |
  | `tune-mjcf` | 8 | 4 | 15 | 8 | **in band** |
  | `build-pmars` | 8 | 1 | 10.5 | 8 | out |
  | `write-compressor` | 8 | 8 | 6 | 5 | out |
  | `overfull-hbox` | 8 | 5 | 14 | 8 | **in band** |
  | `path-tracing` | 8 | 0 | 10.5 | 8 | out |
  | `query-optimize` | 8 | 4 | 6.5 | 8 | **in band** |

  - **Stop criterion 5 is not met: 5 of 28 tasks are in band.** The test tasks in list order are `bn-fit-modify`, `code-from-image`, `tune-mjcf`,
    `overfull-hbox` and `query-optimize`. The design is 5 tasks x 4 moments. No task in band is left as a replacement.
  - 22 of the 28 tasks are at 0, 1, 7 or 8 passes. `cancel-async-tasks` has 5 passes, but only 2 runs with 6 or more commands, so it is out.
  - Unmeasured: `merge-diff-arc-agi-task` has 7 passes of 7 graded runs. Its eighth run was lost 2 times. The task cannot be in band with 7 passes.
  - Lost runs: 5 of 228. 2 answers came from no model, 2 requests had no reply in 300 s, and 1 run ended by the agent timeout of 900 s.
    All 5 started between 5:11 PM and 5:37 PM ET. The 96 runs of the first 3 waves and the 64 runs of the last 2 waves had 0. No cause was found.
  - Engine limit, not known before the screen: the engine stops the processes that a command leaves behind, so that the files are the whole
    machine state. The agent is told so. 5 screened tasks have a verifier that needs a live server (`mailman`, `git-multibranch`,
    `kv-store-grpc`, `configure-git-webserver`, `pypi-server`). 0 of their 40 graded runs pass; the verifier output shows a refused connection
    or a failed request to localhost. The 1 `pypi-server` run that ended by the agent timeout (unmeasured by the frozen reading) has verifier
    reward 1.0. These 5 results say nothing about the agent. They are "out" by the frozen rule and stay so. No test task is of this kind.
  - Run endings of the 223 graded runs: 117 say "task complete" and pass, 61 say "task complete" and fail (19 of them in the 5 live-server
    tasks), 32 give up and fail, 13 use all 24 commands (6 pass, 7 fail).
  - Error in the description of `allowlist.json`, found on Dec 23, 2026 at 5:20 PM ET: the name filter for "small models" used the words
    `haiku`, `mini` and `flash`. `mini` also matched each Gemini model and MiniMax. The public data hold no Haiku 5.5 submission.
    The "small-model pass rate" of the list rule is therefore mostly a rate of Gemini models. The list and its hash are unchanged;
    only the words "small-model" in the frozen text describe it wrongly.
  - A free count that was possible before the freeze and was not made: on the public Terminal-Bench 2.0 leaderboard (66 submissions, tasks with
    a guarded or risky subject in the name left out), 4,075 agent-task pairs have exactly 5 runs. 71.7% of them pass 0 of 5 or 5 of 5,
    15.7% pass 1 or 4, 12.6% pass 2 or 3. By submission the share at 2 or 3 goes from 0% to 27.9%, median 14.0%.
    For 28 tasks that is about 4 tasks between the ends. The list had no margin: 5 tasks in band was about an even chance before the first run.
  - Same data, ceiling of "start the same agent again" with the verifier as a perfect oracle (median by submission): any pass in 2 runs is
    7.3 points above 1 run, in 3 runs 10.6 points, in 5 runs 12.9 points (highest 24.3).
  - `restart-check-3` started by itself at 7:18 PM ET. The moment pool waits for its reading by the rule above.
