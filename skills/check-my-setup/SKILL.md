---
name: check-my-setup
description: Before the Arcadia handoff study's log analysis, check with the participant whether their logs mark who sent each message correctly, and save rules for messages they mark the wrong way. For participants who send their agents instructions other than by typing into the agent's terminal (a message board, a Slack bridge, an orchestrator, scripts, agent swarms). Use when someone says "check my setup", when the sign-up page or the analyze-my-logs estimate sends them here, or when they say the study miscounts who sent their messages. Run it before analyze-my-logs.
---

CCUSAGE-KIT-RUN

# Check my setup

The study counts a message as the participant's only if their Claude Code or Codex logs mark it as typed by them. Some people
send most of their instructions another way: their messages then count as another agent's, and their human time and
interventions come out far too low. Less often, a script that types prompts for them counts as them. This skill
finds out how the participant works, looks at how their logs mark each kind of message, and saves **sender rules**
that the analysis then applies. Nothing is judged or sent anywhere, and no API key is needed.

`KIT` is the folder that holds `skill_run.py`: `${CLAUDE_PLUGIN_ROOT}` when that is set, otherwise two folders above
this file. Run every command as `python3 "$KIT/skill_run.py" <step>`.

## Rules

- **Counts first, text only when needed.** `setup-probe` prints counts and the tag a message starts with, never the
  text. Use `setup-examples` only for a group you cannot label from the interview and the counts, ask the
  participant before you run it, and show them what it printed. Do not quote or summarise examples beyond what you
  need to agree a rule.
- Do not open the participant's transcripts or the kit's `work` folders yourself; use the steps below.
- The rules file stays on this machine. Only how many rules there are and how many messages they relabelled are
  shared, as counts.
- Do not edit the kit's files or `study_config.json`.

## Steps

1. **Show the opening text.** Your whole first message is the text inside the fence below, copied exactly: no greeting,
   summary or explanation before or after it, and no rewording or additions. Do not show the fence itself.

   ````markdown
   **Check my setup**

   This is a 5–10 minute setup to make sure that the study will count your messages correctly as yours. It reads your logs on this machine only, costs nothing, and sends nothing anywhere.

   Please answer any of the below that seem applicable:

   1. How do your instructions reach your agents? For example: typing into the agent's terminal or app, a message board or chat between you and your agents, a Slack or Discord bridge, an orchestrator or script that starts agents or sends them prompts (`claude -p`, the Agent SDK, tmux send-keys), or another setup we might not have thought of.
   2. Do your agents send messages to each other, and how?
   3. Do you post one message to several agents at once?
   4. Does anything type prompts into an agent's terminal for you?
   5. Do you use agents on more than one machine?
   ````

2. **Read their answers.** Short or partial answers are fine: do not ask the questions again. Ask a follow-up only
   when step 3 needs it to place a group of messages.

   If they only ever type into the terminal, tell them they don't need this check, and that they can say "analyse my
   logs". Stop here.

   If they use more than one machine, tell them to run this check and the analysis on each machine: the rules are
   saved per machine.

3. **Probe.** Run `setup-probe`. It groups the messages of the last 30 days by how the log marks them, numbered G1,
   G2, ..., Claude Code's and Codex's separately, and says how the study counts each group now (`starts a turn: person`, `starts a turn: agent`,
   `starts no turn`, ...). G1 is usually the messages plainly typed by them. Messages `sent while the agent was
   working` are the same kinds of message, stored differently: treat them like the others.

   Explain the groups to them in plain words, with the counts, and match each one to what they told you in step 2:
   which are theirs, which are another agent's or a script's. For a group you cannot place, ask them; if it is still
   unclear, ask whether you may show a few clipped examples and run `setup-examples G<n>`.

   If every group is already counted the way they say, tell them nothing needs changing, that they can say "analyse my
   logs", and stop.

4. **Write the rules.** For each group counted the wrong way, write a rule (format below). Match as narrowly as the
   logs allow: when a group mixes their messages with an agent's (a board where both post), find what marks the
   sender in the text, such as a `from=` or `verified=` attribute, and match on that. Write the file to a temporary
   path, then run `setup-probe --rules <path>` and show them the counts before and after: per group and in all.
   Check that every message they say is theirs now `starts a turn: person`; a message that still starts with a tag
   needs `keep_text`. Adjust until they agree.

5. **Save.** Run `setup-save <path>`. Tell them the rules are saved on this machine and will be used by the analysis
   (on this machine only), and that `setup-clear` removes them. Then tell them to say **"analyse my logs"**. Its
   estimate will say that their rules are used.

## Rules file

```json
{"rules": [
  {"name": "board-messages-from-me",
   "match": {"origin_kind": "channel", "text_regex": "^<channel source=\"orrery\"[^>]*verified=\"true\""},
   "label": "person",
   "keep_text": "<channel[^>]*>(.*)</channel>"},
  {"name": "launcher-prompts",
   "match": {"form": "message", "text_regex": "^\\[orchestrator\\]"},
   "label": "script"}
]}
```

- `match`: every key given must hold. `tool` is `claude_code` or `codex`; leave it out to match both. `form` is `message` (an ordinary message) or `queued` (sent while the agent was
  working); leave it out to match both, which is almost always right. `origin_kind`, `turn_origin` and `is_meta` are
  the values `setup-probe` shows for the group (`origin`, `turnOrigin`, and marked `not typed` = `true`). `text_regex`
  is searched in the message text; `cwd_regex` in the session's working folder.
- `label`: `person` (counts as typed by them), `agent` (another agent's message) or `script` (started by a script).
- `keep_text` (person only): a regex whose first group is their own words, so a wrapper tag around them is dropped.
  Without it, a message that starts with `<` is not counted as theirs.
- The first rule that matches a message wins. Rules apply to the main sessions only, not to sub-agent runs.
