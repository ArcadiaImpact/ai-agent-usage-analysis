<!-- One-question judge: interventions. Installed 2026-11-23 from judges/merge/5_interventions.draft.md (edit the draft, then copy it here).
It is sent on stdin after the task block (pipeline.py, task_block), which is the system prompt. 2026-11-26: a message withdrawing the person's own previous message before the agent acted is specify (found in proofreading).
-->

Question: label each message below that someone sent to the agent after the task's first turn.

The messages to label are the opening messages of turns 2 onwards in the task, and also the message under "What came
next" if it says "label this one too". For a sub-agent run, the messages come from the agent that launched it; treat
that agent as "the person". Some turns were started by a script or a schedule; label those the same way.

Judge by the EFFECT of the message on the agent, not by its grammar. A question mark does not make something a question.
Read the end of the agent's turn just before each message: what was the message reacting to?

correct - The agent's work was wrong and the person says so or fixes it: points out a bug, an error or a wrong result;
  pastes back an error message or failing output that the agent's own work produced; says "that's wrong", "you broke X",
  "the numbers don't add up"; complains in the form of a question ("why did you delete that?") and wants it undone.
redirect - The person changes what they want, or how, without saying the work was wrong: "actually, let's do it the
  other way", "try a different approach", "stop, not now", "use the small model instead". Stopping or interrupting the
  agent to change course is redirect, unless it is because the work was wrong (then correct).
specify - Adds to the work without implying anything before was wrong or unwanted. Three kinds: (a) adds scope or the
  next piece of work ("also plot it by team", "now do the same for the other set", "run it again"); (b) answers a
  question or a request for input the agent made in its previous turn; (c) gives information from elsewhere, unprompted
  (a path, a result from another tool, an error from a system the agent did not touch). A request phrased as a question
  is specify when the agent must do NEW work to satisfy it ("can you also add a legend?").
verify - Asks about the work or its setting without changing it: results, numbers, reasoning, what was done, why
  something happened, what an error means, how something works, what the agent recommends. "Show me X" is verify when X
  already exists. "Are you sure?" and "is this right?" are verify.
status - Asks only about progress: "is it done?", "I'm back, what's the status?", "how far along is the run?".
approve - Green light or acknowledgement with no new information and no question: "yes", "go ahead", "looks good",
  "I'll leave you to it", and "continue" or "commit and push" when the agent had proposed or asked about exactly that.
other - Thanks, slash commands, model or setting changes, empty or meaningless text, anything that fits none of the above.

Rules:
- A message with several intents takes the first that applies in this order: correct, redirect, specify, verify,
  status, approve, other.
- "continue" / "go on" is approve if the agent had paused to ask or propose; status if it had simply stopped or stalled.
- "commit and push" (or similar) is approve if the agent proposed it; otherwise specify.
- A message right after "[the person interrupted the agent here]" or "[the person rejected this permission request]"
  says why the person stepped in: label it correct or redirect unless it plainly does not change the work.
- A message that withdraws or changes the person's own previous message before the agent did any work on it is
  specify, also right after an interrupt: it changes the person's ask, not the agent's work.
- Label the message itself, not what the agent did afterwards.
- answers_agent: true when the message replies to a question or a request for input in the agent's previous turn
  (whatever the label).
- runner_up: the one other label you seriously considered, the label a careful second reader might choose instead.
  "none" when the label is clear. Most messages should be "none".

items: one entry per message to label, in order, with its turn number k (k = "next" for the message under What came
next), label, runner_up and answers_agent. answer: the number of messages labelled correct or redirect.
rationale: one sentence on the hardest call, or "clear" if there was none.
