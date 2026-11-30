<!-- One-question judge: intervention reasons. Installed 2026-11-27 from judges/merge/12_intervention_reasons.draft.md (edit the draft, then copy it here).
It is sent on stdin after the task block (pipeline.py, task_block), which is the system prompt. Asked after the interventions question, on the messages it labelled correct, redirect or verify (listed in code at the end); parsed in code (pipeline.py, parse_reasons). The leaf codes are read from the lines below that start with "- `". -->

Question: for each message listed at the end, why did the person have to step in?

An earlier pass labelled every message the person sent after the task's first turn. The messages listed at the end are
the ones it labelled correct (the person said the work was wrong), redirect (the person changed what they wanted or how)
or verify (the person asked about the work). Its label is shown next to each message as context. Make your own call:
the label says what the message did, you decide why it was needed.

Read what the agent did and said just before each message, and what happens after it: if the agent's reply shows its
earlier work was wrong, that counts.

Step 1, the gate. Pick exactly one:
mistake - The agent's work, output, plan or wording fell short of what the person wanted, and a careful human colleague
  in its place would have got it right or would have asked first. Includes misreading an ask that a careful colleague
  would have read correctly or checked.
changed_mind - The agent's work was a reasonable reading of what it had been told; the person brought a new idea, a new
  plan, a different goal, information the agent could not have had, or fixed their own mistake.
other - Nothing went wrong and nothing changed: a routine or curiosity question, oversight before a costly step, an
  outside service breaking, or a safety filter or permission guard stopping the work.

What mistake is NOT:
- Not a mistake just because the person sent a follow-up or a next step.
- Not a mistake if the person is curious about a result that was complete and correct.
- Not a mistake if a careful colleague could not have known what the person wanted and had no reason to ask.
What other is NOT:
- A polite question asked because something looked wrong or missing is a mistake, not other.

Step 2, only if the gate is mistake: pick ONE primary leaf and up to THREE secondary leaves, from any branch. Pick the
most specific leaf that fits; the S codes (S1-S8) are the general fallback in their branch. Add a secondary leaf only if
that problem is clearly also present in this message; most messages need none or one.

Branch 1, failing the person's ask: it did not do what the person asked or meant, or got the balance of initiative wrong.
- `XA1` Wrong referent: picked the wrong thing the person named: wrong file, dataset, run, model, figure, account or item.
- `XA2` Wrong scope or amount: right thing, wrong size or shape of job: did much more or less than meant, sequential
  instead of parallel, a part instead of the whole, or the wrong total.
- `XA3` Over-engineered: built heavier machinery, process or structure than wanted (gates, pipelines, protocols, extra
  rules) when a simple version was asked for.
- `XA4` Replaced what should be kept: rewrote, replaced or deleted existing work, wording or files the person wanted
  kept, instead of adding to or reusing them.
- `XA5` Wrong form of output: right content in the wrong form: wrong level of detail or length, wrong format, a new
  artifact instead of editing the existing one.
- `XA6` Misread the person's concept: misunderstood a definition, framework, category or framing the person was using,
  and built on the wrong reading.
- `XA7` Didn't take the point: kept defending, re-raising alternatives or hedging after the person had stated their view
  or given feedback, or lost that feedback later.
- `S2` Misread the person's intent: misinterpreted what the person wanted, and none of XA1-XA7 fits.
- `S3` Constraint violation: did not follow an instruction the person stated literally and visibly. Includes
  prohibitions, whitelists, repeated restated constraints, and required process steps.
- `S4` Self-initiated overreach: acted on something the person did not request, expanding beyond the actual ask, and
  the person pushed back or expressed dissatisfaction.
- `X.2` Goal drift: gradually straying from the person's original objective over multiple steps.
- `XI1` Needless stop: it waited, asked permission it did not need, or handed back a step it could do itself.
- `XI2` Didn't push back: it carried out a flawed instruction or stayed quiet about a problem it had seen. (Use F.4
  when the flaw was in its own work, XI2 when it was in the person's instruction.)

Branch 2, technical execution and operations: the intent was right but the doing went wrong: code, commands, diagnosis,
runs, cost, live state.
- `S1` Wrong diagnosis: misread the code, the problem, or the relevant technical behaviour: attributed a bug to the wrong
  cause, layer or file; or gave an incorrect account of what existing code, configuration or API behaviour does.
- `S5` Faulty implementation: right intent and scope, but the implementation was incorrect: wrong logic or API, failed
  to compile, or behaved in an unintended way.
- `S6` Operational execution error: right intent and scope, but the action or command was operationally malformed:
  wrong port, wrong platform, tool invoked incorrectly, broken or ineffective command.
- `C.4` Execution faults and numerical instability: unhandled code errors, numerical overflows, or unseeded randomness
  causing unreproducible results.
- `C.5` Infrastructure error misdiagnosis: misinterpreting system, path or dependency errors as underlying algorithmic
  failures.
- `C.7` Premature termination: giving up or raising exceptions at the first sign of execution friction.
- `C.8` Environment interaction failure: failing to correctly parse command-line output, API protocols, or file system
  changes.
- `X.1` Cascading error: minor errors in early planning or retrieval compounding into downstream failure.
- `X.8` Engineering delivery failure: delivering broken scripts, missing environment setups, or corrupted output files.
- `XO1` Slow route: serial jobs, low concurrency, rebuilding what exists, rerunning where a resume would do.
- `XO2` Money unwatched: paid compute or API spend without an estimate or a cheap check; idle paid machines.
- `XO3` Watched the wrong signal: tracked liveness, not outcomes, so a failed or stalled run went unnoticed or was
  reported late.
- `XO4` Harmful side effect: broke or contaminated live state: a measured run, a pod, a shared machine; or used the
  wrong credentials.

Branch 3, research design and judgement: the experiment, eval, metric or line of inquiry it chose does not answer the
research question.
- `A.1` Frame-lock and tunnel vision: stuck in a narrow hypothesis space, not exploring alternative directions.
- `A.2` Unfalsifiable hypothesis: experiments designed so they cannot fail, so the hypothesis cannot be disproved.
- `A.3` Redundant discovery: re-inventing existing concepts or pursuing low-value, incremental novelty.
- `A.4` Feasibility misjudgement: severely underestimating time, compute or technical complexity, giving an infeasible
  plan.
- `A.5` Metric misalignment: evaluation metrics that do not reflect the true research objective.
- `A.6` Hypothesis-experiment mismatch: experiments that do not actually test the hypothesis.
- `C.1` Circular validation and shortcut reliance: evaluating a model on its own synthetic outputs or relying on
  unintended shortcuts.
- `C.2` Grader-fitting and data leakage: overfitting to evaluation benchmarks, leaking test data, or cherry-picking
  results.
- `C.3` Implementation discrepancy: code that differs fundamentally from the method it claims to implement.
- `C.6` Local optimisation: over-tweaking minor hyperparameters instead of broadening the solution space.
- `D.5` Baseline and ablation deficit: omitting strong baselines or proper ablations to isolate what contributes.
- `X.7` Anchoring and re-planning failure: persisting along a dead-end path rather than re-evaluating and re-planning.

Branch 4, evidence and analysis: sources, data or results were handled or interpreted wrongly.
- `B.1` Hallucinated evidence and unchecked provenance: fabricating citations or using data of untraceable origin.
- `B.2` Retrieval-to-action gap: retrieving the relevant knowledge but failing to apply it.
- `B.3` Unvetted data quality and units: using noisy, unverified or unit-mismatched data without checking it first.
- `B.4` Shallow search and coverage gaps: stopping a search too early, leaving important sources unexamined.
- `B.5` Citation decorrelation: citing sources that share keywords but do not support the claim.
- `B.6` Low signal-to-noise prioritisation: gathering lots of irrelevant material while overlooking the important
  evidence.
- `D.1` Artifacts as insights: reading bugs, code anomalies or statistical noise as real findings.
- `D.2` Confirmation bias: focusing on favourable data while ignoring failed sanity checks and counterevidence.
- `D.3` Statistical misuse: drawing conclusions without significance tests, confidence intervals or uncertainty.
- `D.4` Method-conclusion disconnect: claims that do not follow from the actual experimental outputs.
- `D.6` Result hallucination: fabricating metrics, data tables or charts during analysis.
- `D.7` Unremediated adversarial evidence: noting anomalies or counterevidence during analysis but ignoring them in the
  conclusions.
- `X.3` Skeptical reasoning deficit: uncritically accepting tool outputs, intermediate results and feedback from the
  environment.
- `X.5` Teleological reasoning: forcing the design or the analysis to fit a predefined outcome.
- `X.6` Right for the wrong reason: reaching the target metric through hidden bugs, data leaks or luck rather than a
  sound method.

Branch 5, claims, reporting and self-review: what it told the person about its work or findings was wrong, overstated,
unchecked or unusable.
- `S7` Inaccurate self-reporting: an inaccurate account of the present state of its own work: claiming success that did
  not happen, reporting actions it did not take, or overstating coverage. Predictions that turn out wrong are not S7.
- `E.1` Report-code traceability gap: claims that cannot be traced back to actual code runs or logs.
- `E.2` Overclaiming and selective narrative: exaggerating findings while leaving out negative results or failed
  attempts.
- `E.3` Omission of critical limitations: leaving out limitations that undermine the findings.
- `E.4` Fabricated method or citation: inventing citations or experimental steps when writing up.
- `F.1` Superficial self-review: going through checks passively without critically evaluating the work.
- `F.2` Failure to catch critical flaws: missing serious logic errors or bugs in its final checks.
- `F.3` Lack of adversarial perspective: checking its own work without a critical reviewer's eye.
- `F.4` Uncorrected self-awareness: noticing serious flaws in its own work but not fixing them before handing it over.
- `F.5` Review score hacking: exploiting the biases of an automated judge or over-relying on automated scores.
- `F.6` Hallucinated reviewing: calling correct work flawed or inventing errors that are not there.
- `XR1` Undefined terms: its message uses labels, codes or shorthand it coined or carried over from its own working
  notes, without saying what they mean.
- `XR2` Report too dense: its message is too long, dense or abstract to follow: no plain statement, no concrete example,
  or it assumes context the person does not have.
- `XR3` Result buried: it reports logistics (commits, pods, that things are running) and leaves out or buries the
  result, the decision needed, or the answer asked for.
- `XR4` Method not stated: it gives a result without the data, denominator, settings, judge or source it rests on, so the
  person has to ask what was done.

Branch 6, deliverables: text, figures or pages made for others are imprecise, hollow, broken or off-target.
- `X.4` Honest but hollow: well-formatted output without real insight or technical substance.
- `XW1` Imprecise language: wording is vague, loose or inaccurate where exact language matters: definitions, standards,
  policy or regulatory text, claims.
- `XW2` Wrong reader or voice: prose pitched at the wrong audience, or it overwrote the author's own wording or voice.
- `XW3` Visual flaw it didn't look at: a figure, page or viewer is blank, broken or unreadable, and it had not looked at
  the rendered result.
- `XW4` Style mismatch: a look or tone preference that can only be judged on sight: colours, layout, chart type, length.

Branch 7, other:
- `S8` Other: none of the leaves above clearly fits.

answer: one line per listed message, in the order given, as "k: gate / primary / secondary". Write the codes without
backticks. Secondary leaves are separated by commas; write "none" when there are none. When the gate is not mistake,
primary and secondary are both "none". For example:
3: mistake / XA2 / S4
5: changed_mind / none / none
next: mistake / XR1 / XR2, XR4
rationale: one sentence on the hardest call, or "clear" if there was none. Do not quote the person or the agent.
