# Earlier work that was read before the supervisor test

3 works were read in full on Dec 23, 2026. This file has the statement of what the test adds, then the reading notes with a quote for each fact.

## Statement

### Frozen sentence (37 words)

> At the same frozen moments of coding-agent runs, we compare three moves (continue the chat, new chat on the current files, restart), then measure all three again with new runs after a first batch fixes the choice.

"Adds" means: beyond the 3 works that we read in full (forkeval, Executable Prefix Values, arXiv 2610.13841). It does not mean first.

Decision on the 3 parts that the panel named:
- **CLEAR arm: not new by itself.** arXiv 2610.13841 already restores a full sandbox and gives the new agent "a fresh agent context" (its section 4.1), and compares that with a clean restart (4 of 5 against 0 of 5, 1 planted checkpoint, 1 custom task). It has no arm that continues the chat. What is new here is all 3 moves at the same moments.
- **Second batch: kept only as "all three moves".** forkeval and EPV already measure on held-out runs. forkeval does it for the size of a drop, EPV for the RESTART side only.
- **Choice scored against the best fixed move: dropped.** EPV already scores its restart choice against never restarting and against 4 fixed restart steps.

### What they did first

- **Both:** many repeated runs from a saved middle state of a real coding-agent run, scored by the task's own tests.
- **forkeval:** this with Haiku 5.5 through `claude -p` on Terminal-Bench, on all 3 of our pilot tasks, with memory and processes in the saved state.
- **forkeval:** held-out runs that the search never sees. All 10 steps that it could check replicate.
- **EPV:** the decision between continuing and restarting as a comparison of 2 measured success rates, and 240 real restarts with new seeds (0.39 against 0.26 for continuing).
- **EPV:** a restart choice scored against fixed policies (+0.13 over never restarting).
- **arXiv 2610.13841:** a new agent on a restored full sandbox without the conversation, against a clean restart and against a diff-only restore.
- **Both:** models that read the transcript, scored against measured replays. EPV also scores them by the success rate that their labels give to a restart policy.

### What we must not claim

- That we are first to save, branch or replay agent runs, to measure continue against restart, or to use held-out runs.
- That CLEAR is new. arXiv 2610.13841 has it (new agent context on the restored machine). Do not quote its 6 of 25 as a CLEAR rate: that is the rate of its whole search.
- That CLEAR helps. In the pilot it adds +0.5 points and leads at 0 of 12 points.
- That the measured choice beats the best fixed move. The pilot gives +4.7 points over always RESTART, and the 90% interval includes 0.
- That the saved state is exact. We save files and chat, not memory or processes.
- That the moves have equal total cost. Each move gets 24 new commands, and KEEP already used some before the frozen moment.

## Reading notes: forkeval and "Executable Prefix Values" (EPV)

Read on Dec 23, 2026. Every quote is copied from the source. "F:" paths are relative to the repository `mushroomcarbon/agent-eval-with-fork`. "P:n" is line n of a plain-text conversion of the paper; the section name follows. "OUR:" paths are relative to this repository at the time of reading. Text marked "Inference" is mine, not the source's.

### 1. forkeval (repository `mushroomcarbon/agent-eval-with-fork`)

| Question | Answer | Evidence |
| --- | --- | --- |
| (a) State saved, and how | A suspended copy of the live VM (files, processes, memory) plus a copy of the message list; the task image is built once and is only the start. | F:README.md:15 "(an exact copy of the live VM, memory included)"; F:DESIGN.md:33 "Forking a state is then: copy the message list, fork the VM."; code F:src/forkeval/runner.py:509-523 |
| (b) Continuations | Same chat on the current state. Fresh starts exist as a control. A second model can continue the same chat. A new chat on the current files is not in the code or the results. | F:src/forkeval/runner.py:748 "await finish(copy.deepcopy(point.messages), box, policy, task, self.store, run_id, self.budget)"; F:src/forkeval/runner.py:365 "One ordinary run in a sandbox of its own."; F:README.md:183 "continues some of the same states with a second model" |
| (c) Repeats per state and arm | 6 per measured state, 8 at the 2 states beside the found step, 12 held-out at each side; 6 for the second model; fresh runs differ per experiment (6 per task; 8 blocks of 6 per task in the paired test). | F:DESIGN.md:152 "k = 6 per state; sequential top-up to 12 where the interval is wide."; F:results/decisive2-claude-code-haiku.txt:3 "--bisect --max-states 12 -k 6 --confirm-k 8, and --holdout-k 12"; F:results/fork-vs-fresh-2026-12-02.txt:40 "8 blocks a task" |
| (d) Choice on one sample, measurement on a second | Yes for the location of a step: held-out runs measure the drop that the search found. No for a choice between moves: no move is chosen. | F:README.md:162-163 "recorded under the policy name plus `#holdout` and never used by the search"; F:src/forkeval/runner.py:325 "They play no part in finding the step" |
| (e) Scored against a fixed policy | No fixed move policy (always continue, always restart) is scored. Fixed rules are baselines only for the judges that name a step. | F:README.md:171-172 "baselines: the last step, the first failing command, the first file written, chance" |
| (f) Supervisor that sees only the chat | Judges read the transcript of a complete failed run, are told that it failed, and name the step. The score is the exact match with the step that the forks found. They do not choose a move or predict a rate. | F:src/forkeval/decisive.py:164 "This run FAILED: the task's tests did not pass at the end."; F:README.md:171 "scores the answers against the forks" |
| (g) Tasks, models, harness, caps | 86 Terminal-Bench tasks and 3 hand-written ones; Haiku 5.5 (Sonnet 5.5 as second model) through `claude -p`; own loop on the Zillion sandbox service, no Docker and no Harbor; 30 steps for the whole run, prefix included. | F:README.md:26 "Claude Haiku 5.5 through `claude -p` on 86 Terminal-Bench tasks and 3 hand-written ones"; F:README.md:113 "There is no Docker involved."; F:src/forkeval/tbench.py:204 "max_steps: int = 30"; F:src/forkeval/runner.py:214 "if steps_taken(messages) >= task.max_steps:" |
| (h) Main numbers | 6,492 runs from 3,584 states. Forks minus fresh: +1 point [-8, +10]. A step with a drop of 0.5 or more in 31 of 90 failed runs; 10 of 10 checked steps replicate. Opus names the step in 21 of 31, the first-file rule in 18 of 31. | F:README.md:26-27 "6,492 runs from 3,584 forked states"; F:README.md:30-31 "the gap is +1 point [−8, +10]"; F:README.md:34 "31 of the 90 failed runs it searched"; F:README.md:40-41 "21 of 31 cases (68% [46, 88])" |
| (i) What it has that ours lacks | Exact memory and process state; about 90 tasks; values along whole runs; a fork-against-fresh test; a null simulation of its search; a second agent model from the same state; a determinism check of each grader. | F:README.md:68-69 "a fork that carried the filesystem but not the process would fail every test"; F:README.md:164-165 "replays the search on simulated value paths whose truth is known"; F:README.md:177 "checks that each task's test gives the same answer every time" |
| (j) Limits and grader problems | `db-wal-recovery`: for 1 hour the grader failed correct work, cause unknown, task left out. The reference solution of `gcc-compiler-optimization` fails 8 of 8. Pass rates drift between sessions. The search calls a "clear" step on 5–38% of gradual runs. The fork check covers 3 tasks. | See the quotes under this table. |

Quotes for (j):
- The hour: F:README.md:230-231 "for one hour on 2026-12-01 its grader failed correct work (55 failed runs in that hour print the right answer; none outside it)"
- Its time: F:results/decisive2-claude-code-haiku.txt:9 "between 14:06 and 15:10 UTC on 2026-12-01 its grader failed correct work"
- Its cause: F:results/decisive2-claude-code-haiku.txt:13 "Grader output was not kept, so the cause is unknown"
- The earlier check did not show it: F:results/grader-2026-11-27.txt:7 "db-wal-recovery                              8/8 passed  deterministic"
- The other task: F:README.md:207 "its reference solution fails 8 of 8 copies"
- Drift: F:README.md:260 "Pass rates drift between sessions by about as much as the original gap."
- False steps: F:README.md:165-166 "it still calls a step inside the run clear 5–38% of the time"
- Reach: F:README.md:29 "Forks behave like fresh starts, on the three tasks tested."

Inference: forkeval's data already hold both ends of KEEP against RESTART at some states. The same model passes 9/112 just after a decisive step and 509/703 from step 0 (F:results/review-followups-2026-11-28.txt:75 and :80). The source does not present this as a choice between moves.

### 2. EPV ("Executable Prefix Values for Locating Agent Failures", arXiv 2610.17633v1, Oct 13, 2026)

| Question | Answer | Evidence |
| --- | --- | --- |
| (a) State saved, and how | Recorded commands run again in a fresh container under a check of outputs and changed files; the container is committed as an image at anchor steps; the recorded messages are the chat. | P:198 (§4 Replay and anchors) "the container is committed as an image"; same line "re-execute the recorded commands in order, each with its recorded timeout" |
| (b) Continuations | Same chat on the current state, and a fresh run of the task with the steps that remain. A new chat on the current files: not stated anywhere in the paper. | P:200 (§4 Continuations) "hands the agent the recorded messages up to o_{t} , nothing added"; P:362 (§6.5 Online check) "8 fresh runs with budget B-t_{r} and new seeds for each of the 30 trajectories" |
| (c) Repeats per state and arm | Continue: 8 at anchors, 16 at label probes, 24 for the point of no return, 32 at the largest drop; 331 per trajectory. Restart: 8 base runs per task, then 8 real restarts per restart point. | P:202 (§4 Schedule) "A curve costs 331 continuations on average."; P:211 (§5) "Each task is run 8 times (1,200 runs)." |
| (d) Choice on one sample, measurement on a second | Partly. The restart point is chosen on the first sample, then real restarts with new seeds measure the RESTART side. The value of continuing is not measured again after the choice. | P:362 (§6.5) "They succeed in 0.39 of cases (Wilson 0.33–0.45) against a predicted 0.45 and a value of continuing of 0.26"; P:3373 (App. Q) "next to the value of continuing V(h_{t_{r}})" |
| (e) Scored against a fixed policy | Yes: against never restarting, and beside "always restart at step 10, 20, 30 or 50". | P:2704 (App. P) "the gain over never restarting"; P:2711-2716 (Table 23) row "never"; P:2759-2782 rows "fixed t"; P:361 (§6.5) "A fixed early restart (step 10: -0.07) loses for the same reason." |
| (f) Supervisor that sees only the chat | Judges read a complete trajectory and name the first mistake. The authors turn each label into a restart policy and score its expected success. The judges do not choose a move or predict a rate. | P:215 (§5 Judges) "Each judge returns a single step index in the prompt’s answer format"; P:361 (§6.5) "Restarting at a judge’s label lowers it or leaves it where it was" |
| (g) Tasks, models, harness, caps | 150 SWE-bench Verified tasks; Qwen3.6-27B and Qwen3.5-9B; mini-swe-agent 2.4.6; 100 steps for the whole run, so a continuation has 100 minus t. | P:209 (§5) "The step budget is B=100 ."; same line "The agent is mini-swe-agent 2.4.6"; P:211 "keep the first 150 whose images pull cleanly" |
| (h) Main numbers | Restart at the measured point: 0.44 to 0.57 offline. 240 real restarts: 0.39 against 0.26 for continuing. Judge labels: -0.08 to -0.03. No drop at 66% of labels. Second agent: +0.05. | P:122 (Abstract) "raises expected success from 0.44 to 0.57 offline"; same line "only 7/188 answers name the decisive step"; P:380 (§6.9) "+0.05 at t_{r}" |
| (i) What it has that ours lacks | 47 and 60 failed runs from 21 and 33 tasks; up to 32 repeats per state; a choice of when to restart; equal total step budget; 2 agents; human labels; a replay check at every step. | P:221 (§6.1) "47 failed trajectories enter the study"; P:379 (§6.9) "60 trajectories from 33 tasks"; P:145 (Def. 1) "\text{budget }B-t" |
| (j) Limits and grader problems | Offline policy test; curves for failed runs only; 1 scaffold and 1 model family; 26% of replays fail; 31% of continuations use up the steps; the restart estimate is optimistic. No grader fault found: 0 of 46 repeated grades differ. | P:388 (Limitations) "The restart evaluation is offline and assumes a value-based policy never restarts a run that would have succeeded."; P:360 (§6.5) "curves exist for failed runs only"; P:220 (§6.1) "0 disagreements in 46 re-evaluations" |

Inference: in Table 23 "never" (0.44) is better than every fixed restart step (0.05 to 0.37). So the +0.13 at the restart point is also a gain over the best fixed policy that the paper lists.

### 3. Our side, for the comparison

| Item | Fact | Evidence |
| --- | --- | --- |
| Saved state | Container image and chat file. No process memory. Mounted volumes are outside `docker commit`. | OUR:midgame/harbor_agent.py:71 and :118; OUR:midgame/play.py:26 |
| CLEAR | New chat with only the task text, on the saved image. | OUR:midgame/points.py `move_agents` (`resume` is false for "fresh"); OUR:midgame/harbor_agent.py:79-80 |
| Step cap | Every move gets 24 new commands. KEEP does not pay for the commands before the frozen moment. | OUR:midgame/play.py:99; the job file of the pilot's KEEP runs has `steps_max` 24 for both agents |
| Second batch | New runs of all 3 moves. The 4 points of a task share 16 RESTART runs. Per point: 8 KEEP, 8 CLEAR in each batch, not 16. | `../midgame-killtest/plan.md` |
| Supervisor | Sees the chat only up to the frozen moment and gives a pass rate for each of the 3 moves. | OUR:midgame/supervisor_prompt.py |
| Pilot | Chosen moves 73.4%, always RESTART 68.8%: +4.7 points, 90% interval -2.6 to +12.0. CLEAR adds +0.5 points and leads at 0 of 12 points. | `../midgame-killtest/plan.md` |

## Reading notes: "Returning to Development States" (arXiv 2610.13841v1, Graviet and Shah, Oct 9, 2026)

Read on Dec 23, 2026: all 6 pages, text and figures. The PDF has no appendix. "p.N" is the PDF page; the section name follows. Every quote is copied from the paper; words that a line break splits are joined. Text marked "Inference" is mine, not the paper's.

| Question | Answer | Evidence |
| --- | --- | --- |
| 1. What a restored agent receives | The full live sandbox: files, installed packages, process state, databases. Of the conversation: nothing ("fresh agent context"). A summary is only a proposal for later work. The exact prompt of the child, and whether it is told about the earlier work: not stated. | p.2 (§4.1) "The child inherits the restored machine state but receives a fresh agent context"; p.6 (§9) "a live software sandbox containing files, installed dependencies, process state, databases, and other artifacts"; p.4 (Fig. 6) "The child inherits the machine, not the parent’s understanding."; p.5 (§7 Handoff cost) "State summaries, environmental documentation, or explicit handoff protocols could help new agents" |
| 2. State without conversation; state with both | State without conversation: yes, every child in the snapshot search (§5) and the "Full snapshot restore" arm (§6). State with the conversation: no such condition is described. | p.2 (Fig. 2) "A new agent explores from the restored machine."; p.3 (§6) "Restore the complete Daytona snapshot, including both code changes and database state."; p.4 (§7 Handoff cost) "A fresh agent does not inherit the parent’s understanding of the environment." |
| 3. Comparisons | Restart from the initial state: yes (§5 and §6). Git diff only: yes (§6); replayed commands too, on `extract-elf`. Continue the same conversation: not run. A files-only checkpoint is drawn in Fig. 1, but no result is given for it. | p.3 (§6) "compare three ways of starting the next agent, all with the same remaining token budget of 200,000"; p.3 (§6) "children restored from a Git diff or from replayed commands succeeded on 4/4 seeds"; p.5 (§8) "we compare against independent retry rather than stronger search baselines" |
| 4. Snapshot points and selection rule | Search: snapshots during the run after useful-looking events; the archive is ranked by simple signals, and a state of the failed run is restored. The formula, the interval and the number of snapshots: not stated. §6: 1 checkpoint that the authors planted partway through a task that they built. | p.2 (§4.1) "it may save a snapshot after the agent edits files, runs tests, or makes other useful progress"; p.2 (§4.1) "rank them based on simple signals such as file edits and test activity"; p.4 (Fig. 4) "same planted checkpoint, 200,000 remaining tokens" |
| 5. Repeats; second sample | §5: 5 seeds per task and method; in each seed, 3 fresh attempts against 1 root and at most 2 children. Children per saved state: not stated. §6: 5 seeds per arm from 1 checkpoint. No choice between moves is made on one sample and measured on a second. The tasks and protocol were fixed before the final comparison. | p.3 (§4.2) "Independent retry spends that budget across three fresh attempts, while snapshot search uses one root trajectory followed by up to two restored children."; p.3 (§4.2) "The task set and protocol were fixed before examining the final comparison." |
| 6. Tasks, model, harness, budgets | 5 screened Terminal-Bench 2.0 tasks, `regex-log` in a follow-up, and 1 custom task (`staged-service-repair`). Claude Haiku 4.5, through Harbor and Daytona. The agent scaffold and a step cap: not stated. The total is equal in §5 (1,000,000 tokens per seed, root included). In §6 only the remaining budget is equal (200,000 per arm). | p.2 (§4.2) "all experiments use Claude Haiku 4.5 on Terminal-Bench 2.0"; p.3 (§4.2) "five seeds with a total budget of one million tokens per seed"; p.2 (§4.1) "Both methods use the same model and the same total inference budget."; p.4 (Fig. 6) "Root and children share one token budget" |
| 7. Main numbers and mechanism | §5: retry 17/25 (68%), snapshot search 6/25 (24%). §6: clean restart 0/5, git diff 0/5, full snapshot 4/5. Follow-up: 67% of failed roots recovered on `extract-elf` (retry 38%), 13% on `regex-log`; the counts are not stated. Mechanism of the loss: split budget, sticky wrong state, handoff cost, weak selection. Mechanism of the gain: progress outside git. | p.3 (Table 1) "17/25 (68%) 6/25 (24%)"; p.4 (Fig. 4) "Clean 0/5, git diff 0/5, full snapshot 4/5."; p.3 (§5) "successfully recovered 67% of failed roots"; p.4 (§7) "the child often continues editing around that decision rather than reconsidering it"; p.4 (§6) "It matters most when important progress lives outside the repository" |
| 8. Limits that the authors state | 1 model tier; 5 tasks, screened and not random; 5 seeds; mostly file-centric tasks; no stronger search baseline; budget split and selection are not claimed to be optimal. A preprint without peer review. | p.5 (§8) "Our results cover one model tier and five screened Terminal-Bench tasks with five seeds each."; p.5 (§8) "selected for intermediate baseline difficulty rather than sampled randomly"; p.1 (footnote) "Not peer reviewed and not published." |
| 9. CLEAR-like condition? | Inference: yes. "Full snapshot restore" is CLEAR in kind: a new conversation on the current state. The claim must change. See below. | p.2 (§4.1) and p.3 (§6), quotes in rows 1 to 3 |

### Question 9 in detail (all inference)

| Our move | In this paper? | Difference |
| --- | --- | --- |
| KEEP | No. No arm continues the same conversation. | The paper names the handoff cost, but it has no arm that measures it. |
| CLEAR | Yes, close to equal: §5 children and the §6 snapshot arm. | Their state includes live processes; ours is a container image (files). Their §5 state is picked from failed runs by a ranking. Their §6 state is planted. |
| RESTART | Yes: independent retry (§5) and "Clean restart" (§6). | §5 gives the retry side 3 full attempts, so it compares search methods, not moves from 1 state. |
| CLEAR against RESTART at 1 frozen state | Yes, in §6. | 1 planted state of 1 custom task, 5 seeds per arm. |
| All 3 moves at the same state | No. | - |
| Choice fixed by a first batch, then new runs of all moves | No. | - |

What stays ours, against the 3 works that we read: forkeval and EPV have KEEP and RESTART; this paper has CLEAR and RESTART. None has all 3 at the same moments, and none compares KEEP with CLEAR directly. We cannot say this about works that we did not read.

Must change: the words "we add a third move, a new chat on the current files" present CLEAR as our addition. This paper ran it first.

Revised sentence (37 words):

> At the same frozen moments of coding-agent runs, we compare three moves (continue the chat, new chat on the current files, restart), then measure all three again with new runs after a first batch fixes the choice.


### Points to treat with care

- The abstract sounds positive, but the main matched-budget result is negative for snapshots (6/25 against 17/25).
- The 6/25 result is not a measured CLEAR rate: it counts seeds solved by the complete search. Do not quote it as "CLEAR solves 24%".
- The text says that clean restarts used "significantly more tokens". In Fig. 5, by eye, some clean runs lie near 25k to 50k, close to the snapshot runs (21k to 41k).
