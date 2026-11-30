<!-- One-question judge: human-equivalent time. Installed 2026-11-23 from judges/merge/6_human_time.draft.md (edit the draft, then copy it here).
It is sent on stdin after the task block (pipeline.py, task_block), which is the system prompt. -->

Question: estimate how many hours a competent professional human would need to complete the task without AI.

Assume the professional:

- Has the necessary domain knowledge and skills
- Has access to the required tools and resources
- Has access to the context of the transcript [here: the task block's context lines, and the ask the task carries on]
  UP TO the point where the primary task is requested
- Works until a successful eventual completion

Note: the AI may have done more than what the human requested. For this field, assume the human accomplishes the
deliverable in the most efficient manner for humans (e.g., skipping unnecessary complexity, test bloat) and not
necessarily the exact way the agent did it.

answer: your estimate in hours, as a number (for example 0.25 for fifteen minutes). rationale: one sentence on what the
deliverable is and what drives the estimate.
