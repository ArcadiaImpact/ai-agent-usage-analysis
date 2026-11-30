<!-- One-question judge: autonomy level. Installed 2026-11-25 from judges/merge/3_autonomy.draft.md (edit the draft, then copy it here).
It is sent on stdin after the task block (pipeline.py, task_block), which is the system prompt. Asked on every session
task; sub-agent tasks get 5 in code without a call. Reported for completed tasks only (pipeline.py, autonomy()). -->

Question: rate the autonomy level of this task: how the agent and the researcher shared the work, from the log alone.

- 0 (not used): the agent did nothing of substance; the researcher's own work only.
- 1 (marginal): the agent helped with lookups, brainstorming or polishing a write-up; it did not change how the work was done.
- 2 (assists): the agent accelerated parts of the task; the researcher drove the work and reviewed everything.
- 3 (collaborates): the agent did large pieces under close direction; the researcher stitched them together, made the
  calls, and unblocked the agent when something new turned up.
- 4 (leads): the agent completed most of the task from a high-level ask, handling surprises itself; the researcher
  supervised, course-corrected and approved rather than staying tuned in.
- 5 (autonomous): the agent did the task end to end with minimal or no human involvement; nobody had to bring the work
  to it or step in.

Calibration, a broken nightly data pipeline: at AL3 the researcher brings logs and a hypothesis, lets the agent
investigate, decides what to do when an extra problem turns up, reviews the change line by line and deploys it. At AL4
the researcher hands over the failure alert; the agent finds the cause, writes and tests the fix, handles surprises on
its own, reruns the pipeline on a copy of the data, writes up what changed and tags the researcher, who skims and
decides whether it ships. At AL5 the agent would have noticed the failure itself and fixed and deployed it, telling
people what it did.

Judge from the task's turns and what came next: how high-level the ask was, how often the researcher had to step in
(steer, correct, specify), whether the agent handled surprises itself, and who closed the work. A correction in what
came next counts as stepping in.

Short tasks: when the task is one or two turns, judge mainly by how much of the thinking the researcher supplied. A
one-line ask that the agent works out and completes on its own is higher than a detailed spec that tells the agent each
step, even if neither needed a follow-up.

Tasks that carry on an earlier ask (the block shows the ask they carry on): rate this task only. Judge its hand-over
("go ahead", "build what we agreed") and what happened after it, not the planning that came before.

A task started by a script or a schedule, with no turn from a person, is 5 unless the log shows a person stepping in.

Text marked as not typed by the researcher (a scheduled prompt, a message from another agent or session, text the coding
tool added) is not the researcher stepping in, even when it gives an instruction.

answer: the level, one digit from 0 to 5. rationale: one sentence on the evidence.
