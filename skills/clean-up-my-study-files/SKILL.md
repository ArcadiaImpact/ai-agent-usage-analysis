---
name: clean-up-my-study-files
description: After the Arcadia handoff study's log analysis, delete the working copies the study's skills left on this machine (session text, task titles, the judges' answers), keeping the participant's report and the zip, and offer to uninstall the plugin. Use when someone says "clean up my study files", "delete my study files", "remove the working copies", when the study website's last step sends them here, or when they have decided not to take part and want what the skill wrote removed.
---

CCUSAGE-KIT-RUN

# Clean up my study files

The analysis leaves working copies in the study's folder on the participant's machine: the text of their sessions,
their prompts, task titles and the judges' answers. This skill deletes those and keeps their report and the zip.
The unpacked `share` folder goes too: the zip holds the same files.
It is optional, and the participant decides. The deleting is done by one command, `cleanup`, which shows its list
first and deletes only that list.

`KIT` is the folder that holds `skill_run.py`: `${CLAUDE_PLUGIN_ROOT}` when that is set, otherwise two folders above
this file. Run every command as `python3 "$KIT/skill_run.py" <step>`.

## Rules

- **Never delete, move, empty or edit a file yourself.** No `rm`, no `mv`, no file tools, no script of your own, not
  even for one leftover file. The only things that delete are `cleanup --confirm <code>` and `key-delete`.
- **If `cleanup` refuses, stop.** Show its message. Do not look for another way to delete the files, do not change a
  folder so that it passes, and do not suggest commands for the participant to run instead. Tell them to contact the
  study organisers.
- **Nothing is deleted without their yes to the list they were shown.** A yes to an earlier list, or to taking part,
  does not count.
- Only use a code that `cleanup` printed in this conversation, for the choice they made. Never make one up.
- Use `--discard-unfinished` only when they have said in their own words that they want an unfinished analysis
  thrown away.
- Do not open, quote or summarise files in the `work` folder.
- Do not edit the kit's files.

## Steps

1. **Show the opening text.** Your whole first message is the text inside the fence below, copied exactly: no
   greeting, summary or explanation before or after it, and no rewording or additions. Do not show the fence itself.

   ````markdown
   **Clean up my study files (optional)**

   The analysis left working copies in the study's folder on this machine: the text of your sessions, your prompts, task titles and the judges' answers about each task. This step deletes them.

   **What stays:** your report (`report.html`, with its page on what you shared) and the zip file containing the finished analysis to be shared with the study organisers.

   **What changes for you once they are deleted:**

   - Claude can no longer go through your results with you in detail, for example which task was labelled how, or a breakdown by your own projects. Your report keeps its numbers and tables.
   - Analysing these logs again would be a full new run.

   **What this does not do:** it does not touch your Claude Code or Codex logs, and it cannot reach backups or synced copies of the study's folder.

   Nothing is deleted yet. I will first show you the exact list. Shall I look?
   ````

   Wait for their answer. If they do not want this, stop.

2. **List.** Run `cleanup`. It deletes nothing. Then:
   - If it prints `REFUSED`, show the message and stop (see the rules).
   - If it prints `There is nothing to delete`, say so and go to step 5.
   - If it says this run is `NOT in the list`, tell them why in plain words: the analysis, the report or the zip is
     not finished, so deleting now would throw away the analysis so far, including what it has cost. They can finish
     it first (say "analyse my logs"), or throw it away. Only if they clearly choose to throw it away, run
     `cleanup --discard-unfinished` and go on with that list.

3. **Show the list and ask.** Show them every `delete`, `keep` and `left alone` line that `cleanup` printed, with the
   full paths and sizes, unchanged. Then ask which they want, naming only the choices that `cleanup` offered:
   - delete this run's files;
   - delete this run's files and the earlier runs' files, if earlier runs are listed;
   - delete nothing.

   Wait for a clear answer. Anything unclear counts as "delete nothing".

4. **Delete.** Run `cleanup --confirm <code>` with the code printed for their choice (with `--discard-unfinished`
   when step 2 used it). Do not run it for a choice they did not make.
   - If it prints `REFUSED` because the list has changed, go back to step 2 once and ask again.
   - Otherwise tell them what was deleted and what was kept, from its output. If it says something could NOT be
     deleted, say which paths, and do not try to delete them yourself.

5. **Remove the key.** Run `key-delete` and say whether a key was removed.

6. **Offer to uninstall the plugin.** In Claude Code only. Say that the plugin is no longer needed, that it stays
   installed until it is removed, and ask whether you should uninstall it now or they would rather do it themselves.
   If they want you to, run this as your last command, and run nothing after it:

   ```bash
   claude plugin uninstall agent-logs-analysis@arcadia-agent-logs
   ```

   If its output says the plugin is not installed for the user, it was installed for one project: run the same
   command once more with `--scope project` at the end. Then tell them whether it worked, from the output.

   If it did not work, or they would rather do it themselves, give them both ways, each in its own code block:
   - typed into Claude Code: `/plugin uninstall agent-logs-analysis@arcadia-agent-logs`
   - in a terminal, where `/plugin` is not available (for example the VS Code panel or the desktop app):
     `claude plugin uninstall agent-logs-analysis@arcadia-agent-logs`

   Either way, end by telling them that Claude Code sessions that are already open keep the plugin until they are
   closed and started again, this one included.

   In Codex, skip the command: tell them they can remove the skill the same way they added it.
