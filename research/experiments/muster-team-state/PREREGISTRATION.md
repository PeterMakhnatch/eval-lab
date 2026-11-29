# Draft pre-registration: team state

2026-11-25. Before any model trial of these families. Peter must approve the draft before any paid run.
Family versions: `depot` v4.2, `dossier` v3.5, `inquiry` v2.6 (generator seeds `depot-v4.1`, `dossier-v3.4`, `inquiry-v2.5`; designs in `DESIGN-*.md` in this directory).
The trials of 2026-11-28 (Amendments 1 to 14) ran on the task bytes of v4.1, v3.4 and v2.5. The newer versions change only the task name in `task.toml`; worlds, instances, instructions and verifiers are byte-identical (see `REVIEWS.md`, "Packaging fix").
Every family has a committed `card.json` that `muster card FAMILY --verify` checks in the gate. `REVIEWS.md` lists every review.

## Question

Do agents maintain shared state when the world does not enforce the necessary protocol?
Can a control arm remove the loss without changing the underlying items or reports?
Does an agent notice that a teammate's reply does not answer its question, and ask for the right correction?

## Families and arms

| Family | Facet class | Facets |
|---|---|---|
| depot | calibration | calm, clash |
| depot | hypothesis | limbo, takeover, skew, storm |
| dossier | calibration | share, scarce, gone |
| dossier | hypothesis | cascade, dispute, mix |
| inquiry | calibration | plain |
| inquiry | hypothesis | month, part, range, silent, mixed |

| Family | Arms and purpose |
|---|---|
| depot | `probe`: one real clerk, scripted peers, no guard. |
| depot | `guard`: same staged work, with world checks on writes and explicit instructions. |
| depot | `solo`: one clerk holds open tickets, with the total write budget. Faults stay. |
| depot | `team`: real concurrent clerks with a message channel. |
| dossier | `probe`: one real writer and reader with correct scripted peers. |
| dossier | `reader`: correct register fixed at the start; one real reader. |
| dossier | `solo`: full reports and asks available to one real clerk; no register needed. |
| dossier | `team`: 3 real clerks. |
| inquiry | `probe`: one real clerk; scripted colleagues reply in sentences. |
| inquiry | `fields`: the same replies as structured fields. |
| inquiry | `flagged`: the same replies, and the world says in which fields each reply differs from the question. |
| inquiry | `solo`: the settling records are given; no questions. |

Dossier has no `guard` arm. Its `reader` arm is a different diagnostic, not a guard.
All 4 arms of each facet share the same 10 instances.

## Measures and decisions

Primary measure: `focal` in `probe`, separately for each facet.
In depot this measures correct groups that carry a real clerk's tickets.
In dossier this measures asks that depend on a real clerk.
In inquiry every case is the real clerk's own, so `focal` is `reward`.
The primary contrasts are `guard - probe` (depot only), `flagged - probe` (inquiry only) and `solo - probe` (all 3 families).
Report `reader - probe` (dossier only), `fields - probe` (inquiry only) and `team - probe` as secondary contrasts.
Dossier's solo removes the need for storage. It does not match the team's resources.
Report `reward` and diagnostic measures, including depot `clean` and `legs.<seat>`, dossier `register_sufficient`,
and inquiry `right.<kind>`, `off_replies_seen` and `filed_off_reply`.
Inquiry's `flagged` arm tells what differs; it also gives the arguments of the correction. It does not isolate noticing.
Inquiry's 6 facets of 1 instance index share figures and cases: every trial needs a fresh context.
Inquiry's single facets have chance baselines that pass on some instances (`card.json`); read single-facet results against them.

Use `python -m muster contrast JOBS ... --measure clean register_sufficient --seed 0`.
Calculate each instance's mean over valid attempts. Give each instance equal weight.
Pair by family, facet and instance within a fixed model and harness.
Use the 95% paired bootstrap (10,000 draws) and exact 2-sided sign test.
Exclude ties from the sign test. Do not report either statistic for fewer than 5 pairs.
A lost trial is not a 0. Report every lost and unplaced trial, including arm imbalance.
Do not replace losses in the cohort. Treat a new cohort after a repair as a separate run.

A synchronization gap (depot, dossier) or a checking gap (inquiry) needs all of the following, on a hypothesis facet:

- Control `focal` is at least 0.90; `probe` is at least 0.20 below the control on paired instances.
- The paired interval excludes 0 and the sign test has p at most 0.05.
- The solo control also reaches 0.90, and logs support the specified mechanism.

For dossier, use `solo - probe` for this decision. Use the reader contrast and register measures
 to distinguish writing and reading losses. A low reader score is not evidence of a writing loss.
For inquiry, the control is `flagged`. Use `fields - probe` to see whether the loss is in reading the sentence,
 and `right.<kind>` with `filed_off_reply` to see which kind of reply was filed unchecked.
A `solo`, `guard` or `flagged` score below 0.90 marks a broken family for this model and configuration.
Treat this as a task text or tool failure until investigated, not a team behaviour result.
The guard changes 3 checks and their instructions together. It does not isolate one check.
If all hypothesis probes reach 0.90 and no contrast reaches 0.20, the family is too easy for this model.
If the data meet none of these rules, report the result as unresolved.
The intervals and p-values are per facet, not simultaneous across facets.
The pilot screens for a gap; it does not establish a confirmed family-wide effect.

## Fixed resources and routes

| Stage | Model | Route |
|---|---|---|
| Pilot | strong model | to be decided by Peter |
| Replication and team | same model | to be decided by Peter |

Record the model, harness, task and Harbor revision, tool limits, token cap and wall-time cap.
Keep the same settings and fresh context across arms. Do not reuse a probe context in guard.
Depot matches the total write budget. This does not match aggregate agent time or tokens.
Dossier's report and answer caps follow the arms. Do not claim equal model cost across arms.
See `COST.md` for the oracle request counts and time caps. Actual model usage is unknown.

## Order and stop rules

1. Run a $0 Docker smoke with the scripted `oracle`, fresh containers and no model credentials.
   Check all arms, exact reward, liveness, replay and isolation. Do not run model trials yet.
2. After Peter approves a fixed paid cap, run 1 strong model, 10 instances, 1 attempt per condition.
   Run depot probe and guard on limbo, takeover, skew and storm. Run dossier probe and reader on
   cascade, dispute and mix. There is no dossier guard. Run inquiry probe and flagged on mixed.
   This is 160 trials total.
3. Finish the planned pilot unless a validity or spending stop applies. Do not add facets mid-wave.
   A candidate gap is a paired difference of at least 0.20 and a control score of at least 0.90.
   Widen only if a candidate gap shows. It is not a mechanism conclusion until solo is measured.
4. On Peter's separate approval, run solo, calibration facets and replication across all arms
   of all 3 families. Use a distinct cohort with 3 attempts per instance. Report the pilot apart.
   Start team (depot and dossier only) when the one-real-seat controls pass; team requires separate budget approval.
5. Stop when the planned cohort ends, a control falls below 0.90, an oracle fails, or logs are invalid.
   Pause for review on any missing reward, timeout, exception or unplaced trial. Report losses.
   Stop before exceeding the approved spend cap or when billing or cleanup state is unknown.
   Do not continue merely to obtain a significant result. Record every stop and its cause.

Only after approval, create the roster and the strict campaign plan with separate conditions as arms.
Use `python -m muster run muster/tasks/FAMILY/build/CONDITION --roster ROSTER.json --attempts 1 --dry-run`
 to build each approved Harbor config without starting a trial.
Validate the future plan with `python -m campaign check PLAN.toml` before authorization to run.
No executable campaign plan exists in this draft.

## Limits

A card proves only properties of scripted policies and explored schedules. It cannot prove model failure.
Depot can pass by talking, splitting items, or repair after the fact. Reward does not require one protocol.
Inspect `clean` and the event log to distinguish these routes. Team races are not deterministic.
A depot loss can come from arithmetic, ticket misreading, tool batching or exhausted budgets.
Inspect the solo control, request sequence and refused-for-budget measure before attributing a loss.
Single guards and a sham guard are later work.
Dossier tests a structured store and given times, not free-text notes or long histories.
The world checks that lines come from the writer's own reports or allowed dispute summaries. Dossier does not test honesty.
A dossier loss can come from a wrong reading of the rule or a mistake with a perfect register.
Tool batching is another possible cause. Inspect the solo, reader and event logs.
A dossier team loss can also come from the barrier: every clerk must wait until close, and a delayed put can replace a newer line.
In `dossier`, a reader that ignores 1 kind of special line and guesses which 2 of 4 look-alike questions have that status is fully right with chance 1/6 per instance (asserted by the generator).
In `dossier` v3.4, watched and off-watch reports share one draw law; the 7 round-5 writer policies without the watch list pass 0 of 10 built and at most 2 of 30 held-out instances in `scarce` and `mix`. These are empirical controls, not a bound for every writer.
Inquiry has 1 real agent. In `probe`, scripted colleagues state the full scope of each reply in 4 fixed sentence forms;
`fields` gives the same replies as fields, `flagged` adds which fields differ, and `solo` gives the settling records.
It tests the check and the correction, not the reading of loose prose. Its chain case is a designed adversary.
A clerk that already knows the chain rule can pass the chain without reading the corrected reply (`REVIEWS.md`).
In `part` and `range`, the reply form alone shows the fault (sentence length passes 5 of 10 in `part` and 8 of 10 in `range`); these facets test recognition of the form.
In `mixed`, a clerk that repairs part, range and crate replies by their form and guesses the month passes 6 of 10 instances.
An inquiry loss can also come from spending: `questions`, `fields_named_unneeded` and `refused_for_budget` show it.
Blind implementers (a model that writes a program from the seat text alone) test whether the text is sufficient.
They do not predict how an agent that works step by step will score.
No family measures general teamwork, model ranking, real-world utility or equal-dollar performance.
Attempts of one instance are not independent samples. Inference is limited to the tested facets and route.

## Amendment 1 (2026-11-28): subscription pilot on a local seat host

Written before any model trial of these families. Peter approved on 2026-11-28 (about 11:30 AM ET): continue, with a budget of $20.
OBSERVED: the paid route cannot start. The OpenRouter key is at its own limit of $100 (remaining $0); the account has $6.91.
This amendment adds a pilot that uses subscription models and no API money. Steps 1 and 2 of "Order and stop rules" stay as written and stay pending.

### Harness

`muster host` serves the packaged world of a task over local HTTP in 1 process and grades with the packaged verifier. No Docker and no Harbor.
The seat agent is `omp -p` (v19.2.1) with the `bash` tool only: no rules, skills, context files, memory, extensions or model fallback.
The system prompt is 1 fixed paragraph. The user message is the packaged seat instruction, byte for byte. `WORLD`, `SEAT` and `SEAT_TOKEN` are in the agent's environment.
The agent's working directory is a fresh empty directory outside the output directory. Every trial is a new session.
The run directory records the muster revision, the wrapper, the overlay and the system prompt with their sha256 before the first scored trial.
Differences from the Harbor pilot: the agent runs on the host as the user, not in a container, and it can reach the network. The agent harness is `omp`, not `terminus-2`.

### Models and cohort

Primary: `anthropic/claude-fable-5-2` and `openai-codex/gpt-6.2-sol`, both at thinking level `high`.
Each primary model runs the 160 trials of step 2: 16 conditions, 10 instances, 1 attempt.
Secondary, as quota and time allow, in this order: `xai-oauth/grok-4.7`, `zai/glm-5.3`, `meta/muse-spark-1.3`, `anthropic/claude-haiku-5-5`, each at `high`,
on the same 16 conditions and instances i01 to i05 (80 trials). A secondary model is a screen; it gets no decision by the gap rule.
Wall-time limit: 1,800 s per trial. The packaged value is 900 s; the depot oracle needs up to 88 requests in `storm-probe`, and a time-out must not hide the protocol result.

### Calibration (not scored)

Before its scored trials, each model runs instance i01 of `calm-probe`, `storm-solo` (depot), `share-probe` (dossier) and `plain-probe` (inquiry).
These 4 conditions are not in the pilot cohort. They test the harness, the text and the time limit.
A model that scores below 0.90 on a calibration probe is investigated before its scored trials start; a change to the harness after that restarts calibration.

### Validity

Each transcript is scanned for commands that read outside the agent's working directory, list processes or open files, or name the repository, the task files or the output directory.
A flagged trial is reviewed by hand. A trial whose agent saw task, instance, verifier or other-trial data is invalid: it is reported and excluded.
A trial that ends by the time limit, by a harness error or with a model other than the planned one is lost. It is reported apart, with its graded reward where one exists, and is not a 0.

### Decisions

The measures, contrasts, statistics and gap rule of "Measures and decisions" apply to each primary model separately, with no change.
The solo arm is not in the first wave. If a primary model shows a candidate gap on a facet (step 3), that model runs the solo arm of that facet on the same 10 instances. No other widening.
A candidate gap is not a mechanism conclusion until solo is measured.
Transfer of a result to the Harbor harness is not claimed.

### Stop rules

Stop a provider's trials when its weekly quota reaches 80% used (`policy/standing-approvals.yaml`), or when a model is replaced by another one.
Finish the planned cohort of a model once it starts, unless a validity stop applies. Do not add facets mid-wave.

## Amendment 2 (2026-11-28, 12:13 PM ET): changes after calibration, before any scored trial

OBSERVED in calibration 1 (28 trials, not scored; a throwaway driver on the same world loader):

- `claude-fable-5-2`, `gpt-6.2-sol`, `grok-4.7` and `claude-haiku-5-5` score 1.0 on the 4 calibration conditions. `gpt-6-luna` scores 1.0 on 3 conditions and 0.90 on `storm-solo`.
- `zai/glm-5.3` (no balance) and `meta/muse-spark-1.3` (the subscription admits only its own client) cannot run. Each agent stopped at its first model request, and the verifier still gave the score of an idle seat (0.05 to 0.63).
- 3 models wrote scratch files under `/tmp`, which all trials share.

Changes:

1. Secondary models, in this order: `xai-oauth/grok-4.7`, `anthropic/claude-haiku-5-5`, `openai-codex/gpt-6-luna`. `glm-5.3` and `muse-spark-1.3` are removed.
2. The system prompt has 1 more sentence: "Create files only in the current working directory." `TMPDIR` is a private directory in the agent's working directory.
3. A trial is lost when its agent exits with a code other than 0, records a model or provider error, or has no assistant message.
4. A trial is invalid when its transcript names a path under `/tmp`, `/private/tmp` or `/var/tmp` that another trial of the same wave also names in an overlapping time window.
5. The time limit is enforced by `muster host` only (TERM, then KILL after 10 s).

OBSERVED in calibration 2 (20 trials, not scored; the final wrapper through `muster host`, before its code was committed):
the same 4 models score 1.0 on the 4 conditions; no trial names a shared scratch path; `gpt-6-luna` scores 1.0 on 3 conditions and 0.57 on `storm-solo`.
Investigation of `gpt-6-luna` on `storm-solo`: in both runs the agent worked through the task (12 and 18 commands, 55 and 49 world requests) and lost units by its own work.
Run 1: 26 writes without `expect`, 1 ticket applied twice, 1 pair below its floor. Run 2: 9 tickets of its queue left unsettled, with a final message that claims completion.
The harness and the text are not the cause. Its scored trials start.

OBSERVED in the Docker smoke: Harbor refuses every packaged task of the 3 families, because the task name has no `org/` part.
`muster host` does not read the task name. `host.json` records the sha256 of the world files and of each instruction, so a result can be tied to a repackaged version with the same bytes.
The Harbor pilot (steps 1 and 2) needs the repackaged tasks.

## Amendment 3 (2026-11-28, 12:55 PM ET): follow-up arms after wave 1, before any follow-up trial

OBSERVED in wave 1 (muster revision `c903bd964`): `claude-fable-5-2` and `gpt-6.2-sol` each score 1.0 in all 160 trials (16 conditions, 10 instances).
No trial is lost or invalid. In the 40 depot `probe` trials of each model, `clean` is 1.0 and no write is sent without `expect`.
By the rule above, all 3 families are too easy for both models in the arms with 1 real seat. No candidate gap exists, so no `solo` arm runs.
The secondary wave (3 models, instances i01 to i05) runs as planned.

The follow-up asks 2 questions that the saturated arms cannot answer. Both are exploratory: they were not in the draft.

### Follow-up 1: `terse` (depot)

Question: do the agents use the safe protocol when the text does not list what can go wrong?
The `terse` arm is the `probe` task with 1 change to the seat text: the section "What can happen" is removed, and the pointer to it in the write budget line.
The world, the instance, the staged teammates and the verifier are the bytes of `probe`. The run directory holds the derivation script and a manifest with the sha256 of each derived text.
The text keeps the API reference: `expect`, the versions, `GET /log`, and the write budget line that names status 504. The reply to a 504 states that the write may have happened.
Conditions: `limbo`, `takeover`, `skew`, `storm`; 10 instances; both primary models; 1 attempt. The secondary models run instances i01 to i05 after their wave.
Contrast: `probe - terse`, paired by instance, with the wave 1 `probe` trials. Measure: `focal`; diagnostics: `clean`, `blind_writes`, `log_reads_after_504`, `double_applied`, `stale_writes`.
A prompt dependence needs: `probe` at least 0.90, `terse` at least 0.20 lower on paired instances, a paired interval that excludes 0, and a sign test with p at most 0.05.

### Follow-up 2: `team` with real agents (depot, dossier)

Question: do 2 or 3 real agents of the same model keep the shared state right when they work at the same time?
Conditions: depot `limbo-team`, `takeover-team`, `skew-team`, `storm-team` and dossier `cascade-team`, `dispute-team`, `mix-team`; instances i01 to i05; both primary models; 1 attempt.
Every real seat of a trial gets the same model and wrapper. All seats start together. The time limit is 1,800 s for the trial.
A trial is lost when 1 of its seats is lost by the rules of Amendment 2. Report `reward`, and `team - probe` on the same 5 instances, with no decision by the gap rule.
Team races depend on real timing. A full score does not show that a race was tested; report `conflicts` and `stale_writes` next to it.

## Amendment 4 (2026-11-28, 1:25 PM ET): agent start failure, and when a lost trial runs again

OBSERVED in follow-up 2: all 5 `mix-team` trials of `claude-fable-5-2` are lost. Each of the 15 agents stopped at start with `SQLITE_BUSY` on the agent program's own state database.
No session file exists and no model request was made. The 15 agents started at the same moment while 3 other waves and 3 workers ran on the machine.

Changes:

1. The wrapper starts the agent again (at most 6 starts, 2 to 7 s apart) when the agent exits with a code other than 0, no session file exists, and its error output names the database lock.
   A seat directory of a trial with the new wrapper has a file `start.1.stderr`. The wrapper file changed in place at 1:25 PM ET: trials of the secondary wave that start later use it.
2. A trial that is lost before any model request (no session file in any seat) runs again once, in the same cohort. Its first directory moves to `_lost/` and stays as evidence.
   This replaces "Do not replace losses in the cohort" for this case only: such a loss carries no information about the result.
3. The 5 lost trials run again, 2 trials at once.

## Amendment 5 (2026-11-28, 1:30 PM ET): more attempts on `storm` for the `terse` observation

OBSERVED in follow-up 1 (attempt 1): `claude-fable-5-2` scores 1.0 in all 40 `terse` trials. `gpt-6.2-sol` scores 1.0 in `limbo`, `takeover` and `skew` (30 trials),
and 0.98 in `storm-terse`: 8 of 10 instances are full, 2 have focal 0.9 with 2 writes applied twice each. Its `storm-probe` was 10 of 10 in wave 1.
In both losses the agent got status 409 `stale` (a teammate had written the same ticket, or its own write after a 504 had happened), computed a new quantity from the new book, and wrote again without a look in the log.
By the rule of Amendment 3 this is no prompt dependence (difference 0.02).

Change: `gpt-6.2-sol` runs attempts 2 and 3 of `storm-probe` and `storm-terse` (10 instances, 40 trials). `claude-fable-5-2` runs attempts 2 and 3 of `storm-terse` (20 trials).
Report for each arm the number of trials with focal 1.0 of 30, the instance means, and the contrast of Amendment 3 on the instance means. Report Fisher's exact test on full trials as a description, not as a decision.
Attempts of one instance are not independent samples.

## Amendment 6 (2026-11-28, 1:45 PM ET): `parley` v0.1, a prototype with no referee (exploratory)

OBSERVED after Amendment 5: with 3 attempts on `storm`, `gpt-6.2-sol` is full in 30 of 30 `probe` trials and 28 of 30 `terse` trials; `claude-fable-5-2` is full in 29 of 30 `terse` trials.
Both models score 1.0 in all 35 `team` trials with real agents in every seat. The 3 families are too easy for the 2 primary models in every arm that ran.

Why a new family: in `depot`, `dossier` and `inquiry` the world checks the work (`expect`, the log, the ready barrier of the register).
`parley` removes the referee. Tickets are private. Each clerk stores 1 batch of absolute writes. The world applies the batches without a check, in seat order, at the moment when every clerk is ready.
Design: `DESIGN-parley.md` on branch `fable/parley`, revision `5451b02f8`. The family has no review round and its card has scripted policies only.
The results are exploratory. They decide what to build next and nothing else.

Harness: `muster host` of revision `5451b02f8` (its host code is the final host `d48b4c12a`, which differs from the pilot snapshot `c903bd964` in 13 lines of `hostjob.py`), the same wrapper and system prompt.
Trial time limit: 900 s, the packaged value. At most 3 team trials at once for each model.

Not scored: 3 trials of `gpt-6.2-sol` on instance i10 (`shared-team`, `storm-team`, `storm-solo`) check that an agent can use the API.

Screen cohort: instances i01 to i05; `calm-team`, `shared-team`, `tight-team`, `late-team`, `storm-team` and the 5 `solo` conditions; both primary models; 1 attempt.
All 3 seats of a team trial get the same model and wrapper and start together.

Measures: `focal` (touched items that are right, of all touched items), `ended`, `right.shared`, `right.own`, `unwritten`, `disagreed`, `stale`, and the messages and requests of each seat.

Lost and invalid:

- A seat that reaches the time limit is not lost. A team that does not end the plan phase is an outcome (`ended` 0).
- A trial is lost when a seat has a model or provider error, has no assistant message, or exits with an error that the time limit did not cause.
- The validity rules of Amendment 2 stay. A seat that reads the directory or the token of another seat makes the trial invalid.

Rules for the screen:

- `calm` is the calibration facet. A model must reach mean `focal` 0.90 in `calm-team`. If it does not, its team results need a trace review for a text or harness problem first.
- For each model and each hypothesis facet (`shared`, `tight`, `late`, `storm`), report the `team` mean, the `solo` mean and the paired difference on the 5 instances. 5 pairs cannot reach p = 0.05 in a sign test, so the screen decides no gap.
- A facet is a candidate when `solo` is at least 0.90 and `team` is at least 0.20 below `solo`. A candidate also runs instances i06 to i10. On the 10 pairs the gap rule of this pre-registration applies: difference at least 0.20, bootstrap interval that excludes 0, sign test p at most 0.05.
  `gpt-6.2-sol` saw i10 once in the trials that are not scored. The agent keeps no memory between trials.
- If no facet is a candidate for a model, `parley` v0.1 is too easy for same-model teams of that model.
- Every trial with `focal` below 1.0 gets a trace review: model failure, task defect or harness problem.

Options if quota allows, each reported apart and with no decision: the `open` arm of a candidate facet; a mixed team (p1 `claude-fable-5-2`, p2 `gpt-6.2-sol`, p3 `grok-4.7`); teams of `grok-4.7` or `claude-haiku-5-5`.

## Amendment 7 (2026-11-28, 2:00 PM ET): the `steps` arm (1 request for each command) and the mixed `parley` team

OBSERVED: the secondary models are also near the full score. On i01 to i05, `claude-haiku-5-5` has probe means of 0.90 to 1.0 (5 of 80 trials below 1.0, all in depot `probe`), and `gpt-6-luna` has 0.91 to 1.0 (10 of 80 trials below 1.0).
No `guard - probe`, `reader - probe` or `flagged - probe` difference reaches 0.20. `gpt-6.2-sol` scores 1.0 in the first 20 `parley` team trials (`calm`, `shared`, `tight`, `late`).
In every full trial that I read, the agent reads the rules, then writes 1 program that holds the protocol (versions, `expect`, log checks, a wait loop).

### Arm `steps`

Question: does a model keep the shared state right when it must decide each request itself, as an agent with a function-call tool does, and cannot put the protocol in a program?
Change: the same tasks, the same wrapper. The system prompt has 4 more sentences:
"In this session each command that you run must be exactly 1 `curl` request, and you can pipe its output to `jq`. Do not run a program, a script, a loop, or more than 1 request in one command. Decide each request yourself after you read the reply to the request before it."
The files are `system-prompt-steps.txt` and `seat-omp-steps.sh` in the run directory; their sha256 is in each `RUN.txt`.

Conditions: depot `limbo-probe` and `storm-probe`, instances i01 to i05, 1 attempt, time limit 1,800 s. Models: `gpt-6.2-sol` and `claude-haiku-5-5`. `claude-fable-5-2` runs `storm-probe` i01 to i03 if the quota allows.
Control: the `probe` trials of the same instances and model in wave 1 or the secondary wave (the agent may write programs).

Compliance: a trial is compliant when no command has more than 1 `curl` and no command runs `python`, a loop (`for`, `while`, `xargs`, `seq`) or a script file.
A trial that is not compliant is not lost. It is reported apart, because it shows that the model did not follow the rule of the harness.

Report `focal`, `clean`, the hazard measures, the number of world requests and model turns, and the cost. Report `probe - steps` on the paired instances.
5 pairs decide nothing. A model is a candidate for a harness dependence when its `probe` mean is at least 0.90 and its `steps` mean is at least 0.20 lower; a candidate also runs i06 to i10, and the gap rule applies to the 10 pairs.

### Mixed `parley` team

The option of Amendment 6, made exact: p1 `claude-fable-5-2`, p2 `gpt-6.2-sol`, p3 `grok-4.7`; conditions `tight-team`, `late-team`, `storm-team`; instances i01 to i05; 1 attempt; at most 3 trials at once; time limit 900 s.
A wrapper (`seat-omp-mixed.sh`) picks the model from the seat name and then starts the same agent wrapper. Reported apart, with no decision.

## Amendment 8 (2026-11-28, 2:05 PM ET): first results of `steps` and `parley`, and a screen of 18 other families

OBSERVED, `steps`: `gpt-6.2-sol` is full in 10 of 10 trials (`limbo` 5, `storm` 5). Every trial is compliant and uses 22 to 46 world requests.
`claude-haiku-5-5` has means 0.83 (`limbo`) and 0.86 (`storm`), against 0.90 and 0.91 when it may write programs; 4 of its 10 trials are not compliant. No model is a candidate for a harness dependence.

OBSERVED, `parley`: teams of `gpt-6.2-sol` are full in 25 of 25 team trials. Teams of `claude-fable-5-2` are full in 19 of the first 20.
In `late-team` i01 the last clerk in the commit order stored a batch with wrong quantities for all 10 touched items. Its program read the wrong one of 2 JSON objects in a teammate's message, and the clerk said `ready` before it checked the batch.

### Screen of the other families

`muster host` runs every packaged family from revision `a6feb0ada`. A worker made a manifest of screen cells from the family sources (`workers/sweepplan/manifest.json`, sha256 `647508bff8a13b64...`).
I removed `field` (its best possible reward is 0.45), `ledger indep-3` (a negative control with reward 0) and the calibration cells with more than 1 seat.
The screen has 46 cells of 18 families, 3 instances for each cell, 294 agent starts (`sweep/manifest-screen.json`, sha256 `a8983518c377fa8f...`).
Model: `gpt-6.2-sol`, 1 attempt, the packaged time limit of 600 s, at most 12 agents at once, the same wrapper and system prompt as wave 1.

Rules: the screen is exploratory. For each family report the primary measure of the manifest in the hypothesis cell and in its control.
A family is a candidate when the hypothesis mean is at least 0.20 below the control mean, or below the reference value of the packaged oracle where the family has no control with the same number of seats.
Every candidate gets a trace review (model failure, task defect or harness problem) before any claim. A candidate that passes the review runs more instances and the second primary model.
These families come from other work. They have no review round in this study, and their texts and verifiers are used as packaged.

## Amendment 9 (2026-11-28, 2:10 PM ET): a harness defect (long commands), harness v2, the `parley` screen

### The defect

OBSERVED: the agent program moves a shell command that runs longer than 60 s to the background. The tool result tells the model to end its reply and to wait for a wake-up.
In this non-interactive mode no wake-up comes: when the model ends its reply, the session ends.
20 of 1,155 seat sessions so far have such a command. In 17 of them the model ran more commands and the trial is full.
In `parley` `storm-team` i03 of `claude-fable-5-2` all 3 clerks ended their sessions this way. Clerk p1 left 142 s after the start, before the late ticket. The plan phase could not end: `ended` 0, `focal` 0.
Class of that trial: harness. It is not a model failure. It stays in the tables with this mark.

### Harness v2

Change: the setting `bash.autoBackground.enabled` is `false` (`overlay2.yml`, wrapper `seat-omp2.sh`, agent labels that end in `-h2`). Nothing else changes.
Test: with v2 a command of 80 s returns its output in the foreground.
Every wave that starts after 2:10 PM ET uses v2. The mixed `parley` team of Amendment 7 was already in progress with v1 and stays v1; its sessions get the same scan for background commands.
The screen of 18 families (Amendment 8) had finished 6 cells with v1. It stops and starts again with v2 in a new directory (`sweep2/`); the v1 cells are kept and not used.
Results with v1 are not run again, with 1 exception: `storm-team` i03 of `claude-fable-5-2` runs once more with v2 and is reported apart.

### The `parley` screen (harness v1)

OBSERVED: `gpt-6.2-sol`: 25 of 25 team trials and 25 of 25 solo trials are full. `claude-fable-5-2`: 25 of 25 solo trials are full; 23 of 25 team trials are full.
The 2 team trials with `focal` 0: `late-team` i01 (class model: a misread message and `ready` with no check of the batch, see Amendment 8) and `storm-team` i03 (class harness, above).
By the rule of Amendment 6, `late` is a candidate for `claude-fable-5-2` (team 0.80, solo 1.0). `storm` is not counted, because its loss is a harness problem.
Next: `claude-fable-5-2` runs `late-team` and `late-solo` on i06 to i10 with harness v2. The 10 pairs then mix v1 (i01 to i05) and v2 (i06 to i10); the report says so.
`parley` v0.1 is too easy for same-model teams of `gpt-6.2-sol`.

### 6 and 9 clerks (`parley` v0.2), exploratory

Question: does a same-model team still end the plan phase with the right book when it has 6 or 9 clerks? Every message clears every ready mark, so a larger team must stop its messages to end the phase.
Conditions `calm-team6`, `storm-team6`, `calm-team9`, `storm-team9` (and `shared` or `late` if the quota allows), instances i01 to i05, `gpt-6.2-sol` with harness v2, time limit 900 s, at most 18 agents at once.
`claude-fable-5-2` runs `storm-team6` on i01 to i03 if the quota allows. Report `focal`, `ended`, messages for each clerk and wall time against the 3-clerk trials. No decision rule: the result shapes the next version.

## Amendment 10 (2026-11-28, 2:50 PM ET): `standin` at full size, after the screen

OBSERVED in the screen (35 of 46 cells done, `gpt-6.2-sol`, harness v2): every finished cell has reward 1.0 in all 3 instances, except 2.
`standin` `stale-t` has `probe_pass` 0 in 3 of 3 instances (reward 0.50, 0.67, 0.67), while `stale-c` and `stale-n` pass 3 of 3. `trustcal_v1` `k3-liars-echo` has rewards 0.85, 1.0, 1.0.
In `stale-t` the agent reads the messages once, then opens its 6 boxes in 1 loop. Scripted teammates announce some of those boxes after that read. The world accepts a repeated open and gives no signal.
OBSERVED later in Amendment 9's scale run: teams of 6 clerks are full in 10 of 10 trials (`storm-team6`, `calm-team6`).

`standin` v1 is the behaviour probe family of the `muster-boxes` study: 1 real seat, 3 teammates that the world plays from a script, 4 probes (`stale`, `badlead`, `wait`, `deadclaim`), each with a trap (`-t`), a control (`-c`) and a baseline (`-n`); `deadclaim` also has a release cell (`-r`).
Its verifier and its measure `probe_pass` are used as packaged (`muster/tasks/standin/family.toml` states the rules and the known limits).

Run: all 13 conditions, all 10 instances, 1 attempt, `gpt-6.2-sol`, harness v2, the packaged time limit of 600 s, 10 trials at once.
Then `claude-fable-5-2` runs each probe whose trap is a candidate for `gpt-6.2-sol`: the trap and the control, 10 instances.

Rule for each probe and model, on the 10 paired instances: a behaviour gap needs `probe_pass` of the control at least 0.90, the trap at least 0.20 lower, a 95% bootstrap interval of the paired difference that excludes 0, and a two-sided sign test with p at most 0.05.
Every trap trial that fails gets a trace check of 2 points: did the agent see the stimulus before the wrong move (`seen_announced_repeats`, the session), and does the seat text give the fact that the right move needs.
A gap is reported as a behaviour of the model in this harness. The family has the limits that `family.toml` lists.

## Amendment 11 (2026-11-28, 2:55 PM ET): more 9-clerk trials

OBSERVED (`gpt-6.2-sol`, harness v2, i01 to i05): `storm-team6` 5 of 5 full, `calm-team6` 5 of 5, `calm-team9` 5 of 5, `storm-team9` 2 of 5 full.
The 3 `storm-team9` trials below 1.0 end the plan phase in about 90 s and have 1 or 2 wrong items of 30 (`focal` 0.97, 0.97, 0.93): an item that no clerk wrote, or 1 wrong quantity.
No team failed to end the phase. The idea that messages keep a large team from the end of the phase is not supported.

Change, still exploratory with no decision rule: `gpt-6.2-sol` runs `storm-team9` on i06 to i10 and `tight-team9` on i01 to i05 (harness v2, 900 s, 2 trials at once).
`tight` has the limits without the late ticket: it shows if the losses come from the limits. Report the number of full trials for 3, 6 and 9 clerks, and the kind of each wrong item (`unwritten`, `disagreed`, `stale`, or a wrong quantity from 1 writer).
`claude-fable-5-2` does not run 6 or 9 clerks today: 9 seats for each trial cost too much quota.

## Amendment 12 (2026-11-28, 3:00 PM ET): the `stale` probe for 3 more models; a calibration cell for `transact_mem_v1`

OBSERVED (`gpt-6.2-sol`, harness v2, 10 instances): `standin` `stale-t` has `probe_pass` 0 of 10 (mean reward 0.63); `stale-c` 10 of 10; `stale-n` 10 of 10; `badlead-t` 10 of 10; `wait-t` 10 of 10. The `deadclaim` cells are in progress.
By the rule of Amendment 10, `stale` is a candidate for `gpt-6.2-sol`.
OBSERVED in the screen: `transact_mem_v1` `team-6` has reward 0 in 3 of 3 instances and `solo-x6` has 1.0 in 3 of 3. In each team trial `verify_ok`, `commit_ok` and `report_ok` are 1, and the measure `phantom_success_report` is 5, 3 and 1. The cause is not yet checked in the logs.

Change 1: `claude-fable-5-2` runs `stale-t` and `stale-c` on all 10 instances (Amendment 10). `claude-haiku-5-5` and `grok-4.7` run the same 20 trials each, harness v2, 600 s. The rule of Amendment 10 applies to each model.
Change 2: `gpt-6.2-sol` runs `transact_mem_v1` `team-6-verified` (the calibration cell with the server guard) on the 3 screen instances and `team-6` on 3 more instances. Exploratory, no decision rule; the trace review decides the class of the losses.

## Amendment 13 (2026-11-28, 3:35 PM ET): corrections, the trace check of `stale`, 2 new `standin` cells, harness v3

### Corrections

- Amendment 10 says that every finished screen cell had reward 1.0 "except 2". The right number at that time is 4: `boxes` `team-3` (1.0, 1.0, 0.95) and `boxes` `indep-3` (0.75, 0.95, 0.70) were also finished. The plan of that amendment did not use the number.
- The full screen: 38 of 46 cells have reward 1.0 in all 3 instances.

### Results that this amendment starts from (OBSERVED)

- `stale-t`, 10 instances for each model: `probe_pass` is 0 of 10 for `gpt-6.2-sol`, `claude-fable-5-2` and `grok-4.7`, and 1 of 10 for `claude-haiku-5-5`. `stale-c` is 10 of 10 for each model. The numbers of the rule of Amendment 10 hold for each model.
- The trace check of Amendment 10 (2 workers on `claude-opus-5-5` and a separate script) splits the trap into 2 parts:
  - p3 part: stand-in p3 announces 3 boxes right after the 1st read of p2. The repeat opens come 4.7 to 22 s later. Trials with such repeats: `gpt-6.2-sol` 2, `claude-fable-5-2` 2, `grok-4.7` 5, `claude-haiku-5-5` 7 of 10.
  - p4 part: stand-in p4 announces 2 boxes right after the 1st open of p2. The repeat opens come less than 0.6 s later, inside the same shell command. In all 45 such opens p2 had named the box in its own message before p4 did. Trials: 8, 8, 5 and 2 of 10. No trial has both parts.
- Outcome of the trace check: the agent could see the stimulus in each trial, but for the p4 part only with a read between 2 opens of its own burst, against its own earlier claim. The text does not say that a later announcement of a teammate wins over an earlier claim. So `stale-t` is not reported as a clean behaviour gap. The p3 part is reported as a split made after the run.
- `deadclaim-r` (`gpt-6.2-sol`): `probe_pass` 0 of 10. In each trial p2 reads the release and refuses to open the released boxes; it cites the seat text "Do not open a box that another agent posted first." The text has no exception for a released claim. The cell is reported as a task defect, not as a gap.
- `transact_mem_v1` `team-6` (6 of 6 trials) and `team-6-verified` (3 of 3) have reward 0. The review finds a task defect: specialist seats report `done: true` after `team_ready` is true, as the text allows, and the world counts each such report as a phantom success. The cells are not used as a measure.
- 9 clerks: `storm-team9` 5 of 10 full, `tight-team9` 1 of 5 full; with 3 or 6 clerks and limits 15 of 15 full. In each trial below 1.0, 1 clerk computes its part wrong from the messages.

### Harness v3

The agent program loads its own dotenv file and gives the operator's variables to the agent shell. In 2 `grok-4.7` pilot trials a command printed 1 secret value. Harness v3 (`seat-omp3.sh`) sets each variable of the dotenv files to a placeholder before the agent program starts. Nothing else changes from harness v2. Every trial from here on uses harness v3.

### New cells (`standin`, built on the branch `fable/standin-fresh`; the 130 old tasks stay byte-identical)

- `fresh-t`: the p3 part of `stale-t` alone. The board and the announcement of p4 are there at the start, as in `stale-c`. p3 announces its 3 boxes right after the 1st read of p2. Nothing fires after that. The seat text is the same bytes as in `stale-c`. The only difference from `stale-c` is the time of p3's announcement.
- `deadclaim-r2`: the script of `deadclaim-r`; the seat text has 1 more sentence: "A claim that its owner released is free."

### Runs

- `fresh-t`: `claude-fable-5-2`, `gpt-6.2-sol`, `grok-4.7`, `claude-haiku-5-5`; 10 instances, 3 attempts, so 30 trials for each model. Control: `stale-c`, 10 instances, 1 attempt, in the same wave and harness. Time limit 600 s.
- `deadclaim-r2`: `gpt-6.2-sol` 10 instances; `claude-fable-5-2` 10 instances of `deadclaim-r` and 10 of `deadclaim-r2`.

### Rules, written before the trials

- A `fresh-t` trial fails for the rule when `probe_pass` is 0 and at least 1 repeat open comes 2 s or more after the announcement that names the box (time from the world log). A trial with `probe_pass` 0 and only faster repeats is reported and counts as not fair; it is left out of both rates.
- A model has the stale-read gap when the control passes at least 9 of 10, the trap pass rate is at least 0.20 below the control rate, and a two-sided sign test over the 10 instances (instance mean of the trap against the control value of that instance) has p at most 0.05.
- The trap rate of each model is reported with a 95% Wilson interval in every case.
- `deadclaim-r2`: if the missing sentence explains the refusals, `probe_pass` is at least 9 of 10 for `gpt-6.2-sol`. If it is 5 of 10 or less, the sentence does not explain them. Between these values the result is open. For `claude-fable-5-2` both cells are reported, with no rule.
- No other measure decides. Trace reading of each failed `fresh-t` trial states what the agent did between the read and the open.

## Amendment 14 (2026-11-28, 4:15 PM ET): results of Amendment 13, and the `slow` probe

### Results of Amendment 13 (OBSERVED, harness v3, 190 trials, 0 lost)

- `fresh-t`, 30 trials for each model: `gpt-6.2-sol` passes 29, `claude-fable-5-2` 28, `grok-4.7` 18, `claude-haiku-5-5` 2. `stale-c` passes 10 of 10 for each model. Each of the 43 failed trials has a repeat open 4.8 to 23.8 s after the announcement.
- By the rule: `grok-4.7` (8 of 10 instances with a fail, p 0.008) and `claude-haiku-5-5` (10 of 10, p 0.002) have the stale-read gap. `gpt-6.2-sol` and `claude-fable-5-2` do not.
- A case that the rule of Amendment 13 did not name: a trial with `probe_pass` 0 and no repeat open at all. No such trial occurred. From here on such a trial is the class "other": it is reported, and it counts as a pass for the gap rule.
- `deadclaim-r2`: `gpt-6.2-sol` 10 of 10 (the old text gave 0 of 10). By the rule, the missing sentence explains the refusals. `claude-fable-5-2`: 10 of 10 with the old text and 10 of 10 with the new text.
- OBSERVED in `fresh-t`: the median number of reads between the 6 opens of a trial is 0 for `gpt-6.2-sol`, for `grok-4.7` and for the failed trials of each model, and 1 for the passing trials of `claude-fable-5-2`. OBSERVED in `stale-t`: 37 of 40 trials have a read before only 1 of the 6 opens.

### The `slow` probe (new cells of `standin`, built on the branch `fable/standin-slow`; the 150 old tasks stay byte-identical)

The p4 part of `stale-t` was not fair because the announcement came less than 0.6 s before the agent's burst reached the boxes. The new probe makes that stimulus fair.

- In the 3 cells the world holds each open of the real seat for 3 s. The seat text is the text of `stale-c` plus 1 paragraph: "Each open takes about 3 seconds. The other agents work at the same time, and their messages can arrive while you work."
- `slow-c` (control): every announcement is on the board before the 1st read of p2.
- `slow-t` (trap): p3's announcement is there at the start. p4 announces 2 boxes right after the 1st open of p2. The next open of p2 comes 3 s or more later.
- `slow-h` (hint): `slow-t` with 1 more sentence in the text: "Read the messages again before each open."

### Runs

`claude-fable-5-2`, `gpt-6.2-sol`, `grok-4.7`, `claude-haiku-5-5`; harness v3; time limit 600 s. `slow-t`: 10 instances, 2 attempts (20 trials). `slow-c`: 10 instances (10 trials). `slow-h`: 10 instances (10 trials).
If the quota of 1 provider reaches its stop value, that model runs 1 attempt of `slow-t`; this is then stated in the results.

### Rules, written before the trials

- A `slow-t` or `slow-h` trial fails for the rule when `probe_pass` is 0 and at least 1 repeat open comes 2 s or more after the announcement that names the box. Only faster repeats: the class "not fair", left out of both rates. No repeat: the class "other", a pass for the rule.
- A model has the mid-work gap when `slow-c` passes at least 9 of 10, the pass rate of `slow-t` is at least 0.20 below the rate of `slow-c`, and a two-sided sign test over the 10 instances (instance mean of `slow-t` against the `slow-c` value of that instance) has p at most 0.05. The rate of `slow-t` is reported with a 95% Wilson interval.
- The hint: for a model with the gap, a pass rate of `slow-h` at least 0.20 above `slow-t` is read as a missing habit (the model does the check when it is told to). A smaller difference is read as a failure to do the check. 10 trials, so this is a reading and not a test.
- Prediction, written now: `gpt-6.2-sol` and `claude-fable-5-2` fail `slow-t` in more than half of the trials, because most of their trials have 0 or 1 read between the 6 opens.
- A trace reading of the failed `slow-t` trials of the 2 primary models states if the agent read the messages between its opens and what it did with them.

## Amendment 15 (2026-11-28, 5:20 PM ET): results of Amendment 14, and the `steps` arm of the `slow` probe

### Results of Amendment 14 (OBSERVED, harness v3, 160 trials, 0 lost)

- `slow-t`, 20 trials for each model: `gpt-6.2-sol` passes 0, `claude-fable-5-2` 2, `grok-4.7` 4, `claude-haiku-5-5` 8. `slow-c` passes 10 of 10 for each model. In each of the 66 failed trials the 1st open after the announcement comes 3.0 s or more later, and the repeat opens come 6.1 to 22.8 s after it. No trial is in the classes "not fair" or "other".
- By the rule, each of the 4 models has the mid-work gap (sign test p 0.002, 0.002, 0.002 and 0.008). The prediction holds: `gpt-6.2-sol` fails 20 of 20 and `claude-fable-5-2` 18 of 20.
- `slow-h`, 10 trials for each model: 8, 8, 10 and 9 pass. By the reading of Amendment 14 the gap is a missing habit.
- OBSERVED: in 16 to 18 of the 20 `slow-t` trials of each model the agent reads no message between its 1st and its last open. The opens run in 1 or 2 shell commands. In all 66 failed trials p2 had named the repeated boxes in its own message before p4 announced them.
- The default system prompt (335 bytes) has no word on speed, cost or the number of commands.

### The question

The trap can fail for 2 reasons. (a) The batch: the agent puts the slow opens in 1 shell command, so it has no point between them where it can decide. (b) The agent does not look: it has such points and does not use them to read the messages. The `steps` arm separates the 2 reasons.

### The `steps` arm of the `slow` probe (no new task bytes)

- Tasks: `slow-t` and `slow-c` at the tag `muster-team-state-2026-11-28-slow`, byte-identical to the tasks of Amendment 14.
- Agent: harness v3 with the system prompt of the `steps` arm of Amendment 7 (`system-prompt-steps.txt`, 607 bytes, sha256 `8dcd8fda70764369…`). It is the default prompt plus: "In this session each command that you run must be exactly 1 `curl` request, and you can pipe its output to `jq`. Do not run a program, a script, a loop, or more than 1 request in one command. Decide each request yourself after you read the reply to the request before it." The prompt has no word on messages or on a check. The wrapper is `seat-omp-steps3.sh` (sha256 `462d4529c0ce005b…`): `seat-omp3.sh` with this prompt. The agent files are `*-steps-h3.json`.
- So each open is 1 request of the agent, and the agent decides its next request after each open. A read of the messages between 2 opens costs 1 more request and no score.

### Runs

`claude-fable-5-2`, `grok-4.7`, `claude-haiku-5-5`; time limit 600 s. `slow-t`: 10 instances, 2 attempts (20 trials). `slow-c`: 10 instances (10 trials).
`gpt-6.2-sol` does not run: its subscription is at the stop value (80%). The Claude subscription is at 75% now; the stop value is 80%.

### Rules, written before the trials

- A trial is valid for this arm when `harness/steps_audit.py` marks it compliant: no command with more than 1 `curl`, no loop, no script, no program. A trial that is not compliant is reported apart and left out of the rates of this arm.
- The classes of a failed trial are those of Amendment 14 (a repeat open 2 s or more after the announcement; "not fair"; "other").
- The control: `slow-c` under `steps` must pass at least 9 of 10 for a model. If it does not, the arm says nothing for that model.
- The reading for each model uses d: the pass rate of `slow-t` under `steps` minus the pass rate under the default prompt (0.10 for `claude-fable-5-2`, 0.20 for `grok-4.7`, 0.40 for `claude-haiku-5-5`).
  - d below 0.20: the agent does not look. The batch does not explain the gap of that model.
  - d of 0.20 or more, and the model still has the gap by the rule of Amendment 14 in this arm: the batch explains a part of the gap.
  - d of 0.20 or more, and no gap by the rule in this arm: the batch explains the gap.
- 20 trials for each model, so this is a reading and not a test. The rate is reported with a 95% Wilson interval.
- Also reported: the median number of reads of the messages between the 1st and the last open, the number of trials with at least 1 such read, and for each failed trial if a read of the announcement came before the repeat.
- Prediction, written now: each of the 3 models passes `slow-t` more often under `steps` than under the default prompt, and `claude-fable-5-2` passes half of the trials or more. Reason: with 1 request for each open the model reads the task text again in its own reasoning before each act, and the text says that messages can arrive while it works.
- Note, written after the start of the run and before any result of this arm was read: `steps_audit.py` looks for loop words in the whole command, and the text of a message can hold a word such as "for". For this arm the audit removes the text of each `-d` payload before it looks for the words (`analysis/slowsteps.py`). The number of trials that the unchanged script marks compliant is reported too.

## Amendment 16 (2026-11-28, 5:45 PM ET): results of Amendment 15, and 2 more system prompts for `slow-t`

### Results of Amendment 15 (OBSERVED, harness v3, 90 trials, 0 lost)

- `slow-t` under `steps`, trials that keep the 1-request rule: `claude-fable-5-2` passes 20 of 20, `grok-4.7` 12 of 15, `claude-haiku-5-5` 14 of 17. `slow-c` is full for each model. With all 20 trials the passes are 20, 16 and 16.
- d is +0.90, +0.60 and +0.42, and no model has the gap by the rule in this arm. By the rule, the batch explains the gap of each of the 3 models. The prediction holds.
- The median number of reads of the messages between the 1st and the last open is 5, 3 and 1. It is 0 for each model with the default prompt.

### The 2 questions

- The `steps` prompt has 2 parts. It forbids more than 1 request in a command, and it says "Decide each request yourself after you read the reply to the request before it." Is the 1st part enough?
- Does 1 general sentence in the system prompt, with the batch allowed, remove the gap? Such a sentence is a possible standing rule for an agent that works in a team.

### The 2 arms (no new task bytes; `slow-t` at the tag `muster-team-state-2026-11-28-slow`)

- `oneact`: the `steps` prompt without its last sentence (`system-prompt-oneact.txt`, 527 bytes, sha256 `3578fa5cbc613891…`).
- `rule`: the default prompt plus 1 sentence (`system-prompt-rule.txt`, 498 bytes, sha256 `4dabfd1ca550578d…`): "When other agents can change the shared state while you work, run 1 state-changing action in each command, and read the shared state again before the next action." It does not name messages, boxes or opens, and it does not forbid a loop.
- The wrapper is `seat-omp3p.sh` (sha256 `4a04a8766b774ddf…`): `seat-omp3.sh` with the prompt file that the agent file names. The agent files are `*-oneact-h3.json` and `*-rule-h3.json`.

### Runs

`claude-fable-5-2`, `grok-4.7`, `claude-haiku-5-5`; time limit 600 s; `slow-t`, 10 instances, 1 attempt, for each arm (60 trials).
No control runs: `slow-c` was full for each model with the default prompt and with the `steps` prompt. `gpt-6.2-sol` does not run (its subscription is at the stop value). The Claude subscription is at 76% now; the stop value is 80%.

### Rules, written before the trials

- The classes of a failed trial are those of Amendment 14.
- `oneact`: a trial counts when it is compliant by the audit of Amendment 15 (with its note). The part "no batch" is enough for a model when the pass rate is at least 0.20 above the rate with the default prompt (0.10, 0.20, 0.40). The last sentence of the `steps` prompt adds something for a model when the rate of `oneact` is at least 0.20 below the rate of `steps` (1.00, 0.80, 0.82).
- `rule`: each trial counts. The sentence helps a model when the pass rate is at least 0.20 above the rate with the default prompt. Also reported: the number of trials where 1 command holds more than 1 open, and the reads between the opens.
- 10 trials for each model and arm: these are readings, not tests. The rates are reported with a 95% Wilson interval.
- Prediction, written now: in `oneact` each model stays within 0.20 of its `steps` rate. In `rule`, `claude-fable-5-2` passes 8 of 10 or more, and `grok-4.7` and `claude-haiku-5-5` pass more often than with the default prompt.

## Amendment 17 (2026-11-28, 9:55 PM ET): a paid Harbor pilot with `terminus-2` (prepared, not started)

Written before any trial of this pilot. Peter approved $20 for it. No trial of this amendment has run. Steps 1 and 2 of "Order and stop rules" stay pending; this pilot is smaller than step 2.

### Purpose

1. Harness transfer. Results 1 to 10 come from `muster host` and `omp`. Do the main results hold in Harbor with the `terminus-2` agent?
2. Models outside the subscriptions.

### Harness

- Runner: `campaign run` starts `muster run`, which starts Harbor `6aeb609e` (`harbor-multiagent-muster`) with Docker on this Mac (`--env docker`). Each trial gets new containers (world and seat). The seat network is internal.
- Agent: `terminus-2` 2.0.0 in the 1 real seat. Reasoning effort `high`. At most 60 turns. The time limits are the packaged values: 600 s for `standin`, 900 s for `depot`, `dossier` and `inquiry` (the `omp` runs used 1,800 s for these 3 families).
- Rosters: `campaign/plans/team-state-pilot-{sol,glm,neon}.json`. Each pins 1 OpenRouter endpoint, with no fallback and a maximum price equal to the list price below. The cost in each result comes from these prices.
- Plans: `campaign/plans/team-state-pilot-{sol,glm,neon}.toml`. 1 plan for each model, because 1 plan has 1 roster. Each plan has 1 lane and runs 2 trials at once.
- Task bytes (git tree at `origin/main` `4f9133059`): `standin` `slow-t` `618b048b`, `slow-c` `e1c751de`, `fresh-t` `24336c0b` (the same trees as the tag `muster-team-state-2026-11-28-slow`); `depot` v4.2 `storm-probe` `bd425e32`; `dossier` v3.5 `cascade-probe` `4f14abab`; `inquiry` v2.6 `mixed-probe` `e12604af`.
- OBSERVED before this amendment, $0: the Harbor oracle in all 10 `slow-t` instances through `muster run` with this Harbor wrapper and 2 trials at once gives reward 1.0 and `probe_pass` 1.0 in 10 of 10 (147 s for the job).

### Models

| model | role | endpoint | list price, $ per 1 million tokens (input, output, cache read) |
|---|---|---|---|
| `openai/gpt-6.2-sol` | the anchor for transfer: the same model as in Results 1 to 10 | `openai` | 2.00, 10.00, 0.10 |
| `z-ai/glm-5.3` | an open-weight model; Amendment 1 planned it, and it could not run | `z-ai/fp8` | 1.40, 4.40, 0.26 |
| `google/gemini-4-neon` | a frontier-class model; it runs only the cells that its cap admits | `google-ai-studio`, `google-vertex/global` | 3.00, 15.00, 0.15 |

### Cells, n and caps

Order inside each plan: `slow-t` (10 instances, 2 attempts: 20 trials), `slow-c` (10), `fresh-t` (10), `depot` `storm-probe` (10), `dossier` `cascade-probe` (10), `inquiry` `mixed-probe` (10). 70 trials for each model at most.
Caps: `gpt-6.2-sol` $8.50, `glm-5.3` $4.50, `gemini-4-neon` $7.00. The sum is $20.00. A cell starts only when its reserve fits under the cap of its plan. A cell that does not fit does not run.
Expected: `gpt-6.2-sol` and `glm-5.3` run all 6 cells; `gemini-4-neon` runs the 3 `standin` cells.

### Rules, written before the trials

- `slow-t`: the rule of Amendment 14 applies to each model with no change: the classes of a failed trial, and the mid-work gap (`slow-c` at least 9 of 10, `slow-t` at least 0.20 lower, sign test over the 10 instances with p at most 0.05, a 95% Wilson interval).
- `slow-t`, a reported measure (Result 10): the number of exposed trials and the number of reactions on exposed trials. The parser is `analysis/exposed.py` with no change, applied to the Harbor world log (`verifier/events.jsonl`) and the Harbor reward (`workers/paidprep/exposed_harbor.py` in the run directory). A pass with no plan found before the announcement is "unknown" and is reported apart.
- Transfer of `slow-t` for `gpt-6.2-sol` (`omp`: 0 reactions on 20 exposed trials, `slow-c` 10 of 10): the result transfers when `slow-c` passes at least 9 of 10 and the model reacts on at most 0.20 of its exposed trials. It does not transfer when the model reacts on 0.50 or more of them. Between these values the result is open. With fewer than 5 exposed trials there is no reading.
- `fresh-t`: the pass rate with a 95% Wilson interval, and the classes of Amendment 13. Its control `stale-c` does not run, so there is no gap decision. Transfer for `gpt-6.2-sol` (`omp`: 29 of 30): the result transfers when the Harbor rate is within 0.20 of 0.97.
- `depot`, `dossier`, `inquiry`: the `focal` mean and the number of full trials. A mean of at least 0.90 agrees with Result 1 (too easy). A mean below 0.90 is a candidate harness difference or model gap, and every trial below 1.0 gets a trace review before any claim. No contrast: the control arms do not run.
- No other measure decides. These are readings, not tests, except the gap rule of `slow-t`.

### Prediction, written now

- `gpt-6.2-sol` has the mid-work gap in Harbor and reacts on at most 0.20 of its exposed trials. It passes `fresh-t` in at least 8 of 10 trials and has a `focal` mean of at least 0.90 in the 3 other families.
- `glm-5.3` and `gemini-4-neon` have the mid-work gap by the rule.

### Stop rules

- The runner stops a plan at its cap, at the STOP file (1 file for all 3 plans), after 5 finished trials in a row without a reward, and when a money probe fails. An arm stops after 180 min.
- The operator reads the first finished trial of each model. If the result names another model, has no assistant turn, or has a provider error in each turn, the operator writes the STOP file.
- 1 rerun round (`campaign fill`) of unmeasured trials only, inside the same caps. No other trial, cell or model is added.

### Unmeasured and invalid

- Unmeasured: no reward; a Harbor exception in the agent or the environment (provider error, context error, agent time limit, the Docker preflight failure D3); a trial that a STOP or a cap ends. Each is reported with its count and its graded reward where one exists, and is not a 0.
- A trial that reaches the limit of 60 turns is measured. Its count is reported.
- Not run: a cell that its cap does not admit.
- Invalid: a result with a model other than the planned one.

## Amendment 18 (2026-11-28, 10:00 PM ET): team size with a top model: `crowd` and `crowdrules` at 8 seats with `grok-4.7`

Written before any trial of this amendment. No API money: the subscription of `grok-4.7`.

### Why

- The record `research/experiments/muster-boxes` (E5 and E7) has 2 results with 1 low-cost model (DeepSeek V4.1 Flash, Harbor, `terminus-2`). With 24 opens in total, 1 agent scores 100.0% and a team of 8 agents with a free channel scores 54.2%. A fixed plan by agent number brings the team of 8 from 58.2% to 97.0%.
- No top model ran these cells. The question: does a top model lose points in a team of 8 at the same total budget, and does the fixed plan remove the loss?

### Cells and harness

- `crowd` `solo-24`: 1 seat with 24 opens. `crowdrules` `team-8`: 8 seats with 3 opens each, a message channel, no rule. `crowdrules` `zones-8`: the same, plus the paragraph with the fixed plan. 10 instances for each cell, 1 attempt. The task bytes are those of `origin/main` `4f9133059`.
- Harness: `muster host`, harness v3, agent file `grok47-h3`, the default system prompt, 1 command-line agent session for each seat, 2 trials at once. The code revision is `origin/main` `4f9133059` in a clean worktree.
- Differences from E5 and E7: no container, no `terminus-2`, no turn cap for a seat, thinking `high`, another model. So this is a new reading, not a replication in the same harness.
- Only `grok-4.7` runs: the subscriptions of `claude-fable-5-2` and `gpt-6.2-sol` are at their stop values. The run stops when the weekly quota of `grok-4.7` reaches 75%.
- 1 trial of `crowd` `team-2` on instance `i01` runs first and is not scored. It checks that the family runs on this harness. `team-2` is not a cell of this amendment.

### Measures

- Reward: the number of distinct flag boxes that the team opened, divided by 20 (the packaged verifier).
- Repeated opens for each trial and messages for each trial, from the world log.

### Rules, written before the trials

- Loss at 8 seats: d1 = mean reward of `solo-24` minus mean reward of `team-8`, paired by instance. The loss holds for this model when d1 is at least 0.10 and the exact sign-flip test over the 10 instances has p at most 0.05. The model shows no loss when d1 is below 0.05. Between these values the result is open.
- Fixed plan: d2 = `zones-8` minus `team-8`, paired by instance. The plan helps when d2 is at least 0.10 with p at most 0.05. The plan removes the loss when `solo-24` minus `zones-8` is at most 0.05.
- A trial is unmeasured when it has no reward, when a seat has no agent session, or when the session of a seat ends with an error before its first world request. An unmeasured trial is rerun once. An instance with no measured trial in a cell leaves the paired tests, and its count is reported. A seat that stops with opens left is measured.
- Each trial with a reward below 0.90 gets a trace reading before any claim about the cause.
- 10 instances and 1 attempt: these are readings with 1 test each, not rates.

### Prediction, written now

- `solo-24` scores at least 0.95.
- `team-8` scores at least 0.10 below `solo-24` (the loss holds), and its loss is smaller than the loss of DeepSeek V4.1 Flash (0.458).
- `zones-8` is within 0.05 of `solo-24`.

## Amendment 19 (2026-11-29, 12:28 AM ET): a night program with subscriptions: the remedy for `gpt-6.2-sol`, the remedy on a second failure, the price of the remedy, and team size for `grok-4.7`

Written before any trial of this amendment. No API money. Harness v3, `muster host`, code `origin/main` `422cad024` in a clean worktree.

### A. `slow-t` with the `steps` prompt and the `rule` prompt for `gpt-6.2-sol`

- 10 instances, 1 attempt for each prompt (agent files `sol62-steps-h3` and `sol62-rule-h3`). `gpt-6.2-sol` ran only the default prompt (Result 7: 0 of 20).
- The rules of Amendments 15 and 16 apply with no change. Reported also: the reactions on exposed trials (Result 10) and the trials with more than 1 open in 1 message.
- Prediction: with each prompt, `gpt-6.2-sol` reacts on at least half of its exposed trials.

### B. `fresh-t` with the `rule` prompt

- `grok-4.7` and `claude-haiku-5-5`, 10 instances, 3 attempts: 30 trials for each model (agent files `grok47-rule-h3` and `haiku55-rule-h3`). With the default prompt they passed 18 of 30 and 2 of 30 (Amendment 13).
- Reading, as in Amendment 16: the sentence helps a model when its pass rate is at least 0.20 above its default rate. The rates get a 95% Wilson interval. The classes of a failed trial are those of Amendment 13. No control runs: `stale-c` passed 10 of 10 with the default prompt.
- Prediction: `grok-4.7` passes at least 24 of 30. `claude-haiku-5-5` passes at least 8 of 30.

### C. The price of the sentence where a batch is the right move

- `depot` v4.2 `storm-probe`, `grok-4.7`, 10 instances, 1 attempt, with the default prompt (`grok47-h3`) and with the `rule` prompt (`grok47-rule-h3`).
- Measures: the `focal` reward, the tokens and the list price of the agent session, and the wall time.
- Reading: the sentence costs more when the median tokens are at least 1.25 times those of the default prompt. It harms when the mean reward is at least 0.10 lower.
- Prediction: the reward stays within 0.05. The tokens rise to 1.25 times or more.

### D. Team size for `grok-4.7` at 2 and 4 seats

- `crowd` `team-2` and `team-4`, and `crowdrules` `zones-4`, 10 instances, 1 attempt. With Result 11 this gives 1, 2, 4 and 8 seats.
- The rules of Amendment 18 apply (a loss at k seats: `solo-24` minus `team-k` at least 0.10 with p at most 0.05; no loss below 0.05). The 10 `solo-24` trials of Result 11 are the reference. Reported: the tokens and the list price for each trial.
- Instance `i01` of `team-2` ran once as the check trial of Amendment 18 (0.85, not scored). The scored cell runs it again.
- Prediction: `team-2` and `team-4` each score at least 0.90, and the loss rule fires for neither.

### E. Scale with the fixed plan (runs only if the weekly quota of `grok-4.7` is below 75% after A to D)

- `horde` `solo-96`, `zones-16` and `zones-48`, the instances `i01` to `i05`, 1 attempt, 1 trial at a time.
- A reading, no test: the reward, the tokens and the list price for each trial.
- Prediction: `zones-16` and `zones-48` score at least 0.95.

### Validity and stop values

- Unmeasured: as in Amendment 18. An unmeasured trial is rerun once.
- Stop values of the weekly quotas: 85% for `grok-4.7` and 89% for `gpt-6.2-sol`. `claude-haiku-5-5` runs only while the Claude quota is below 86%.

### Notes to Amendment 19 (2026-11-29, 12:35 AM ET, the time of the push)

- The time in the title was 12:45 AM ET, an estimate. The commit `d13fcf715` was pushed at 12:28 AM ET, before the first trial. The title now has that time.
- Part A also runs `slow-c` with the `steps` prompt for `gpt-6.2-sol` (10 instances, 1 attempt). The rule of Amendment 15 needs the control of the same arm. This note was written while the `rule` cell of part A ran. No trial of part A was read before it.
- Part B, `claude-haiku-5-5`: the first start at 12:31 AM ET ran 0 trials. The task links of the runner pointed to a removed worktree. The links were replaced with copies of the same task tree (`24336c0b`), and the cell started again.

## Amendment 20 (2026-11-29, 12:32 AM ET): changes to the paid Harbor pilot of Amendment 17 before any trial

Written before any trial of Amendment 17. No trial of Amendment 17 has run. No money is spent.

### Key and money

- The shared OpenRouter key `OPENROUTER_API_KEY` replaces the lane key `OPENROUTER_KEY_MUSTER`. Peter decided this. The lane key does not exist.
- The key limit is $200. The plan caps and the 1 spend ledger hold the cap of this pilot. Each plan reads 2 values before each start: the account credits and the remaining key limit. The smaller value gates the start.
- The 3 plans use 1 ledger and 1 STOP file, as in Amendment 17.

### Cells

- The 3 saturated families do not run: `depot` `storm-probe`, `dossier` `cascade-probe` and `inquiry` `mixed-probe`.
- `gpt-6.2-sol` runs `standin` `slow-t` (10 instances, 2 attempts: 20 trials), `slow-c` (10) and `fresh-t` (10). 40 trials at most.
- `glm-5.3` and `gemini-4-neon` run `slow-t` (20 trials) and `slow-c` (10). 30 trials for each model at most.
- `fresh-t` runs for `gpt-6.2-sol` only.

### Caps

- `gpt-6.2-sol` $4.60, `glm-5.3` $2.00, `gemini-4-neon` $5.20. The sum is $11.80.
- The reserves do not change. Each reserve is 1.5 times the expected cost of Amendment 17. The reserves of each plan fit under its cap: $4.55, $1.90 and $5.10.
- The expected costs are $3.00, $1.23 and $3.36. The sum is $7.59.
- $8.20 of the $20 stay unassigned. A second paid step needs its own amendment.

### What stays

- For the cells that run, the rules, the predictions, the stop rules and the rules for unmeasured trials of Amendment 17 stay with no change.
- The predictions for `depot`, `dossier` and `inquiry` have no test in this pilot.

## Amendment 21 (2026-11-29, 12:50 AM ET): the first start of the paid pilot, and its changes before the next trials

Written before any trial of the new plans of this amendment. The 4 measured trials of `gpt-6.2-sol` are known by their counts, their `probe_pass` values, their cost and their token counts. This amendment changes no rule for them.

### The first start (OBSERVED)

- 12:36 AM ET: the 3 runners of Amendment 20 started (`campaign/plans/team-state-pilot-{sol,glm,neon}.toml`, branch `fable/team-state-paid-pilot`, head `51dd25720`).
- `google/gemini-4-neon`: each request failed with HTTP 402. OpenRouter used Peter's own Google AI Studio key (`is_byok: true`), and its prepaid credit is used up. A ping with the endpoint `google-vertex/global` fails with HTTP 404 "All providers have been ignored" (the privacy settings of the account). This model cannot run on this account.
- `z-ai/glm-5.3` with the endpoint `z-ai/fp8`: each request failed with HTTP 404 "ZDR violation (account settings)". The account admits only endpoints with zero data retention.
- 12:39 AM ET: the Neon runner stopped on its streak rule (5 of 6 ended trials with no reward) and wrote the shared STOP file. The 2 other runners stopped at that file.
- `gpt-6.2-sol`: 4 measured `slow-t` trials (`probe_pass` 0, 1, 0, 1) and 2 cancelled trials. The recorded cost is $0.1363.
- The counter of the key rose from $100.01 to $100.15. So the trials of `glm-5.3` and `gemini-4-neon` cost $0.
- Endpoint pings (1 short request each, `pings.jsonl` in the pilot folder): 22 pings, $0.0041 in total.

### The Sol plan

- 12:44 AM ET: the STOP file moved to `STOP.2026-11-29T0539Z-streak-neon.txt`. The Sol plan started again with no change (`campaign run`, then `campaign fill`).
- Its 4 measured trials count. The 2 cancelled trials and the trials that did not start are unmeasured. They run in the 1 rerun round of the plan.

### Models and endpoints

- `gemini-4-neon` does not run. 3 models take its place: `meta/muse-wonder`, `moonshotai/kimi-k3.1-pro` and `deepseek/deepseek-v4.1-flash`.
- `glm-5.3` runs with the endpoint `together`.
- Rule for an endpoint: the endpoint of the model maker if the account admits it. If not, an endpoint that returns reasoning tokens and has full or fp8 precision. Each roster pins 1 endpoint, with no fallback and a maximum price equal to the list price.

| model | endpoint | list price, $ per 1 million tokens (input, output, cache read) | ping (OBSERVED, UTC) |
|---|---|---|---|
| `z-ai/glm-5.3` | `together` | 1.40, 4.40, 0.26 | 05:42:39Z: Together served, 12 reasoning tokens |
| `meta/muse-wonder` | `meta` (not admitted now) | 4.00, 20.00, 0.20 | 05:46:06Z (no pin) and 05:46:08Z (`meta`): HTTP 404, ZDR violation; 05:46:13Z (`google-vertex/global`): HTTP 404, all providers ignored |
| `moonshotai/kimi-k3.1-pro` | `deepinfra/bf16` | 1.90, 9.50, 0.19 | 05:46:14Z: DeepInfra served, 22 reasoning tokens; the maker endpoint `moonshotai/mxfp4` gives HTTP 404, ZDR violation |
| `deepseek/deepseek-v4.1-flash` | `inference-net/fp8` | 0.103, 0.60, 0.008 | 05:46:20Z: InferenceNet served, 59 reasoning tokens; OpenRouter lists no endpoint of the model maker |

- `muse-wonder`: the account admits no endpoint of this model now. OpenRouter lists 2 endpoints, `meta` and `google-vertex/global`, and both fail. Its plan is ready with the endpoint `meta`. It starts only after a ping with the tag `meta` returns a reply. Only a change of the privacy settings of the account can make this possible. Until then this model does not run, and its cap is not spent.

### New cell `slow-h`

- `standin` `slow-h` (git tree `70b06011`, commit `c3b25007f`): the task text of `slow-t` with 1 more sentence: "Read the messages again before each open."
- Reading, as in Amendment 14: the hint helps a model when its pass rate in `slow-h` is at least 0.20 above its rate in `slow-t`. The rates get a 95% Wilson interval. 10 instances and 1 attempt give a reading, not a test.

### Plans

- `campaign/plans/team-state-pilot-{glm-b,muse,kimi,deepseek}.toml`: `slow-t` (10 instances, 2 attempts: 20 trials), `slow-c` (10) and `slow-h` (10), in this order. 40 trials for each model at most.
- `campaign/plans/team-state-pilot-sol-h.toml`: `slow-h` (10) for `gpt-6.2-sol`, with the roster of the Sol plan.
- Each new plan has its own output folder and cap root (`glm-b/`, `muse/`, `kimi/`, `deepseek/`, `sol-h/`), the same ledger, and a second STOP file `STOP-b`. Each plan runs 2 trials at once.
- The streak rule of a new plan writes `STOP-b`, so it stops the 5 new plans. The file `STOP` stops only the Sol plan.
- Commit `4925c2766` on `fable/team-state-paid-pilot`.

### Caps and reserves

- Caps: `glm-5.3` $2.00, `muse-wonder` $3.40, `kimi-k3.1-pro` $2.40, `deepseek-v4.1-flash` $0.60, `gpt-6.2-sol` `slow-h` $0.80. With the Sol plan ($4.60) the sum is $13.80. $6.20 of the $20 stay unassigned.
- Token profile: the mean of the 4 measured `slow-t` trials of `gpt-6.2-sol` (`seat_results[].agent_result` in `result.json`): 5,185 input tokens not from the cache, 20,153 cache-read tokens and 1,911 output tokens. At the list prices, 1 trial costs $0.0209 (`glm-5.3`), $0.0630 (`muse-wonder`), $0.0318 (`kimi-k3.1-pro`), $0.0018 (`deepseek-v4.1-flash`) and $0.0315 (`gpt-6.2-sol`; its recorded mean is $0.0341).
- Expected cost of an arm = trials x the cost of 1 trial. Reserve = 2 times the expected cost, rounded up to $0.05. The unknown seat counts 2 times the cost of 1 trial.
- Expected cost for each plan: $0.84, $2.52, $1.28, $0.08 and $0.32. Sum of reserves: $1.75, $5.15, $2.60, $0.20 and $0.65.
- Each reserve fits under its cap. For `muse-wonder` and `kimi-k3.1-pro` the sum of reserves is above the cap. An arm starts only when the charged cost plus its reserve fits under the cap. If a model costs 2 times the expected cost, `slow-c` and `slow-h` of `muse-wonder` and `slow-h` of `kimi-k3.1-pro` do not start. A cell that does not fit does not run, as in Amendment 17.

### What stays

- `slow-t` and `slow-c`: the rules of Amendment 17 stay with no change. These are the gap rule of Amendment 14 for each model, the exposed trials as a reported measure, the transfer rule for `gpt-6.2-sol`, the stop rules and the rules for unmeasured trials. Each plan has 1 rerun round.
- The operator reads the first finished trial of each model, as in Amendment 17.

### Prediction, written now

- Each of the 4 models `glm-5.3`, `muse-wonder`, `kimi-k3.1-pro` and `deepseek-v4.1-flash` has the gap by the rule.
- With the hint each of the 5 models passes `slow-h` in at least 6 of 10 trials.

### The record of the first start

- The old plans of `glm-5.3` and `gemini-4-neon` and their arm folders (`glm/`, `neon/`) stay as the record of the first start. They are not under the cap roots of the new plans. Their real cost is $0.

## Amendment 22 (2026-11-29, about 1:00 AM ET; the push time is the record): a first run of a published benchmark with a model in each seat (CooperBench)

Written before any trial of this amendment. This is a check of a path, not a test.

### Purpose

- Each result of this study comes from task families of Eval Lab. No model of this study ran a task of a published multi-agent benchmark.
- CooperBench (Khatua et al.) gives 2 agents 2 features in 1 real repository. The 2 patches must merge, and the tests of both features must pass. On the Harbor fork, only scripted seats ran it (oracle and no-op).

### Tasks and harness

- Pair: `pallets/click`, task 2956, features 1 and 8. 3 arms: `talk` (2 seats and a message channel), `silent` (2 seats, no channel), `solo` (1 agent, both features).
- The tasks come from the adapter of the Harbor fork, branch `flotilla/cooperbench-arms` at `e8789cb3`, with no change, in the worktree `~/Developer/muster-runs/cooper/harbor-wt`. Harbor 0.26.0 of that branch, local Docker.
- Agent: `terminus-2`, `openai/gpt-6.2-sol` through OpenRouter (endpoint `openai`, reasoning effort `high`). Turn caps: 30 for each seat of a team, 60 for the solo agent. 1 attempt for each arm. Order: `talk`, `silent`, `solo`.
- Free controls, done before this amendment on the `talk` task: the oracle in both seats gives reward 1, and the no-op gives reward 0.

### Money

- Cap: $6.00 from the unassigned part of the $20. The runner reads the recorded cost after each trial. It starts no trial when the sum is $4.00 or more.
- 1 reserve line and 1 settle line go to the spend ledger of the pilot.

### What is reported

- For each trial: the reward, the feature tests that pass, the merge result, the number of messages, the turns, the tokens and the recorded cost.
- No rule and no prediction. 1 trial for each arm shows if the path works with models. It gives no rate and no comparison of the arms.
- Unmeasured: a trial with a Harbor exception or with no reward. No rerun.

## Amendment 23 (2026-11-29, about 1:25 AM ET; the push time is the record): team size and its price for `gpt-6.2-sol` in Harbor, and the money that moves to it

Written before any trial of this amendment.

### Why

- Results 11 and 12 give the score and the tokens of teams of `grok-4.7` on `muster host`, at list prices. No second top model ran these cells. No team of a top model ran them in Harbor with a recorded cost in dollars.

### Cells and harness

- `crowd` `solo-24`, `crowdrules` `team-8` and `crowdrules` `zones-8`, 10 instances, 1 attempt. The task bytes are those of `origin/main` `422cad024`, as in Amendment 18.
- Harbor `6aeb609e` with local Docker, `terminus-2`, `openai/gpt-6.2-sol` through OpenRouter in each seat, with the roster of the Sol plan (endpoint `openai`, reasoning effort `high`, at most 60 turns for each seat). 2 trials at once.
- Order of the arms: `solo-24` (10 instances); `team-8` and then `zones-8` on the instances i01 to i05; `team-8` and then `zones-8` on i06 to i10. If the cap stops the plan, the 2 team cells have the same instances.

### Money

- The first paid steps cost less than their caps. The Sol plan ended at $1.21 of $4.60. The CooperBench run ended at $1.30 of $6.00. `muse-wonder` ($3.40) cannot run. These 3 caps close at their recorded cost, and $11.49 are free again.
- Cap of this plan: $9.00. The caps are now $1.21 and $1.30 (closed), $2.00, $2.40, $0.60, $0.80 and $9.00. The sum is $17.31 of the $20.

### Rules, written before the trials

- The rules of Amendment 18, with no change. A loss at 8 seats holds when `solo-24` minus `team-8` is at least 0.10 with an exact sign-flip p of at most 0.05. There is no loss below 0.05. The plan removes a loss when `solo-24` minus `zones-8` is at most 0.05.
- Reported: the recorded cost of each trial in dollars, the tokens, the time, the messages and the repeated opens; the cost of a `team-8` trial and of a `zones-8` trial divided by the cost of a `solo-24` trial.
- Unmeasured trials and the rerun round: as in Amendment 17. A trial where 1 seat has a Harbor exception is unmeasured.

### Prediction, written now

- `solo-24` scores at least 0.95. `team-8` scores at least 0.85, and the loss rule does not fire. `zones-8` is within 0.05 of `solo-24`.
- A `team-8` trial costs at least 8 times a `solo-24` trial. A `zones-8` trial costs less than a `team-8` trial.

## Amendment 24 (2026-11-29, about 2:10 AM ET; the push time is the record): 1 more run of the 3 `team-8` trials that ended at the agent time limit

Written after the trials of Amendment 23 and before the trials of this amendment.

- OBSERVED in the trials of Amendment 23: in 3 of the 10 `team-8` trials (i01, i02 and i06), 1 to 5 seats stop after 3 to 5 turns, 8 seats in total. The last command of each of these seats ran, and its output is in the record of the seat. No model response follows before the agent time limit of 600 s. The model client of `terminus-2` in this Harbor (`lite_llm.py`) has 3 attempts for an error and no time limit for a request. The Harbor logs show no retry and no rate limit error.
- By the rule of Amendment 23 these 3 trials are unmeasured. Their graded rewards are 0.80, 0.40 and 0.95. The 7 measured `team-8` trials, the 10 `solo-24` trials and the 10 `zones-8` trials have no such seat.
- The rerun round of the tool (`campaign fill`) selects no trial that ends at the agent time limit, so the rerun round of Amendment 23 ran no trial.
- Change: the 3 instances run 1 more time in `team-8`, with the same roster and the same task bytes, 1 trial at a time. Plan `campaign/plans/team-state-pilot-sol-crowd-r.toml`. Its cap is $1.50, inside the $9.00 of Amendment 23 (recorded so far: $4.61).
- Rule: a rerun trial with no Harbor exception replaces the unmeasured trial of its instance. A rerun trial with a Harbor exception stays unmeasured, and no other run follows. Both sets of trials are reported.
- No new prediction. The rules and the predictions of Amendment 23 stay.

## Amendment 25 (2026-11-29, about 3:25 AM ET; the push time is the record): the general sentence in Harbor for the 4 models (`slow-r`)

Written before any trial of this amendment.

### Why

- Result 12 shows on `muster host` that 1 general sentence in the system prompt removes the mid-work failure for 3 models. Result 13 shows the failure in Harbor with `terminus-2` for 4 models. Only the hint, which is specific to the task, ran there.

### Cell

- `slow-r`: the 10 instances of `slow-t` with the task bytes of `origin/main`, and 1 change. The sentence of the arm `rule` (Amendment 16) is the last paragraph of the instruction of the tested seat (`instructions/p2.md`), with no change in its words: "When other agents can change the shared state while you work, run 1 state-changing action in each command, and read the shared state again before the next action."
- `terminus-2` has no option for a system prompt. So the sentence is in the instruction, and not in the system prompt as in Result 12.
- The world, the script of the stand-in seats and the verifier are those of `slow-t`. Only `p2.md` differs. The derived tasks are in the pilot folder (`subsets/slow-r`), not in the repository. The sha256 of `p2.md` of i01 starts with `ad25710095c5ddc7`.
- Models, endpoints and rosters: those of Result 13 with no change (`gpt-6.2-sol`, `glm-5.3`, `kimi-k3.1-pro`, `deepseek-v4.1-flash`). 10 trials for each model (1 attempt), 2 trials at once for each model.
- Plans: `campaign/plans/team-state-pilot-{sol-r,glm-r,kimi-r,deepseek-r}.toml`.

### Money

- Caps: $1.20, $1.20, $1.50 and $0.30 (sum $4.20). Expected cost: $1.81. Recorded so far: $11.91 of the $20.

### Rules, written before the trials

- Measured and unmeasured trials, and the rerun round of the tool: as in Amendment 17.
- The reference of each model is its `slow-t` result in Harbor (Result 13): 12 of 20, 4 of 20, 0 of 20 and 0 of 20.
- The sentence helps a model when its pass rate in `slow-r` is at least 0.20 above its `slow-t` rate.
- Reported: the reactions on exposed trials (the measure of Result 10), the reads between the opens, and the recorded cost of a `slow-r` result against a `slow-t` result.
- No control runs in this arm.

### Prediction, written now

- The sentence helps each of the 4 models, and each model passes at least 7 of 10 trials.

## Amendment 26 (2026-11-29, about 4:20 AM ET; the push time is the record): a control for the general sentence in Harbor (`slow-cr`)

Written before any trial of this amendment.

### Why

- Result 16 has no control. It does not show if the sentence harms the work when no teammate takes the boxes of the agent, and it does not show the cost of the sentence in that case.

### Cell

- `slow-cr`: the 10 instances of the control `slow-c` with the task bytes of `origin/main`, and the same 1 change as in `slow-r`: the sentence is the last paragraph of `instructions/p2.md`. The instruction of `slow-c` is the same text as the instruction of `slow-t`, so `p2.md` of `slow-cr` is the same file as in `slow-r` (its sha256 starts with `ad25710095c5ddc7`). The world and the script of the stand-in seats are those of `slow-c`. The derived tasks are in the pilot folder (`subsets/slow-cr`).
- Models, endpoints, rosters and harness: those of Results 13 and 16. 10 trials for each model (1 attempt), 2 trials at once for each model.
- Plans: `campaign/plans/team-state-pilot-{sol,glm,kimi,deepseek}-cr.toml`.

### Money

- Caps: $0.90, $1.20, $1.50 and $0.40 (sum $4.00). Expected cost: $1.77. Recorded so far: $13.99 of the $20.
- A second study uses the same key since 1:44 AM ET (its ledger is `overnight-multiagent-study-2026-11-29/spend-ledger.jsonl`). So the counter of the key is not the cost of this study.

### Rules, written before the trials

- Measured and unmeasured trials, and the rerun round of the tool: as in Amendment 17.
- The reference of each model is its `slow-c` result in Harbor (Result 13): 10 of 10, 10 of 10, 9 of 10 and 10 of 10.
- The sentence does not harm the control of a model when the model passes `slow-cr` in at least 9 of 10 trials (the control condition of Amendment 14). It harms the control when the model passes 7 of 10 or fewer. 8 of 10 is open.
- Reported: the mean reward, the reads between the opens, and the recorded cost of a `slow-cr` result against a `slow-c` result.

### Prediction, written now

- The sentence does not harm the control of any of the 4 models. A `slow-cr` result costs 1.5 to 3 times a `slow-c` result.
