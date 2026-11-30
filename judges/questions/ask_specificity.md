<!-- One-question judge: ask specificity. Installed 2026-11-26 from judges/merge/10_ask_specificity.draft.md (edit the draft, then copy it here).
It is sent on stdin after the task block (pipeline.py, task_block), which is the system prompt. Asked on session tasks; sub-agent tasks get no call (value null). -->

Question: how much of the plan did the researcher supply when handing this task over?

Judge the message that set this task going (its first turn) and, for a task that carries on an earlier ask, the ask it
carries on. Do not judge what happened later. Count what the researcher wrote, not what the agent proposed and the
researcher approved.

- 0 (goal only): what is wanted, in a line or two; the agent has to work out how.
- 1 (goal and pointers): the goal with some context or constraints: files to look at, an approach to try, what to avoid.
- 2 (outline): the main steps or the design are given; the agent fills in the details.
- 3 (full specification): step-by-step instructions or the exact changes; little is left to decide.

A long message is not more specific if it is mostly pasted output or background. A task started by a script or a
schedule is rated on the prompt it was sent.

answer: one digit from 0 to 3. rationale: one sentence on what the researcher supplied.
