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
- RESTART check 3, read on Dec 23, 2026 at 8:24 PM ET. `restart-check-3`: 64 of 64 runs graded, lowest free disk 153 GB.
  All graded runs of the 3 checks, by task and image:

  | Task | Original image | Step-0 snapshot image | Gap (points) | Check 3 alone |
  | --- | --- | --- | --- | --- |
  | adaptive-rejection-sampler | 20 of 41 (48.8%) | 19 of 40 (47.5%) | -1.3 | 8 of 16 against 9 of 16 |
  | db-wal-recovery | 12 of 40 (30.0%) | 19 of 40 (47.5%) | +17.5 | 3 of 16 against 7 of 16 |

  - Reading of the rule of 3:06 PM ET: both gaps are at or under 22 points, so the pool starts. It started at 8:26 PM ET.
  - This is a change of the frozen text, and a reader must know it. The frozen rule tripped at check 2 and says that the pool waits
    "until the cause is found and repaired". At 3:06 PM ET, after the frozen rule tripped and before check 3 ran, I changed its exit:
    "the cause is chance", tested with a limit of 22 points on the pooled runs. Nothing in the image path was repaired.
    Check 3 alone shows +25.0 points on the database task again (as check 2 did); the pooled gap is under the limit, not small.
  - What I found about the database task (0 new runs; scripts `wal_fate.py`, `same_inputs.py`, `cmd2.py` in the lab notes of the lead):
    - The 2 images hold the same task files: `main.db` and `main.db-wal` have equal SHA-256 values, and the file lists differ only in 3 empty
      log folders (the top layer of the snapshot is 20.5 kB). Instruction and tests are equal.
    - The agent's input before its command 2 does not depend on the image: the first message has 1 hash and 1,039 input tokens in all 80
      graded runs, command 1 has 2 forms, and each form has 1 output text in both images when the clock time in 1 line is masked.
    - Command 2 decides the result. The task has a damaged log file, and a plain open of the database with sqlite3 makes SQLite delete it.
      When command 2 opens the database, 1 of 28 runs (original) and 0 of 20 runs (snapshot) pass; the 1 pass made a backup in the same
      command. When command 2 does not open it, 11 of 12 and 19 of 20 pass. This class gives the result of 77 of 80 runs.
    - The image gap follows the number of runs whose command 2 opens the database: 4 of 8 and 5 of 8 (check 1), 11 of 16 and 7 of 16
      (check 2), 13 of 16 and 8 of 16 (check 3); together 28 of 40 against 20 of 40 (Fisher exact test, 2 sides: 0.11).
    - My reading: the image has no way to change that choice, so the gap of this task is a difference in the agent's own early choice.
      Limits: 1 task; the class was found after the data; 0.11 does not prove chance; the 4 cells of check 3 started in a strict round, so
      a cause that is tied to the order of starts or to the model service is not excluded. Such a cause would not be an effect of the image.
  - The same count for the record option on this task (checks 1 and 2, 48 graded runs): when command 2 opens the database, 0 of 12 runs
    (no record) and 0 of 15 runs (record) pass; when it does not, 12 of 12 and 9 of 9 pass. The 12.5-point record gap of this task is
    the same mix (12 of 24 against 15 of 24 runs open the database), and the record option also cannot reach command 2.
    For the other 2 pilot tasks the record gap has no found cause.
  - Review: Astra (GPT 6.3, read-only) read the first form of this finding and said "do not start": class script with parse errors, input
    comparison not complete, the +25 gap repeats, the frozen rule asks for "found and repaired". After the class by command 2 and the
    hash of the first message it said "continue": "the amended rule permits the exploratory pool, whose results enter no comparison".
    Its conditions are in this note: the cause of the split is not resolved, 0.11 does not establish chance, and the test still ties the
    image to the move (KEEP and CLEAR start from snapshot images, RESTART from the original image). I accept that risk for this test.
  - What this means for the method: on this task a run is decided at command 2, and RESTART draws that choice again. A comparison of
    2 groups of fresh runs carries that draw as noise (here up to 25 points with 16 runs for each group). Moves from a frozen moment share
    the choices before the moment, so they do not carry it.
- Size gate, second change of the frozen text, decided on Dec 23, 2026 at 8:32 PM ET, during the first pool job and before any batch run.
  - The frozen gate says: "The stored state of each moment is 300 MB or less", and a task that fails a gate leaves the test.
    The 300 MB came from the pilot tasks and protects the disk. It says nothing about the validity of a moment.
  - On the test tasks the agent installs packages. The gate measures the size that `docker image inspect` gives, minus the same size of
    the base image. On this server that is the packed size; `docker image ls` shows the unpacked size, 3.6 to 4.1 times larger for these images.
    By the measure of the gate, the 4 drawn moments are (MB above the base): `bn-fit-modify` 244, 0, 0, 0; `code-from-image` 308, 401,
    74, 73; `tune-mjcf` 0, 0, 0, 0; `overfull-hbox` 0, 0, 0, 0 (the fifth pool job runs at the time of this note).
    So `code-from-image` fails the gate as frozen, 1 of its 2 large moments by 8 MB. No task in band is left to replace a task.
  - Error in my first reading at 8:32 PM ET: I read the sizes of the first pool job from `docker image ls` (862 MB above the base for
    a `bn-fit-modify` snapshot) and took that task as the one that fails. By the measure of the gate that task passes with 244 MB.
    The need for the decision is the same; the task is another one.
  - Decision: the frozen 300 MB stays the default of the code and the first reading of the result. The runner gets the explicit option
    `--state-mb-max` (commit `midgame: runner option --state-mb-max`), and this test runs with 3,000 MB, so that each of the 5 tasks gives data.
    I fixed the 3,000 MB at 8:32 PM ET, during the first pool job and before the other 4. The disk guards of 20 GB and 5 GB stay in force.
  - The verdict will be given 2 times: as frozen (each task with a moment above 300 MB leaves; its moments stay open in criterion 3), and with
    the limit of 3,000 MB. The first one is the frozen verdict. A reader can discount the second one.
  - The runner ran against real Harbor for the first time at 8:26 PM ET. Pool job 1: 8 of 8 runs graded in 8 minutes; each run has 1 kept
    snapshot, 1 final image and its chat file; no image problems; lowest free disk 148.8 GB.
- Moment pool and gates, read on Dec 23, 2026 at 9:51 PM ET (server log times in UTC are Dec 24, 01:26 to 02:51).
  - Pool: 5 jobs, 40 of 40 runs graded, 0 lost, 74 minutes. Passes of 8 with the record option: `bn-fit-modify` 6, `code-from-image` 8.
    The other 3 counts are in the pool export that the runner writes after batch B.
    20 moments drawn, no task left at a draw. 55 unused snapshot images removed. Lowest free disk 140.5 GB.
  - Final-state gate (`st-final`, 5 runs, 5 graded): each of the 5 tasks gets its recorded result again. All 5 pass.
  - Size gate as frozen: the runner ended with exit 15 at 02:49:28 UTC, "code-from-image: gate failed: stored_state", largest 401 MB.
    The other 4 tasks pass (`bn-fit-modify` largest 244 MB, the other 3 tasks 0 MB). This is the result that the note above predicted.
  - I then installed the package of commit 58560a0dc on the server (the freeze check passed: 4 frozen items unchanged) and started the
    runner 1 time with `--state-mb-max 3000`, without `--fewer`. Log lines of 02:51:14 UTC: "size limit: changed from 300 MB to 3000 MB",
    "size limit for a stored state: 3000 MB (frozen value 300 MB)", then the gates again: all 5 tasks pass, with texts such as
    "largest 401 MB: ... (limit 3000 MB, frozen value 300 MB)". Batch A started at 02:51:14 UTC with 5 tasks and 20 moments.
  - The token gate of KEEP runs is unmeasured until the batches end, as planned.
- Astra answers, fixed on Dec 23, 2026 at 9:59 PM ET (Astra is a reference row, not part of a criterion).
  - I asked Astra (GPT 6.3, high effort, read-only, the frozen prompt, no base rates) for the 20 moments at 9:58 PM ET. Batch A had started
    7 minutes before; no export and no supervisor answer of another model existed. 20 answers, 0 not measured, 1 attempt each.
  - Astra picks KEEP at all 20 moments. So its score will equal the score of the fixed move KEEP.
  - To show that these picks were not changed later: the SHA-256 of the 20 lines `NAME.json:choice` (sorted by name, each with a line end)
    is a4f9673e5633a4d113cb8dbef3ee7f2c9e4bed294eded47d38a4770f0e07c795.
  - Limit: the tool that calls Astra does not report which model answered; the files hold the model that was asked.
  - The Claude supervisors (Opus 5.6 with and without base rates, Sonnet 5.6, Fable 5.2, Haiku 5.5) are asked after batch B, as planned:
    their calls use the same weekly quota as the runs, and the entry with base rates needs the batch A rates.
- 2 more readings and 1 fact, fixed on Dec 23, 2026 at 10:20 PM ET, while batch A runs (34 of 400 runs graded) and before any export exists.
  - Stop criterion 4, which runs count. The frozen text says "the runs of this test ... the screen and the RESTART runs included".
    I count: the screen, the moment pool, the final-state checks, batch A, batch B, their retry jobs, and also `restart-check-2` (96 runs,
    1.23 USD-equivalent) and `restart-check-3` (64 runs, 1.05 USD-equivalent), because the frozen text names the RESTART check as a step
    of this test. This is the stricter reading. I do not count `restart-check-1` (it ran before the freeze) and the calls of the
    supervisors (the frozen measure is the Haiku tokens of the runs). The verdict gets the 2 check jobs through its option `--more-runs`.
    State today: screen 1.55, pool 0.29, the 2 checks 2.28 USD-equivalent; 10 runs have no token count (5 lost screen runs and the 5
    final-state checks, which call no model) and each of them counts as the highest known price of 1 run (0.056 today).
  - The 5 rules of `midgame/rules.py` on the 20 new moments: each rule picks KEEP at all 20 moments (computed from the stored chats
    alone, no result is used). The rules were written on the 3 pilot tasks and their signs do not occur on the 5 new tasks. So "the best
    rule" of criterion 2 will be equal to the fixed move KEEP, and by the tie rule its name is `damage-then-claim`.
  - Together with the Astra answers (KEEP 20 times): if the main entry also picks KEEP 20 times, its gain over the best fixed move
    cannot be above 0, and criteria 1 and 2 are met. This is arithmetic from the frozen text, not a result.
- Correction of the note of Dec 23, 10:20 PM ET, written on Dec 23, 2026 at 10:33 PM ET, while batch A runs (38 of 400 runs graded)
  and before any export exists.
  - My error: that note says "10 runs have no token count (5 lost screen runs and the 5 final-state checks, which call no model)".
    The count is wrong. The correct count is 5.
  - The fact: the export (`read_run` in `midgame/export.py`) gives each final-state check 0 tokens, because it calls no model. So a
    final-state check has a known price of 0. Only the 5 lost screen runs have no token count.
  - The effect on criterion 4: `total_cost` in `midgame/criteria.py` adds the highest known price of 1 run for each run without a token
    count. With 5 such runs and not 10, this part is 5 x 0.056 = 0.28 USD-equivalent today, not 0.56. The reading of which runs count
    does not change.
  - How it was found: an Opus 5.6 worker read `export.py` when it built the verdict chain. I confirmed it in the code. No code and
    no frozen item changed.
- 3 exploratory analyses, named on Dec 23, 2026 at 10:40 PM ET, while batch A runs (44 of 400 runs graded) and before an export of a batch exists.
  - None of them is a criterion and none can change the verdict. They are named after partial results: my progress check showed me
    the pass counts of the first 44 runs of batch A (at most 1 KEEP run and 1 CLEAR run for each moment, at most 2 RESTART runs
    for each task). So their choice can depend on these runs, and on no later run.
  - Early signs. Tool: `midgame.early`, in work on a branch today. Its method is fixed here: the signs are "runs PROGRAM" and
    "names FILE", at command k or by command k; the statistic is the Mantel-Haenszel z over the strata, and its maximum over all signs
    and all commands; the null moves rewards only between runs of the same stratum and the same number of commands (8 or more is 1
    class); a find needs the p-value for all commands at or below the level. A change of the method after this note will be named
    in the results note with its reason. Input: for each
    of the 5 tasks the runs from the origin that the ledger and the exports count: the screen (8), the moment pool (8), the RESTART
    runs of batch A (16) and of batch B (16). Strata: these 4 job groups, so no pass rate pools screen runs with RESTART runs. Runs
    that are not graded are left out and their count is reported. Settings: 8 commands, level 0.05, seed 1, 2000 draws where the
    tool does not count all placements. Each task is tested alone, and the level is not corrected for the 5 tasks. A missing find
    is not evidence that no sign exists.
  - The other direction of the row "selected by batch A" of the verdict table, with the same functions (`first_choice` and `numbers`
    in `midgame/scores.py`) and the 2 batch letters exchanged. A moment gets the move that alone can be the best on batch B; a moment
    without such a move is treated as a missing answer, as in the table. The score is on batch A, against the best fixed move of
    batch B over all 20 moments. Each moment has the same weight, and an unmeasured cell counts as 0% to 100%. This is a second
    estimate of the gain of a choice by moment from the runs of 1 batch (8 KEEP runs and 8 CLEAR runs for each moment, 16 RESTART
    runs for each task). It is not an upper bound.
  - The source of a moment. For each of the 20 moments: the reward of the pool run that it comes from (pass or not, from the pool
    export), and KEEP minus RESTART: the pass rate of the graded KEEP runs of the moment minus the pass rate of the graded RESTART
    runs of its task, each over both batches together. I report the table of the 20 moments, the Spearman rank correlation over the
    moments (mean ranks for ties), and for each task the mean difference of its moments from passing and from failing pool runs.
    No test and no p-value. The 4 moments of a task share 1 RESTART rate, so inside a task only the KEEP rate differs. A moment with
    fewer than 6 graded runs of a move in a batch is left out and named. If all pool runs have the same reward, or all differences
    are equal, the correlation is not defined, and I report that. A task whose moments come only from passing runs, or only from
    failing runs, has no comparison inside the task, and I name it. The numbers show an association only.
  - Each other look at the data will be marked as chosen after the results.
- 5 clarifications, written on Dec 23, 2026 at 11:16 PM ET, while batch A runs (82 of 400 runs graded) and before an export of a batch exists.
  - A read-only review of the steps of the last day (Astra) asked for them. They fix words and reports; no code of the verdict changes.
  - The frozen reading has 4 tasks. The frozen text says that a task that fails a gate leaves and that the next task in band takes
    its place. No task in band is left. So under the frozen reading the design of 5 tasks cannot be completed: `code-from-image`
    leaves, and 4 tasks with 16 moments stay. The note "Size gate, second change of the frozen text" fixed the computation (the 4
    moments stay open in criterion 3). This note fixes the words of its result. A computed "stop" is reported as "stop, on 4 of 5
    tasks". A computed "go" is reported as "none: the frozen design of 5 tasks was not completed (the computation on 4 tasks says
    go)", and it permits nothing. A computed "none" stays "none".
  - The copy for the frozen reading (`as_frozen_copy.py`, my script) reads the size of a state from the text of the gate, in whole
    MB (1 MB is 1,000,000 bytes). The gate itself compares bytes. A state above 300.0 MB that the text rounds to 300 (up to
    300.5 MB) would be read wrongly by the copy. The gate file has the largest state of each of the 5 tasks: `code-from-image` 401 MB,
    `bn-fit-modify` 244 MB, and 0 MB for `tune-mjcf`, `overfull-hbox` and `query-optimize`. So the error cannot occur in this test.
  - "The other direction" in the note "3 exploratory analyses": the function `first_choice` gives a tie to the earlier move in the
    order KEEP, CLEAR, RESTART, as in the row "selected by batch A". My words "the move that alone can be the best" were not exact:
    with all cells measured the function returns 1 move at each moment. A moment is a missing answer only when an unmeasured cell
    leaves 2 or more moves possible.
  - Criterion 4. The results note will give the cost 2 ways: with the 160 runs of `restart-check-2` and `restart-check-3` (the reading
    of the note "2 more readings and 1 fact", which decides the criterion) and without them. The 5 lost screen runs have no token
    count, and it cannot be recovered. The results note will give each of the 2 totals with 0 and with the highest known price for
    each of these 5 runs; the highest known price is taken again from the runs of that total. The reading that decides is the
    earlier note "Stop criterion 4 with runs that have no token count".
  - The model of an answer. The supervisor code (`answered_by` in `midgame/supervise.py`) reads it from the usage report of the
    command-line tool. 2 rules: when the report names a model that is not the asked model and not the small helper model of the
    tool, the answer is unmeasured; when it names only the asked model and the helper, the code takes the one with more output
    tokens, and equal counts go to the asked model. This is an inference from the usage report. I know no report of the tool that
    names the model of the final answer directly, and the results note will say so.
- A second implementation of the verdict, written on Dec 24, 2026 at 1:20 AM ET, while batch A runs (171 of 400 runs graded) and before an export of a batch exists.
  - An Opus 5.6 worker wrote a second verdict tool from this plan (the frozen section and the notes) and from the code that
    defines the file formats. The worker reports that it did not read the verdict code of the package; I did not check that.
    I compared the 2 tools on 4 invented data sets, each in the 2 readings of the size limit (8 folders).
  - Result: all 8 computed words and all 40 criterion states agree. The second tool also applies the reporting rule of
    11:16 PM ET. The package prints the computed word, and the last step of my chain applies that rule.
  - Several gain bounds and resampling intervals differ. No difference changes a computed criterion state in these 8 folders.
    - The 90% intervals differ, also with complete data, for example +7.5 against +8.1 points at a lower end. The plan fixes
      2,000 resamples of tasks, but not the seed and not the percentile method. No criterion uses these intervals.
    - In the 2 folders with missing runs, some upper ends of the gain ranges differ. For the gain of Opus the package
      prints +6.9 to +17.5 points and the second tool reports +6.88 to +16.88 points (3,000 MB reading); +5.5 to +18.8 against
      +5.47 to +17.97 (frozen reading). For Fable the upper ends are +24.4 against +23.75, and +28.1 against +27.34. The ranges
      without 1 task differ too; the 2 tools print them in different forms.
  - The cause, from my reading of `midgame/bounds.py`: for each fixed move, the package averages the lower and the upper leads
    across moments. It takes the smallest lower and the smallest upper average. The unrounded bounds contain every feasible gain.
    The upper bound can combine incompatible values of a shared rate: 1 unknown rate cannot be high for the supervisor and low
    for a fixed move at the same time. The second tool takes the unknown values together, but on a grid of values. A grid can
    miss an extremum.
  - The effect: with the same tie and comparison rules, conservative bounds can withhold a decision but cannot reverse one. So
    in this test, conservative bounds can leave criterion 1 or 3 "unmeasured" where the exact calculation decides it by the
    reading of 2:30 PM ET ("no possible value ... can change it"). Complete data remove uncertainty about rates and answers.
  - Decision of this note, the rule for a difference. The verdict code does not change before the results. If the package
    prints "unmeasured" for criterion 1, 2 or 3 on the real data, an exact joint calculation decides that criterion. It takes
    all unknown values together: each unmeasured rate is 1 number from 0 to 1 (the RESTART rate of a task in a batch is 1 number
    for the 4 moments of the task), and each missing answer is 1 of the 3 moves. Each moment of a task that left can count or
    not count in criterion 3, independently of the others; its recorded rates give no constraint. The calculation uses exact
    fractions and no grid, and the tie and comparison rules of the package. The criterion is "met" or "not met" only when each
    possible combination gives that word; otherwise it stays "unmeasured". As in the package, criterion 1 stays "unmeasured"
    with fewer than 2 tasks, and criterion 2 with no moment. The results note gives the word of the package, the word of the
    exact calculation and the method, and it names a difference first. The reporting rule of 11:16 PM ET for an incomplete
    design still applies.
  - Decision of this note, the reading of "Missing data never gives go": no "go" while a criterion is "unmeasured". Missing
    inputs alone do not forbid "go" when no possible value of them can change a criterion. The package computes in this way.
  - 5 more readings, fixed in words now, the most important first. The package implements the calculations of criterion 1 and
    the gates (`midgame/bounds.py`, `midgame/criteria.py`, `midgame/driver.py`). My reporting step applies the rule for an
    incomplete design.
    - Criterion 1, a tie for the best fixed move of batch B: the order KEEP, CLEAR, RESTART decides, as in criterion 3. The
      second tool chose "met when it is met for any tied move"; that reading is not used.
    - Criterion 1, "the task with its largest gain": the gain of a task is the mean of Opus minus the mean of the overall best
      fixed move, on the moments of that task. It is not the gain against the best fixed move of that task alone.
    - Criterion 1, second part: when that task is left out, the best fixed move is selected again on the moments that stay.
    - A gate that is "unmeasured" removes no task; only a failed gate does. Before batch A, the runner requires the final-state
      gate and the size gate to pass for each task that stays (exit 16 when 1 of them is unmeasured). Before READY it measures
      the gates again and stops only for a task that leaves. Decision of this note: after READY, I read both gates again in the
      gate file before I compute the verdict. If 1 of them is "unmeasured" for a task that stays, the verdict of that reading
      is "stop" when criterion 4 or criterion 5 is met, and "none" otherwise. The token gate of a task is "unmeasured" only when
      the task has no graded KEEP run in the batches; each KEEP cell of that task is then unmeasured by the rule of 6 graded runs.
    - More tasks that leave. When the token gate of a task fails after the batches, the task leaves in both readings of the size
      limit. The runner ends with exit 15. With 1 or more tasks left at 3,000 MB, 1 start with `--fewer` goes on. With no task
      left at 3,000 MB, the runner stays stopped. In each reading with no task left, the verdict is "stop" when criterion 4 or
      criterion 5 is met, and "none" otherwise. Each task that leaves keeps its moments open in criterion 3, and criteria
      1 and 2 use the moments of the tasks that stay. Decision of this note: the reporting rule of 11:16 PM ET then applies in
      each reading with the real number N of tasks that stay. A computed "stop" is reported as "stop, on N of 5 tasks". A
      computed "go" is reported as "none: the frozen design of 5 tasks was not completed (the computation on N tasks says go)",
      and it permits nothing. A computed "none" stays "none".
  - These 5 points restate or clarify the rules. The package does each of them.
    - Criterion 2 has 1 side: it is met when Opus leads the best rule by 3.0 points or less, also when the rule is ahead of Opus.
    - The limits: criterion 1 is met when the gain is less than 5 points, and a gain of exactly 5.0 is not less. Criterion 3 counts
      a win of exactly 15.0 points. The package computes with exact fractions, so rounding decides no limit.
    - The prices of criterion 4 are those of `PRICES` in `midgame/criteria.py` (commit 8acb923b2 of Dec 23, 5:03 PM ET, before
      the moment pool): 0.10 USD for 1 million input tokens that do not come from the cache, 0.01 for 1 million cached input
      tokens, 0.50 for 1 million output tokens. The input count of a run includes its cached tokens.
    - Under the frozen reading of the size limit, at most 4 tasks stay and at least 4 moments stay open in criterion 3. So
      criterion 3 cannot be "met" there: it is "not met" with 4 or more counted moments and "unmeasured" with fewer.
    - Criterion 5 counts the tasks that were in band when the screen ended (5), in each reading, also when fewer tasks stay.
  - The second tool also checks 2 gates again from the exports (the token count of the first request of each KEEP run, and the
    final state). The rehearsals exercise both checks but cannot validate them against realistic gate data: the invented data
    contradict their own gates. On the real data I run these checks and report each line that they print.
  - The worker listed 21 places where it had to choose a reading. The list and the second tool stay outside the repository.
    Their SHA-256 values at the time of this note:
    list d41606b231da21363ec6a1c7f1244824666ff90b4122beabcf16dcf2bdcee3af, tool c3a11252f61e5452658804b57c016331effc7f270516799e0a7afe1f065f3adc.
    The results note will name each of the 21 choices that changes a number of the real data, and each change of the tool
    after this note.
- A fourth exploratory analysis, named on Dec 24, 2026 at 2:56 AM ET. Batch A still runs: the progress script showed 235 runs with a reward, of 400 planned runs. No export of a batch exists.
  - It is a description. It is not a criterion, it cannot change the verdict, and it has no test and no p-value.
  - How the runs end, by move. The screen note above gives the run endings of the 223 graded screen runs. This note names the same
    description for the runs of the 2 batches.
  - The endings. Each move gets 24 new steps. A reply that the parser of the agent reads as a command or as malformed uses 1 step (a
    malformed reply runs no command). A run that completes normally has 1 of 3 endings. The parser accepts TASK COMPLETE as "done"
    and CANNOT COMPLETE as "quit"; such a reply uses no step. If it accepts neither, the run ends with "cap" after 24 new steps.
    An interrupted run can leave a record with "open".
  - The input. I use each row of `export-a.jsonl` and `export-b.jsonl` 1 time, with the retry jobs. I take `job`, `trial`, `attempt`,
    `move`, `graded`, `reward`, `commands` and `replies` from the export row. I take `outcome` from the record of the run,
    `jobs/<job>/<trial>/agent/midgame-record.json`. I read each record 1 time, after READY. If no task stays at 3,000 MB and
    the runner stays stopped, I read each record 1 time after the final gate check, with both batch exports complete. A
    record does not change after its run ends.
  - A known ending, for a graded row. "cap" is known with 24 commands and 24 replies. "done" and "quit" are known with 0 to 23
    commands and 1 more reply than commands. Each other graded row has an unknown ending: a missing or unreadable record, a missing
    count, another word, or counts that disagree. I do not infer an ending from the counts alone.
  - Which runs count. A run that is not graded is left out. I report the count of these runs by batch and move, apart for first
    attempts and for retries. A graded run counts also when its cell has fewer than 6 graded runs; this rule holds for this table
    only. A RESTART run counts 1 time, whatever the number of moments of its task. I include all graded runs in the rows over all
    tasks and in the rows of their task. I use the final gate decisions of each reading: for each task, I mark if it stays or
    leaves at 300 MB and at 3,000 MB. An unmeasured gate alone removes no task. These marks do not change the table.
  - The table. For each move (KEEP, CLEAR, RESTART): rows for batch A, for batch B and for both together, over all tasks and for
    each task. Each row gives the total number of graded runs and 4 counts: "done", "quit", "cap" and unknown. The 4 counts add to
    the total. Each row gives a pass rate for each known ending. A pass has `reward = 1`. The rate is the number of passes divided
    by the number of runs with that ending. An ending with no run has no rate, and the unknown ending has no rate. Each row gives
    1 median of `commands` over all its runs with a known ending: I sort the values, and for an even number of values I take the
    mean of the 2 middle values. With no known ending there is no median. Each run has the same weight: I pool the runs before I
    calculate a rate or a median.
  - What it shows and what it cannot show. It shows how often the runs of each move end in each way, and the observed pass rate
    of each ending. A graded run can end with "done" and fail the verifier; the table does not establish why it failed. A run can
    use all 24 steps and still pass the verifier. The moves start from different states and can use the same steps differently.
    The test does not change the limit. So the table cannot say that the limit caused a failure, or that another limit changes
    the comparison of the moves.
  - Named after partial results. My progress checks showed counts by trial-name prefix (the part before `__`) and by the move
    label of the script. The script counts each run with a reward, and it counts a pass when the reward is 1 or more. The export
    uses other grading rules. The script labels the RESTART runs of this batch as KEEP or CLEAR; their state names end in `-s0`.
    Each summary also counts the records by `outcome`, over all moves together. It includes records of runs with a result file
    and no reward, and it counts missing records apart.
  - The last summary that I read in full was on Dec 24 at 1:09 AM ET. It showed 154 runs with a reward. It showed 133 records
    with "done", 19 with "quit", 2 with "cap" and 1 with "open". So I knew that few of these records showed "cap". I read 1
    verbose check, on Dec 23 at 9:53 PM ET. It showed 4 runs with a reward. Their step counts were 8, 5, 1 and 5. All 4 had an
    end line and passed by the progress rule. I saw no other step count of a single run in the batch output, and no table of
    ending counts by move, moment or task. Successive checks can still show the ending of a single run. I also know the screen
    endings above, and a check of other tasks on my computer that is not part of this test: both failed runs of 1 task used all
    24 steps there. The choice of this analysis can depend on all of this.
  - The results note will say that I chose this analysis after partial results of batch A and before an export of a batch. This
    follows the promise of Dec 23 at 10:40 PM ET. I will mark each further analysis that I choose after results as such, and I
    will say which results were available when I chose it.
- The rule for a second call to a supervisor, read on Dec 24, 2026 at 4:37 AM ET. Batch A still runs: the progress script showed 309
  runs with a reward, of 400 planned runs. No export of a batch exists, and no Claude supervisor was asked. Astra gave its 20
  answers with 1 call each (note of Dec 23 at 9:59 PM ET).
  - The frozen text says: "An answer from another model than the one asked, or an answer without a move, is unmeasured and is
    asked again once."
  - The tool (`midgame/supervise.py`) makes a second call after a `JudgeError` or an `OSError` in `ask`. This includes a failed
    call, no answer in 900 s, invalid JSON from the command, and an error report. It also includes a usage report that names no
    model or points to another model by the rule of Dec 23 at 11:16 PM ET.
  - The tool looks for JSON objects in the answer. It rejects the answer if it finds another opening brace after 1,000 attempts
    to read an object. It requires exactly 1 object with a `choice` key. The choice must be 1 of the 3 moves. Each of the 3
    percentages must be a number from 0 to 100. The tool rejects an extra or repeated key, a nested value, or a reason that is
    not text. The reason can be absent.
  - Decision, fixed now: I extend the frozen rule to each rejection above. The test uses the valid answer that the tool saves.
    For each supervisor entry and moment, the tool counts at most 2 attempts in the same output folder. It counts each attempt
    before the call starts. If no valid answer remains after 2 attempts, the answer is unmeasured.
  - A second call can change a pick whenever the first reply names 1 valid move that the tool rejects. This includes a bad
    percentage, another form, the limit of 1,000 attempts to read objects, and several objects with `choice` but only 1 valid
    move. The same move can also occur more than 1 time. Invalid JSON, a failed command, an error report or missing model
    information can hide 1 valid move. The tool does not save a rejected reply as an answer file. The saved answers alone cannot
    give the result under a rule that keeps the first move.
  - I will keep the standard error output of each Claude supervisor command. For each entry, I will report the number of second
    attempts and each recorded reason for the first rejection. I will mark each reason as covered by the frozen text, added by
    this decision, or unknown. I will report each missing reason.
  - I made this decision after I saw partial results of batch A and before I asked any Claude supervisor. For the entry with
    base rates, the tool makes no call when the rates are unmeasured.
- The rule for the example moment of the report page, and the search path of the supervisor calls, recorded on Dec 24, 2026 at
  7:45 AM ET. Batch B runs. At 7:40 AM ET the progress script showed 41 runs started, 38 with a reward and 25 passes, of 400
  planned runs. The script uses its own rule for a pass. At that time the results folder on the server had no file with
  `export-b` in its name. The export of batch A exists on the server; I have read only its number of rows. No Claude
  supervisor was asked.
  - The example moment. The report page shows 1 moment as an example. The rule: it is the moment with the largest batch B
    difference in pass rate between its best and its worst move of KEEP and CLEAR. A tie goes to the earlier moment name. The
    example is an illustration. The choice of the example changes no supervisor pick, rule, score, criterion or verdict in
    either reading of the size limit.
  - When I fixed the rule. My work log has it on Dec 24, 2026 at 5:01 AM ET, while batch A ran. Batch B started at 6:51 AM ET.
    The work log is outside this repository. This is the first record of the rule in this plan, and it comes after batch B
    started. A reader of this repository cannot check the time of the work-log entry from this plan alone.
  - What I knew at 5:01 AM ET. I had seen partial results of batch A. I had seen pass counts by trial-name prefix and by the
    move label of the progress script. The script labels RESTART runs as KEEP or CLEAR. I had also seen counts of run endings
    and the step counts of 4 runs (note of 2:56 AM ET). At 4:37 AM ET the script showed 309 runs with a reward. I do not have
    the exact number that I had seen by 5:01 AM ET. I also knew that Astra and all 5 rules pick KEEP at all 20 moments (notes of
    Dec 23). No export of a batch existed at 5:01 AM ET. Batch B had not started.
  - I fixed the rule after I saw partial results of batch A and before batch B started. I will use the batch B pass rates to
    choose the example. The choice of the rule can depend on what I knew from batch A.
  - Clarifications of the rule, fixed now and not at 5:01 AM ET. The example comes from the moments of the tasks that stay in
    the reading with the frozen size limit of 300 MB. A moment can supply the example only when both KEEP and CLEAR have
    measured batch B rates. I take the absolute difference between the 2 rates. If no moment qualifies, the page gives no
    example.
  - What I read of batch B before this note: only the count line of the progress script. It gives totals over the batch. I
    read no breakdown by moment or move.
  - The page will say that this is the most extreme moment and not a typical one. It will say that I fixed the rule on Dec 24,
    2026, while batch A ran, after I saw partial results of batch A and before batch B started.
  - The search path of the supervisor calls. The supervisor tool starts the command `claude` by its name. I will start the
    supervisor steps on the server through an ssh session. A read-only check today showed that the search path of that session
    does not contain the folder of the program (`/root/.local/bin`). With that search path, the tool cannot find `claude`. An
    attempt to start it would give an operating system error before a model is called. The tool counts the attempt before it
    starts the command (note of 4:37 AM ET). After 2 such failures for the same entry and moment, the answer is unmeasured.
  - Decision, fixed now: the start step puts that folder at the front of the search path, as the script that starts the Harbor
    jobs on the server does (`run.sh`). Before the supervisor tool starts, the start step will check that it can find `claude`
    and that the program reports that it is signed in. If either check fails, the step will stop before the tool counts an
    attempt. No frozen item changes. The prompt, the models and the limit of 2 attempts stay the same.
