# O*NET for AI R&D (Epoch), with our extension: the taxonomy the judges use

Epoch AI, "Toward an O*NET for AI R&D" (https://epoch.ai/gradient-updates/toward-an-onet-for-ai-rnd): six categories,
eighteen sub-categories, 62 tasks. Every bucket, sub-category, Inputs/Outputs line, task and example is Epoch's own
wording, as in `archive/retired-taxonomy-arms/taxonomy_onet.md`, except where we added to it (2026-11-20 and 2026-12-01,
see below);
nothing of Epoch's was removed. Task codes match the ones OpenAI uses in
"Research acceleration: The jagged frontier" (18 Nov 2026).

Our extension (decided 2026-11-19, see DECISIONS.md), placed where the research lead placed these kinds of work on
2026-11-11 when a seventh category was considered and rejected:

- 1.4 / 1.4.1  Orient and scope / Orient in an existing codebase, dataset or body of past work   (lead: Decide, "Decide and scope")
- 3.1.8        Configure and steer coding agents                                                (lead: Build, developer tooling)
- 3.1.9        Maintain code repositories                                                       (lead: Build)
- 4.1.4        Grade rollouts or label data against a given rubric          (OpenAI's labelling/grading category; placement ours, in Run)
- 4.2.5        Set up and maintain development machines                                          (lead: Run, hardware operations)
- 4.2.6        Track agent and compute spend                                                     (lead: Run, capacity planning)
- 4.4 / 4.4.1  Run data and artefacts / Manage run data, checkpoints and access                 (added 2026-11-20)
- 6.1.5        Make figures, diagrams and explainer pages                                        (added 2026-11-20; 6.1.5 so
               Epoch's 6.1.1-6.1.4 keep the codes OpenAI uses)

Added to Epoch's text (2026-11-20; their wording kept, ours appended): 2.1.2 (environments or scenarios), 5.1.1
(checking evals, harnesses and judges; checking results against their sources), the Outputs lines of 6 and 6.1
(figures). Section 0 is ours. The working copy with the reasons is judges/merge/2_task_labels.draft.md.

Added to Epoch's text (2026-12-01; their wording kept, ours appended): 2.2.4 and 3.1.6 say that evaluation there means
evaluating AI models and agents. Rubrics, LLM-judge prompts and code that use an LLM to measure or label other things
(documents, logs, survey answers, how people use AI tools) go to the design of the study they serve (2.1) or to research
tooling (3.1.7). The task judge had filed building this kit's own judges under 2.2.4 and 3.1.6.

O*NET-comparable figures leave the extension codes out. The judges see everything from the first category heading down
(this header is not shown to them) and do not see which tasks are the extension.

## 1. Decide

Inputs: experimental results, field context, lab strategy, resource constraints

Outputs: decisions with rationale

### 1.1 What to work on: prioritize and set direction

Inputs: candidate directions or experiments to choose from, team’s current strategy, resource constraints (deadline, headcount, compute)

Outputs: a stated choice of direction with priorities, usually in a planning doc or OKR

**1.1.1 Set the team direction.** Set the team direction (quarter priorities and the big research directions to commit to). Example: deciding the agent team’s focus for the next two months is multi-step tool-use reliability on long time-horizon tasks, rather than tool library expansion.

**1.1.2 Set subproject direction.** Set subproject direction (within an agreed project, what subdirections to pursue). Example: within a project on improving math reasoning, deciding to focus on process-reward signals rather than longer chain-of-thought reasoning.

**1.1.3 Pick the next experiment to run from the queue of designed candidates.** Example: looking at three candidate experiments in the queue and committing to the LR ablation first because its result will be most informative for deciding what to do with the other two.

### 1.2 What to continue: decide whether ongoing or candidate efforts should continue, scale, or stop

Inputs: current results from experiment or project, its trajectory, and resource constraints

Outputs: a decision to continue, scale, kill, or ship, with a rationale

**1.2.1 Decide what to ship to the mainline model.** Example: after evals show the new checkpoint is +5% on coding but -2% on writing, deciding whether to ship it.

**1.2.2 Commit large compute to scale a project, or shelve the line of research.** Example: deciding whether to allocate 500k GPU-hours to scale the most promising post-training recipe from last quarter, or shelve it in favor of a different approach.

**1.2.3 Continue, kill, or extend an in-flight experiment based on results.** Example: after a 5-day RL run, looking at reward curves and downstream evals to decide whether to extend training, kill the run, or restart with a different recipe.

### 1.3 Allocation decisions: compute and people

Inputs: competing project requests, candidates, current capacity

Outputs: allocation and hiring decisions with rationale

**1.3.1 Allocate compute across projects and teams.** Example: deciding that next quarter the new pre-training project gets x% of the compute, ongoing post-training projects get y%, and the remaining z% goes to evals and red-teaming.

**1.3.2 Recruit and select researchers and engineers.** Example: deciding which of three final-round candidates to extend an offer to for a post-training research scientist role, or autoscreening inbound applications to shortlist for human review.

### 1.4 Orient and scope: work out what already exists before deciding what to do

Inputs: an unfamiliar or half-remembered codebase, dataset, set of past runs or documents

Outputs: an explanation or inventory the researcher uses to decide what to do next

**1.4.1 Orient in an existing codebase, dataset or body of past work.** Read and explain what already exists (code, data, past runs, documents) so the researcher can decide what to do next; nothing is specified or built yet. Example: having the agent read an inherited eval repository and explain how scoring works and where results are stored, before deciding whether to extend it.

## 2. Design

Inputs: research question or capability target to build toward

Outputs: research ideas, experimental protocols, engineering specifications

### 2.1 Research planning: the research-side design (articulate the idea, how to test it, and what you expect)

Inputs: some observed gap, a desideratum, or some research question

Outputs: proposed approach, an experimental plan, and a prediction of the result

**2.1.1 Have the core conceptual idea for the approach.** Have the core conceptual idea for the approach (a new training method, RL recipe, interp method, or architecture idea). Example: coming up with the idea of compressing the KV cache via a low-rank latent projection per layer instead of storing full per-head keys and values.

**2.1.2 Design the experiment that tests the approach.** Design the experiment that tests the approach (which ablations, at what scale, against what baselines, and in what environments or scenarios). Example: deciding to ablate MLA vs standard MHA on identical training setups at multiple scales, measuring KV-cache size and downstream eval scores at long context.

**2.1.3 Write the experimental plan.** Write the experimental plan (full protocol with controls, ablations, baselines, hyperparams, scale, success criteria). Example: writing the spec for the MLA ablation: 1B model, 100B tokens, identical training except for attention, eval on MMLU at 4k and 32k context, success means <1% degradation with large KV-cache reduction.

**2.1.4 Predict the experiment result with a falsifiable prediction before running.** Example: predicting that MLA will lose <1% on downstream benchmarks at 4k context but extrapolate 2x better than MHA at 32k context, due to the compressed representation.

### 2.2 Subsystem specifications: the engineering-side design (write a concrete spec for each major subsystem)

Inputs: requirements for the subsystem (informed by 2.1)

Outputs: a written specification for that subsystem with reasoning and analysis

**2.2.1 Write the data specification.** Write the data specification (what data, in what proportions, what curriculum, annotation schemas for human labelers, licensing for external data). Example: writing the pre-training mixture spec for the next big run: 50% web, 20% code, 15% academic research, 10% multilingual, 5% synthetic, with curriculum ramping math/code in the final 200B tokens.

**2.2.2 Write the model architecture specification.** Write the model architecture specification (attention variants, MoE topology, tokenization, long-context strategy). Example: writing the architecture spec for the next 70B dense model: 80 layers, GQA with 8 KV heads, RMSNorm, SwiGLU MLP, tokenizer choice.

**2.2.3 Write the training algorithm specification.** Write the training algorithm specification (optimizer, loss formulation, training schedule). Example: writing the spec for the next post-training recipe: GRPO with specified KL coefficient, advantage scaling, entropy bonus, training schedule, and off-policy data handling.

**2.2.4 Write the reward and evaluation specification.** Write the reward and evaluation specification (reward functions, eval protocols, grading rubrics). Evaluation here means evaluating AI models and agents: the rubrics score a model's or agent's outputs. Rubrics and LLM-judge prompts that measure or label something else, such as documents, survey answers or how people use AI tools, belong to the design of the study they serve (2.1). Example: writing the spec for a code-RL reward: pass rate on a held-out test set weighted by problem difficulty, anti-reward-hacking penalties for trivially-passing solutions, and a LLM-as-judge rubric for code quality.

**2.2.5 Write the model behavior specification.** Write the model behavior specification (system prompt, character guidelines, model spec). Example: writing the model spec for the next release, or for an internal R&D agent.

**2.2.6 Write the systems specification.** Write the systems specification (parallelism, precision, kernel strategy for a large training run). Example: writing the spec for the next pre-training run: TP=8, PP=12, DP=512, FP8 matmuls with BF16 accumulation, custom kernel for fused MLA.

**2.2.7 Write the inference and serving specification.** Write the inference and serving specification (KV-cache layout, speculative decoding, batch scheduling, quantization). Example: writing the serving spec for the next 70B model: paged attention with global KV cache shared across nodes, speculative decoding with a 1B model.

## 3. Build

Inputs: a written specification (from 2.2) or an existing artifact to extend

Outputs: a running artifact (code, dataset, trained model)

### 3.1 Code: codebases executed during training, inference, evaluation, or other parts of researchers’ workflows

Inputs: a spec or design requirement, and any existing codebase to extend

Outputs: a working codebase, library, or extension

**3.1.1 Write research code.** Write research code: implement a specific algorithm, attention variant, or training method in the codebase, including integration with the existing training framework. Example: implementing MLA from the 2.2 spec, adding latent projection layers, modifying the attention forward and backward, integrating with FSDP, and writing the ablation harness to compare MLA to MHA.

**3.1.2 Write code for the training framework infrastructure that experiments run on.** Write code for the training framework infrastructure that experiments run on (parallelism, checkpointing, optimizer libraries, etc.), used across many experiments. Example: implementing fault-tolerant async checkpointing on top of an existing filesystem so a large GPU run can save per-GPU optimizer states every N steps without I/O bottlenecking the training step.

**3.1.3 Write code for RL training infrastructure.** Write code for RL training infrastructure (policy and value setups, rollout workers, actor-learner synchronization, weight broadcast). Example: building the actor-learner architecture with N rollout workers, async weight broadcast every K steps, and a replay buffer with priority sampling.

**3.1.4 Write code for inference and serving stacks.** Example: extending the internal serving stack to support speculative decoding, integrating the draft/small model, and sharing KV cache across speculation steps.

**3.1.5 Write code for kernels and compiler passes.** Write code for kernels and compiler passes (CUDA/Triton/TPU kernels, compiler infra). Example: writing a fused MLA kernel in Triton that combines latent projection, RoPE application, and softmax into a single GPU pass.

**3.1.6 Write code to implement eval, RL, and agent environments.** Write code to implement eval, RL, and agent environments (benchmark harnesses, RL environments, agent sandboxes). These environments run AI models or agents and score them. Code that uses an LLM to score or label other things, such as documents, logs, survey answers or how people use AI tools, is research tooling (3.1.7). Example: building a sandbox environment for agent code execution with Docker isolation, tool-call routing, and reward computed from hidden unit tests.

**3.1.7 Write code to implement research and developer tooling.** Write code to implement research and developer tooling (dashboards, debuggers, experiment trackers). Example: building an experiment management dashboard that lets researchers compare loss curves, eval scores, and configs across hundreds of runs (like an internal WandB).

**3.1.8 Configure and steer coding agents.** Write or change the instructions, skills, plugins, hooks, memory notes and settings that shape how coding agents work. Example: writing a project instruction file and a permission allowlist so agents run the test suite before every commit.

**3.1.9 Maintain code repositories.** Version-control and code-hosting housekeeping with no research artefact changed (branches, merges, rebases, conflicts, CI plumbing, repository hygiene). Example: rebasing a long-lived feature branch onto main and fixing the CI configuration so the checks run again.

### 3.2 Datasets: data artifacts consumed by training or evaluation

Inputs: raw data sources or generation procedures, plus filter and quality requirements

Outputs: a packaged, ready-to-use dataset with provenance and statistics

**3.2.1 Acquire and build pre-training corpora.** Example: building a pre-training corpus from crawling Common Crawl shards, extracting clean text, deduplicating at the line/doc level, filtering with a small classifier, decontaminating against the benchmark sets, and packaging into shards.

**3.2.2 Generate synthetic and RL data at scale.** Example: generating 10M synthetic code problems by prompting a model with seed problems and filtering by execution feedback (keep problems where generated solution passes all hidden test cases).

**3.2.3 Source externally produced data.** Source externally produced data (vendor commissioned, licensed corpora, annotator pools). Example: commissioning a set of graduate level STEM problems from a data vendor.

## 4. Run

Inputs: a built training job, an evaluation suite, or a live system

Outputs: completed runs; failures detected and fixed

### 4.1 Monitoring runs: watch training, RL, and eval runs in flight; catch problems as they emerge; restore the run to a healthy trajectory

Inputs: a running training/RL/eval job and its live telemetry

Outputs: a successfully completed run, or an intervention (rollback, restart, change config) that restores it to a healthy state.

**4.1.1 Launch runs.** Launch runs (training, RL, evals). Example: kicking off the next pre-training run with the configured spec and verifying the first several hundred steps look healthy.

**4.1.2 Monitor for issues as the run progresses.** Monitor for issues as the run progresses (loss spikes, silent correctness bugs, divergence, reward hacking). Example: noticing a large loss jump several days into the pre-training run with grad norm spiking correspondingly, and paging on-call.

**4.1.3 Diagnose the cause and apply a restorative fix.** Example: tracing the spike back to a recent shard with low-quality/corrupted content and rolling back to the last clean checkpoint.

**4.1.4 Grade rollouts or label data against a given rubric.** Score or label items against a rubric someone supplied; the rubric itself is not being designed. Example: scoring 200 model transcripts against a supplied rubric for a human-agreement study.

### 4.2 Hardware infrastructure operations: keep large clusters healthy, well-utilized, and quickly recoverable

Inputs: live compute cluster state (GPU/TPU health, network, storage, queue), workload demand from 4.1 and 4.3

Outputs: healthy and well-utilized compute clusters (high goodput); fast fault detection and recovery; provisioning to match demand

**4.2.1 Schedule clusters, plan capacity, and orchestrate multi-cloud/datacenter workloads.** Example: scheduling jobs across a large GPU cluster and allocating capacity across data centers and clouds.

**4.2.2 Detect and recover from hardware failures.** Detect and recover from hardware failures (crashes and silent corruption). Example: catching a GPU correctness fault from gradient anomalies on a single node, identifying the offending hardware and excluding it from the job, hot-swapping from the spare pool.

**4.2.3 Run preemptive hardware-health checks.** Run preemptive hardware-health checks (node and fabric certification gates). Example: running NCCL/all-reduce stress tests across nodes to identify NVLink degradation; flagging the slowest 0.1% of GPUs for replacement before they impact a long run.

**4.2.4 Operate network and storage infrastructure.** Example: maintaining the high-bandwidth interconnect (InfiniBand / NVLink / TPU mesh) and the checkpoint storage tier so training-run I/O doesn’t bottleneck the run.

**4.2.5 Set up and maintain development machines.** Prepare and keep working the machines one person develops and runs experiments on (environments, packages, drivers, credentials, remote access). Example: setting up a remote GPU machine with drivers, a Python environment and access keys so experiments can run on it.

**4.2.6 Track agent and compute spend.** Total, attribute or forecast the cost of agent use and compute. Example: totalling last month's agent and GPU spend per project and estimating next month's budget.

### 4.3 Inference reliability engineering: keep production serving stable, performant, and recoverable

Inputs: live serving telemetry (latency, throughput, error rates, capacity), incident reports, deployment requirements

Outputs: stable serving stack; rapid incident detection and mitigation; healthy deployments

**4.3.1 Operate production model serving under normal load.** Operate production model serving under normal load (capacity, deployments, routing). Example: rolling a new checkpoint into production via canary, watching p50/p99 latency and error rates for regressions on the canary slice, then ramping traffic to full once it's green.

**4.3.2 Stand up a model in a new production environment.** Example: deploying to a new region with different capacity / privacy / latency constraints, working through each setup error by consulting analogous environments.

**4.3.3 Detect and respond to production incidents.** Example: observing a spike in 5xx HTTP errors at peak traffic, gathering signals from serving telemetry, identifying the failing tier, applying a generic mitigation (rollback, traffic shift) while debugging the root cause.

### 4.4 Run data and artefacts: keep the data, checkpoints and results that runs produce stored, findable and shareable

Inputs: run outputs, checkpoints, transcripts and datasets; storage buckets and model hubs; the people and machines that need access

Outputs: run data archived, backed up and retrievable; checkpoints and results published or shared; access granted or fixed; space freed

**4.4.1 Manage run data, checkpoints and access.** Archive, back up, fetch, publish and delete run outputs, checkpoints, transcripts and datasets; set up storage buckets and model-hub repositories and control who can reach them; free disk space and prune old checkpoints. Example: archiving a finished sweep's checkpoints and eval transcripts to a storage bucket, checking the copies, giving a collaborator read access and deleting the local copies to free disk.

## 5. Analyze

Inputs: experimental results, model checkpoints, production traffic, external work

Outputs: written understanding and supporting evidence of what happened and why

### 5.1 Experiment outcomes: make sense of training and eval results

Inputs: experiment results across seeds, runs, conditions

Outputs: a written finding (effect sizes / CIs, hypotheses, extrapolations, judgment of validity)

**5.1.1 Check experiment validity.** Check experiment validity (data leakage, benchmark contamination, mismeasurement, reproducibility). This includes checking that evals, harnesses and LLM judges measure what they claim (calibrating a judge against hand labels, ruling out that a result comes from tool failures, setup differences or noise), and checking results against their sources (tracing a figure, table or stated result back to the runs, code and data that produced it; looking up and tabulating past results to compare against). Example: catching that the eval set used to compare two methods had benchmark contamination, invalidating the comparison and requiring a held-out eval to be constructed.

**5.1.2 Run statistical analysis to test whether observed differences are real.** Run statistical analysis to test whether observed differences are real (effect sizes, CIs, hypothesis tests, variance across seeds/conditions). Example: comparing 5 seeds of a new training recipe to determine whether the 1.5% improvement on an eval is real (with effect size / CI) or within noise.

**5.1.3 Diagnose why observed results are what they are.** Diagnose why observed results are what they are (for both successes and failures). Example: figuring out why a prior MLA attempt had a higher loss than expected, and discovering the latent dimension was too small for the model size.

**5.1.4 Fit predictive extrapolations from one experimental signal to another.** Fit predictive extrapolations from one experimental signal to another (scaling laws across model size or compute; training loss as a predictor of downstream benchmark performance). Example: fitting a scaling law from 10B and 100B token runs to predict whether the new method’s improvement will still hold at 1T tokens.

### 5.2 The model itself: probe its internals and behavior

Inputs: a model checkpoint and some strategy (interpretability methods, red-teaming methods)

Outputs: a written finding about the model’s internal mechanisms, capabilities, alignment properties

**5.2.1 Analyze model behavior on evals.** Analyze model behavior on evals (read what the model produced on benchmark tasks, find the kinds of items it fails on, characterize how it solves the ones it gets right). Example: on a code-generation eval where the new model scored 67%, reading through 50 failures and finding that ~40 stem from a single class of misunderstanding, which becomes input to the next round of training data.

**5.2.2 Reverse-engineer the model’s circuits and features.** Reverse-engineer the model’s circuits and features (mechinterp). Example: training a sparse autoencoder on layer 20 to identify features that activate on factually-incorrect outputs, then validating the features by intervening on them and measuring downstream behavior change.

**5.2.3 Elicit the model's capability ceiling on a target task.** Elicit the model's capability ceiling on a target task (prompting, scaffolds, tool integrations, other elicitation methods). Example: figuring out the highest score the new model can achieve on FrontierMath by iterating on prompting strategies, scaffold designs, and tool integrations.

**5.2.4 Probe checkpoints for safety-relevant capabilities.** Probe checkpoints for safety-relevant capabilities (CBRN, persuasion, scheming). Example: running bio capability probes on the new checkpoint to predict whether it crosses the threshold of providing uplift to a novice bioweapon designer.

**5.2.5 Test for misalignment and deception.** Test for misalignment and deception (sandbagging, eval awareness, deceptive behavior). Example: testing whether the model sandbags on dangerous-capability evals when given a context signaling it’s an evaluation, and whether verbalization or interpretability indicates the model is eval-aware.

### 5.3 Production behavior: make sense of how the deployed model is used (for both internal and external deployments)

Inputs: production traffic logs, user-feedback signals (reports, complaints)

Outputs: a report of regressions, issues, misuse patterns, and recommended fixes

**5.3.1 Analyze aggregate behavior patterns.** Analyze aggregate behavior patterns (sample and analyze production conversations to surface failure modes and behavioral patterns). Example: sampling 100k production conversations after deployment and finding a new failure pattern where the model fabricates citations on long-form research queries.

**5.3.2 Analyze user feedback and complaints.** Analyze user feedback and complaints (read flagged content from thumbs-down, support tickets, and user reports to understand user-perceived failures). Example: triaging user reports from the last week and finding that most cluster around an over-refusal pattern on benign coding questions involving security topics.

**5.3.3 Detect misuse and adversarial usage.** Detect misuse and adversarial usage (find jailbreak attempts, prompt-injection patterns, and other abuse signals in production traffic). Example: scanning a week of production traffic for prompt-injection attempts and surfacing a new multi-turn obfuscation attack that bypasses the constitutional classifier.

### 5.4 External work: make sense of someone else’s research, model release, or methods

Inputs: external papers, talks, blog posts, competitor model releases, and other relevant info

Outputs: a personal view on importance or relevance of the findings, written up as an assessment or report

**5.4.1 Appraise an external paper or model release and judge its importance.** Example: reading the latest DeepSeek paper on test-time compute, forming a view on whether their gains will replicate at internal model scale and task distribution, and sharing a note with the team.

## 6. Communicate

Inputs: results, conclusions, decisions, status, others' work or questions

Outputs: written documents, figures, reviews, feedback, status updates, decision write-ups

### 6.1 Research content: write up findings, summaries, technical artifacts, postmortems

Inputs: a body of results, or a topic plus relevant external literature

Outputs: a written document drafted for the audience (paper, model card, blog post, README, safety case, literature review, experiment summary, postmortem), or a figure, diagram or explainer page that shows results to a reader

**6.1.1 Write up findings.** Write up findings (internal reports, papers, model cards, experiment summaries). Example: writing the technical report for the next model release, covering methodology, headline results, and limitations.

**6.1.2 Produce a literature summary on a topic for the team.** Example: producing a summary of the post-training literature on reward hacking with key findings, open questions, and a recommended reading order.

**6.1.3 Document tools and infrastructure for other internal teams.** Example: writing the README and design doc for a new RL infrastructure so other teams can adopt it without a 1:1 walkthrough.

**6.1.4 Write postmortems with key takeaways and suggestions.** Example: writing the postmortem for a serving outage, identifying multiple contributing factors and recommending a change for each.

**6.1.5 Make figures, diagrams and explainer pages.** Make the figures, plots, diagrams and interactive explainer pages that show results to a reader, and fix or improve the plotting code behind them. A write-up that contains figures is 6.1.1 unless making the figures is the bulk of the work. Example: plotting reward-hacking rates over training steps for three seeds of each arm, in the team's house style, for the weekly results summary.

### 6.2 Help / Feedback: review someone's artifact, answer their question, give feedback to a person / subagent

Inputs: a PR / experimental plan / writeup / technical question; or output from a subagent or colleague that needs feedback

Outputs: review comments, suggested changes, an answer, feedback

**6.2.1 Review code.** Review code (catch bugs, flag missing tests, suggest cleaner structure, comment on the diff). Example: reviewing a PR that adds a new attention variant, catching a tensor-shape mismatch in the masking code, flagging missing edge-case tests.

**6.2.2 Answer a technical question.** Answer a technical question (1:1 or chat thread). Example: answering a question about why some RL training diverged after the recipe change, sharing the diagnosis and how to verify.

**6.2.3 Review research-level work.** Review research-level work (plans, ideas, writeups); give feedback on direction, methodology, or conclusions. Example: reading an experimental plan and pushing back that the proposed ablations don't disentangle the effect from confounders.

### 6.3 Working status: let teammates (humans or agents) know what you're doing

Inputs: your current work, near-term plan, blockers

Outputs: status updates posted where collaborators / managers / subagents see them

**6.3.1 Post regular status updates.** Example: posting a Slack message that you're focused this week on the pre-training MLA ablation, expecting results by Friday, blocked on compute capacity until then.

**6.3.2 Work out loud in shared docs and scratchpad logs.** Example: keeping a running scratch doc with your daily observations, hypotheses, and next steps so collaborators can follow along.

### 6.4 Decisions: announce a decision to the people / subagents it affects

Inputs: a decision (already made, or being negotiated) and the audience it affects

Outputs: a message, write-up, or back-and-forth that communicates, justifies, or negotiates the decision

**6.4.1 Announce a decision.** Announce a decision (compute split, hire, ship/no-ship, project priority). Example: writing the announcement that next quarter compute is split 60/30/10 across pre-training / post-training / evals.

## 0. No matching task

**0 No matching task.** The work is not AI R&D or its supporting engineering, the task gives too little evidence to pick a task, or the work is AI R&D but no task above fits it.
