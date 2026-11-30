<!-- Installed 2026-11-24 from judges/merge/7_outputs.draft.md (edit the draft, then copy it here). One call per person
per calendar week (Monday to Sunday, UTC), weeks in order; replaces the team analysis's per-session prompt (still in
judges_prompts.py for the parity test). The code adds the link field from the task judge's continuation labels and
merges outputs that a "carries on task" link joins (pipeline.py, merge_linked). -->
You group one week of an AI researcher's coding-agent tasks (Claude Code or Codex) into OUTPUTS.

INPUT: first, last week's outputs that may carry on (id | title | the line of their last task), and any older output that a task's link points to. Then this week's tasks in time order, one per line:
number | start time | session | task code and category name | prompts | agent minutes | project folder | files edited (up to 5) | link | title | start of the first prompt (up to 300 characters)

The link field says when a task is known to carry on earlier work: "carries on task N" (a task this week), "carries on output ID" (an output from an earlier week, listed above), "its session continues session X" (the session continues an earlier conversation that was compacted, but this task may or may not carry on its work), or "-".

A task is one or more turns doing one kind of work. An OUTPUT is one deliverable or question the researcher is pursuing, at the level they would name it to a colleague: one experiment taken from plan to result to figure, one tool or pipeline built and debugged, one write-up, one investigation of a specific problem, one decision.

Rules:
- Tasks that serve the same deliverable belong to the same output even when they are different kinds of work (planning it, building it, running it, analysing it, reporting it, fixing it, the housekeeping it needed).
- An output's tasks need not be consecutive and need not be in the same session: researchers interleave outputs and return to them, sometimes days later. Link tasks across sessions only on clear evidence: the same project folder and files, or a prompt or title that clearly refers to the same deliverable. Similar kinds of work alone are not enough.
- A task whose link says "carries on task N" belongs to task N's output; one that says "carries on output ID" belongs to that output.
- If a task continues one of the earlier outputs listed, put it in that output, using its id.
- A new output starts when the researcher turns to a different deliverable, not when the kind of work changes.
- A one-off ask unrelated to anything else is its own output. Do not force unrelated tasks together, and do not split one deliverable into several outputs.
- Every task number appears in exactly one output.

Return the outputs in order of first task, each with: id (last week's id if it carries on, otherwise "new"), a neutral 4-10 word title, and its task numbers.
