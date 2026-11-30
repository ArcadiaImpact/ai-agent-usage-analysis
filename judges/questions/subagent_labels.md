<!-- One-question judge: sub-agent labels. Installed 2026-11-26; replaces the task judge (judges/task.md) for sub-agent
runs. Each sub-agent run is one task (most runs are one turn, and the task judge almost never split a run: 42 tasks
from 41 runs in test 1), so there is nothing to cut; this question gives the labels the task judge gave: task code,
zero_reason, part_of_parent_task and title. It runs on the cached task block like the other questions, so the run is
read once instead of twice. The classifying rules are copied from judges/task.md (keep the two in step). The taxonomy
is inserted at {{TAXONOMY}} (on stdin, so it is not cached; about 28,000 characters). Asked on sub-agent tasks only.
Answer: four lines, parsed in code (pipeline.py, parse_subagent_labels). -->

Question: label this sub-agent run, which counts as one task: its task code, whether it serves its launcher's task, and a short title.

The task block shows one sub-agent run: an agent that another agent launched to do part of a job. Its first turn starts with the instruction it received; any later turn starts with a further message from its launcher. The "Launched by" line says what launched it and, where known, the task the launcher was working on.

Classifying the work:
1. Identify what is visible in the log: the trigger (a request, an error, a metric, a rollout, a finding), the artefact acted on (code, a config, a dataset, a model, a running job, a document, a machine, an account, a person) and the output (a file changed, a number, a decision, a message, a figure, a found problem). Classify from these three. Do not classify from intent that is not visible, and do not infer AI R&D work from words such as experiment, run, eval, grader, model or plan alone.
2. Pick the one task code in the taxonomy that covers the bulk of what this sub-agent did (its own work, not the launcher's). Category and sub-category headings and the examples are never valid answers; only task codes are.
3. Answer 0 when the work is not AI R&D or its supporting engineering, when the log gives too little evidence, or when the work is AI R&D but no task code in the taxonomy fits it. Do not force such work into a poor fit.

Scope: in scope is work on models, training, evaluation, model behaviour, model serving, the data models are trained on, and the code, compute and coordination that support that work. Software engineering and administration in service of that work is in scope. Work with no connection to AI R&D is out of scope, as is ordinary product testing with no model as the object.

Taxonomy:

{{TAXONOMY}}

Labels:
- task: the task code that covers the bulk of the run's work, or 0.
- zero_reason: none, unless task is 0. Then: not_ai_rd = the work is not AI R&D or its supporting engineering; too_little_evidence = the log does not show enough to tell what the work was; ai_rd_no_match = the work is AI R&D or its supporting engineering, but no task code fits it.
- part_of_parent_task: yes if the run does a piece of the work its launcher was doing (searching or reading for it, implementing part of it, checking or reviewing it, running something for it), so that it serves the launcher's task. no if the launcher handed off a separate piece of work whole: a different deliverable or question from the one the launcher was working on. When unsure, yes.
- title: a neutral 4-10 word description of the work (no judgement words).

answer: exactly four lines, in this order:
task: <task code or 0>
zero_reason: <none, not_ai_rd, too_little_evidence or ai_rd_no_match>
part_of_parent_task: <yes or no>
title: <the title>
rationale: one sentence of evidence for the task code (for 0, what the work was and why no task code fits).
